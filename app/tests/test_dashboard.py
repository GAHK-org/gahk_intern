"""The dashboard's RSVP strip, pinned posts and Den Hurtige blocks (GitHub #155, #541), and what the
page costs in queries as the data behind it grows."""

import datetime
from collections.abc import Callable

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from den_hurtige.models import QuickPost
from events import services
from events.models import Event, Rsvp, Visibility
from opslagstavle.models import Notice
from residents.models import Resident

DASHBOARD = "/"


@pytest.fixture
def beboer(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="beboer@gahk.dk", first_name="Bente")


@pytest.fixture
def other(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="mette@gahk.dk", first_name="Mette")


def make_event(organiser: Resident, *, days: float = 3, **extra: object) -> Event:
    defaults: dict = {
        "title": "Generalforsamling",
        "visibility": Visibility.AABENT,
        "starts_at": (timezone.now() + datetime.timedelta(days=days)).replace(second=0, microsecond=0),
    }
    defaults.update(extra)
    return Event.objects.create(organiser=organiser, **defaults)


def dashboard(client: Client, resident: Resident) -> str:
    client.force_login(resident)
    response = client.get(DASHBOARD)
    assert response.status_code == 200
    return response.content.decode()


# --- the RSVP strip ------------------------------------------------------------------------------


@pytest.mark.django_db
def test_an_unanswered_event_says_so_with_the_deadline_and_offers_ja_nej(
    client: Client, beboer: Resident, other: Resident
) -> None:
    deadline = timezone.localtime(timezone.now() + datetime.timedelta(days=2)).replace(
        hour=18, minute=0, second=0, microsecond=0
    )
    event = make_event(other, days=4, rsvp_deadline_at=deadline)

    body = dashboard(client, beboer)

    weekday = ["mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag"][deadline.weekday()]
    assert "Du har ikke svaret" in body
    assert f"svarfrist {weekday} kl. 18.00" in body
    assert f'hx-post="{reverse("events:answer", args=[event.pk])}"' in body
    assert 'name="panel" value="forside"' in body


