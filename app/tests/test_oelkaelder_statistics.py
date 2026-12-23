"""Ølkælder sales statistics (GitHub #561): /oelkaelder/statistik."""

from collections.abc import Callable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from oelkaelder import statistics as stats
from oelkaelder.models import Product, Shopper, Transaction, TransactionItem
from oelkaelder.services import record_purchase, void_purchase

STATS = "oelkaelder:statistics"
CPH = ZoneInfo("Europe/Copenhagen")


def _oek(make_resident: Callable) -> Client:
    c = Client()
    c.force_login(make_resident(email="oek-stats@gahk.dk", roles=("oelkaelder",)))
    return c


@pytest.fixture
def shop(make_resident: Callable) -> dict:
    shopper = Shopper.objects.create(resident=make_resident(email="buyer@gahk.dk"))
    return {
        "shopper": shopper,
        "beer": Product.objects.create(name="Fadøl", price_ore=1050),
        "cola": Product.objects.create(name="Cola", price_ore=800),
        "chips": Product.objects.create(name="Chips", price_ore=1500, active=False),
    }


def _sell(shop: dict, when: datetime, **qty: int) -> Transaction:
    """One basket through the real till service, then moved to `when` (a Copenhagen wall-clock time)."""
    lines = [{"product": shop[name].pk, "mode": "fixed", "qty": n} for name, n in qty.items()]
    if "chips" in qty:  # out of the till now, but it was sold back then
        Product.objects.filter(pk=shop["chips"].pk).update(active=True)
    txn = record_purchase([shop["shopper"].pk], lines)
    Product.objects.filter(pk=shop["chips"].pk).update(active=False)
    Transaction.objects.filter(pk=txn.pk).update(created_at=when.replace(tzinfo=CPH))
    return txn


@pytest.fixture
def march(shop: dict) -> dict:
    """A month of sales, including a voided one and one outside the range."""
    _sell(shop, datetime(2026, 3, 2, 20, 0), beer=3, cola=1)  # Monday, week 10
    _sell(shop, datetime(2026, 3, 2, 23, 30), beer=1)
    _sell(shop, datetime(2026, 3, 9, 0, 30), cola=2, chips=1)  # just after midnight: Monday the 9th
    _sell(shop, datetime(2026, 3, 31, 22, 0), beer=2)
    voided = _sell(shop, datetime(2026, 3, 10, 21, 0), beer=10)
    void_purchase(voided.pk, "test")
    _sell(shop, datetime(2026, 4, 1, 1, 0), beer=5)  # outside March
    _sell(shop, datetime(2026, 2, 28, 23, 59), beer=5)  # outside March
    return shop


MARCH = {"start": "2026-03-01", "end": "2026-03-31"}


def _report_rows(c: Client, params: dict) -> dict[str, tuple[int, int]]:
    """report_sales as {product: (qty, øre)}, parsed from its own on-screen data."""
    data = c.get(reverse("oelkaelder:report_sales"), params).context["data"]
    return {name: (int(qty), round(float(amount.replace(",", ".")) * 100)) for name, qty, amount in data}


# ---- access ----


@pytest.mark.django_db
def test_needs_the_oelkaelder_role(make_resident: Callable) -> None:
    assert Client().get(reverse(STATS)).status_code == 302  # to login
    c = Client()
    c.force_login(make_resident(email="plain@gahk.dk"))
    assert c.get(reverse(STATS)).status_code == 403
    assert _oek(make_resident).get(reverse(STATS)).status_code == 200


@pytest.mark.django_db
def test_admin_page_links_to_it(make_resident: Callable) -> None:
    html = _oek(make_resident).get(reverse("oelkaelder:admin")).content.decode()
    assert reverse(STATS) in html
    assert reverse(STATS) == "/oelkaelder/statistik"


# ---- the totals match the Salgsrapport ----


