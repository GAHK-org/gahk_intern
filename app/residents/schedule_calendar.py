"""The worker-jobs calendar: when Beat is set up to send each periodic task, day by day.

Read-only. It reads django_celery_beat's PeriodicTask rows — the schedule Beat itself runs from
(CELERY_BEAT_SCHEDULER is the DatabaseScheduler, which copies CELERY_BEAT_SCHEDULE into them) — and
works out the times inside the visible week the way Beat does. It never writes to them, sends a task
or talks to a worker.

The times are the plan, not a record: Beat sends a task at or shortly after its time while it is
running, a worker picks it up when it is free, and what actually ran is the worker-jobs history.

How each kind of entry is read, after django_celery_beat's ModelEntry.is_due and Celery's crontab:

* crontab: every minute/hour combination on each day where month, day of the month AND weekday all
  match (Celery requires all three, unlike cron's either-or). The times are wall-clock times in the
  crontab's own time zone. Celery adds the wall time to the last run and reads it in that zone, so a
  time the spring change skips (02:30 on the last Sunday of March in Copenhagen) comes out an hour
  later, 03:30 summer time, and a time the autumn change repeats is sent once, the first time round.
  Right around a clock change Celery's own estimates are not that tidy: measured from a run on the
  other side of the change, the next time can come out an hour early or late (a daily 02:00 run
  estimated for 01:00 the day after spring forward, 02:40 for 03:40 the day after autumn back).
  The calendar shows the wall time the schedule asks for and flags those days instead of copying
  Celery's slip.
* interval: every N periods counted from the last run (from when the entry was saved before it
  first ran — Beat uses date_changed then), so the times shift with each actual run.
* clocked: once, at its time, while it has not run yet.
* solar: depends on sunrise/sunset; not drawn, but listed so nobody thinks it is missing.

start_time (nothing before it) and expires (nothing from it) are honoured; a one-off entry that
has run is shown as done rather than upcoming, because Beat disables it on its next check.
"""

import datetime
import itertools
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from django.conf import settings
from django_celery_beat.models import PeriodicTask

WEEKDAYS = ("mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag")
MONTHS = (
    "januar",
    "februar",
    "marts",
    "april",
    "maj",
    "juni",
    "juli",
    "august",
    "september",
    "oktober",
    "november",
    "december",
)


def display_zone() -> ZoneInfo:
    return ZoneInfo(settings.TIME_ZONE)


def week_start(day: datetime.date) -> datetime.date:
    return day - datetime.timedelta(days=day.weekday())


def parse_day(value: str | None, today: datetime.date) -> datetime.date:
    """The ?dato= the page was asked for, or today when it is missing or not a sensible date."""
    try:
        day = datetime.date.fromisoformat(value or "")
    except ValueError:
        return today
    # Keep a week either side inside what datetime can hold.
    return day if datetime.date(1900, 1, 8) <= day <= datetime.date(9999, 12, 24) else today


def danish_date(day: datetime.date) -> str:
    return f"{WEEKDAYS[day.weekday()]} {day.day}. {MONTHS[day.month - 1]}"


# ---- times ----


@dataclass(frozen=True)
class Occurrence:
    at: datetime.datetime  # aware, in the display zone
    # The wall time the schedule asked for, when the clock change moved it (02:30 run at 03:30).
    asked: str = ""


def _crontab_times(
    task: PeriodicTask, start: datetime.datetime, end: datetime.datetime
) -> Iterator[Occurrence]:
    schedule = task.crontab.schedule  # Celery's own parse of the five fields, as sets
    tz = getattr(schedule, "tz", None) or display_zone()
    seen: set[datetime.datetime] = set()
    day = start.astimezone(tz).date() - datetime.timedelta(days=1)
    last = end.astimezone(tz).date() + datetime.timedelta(days=1)
    hours, minutes = sorted(schedule.hour), sorted(schedule.minute)
    while day <= last:
        if (
            day.month in schedule.month_of_year
            and day.day in schedule.day_of_month
            and day.isoweekday() % 7 in schedule.day_of_week  # Celery counts Sunday as 0
        ):
            for hour in hours:
                for minute in minutes:
                    wall = datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)  # fold=0
                    at = wall.astimezone(datetime.UTC)
                    if not start <= at < end or at in seen:
                        continue
                    seen.add(at)
                    real = at.astimezone(tz)
                    moved = (real.hour, real.minute) != (hour, minute)
                    yield Occurrence(at, asked=f"{hour:02d}:{minute:02d}" if moved else "")
        day += datetime.timedelta(days=1)


