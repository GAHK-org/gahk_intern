"""The worker-jobs calendar (residents.schedule_calendar): Beat's periodic tasks laid out over a week.

The times are checked against Celery's own arithmetic (views_admin._next_run, which asks the
crontab when it is due next, the way Beat does) as well as against hand-written expectations, so
the calendar cannot drift from what Beat really does — least of all around the clock changes.
"""

from collections.abc import Callable
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django_celery_beat.models import (
    ClockedSchedule,
    CrontabSchedule,
    IntervalSchedule,
    PeriodicTask,
    SolarSchedule,
)

from residents import schedule_calendar
from residents.models import Resident, Role
from residents.views_admin import _next_run, _plan

LOCAL = ZoneInfo(settings.TIME_ZONE)
TASK = "core.tasks.purge_expired"


@pytest.fixture(autouse=True)
def _no_other_schedules(db: None) -> None:
    PeriodicTask.objects.all().delete()


def _cron(name: str = "Nightly purge", zone: str = settings.TIME_ZONE, **fields: str) -> PeriodicTask:
    crontab = CrontabSchedule.objects.create(timezone=zone, **fields)
    return PeriodicTask.objects.create(name=name, task=TASK, crontab=crontab)


def _local(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=LOCAL)  # type: ignore[misc]


def _week(day: date, now: datetime | None = None) -> schedule_calendar.Calendar:
    return schedule_calendar.build(day, now or _local(day.year, day.month, day.day, 12), _plan)


def _times(calendar: schedule_calendar.Calendar, title: str) -> list[str]:
    return [
        f"{occurrence.at:%Y-%m-%d %H:%M}"
        for day in calendar.days
        for row in day.rows
        if row.entry.title == title
        for occurrence in row.times
    ]


def _celery_times(task: PeriodicTask, start: datetime, end: datetime) -> list[str]:
    """Beat's own sequence: from a run at `start`, ask Celery for the next one, and so on."""
    times = []
    at = start
    while True:
        task.last_run_at = at
        at = _next_run(task, at)
        if at >= end:
            return times
        times.append(f"{at.astimezone(LOCAL):%Y-%m-%d %H:%M}")


# ---- times ----


def test_a_daily_crontab_appears_once_on_every_day_of_the_week() -> None:
    _cron(minute="20", hour="3")

    calendar = _week(date(2026, 12, 9))  # a Wednesday

    assert calendar.start == date(2026, 12, 7)
    assert [day.date for day in calendar.days] == [date(2026, 12, 7) + timedelta(days=n) for n in range(7)]
    assert _times(calendar, "Nightly purge") == [f"2026-12-{day:02d} 03:20" for day in range(7, 14)]


def test_weekday_counts_sunday_as_zero_like_celery() -> None:
    _cron("Mondays", minute="5", hour="10", day_of_week="1")
    _cron("Sundays", minute="0", hour="17", day_of_week="0")

    calendar = _week(date(2026, 12, 9))

    assert _times(calendar, "Mondays") == ["2026-12-07 10:05"]
    assert _times(calendar, "Sundays") == ["2026-12-13 17:00"]


def test_day_of_month_and_weekday_must_both_match_as_in_celery() -> None:
    # Cron would run on every 1st AND every Monday; Celery only on a 1st that is a Monday.
    task = _cron("First Monday", minute="0", hour="9", day_of_month="1", day_of_week="1")
    start, end = _local(2026, 1, 1), _local(2027, 1, 1)

    found = [o.at.strftime("%Y-%m-%d %H:%M") for o in schedule_calendar.occurrences(task, start, end) or []]

    assert found == ["2026-06-01 09:00"]
    # Compared within summer time: Celery's estimate for a jump of months is an hour off when it
    # crosses a clock change (it adds wall time to the old offset); the calendar keeps the 09:00
    # the schedule asks for.
    summer = _local(2026, 4, 1)
    assert found == _celery_times(task, summer, _local(2026, 10, 1))


@pytest.mark.parametrize(
    ("fields", "week"),
    [
        ({"minute": "1-59/15"}, date(2026, 12, 7)),
        ({"minute": "10", "hour": "4", "day_of_month": "1"}, date(2026, 6, 1)),
        ({"minute": "0", "hour": "5,17", "day_of_week": "1-5"}, date(2026, 12, 7)),
        ({"minute": "0", "hour": "2"}, date(2026, 3, 30)),  # the week after spring forward
        ({"minute": "40", "hour": "2"}, date(2026, 11, 2)),  # the week after autumn back
        ({"minute": "*/15", "hour": "1-3"}, date(2026, 7, 6)),
        ({"minute": "15", "hour": "4", "day_of_week": "6,0"}, date(2026, 12, 28)),  # across New Year
    ],
)
def test_the_week_matches_celerys_own_arithmetic(fields: dict[str, str], week: date) -> None:
    task = _cron(**fields)
    start = _local(week.year, week.month, week.day)
    end = start + timedelta(days=7)

    calendar = _week(week)

    assert _times(calendar, "Nightly purge") == _celery_times(task, start - timedelta(seconds=1), end)


