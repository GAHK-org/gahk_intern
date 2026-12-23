"""Ølkælder sales statistics (GitHub #561): sales per day, week or month, and the top products.

Everything here is an aggregate over a queryset of *sold* TransactionItems — the same rows the
Salgsrapport (`report_sales`) sums — so the statistics page and the report can never disagree about
what was sold. The caller decides which items count (see `views._sold_items`); this module only
groups them. Buckets are local (Europe/Copenhagen) calendar days, ISO weeks starting Monday, and
calendar months, and a bucket with no sales is still shown, as 0.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, TypedDict

from django.db.models import Count, DateField, QuerySet, Sum
from django.db.models.functions import Trunc

from .models import TransactionItem

DAY, WEEK, MONTH = "dag", "uge", "maaned"
INTERVALS = (DAY, WEEK, MONTH)
INTERVAL_LABELS = {DAY: "Dag", WEEK: "Uge", MONTH: "Måned"}
_TRUNC_KIND = {DAY: "day", WEEK: "week", MONTH: "month"}
# More bars than this stop being readable on a phone (and the day chart of a ten-year range would be
# thousands of them), so a finer interval than that is coarsened instead of drawn.
MAX_BUCKETS = 120
# The stacked chart names this many products and folds the rest into one "Andre" segment: nine
# product colours plus Andre's gray is as many hues as stay tellable apart.
STACKED_PRODUCTS = 9
OTHER_LABEL = "Andre"
# The repo's validated categorical hues, reordered so neighbouring segments stay apart, plus a violet
# for the ninth (checked with the dataviz validator: lightness, chroma, CVD and normal-vision
# separation of adjacent pairs all pass). A product keeps its colour in both charts and the table.
STACK_COLORS = (
    "#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#4a3aa7", "#e34948", "#9e4fc9",
)  # fmt: skip
# "Andre" in the stack; in the pie the products it folds away are grays, light and dark in turn, so
# each is its own slice but all of them read as "the rest".
OTHER_COLOR = "#a8a6a0"
_REST_COLORS = ("#a8a6a0", "#c9c7c0")


def product_color(rank: int) -> str:
    """The colour of the product at this 0-based rank: its own hue in the top STACKED_PRODUCTS,
    otherwise one of the rest's grays."""
    if rank < STACKED_PRODUCTS:
        return STACK_COLORS[rank]
    return _REST_COLORS[(rank - STACKED_PRODUCTS) % len(_REST_COLORS)]


_MONTHS = ("jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec")


class Totals(TypedDict):
    total_ore: int
    quantity: int
    sales: int


class ProductTotal(TypedDict):
    product_id: int
    name: str
    color: str
    total_ore: int
    quantity: int
    share_pct: float  # of the period's total, in the ranking's metric


class Stack(TypedDict):
    product_id: int | None  # None for the "Andre" segment
    name: str
    color: str
    values: list[float]  # one per bucket, in the chart's metric (kr or quantity)


@dataclass(frozen=True)
class Bucket:
    start: date  # first day of the bucket, clipped to the range
    end: date  # last day of the bucket, clipped to the range
    label: str  # short, for the chart's axis
    period: str  # long, for the tooltip and the table
    total_ore: int
    quantity: int
    sales: int


def bucket_start(day: date, interval: str) -> date:
    if interval == WEEK:
        return day - timedelta(days=day.weekday())
    if interval == MONTH:
        return day.replace(day=1)
    return day