def _interval_times(
    task: PeriodicTask, start: datetime.datetime, end: datetime.datetime
) -> Iterator[Occurrence]:
    every = task.interval.schedule.run_every
    if every <= datetime.timedelta(0):
        return
    anchor = task.last_run_at or task.date_changed
    if anchor is None:
        return
    step = max(1, -(-(start - anchor) // every))  # the first whole step at or after `start`
    at = anchor + step * every
    while at < end:
        yield Occurrence(at)
        at += every


def _one_off_time(task: PeriodicTask) -> Occurrence | None:
    """The single time a one-off crontab or interval entry that has not run yet is sent: its first
    time after it was saved (Beat's stand-in for a last run) and not before start_time."""
    if task.total_run_count or task.last_run_at:
        return None
    anchor = task.date_changed
    if anchor is None:
        return None
    if task.start_time is not None and task.start_time > anchor:
        anchor = task.start_time - datetime.timedelta(microseconds=1)
    limit = anchor + datetime.timedelta(days=366)
    if task.crontab_id:
        first = next(_crontab_times(task, anchor + datetime.timedelta(microseconds=1), limit), None)
    else:
        first = next(_interval_times(task, anchor, limit), None)
    if first is None or (task.expires is not None and first.at >= task.expires):
        return None
    return first


def occurrences(
    task: PeriodicTask, start: datetime.datetime, end: datetime.datetime
) -> list[Occurrence] | None:
    """When Beat is set to send `task` in [start, end), or None for a kind this cannot work out."""
    if task.crontab_id:
        times: Iterator[Occurrence] = _crontab_times(task, start, end)
    elif task.interval_id:
        times = _interval_times(task, start, end)
    elif task.clocked_id:
        at = task.clocked.clocked_time
        times = iter(
            [Occurrence(at)]
            if start <= at < end and not task.total_run_count and not task.last_run_at
            else []
        )
    else:
        return None
    kept = [
        occurrence
        for occurrence in times
        if (task.start_time is None or occurrence.at >= task.start_time)
        and (task.expires is None or occurrence.at < task.expires)
    ]
    if task.one_off and not task.clocked_id:
        kept = [once] if (once := _one_off_time(task)) and start <= once.at < end else []
    zone = display_zone()
    return sorted((Occurrence(o.at.astimezone(zone), o.asked) for o in kept), key=lambda o: o.at)


# ---- the page ----
#
# The page is a calendar grid: a column per day, the day's 24 hours running down it, and a box per
# send placed at its time of day. Two kinds of entry need more than a box:
#
# * a run of sends close together (an entry every 15 minutes from 08:00 to 17:00) is one tall box
#   spanning the run, labelled with its rhythm, rather than dozens of overlapping ones;
# * an entry that keeps that up round the clock (every 2 minutes, every hour) is a bar in the
#   "Hele døgnet" strip above the hours, spanning the days it does so, as a calendar shows an
#   all-day event — drawn in the hours it would cover every column from top to bottom.
#
# Boxes that would overlap are put side by side in lanes, the way calendars do.

DAY_MINUTES = 24 * 60
# The least height of a box, in minutes of the grid: enough for one line of text. A send five
# minutes after another therefore goes beside it, not on top of it.
BOX_MINUTES = 20
# Sends of one entry no further apart than this make a run (a tall box or an all-day bar), as long
# as there are at least RUN_MIN of them; fewer get a box each.
RUN_GAP = datetime.timedelta(minutes=125)
RUN_MIN = 4
# A run covering this much of the day is drawn in the all-day strip.
ALL_DAY_SPAN = datetime.timedelta(hours=18)
# Kinds of task get one of this many colours, by their app, so related jobs look alike.
COLOURS = 6


@dataclass
class Entry:
    title: str
    task: str
    plan: str
    zone: str  # the schedule's own zone, when it is not the display zone
    note: str = ""

    @property
    def name(self) -> str:
        return self.task.rpartition(".")[2]

    @property
    def app(self) -> str:
        return self.task.partition(".")[0]

    @property
    def colour(self) -> int:
        return sum(self.app.encode()) % COLOURS


def _minute(at: datetime.datetime) -> int:
    """Where `at` sits on the day's grid: its wall-clock minute in the display zone."""
    return at.hour * 60 + at.minute


def rhythm(times: list[Occurrence]) -> str:
    """How often a run of sends comes, in words ("hvert 15. minut", "hver time"), from the gap
    between them that is most common (a clock change makes one gap longer)."""
    gaps: dict[int, int] = {}
    for before, after in itertools.pairwise(times):
        minutes = round((after.at - before.at).total_seconds() / 60)
        gaps[minutes] = gaps.get(minutes, 0) + 1
    if not gaps:
        return ""
    minutes = max(gaps, key=lambda gap: (gaps[gap], -gap))
    if minutes % 60 == 0:
        hours = minutes // 60
        return "hver time" if hours == 1 else f"hver {hours}. time"
    return "hvert minut" if minutes == 1 else f"hvert {minutes}. minut"


@dataclass
class Block:
    """A box on a day's grid: one send, or a run of them."""

    entry: Entry
    times: list[Occurrence]
    lane: int = 0
    lanes: int = 1

    @property
    def first(self) -> datetime.datetime:
        return self.times[0].at

    @property
    def last(self) -> datetime.datetime:
        return self.times[-1].at

    @property
    def is_run(self) -> bool:
        return len(self.times) > 1

    @property
    def rhythm(self) -> str:
        return rhythm(self.times)

    @property
    def asked(self) -> str:
        return self.times[0].asked

    @property
    def start(self) -> int:
        return _minute(self.first)

    @property
    def end(self) -> int:
        """Where the box ends on the grid: after its last send's step, and never shorter than a box."""
        end = _minute(self.last)
        if self.is_run:
            end += round((self.times[-1].at - self.times[-2].at).total_seconds() / 60)
        return min(DAY_MINUTES, max(end, self.start + BOX_MINUTES))

    # Placement on the grid, in per cent of the day column, for the template's style attribute.
    @property
    def top(self) -> str:
        return f"{self.start / DAY_MINUTES * 100:.3f}"

    @property
    def height(self) -> str:
        return f"{(self.end - self.start) / DAY_MINUTES * 100:.3f}"

    @property
    def left(self) -> str:
        return f"{self.lane / self.lanes * 100:.3f}"

    @property
    def width(self) -> str:
        return f"{100 / self.lanes:.3f}"


def _lay_out(blocks: list[Block]) -> list[Block]:
    """Put boxes that overlap side by side: each gets the first free lane, and every box in a
    cluster of overlapping ones is as wide as the cluster's lanes allow."""
    blocks.sort(key=lambda block: (block.start, -block.end, block.entry.title))
    cluster: list[Block] = []
    lane_ends: list[int] = []
    cluster_end = -1

    def close() -> None:
        for block in cluster:
            block.lanes = len(lane_ends)

    for block in blocks:
        if block.start >= cluster_end and cluster:
            close()
            cluster, lane_ends = [], []
        free = next((lane for lane, end in enumerate(lane_ends) if end <= block.start), None)
        if free is None:
            lane_ends.append(block.end)
            free = len(lane_ends) - 1
        else:
            lane_ends[free] = block.end
        block.lane = free
        cluster.append(block)
        cluster_end = max(cluster_end, block.end)
    if cluster:
        close()
    return blocks


def _runs(times: list[Occurrence]) -> list[list[Occurrence]]:
    runs: list[list[Occurrence]] = []
    for occurrence in times:
        if runs and occurrence.at - runs[-1][-1].at <= RUN_GAP:
            runs[-1].append(occurrence)
        else:
            runs.append([occurrence])
    return runs


@dataclass
class DayRow:
    """One entry's sends on one day."""

    entry: Entry
    times: list[Occurrence]

    @property
    def first(self) -> datetime.datetime:
        return self.times[0].at

    @property
    def last(self) -> datetime.datetime:
        return self.times[-1].at

    @property
    def all_day(self) -> bool:
        """Sent round the clock: one unbroken run over most of the day."""
        return (
            len(self.times) >= RUN_MIN
            and len(_runs(self.times)) == 1
            and self.last - self.first >= ALL_DAY_SPAN
        )

    def blocks(self) -> list[Block]:
        blocks = []
        for run in _runs(self.times):
            if len(run) >= RUN_MIN:
                blocks.append(Block(self.entry, run))
            else:
                blocks.extend(Block(self.entry, [occurrence]) for occurrence in run)
        return blocks


@dataclass
class Day:
    date: datetime.date
    is_today: bool
    rows: list[DayRow] = field(default_factory=list)
    clock_change: str = ""  # "sommertid" or "vintertid" when the clocks change this day
    blocks: list[Block] = field(default_factory=list)  # the boxes on the grid, laid out

    @property
    def label(self) -> str:
        return danish_date(self.date)

    @property
    def short_label(self) -> str:
        return f"{WEEKDAYS[self.date.weekday()][:3]} {self.date.day}/{self.date.month}"

    @property
    def total(self) -> int:
        return sum(len(row.times) for row in self.rows)


@dataclass
class Bar:
    """An entry sent round the clock on consecutive days: a bar across them in the all-day strip."""

    entry: Entry
    rows: list[DayRow]
    column: int  # 1-based, the first day it covers

    @property
    def span(self) -> int:
        return len(self.rows)

    @property
    def rhythm(self) -> str:
        return rhythm(self.rows[0].times)

    @property
    def per_day(self) -> int:
        return len(self.rows[0].times)

    @property
    def end_column(self) -> int:
        return self.column + self.span


@dataclass
class NotShown:
    entry: Entry
    status: str  # "Sat på pause", "Udløbet", "Har kørt", "Ikke i kalenderen"
    detail: str = ""


@dataclass
class Calendar:
    start: datetime.date
    days: list[Day]
    zone: str
    zone_names: str  # "CET" or "CET/CEST" — whatever the visible days use
    not_shown: list[NotShown]
    scheduled_count: int
    bars: list[Bar] = field(default_factory=list)
    now_top: str = ""  # where the now line goes in today's column, when today is shown

    @property
    def span(self) -> int:
        return len(self.days)

    @property
    def is_week(self) -> bool:
        return self.span == 7

    @property
    def end(self) -> datetime.date:
        return self.start + datetime.timedelta(days=self.span - 1)

    @property
    def previous(self) -> datetime.date:
        return self.start - datetime.timedelta(days=self.span)

    @property
    def following(self) -> datetime.date:
        return self.start + datetime.timedelta(days=self.span)

    @property
    def total(self) -> int:
        return sum(day.total for day in self.days)

    @property
    def iso_week(self) -> int:
        return self.start.isocalendar().week

    @property
    def hours(self) -> list[str]:
        return [f"{hour:02d}:00" for hour in range(24)]

    @property
    def clock_changes(self) -> list[Day]:
        return [day for day in self.days if day.clock_change]

    @property
    def empty(self) -> bool:
        return not self.bars and not any(day.blocks for day in self.days)


def _describe(task: PeriodicTask, plan: Callable[[PeriodicTask], str]) -> str:
    """The plan in words; a solar entry's schedule needs `ephem`, which is not installed."""
    try:
        return plan(task)
    except (ImportError, AttributeError, TypeError, ValueError):
        return str(task.scheduler)


def _clock_change(start: datetime.datetime, end: datetime.datetime) -> str:
    before, after = start.utcoffset(), end.utcoffset()
    if before is None or after is None or before == after:
        return ""
    return "sommertid" if after > before else "vintertid"


def _bars(days: list[Day]) -> list[Bar]:
    """The all-day rows, joined into one bar over consecutive days with the same rhythm."""
    bars: list[Bar] = []
    open_bars: dict[str, Bar] = {}
    for index, day in enumerate(days):
        still_open: dict[str, Bar] = {}
        for row in day.rows:
            if not row.all_day:
                continue
            key = f"{row.entry.title}\0{row.entry.task}"
            bar = open_bars.get(key)
            if bar is not None and rhythm(bar.rows[0].times) == rhythm(row.times):
                bar.rows.append(row)
            else:
                bar = Bar(row.entry, [row], column=index + 1)
                bars.append(bar)
            still_open[key] = bar
        open_bars = still_open
    bars.sort(key=lambda bar: (bar.column, -bar.span, bar.entry.title))
    return bars


def build(
    day: datetime.date,
    now: datetime.datetime,
    plan: Callable[[PeriodicTask], str],
    span: int = 7,
) -> Calendar:
    """The week (Monday to Sunday) holding `day`, or with span=1 the day itself, in the display zone."""
    zone = display_zone()
    first = week_start(day) if span == 7 else day
    dates = [first + datetime.timedelta(days=offset) for offset in range(span)]
    bounds = [
        datetime.datetime.combine(d, datetime.time(), tzinfo=zone)
        for d in [*dates, dates[-1] + datetime.timedelta(days=1)]
    ]
    local_now = now.astimezone(zone)
    today = local_now.date()
    days = [
        Day(date=d, is_today=d == today, clock_change=_clock_change(bounds[i], bounds[i + 1]))
        for i, d in enumerate(dates)
    ]
    not_shown: list[NotShown] = []
    scheduled = 0

    tasks = PeriodicTask.objects.select_related("interval", "crontab", "solar", "clocked").order_by("name")
    for task in tasks:
        own_zone = str(task.crontab.timezone) if task.crontab_id else ""
        entry = Entry(
            title=task.name,
            task=task.task,
            plan=_describe(task, plan),
            zone=own_zone if own_zone and own_zone != str(zone) else "",
        )
        if task.interval_id:
            entry.note = "regnet fra seneste afsendelse"
        if not task.enabled:
            not_shown.append(NotShown(entry, "Sat på pause", "Beat sender den ikke, før den slås til igen."))
            continue
        if task.expires is not None and task.expires <= now:
            not_shown.append(
                NotShown(entry, "Udløbet", f"Udløb {task.expires.astimezone(zone):%d.%m.%Y %H:%M}.")
            )
            continue
        if task.one_off and (task.total_run_count or task.last_run_at):
            not_shown.append(NotShown(entry, "Har kørt", "Engangsopgave, der allerede er sendt."))
            continue
        times = occurrences(task, bounds[0], bounds[-1])
        if times is None:
            not_shown.append(NotShown(entry, "Ikke i kalenderen", "Tiden afhænger af solens op- og nedgang."))
            continue
        scheduled += 1
        for index, calendar_day in enumerate(days):
            on_day = [o for o in times if bounds[index] <= o.at < bounds[index + 1]]
            if on_day:
                calendar_day.rows.append(DayRow(entry, on_day))

    for calendar_day in days:
        calendar_day.rows.sort(key=lambda row: (row.first, row.entry.title))
        calendar_day.blocks = _lay_out(
            [block for row in calendar_day.rows if not row.all_day for block in row.blocks()]
        )
    names = []
    for bound in bounds:
        name = bound.tzname() or ""
        if name not in names:
            names.append(name)
    return Calendar(
        start=first,
        days=days,
        zone=str(zone),
        zone_names="/".join(names),
        not_shown=not_shown,
        scheduled_count=scheduled,
        bars=_bars(days),
        now_top=f"{_minute(local_now) / DAY_MINUTES * 100:.3f}" if first <= today <= dates[-1] else "",
    )