def test_a_time_the_spring_change_skips_is_shown_an_hour_later_and_marked() -> None:
    _cron(minute="30", hour="2")

    calendar = _week(date(2026, 3, 29))  # Sunday 29 March 2026: 02:00 becomes 03:00
    sunday = calendar.days[-1]

    (row,) = sunday.rows
    (occurrence,) = row.times
    assert f"{occurrence.at:%H:%M %Z}" == "03:30 CEST"
    assert occurrence.asked == "02:30"
    assert all(not o.asked for day in calendar.days[:-1] for r in day.rows for o in r.times)
    assert calendar.zone_names == "CET/CEST"
    assert [day.clock_change for day in calendar.days] == [""] * 6 + ["sommertid"]


def test_the_hour_the_autumn_change_repeats_is_sent_once() -> None:
    _cron(minute="*/15", hour="2")

    calendar = _week(date(2026, 10, 25))  # Sunday 25 October 2026: 03:00 becomes 02:00 again

    sunday = calendar.days[-1]
    (row,) = sunday.rows
    assert [f"{o.at:%H:%M %Z}" for o in row.times] == ["02:00 CEST", "02:15 CEST", "02:30 CEST", "02:45 CEST"]
    assert sunday.clock_change == "vintertid"


def test_a_clock_change_day_carries_a_warning(client: Client, make_resident: Callable[..., Resident]) -> None:
    _cron(minute="0", hour="2")
    _admin(client, make_resident)

    html = client.get(reverse("siteadmin:worker_schedule_calendar"), {"dato": "2026-03-25"}).content.decode()

    assert html.count("Uret stilles til sommertid i nat") == 1
    assert "Søndag 29. marts: Uret stilles til sommertid" in html
    assert "(CET/CEST)" in html
    assert ">03:00*<" in html  # Sunday's 02:00 does not exist; Beat's wall-clock reading lands at 03:00
    assert "kl. 02:00 findes ikke denne dag (sommertid), sendes 03:00" in html


def test_a_schedule_in_another_zone_is_shown_in_the_display_zone_on_the_right_day() -> None:
    _cron("UTC late", zone="UTC", minute="30", hour="23", day_of_week="0")  # Sunday 23:30 UTC

    calendar = _week(date(2026, 12, 14))

    # 23:30 UTC on Sunday 13 December is 00:30 on Monday 14 December in Copenhagen.
    assert _times(calendar, "UTC late") == ["2026-12-14 00:30"]
    (row,) = calendar.days[0].rows
    assert row.entry.zone == "UTC"


def test_an_interval_counts_from_the_last_run() -> None:
    every = IntervalSchedule.objects.create(every=2, period=IntervalSchedule.DAYS)
    PeriodicTask.objects.create(
        name="Every other day", task=TASK, interval=every, last_run_at=_local(2026, 12, 6, 13, 15)
    )

    calendar = _week(date(2026, 12, 7))

    assert _times(calendar, "Every other day") == ["2026-12-08 13:15", "2026-12-10 13:15", "2026-12-12 13:15"]
    assert calendar.days[1].rows[0].entry.note == "regnet fra seneste afsendelse"


def test_start_time_and_expires_bound_the_times() -> None:
    task = _cron(minute="0", hour="12")
    task.start_time = _local(2026, 12, 9, 0)
    task.expires = _local(2026, 12, 11, 12)
    task.save()

    calendar = _week(date(2026, 12, 7), now=_local(2026, 12, 7, 8))

    assert _times(calendar, "Nightly purge") == ["2026-12-09 12:00", "2026-12-10 12:00"]


def test_a_clocked_one_off_shows_once_and_then_as_done() -> None:
    clocked = ClockedSchedule.objects.create(clocked_time=_local(2026, 12, 10, 18, 45))
    task = PeriodicTask.objects.create(name="Once", task=TASK, clocked=clocked, one_off=True)

    assert _times(_week(date(2026, 12, 7)), "Once") == ["2026-12-10 18:45"]

    task.total_run_count = 1
    task.last_run_at = _local(2026, 12, 10, 18, 45)
    task.save()
    calendar = _week(date(2026, 12, 7))
    assert _times(calendar, "Once") == []
    assert [(item.entry.title, item.status) for item in calendar.not_shown] == [("Once", "Har kørt")]


# ---- what is not upcoming ----


