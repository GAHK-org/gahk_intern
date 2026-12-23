"""Drafts of events and posts: what the server's half has to get right (core/drafts.py).

The draft itself lives in the author's browser (frontend/src/drafts.ts). The server says which
form a page is (its scope, on the form) and when a form was SAVED (the gahk-drafts-done meta on the
next page), because a browser cannot tell a successful send from a rejected one. These tests hold
the second half to "only on success": a draft dropped after a failed send is the lost work the whole
feature exists to prevent.
"""

import datetime
from collections.abc import Callable

import pytest
from django.test import Client
from django.utils import timezone

from events import access as events_access
from events.models import Event, Visibility
from opslagstavle import access as board_access
from opslagstavle.models import Category, Notice
from residents.models import Resident

pytestmark = pytest.mark.django_db

EVENTS = "/begivenheder/"
BOARD = "/opslagstavle/"
DONE_META = '<meta name="gahk-drafts-done"'


@pytest.fixture(autouse=True)
def rollout_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both features are behind a trial-group gate for now; drafts are about what outlives it."""
    monkeypatch.setattr(events_access, "ACCESS_ROLES", None)
    monkeypatch.setattr(board_access, "ACCESS_ROLES", None)


@pytest.fixture
def beboer(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="kladde@gahk.dk", first_name="Kim", last_name="Kladde")


@pytest.fixture
def author(client: Client, beboer: Resident) -> Client:
    client.force_login(beboer)
    return client


def _later(days: int = 2) -> str:
    return timezone.localtime(timezone.now() + datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M")


def _done_meta(html: str) -> str:
    start = html.find(DONE_META)
    assert start != -1, "the page does not say any draft is done"
    return html[start : html.find(">", start) + 1]


# ---- the form says which draft it is, and whose ----


def test_the_new_event_form_names_its_draft(author: Client, beboer: Resident) -> None:
    html = author.get(EVENTS + "opret").content.decode()

    assert 'data-draft="events:new"' in html
    assert f'data-draft-user="{beboer.pk}"' in html
    assert "data-draft-bound" not in html


def test_an_edit_form_names_the_event_it_edits(author: Client, beboer: Resident) -> None:
    event = Event.objects.create(
        title="Brunch", organiser=beboer, starts_at=timezone.now() + datetime.timedelta(days=3)
    )

    html = author.get(f"{EVENTS}{event.pk}/rediger").content.decode()

    assert f'data-draft="events:edit:{event.pk}"' in html


def test_the_post_forms_name_their_drafts(author: Client, beboer: Resident) -> None:
    notice = Notice.objects.create(author=beboer, category=Category.NYT, body="Hej")

    assert 'data-draft="opslagstavle:new"' in author.get(BOARD + "opret").content.decode()
    assert (
        f'data-draft="opslagstavle:edit:{notice.pk}"'
        in author.get(f"{BOARD}{notice.pk}/rediger").content.decode()
    )


# ---- saved: the next page says the draft is done ----


def test_a_created_event_clears_its_draft_on_the_next_page(author: Client, beboer: Resident) -> None:
    response = author.post(
        EVENTS + "opret",
        {"title": "Filmaften", "starts_at": _later(), "visibility": Visibility.AABENT},
        follow=True,
    )

    meta = _done_meta(response.content.decode())
    assert 'content="events:new"' in meta
    assert f'data-user="{beboer.pk}"' in meta


def test_an_edited_event_clears_that_events_draft(author: Client, beboer: Resident) -> None:
    event = Event.objects.create(
        title="Brunch", organiser=beboer, starts_at=timezone.now() + datetime.timedelta(days=3)
    )

    response = author.post(
        f"{EVENTS}{event.pk}/rediger",
        {"title": "Brunch i gården", "starts_at": _later(3), "visibility": Visibility.AABENT},
        follow=True,
    )

    assert f'content="events:edit:{event.pk}"' in _done_meta(response.content.decode())


def test_a_posted_notice_clears_its_draft(author: Client) -> None:
    response = author.post(
        BOARD + "opret", {"category": Category.NYT, "body": "Nogen der har set min cykel?"}, follow=True
    )

    assert Notice.objects.count() == 1
    assert 'content="opslagstavle:new"' in _done_meta(response.content.decode())


def test_an_edited_notice_clears_that_notices_draft(author: Client, beboer: Resident) -> None:
    notice = Notice.objects.create(author=beboer, category=Category.NYT, body="Hej")

    response = author.post(
        f"{BOARD}{notice.pk}/rediger", {"category": Category.NYT, "body": "Hej igen"}, follow=True
    )

    assert f'content="opslagstavle:edit:{notice.pk}"' in _done_meta(response.content.decode())


def test_the_done_signal_is_said_once(author: Client) -> None:
    """Once said, it is gone: a later visit to the form must not throw away a NEW draft."""
    author.post(BOARD + "opret", {"category": Category.NYT, "body": "Første"}, follow=True)

    assert DONE_META not in author.get(BOARD + "opret").content.decode()


# ---- failed: the draft stays ----


def test_a_rejected_event_keeps_its_draft(author: Client) -> None:
    yesterday = timezone.localtime(timezone.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")

    response = author.post(
        EVENTS + "opret", {"title": "I går", "starts_at": yesterday, "visibility": "aabent"}
    )

    html = response.content.decode()
    assert response.status_code == 200
    assert not Event.objects.exists()
    assert DONE_META not in html
    assert "data-draft-bound" in html  # the browser keeps the draft rather than comparing it


def test_a_rejected_notice_keeps_its_draft(author: Client) -> None:
    response = author.post(BOARD + "opret", {"category": Category.NYT, "body": "   "})

    html = response.content.decode()
    assert not Notice.objects.exists()
    assert DONE_META not in html
    assert "data-draft-bound" in html


def test_a_send_with_an_expired_session_keeps_its_draft(client: Client) -> None:
    """Logged out mid-draft: the send ends at the login page, and the draft must survive it."""
    response = client.post(BOARD + "opret", {"category": Category.NYT, "body": "Lang tekst"}, follow=True)

    assert DONE_META not in response.content.decode()


# ---- logging out forgets this user's drafts on this browser ----


def test_the_logout_form_forgets_the_users_drafts(author: Client, beboer: Resident) -> None:
    assert f'data-drafts-forget="{beboer.pk}"' in author.get(BOARD).content.decode()
