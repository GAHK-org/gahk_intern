"""The profile's timeline of rooms, embedsgrupper, rengøring and orlov (#346).

`compress` is pure, so most of this runs without a database; the last tests go through the profile
page to check the view hands it the right rows and the page shows them.
"""

import re
from collections.abc import Callable

import pytest
from django.test import Client
from django.urls import reverse

from core.models import Cleaning, Room, Workgroup
from residents.models import Residency, Resident
from residents.timeline import Month, Period, compress, gantt, residency_timeline

NOW = (2025, 6)


def months(
    start: tuple[int, int],
    n: int,
    room: int | None = 313,
    wg: str | None = "Vicevært",
    cl: str | None = "Køkken",
) -> list[Month]:
    """n consecutive months from `start`, all with the same room, embedsgruppe and rengøring."""
    year, month = start
    out = []
    for _ in range(n):
        out.append(Month(year, month, room, wg, cl))
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return out


def spans(periods: list[Period], kind: str) -> list[tuple[str, str]]:
    return [(p.value, p.span) for p in periods if p.kind == kind]


def test_one_unbroken_stay_is_one_period_per_kind_running_until_now() -> None:
    periods = compress(months((2024, 10), 9), NOW)

    assert spans(periods, "room") == [("313", "okt 2024 – nu")]
    assert spans(periods, "workgroup") == [("Vicevært", "okt 2024 – nu")]
    assert spans(periods, "cleaning") == [("Køkken", "okt 2024 – nu")]
    assert spans(periods, "orlov") == []
    assert all(p.current for p in periods)


def test_a_room_change_splits_the_room_but_not_the_embedsgruppe() -> None:
    periods = compress([*months((2024, 9), 3, room=101), *months((2024, 12), 7, room=313)], NOW)

    assert spans(periods, "room") == [("313", "dec 2024 – nu"), ("101", "sep–nov 2024")]
    assert spans(periods, "workgroup") == [("Vicevært", "sep 2024 – nu")]
    old_room = next(p for p in periods if p.value == "101")
    assert not old_room.current and old_room.months == 3


def test_a_missing_month_is_orlov_and_breaks_every_period() -> None:
    periods = compress([*months((2024, 11), 2), *months((2025, 3), 4)], NOW)

    assert spans(periods, "orlov") == [("", "jan–feb 2025")]
    assert spans(periods, "room") == [("313", "mar 2025 – nu"), ("313", "nov–dec 2024")]


def test_no_orlov_before_moving_in_or_after_moving_out() -> None:
    periods = compress(months((2024, 1), 5), NOW)  # jan–maj 2024, then gone

    assert spans(periods, "orlov") == []
    assert spans(periods, "room") == [("313", "jan–maj 2024")]
    assert not any(p.current for p in periods)


def test_a_month_without_embedsgruppe_or_rengoering_leaves_a_hole_only_there() -> None:
    rows = [*months((2025, 1), 2), *months((2025, 3), 1, wg=None, cl=""), *months((2025, 4), 3)]
    periods = compress(rows, NOW)

    assert spans(periods, "room") == [("313", "jan 2025 – nu")]
    assert spans(periods, "workgroup") == [("Vicevært", "apr 2025 – nu"), ("Vicevært", "jan–feb 2025")]
    assert spans(periods, "cleaning") == [("Køkken", "apr 2025 – nu"), ("Køkken", "jan–feb 2025")]
    assert spans(periods, "orlov") == []


def test_a_list_prepared_for_next_month_is_not_history_yet() -> None:
    periods = compress([*months((2025, 4), 3), *months((2025, 7), 1, room=101)], NOW)

    assert spans(periods, "room") == [("313", "apr 2025 – nu")]


def test_newest_first_and_the_room_leads_within_a_month() -> None:
    periods = compress([*months((2024, 12), 2, wg="AK-gruppen"), *months((2025, 2), 5, room=7)], NOW)

    assert [(p.kind, p.value, p.span) for p in periods] == [
        ("room", "007", "feb 2025 – nu"),
        ("workgroup", "Vicevært", "feb 2025 – nu"),
        ("room", "313", "dec 2024 – jan 2025"),
        ("workgroup", "AK-gruppen", "dec 2024 – jan 2025"),
        ("cleaning", "Køkken", "dec 2024 – nu"),  # the same rengøring straight through
    ]


@pytest.mark.parametrize(
    ("start", "end", "current", "expected"),
    [
        ((2025, 5), (2025, 5), False, "maj 2025"),
        ((2025, 3), (2025, 8), False, "mar–aug 2025"),
        ((2024, 11), (2025, 2), False, "nov 2024 – feb 2025"),
        ((2024, 10), (2025, 6), True, "okt 2024 – nu"),
    ],
)
def test_span_labels(start: tuple[int, int], end: tuple[int, int], current: bool, expected: str) -> None:
    index = lambda y, m: y * 12 + m - 1  # noqa: E731
    assert Period("room", "313", index(*start), index(*end), current).span == expected


# ------------------------------------------------------------------- through the database and page