def test_paused_expired_and_solar_entries_are_listed_apart_and_never_as_upcoming() -> None:
    paused = _cron("Paused", minute="0", hour="4")
    paused.enabled = False
    paused.save()
    expired = _cron("Expired", minute="0", hour="5")
    expired.expires = _local(2026, 12, 1)
    expired.save()
    solar = SolarSchedule.objects.create(event="sunrise", latitude=55.7, longitude=12.5)
    PeriodicTask.objects.create(name="Sunrise", task=TASK, solar=solar)
    _cron("Active", minute="0", hour="6")

    calendar = _week(date(2026, 12, 7), now=_local(2026, 12, 7, 12))

    assert {row.entry.title for day in calendar.days for row in day.rows} == {"Active"}
    assert sorted((item.entry.title, item.status) for item in calendar.not_shown) == [
        ("Expired", "Udløbet"),
        ("Paused", "Sat på pause"),
        ("Sunrise", "Ikke i kalenderen"),
    ]
    assert calendar.scheduled_count == 1


# ---- the page ----


def _admin(client: Client, make_resident: Callable[..., Resident]) -> None:
    client.force_login(make_resident(roles=(Role.ADMINISTRATOR,)))


def test_the_page_shows_names_times_zone_and_the_not_a_history_note(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    _cron(minute="20", hour="3")
    paused = _cron("Paused job", minute="0", hour="4")
    paused.enabled = False
    paused.save()
    _admin(client, make_resident)

    response = client.get(reverse("siteadmin:worker_schedule_calendar"), {"dato": "2026-12-09"})

    assert response.status_code == 200
    html = response.content.decode()
    assert "Uge 50" in html
    assert "Mandag 7. december" in html and "Søndag 13. december" in html
    assert html.count('<span class="wcal-ev-title">Nightly purge</span>') == 7
    assert html.count(">03:20<") == 7
    # Each box sits at its time of day: 03:20 is 200 of the day's 1440 minutes down the column.
    assert html.count("top:13.889%") == 7
    assert "Europe/Copenhagen" in html and "(CET)" in html
    assert "Planlagte tidspunkter, ikke en historik." in html
    assert "ingen garanti" in html
    # The paused one is named with its status, never with a time.
    assert "Paused job" in html and "Sat på pause" in html
    assert '">04:00</time>' not in html
    # Navigation: a week either way, and back to today.
    assert 'href="?visning=uge&amp;dato=2026-11-30"' in html
    assert 'href="?visning=uge&amp;dato=2026-12-14"' in html
    assert f'href="?visning=uge&amp;dato={timezone.localdate():%Y-%m-%d}"' in html
    # Each day's heading opens that day on its own.
    assert 'href="?visning=dag&amp;dato=2026-12-09"' in html


def test_today_is_marked_and_the_default_week_holds_it(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    _admin(client, make_resident)

    html = client.get(reverse("siteadmin:worker_schedule_calendar")).content.decode()

    assert f'id="dag-{timezone.localdate():%Y-%m-%d}"' in html
    assert "is-today" in html and 'aria-current="date"' in html


@pytest.mark.parametrize("value", ["", "not-a-date", "2026-13-01", "0001-01-01"])
def test_a_bad_date_falls_back_to_this_week(
    client: Client, make_resident: Callable[..., Resident], value: str
) -> None:
    _admin(client, make_resident)

    response = client.get(reverse("siteadmin:worker_schedule_calendar"), {"dato": value})

    assert response.status_code == 200
    assert f'id="dag-{timezone.localdate():%Y-%m-%d}"' in response.content.decode()


def test_empty_days_say_so(client: Client, make_resident: Callable[..., Resident]) -> None:
    _cron("Mondays", minute="5", hour="10", day_of_week="1")
    _admin(client, make_resident)

    html = client.get(reverse("siteadmin:worker_schedule_calendar"), {"dato": "2026-12-09"}).content.decode()

    assert html.count("Intet planlagt denne dag.") == 6
    assert html.count('class="wcal-ev ') == 1


def test_an_entry_sent_round_the_clock_is_one_bar_across_the_week_not_hundreds_of_boxes(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    _cron("Every two minutes", minute="*/2")
    _cron("Nightly", minute="0", hour="3")
    _admin(client, make_resident)

    html = client.get(reverse("siteadmin:worker_schedule_calendar"), {"dato": "2026-12-09"}).content.decode()

    assert html.count('class="wcal-bar ') == 1
    assert 'style="grid-column:1 / 8"' in html
    assert "hvert 2. minut" in html and "720 gange i døgnet" in html
    assert html.count('">03:00</time>') == 7  # the quiet one still has its own box on each day
    assert html.count('class="wcal-ev ') == 7


def test_a_run_of_sends_in_part_of_the_day_is_one_tall_box() -> None:
    _cron("Office hours", minute="*/15", hour="8-16")
    calendar = _week(date(2026, 12, 9))

    (block,) = calendar.days[0].blocks
    assert block.is_run and len(block.times) == 36
    assert block.rhythm == "hvert 15. minut"
    assert (block.start, block.end) == (8 * 60, 17 * 60)  # 08:00 to 16:45 plus its step
    assert not calendar.bars


def test_boxes_that_overlap_go_side_by_side_in_lanes() -> None:
    _cron("A", minute="0", hour="3")
    _cron("B", minute="5", hour="3")
    _cron("C", minute="30", hour="3")
    _cron("D", minute="0", hour="9")
    calendar = _week(date(2026, 12, 9))

    lanes = {block.entry.title: (block.lane, block.lanes) for block in calendar.days[0].blocks}
    # A and B overlap and share the width; C starts as B's box ends, so it has the width to itself.
    assert lanes == {"A": (0, 2), "B": (1, 2), "C": (0, 1), "D": (0, 1)}
    b = next(block for block in calendar.days[0].blocks if block.entry.title == "B")
    assert (b.left, b.width) == ("50.000", "50.000")


def test_the_day_view_shows_one_day_and_steps_a_day_at_a_time(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    _cron(minute="20", hour="3")
    _admin(client, make_resident)

    html = client.get(
        reverse("siteadmin:worker_schedule_calendar"), {"visning": "dag", "dato": "2026-12-09"}
    ).content.decode()

    assert html.count('class="wcal-col') == 1
    assert "Onsdag 9. december 2026" in html
    assert 'href="?visning=dag&amp;dato=2026-12-08"' in html
    assert 'href="?visning=dag&amp;dato=2026-12-10"' in html
    assert html.count(">03:20<") == 1


def test_the_now_line_is_drawn_in_todays_column_only() -> None:
    calendar = schedule_calendar.build(date(2026, 12, 9), _local(2026, 12, 9, 12), _plan)
    assert calendar.now_top == "50.000"
    assert _week(date(2026, 12, 9), _local(2026, 12, 20, 12)).now_top == ""


def test_rhythm_in_words() -> None:
    def every(minutes: int, count: int = 4) -> list[schedule_calendar.Occurrence]:
        start = _local(2026, 12, 9)
        return [schedule_calendar.Occurrence(start + timedelta(minutes=minutes * n)) for n in range(count)]

    assert schedule_calendar.rhythm(every(1)) == "hvert minut"
    assert schedule_calendar.rhythm(every(5)) == "hvert 5. minut"
    assert schedule_calendar.rhythm(every(60)) == "hver time"
    assert schedule_calendar.rhythm(every(120)) == "hver 2. time"


def test_the_calendar_is_reached_from_the_worker_jobs_page_and_the_admin_home(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    _admin(client, make_resident)
    url = reverse("siteadmin:worker_schedule_calendar")

    assert url == "/admin/worker-jobs/kalender"
    assert f'href="{url}"' in client.get(reverse("siteadmin:home")).content.decode()
    template = (settings.BASE_DIR / "templates/siteadmin/worker_jobs.html").read_text()
    assert "{% url 'siteadmin:worker_schedule_calendar' %}" in template


def test_reading_the_calendar_changes_no_schedule(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    task = _cron(minute="*/5")
    before = PeriodicTask.objects.values().get(pk=task.pk)
    _admin(client, make_resident)

    client.get(reverse("siteadmin:worker_schedule_calendar"), {"dato": "2026-12-09"})

    assert PeriodicTask.objects.values().get(pk=task.pk) == before
    assert PeriodicTask.objects.count() == 1


# ---- access ----


def test_the_calendar_requires_an_administrator(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    url = reverse("siteadmin:worker_schedule_calendar")

    anonymous = client.get(url)
    assert anonymous.status_code == 302
    assert "/login" in anonymous["Location"] or "login" in anonymous["Location"]

    client.force_login(make_resident())
    assert client.get(url).status_code == 403

    client.force_login(make_resident(email="ak@gahk.dk", roles=(Role.AK,)))
    assert client.get(url).status_code == 403


def test_an_administrator_previewing_as_a_resident_is_refused(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    _admin(client, make_resident)
    session = client.session
    from residents.permissions import PREVIEW_SESSION_KEY

    session[PREVIEW_SESSION_KEY] = []
    session.save()

    assert client.get(reverse("siteadmin:worker_schedule_calendar")).status_code == 403


def test_week_and_day_helpers() -> None:
    today = date(2026, 12, 6)
    assert schedule_calendar.parse_day("2026-02-29", today) == today
    assert schedule_calendar.parse_day("2026-02-28", today) == date(2026, 2, 28)
    assert schedule_calendar.week_start(date(2026, 12, 6)) == date(2026, 11, 30)
    assert schedule_calendar.danish_date(date(2026, 12, 6)) == "søndag 6. december"
