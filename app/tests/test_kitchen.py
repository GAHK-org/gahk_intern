"""A kitchen-staff account (the kitchen role, by a grant): Den Hurtige's køkken channel, Reparationer and its
own opslag, nothing else. Also as an administrator previewing it ("Se side som")."""

from collections.abc import Callable

import pytest
from django.contrib.sessions.backends.db import SessionStore
from django.http import HttpRequest
from django.test import Client
from django.urls import reverse

from access.audiences import HOUSE_AND_KITCHEN
from core import live
from core.models import PushSubscription
from den_hurtige import services as den_hurtige_services
from den_hurtige.models import QuickPost
from notifications import categories, services
from notifications.models import Notification, NotificationPreference
from opslagstavle import services as opslagstavle_services
from opslagstavle.models import Notice
from photo_album import access as photo_album_access
from photo_album.models import Album
from residents.models import Account, Role

pytestmark = pytest.mark.django_db

HOME = "/den-hurtige/koekken/"


@pytest.fixture
def kitchen(make_resident: Callable[..., Account]) -> Account:
    return make_resident(email="hagemannsmad@gmail.com", first_name="Køkkenet", is_kitchen=True)


@pytest.fixture
def beboer(make_resident: Callable[..., Account]) -> Account:
    return make_resident(email="beboer@gahk.dk")


def _client(user: Account) -> Client:
    c = Client()
    c.force_login(user)
    return c


def _previewing_admin(make_resident: Callable[..., Account]) -> Client:
    c = _client(make_resident(email="admin@gahk.dk", roles=[Role.ADMINISTRATOR]))
    c.post("/admin/preview/set", {"mode": "kitchen"})
    return c


@pytest.mark.parametrize(
    "path",
    [
        "/alumneliste/",
        "/ak/",
        "/begivenheder/",
        "/stamtree/",
        "/statistik/",
        "/fotoalbum/",
        "/admin/",
        "/admin/roles",
        "/django-admin/",
        "/photo-album/2026/x.jpg",
        "/optagelse/listansoegninger",
    ],
)
def test_the_rest_of_the_site_is_closed(kitchen: Account, path: str) -> None:
    assert _client(kitchen).get(path).status_code == 403


# With the intranet at the root of intern.gahk.dk the gate is an allowlist: these are what the
# kitchen's own pages need beside them. None may answer 403 — a 404 for a missing file is fine.
@pytest.mark.parametrize(
    "path",
    [
        "/sw.js",
        "/media/quick_posts/2026/09/kaffe.jpg",
        "/static/manifest.json",
        "/kalender/no-such-token.ics",
        "/password-change",
        "/password-reset",
    ],
)
def test_what_its_pages_need_is_not_gated(kitchen: Account, path: str) -> None:
    assert _client(kitchen).get(path).status_code != 403


@pytest.mark.parametrize("path", ["/intern/den-hurtige/koekken/", "/nyintern/", "/intern", "/nyintern"])
def test_the_old_prefixes_are_no_page(kitchen: Account, path: str) -> None:
    """The gate decides on the page a path resolves to, so a path that is no page is the usual 404."""
    assert _client(kitchen).get(path).status_code == 404


def test_its_own_profile_is_closed(kitchen: Account) -> None:
    assert _client(kitchen).get(f"/beboer/{kitchen.pk}/profil").status_code == 403


def test_it_makes_no_album_approves_nothing_and_sees_no_album_awaiting_approval(
    kitchen: Account, beboer: Account
) -> None:
    """#464's approvals: making an album is photo_album.use, approving photo_album.manage, and a
    pending album is its maker's and Fotogruppen's. The kitchen's role gives no photo album at all."""
    pending = Album.objects.create(folder="2026", name="Afventer", pending=True, created_by=beboer)
    c = _client(kitchen)
    assert not kitchen.has_perm("access.photo_album_use")
    for name, args in (("approvals", []), ("approval_albums", []), ("detail", [pending.pk])):
        assert c.get(reverse(f"photo_album:{name}", args=args)).status_code == 403
    c.post(reverse("photo_album:create_album"), {"folder": "2026", "name": "Køkkenets"})
    c.post(reverse("photo_album:create_sub_album", args=[pending.pk]), {"name": "Under"})
    assert list(Album.objects.values_list("name", flat=True)) == ["Afventer"]
    assert kitchen not in photo_album_access.approvers()


