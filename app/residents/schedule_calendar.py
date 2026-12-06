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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from django.conf import settings
from django_celery_beat.models import PeriodicTask

# More times than this for one entry on one day are summed up ("720 gange, 00:00–23:58") instead of
# listed: a two-minute job would otherwise bury the day's three nightly ones.
MAX_LISTED_TIMES = 6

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


@dataclass
class DayRow:
    entry: Entry
    times: list[Occurrence]

    @property
    def first(self) -> datetime.datetime:
        return self.times[0].at

    @property
    def last(self) -> datetime.datetime:
        return self.times[-1].at

    @property
    def summed_up(self) -> bool:
        return len(self.times) > MAX_LISTED_TIMES


@dataclass
class Day:
    date: datetime.date
    is_today: bool
    rows: list[DayRow] = field(default_factory=list)
    clock_change: str = ""  # "sommertid" or "vintertid" when the clocks change this day

    @property
    def label(self) -> str:
        return danish_date(self.date)

    @property
    def total(self) -> int:
        return sum(len(row.times) for row in self.rows)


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
    zone_names: str  # "CET" or "CET/CEST" — whatever the week's days use
    not_shown: list[NotShown]
    scheduled_count: int

    @property
    def end(self) -> datetime.date:
        return self.start + datetime.timedelta(days=len(self.days) - 1)

    @property
    def previous(self) -> datetime.date:
        return self.start - datetime.timedelta(days=7)

    @property
    def following(self) -> datetime.date:
        return self.start + datetime.timedelta(days=7)

    @property
    def total(self) -> int:
        return sum(day.total for day in self.days)

    @property
    def iso_week(self) -> int:
        return self.start.isocalendar().week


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


def build(
    day: datetime.date,
    now: datetime.datetime,
    plan: Callable[[PeriodicTask], str],
) -> Calendar:
    """The week (Monday to Sunday) holding `day`, in the display zone."""
    zone = display_zone()
    first = week_start(day)
    dates = [first + datetime.timedelta(days=offset) for offset in range(7)]
    bounds = [
        datetime.datetime.combine(d, datetime.time(), tzinfo=zone)
        for d in [*dates, dates[-1] + datetime.timedelta(days=1)]
    ]
    today = now.astimezone(zone).date()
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
    )