def _next_start(start: date, interval: str) -> date:
    if interval == WEEK:
        return start + timedelta(days=7)
    if interval == MONTH:
        return (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start + timedelta(days=1)


def bucket_starts(start: date, end: date, interval: str) -> list[date]:
    out = []
    current = bucket_start(start, interval)
    while current <= end:
        out.append(current)
        current = _next_start(current, interval)
    return out


def choose_interval(start: date, end: date, requested: str) -> tuple[str, bool]:
    """The interval to draw, and whether it is coarser than the one asked for.

    Per day unless something else is asked for. An interval that would draw more than MAX_BUCKETS
    bars is coarsened to the next one that fits; the flag says so only when an interval was asked
    for, so the page explains it instead of silently drawing something else."""
    asked = requested in INTERVALS
    chosen = requested if asked else DAY
    for interval in INTERVALS[INTERVALS.index(chosen) :]:
        chosen = interval
        if len(bucket_starts(start, end, interval)) <= MAX_BUCKETS:
            break
    return chosen, asked and chosen != requested


def _day_month(d: date) -> str:
    return f"{d.day}. {_MONTHS[d.month - 1]}"


def _labels(first: date, last: date, interval: str) -> tuple[str, str]:
    """(axis label, full period) for a bucket clipped to [first, last]."""
    if interval == DAY:
        return _day_month(first), f"{_day_month(first)} {first.year}"
    if interval == WEEK:
        iso_year, week, _ = first.isocalendar()
        span = _day_month(first) if first == last else f"{_day_month(first)}–{_day_month(last)}"
        return f"uge {week}", f"Uge {week} {iso_year} ({span} {last.year})"
    month = f"{_MONTHS[first.month - 1]} {first.year}"
    whole_month = first.day == 1 and _next_start(first, MONTH) - timedelta(days=1) == last
    period = month.capitalize() if whole_month else f"{_day_month(first)}–{_day_month(last)} {last.year}"
    return month, period


def series(items: QuerySet[TransactionItem], start: date, end: date, interval: str) -> list[Bucket]:
    """Amount, quantity and number of sales per bucket, oldest first, empty buckets included.

    Truncated in the database in the current (Copenhagen) time zone, so a beer sold at 00:30 counts
    on the day it was poured, not on the UTC date before it. One query."""
    rows = (
        items.annotate(
            bucket=Trunc("transaction__created_at", _TRUNC_KIND[interval], output_field=DateField())
        )
        .values("bucket")
        .annotate(total=Sum("price_ore"), qty=Sum("quantity"), sales=Count("transaction", distinct=True))
        .order_by()
    )
    by_bucket: dict[date, dict[str, Any]] = {r["bucket"]: dict(r) for r in rows}
    out = []
    for first in bucket_starts(start, end, interval):
        last = min(_next_start(first, interval) - timedelta(days=1), end)
        clipped = max(first, start)
        label, period = _labels(clipped, last, interval)
        row = by_bucket.get(first, {})
        out.append(
            Bucket(
                start=clipped,
                end=last,
                label=label,
                period=period,
                total_ore=row.get("total") or 0,
                quantity=row.get("qty") or 0,
                sales=row.get("sales") or 0,
            )
        )
    return out


def totals(items: QuerySet[TransactionItem]) -> Totals:
    agg = items.aggregate(
        total=Sum("price_ore"), qty=Sum("quantity"), sales=Count("transaction", distinct=True)
    )
    return Totals(total_ore=agg["total"] or 0, quantity=agg["qty"] or 0, sales=agg["sales"] or 0)


def product_totals(items: QuerySet[TransactionItem], metric: str) -> list[ProductTotal]:
    """Every product sold in the items, best first by the metric ("antal" = quantity, else amount),
    ties by name. Grouped by product id, so two products sharing a name stay two rows."""
    first = "-qty" if metric == "antal" else "-total"
    second = "-total" if metric == "antal" else "-qty"
    rows = list(
        items.values("product_id", "product__name")
        .annotate(total=Sum("price_ore"), qty=Sum("quantity"))
        .order_by(first, second, "product__name", "product_id")
    )

    measured: list[int] = [(r["qty"] if metric == "antal" else r["total"]) or 0 for r in rows]
    whole = sum(measured)
    return [
        ProductTotal(
            product_id=r["product_id"],
            name=r["product__name"],
            color=product_color(rank),
            total_ore=r["total"] or 0,
            quantity=r["qty"] or 0,
            share_pct=round(100 * measured[rank] / whole, 1) if whole else 0.0,
        )
        for rank, r in enumerate(rows)
    ]


def stacks(
    items: QuerySet[TransactionItem],
    buckets: list[Bucket],
    interval: str,
    ranked: list[ProductTotal],
    metric: str,
) -> list[Stack]:
    """The stacked chart's series: the first STACKED_PRODUCTS of `ranked`, each with its value per
    bucket, then one "Andre" series with the rest of each bucket (left out when nothing is left).
    Andre is the bucket's total minus the named products, so the stack always sums to the bucket. One
    query."""
    by_amount = metric != "antal"
    named = [p["product_id"] for p in ranked[:STACKED_PRODUCTS]]
    rows = (
        items.filter(product_id__in=named)
        .annotate(bucket=Trunc("transaction__created_at", _TRUNC_KIND[interval], output_field=DateField()))
        .values("bucket", "product_id")
        .annotate(total=Sum("price_ore"), qty=Sum("quantity"))
        .order_by()
    )
    starts = [bucket_start(b.start, interval) for b in buckets]
    index = {s: i for i, s in enumerate(starts)}
    values: dict[int, list[int]] = {pid: [0] * len(buckets) for pid in named}
    for r in rows:
        i = index.get(r["bucket"])
        if i is not None:
            values[r["product_id"]][i] = (r["total"] if by_amount else r["qty"]) or 0

    def shown(v: int) -> float:
        return v / 100 if by_amount else v

    out = [
        Stack(
            product_id=p["product_id"],
            name=p["name"],
            color=p["color"],
            values=[shown(v) for v in values[p["product_id"]]],
        )
        for p in ranked[:STACKED_PRODUCTS]
    ]
    rest = [
        (b.total_ore if by_amount else b.quantity) - sum(values[pid][i] for pid in named)
        for i, b in enumerate(buckets)
    ]
    if any(rest):
        out.append(
            Stack(product_id=None, name=OTHER_LABEL, color=OTHER_COLOR, values=[shown(v) for v in rest])
        )
    return out
