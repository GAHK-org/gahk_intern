"""A resident's history on the kollegium, compressed into periods (#346).

`Residency` keeps one row per resident per month (room, embedsgruppe, rengøring). The profile shows
that history as a timeline: consecutive months with the same room become one period ("Værelse 313 ·
okt 2024 – nu"), and so do embedsgrupper and rengøring. A month missing between two months on the
list is orlov, the same rule `rooms.views_soegvaerelse.computed_orlov_months` uses for the kvotient.

Read-only, and built on a Residency queryset rather than on a resident, so the caller decides whose
rows these are (the Person/Resident split in the open PRs moves that filter, not this code).
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import pairwise
from typing import NamedTuple

from django.db.models import QuerySet

from core.danish import MONTHS

from .models import Residency, active_period

# Order of the kinds when several periods start in the same month (the room first: it is the frame).
KINDS = ("room", "workgroup", "cleaning", "orlov")
KIND_LABELS = {"room": "Værelse", "workgroup": "Embedsgruppe", "cleaning": "Rengøring", "orlov": "Orlov"}


class Month(NamedTuple):
    """One alumneliste month for one resident, flattened to the values the timeline compares."""

    year: int
    month: int
    room: int | None
    workgroup: str | None
    cleaning: str | None

    @property
    def at(self) -> int:
        """The month as one number (year * 12 + month - 1), so neighbouring months differ by 1."""
        return _index(self.year, self.month)


def _index(year: int, month: int) -> int:
    return year * 12 + (month - 1)


def _short(index: int) -> tuple[str, int]:
    """(abbreviated Danish month, year) for a month index: "okt", 2024."""
    year, month0 = divmod(index, 12)
    return MONTHS[month0 + 1][:3], year


@dataclass(frozen=True)
class Period:
    kind: str  # one of KINDS
    value: str  # "313", "Vicevært", "Køkken", "" for orlov
    start: int  # month index, inclusive
    end: int  # month index, inclusive
    current: bool  # runs through the active month (shown as "– nu")

    @property
    def kind_label(self) -> str:
        return KIND_LABELS[self.kind]

    @property
    def months(self) -> int:
        return self.end - self.start + 1

    @property
    def span(self) -> str:
        """ "okt 2024 – nu", "mar–aug 2025", "nov 2024 – feb 2025", "maj 2025"."""
        start_month, start_year = _short(self.start)
        if self.current:
            return f"{start_month} {start_year} – nu"
        end_month, end_year = _short(self.end)
        if self.start == self.end:
            return f"{start_month} {start_year}"
        if start_year == end_year:
            return f"{start_month}–{end_month} {end_year}"
        return f"{start_month} {start_year} – {end_month} {end_year}"


def _runs(months: list[Month], kind: str, value: Callable[[Month], object], now: int) -> list[Period]:
    """Consecutive months with the same non-empty value, as periods. A gap or a change closes one."""
    periods: list[Period] = []
    start = prev = None
    current_value: object = None

    def close() -> None:
        if start is not None and prev is not None:
            label = f"{current_value:03d}" if kind == "room" else str(current_value)
            periods.append(Period(kind, label, start, prev, current=prev == now))

    for m in months:
        v = value(m)
        if v is None or v == "":
            close()
            start = prev = None
            continue
        if start is None or prev is None or m.at != prev + 1 or v != current_value:
            close()
            start, current_value = m.at, v
        prev = m.at
    close()
    return periods


def compress(months: Iterable[Month], now: tuple[int, int]) -> list[Period]:
    """The periods for one resident's months, newest first. Months after `now` (a list indstilling
    is preparing ahead of time) are left out: they are not history yet and may still change."""
    now_index = _index(*now)
    rows = sorted({m.at: m for m in months if m.at <= now_index}.values(), key=lambda m: m.at)
    periods = [
        *_runs(rows, "room", lambda m: m.room, now_index),
        *_runs(rows, "workgroup", lambda m: m.workgroup, now_index),
        *_runs(rows, "cleaning", lambda m: m.cleaning, now_index),
    ]
    # Orlov: a month missing between two months on the list (not before the first or after the last,
    # where the resident had not moved in yet or has moved out).
    for before, after in pairwise(rows):
        if after.at - before.at > 1:
            periods.append(Period("orlov", "", before.at + 1, after.at - 1, current=False))
    return sorted(periods, key=lambda p: (-p.start, KINDS.index(p.kind)))


def residency_timeline(residencies: QuerySet[Residency], now: tuple[int, int] | None = None) -> list[Period]:
    """The timeline for these Residency rows (normally one resident's). One query, no model instances."""
    rows = residencies.values_list("year", "month", "room__number", "workgroup__name", "cleaning__name")
    return compress((Month(*row) for row in rows), now or active_period())


# The Gantt chart on the profile: one lane per kind, the months running left to right, one bar per
# period. Positions are percentages of the chart's span, so the template only writes them out.
MIN_CHART_MONTHS = 12  # a newcomer's two months still sit on a year-wide axis, not across the card


@dataclass(frozen=True)
class Bar:
    period: Period
    left: float  # percent of the chart's width
    width: float

    @property
    def label(self) -> str:
        return self.period.value or self.period.kind_label

    @property
    def title(self) -> str:
        """The tooltip and the screen reader's text: "Værelse 313 · okt 2024 – nu"."""
        what = f"{self.period.kind_label} {self.period.value}".strip()
        when = self.period.span if self.period.current else f"{self.period.span} · {self.period.months} md."
        return f"{what} · {when}"


@dataclass(frozen=True)
class Lane:
    kind: str
    bars: list[Bar]

    @property
    def label(self) -> str:
        return KIND_LABELS[self.kind]


@dataclass(frozen=True)
class Tick:
    label: str  # "2025", or "okt 2024" for the first month when it is not a January
    left: float


@dataclass(frozen=True)
class Gantt:
    lanes: list[Lane]
    ticks: list[Tick]
    months: int  # months on the axis, for the chart's minimum width
    current: bool  # the chart runs up to the active month (marked "nu" at the right edge)


def gantt(periods: list[Period]) -> Gantt | None:
    """The periods laid out as a Gantt chart: a lane per kind that occurs, in KINDS order, bars oldest
    first. The axis runs from the first month (or a year before the last, if that is earlier) to the
    last. None without periods."""
    if not periods:
        return None
    end = max(p.end for p in periods)
    start = min(end - MIN_CHART_MONTHS + 1, *(p.start for p in periods))
    total = end - start + 1

    def pct(index: int) -> float:
        return round((index - start) * 100 / total, 3)

    lanes = [
        Lane(
            kind,
            [Bar(p, pct(p.start), pct(p.end + 1) - pct(p.start)) for p in sorted(ps, key=lambda p: p.start)],
        )
        for kind in KINDS
        if (ps := [p for p in periods if p.kind == kind])
    ]
    ticks = [Tick(str(at // 12), pct(at)) for at in range(start, end + 1) if at % 12 == 0]
    # Name the first month too, unless a January tick follows so closely that the labels would collide.
    if start % 12 and 12 - start % 12 >= 4:
        month, year = _short(start)
        ticks.insert(0, Tick(f"{month} {year}", 0.0))
    return Gantt(lanes, ticks, total, current=any(p.current for p in periods))