@pytest.mark.django_db
def test_a_deadline_more_than_a_week_out_is_named_by_date(
    client: Client, beboer: Resident, other: Resident
) -> None:
    deadline = timezone.localtime(timezone.now() + datetime.timedelta(days=20)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    make_event(other, days=30, rsvp_deadline_at=deadline)

    body = dashboard(client, beboer)

    assert f"svarfrist {deadline.day}. " in body


@pytest.mark.django_db
def test_answering_from_the_dashboard_updates_the_strip_and_the_events_list(
    client: Client, beboer: Resident, other: Resident
) -> None:
    event = make_event(other)
    client.force_login(beboer)

    response = client.post(reverse("events:answer", args=[event.pk]), {"svar": "ja", "panel": "forside"})

    strip = response.content.decode()
    assert response.status_code == 200
    assert f'id="agenda-rsvp-{event.pk}"' in strip
    assert "Du kommer" in strip
    assert "rsvp-panel" not in strip  # the dashboard strip, not the event page's panel
    assert Rsvp.objects.get(event=event, resident=beboer).answer == "ja"

    assert "Du kommer" in dashboard(client, beboer)
    assert "Du kommer" in client.get(reverse("events:index")).content.decode()


@pytest.mark.django_db
def test_the_event_page_still_gets_its_own_panel(client: Client, beboer: Resident, other: Resident) -> None:
    event = make_event(other)
    client.force_login(beboer)

    body = client.post(reverse("events:answer", args=[event.pk]), {"svar": "ja"}).content.decode()

    assert "rsvp-panel" in body
    assert "agenda-rsvp" not in body


@pytest.mark.django_db
def test_a_full_event_offers_the_venteliste_and_says_where_you_are(
    client: Client, beboer: Resident, other: Resident
) -> None:
    event = make_event(other, capacity=1)
    services.set_answer(event.pk, other, "ja")

    assert ">Venteliste</button>" in dashboard(client, beboer)

    services.set_answer(event.pk, beboer, "ja")
    assert "På venteliste" in dashboard(client, beboer)

    services.set_answer(event.pk, beboer, "nej")
    assert "Du kan ikke" in dashboard(client, beboer)


@pytest.mark.django_db
def test_no_buttons_once_answers_are_closed_and_no_strip_on_a_cancelled_event(
    client: Client, beboer: Resident, other: Resident
) -> None:
    make_event(other, title="Lukket", rsvp_deadline_at=timezone.now() - datetime.timedelta(hours=1))
    make_event(other, title="Aflyst fest", cancelled_at=timezone.now())

    body = dashboard(client, beboer)

    assert "Lukket" in body and "Aflyst fest" in body
    assert body.count("Du har ikke svaret") == 1  # Lukket only; nothing under the cancelled one
    assert "svarfristen er udløbet" in body
    assert "agenda-rsvp-actions" not in body


@pytest.mark.django_db
def test_my_state_reads_only_the_prefetch(beboer: Resident, other: Resident) -> None:
    """No query, not even a SAVEPOINT: the dashboard calls it once per row."""
    event = make_event(other)
    services.set_answer(event.pk, beboer, "ja")
    prefetched = Event.objects.prefetch_related("rsvps").get(pk=event.pk)

    with CaptureQueriesContext(connection) as queries:
        assert services.my_state(prefetched, beboer) == "kommer"
    assert len(queries) == 0


# --- pinned posts ----------------------------------------------------------------------------------


@pytest.mark.django_db
def test_pinned_posts_show_newest_pin_first_capped_at_three(client: Client, beboer: Resident) -> None:
    now = timezone.now()
    for i in range(4):
        Notice.objects.create(
            author=beboer, body=f"**Fastgjort {i}**", pinned_at=now - datetime.timedelta(hours=10 - i)
        )
    Notice.objects.create(author=beboer, body="Ikke fastgjort")

    body = dashboard(client, beboer)

    assert "Fastgjort på opslagstavlen" in body
    assert "Fastgjort 3" in body and "Fastgjort 2" in body and "Fastgjort 1" in body
    assert "Fastgjort 0" not in body  # the oldest pin, past the cap
    assert "**" not in body.split("Fastgjort på opslagstavlen")[1].split("</ul>")[0]  # Markdown stripped
    assert "Ikke fastgjort" not in body
    assert body.index("Fastgjort 3") < body.index("Fastgjort 1")


@pytest.mark.django_db
def test_no_pinned_block_when_nothing_is_pinned(client: Client, beboer: Resident) -> None:
    Notice.objects.create(author=beboer, body="Bare et opslag")

    assert "Fastgjort på opslagstavlen" not in dashboard(client, beboer)


# --- Den Hurtige -----------------------------------------------------------------------------------


@pytest.mark.django_db
def test_the_latest_three_live_messages_in_den_hurtige(
    client: Client, beboer: Resident, other: Resident
) -> None:
    for i in range(4):
        post = QuickPost.objects.create(author=other, content=f"Besked {i}")
        QuickPost.objects.filter(pk=post.pk).update(
            created_at=timezone.now() - datetime.timedelta(minutes=10 - i)
        )
    QuickPost.objects.create(author=other, content="Slettet besked", deleted_at=timezone.now())
    QuickPost.objects.create(
        author=other, content="Udløbet besked", expires_at=timezone.now() - datetime.timedelta(minutes=1)
    )
    QuickPost.objects.create(author=other, content="I en anden kanal", channel="tv-rezz")

    body = dashboard(client, beboer)

    assert "Besked 3" in body and "Besked 2" in body and "Besked 1" in body
    assert "Besked 0" not in body
    assert body.index("Besked 3") < body.index("Besked 1")  # newest first
    for hidden in ("Slettet besked", "Udløbet besked", "I en anden kanal"):
        assert hidden not in body


@pytest.mark.django_db
def test_a_quiet_den_hurtige_says_so(client: Client, beboer: Resident) -> None:
    assert "Stille lige nu." in dashboard(client, beboer)


# --- query count -----------------------------------------------------------------------------------


def _count_dashboard_queries(client: Client, resident: Resident) -> int:
    client.force_login(resident)
    client.get(DASHBOARD)  # warm anything cached per process (sessions, rollout lookups)
    with CaptureQueriesContext(connection) as queries:
        assert client.get(DASHBOARD).status_code == 200
    return len(queries)


@pytest.mark.django_db
def test_the_dashboard_costs_the_same_queries_however_much_is_on_it(
    client: Client, beboer: Resident, make_resident: Callable[..., Resident]
) -> None:
    """The new blocks are one query each and the strip reads a prefetch, so more events, answers,
    pins and messages must not add a single query — and the total stays under a fixed ceiling."""
    organiser = make_resident(email="org@gahk.dk")
    make_event(organiser)
    baseline = _count_dashboard_queries(client, beboer)

    others = [make_resident(email=f"r{i}@gahk.dk") for i in range(8)]
    for day in range(6):
        event = make_event(organiser, days=day + 1, capacity=3, title=f"Begivenhed {day}")
        for resident in others:
            services.set_answer(event.pk, resident, "ja")
        services.set_answer(event.pk, beboer, "nej" if day % 2 else "ja")
    for i in range(5):
        Notice.objects.create(author=organiser, body=f"Opslag {i}", pinned_at=timezone.now())
    for i in range(10):
        QuickPost.objects.create(author=others[i % len(others)], content=f"Besked {i}")

    loaded = _count_dashboard_queries(client, beboer)

    assert loaded == baseline
    assert loaded <= 20, f"the dashboard ran {loaded} queries"
