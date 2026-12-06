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
TOP_PRODUCTS = 10

_MONTHS = ("jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec")


class Totals(TypedDict):
    total_ore: int
    quantity: int
    sales: int


class TopProduct(TypedDict):
    product_id: int
    name: str
    total_ore: int
    quantity: int
    share_pct: float  # of the period's total amount
    bar_pct: float  # of the best seller's amount: the bar's width, so the top row fills it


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

    With nothing (or nonsense) asked for, pick what reads well for the range: days up to two months,
    weeks up to two years, months beyond. An interval that would draw more than MAX_BUCKETS bars is
    coarsened to the next one that fits."""
    days = (end - start).days + 1
    if requested not in INTERVALS:
        return (DAY if days <= 62 else WEEK if days <= 731 else MONTH), False
    chosen = requested
    for interval in INTERVALS[INTERVALS.index(requested) :]:
        chosen = interval
        if len(bucket_starts(start, end, interval)) <= MAX_BUCKETS:
            break
    return chosen, chosen != requested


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


def top_products(
    items: QuerySet[TransactionItem], period_total_ore: int, limit: int = TOP_PRODUCTS
) -> list[TopProduct]:
    """The best sellers by amount (ties by name). Grouped by product id, not name: two products that
    happen to share a name are still two rows."""
    rows = list(
        items.values("product_id", "product__name")
        .annotate(total=Sum("price_ore"), qty=Sum("quantity"))
        .order_by("-total", "product__name", "product_id")[:limit]
    )
    best = (rows[0]["total"] or 0) if rows else 0
    return [
        TopProduct(
            product_id=r["product_id"],
            name=r["product__name"],
            total_ore=r["total"] or 0,
            quantity=r["qty"] or 0,
            share_pct=round(100 * (r["total"] or 0) / period_total_ore, 1) if period_total_ore else 0.0,
            bar_pct=round(100 * (r["total"] or 0) / best, 1) if best else 0.0,
        )
        for r in rows
    ]