@pytest.fixture
def places(db: None) -> tuple[Room, Room, Workgroup, Cleaning]:
    a = Room.objects.create(legacy_index=900, number=901, floor="9. sal", side="mod gaden")
    b = Room.objects.create(legacy_index=901, number=902, floor="9. sal", side="mod gården")
    wg = Workgroup.objects.create(name="Tidslinjegruppen")
    cl = Cleaning.objects.create(name="Tidslinjegangen")
    return a, b, wg, cl


def _stay(resident: Resident, room: Room, wg: Workgroup, cl: Cleaning, period: list[tuple[int, int]]) -> None:
    for year, month in period:
        Residency.objects.create(
            resident=resident, room=room, workgroup=wg, cleaning=cl, year=year, month=month
        )


def test_the_queryset_helper_reads_only_the_rows_it_is_given(
    make_resident: Callable[..., Resident], places: tuple[Room, Room, Workgroup, Cleaning]
) -> None:
    a, b, wg, cl = places
    bente = make_resident(email="bente@gahk.dk")
    other = make_resident(email="other@gahk.dk")
    _stay(bente, a, wg, cl, [(2025, 1), (2025, 2)])
    _stay(bente, b, wg, cl, [(2025, 5), (2025, 6)])
    _stay(other, a, wg, cl, [(2025, 3), (2025, 4), (2025, 5), (2025, 6)])

    periods = residency_timeline(Residency.objects.filter(resident=bente), NOW)

    assert spans(periods, "room") == [("902", "maj 2025 – nu"), ("901", "jan–feb 2025")]
    assert spans(periods, "orlov") == [("", "mar–apr 2025")]


def test_the_profile_shows_the_timeline_to_another_member(
    make_resident: Callable[..., Resident], places: tuple[Room, Room, Workgroup, Cleaning]
) -> None:
    from residents.models import active_period

    a, b, wg, cl = places
    bente = make_resident(email="bente@gahk.dk")
    viewer = make_resident(email="viewer@gahk.dk")
    year, month = active_period()
    prev = (year, month - 1) if month > 1 else (year - 1, 12)
    _stay(bente, a, wg, cl, [prev])
    _stay(bente, b, wg, cl, [(year, month)])

    client = Client()
    client.force_login(viewer)
    body = client.get(reverse("resident_profile", args=[bente.pk])).content.decode()

    assert "Tidslinje" in body
    assert "<strong>902</strong>" in body and "<strong>901</strong>" in body
    assert "<strong>Tidslinjegruppen</strong>" in body and "<strong>Tidslinjegangen</strong>" in body
    assert "– nu" in body
    assert 'class="gantt"' in body and "gantt-bar is-room is-current" in body
    # Positions are written for CSS, never localized to a Danish decimal comma.
    assert re.search(r"left:[\d.]+%;width:[\d.]+%", body) and not re.search(r"(left|width):\d+,\d", body)


def test_no_timeline_card_without_any_alumneliste_months(make_resident: Callable[..., Resident]) -> None:
    newcomer = make_resident(email="ny@gahk.dk")
    client = Client()
    client.force_login(newcomer)

    assert "Tidslinje" not in client.get(reverse("resident_profile", args=[newcomer.pk])).content.decode()


def test_gantt_puts_one_lane_per_kind_in_order_with_bars_oldest_first() -> None:
    periods = compress([*months((2023, 1), 12, room=101), *months((2024, 2), 17, room=313, cl=None)], NOW)
    chart = gantt(periods)
    assert chart is not None

    assert [lane.kind for lane in chart.lanes] == ["room", "workgroup", "cleaning", "orlov"]
    assert [bar.label for bar in chart.lanes[0].bars] == ["101", "313"]
    assert chart.lanes[3].bars[0].label == "Orlov"
    assert chart.months == 30 and chart.current
    first, last = chart.lanes[0].bars
    assert first.left == 0 and first.width == pytest.approx(40)
    assert last.left + last.width == pytest.approx(100)
    assert first.title == "Værelse 101 · jan–dec 2023 · 12 md."
    assert last.title == "Værelse 313 · feb 2024 – nu"
    assert [(t.label, t.left) for t in chart.ticks] == [("2023", 0), ("2024", 40), ("2025", 80)]


def test_gantt_shows_at_least_a_year_and_names_the_first_month() -> None:
    chart = gantt(compress(months((2025, 5), 2), NOW))
    assert chart is not None

    assert chart.months == 12
    bar = chart.lanes[0].bars[0]
    assert bar.left == pytest.approx(10 * 100 / 12, abs=0.001) and bar.left + bar.width == pytest.approx(100)
    assert [t.label for t in chart.ticks] == ["jul 2024", "2025"]


def test_gantt_of_a_resident_who_moved_out_ends_at_the_last_month_without_now() -> None:
    chart = gantt(compress(months((2023, 3), 14), NOW))
    assert chart is not None

    assert not chart.current
    assert chart.lanes[0].bars[0].left + chart.lanes[0].bars[0].width == pytest.approx(100)
    # "mar 2023" would sit under "2024" only if January were close; here it is far enough away.
    assert [t.label for t in chart.ticks] == ["mar 2023", "2024"]


def test_no_gantt_without_periods() -> None:
    assert gantt([]) is None