@pytest.mark.django_db
def test_totals_match_report_sales_for_the_same_range(make_resident: Callable, march: dict) -> None:
    c = _oek(make_resident)
    report = _report_rows(c, MARCH)
    ctx = c.get(reverse(STATS), MARCH).context

    assert report == {"Fadøl": (6, 6300), "Cola": (3, 2400), "Chips": (1, 1500)}
    assert ctx["totals"]["total_ore"] == sum(ore for _, ore in report.values()) == 10200
    assert ctx["totals"]["quantity"] == sum(q for q, _ in report.values()) == 10
    assert ctx["totals"]["sales"] == 4  # the voided basket is not a sale
    assert sum(b.total_ore for b in ctx["buckets"]) == 10200
    assert {p["name"]: (p["quantity"], p["total_ore"]) for p in ctx["product_rows"]} == report
    pie = {p["name"]: (p["quantity"], round(p["amount"] * 100)) for p in ctx["chart"]["products"]}
    assert pie == report


@pytest.mark.django_db
def test_totals_match_report_sales_on_every_range(make_resident: Callable, march: dict) -> None:
    """Not only March: an open-ended range, one day, and a range with nothing in it."""
    c = _oek(make_resident)
    for params in (
        {"start": "2000-01-01", "end": "2100-01-01"},
        {"start": "2026-03-02", "end": "2026-03-02"},
        {"start": "2025-01-01", "end": "2025-01-31"},
    ):
        report = _report_rows(c, params)
        ctx = c.get(reverse(STATS), params).context
        assert ctx["totals"]["total_ore"] == sum(ore for _, ore in report.values()), params
        assert ctx["totals"]["quantity"] == sum(q for q, _ in report.values()), params


@pytest.mark.django_db
def test_product_filter_matches_that_products_report_row(make_resident: Callable, march: dict) -> None:
    c = _oek(make_resident)
    ctx = c.get(reverse(STATS), {**MARCH, "vare": march["cola"].pk}).context
    assert ctx["product"] == march["cola"]
    assert (ctx["totals"]["quantity"], ctx["totals"]["total_ore"]) == _report_rows(c, MARCH)["Cola"]
    assert ctx["totals"]["sales"] == 2
    assert ctx["product_rows"] == []  # one product: no pie or ranking to show
    assert [st["name"] for st in ctx["chart"]["stacks"]] == ["Cola"]


@pytest.mark.django_db
def test_unknown_product_falls_back_to_all(make_resident: Callable, march: dict) -> None:
    ctx = _oek(make_resident).get(reverse(STATS), {**MARCH, "vare": "999999"}).context
    assert ctx["product"] is None
    assert ctx["totals"]["total_ore"] == 10200


# ---- buckets ----


@pytest.mark.django_db
def test_days_are_copenhagen_days_and_empty_days_are_zero(make_resident: Callable, march: dict) -> None:
    ctx = _oek(make_resident).get(reverse(STATS), {**MARCH, "interval": "dag"}).context
    days = {b.start: b for b in ctx["buckets"]}

    assert len(ctx["buckets"]) == 31
    assert days[date(2026, 3, 2)].total_ore == 3 * 1050 + 800 + 1050  # 20:00 and 23:30 the same evening
    assert days[date(2026, 3, 2)].sales == 2
    assert days[date(2026, 3, 9)].total_ore == 2 * 800 + 1500  # 00:30 local is the 9th, not the 8th (UTC)
    assert days[date(2026, 3, 8)].total_ore == 0
    assert days[date(2026, 3, 10)].total_ore == 0  # voided
    assert ctx["chart"]["labels"][0] == "1. mar"
    assert ctx["chart"]["amounts"][1] == 50.0