@pytest.mark.parametrize("path", [HOME, "/reparationer/", "/opslagstavle/", "/opslagstavle/opret"])
def test_its_pages_open(kitchen: Account, path: str) -> None:
    assert _client(kitchen).get(path).status_code == 200


@pytest.mark.parametrize("path", ["/", "/den-hurtige/"])
def test_the_dashboard_and_default_channel_lead_home(kitchen: Account, path: str) -> None:
    response = _client(kitchen).get(path, follow=True)
    assert response.status_code == 200 and response.redirect_chain[-1][0] == HOME


def test_the_sidebar_lists_only_its_pages(kitchen: Account) -> None:
    html = _client(kitchen).get("/reparationer/").content.decode()
    assert "Alumneliste" not in html and "Min profil" not in html and "Søg beboer" not in html
    assert HOME in html


def test_den_hurtige_shows_only_the_kitchen_channel(kitchen: Account, beboer: Account) -> None:
    QuickPost.objects.create(author=beboer, content="Hemmelig fest", channel="generelt")
    c = _client(kitchen)
    assert c.get("/den-hurtige/tv-rezz/").status_code == 404
    assert c.get("/den-hurtige/generelt/").status_code == 404
    assert "Hemmelig fest" not in c.get(HOME).content.decode()
    assert c.post("/den-hurtige/opret", {"content": "x", "kanal": "generelt"}).status_code == 403


def test_kitchen_and_residents_share_the_kitchen_channel(kitchen: Account, beboer: Account) -> None:
    _client(kitchen).post(
        "/den-hurtige/opret", {"content": "Der er boller!", "kanal": "koekken", "duration": "60"}
    )
    assert QuickPost.objects.get().channel == "koekken"
    resident = _client(beboer)
    assert "Der er boller!" in resident.get(HOME).content.decode()
    resident.post("/den-hurtige/opret", {"content": "Tak!", "kanal": "koekken", "duration": "60"})
    assert QuickPost.objects.filter(channel="koekken").count() == 2


def test_opslagstavlen_shows_its_own_posts_and_those_for_the_kitchen(
    kitchen: Account, beboer: Account, make_resident: Callable[..., Account]
) -> None:
    colleague = make_resident(email="kollega@kok.dk", is_kitchen=True)
    for_them = Notice.objects.create(author=beboer, body="Tak for maden!", audience=sorted(HOUSE_AND_KITCHEN))
    from_colleague = Notice.objects.create(
        author=colleague, body="Fri i morgen", audience=sorted(HOUSE_AND_KITCHEN)
    )
    board = _client(kitchen).get("/opslagstavle/").content.decode()
    assert "Tak for maden" in board and "Fri i morgen" in board
    assert _client(kitchen).get(f"/opslagstavle/{for_them.pk}").status_code == 200
    assert _client(kitchen).get(f"/opslagstavle/{from_colleague.pk}").status_code == 200


def test_opslagstavlen_hides_what_is_not_for_the_kitchen(kitchen: Account, beboer: Account) -> None:
    mine = Notice.objects.create(author=kitchen, body="Ny ovn i køkkenet.")
    theirs = Notice.objects.create(author=beboer, body="Privat: kun for beboere.")
    c = _client(kitchen)
    board = c.get("/opslagstavle/").content.decode()
    assert "Ny ovn" in board and "Privat" not in board
    assert c.get(f"/opslagstavle/{mine.pk}").status_code == 200
    assert c.get(f"/opslagstavle/{theirs.pk}").status_code == 404
    assert c.post(f"/opslagstavle/{theirs.pk}/kommentar", {"body": "hej"}).status_code == 404