@pytest.mark.django_db
def test_weeks_start_monday_and_are_clipped_to_the_range(make_resident: Callable, march: dict) -> None:
    ctx = _oek(make_resident).get(reverse(STATS), {**MARCH, "interval": "uge"}).context
    weeks = ctx["buckets"]

    assert [w.start for w in weeks] == [
        date(2026, 3, 1),  # Sunday: the Monday-started week 9 clipped to the range
        date(2026, 3, 2),
        date(2026, 3, 9),
        date(2026, 3, 16),
        date(2026, 3, 23),
        date(2026, 3, 30),
    ]
    assert weeks[0].total_ore == 0  # 28 Feb is outside the range, though in the same week
    assert weeks[1].label == "uge 10"
    assert weeks[1].total_ore == 3 * 1050 + 800 + 1050
    assert weeks[2].total_ore == 2 * 800 + 1500
    assert weeks[-1].end == date(2026, 3, 31)
    assert weeks[-1].total_ore == 2 * 1050  # 1 April is outside
    assert weeks[-1].period == "Uge 14 2026 (30. mar–31. mar 2026)"


@pytest.mark.django_db
def test_months(make_resident: Callable, march: dict) -> None:
    ctx = (
        _oek(make_resident)
        .get(reverse(STATS), {"start": "2026-02-01", "end": "2026-04-30", "interval": "maaned"})
        .context
    )
    assert [(b.label, b.total_ore) for b in ctx["buckets"]] == [
        ("feb 2026", 5 * 1050),
        ("mar 2026", 10200),
        ("apr 2026", 5 * 1050),
    ]
    assert ctx["buckets"][1].period == "Mar 2026"


def test_interval_defaults_to_day_and_coarsens_quietly() -> None:
    d = date(2026, 1, 1)
    assert stats.choose_interval(d, d + timedelta(days=30), "") == (stats.DAY, False)
    assert stats.choose_interval(d, d + timedelta(days=100), "") == (stats.DAY, False)
    assert stats.choose_interval(d, d + timedelta(days=200), "bogus") == (stats.WEEK, False)
    assert stats.choose_interval(d, d + timedelta(days=1500), "") == (stats.MONTH, False)


def test_too_many_bars_coarsens_the_interval() -> None:
    d = date(2020, 1, 1)
    assert stats.choose_interval(d, d + timedelta(days=365), stats.DAY) == (stats.WEEK, True)
    assert stats.choose_interval(d, d + timedelta(days=3650), stats.DAY) == (stats.MONTH, True)
    assert stats.choose_interval(d, d + timedelta(days=60), stats.DAY) == (stats.DAY, False)


@pytest.mark.django_db
def test_coarsening_is_said_on_the_page(make_resident: Callable, march: dict) -> None:
    html = (
        _oek(make_resident)
        .get(reverse(STATS), {"start": "2020-01-01", "end": "2026-12-31", "interval": "dag"})
        .content.decode()
    )
    assert "for lang til at vise pr. dag" in html


# ---- page ----


@pytest.mark.django_db
def test_defaults_are_count_per_day_for_the_last_30_days(make_resident: Callable, shop: dict) -> None:
    ctx = _oek(make_resident).get(reverse(STATS)).context
    today = date.today()
    assert (ctx["metric"], ctx["interval"]) == ("antal", stats.DAY)
    assert ctx["end"] - ctx["start"] == timedelta(days=29)
    assert ctx["end"] in (today, today - timedelta(days=1), today + timedelta(days=1))  # UTC vs CPH


@pytest.mark.django_db
def test_products_are_ranked_by_the_shown_metric(make_resident: Callable, march: dict) -> None:
    c = _oek(make_resident)
    _sell(march, datetime(2026, 3, 20, 20, 0), cola=4)  # Cola: 7 sold for 56 kr; Fadøl: 6 for 63 kr
    by_count = c.get(reverse(STATS), MARCH).context["product_rows"]
    assert [p["name"] for p in by_count] == ["Cola", "Fadøl", "Chips"]
    assert by_count[0]["share_pct"] == round(100 * 7 / 14, 1)
    by_amount = c.get(reverse(STATS), {**MARCH, "vis": "beloeb"}).context["product_rows"]
    assert [p["name"] for p in by_amount] == ["Fadøl", "Cola", "Chips"]
    assert by_amount[0]["share_pct"] == round(100 * 6300 / 13400, 1)


@pytest.mark.django_db
def test_stack_names_the_top_nine_and_folds_the_rest_into_andre(make_resident: Callable, march: dict) -> None:
    for i in range(10):  # ten more products, each sold once, (i + 1) at a time, on the 15th
        march[f"p{i}"] = Product.objects.create(name=f"Vare {i:02}", price_ore=100)
        _sell(march, datetime(2026, 3, 15, 20, 0), **{f"p{i}": i + 1})
    c = _oek(make_resident)
    for metric, value in (("antal", lambda b: b.quantity), ("beloeb", lambda b: b.total_ore / 100)):
        ctx = c.get(reverse(STATS), {**MARCH, "vis": metric}).context
        chart = ctx["chart"]
        names = [st["name"] for st in chart["stacks"]]
        assert len(names) == 10 and names[-1] == "Andre"
        assert names[:9] == [p["name"] for p in ctx["product_rows"][:9]]
        assert len({st["color"] for st in chart["stacks"]}) == 10  # ten distinct colours
        for i, b in enumerate(ctx["buckets"]):  # every bar adds up to its bucket's total
            assert sum(st["values"][i] for st in chart["stacks"]) == pytest.approx(value(b))
        # the pie has every product sold, and no Andre slice
        assert [p["name"] for p in chart["products"]] == [p["name"] for p in ctx["product_rows"]]
        assert len(chart["products"]) == 13 and "Andre" not in [p["name"] for p in chart["products"]]
        assert [p["color"] for p in chart["products"][:9]] == [st["color"] for st in chart["stacks"][:9]]


@pytest.mark.django_db
def test_no_andre_when_nine_or_fewer_products(make_resident: Callable, march: dict) -> None:
    stacks = _oek(make_resident).get(reverse(STATS), MARCH).context["chart"]["stacks"]
    assert [st["name"] for st in stacks] == ["Fadøl", "Cola", "Chips"]
    assert stacks[0]["values"][1] == 4  # 2 March: 3 + 1 Fadøl


@pytest.mark.django_db
def test_page_renders_tiles_chart_and_table(make_resident: Callable, march: dict) -> None:
    html = _oek(make_resident).get(reverse(STATS), MARCH).content.decode()
    assert "102,00 kr" in html  # Salg i alt
    assert 'id="oel-stats-data"' in html
    assert 'id="chart-oel-sales"' in html
    assert 'id="chart-oel-products"' in html  # the pie
    assert "data-oel-stats-filters" in html  # the filters apply on change
    assert "Vis som tabel" in html
    assert "Chips (ikke i tillen)" in html  # inactive products can still be picked
    assert f"{reverse('oelkaelder:report_sales')}?start=2026-03-01&amp;end=2026-03-31" in html


@pytest.mark.django_db
def test_empty_period(make_resident: Callable, shop: dict) -> None:
    resp = _oek(make_resident).get(reverse(STATS), MARCH)
    assert resp.context["buckets"] == []
    assert "Ingen salg i perioden." in resp.content.decode()
    assert 'id="chart-oel-sales"' not in resp.content.decode()


@pytest.mark.django_db
def test_reversed_range_is_swapped(make_resident: Callable, march: dict) -> None:
    ctx = _oek(make_resident).get(reverse(STATS), {"start": "2026-03-31", "end": "2026-03-01"}).context
    assert (ctx["start"], ctx["end"]) == (date(2026, 3, 1), date(2026, 3, 31))
    assert ctx["totals"]["total_ore"] == 10200


@pytest.mark.django_db
def test_query_count_does_not_grow_with_the_data(make_resident: Callable, march: dict) -> None:
    c = _oek(make_resident)
    c.get(reverse(STATS), MARCH)  # warm the session/auth caches
    with CaptureQueriesContext(connection) as few:
        c.get(reverse(STATS), MARCH)
    for day in range(1, 28):
        _sell(march, datetime(2026, 3, day, 18, 0), beer=1, cola=1)
    with CaptureQueriesContext(connection) as many:
        c.get(reverse(STATS), MARCH)
    assert len(many) == len(few)
    assert TransactionItem.objects.count() > 50