def test_a_resident_still_sees_the_kitchens_posts(kitchen: Account, beboer: Account) -> None:
    Notice.objects.create(author=kitchen, body="Ny ovn i køkkenet.")
    assert "Ny ovn" in _client(beboer).get("/opslagstavle/").content.decode()


def _request(user: Account) -> HttpRequest:
    request = HttpRequest()
    request.user = user
    request.session = SessionStore()
    return request


def test_sockets_only_for_its_features(kitchen: Account) -> None:
    request = _request(kitchen)
    assert live.may_subscribe(request, "den-hurtige.koekken")
    assert live.may_subscribe(request, "reparationer")
    assert not live.may_subscribe(request, "den-hurtige.generelt")
    assert live.may_subscribe(request, "opslagstavle")  # what it then fetches is filtered by audience
    assert not live.may_subscribe(request, "begivenheder")


def test_it_is_not_in_everyones_audience_but_hears_its_channel_and_comments(
    kitchen: Account, beboer: Account
) -> None:
    PushSubscription.objects.create(
        user=kitchen, endpoint="https://push.example/k", auth="a" * 22, p256dh="p" * 87
    )
    assert not services.everyone().filter(pk=kitchen.pk).exists()
    assert den_hurtige_services._audience("koekken").filter(pk=kitchen.pk).exists()
    assert not den_hurtige_services._audience("generelt").filter(pk=kitchen.pk).exists()
    notice = Notice.objects.create(author=kitchen, body="Ny ovn i køkkenet.")
    assert opslagstavle_services._author_can_open(notice)


def test_an_admin_can_preview_as_the_kitchen(make_resident: Callable[..., Account]) -> None:
    c = _previewing_admin(make_resident)
    assert c.get("/alumneliste/").status_code == 403
    assert c.get("/den-hurtige/tv-rezz/").status_code == 404
    assert c.get(HOME).status_code == 200
    assert c.get("/admin/preview").status_code == 200
    c.post("/admin/preview/set", {"mode": "clear"})
    assert c.get("/alumneliste/").status_code == 200


def test_a_non_admin_cannot_preview_as_the_kitchen(beboer: Account) -> None:
    c = _client(beboer)
    c.post("/admin/preview/set", {"mode": "kitchen"})
    assert c.get("/alumneliste/").status_code == 200


def test_its_settings_list_only_what_it_can_be_sent(kitchen: Account) -> None:
    """Its own channel, posts addressed to the kitchen and comments on its own, broadcasts; nothing
    of a channel or feature it cannot open."""
    html = _client(kitchen).get("/notifikationer/indstillinger").content.decode()
    assert "Køkkenet" in html and "Kommentarer og svar" in html and "Generelle beskeder" in html
    assert "Nye opslag" in html
    assert "TV-Rezz" not in html and "Nye begivenheder" not in html and "Nævnt" not in html
    assert "Uploads og nye albummer" not in html  # the photo album's approvals


def test_saving_its_settings_leaves_hidden_categories_alone(kitchen: Account) -> None:
    _client(kitchen).post("/notifikationer/indstillinger", {})
    saved = set(NotificationPreference.objects.filter(resident=kitchen).values_list("category", flat=True))
    assert categories.chat_room_key("koekken") in saved and categories.POSTS_NEW in saved
    assert categories.chat_room_key("generelt") not in saved and categories.EVENTS_NEW not in saved
    assert categories.PHOTO_ALBUM_APPROVALS not in saved


def test_a_broadcast_reaches_it(make_resident: Callable[..., Account], kitchen: Account) -> None:
    admin = _client(make_resident(email="admin@gahk.dk", roles=[Role.ADMINISTRATOR]))
    admin.post(
        "/admin/notifikationer",
        {
            "category": categories.GENERAL,
            "importance": "2",
            "title": "Vandet lukkes",
            "body": "",
            "url": "/",
        },
    )
    assert Notification.objects.filter(recipient=kitchen, title="Vandet lukkes").exists()
