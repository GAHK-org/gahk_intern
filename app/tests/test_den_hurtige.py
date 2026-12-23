"""Den Hurtige: feed lifecycle and notification targeting.

Notification *targeting* is tested by collapsing `core.push._run_in_background` to a direct call
and swapping `core.push._dispatch` for a recorder, and by reading the Notification rows the
notifications app writes, so the assertions are about who would be told — this feature's policy.
The machinery behind it (preferences, grouping, vibration, the open-link) is tested in
test_notifications.py, and the shared transport (the delivery loop, the subscribe endpoint, the
VAPID checks) in test_push.py.
"""

import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from django.conf import settings as django_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core import push
from core.models import PushSubscription
from den_hurtige import access, channels
from den_hurtige.channels import Channel

# The VAPID checks moved to core with the push stack; check_channels stayed. See core/checks.py.
from den_hurtige.checks import check_channels
from den_hurtige.models import (
    DELETE_GRACE,
    DURATION_CHOICES,
    QUICK_EMOJI,
    QuickComment,
    QuickCommentReaction,
    QuickPost,
    QuickReaction,
)
from den_hurtige.views import ARCHIVE_PAGE, REPLY_PREVIEW, channel_counts, posts_for, reactions_for
from notifications import categories
from notifications.models import Notification, NotificationPreference
from residents.models import Resident, Role

FEED_URL = "/den-hurtige/"

# The rollout gate exactly as den_hurtige.access ships it, captured at import — before the autouse
# fixture below lifts it. Hardcoding a copy here is what made the Inspektionen tests fail when they
# were added to the real tuple: the fixture kept restoring a narrower, stale set.
#
# The `or` is the other half of that lesson, and is now the half doing the work: the rollout is over
# and the shipped value IS None, so without a fallback `rollout_limited` would restore "no gate at
# all" and quietly turn every test in the staged-rollout section into one that asserts nothing while
# still passing. The explicit tuple keeps them exercising the gate mechanism, which outlived the
# trial — den_hurtige.channels.allowed mirrors it per channel.
GATED_ROLES = access.ACCESS_ROLES or (Role.ADMINISTRATOR, Role.INSPEKTION)

pytestmark = pytest.mark.django_db


def _messages(days: list) -> list:
    """The posts across every day group, in reading order — for assertions about runs rather than
    about the date headings themselves (views.posts_for groups by day since #197)."""
    return [post for day in days for post in day.posts]


@pytest.fixture(autouse=True)
def rollout_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the rollout gate open for the whole module.

    Redundant against the shipped value now that the trial is over and ACCESS_ROLES is None, and
    kept deliberately: it states what every test outside the "staged rollout" section assumes, so
    re-gating the feature for some future reason fails those tests loudly instead of silently
    turning all of them into 403 assertions. The rollout tests turn the gate back on via
    `rollout_limited`, which is why GATED_ROLES above has an explicit fallback.
    """
    monkeypatch.setattr(access, "ACCESS_ROLES", None)


@pytest.fixture
def rollout_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the gate back on — runs after the autouse fixture, so it wins."""
    monkeypatch.setattr(access, "ACCESS_ROLES", GATED_ROLES)


def subscribe(user: Resident, endpoint: str) -> PushSubscription:
    """Register a fake device for `user`. A device is for everything now — there is no per-feature
    opt-in — and owning one is also what puts a resident with no residency this month into
    notifications.services.everyone(), which is why these tests need nothing more."""
    return PushSubscription.objects.create(
        user=user,
        endpoint=endpoint,
        auth="a" * 22,
        p256dh="p" * 87,
        user_agent="pytest",
    )


def mute(resident: Resident, slug: str) -> NotificationPreference:
    """Turn push for one room off, as the settings page does. This is what a ChannelMute row became
    (notifications migration 0002): a preference for the room's own category, push off."""
    return NotificationPreference.objects.create(
        resident=resident, category=categories.chat_room_key(slug), push=False
    )


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch, settings: object) -> list[tuple[list[int], dict]]:
    """Records (recipient user ids, payload) for every notification the code would send."""
    settings.VAPID_PUBLIC_KEY = "test-public-key"  # type: ignore[attr-defined]
    settings.VAPID_PRIVATE_KEY = "test-private-key"  # type: ignore[attr-defined]
    recorded: list[tuple[list[int], dict]] = []

    def fake_dispatch(subscriptions: object, payload: dict, ttl: int = 0) -> int:
        ids = sorted(subscriptions.values_list("user_id", flat=True))  # type: ignore[attr-defined]
        recorded.append((ids, payload))
        return len(ids)

    # Patched on core.push, where the transport lives: den_hurtige.services now only decides *who*
    # is notified, which is exactly what these tests are about.
    monkeypatch.setattr(push, "_dispatch", fake_dispatch)
    monkeypatch.setattr(push, "_run_in_background", lambda fn: fn())
    return recorded


# --- PWA plumbing -------------------------------------------------------------------------------


def test_service_worker_is_served_from_the_site_root(client: Client) -> None:
    """A service worker's scope is capped at its own directory, so only a root-served /sw.js can
    receive pushes for /. Also proves the CMS slug catch-all does not swallow the path."""
    response = client.get("/sw.js")

    assert response.status_code == 200
    assert response["Content-Type"] == "application/javascript"
    body = response.content.decode()
    assert "addEventListener('push'" in body
    assert "{%" not in body and "{{" not in body  # unrendered template syntax would break the worker


def test_manifest_points_at_the_feed_and_ships_every_icon_it_references() -> None:
    """The manifest is hand-maintained JSON that nothing else validates: a start_url outside `scope`
    or a missing icon file makes browsers refuse to install the app, with no server-side error."""
    static_dir = Path(django_settings.BASE_DIR) / "static"
    manifest = json.loads((static_dir / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["start_url"] == FEED_URL
    assert FEED_URL.startswith(manifest["scope"])
    assert {icon["purpose"] for icon in manifest["icons"]} >= {"any", "maskable"}
    for icon in manifest["icons"]:
        assert (static_dir / icon["src"].removeprefix("/static/")).is_file(), icon["src"]


# --- staged rollout ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "",
        "opret",
        "1/kommentar",
        "1/traad",
        "1/slet",
        "1/reaktion",
        "tv-rezz/",
    ],
)
def test_every_endpoint_is_closed_to_non_administrators(
    client: Client, make_resident: Callable[..., Resident], rollout_limited: None, path: str
) -> None:
    """While ACCESS_ROLES is set, a plain resident must not reach any of it — not just the page.
    Parametrised over every route so a new view cannot quietly be added outside the gate."""
    client.force_login(make_resident(email="beboer@gahk.dk"))

    url = FEED_URL + path
    # The page routes are GETs (the bare feed, a named channel, a thread); the rest are POSTs.
    response = client.get(url) if path in ("", "tv-rezz/", "1/traad") else client.post(url)

    assert response.status_code == 403


def test_administrators_get_in(
    client: Client, make_resident: Callable[..., Resident], rollout_limited: None
) -> None:
    client.force_login(make_resident(email="admin@gahk.dk", roles=(Role.ADMINISTRATOR,)))

    response = client.get(FEED_URL)

    assert response.status_code == 200
    assert "Under test" in response.content.decode()  # testers are told it is not live yet


def test_the_poll_stays_quiet_for_non_administrators(
    client: Client, make_resident: Callable[..., Resident], rollout_limited: None
) -> None:
    """204 rather than 403: htmx would swap a 403 body into the feed. Still leaks nothing."""
    author = make_resident(email="admin@gahk.dk", roles=(Role.ADMINISTRATOR,))
    QuickPost.objects.create(author=author, content="Hemmelig testbesked")
    client.force_login(make_resident(email="beboer@gahk.dk"))

    response = client.get(FEED_URL + "opslag")

    assert response.status_code == 204
    assert b"Hemmelig testbesked" not in response.content


def test_the_sidebar_only_advertises_the_page_to_those_who_can_open_it(
    client: Client, make_resident: Callable[..., Resident], rollout_limited: None
) -> None:
    """A visible link that answers 403 is worse than no link."""
    client.force_login(make_resident(email="beboer@gahk.dk"))
    assert FEED_URL not in client.get("/").content.decode()

    client.force_login(make_resident(email="admin@gahk.dk", roles=(Role.ADMINISTRATOR,)))
    assert FEED_URL in client.get("/").content.decode()


def test_clearing_access_roles_opens_it_to_every_resident(
    client: Client,
    make_resident: Callable[..., Resident],
    rollout_limited: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The documented way to end the rollout is ACCESS_ROLES = None. Asserted end to end so the
    switch cannot rot: the roles are read per request, not bound when the views are imported, so
    flipping the constant is genuinely all it takes."""
    client.force_login(make_resident(email="beboer@gahk.dk"))
    assert client.get(FEED_URL).status_code == 403  # gate on

    monkeypatch.setattr(access, "ACCESS_ROLES", None)  # the one documented edit

    assert client.get(FEED_URL).status_code == 200
    assert client.get(FEED_URL + "opslag").status_code == 200
    assert FEED_URL in client.get("/").content.decode()  # and the sidebar follows


def test_preview_as_a_plain_resident_is_locked_out(
    client: Client, make_resident: Callable[..., Resident], rollout_limited: None
) -> None:
    """The gate reads *effective* roles, so an admin previewing as a beboer sees what a beboer sees
    — which is the whole point of the preview tool during a staged rollout."""
    admin = make_resident(email="admin@gahk.dk", roles=(Role.ADMINISTRATOR,))
    client.force_login(admin)
    session = client.session
    session["preview_roles"] = []
    session.save()

    assert client.get(FEED_URL).status_code == 403


# --- feed & lifecycle -------------------------------------------------------------------------


def test_feed_requires_login(client: Client) -> None:
    response = client.get(FEED_URL)
    assert response.status_code == 302
    assert "/login" in response["Location"]


def test_the_feed_archives_expired_posts_instead_of_deleting_them(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The inversion, in one test. Loading the feed used to hard-delete every expired post on the
    way in; it now leaves them alone and simply stops listing them."""
    user = make_resident(email="a@gahk.dk")
    stale = QuickPost.objects.create(
        author=user, content="Kaffe for en time siden", expires_at=timezone.now() - timedelta(minutes=1)
    )
    fresh = QuickPost.objects.create(author=user, content="Kaffe i køkkenet nu")

    client.force_login(user)
    body = client.get(FEED_URL).content.decode()

    assert QuickPost.objects.filter(pk=stale.pk).exists(), "off the feed, not deleted"
    assert QuickPost.objects.filter(pk=fresh.pk).exists()
    assert "Kaffe i køkkenet nu" in body
    assert "Kaffe for en time siden" not in body


def test_a_post_and_its_replies_survive_expiry_whole(
    make_resident: Callable[..., Resident],
) -> None:
    """The cascade that used to take the replies with the post fires only on a real delete now."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(
        author=user, content="arkiveret", expires_at=timezone.now() - timedelta(minutes=1)
    )
    QuickComment.objects.create(post=post, author=user, content="en kommentar")

    assert QuickPost.objects.archived().count() == 1
    assert QuickPost.objects.active().count() == 0
    assert QuickComment.objects.filter(post=post).count() == 1


def test_active_and_archived_partition_the_table(make_resident: Callable[..., Resident]) -> None:
    """No message may be in both or in neither — the archive is the only copy, so a post that fell
    out of active() without falling into archived() would not be hidden, it would be lost."""
    user = make_resident(email="a@gahk.dk")
    for offset in (-120, -1, 1, 120):
        QuickPost.objects.create(
            author=user, content=f"m{offset}", expires_at=timezone.now() + timedelta(minutes=offset)
        )

    active = set(QuickPost.objects.active().values_list("pk", flat=True))
    archived = set(QuickPost.objects.archived().values_list("pk", flat=True))

    assert active & archived == set()
    assert active | archived == set(QuickPost.objects.values_list("pk", flat=True))
    assert len(active) == len(archived) == 2


@pytest.mark.parametrize(
    ("minutes", "expected"),
    [
        (1440, "1 døgn"),  # was the default, and the string that started all this
        (1441, "1 døgn"),
        (2880, "2 døgn"),  # the default since the move off 1 døgn
        # Two minutes after posting with that default. Floored to days this read "1 døgn" -- 2878
        # minutes is 1.998 days -- so a message announced its own duration wrongly for a whole day.
        (2878, "2 døgn"),
        (2160, "2 døgn"),  # 36h: rounds to the nearer of the two buckets
        (2159, "1 døgn"),  # just under 1.5 døgn, so the other way
        (4320, "3 døgn"),
        (1439, "23 timer"),  # genuinely 23h59m left, and says so
        (1435, "23 timer"),
        (720, "12 timer"),
        (120, "2 timer"),
        (119, "1 time"),
        (60, "1 time"),
        (59, "59 min"),
        (45, "45 min"),
        (1, "1 min"),
        (0, "arkiveret"),
        (-30, "arkiveret"),
    ],
)
def test_the_expiry_label_reads_as_a_duration_not_a_pile_of_minutes(minutes: int, expected: str) -> None:
    """The feed used to render "udløber om 1439 min" on every message posted with the default
    duration.

    Rounded to the nearest minute rather than floored: expires_at - now for a post created a moment
    ago is 1439.99 minutes, and flooring the way minutes_left does would label a brand new 1-døgn
    message "23 timer" — a whole bucket down, in front of the person who just posted it. That case
    is pinned by test_the_feed_shows_the_short_expiry_label, which goes through a real post; here
    1439 means genuinely 23h59m left, which "23 timer" states correctly.

    A pure unit test: this is arithmetic on a timedelta, so it needs no database. The boundaries
    are the point — 59/60 and 119/120 are where an off-by-one would live.
    """
    post = QuickPost(expires_at=timezone.now() + timedelta(minutes=minutes))

    assert post.expires_label == expected


def test_the_feed_shows_the_short_expiry_label(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """And shows it as a glyph plus a duration, with the sentence kept in the title. The words
    "udløber om" were most of the header at 11.5px, and the pair of them with a long name is what
    wrapped the delete cross onto its own row.

    The sentence reads "arkiveres om" rather than "udløber om" since messages stopped being
    deleted: it is the only place on the feed that says what the countdown is counting down TO."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert "2 døgn" in body  # the model default, DEFAULT_DURATION_MINUTES
    assert "min</span>" not in body  # no bare minute count in the header any more
    assert 'title="Arkiveres om 2 døgn"' in body  # the full sentence survives for anyone who hovers
    assert 'class="msg-meta msg-time"' in body  # time and expiry are separate spans now,
    assert 'class="msg-meta msg-expiry"' in body  # so each can be sized independently


def test_create_post_honours_the_chosen_duration(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    user = make_resident(email="a@gahk.dk")
    client.force_login(user)

    client.post(FEED_URL + "opret", {"content": "Fælles opvask", "duration": "120"})

    post = QuickPost.objects.get()
    assert 118 <= post.minutes_left <= 120


@pytest.mark.parametrize(
    "duration", ["99999", "", "toogtyve", None], ids=["unknown", "blank", "not a number", "absent"]
)
def test_create_post_refuses_a_duration_it_cannot_honour(
    client: Client, make_resident: Callable[..., Resident], pushes: list, duration: str | None
) -> None:
    """#192: the one field this view will not guess at.

    It used to coerce anything unrecognised to the channel default, which is how every message
    became a 2-døgn message. Nothing is written now, and the text comes back for a second go.
    """
    client.force_login(make_resident(email="a@gahk.dk"))
    payload = {"content": "Fest"} | ({} if duration is None else {"duration": duration})

    response = client.post(FEED_URL + "opret", payload, follow=True)

    assert not QuickPost.objects.exists()
    assert "Vælg hvor længe beskeden skal være relevant." in [m.message for m in response.context["messages"]]
    assert "Fest" in response.content.decode()  # the typed message is still in the box


def test_create_post_stores_an_attached_image(
    client: Client, make_resident: Callable[..., Resident], pushes: list, settings: object, tmp_path: Path
) -> None:
    """MEDIA_ROOT is redirected at the tmp dir: the happy path actually writes a file, and the repo's
    app/media/ is not a dumping ground for test uploads."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    user = make_resident(email="a@gahk.dk")
    client.force_login(user)
    image = SimpleUploadedFile("kaffe.jpg", b"\xff\xd8\xff" + b"x" * 512, content_type="image/jpeg")

    client.post(FEED_URL + "opret", {"content": "Se her", "duration": "60", "image": image})

    post = QuickPost.objects.get()
    assert post.image.name.startswith("quick_posts/")
    assert post.image.read() == b"\xff\xd8\xff" + b"x" * 512
    assert (tmp_path / post.image.name).is_file()


@pytest.mark.parametrize("remove", ["expire", "delete"])
def test_an_attached_image_is_erased_with_its_post(
    make_resident: Callable[..., Resident],
    settings: object,
    tmp_path: Path,
    remove: str,
    django_capture_on_commit_callbacks: Callable,
) -> None:
    """Django has not deleted FileField files on row delete since 1.3, so without the post_delete
    receiver a deleted message would leave its photograph on disk forever.

    The `expire` arm asserts the OPPOSITE of what it used to: expiry now archives, so the image must
    still be there afterwards. It is kept rather than dropped because that is the regression worth
    guarding — an image swept by a leftover purge would take the archive's copy of the conversation
    with it, and nothing would say so."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(
        author=user,
        content="Se her",
        image=SimpleUploadedFile("k.jpg", b"jpegbytes", content_type="image/jpeg"),
    )
    stored = tmp_path / post.image.name
    assert stored.is_file()

    # core.files defers the storage delete to commit, so the callbacks have to be run for the
    # file to actually go.
    with django_capture_on_commit_callbacks(execute=True):
        if remove == "expire":
            QuickPost.objects.filter(pk=post.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        else:
            post.delete()

    if remove == "expire":
        assert stored.is_file(), "expiry archives the message, so its image must stay"
    else:
        assert not stored.exists(), "the image outlived its post"


@pytest.mark.parametrize(
    ("filename", "content_type", "max_mb", "reason"),
    [
        ("evil.pdf", "application/pdf", 5, "not an image"),
        ("huge.jpg", "image/jpeg", 0, "over the size cap"),  # cap 0 → any file is too big
        # An SVG is a document: served from our own /media/ origin a direct navigation executes its
        # <script> as us. This feed accepted it until the validators were consolidated in
        # core.uploads, because the old check only asked whether the content type began "image/".
        ("evil.svg", "image/svg+xml", 5, "an SVG can carry script"),
        # content_type is a client-supplied hint; the extension is what the file is served as.
        ("evil.svg", "image/png", 5, "a disguised extension"),
    ],
)
def test_create_post_drops_a_bad_image_but_keeps_the_message(
    client: Client,
    make_resident: Callable[..., Resident],
    pushes: list,
    settings: object,
    tmp_path: Path,
    filename: str,
    content_type: str,
    max_mb: int,
    reason: str,
) -> None:
    """A rejected attachment must not take the post down with it — the text is the point, the image
    is a nicety, and re-typing an urgent message because a file was wrong is the worst outcome."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    settings.QUICK_POST_MAX_MB = max_mb  # type: ignore[attr-defined]
    user = make_resident(email="a@gahk.dk")
    client.force_login(user)
    upload = SimpleUploadedFile(filename, b"x" * 2048, content_type=content_type)

    response = client.post(
        FEED_URL + "opret", {"content": "Vigtig besked", "duration": "60", "image": upload}, follow=True
    )

    post = QuickPost.objects.get()
    assert post.content == "Vigtig besked"
    assert not post.image, f"{reason}: the file should not have been stored"
    assert not any(tmp_path.rglob("*")), "nothing should have been written to MEDIA_ROOT"
    assert any("blev ikke gemt" in str(m) for m in response.context["messages"])


def test_delete_post_is_author_or_administrator_only(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    admin = make_resident(email="c@gahk.dk", roles=(Role.ADMINISTRATOR,))
    post = QuickPost.objects.create(author=author, content="mit opslag")

    client.force_login(other)
    assert client.post(f"{FEED_URL}{post.pk}/slet").status_code == 403
    assert QuickPost.objects.filter(pk=post.pk).exists()

    client.force_login(admin)
    assert client.post(f"{FEED_URL}{post.pk}/slet").status_code == 302
    assert not QuickPost.objects.filter(pk=post.pk).exists()


def test_den_hurtige_pages_leak_no_template_syntax(
    client: Client, make_resident: Callable[..., Resident], settings: object
) -> None:
    """Django's {# … #} is single-line only; a multi-line one renders verbatim onto the page. This
    has bitten base.html and both feed templates already — assert every Den Hurtige surface is
    clean, with content present so the post/comment branches actually render."""
    # Any non-empty pair: this only needs `push_configured` to be true so the device prompt
    # (notifications/_device.html) renders and its markup is covered. Whether a pair is *valid* is
    # test_push.py's business.
    settings.VAPID_PUBLIC_KEY = "test-public-key"  # type: ignore[attr-defined]
    settings.VAPID_PRIVATE_KEY = "test-private-key"  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe i køkkenet")
    QuickComment.objects.create(post=post, author=author, content="Jeg kommer")
    client.force_login(author)

    for path in (FEED_URL, FEED_URL + "opslag", f"{FEED_URL}{post.pk}/traad"):
        body = client.get(path).content.decode()
        assert "Kaffe i køkkenet" in body, f"{path} rendered no posts — the check would be vacuous"
        for leaked in ("{#", "#}", "{%", "%}", "{{", "}}"):
            assert leaked not in body, f"{path} leaked {leaked!r}"

    # And the panel fragment, which is a different template from the page above.
    fragment = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()
    assert "Jeg kommer" in fragment, "the thread fragment rendered no replies"
    for leaked in ("{#", "#}", "{%", "%}", "{{", "}}"):
        assert leaked not in fragment, f"the thread fragment leaked {leaked!r}"


def test_the_poll_resolves_roles_once_per_request(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The access gate, the sidebar's effective_roles and can_preview all ask for the role set. Each
    used to hit the DB, so this endpoint — which every open tab calls every 20 seconds — cost three
    RoleAssignment queries and three active_period lookups. residents.permissions.real_roles now
    memoises per request; this pins that down, since the regression would be silent."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)
    client.get(FEED_URL + "opslag")  # warm any one-off caches

    with CaptureQueriesContext(connection) as captured:
        client.get(FEED_URL + "opslag")

    sql = [q["sql"] for q in captured.captured_queries]
    assert sum("residents_roleassignment" in s for s in sql) == 1
    assert sum("residents_residency" in s for s in sql) == 1


def test_feed_items_returns_only_the_post_list(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The poll target is a fragment, not a page — swapping a full document into #js-feed would
    nest a second <html> and a second compose form inside the feed."""
    user = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=user, content="Kaffe i køkkenet")
    client.force_login(user)

    body = client.get(FEED_URL + "opslag").content.decode()

    assert "Kaffe i køkkenet" in body
    assert "<html" not in body
    assert "Slå op" not in body  # the compose form lives outside the polled region


def test_feed_items_picks_up_a_post_made_after_the_page_loaded(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    reader = make_resident(email="a@gahk.dk")
    poster = make_resident(email="b@gahk.dk")
    client.force_login(reader)
    assert "Fest i kælderen" not in client.get(FEED_URL).content.decode()

    QuickPost.objects.create(author=poster, content="Fest i kælderen")

    assert "Fest i kælderen" in client.get(FEED_URL + "opslag").content.decode()


def test_feed_items_drops_archived_posts_but_keeps_them(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    user = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=user, content="udløbet", expires_at=timezone.now() - timedelta(minutes=1))
    client.force_login(user)

    body = client.get(FEED_URL + "opslag").content.decode()

    assert "udløbet" not in body
    assert QuickPost.objects.count() == 1  # the poll no longer deletes anything


def test_feed_items_returns_204_for_an_expired_session(client: Client) -> None:
    """htmx follows redirects, so @login_required here would swap the login page into the feed.
    204 means 'no update' and leaks nothing."""
    response = client.get(FEED_URL + "opslag")

    assert response.status_code == 204
    assert response.content == b""


# --- notification targeting -------------------------------------------------------------------


def test_new_post_notifies_the_room_except_the_author(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """A new message goes out under the room's own category, push only: the feed itself is the
    in-app record of a chat message, so a bell row per message would only duplicate it."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    subscribe(author, "https://push.example/author")
    subscribe(other, "https://push.example/other")

    client.force_login(author)
    client.post(FEED_URL + "opret", {"content": "Der er kage i køkkenet", "duration": "60"})

    (recipients, payload) = pushes[0]
    assert recipients == [other.pk]
    assert "Der er kage i køkkenet" in payload["body"]
    assert payload["url"] == push.absolute(FEED_URL)
    row = Notification.objects.get()
    assert row.recipient_id == other.pk
    assert row.category == categories.chat_room_key("generelt")
    assert row.in_app is False and row.pushed is True
    assert row.expires_at == QuickPost.objects.get().expires_at  # it dies with the message


def test_a_room_notification_reaches_nobody_without_a_device(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """The room categories are push only, so a resident who could read the room but has no device
    gets no row at all — not an unreachable one that would only skew the statistics."""
    author = make_resident(email="a@gahk.dk")
    make_resident(email="b@gahk.dk", roles=(Role.ADMINISTRATOR,))  # in everyone(), no device

    client.force_login(author)
    client.post(FEED_URL + "opret", {"content": "Hej", "duration": "60"})

    assert pushes == []
    assert not Notification.objects.exists()


def test_comment_notifies_only_the_original_poster_by_default(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    author = make_resident(email="a@gahk.dk")
    commenter = make_resident(email="b@gahk.dk")
    bystander = make_resident(email="c@gahk.dk")
    for user in (author, commenter, bystander):
        subscribe(user, f"https://push.example/{user.pk}")
    post = QuickPost.objects.create(author=author, content="Nogen der har en boremaskine?")

    client.force_login(commenter)
    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Ja, kom forbi 42", "notify": "op"})

    [(recipients, _payload)] = pushes
    assert recipients == [author.pk]
    row = Notification.objects.get()
    assert row.recipient_id == author.pk
    assert row.category == categories.CHAT_REPLIES
    assert row.group_key == f"chat.replies:{post.pk}"


def test_replies_to_one_message_fold_into_one_notification(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Two people answering the same message is one notification that names them both, newest
    first — not two rows and two banners. The push carries the group key as its tag, so on the
    device the second banner replaces the first."""
    author = make_resident(email="a@gahk.dk")
    subscribe(author, "https://push.example/author")
    anders = make_resident(email="b@gahk.dk", first_name="Anders", last_name="And")
    bente = make_resident(email="c@gahk.dk", first_name="Bente", last_name="Bjerg")
    post = QuickPost.objects.create(author=author, content="Nogen der har en boremaskine?")

    client.force_login(anders)
    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Ja", "notify": "op"})
    client.force_login(bente)
    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Også mig", "notify": "op"})

    row = Notification.objects.get()
    assert row.recipient_id == author.pk
    assert row.title == "Bente Bjerg og Anders And svarede"
    assert [a["id"] for a in row.actors] == [bente.pk, anders.pk]
    assert [p["head"] for _ids, p in pushes] == ["Anders And svarede", "Bente Bjerg og Anders And svarede"]
    assert {p["tag"] for _ids, p in pushes} == {f"chat.replies:{post.pk}"}


def test_comment_can_notify_everyone_except_the_commenter(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Underret alle tells the post's author as a reply (grouped, under "Svar på dine beskeder")
    AND announces it to the room — minus the author, who must not be buzzed twice for one reply."""
    author = make_resident(email="a@gahk.dk")
    commenter = make_resident(email="b@gahk.dk")
    bystander = make_resident(email="c@gahk.dk")
    for user in (author, commenter, bystander):
        subscribe(user, f"https://push.example/{user.pk}")
    post = QuickPost.objects.create(author=author, content="Fest i kælderen?")

    client.force_login(commenter)
    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Ja! Kl 21", "notify": "alle"})

    assert sorted(ids for ids, _payload in pushes) == [[author.pk], [bystander.pk]]
    by_recipient = {n.recipient_id: n for n in Notification.objects.all()}
    assert set(by_recipient) == {author.pk, bystander.pk}
    assert by_recipient[author.pk].category == categories.CHAT_REPLIES
    assert by_recipient[bystander.pk].category == categories.chat_room_key("generelt")
    assert by_recipient[bystander.pk].url == f"{FEED_URL}?traad={post.pk}"


def test_commenting_on_your_own_post_notifies_nobody(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    author = make_resident(email="a@gahk.dk")
    subscribe(make_resident(email="b@gahk.dk"), "https://push.example/other")
    post = QuickPost.objects.create(author=author, content="Kaffe kl 15")

    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Rettelse: kl 16", "notify": "op"})

    assert pushes == []  # the only candidate recipient would have been the commenter
    assert not Notification.objects.exists()


def test_nothing_is_sent_when_vapid_keys_are_missing(
    client: Client, make_resident: Callable[..., Resident], pushes: list, settings: object
) -> None:
    """And no row is written either: a room notification is push only, and with push unconfigured
    (the normal dev state) there is nobody it could reach."""
    settings.VAPID_PUBLIC_KEY = ""  # type: ignore[attr-defined]
    settings.VAPID_PRIVATE_KEY = ""  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    subscribe(make_resident(email="b@gahk.dk"), "https://push.example/other")

    client.force_login(author)
    client.post(FEED_URL + "opret", {"content": "Hej", "duration": "60"})

    assert pushes == []
    assert not Notification.objects.exists()


# --- emoji reactions -----------------------------------------------------------------------------

THUMB = "\U0001f44d"
PARTY = "\U0001f389"


def react(client: Client, post: QuickPost, emoji: str) -> object:
    return client.post(f"{FEED_URL}{post.pk}/reaktion", {"emoji": emoji})


def test_a_reaction_toggles_off_when_tapped_again(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The unique constraint is what makes this a toggle rather than a counter: tapping your own
    emoji again removes it instead of adding a second row."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    react(client, post, THUMB)
    assert QuickReaction.objects.count() == 1

    react(client, post, THUMB)
    assert QuickReaction.objects.count() == 0


def test_reactions_count_per_emoji_and_flag_your_own(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Counts are per emoji across people; `mine` is what makes your own pill render active."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    third = make_resident(email="c@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Fest i kaelderen")

    client.force_login(author)
    react(client, post, THUMB)
    client.force_login(third)
    react(client, post, PARTY)
    client.force_login(other)
    response = react(client, post, THUMB)  # a third person, same emoji as the author

    rows = {r["emoji"]: r for r in reactions_for(post, other.pk)}
    assert rows[THUMB]["count"] == 2
    assert rows[PARTY]["count"] == 1
    assert rows[THUMB]["mine"] is True  # `other` used this one
    assert rows[PARTY]["mine"] is False  # ...but not this one
    assert b"<html" not in response.content  # a fragment, not a whole page


@pytest.mark.parametrize(
    "emoji",
    [
        "LOL",
        "123",
        "",
        "x" * 80,
        "<b>hi</b>",
        THUMB + " ok",  # an emoji smuggling text alongside it
    ],
)
def test_only_emoji_are_accepted_as_reactions(
    client: Client, make_resident: Callable[..., Resident], emoji: str
) -> None:
    """Allowing any emoji means arbitrary text reaches the database, so the validator is a real
    gate rather than a formality."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    react(client, post, emoji)

    assert not QuickReaction.objects.exists()


@pytest.mark.parametrize(
    "emoji",
    [
        THUMB,
        "\U0001f469\u200d\U0001f467",  # ZWJ sequence
        "\U0001f44d\U0001f3fd",  # skin-tone modifier
        "\u2764\ufe0f",  # VS16 presentation selector
    ],
)
def test_real_emoji_are_accepted(client: Client, make_resident: Callable[..., Resident], emoji: str) -> None:
    """Plain, ZWJ-joined, skin-toned and VS16 forms all have to get through."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    react(client, post, emoji)

    assert QuickReaction.objects.get().emoji == emoji


def test_reacting_tells_the_author_and_nobody_else(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """A reaction is addressed to the message's author, under its own low-importance category —
    never a room-wide buzz, which is the noise this feature exists to remove."""
    author = make_resident(email="a@gahk.dk")
    reactor = make_resident(email="b@gahk.dk", first_name="Magnus", last_name="Pedersen")
    bystander = make_resident(email="c@gahk.dk")
    for user in (author, reactor, bystander):
        subscribe(user, f"https://push.example/{user.pk}")
    post = QuickPost.objects.create(author=author, content="Kaffe")

    client.force_login(reactor)
    react(client, post, THUMB)

    [(recipients, payload)] = pushes
    assert recipients == [author.pk]
    assert payload["head"] == "Magnus Pedersen reagerede på din besked"
    assert payload["body"] == f"{THUMB} Kaffe"
    assert payload["url"] == push.absolute(f"{FEED_URL}?traad={post.pk}")
    assert payload["tag"] == f"chat.likes:{post.pk}"
    row = Notification.objects.get()
    assert row.recipient_id == author.pk
    assert row.category == categories.CHAT_LIKES
    assert row.group_key == f"chat.likes:{post.pk}"


def test_reactions_to_one_message_fold_into_one_notification(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Ten thumbs-up are one row that says so, not ten — "A og B reagerede", then a count."""
    author = make_resident(email="a@gahk.dk")
    subscribe(author, "https://push.example/author")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    reactors = [
        make_resident(email=f"{name.lower()}@gahk.dk", first_name=name, last_name="Beboer")
        for name in ("Anders", "Bente", "Carl")
    ]

    titles = []
    for reactor in reactors:
        client.force_login(reactor)
        react(client, post, THUMB)
        titles.append(Notification.objects.get().title)

    assert titles == [
        "Anders Beboer reagerede på din besked",
        "Bente Beboer og Anders Beboer reagerede på din besked",
        "3 personer reagerede på din besked",
    ]


def test_changing_or_clearing_a_reaction_notifies_nobody(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Only a NEW reaction is news. Swapping 👍 for 🎉 is a correction, and un-reacting must not buzz
    the author's phone to tell them somebody now likes their message less."""
    author = make_resident(email="a@gahk.dk")
    reactor = make_resident(email="b@gahk.dk")
    subscribe(author, "https://push.example/author")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(reactor)
    react(client, post, THUMB)
    assert len(pushes) == 1
    Notification.objects.update(seen_at=timezone.now())

    react(client, post, PARTY)  # changed
    react(client, post, PARTY)  # cleared

    assert len(pushes) == 1
    assert Notification.objects.get().seen_at is not None  # not re-surfaced either


def test_reacting_to_your_own_message_notifies_nobody(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    author = make_resident(email="a@gahk.dk")
    subscribe(author, "https://push.example/author")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)

    react(client, post, THUMB)

    assert pushes == []
    assert not Notification.objects.exists()


def test_reactions_die_with_their_post(client: Client, make_resident: Callable[..., Resident]) -> None:
    """On a real delete. Archiving keeps them — see the archive tests."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)
    react(client, post, THUMB)

    post.delete()

    assert not QuickReaction.objects.exists()


# --- chat layout ---------------------------------------------------------------------------------


def test_the_feed_reads_oldest_first(client: Client, make_resident: Callable[..., Resident]) -> None:
    """Chat order: the newest message sits next to the composer at the bottom. The model's own
    ordering stays newest-first for the admin, so this is asserted on the rendered page."""
    user = make_resident(email="a@gahk.dk")
    first = QuickPost.objects.create(author=user, content="Foerste besked")
    second = QuickPost.objects.create(author=user, content="Anden besked")
    client.force_login(user)

    body = client.get(FEED_URL).content.decode()

    assert body.index("Foerste besked") < body.index("Anden besked")
    assert list(QuickPost.objects.all()) == [second, first]  # admin still sees newest-first


def test_consecutive_messages_from_one_person_are_grouped(
    make_resident: Callable[..., Resident],
) -> None:
    """Without grouping a short back-and-forth renders as a stack of cards — the forum look this
    redesign removes."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    QuickPost.objects.create(author=author, content="Foerst")
    QuickPost.objects.create(author=author, content="Og saa")  # same author, seconds apart
    QuickPost.objects.create(author=other, content="Svar")  # a different author breaks the group

    request = RequestFactory().get(FEED_URL)
    request.user = author

    assert [p.grouped for p in _messages(posts_for(request, channels.DEFAULT))] == [False, True, False]


def test_a_continuation_repeats_no_name_and_the_run_carries_one_avatar(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The formatting bug this replaced: a follow-up message from the same person dropped the name
    but kept the whole header line, so it rendered a stray "14:32 · ⏱ 45 min" attached to nobody.

    Asserted through the rendered feed rather than on the flags, because the flags were already
    right — it was the template that spent them wrongly. One name and one filled avatar per run is
    the contract: the name introduces it, the avatar sits beside where it ends."""
    author = make_resident(email="a@gahk.dk", first_name="Ada", last_name="Byron")
    # Named explicitly so neither resident's initials can collide with the author's: make_resident
    # otherwise generates names, and "count the initials" then passes or fails on the draw.
    reader = make_resident(email="b@gahk.dk", first_name="Rasmus", last_name="Toft")
    QuickPost.objects.create(author=author, content="Foerste")
    QuickPost.objects.create(author=author, content="Anden")
    client.force_login(reader)  # not the author, so nothing is right-aligned away

    body = client.get(FEED_URL).content.decode()

    assert body.count('class="msg-name"') == 1  # the run is introduced once, not per message

    # One avatar box per message (they hold the column open), but only the run's LAST one is
    # filled. Counted by matching the box and asking whether it has any content, rather than by
    # searching for "AB": initials are two letters and turn up inside unrelated markup.
    boxes = re.findall(r'<div class="msg-avatar" aria-hidden="true">(.*?)</div>', body, re.DOTALL)
    assert len(boxes) == 2
    assert [bool(b.strip()) for b in boxes] == [False, True]
    assert "AB" in boxes[1]

    # Both messages still carry their own clock: a run can span five minutes, and in a feed that
    # deletes itself the per-message countdown is most of the point.
    assert body.count('class="msg-meta msg-time"') == 2


def test_the_feed_marks_messages_as_swipe_targets_but_not_the_thread_parent(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """frontend/src/feed.ts finds swipeable messages by [data-msg-swipe], and reaches the gesture's
    effect through what is rendered with them — data-reply-* for a right swipe (answer from the
    composer) and the delete form for a left one — rather than by deciding for itself what a
    message allows. This pins that contract from the template side.

    The thread parent must NOT carry it: it is rendered inside the panel, where a right swipe means
    "back to the feed", and the panel has its own reply box."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe om fem")
    client.force_login(author)

    feed_body = client.get(FEED_URL).content.decode()

    assert "data-msg-swipe" in feed_body
    assert 'class="msg-hint msg-hint-reply"' in feed_body
    assert 'class="msg-hint msg-hint-del"' in feed_body  # own message, so delete is reachable
    assert f'data-reply-url="{FEED_URL}{post.pk}/kommentar"' in feed_body
    assert 'class="msg-reply"' in feed_body

    parent_body = client.get(f"{FEED_URL}{post.pk}/traad").content.decode()

    assert "data-msg-swipe" not in parent_body
    assert "msg-hint" not in parent_body
    assert "data-reply-url" not in parent_body


def test_the_end_of_a_run_is_marked_for_the_avatar_and_the_tail(
    make_resident: Callable[..., Resident],
) -> None:
    """`grouped` says "something of mine is above me", which is what decides the name and the top
    corners. The avatar sits at the BOTTOM of a run and the bubble's tail hangs off its last
    message, so both need the opposite fact — and a Django template cannot look ahead to the next
    message to work it out. Hence group_end, set in the same pass (views.posts_for).

    The last message of the feed ends its run by definition: nothing follows it to break it. That
    case is the one worth pinning down, because getting it wrong leaves the NEWEST message — the
    one everybody is looking at — as the only one with no avatar and no tail."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    QuickPost.objects.create(author=author, content="Foerst")
    QuickPost.objects.create(author=author, content="Og saa")  # same run, so the first one is not the end
    QuickPost.objects.create(author=other, content="Svar")  # breaks it, so "Og saa" was the end

    request = RequestFactory().get(FEED_URL)
    request.user = author

    posts = _messages(posts_for(request, channels.DEFAULT))

    assert [p.group_end for p in posts] == [False, True, True]
    # The two flags are independent, not opposites: a lone message both starts and ends its run.
    assert [(p.grouped, p.group_end) for p in posts][2] == (False, True)


def test_a_single_message_ends_its_own_run(
    make_resident: Callable[..., Resident],
) -> None:
    """The one-message feed, which is what a quiet channel looks like most of the week."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Alene")

    request = RequestFactory().get(FEED_URL)
    request.user = author

    (post,) = _messages(posts_for(request, channels.DEFAULT))

    assert post.grouped is False
    assert post.group_end is True


def test_the_feed_costs_no_extra_query_per_reaction(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Reactions are counted in Python over a prefetch. A per-post aggregate would be an N+1 on a
    page that re-renders itself every 20 seconds."""
    user = make_resident(email="a@gahk.dk")
    client.force_login(user)
    for n in range(3):
        post = QuickPost.objects.create(author=user, content=f"Besked {n}")
        react(client, post, THUMB)
    client.get(FEED_URL + "opslag")  # warm

    with CaptureQueriesContext(connection) as captured:
        client.get(FEED_URL + "opslag")

    hits = [q for q in captured.captured_queries if "den_hurtige_quickreaction" in q["sql"]]
    assert len(hits) == 1, "one prefetch for the whole page, not one query per message"


def test_a_message_notification_is_titled_with_the_sender(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Every platform already labels a notification with the app it came from — iOS renders
    "from GAHK Intern" under the title, taken from the manifest name. Repeating it in the title
    spent the most valuable line on the lock screen saying nothing, and pushed who-said-what into
    the body. Sender in the title, message in the body, as in any chat app."""
    author = make_resident(email="a@gahk.dk", first_name="Magnus", last_name="Pedersen")
    subscribe(make_resident(email="b@gahk.dk"), "https://push.example/other")

    client.force_login(author)
    client.post(FEED_URL + "opret", {"content": "Hello, world", "duration": "60"})

    (_recipients, payload) = pushes[0]
    assert payload["head"] == "Magnus Pedersen"
    assert payload["body"] == "Hello, world"
    # The two halves of the redundancy that made this look wrong on the phone:
    assert "Den Hurtige" not in payload["head"]
    assert "Magnus Pedersen" not in payload["body"]


def test_a_reply_notification_says_who_replied(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """A reply still has to be distinguishable from a new message, but "svarede" carries that
    without naming the app again."""
    author = make_resident(email="a@gahk.dk")
    commenter = make_resident(email="b@gahk.dk", first_name="Magnus", last_name="Pedersen")
    subscribe(author, "https://push.example/author")
    post = QuickPost.objects.create(author=author, content="Kaffe")

    client.force_login(commenter)
    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Hello, world", "notify": "op"})

    (_recipients, payload) = pushes[0]
    assert payload["head"] == "Magnus Pedersen svarede"
    assert payload["body"] == "Hello, world"
    assert "Den Hurtige" not in payload["head"]


def test_posting_shows_no_confirmation_message(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """The message appearing in the feed is the confirmation. A toast on every send is noise in a
    chat — but the warnings that change what was posted must still come through."""
    user = make_resident(email="a@gahk.dk")
    client.force_login(user)

    response = client.post(
        FEED_URL + "opret", {"content": "Kaffe i koekkenet", "duration": "60"}, follow=True
    )

    assert list(response.context["messages"]) == []


def test_a_rejected_image_still_warns(
    client: Client, make_resident: Callable[..., Resident], pushes: list, settings: object, tmp_path: Path
) -> None:
    """Removing the success toast must not silence the warnings — those tell you the post is not
    what you thought you sent."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    client.force_login(make_resident(email="a@gahk.dk"))

    response = client.post(
        FEED_URL + "opret",
        {
            "content": "Se her",
            "duration": "60",
            "image": SimpleUploadedFile("evil.pdf", b"x" * 100, content_type="application/pdf"),
        },
        follow=True,
    )

    assert any("blev ikke gemt" in str(m) for m in response.context["messages"])


def test_the_reaction_picker_offers_one_tap_emoji(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """A bare text input was the first attempt: on a desktop browser that is a cursor and no help.
    The shortlist has to render as real buttons, with the free field kept for anything else."""
    user = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    html = client.get(FEED_URL).content.decode()

    assert html.count('class="emoji-choice"') == len(QUICK_EMOJI)
    for emoji in QUICK_EMOJI:
        assert emoji in html
    assert 'class="emoji-other"' in html  # "any emoji" is still reachable
    assert 'name="emoji"' in html


def test_a_quick_emoji_button_reacts(client: Client, make_resident: Callable[..., Resident]) -> None:
    """The shortlist posts the same endpoint as the pills, so it toggles identically."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    react(client, post, QUICK_EMOJI[0])

    assert QuickReaction.objects.get().emoji == QUICK_EMOJI[0]


def test_the_heart_in_the_shortlist_matches_what_keyboards_send(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """U+2764 without U+FE0F would count separately from the heart every phone keyboard emits,
    silently splitting one reaction into two columns."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    other = make_resident(email="b@gahk.dk")
    client.force_login(user)

    react(client, post, "\u2764\ufe0f")  # from the picker
    client.force_login(other)
    react(client, post, "\u2764\ufe0f")  # typed on a phone

    assert "\u2764\ufe0f" in QUICK_EMOJI
    assert [r["count"] for r in reactions_for(post, user.pk)] == [2]


# --- one reaction per person ---------------------------------------------------------------------


def test_a_second_emoji_replaces_your_first(client: Client, make_resident: Callable[..., Resident]) -> None:
    """One person, one reaction per message. Picking a different emoji moves yours instead of
    stacking a second, so nobody can carpet a message in five reactions."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    react(client, post, THUMB)
    react(client, post, PARTY)

    assert QuickReaction.objects.count() == 1
    assert QuickReaction.objects.get().emoji == PARTY
    assert [r["emoji"] for r in reactions_for(post, user.pk)] == [PARTY]


def test_different_people_still_react_independently(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The limit is per person, not per message — a message can still collect many reactions."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")

    client.force_login(author)
    react(client, post, THUMB)
    client.force_login(other)
    react(client, post, PARTY)

    assert QuickReaction.objects.count() == 2


@pytest.mark.parametrize(
    "pasted",
    [
        "\U0001f44d\U0001f389",  # two pasted together
        "\U0001f44d\U0001f389\U0001f525",  # three
        "\U0001f44d\U0001f44d",  # the same one twice
    ],
)
def test_pasting_several_emoji_is_rejected(
    client: Client, make_resident: Callable[..., Resident], pasted: str
) -> None:
    """The "Anden emoji" field accepts a paste, and several emoji are all category So — so a length
    check alone let someone land three of them in a single reaction bubble."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    react(client, post, pasted)

    assert not QuickReaction.objects.exists()


@pytest.mark.parametrize(
    "emoji",
    [
        "\U0001f1e9\U0001f1f0",  # flag: two regional indicators are one emoji
        "1\ufe0f\u20e3",  # keycap: the one place a digit is legitimate
    ],
)
def test_multi_codepoint_emoji_are_still_one_emoji(
    client: Client, make_resident: Callable[..., Resident], emoji: str
) -> None:
    """Rejecting multiple emoji must not reject the single ones that happen to be several code
    points — the naive fix breaks flags, keycaps and family sequences."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    react(client, post, emoji)

    assert QuickReaction.objects.get().emoji == emoji


# --- images on replies ----------------------------------------------------------------------------


def test_a_reply_can_carry_an_image(
    client: Client, make_resident: Callable[..., Resident], pushes: list, settings: object, tmp_path: Path
) -> None:
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    replier = make_resident(email="b@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Hvem har mistet en nogle?")
    client.force_login(replier)

    client.post(
        f"{FEED_URL}{post.pk}/kommentar",
        {
            "content": "Den her?",
            "image": SimpleUploadedFile("noegle.jpg", b"\xff\xd8\xffx" * 40, content_type="image/jpeg"),
        },
    )

    comment = QuickComment.objects.get()
    assert comment.image.name.startswith("quick_comments/")
    assert (tmp_path / comment.image.name).is_file()


def test_a_reply_image_is_erased_with_its_post(
    client: Client,
    make_resident: Callable[..., Resident],
    settings: object,
    tmp_path: Path,
    django_capture_on_commit_callbacks: Callable,
) -> None:
    """Replies are removed by cascade, never by Model.delete(), so the file-cleanup receiver has to
    be registered for QuickComment as well or the photo outlives the thread."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    comment = QuickComment.objects.create(
        post=post,
        author=user,
        content="Se her",
        image=SimpleUploadedFile("k.jpg", b"jpegbytes", content_type="image/jpeg"),
    )
    stored = tmp_path / comment.image.name
    assert stored.is_file()

    with django_capture_on_commit_callbacks(execute=True):
        post.delete()  # cascades to the reply

    assert not stored.exists(), "the reply image outlived its thread"


def test_a_bad_reply_image_is_dropped_but_the_reply_survives(
    client: Client, make_resident: Callable[..., Resident], pushes: list, settings: object, tmp_path: Path
) -> None:
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    replier = make_resident(email="b@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(replier)

    response = client.post(
        f"{FEED_URL}{post.pk}/kommentar",
        {
            "content": "Jeg kommer",
            "image": SimpleUploadedFile("evil.pdf", b"x" * 100, content_type="application/pdf"),
        },
        follow=True,
    )

    comment = QuickComment.objects.get()
    assert comment.content == "Jeg kommer"
    assert not comment.image
    assert any("blev ikke gemt" in str(m) for m in response.context["messages"])


def test_the_reply_form_accepts_files(client: Client, make_resident: Callable[..., Resident]) -> None:
    """Without the multipart encoding the browser posts the filename as text and the image is
    silently lost — the kind of thing no server-side test would otherwise notice.

    Reads the THREAD now, not the feed: replies moved into the side panel, so the feed carries a
    reply preview and no reply form at all."""
    user = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=user, content="Kaffe")
    client.force_login(user)

    html = client.get(f"{FEED_URL}{post.pk}/traad").content.decode()

    form = html.split('class="reply-form"')[1].split("</form>")[0]
    assert 'enctype="multipart/form-data"' in html.split('class="reply-form"')[0][-120:] or (
        "multipart/form-data" in form
    )
    assert 'type="file"' in form
    assert 'accept="image/*,.heic,.heif"' in form


# --- zoom lockdown -------------------------------------------------------------------------------


def test_den_hurtige_locks_the_viewport(client: Client, make_resident: Callable[..., Resident]) -> None:
    """One-handed chat use: a stray pinch or a double tap meant for a reaction leaves the composer
    off-screen. The meta covers Android and desktop; feed.ts covers iOS, which ignores it."""
    client.force_login(make_resident(email="a@gahk.dk"))

    html = client.get(FEED_URL).content.decode()

    assert "user-scalable=no" in html
    assert "maximum-scale=1" in html
    assert "no-zoom" in html  # what the CSS and the gesture handlers key off
    assert "chat-page" in html  # the layout hook that fills the scroll area
    assert "viewport-fit=cover" in html  # so the composer can use the safe-area inset


def test_the_rest_of_intern_keeps_pinch_zoom(client: Client, make_resident: Callable[..., Resident]) -> None:
    """Locking zoom site-wide would be a real accessibility regression — the alumneliste and long
    CMS pages are exactly where people pinch. The override has to stay scoped to Den Hurtige."""
    client.force_login(make_resident(email="a@gahk.dk"))

    html = client.get("/").content.decode()

    assert "user-scalable=no" not in html
    assert "no-zoom" not in html


# --- Inspektionen: viewers and moderators ---------------------------------------------------------


def test_inspektionen_can_open_the_chat_during_the_trial(
    client: Client, make_resident: Callable[..., Resident], rollout_limited: None
) -> None:
    """Inspektionen are in the trial alongside the administrators."""
    client.force_login(make_resident(email="insp@gahk.dk", roles=(Role.INSPEKTION,)))

    assert client.get(FEED_URL).status_code == 200
    assert FEED_URL in client.get("/").content.decode()  # and the sidebar advertises it


def test_inspektionen_can_delete_someone_elses_message(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """They keep the kollegium's house rules, so they moderate the chat too."""
    author = make_resident(email="a@gahk.dk")
    inspektion = make_resident(email="insp@gahk.dk", roles=(Role.INSPEKTION,))
    post = QuickPost.objects.create(author=author, content="Noget upassende")

    client.force_login(inspektion)
    response = client.post(f"{FEED_URL}{post.pk}/slet")

    assert response.status_code == 302
    assert not QuickPost.objects.filter(pk=post.pk).exists()


def test_a_plain_resident_still_cannot_delete_other_messages(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Min besked")

    client.force_login(make_resident(email="beboer@gahk.dk"))

    assert client.post(f"{FEED_URL}{post.pk}/slet").status_code == 403
    assert QuickPost.objects.filter(pk=post.pk).exists()


@pytest.mark.parametrize(
    ("roles", "expected"),
    [((Role.INSPEKTION,), True), ((Role.ADMINISTRATOR,), True), ((), False), ((Role.AK,), False)],
)
def test_only_moderators_see_the_delete_button_on_other_messages(
    client: Client, make_resident: Callable[..., Resident], roles: tuple, expected: bool
) -> None:
    """The button has to follow the permission, or people meet a 403 they could not have predicted."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Andres besked")
    client.force_login(make_resident(email="viewer@gahk.dk", roles=roles))

    html = client.get(FEED_URL).content.decode()

    assert ("Slet besked" in html) is expected


# --- channels -----------------------------------------------------------------------------------


OTHER = "tv-rezz"


def test_the_bare_url_renders_the_default_channel(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """static/manifest.json opens the installed app on /den-hurtige/ (its start_url), so it must
    answer with a real page. Not a redirect, not an index of channels — the default feed itself."""
    client.force_login(make_resident(email="a@gahk.dk"))

    response = client.get(FEED_URL)

    assert response.status_code == 200
    assert response.context["channel"].slug == channels.DEFAULT.slug


def test_posts_do_not_leak_between_channels(client: Client, make_resident: Callable[..., Resident]) -> None:
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe i koekkenet", channel="generelt")
    QuickPost.objects.create(author=author, content="Vi tager i byen", channel=OTHER)
    client.force_login(author)

    default_body = client.get(FEED_URL).content.decode()
    other_body = client.get(f"{FEED_URL}{OTHER}/").content.decode()

    assert "Kaffe i koekkenet" in default_body
    assert "Vi tager i byen" not in default_body
    assert "Vi tager i byen" in other_body
    assert "Kaffe i koekkenet" not in other_body


def test_the_composer_posts_into_the_channel_it_was_rendered_in(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The channel travels in a hidden field rendered server-side, so it cannot disagree with the
    page — and the redirect goes back to that channel rather than dumping you on the default."""
    client.force_login(make_resident(email="a@gahk.dk"))

    response = client.post(FEED_URL + "opret", {"content": "Afgang 21", "kanal": OTHER, "duration": "60"})

    assert QuickPost.objects.get().channel == OTHER
    assert response["Location"] == f"{FEED_URL}{OTHER}/"


def test_a_post_with_an_unknown_channel_lands_in_the_default_one(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """An urgent message must not be lost to a hidden field the author never saw — the same call
    create_post already makes for an unrecognised duration."""
    client.force_login(make_resident(email="a@gahk.dk"))

    client.post(FEED_URL + "opret", {"content": "Uden kanal", "kanal": "findes-ikke", "duration": "60"})

    assert QuickPost.objects.get().channel == channels.DEFAULT.slug


def test_replying_and_deleting_return_to_the_posts_own_channel(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Actions on a post take the channel from the post, never from the request.

    A reply now lands back on the THREAD rather than the channel: without JS it was written on the
    standalone thread page, and returning to the bottom of the feed loses the conversation you were
    having. Deleting still returns to the channel — the post it belonged to is gone."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Vi tager i byen", channel=OTHER)
    client.force_login(author)

    reply = client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Jeg er med"})
    assert reply["Location"] == f"{FEED_URL}{post.pk}/traad"

    assert client.post(f"{FEED_URL}{post.pk}/slet")["Location"] == f"{FEED_URL}{OTHER}/"


def test_an_unknown_channel_is_404_on_the_page_and_204_on_the_poll(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The poll must never swap an error body into the middle of the feed — the same reason an
    expired session gets a 204 there rather than a redirect to the login page."""
    client.force_login(make_resident(email="a@gahk.dk"))

    assert client.get(FEED_URL + "findes-ikke/").status_code == 404
    assert client.get(FEED_URL + "opslag?kanal=findes-ikke").status_code == 204


def test_the_poll_without_a_channel_serves_the_default_one(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """A tab left open across the deploy that added channels keeps polling the old URL. It must get
    the default feed, not a 204 that silently freezes the page."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe i koekkenet")
    client.force_login(author)

    response = client.get(FEED_URL + "opslag")

    assert response.status_code == 200
    assert "Kaffe i koekkenet" in response.content.decode()


def test_reading_one_channel_deletes_nothing_in_another(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """This test used to assert the opposite, and the inversion is the point.

    Loading the feed ran a CROSS-CHANNEL hard delete, deliberately: scoping it to the channel being
    viewed would have left a quiet channel hoarding expired posts until the cron reached them. That
    whole apparatus is gone — a post leaves its feed by the clock alone, in every channel at once,
    with nothing written. What is left to guard is that the traffic-driven sweep really is gone: a
    resident reading one channel must not destroy anything in another."""
    author = make_resident(email="a@gahk.dk")
    stale = QuickPost.objects.create(
        author=author,
        content="Udloebet i den anden kanal",
        channel=OTHER,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    client.force_login(author)

    client.get(FEED_URL)  # reading the DEFAULT channel

    assert QuickPost.objects.filter(pk=stale.pk).exists()


def test_the_channel_picker_counts_live_posts_per_channel(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Live, not unread: an expired post must stop being counted without anyone visiting."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="En", channel=OTHER)
    QuickPost.objects.create(author=author, content="To", channel=OTHER)
    QuickPost.objects.create(
        author=author,
        content="Doed",
        channel=OTHER,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    client.force_login(author)

    tabs = {tab.channel.slug: tab.live for tab in client.get(FEED_URL).context["tabs"]}

    assert tabs[OTHER] == 2
    assert tabs[channels.DEFAULT.slug] == 0


def test_the_channel_picker_costs_one_query(client: Client, make_resident: Callable[..., Resident]) -> None:
    """One aggregate for every channel, not one count per entry — this page polls itself.

    The reply-count annotate on the posts query is also a COUNT, and is excluded here by the table
    it necessarily joins: this test is about the PICKER's counts, and
    test_the_reply_count_costs_no_extra_query_per_message covers the other one. So is the
    notification bell's unread badge, which every page under base.html draws and which has nothing
    to do with the picker."""
    author = make_resident(email="a@gahk.dk")
    for slug in ("generelt", OTHER):
        QuickPost.objects.create(author=author, content=f"Besked i {slug}", channel=slug)
    client.force_login(author)
    client.get(FEED_URL)  # warm

    with CaptureQueriesContext(connection) as captured:
        client.get(FEED_URL)

    counting = [
        q
        for q in captured.captured_queries
        # "COUNT(" (the aggregate call), not bare "COUNT" — a plain column/table fetch can contain
        # that substring incidentally (e.g. Resident.economic_account_number: "...ACCOUNT_NUMBER..."
        # upper-cased contains "COUNT") without running any extra aggregate query.
        if "COUNT(" in q["sql"].upper()
        and "den_hurtige_quickcomment" not in q["sql"]
        and "notifications_notification" not in q["sql"]
    ]
    assert len(counting) == 1, counting


def test_a_channel_can_be_restricted_to_a_role(
    client: Client, make_resident: Callable[..., Resident], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-channel gate stacks on top of den_hurtige.access. 404 rather than 403 on purpose: a
    403 would confirm the channel exists to someone who may not read it."""
    secret = Channel("internt", "Internt", "flash", "", roles=(Role.INSPEKTION,))
    monkeypatch.setattr(channels, "CHANNELS", (*channels.CHANNELS, secret))
    monkeypatch.setattr(channels, "BY_SLUG", {**channels.BY_SLUG, "internt": secret})

    client.force_login(make_resident(email="beboer@gahk.dk"))
    assert client.get(FEED_URL + "internt/").status_code == 404
    assert client.get(FEED_URL + "opslag?kanal=internt").status_code == 204
    assert "Internt" not in client.get(FEED_URL).content.decode()

    client.force_login(make_resident(email="insp@gahk.dk", roles=(Role.INSPEKTION,)))
    assert client.get(FEED_URL + "internt/").status_code == 200


# --- room notifications and mutes ---------------------------------------------------------------


def test_every_channel_notifies_until_it_is_muted(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Opt-out, not opt-in: a new channel that notifies nobody until people find it is a new channel
    nobody posts in. Each room is its own category, so no preference row means "on"."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    subscribe(other, "https://push.example/b")
    client.force_login(author)

    client.post(FEED_URL + "opret", {"content": "Afgang 21", "kanal": OTHER, "duration": "60"})

    assert pushes[0][0] == [other.pk]
    assert Notification.objects.get().category == categories.chat_room_key(OTHER)


def test_a_mute_silences_only_the_channel_it_names(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """A mute is a push=False preference for one room's category; the other rooms are untouched."""
    author = make_resident(email="a@gahk.dk")
    quiet = make_resident(email="b@gahk.dk")
    subscribe(quiet, "https://push.example/b")
    mute(quiet, OTHER)
    client.force_login(author)

    client.post(FEED_URL + "opret", {"content": "Afgang 21", "kanal": OTHER, "duration": "60"})
    assert pushes == []
    assert not Notification.objects.exists()  # push only, and push is off: nothing at all

    client.post(FEED_URL + "opret", {"content": "Kaffe", "kanal": "generelt", "duration": "60"})
    assert pushes[-1][0] == [quiet.pk]


def test_a_direct_reply_reaches_a_muted_poster(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """A mute is about the channel's chatter, not about answers to your own message — you are not
    being broadcast at, you are being replied to. Replies are their own category (chat.replies),
    which the room's toggle does not touch."""
    poster = make_resident(email="a@gahk.dk")
    subscribe(poster, "https://push.example/a")
    mute(poster, OTHER)
    post = QuickPost.objects.create(author=poster, content="Hvem er med?", channel=OTHER)
    client.force_login(make_resident(email="b@gahk.dk"))

    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Jeg er"})

    assert pushes[-1][0] == [poster.pk]
    assert Notification.objects.get().category == categories.CHAT_REPLIES


def test_notify_everyone_still_respects_a_mute(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Underret alle is a broadcast to the room, under the room's category, and a mute is exactly a
    refusal of this channel's broadcasts."""
    poster = make_resident(email="a@gahk.dk")
    quiet = make_resident(email="b@gahk.dk")
    loud = make_resident(email="c@gahk.dk")
    subscribe(quiet, "https://push.example/b")
    subscribe(loud, "https://push.example/c")
    mute(quiet, OTHER)
    post = QuickPost.objects.create(author=poster, content="Hvem er med?", channel=OTHER)
    client.force_login(poster)

    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Vi ses", "notify": "alle"})

    assert [ids for ids, _payload in pushes] == [[loud.pk]]
    assert not Notification.objects.filter(recipient=quiet).exists()


def test_the_room_bell_links_to_the_rooms_row_on_the_settings_page(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Rooms are turned on and off on the notifications settings page now, next to every other
    choice — the feed's bell is a plain link to this room's row there, not a toggle of its own."""
    client.force_login(make_resident(email="a@gahk.dk"))

    body = client.get(f"{FEED_URL}{OTHER}/").content.decode()

    link = re.search(r'<a class="chat-notif-link[^"]*" href="([^"]+)"', body)
    assert link, "the room's notification link is missing"
    assert link.group(1) == f"{reverse('notifications:preferences')}#rum-{OTHER}"
    assert "is-off" not in link.group(0)  # no preference row = on
    assert "Lyd til" in body


def test_the_room_bell_shows_a_muted_room_as_off(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """...and only for the room that was muted: the state is read per room, per resident."""
    resident = make_resident(email="a@gahk.dk")
    mute(resident, OTHER)
    mute(make_resident(email="b@gahk.dk"), "generelt")  # somebody else's mute is not mine
    client.force_login(resident)

    muted = client.get(f"{FEED_URL}{OTHER}/").content.decode()
    unmuted = client.get(FEED_URL).content.decode()

    assert 'class="chat-notif-link is-off"' in muted
    assert "Lyd fra" in muted
    assert "is-off" not in unmuted


def test_a_room_with_only_vibration_off_is_not_drawn_as_muted(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """A preference row exists whenever anything differs from the default — vibration off, say. The
    bell asks about push alone, so a room that still pushes (silently) is not drawn as muted."""
    resident = make_resident(email="a@gahk.dk")
    NotificationPreference.objects.create(
        resident=resident, category=categories.chat_room_key(OTHER), vibrate=False
    )
    client.force_login(resident)

    assert "is-off" not in client.get(f"{FEED_URL}{OTHER}/").content.decode()


@pytest.mark.parametrize("path", ["lyd/tv-rezz", "abonner"])
def test_the_old_mute_and_subscribe_endpoints_are_gone(
    client: Client, make_resident: Callable[..., Resident], path: str
) -> None:
    """Muting moved to the settings page and subscribing to notifications/enhed. The segments stay
    reserved (channels.RESERVED_SLUGS) so no channel can claim them, but nothing answers there."""
    client.force_login(make_resident(email="a@gahk.dk"))

    # Followed: APPEND_SLASH answers the bare "abonner" with a redirect to "abonner/", which the
    # channel route then refuses as a channel that does not exist.
    assert client.post(FEED_URL + path, follow=True).status_code == 404
    assert not NotificationPreference.objects.exists()


def test_a_notification_deep_links_to_the_channel_the_message_is_in(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """sw.js hands notificationclick whatever `url` the payload carries, so tapping must open the
    feed the message is actually in rather than the default one. A tap goes through the open-link
    first (marking the row seen), which redirects there."""
    author = make_resident(email="a@gahk.dk")
    subscribe(make_resident(email="b@gahk.dk"), "https://push.example/b")
    client.force_login(author)

    client.post(FEED_URL + "opret", {"content": "Afgang 21", "kanal": OTHER, "duration": "60"})

    payload = pushes[-1][1]
    assert payload["url"] == push.absolute(f"{FEED_URL}{OTHER}/")
    assert payload["open"] == push.absolute(
        reverse("notifications:open_batch", args=[Notification.objects.get().batch])
    )


def test_a_message_notification_carries_no_tag(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Deliberate, and worth pinning: a shared tag makes each notification replace the previous one,
    so a second post would silently overwrite the first. As true per channel as it was feed-wide.
    (Replies and reactions DO carry one, their group key, because there replacing is the point.)"""
    author = make_resident(email="a@gahk.dk")
    subscribe(make_resident(email="b@gahk.dk"), "https://push.example/b")
    client.force_login(author)

    client.post(FEED_URL + "opret", {"content": "Kaffe", "duration": "60"})

    assert pushes[-1][1]["tag"] == ""


# --- the channel registry -----------------------------------------------------------------------


def test_the_shipped_channel_registry_is_valid() -> None:
    assert check_channels(None) == []


@pytest.mark.parametrize(
    ("registry", "expected"),
    [
        pytest.param(
            (Channel("dup", "A", "flash", ""), Channel("dup", "B", "flash", "")),
            "den_hurtige.E007",
            id="duplicate slug",
        ),
        pytest.param(
            (Channel("opret", "Opret", "flash", ""),),
            "den_hurtige.E008",
            id="slug shadowed by a fixed URL segment",
        ),
    ],
)
def test_a_broken_channel_registry_is_caught_at_startup(
    monkeypatch: pytest.MonkeyPatch, registry: tuple, expected: str
) -> None:
    """The registry is a tuple in code, so it has no unique constraint, no FK and no choices= behind
    it. These checks are what replaces them — each failure mode is otherwise entirely silent."""
    monkeypatch.setattr(channels, "CHANNELS", registry)

    assert expected in [error.id for error in check_channels(None)]


def test_the_default_channel_must_match_the_model_field_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every row written before the channel field existed carries the model default. If the two
    disagree, those posts sit in a channel no tab links to."""
    monkeypatch.setattr(channels, "DEFAULT", Channel("andet", "Andet", "flash", ""))

    assert "den_hurtige.E010" in [error.id for error in check_channels(None)]


def test_every_channel_is_reachable_from_every_other_one(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The header must always offer the full set. A horizontally scrolling tab strip failed this in
    practice rather than in code — at five channels it ran off the edge of a phone with nothing to
    say the rest were there — so the picker that replaced it is pinned here."""
    client.force_login(make_resident(email="a@gahk.dk"))

    for page in channels.CHANNELS:
        body = client.get(page.url).content.decode()
        for target in channels.CHANNELS:
            assert f'href="{target.url}"' in body, f"{target.slug} unreachable from {page.slug}"


def test_every_channel_url_resolves(client: Client, make_resident: Callable[..., Resident]) -> None:
    """A slug urls.py cannot route would put a dead link in the tab strip on every page load."""
    client.force_login(make_resident(email="a@gahk.dk"))

    for channel in channels.CHANNELS:
        assert client.get(channel.url).status_code == 200, channel.slug


# --- who reacted --------------------------------------------------------------------------------


def test_reaction_rows_name_the_people_behind_each_emoji(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The panel and the pills are rendered from one list, so `people` must group and order exactly
    as the counts do — most-used first, ties by first use."""
    author = make_resident(email="a@gahk.dk", first_name="Anton", last_name="Storgaard")
    mette = make_resident(email="b@gahk.dk", first_name="Mette", last_name="Hansen")
    anders = make_resident(email="c@gahk.dk", first_name="Anders", last_name="Bo")
    post = QuickPost.objects.create(author=author, content="Kaffe?")
    QuickReaction.objects.create(post=post, author=author, emoji=PARTY)
    QuickReaction.objects.create(post=post, author=mette, emoji=THUMB)
    QuickReaction.objects.create(post=post, author=anders, emoji=THUMB)

    rows = reactions_for(post, author.pk)

    # THUMB has two, so it sorts ahead of PARTY even though PARTY was used first.
    assert [r["emoji"] for r in rows] == [THUMB, PARTY]
    assert rows[0]["people"] == ["Mette Hansen", "Anders Bo"]  # in the order they reacted
    assert rows[1]["people"] == ["Anton Storgaard"]


def test_the_feed_shows_who_reacted_and_with_what(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk", first_name="Anton", last_name="Storgaard")
    post = QuickPost.objects.create(author=author, content="Kaffe?")
    QuickReaction.objects.create(post=post, author=author, emoji=THUMB)
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert "who-list" in body
    assert "Anton Storgaard" in body


def test_no_reader_panel_when_nobody_has_reacted(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """An empty panel behind a button that says "see who reacted" is worse than no button."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe?")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert "who-picker" not in body


def test_both_reaction_panels_are_overlays_with_a_backdrop(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The panels are fixed-position overlays over a backdrop, not absolutely positioned beside
    their summary: anchored to the "+" button — which sits after the pills — a message with several
    reactions opened the picker off the right edge of a phone. The backdrop must be a real element,
    because a click on a ::before pseudo-element targets its originating element and so could never
    be told apart from a click inside the picker (see frontend/src/feed.ts)."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe?")
    QuickReaction.objects.create(post=post, author=author, emoji=THUMB)
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()
    # Scoped to the reaction row rather than counted over the page: the composer's duration sheet is
    # a `.pop` too (#192), so a page-wide count measures something other than this test's subject.
    row = body.split('<form class="composer"', 1)[0].split('id="reactions-', 1)[1]

    assert row.count('class="pop-backdrop"') == 2  # one per panel
    assert row.count('class="pop-panel"') == 2
    assert 'class="pop who-picker"' in row
    assert 'class="pop emoji-picker"' in row


def test_the_reaction_row_survives_a_toggle_with_its_reader_panel(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The toggle re-renders only this row, so it has to carry the panel back with it — otherwise
    reacting would make the "who reacted" button vanish until the next poll."""
    author = make_resident(email="a@gahk.dk", first_name="Anton", last_name="Storgaard")
    post = QuickPost.objects.create(author=author, content="Kaffe?")
    client.force_login(author)

    body = react(client, post, THUMB).content.decode()  # type: ignore[attr-defined]

    assert "who-list" in body
    assert "Anton Storgaard" in body


def test_deleting_a_message_asks_first(client: Client, make_resident: Callable[..., Resident]) -> None:
    """The delete control is a bare x on every message in a scrolling feed, and purge_expired is a
    HARD delete with no history to restore from — so a mis-tap has to be recoverable at the point of
    the tap or not at all. The message text is quoted so a moderator can see which one they are
    about to remove."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe i koekkenet")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert "return confirm(" in body
    assert "Kaffe i koekkenet" in body


def test_the_confirmation_survives_the_poll_re_rendering_the_row(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """It is an inline onsubmit rather than a delegated listener precisely so the 20-second swap
    cannot leave a message whose delete no longer asks."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)

    assert "return confirm(" in client.get(FEED_URL + "opslag").content.decode()


def test_the_reader_panel_lists_one_row_per_person(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Comma-joining a whole group onto one line stopped being readable as soon as a post got
    popular. A row each, so the list scrolls and can be scanned.

    There is now one panel PER EMOJI rather than one listing everybody, so the emoji no longer has
    to repeat beside every name — it is in the panel's own title. What still has to hold is that a
    person gets a row, that the rows land in the panel belonging to the emoji they used, and that
    the panels come in the same order as the pills above them."""
    author = make_resident(email="a@gahk.dk", first_name="Anton", last_name="Storgaard")
    mette = make_resident(email="b@gahk.dk", first_name="Mette", last_name="Hansen")
    anders = make_resident(email="c@gahk.dk", first_name="Anders", last_name="Bo")
    post = QuickPost.objects.create(author=author, content="Kaffe?")
    for person in (author, mette):
        QuickReaction.objects.create(post=post, author=person, emoji=THUMB)
    QuickReaction.objects.create(post=post, author=anders, emoji=PARTY)
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert body.count('class="who-row"') == 3  # one per reaction, not one per emoji
    assert body.count('class="pop who-picker"') == 2  # one panel per emoji, not one for the post

    # Slice on the panel ids, not the bare keys -- the pills reference the same keys in data-who.
    thumb_panel = body[body.index(f'id="who-{post.pk}-1"') : body.index(f'id="who-{post.pk}-2"')]
    assert "Anton Storgaard" in thumb_panel
    assert "Mette Hansen" in thumb_panel
    assert "Anders Bo" not in thumb_panel  # he used the other emoji

    # The pills' order carries into the panels: THUMB has two reactions, so its panel comes first.
    assert body.index("Mette Hansen") < body.index("Anders Bo")


def test_holding_a_reaction_pill_is_what_opens_the_reader_panel(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The 👥 pill that used to sit after the reactions is gone, so the pills themselves have to
    carry the way in.

    Each pill points at its own panel by id, which is what frontend/src/feed.ts binds the hold,
    hover, right-click and Shift+Enter gestures to."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe?")
    QuickReaction.objects.create(post=post, author=author, emoji=THUMB)
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert f'data-who="who-{post.pk}-1"' in body
    assert f'id="who-{post.pk}-1"' in body
    assert 'aria-haspopup="dialog"' in body
    # No title attribute: a browser only shows one on hover, and hovering already shows the names,
    # so it drew a native tooltip explaining the gesture on top of the tooltip that had just
    # answered the question. See the comment on the pill in _reactions.html.
    assert "title=" not in body.split('class="reaction')[1].split(">")[0]
    # Tapping a pill must still be the toggle, never the panel.
    assert "den_hurtige:toggle_reaction" not in body  # url tag rendered, not left literal
    assert f'hx-post="{FEED_URL}{post.pk}/reaktion"' in body


def test_the_add_reaction_button_spells_itself_out_on_an_untouched_message(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """On a message with no reactions the picker is the only thing in the row, and a bare glyph read
    as an empty slot rather than the control that fills it. The label is CSS-gated on .is-empty so a
    busy message pays nothing for it."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe?")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert 'class="reactions is-empty"' in body
    assert "add-label" in body


# --- thread panel --------------------------------------------------------------------------------


def test_the_feed_loads_only_the_newest_replies_of_each_message(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The feed shows a preview of each thread — its newest replies — and must not slide back into
    loading every reply of every message on every poll, which it once did to print the number "3".

    So: ONE query selects replies, however many messages there are (views.LATEST_REPLIES, a window
    function), and it brings back the newest REPLY_PREVIEW of each and nothing older."""
    author = make_resident(email="a@gahk.dk")
    for n in range(3):
        post = QuickPost.objects.create(author=author, content=f"Besked {n}")
        for k in ("gammelt", "nyere", "nyeste"):
            QuickComment.objects.create(post=post, author=author, content=f"Svar {n} {k}")
    client.force_login(author)
    client.get(FEED_URL + "opslag")  # warm

    with CaptureQueriesContext(connection) as captured:
        body = client.get(FEED_URL + "opslag").content.decode()

    # FROM, not a bare table-name match: the reply-count annotate LEFT JOINs the comment table into
    # the posts query. What is counted here is queries that SELECT the replies themselves.
    loaded = [q for q in captured.captured_queries if 'FROM "den_hurtige_quickcomment"' in q["sql"]]
    assert len(loaded) == 1, loaded
    assert REPLY_PREVIEW == 2  # the fixture above is written for two
    for n in range(3):
        assert f"Svar {n} nyeste" in body
        assert f"Svar {n} nyere" in body
        assert f"Svar {n} gammelt" not in body, "older replies stay in the thread panel"
    assert "3 svar" in body  # the count is of all of them


def test_the_reply_preview_reads_oldest_first_and_offers_the_rest(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The slice is taken newest-first and turned round, so the preview reads down into the newest
    reply the way the conversation does — and says that there is more when there is."""
    author = make_resident(email="a@gahk.dk")
    long_thread = QuickPost.objects.create(author=author, content="Lang tråd")
    for k in ("først", "så", "til sidst"):
        QuickComment.objects.create(post=long_thread, author=author, content=f"Svar {k}")
    short_thread = QuickPost.objects.create(author=author, content="Kort tråd")
    QuickComment.objects.create(post=short_thread, author=author, content="Eneste svar")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert body.index("Svar så") < body.index("Svar til sidst")
    long_preview = body.split(f'id="msg-{long_thread.pk}"')[1].split("</article>")[0]
    short_preview = body.split(f'id="msg-{short_thread.pk}"')[1].split("</article>")[0]
    assert "Se alle" in long_preview
    assert "Se alle" not in short_preview, "nothing more to see than what is shown"


def test_the_reply_count_costs_no_extra_query_per_message(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The count is an annotate on the posts query, so N messages stay one query. A per-post
    `post.comments.count()` in the template would be the N+1 this replaced."""
    author = make_resident(email="a@gahk.dk")
    for n in range(4):
        post = QuickPost.objects.create(author=author, content=f"Besked {n}")
        QuickComment.objects.create(post=post, author=author, content="Svar")
    client.force_login(author)
    client.get(FEED_URL + "opslag")  # warm

    with CaptureQueriesContext(connection) as captured:
        client.get(FEED_URL + "opslag")

    counted = [
        q
        for q in captured.captured_queries
        if "den_hurtige_quickpost" in q["sql"] and "COUNT" in q["sql"].upper()
    ]
    assert len(counted) == 1, counted


def test_the_feed_shows_the_thread_under_its_message_and_no_reply_form(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The newest replies are previewed under their message, inside a link to the thread — and there
    is still no reply FORM per message, which once rendered on every message, open or not. Answering
    from the feed goes through the one composer at the bottom (data-reply-* and frontend/src/
    feed.ts), so nothing per message has to hold a text box."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    for text in ("Ja", "Kom forbi"):
        QuickComment.objects.create(post=post, author=author, content=text)
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert "2 svar" in body
    assert f'href="{FEED_URL}{post.pk}/traad"' in body
    assert "Kom forbi" in body
    assert "reply-form" not in body


def test_a_message_with_replies_is_marked_differently_from_one_without(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """A thread must be visible on the feed without reading the action row — and a message with no
    replies must not pretend to have one. The thread is the preview block, with the speech-bubble
    glyph and the count; the "Svar" action is on both, because answering is offered either way.

    Asserted on ONE feed containing both messages rather than on two requests: what matters is
    that they differ from each other in the same view, which is the thing a reader compares.
    """
    author = make_resident(email="a@gahk.dk")
    threaded = QuickPost.objects.create(author=author, content="Boremaskine?")
    QuickComment.objects.create(post=threaded, author=author, content="Ja")
    lonely = QuickPost.objects.create(author=author, content="Ingen svar her")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()
    with_thread = body.split(f'id="msg-{threaded.pk}"')[1].split("</article>")[0]
    without = body.split(f'id="msg-{lonely.pk}"')[1].split("</article>")[0]

    assert 'class="thread-preview"' in with_thread
    assert 'class="thread-preview"' not in without
    assert 'class="msg-reply"' in with_thread
    assert 'class="msg-reply"' in without
    # The glyph and the count ride in the preview, and the count stays one unbroken string.
    preview = with_thread.split('class="thread-preview"')[1]
    assert "#i-chat" in preview
    assert "1 svar" in preview


def test_the_thread_panel_lives_outside_the_polled_region(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """#js-thread is a sibling of #js-feed, never inside it.

    Inside, the 5s morph would rebuild the panel under the reader and destroy it outright when the
    parent message expired — and #js-feed is overflow-y:auto, so a full-screen phone panel would be
    clipped by it. This asserts the polled fragment cannot contain the panel."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)

    polled = client.get(FEED_URL + "opslag").content.decode()
    page = client.get(FEED_URL).content.decode()

    # The CONTAINER, not the string: every reply preview in the feed legitimately carries
    # hx-target="#js-thread", which is how it reaches a container outside its own swap.
    assert 'id="js-thread"' not in polled, "the panel is inside the region that gets morphed"
    assert 'id="js-thread"' in page
    assert page.index('id="js-feed"') < page.index('id="js-thread"')


def test_the_thread_panel_refreshes_itself(client: Client, make_resident: Callable[..., Resident]) -> None:
    """Being outside #js-feed means it gets no refresh from the feed's, so the fragment brings its
    own — on its ROOT, morphed by outerHTML, so the trigger survives its own swap. The trigger is a
    live signal with the 5s poll as its fallback (see test_live.py)."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)

    fragment = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()

    assert f'hx-get="{FEED_URL}{post.pk}/traad"' in fragment
    assert 'hx-trigger="gahk-live, every 5s' in fragment
    assert 'hx-swap="morph:outerHTML"' in fragment


def test_the_reply_composer_is_shielded_from_the_morph(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """idiomorph's ignoreActiveValue only spares the field being typed INTO. Type half a reply, tap
    a reaction, and the panel's own poll would overwrite it with the server's empty value.
    data-morph-skip is what feed.ts keys off to leave the whole form alone."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)

    fragment = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()

    form = fragment.split('class="reply-form"')[1].split(">")[0]
    assert "data-morph-skip" in form


def test_a_reply_through_htmx_returns_only_the_reply_list(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The list, not the whole panel — the form carries data-morph-skip, so a response that
    replaced the panel would skip the form and leave the sent text sitting in the box."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    client.force_login(author)

    response = client.post(
        f"{FEED_URL}{post.pk}/kommentar", {"content": "Ja, kom forbi"}, HTTP_HX_REQUEST="true"
    )

    assert response.status_code == 200
    body = response.content.decode()
    assert "Ja, kom forbi" in body
    assert "reply-form" not in body, "the form is inside the swap target, so it can never reset"


def test_a_reply_error_reaches_the_panel_instead_of_the_session(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Without JS these surfaced on the redirect. A reply posted through htmx never reloads the
    page, so an empty-comment warning would sit unread in the session until something else
    navigated."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    client.force_login(author)

    response = client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "  "}, HTTP_HX_REQUEST="true")

    assert response.status_code == 200
    # Wording tracks what is actually required now: text OR a photo, not text alone.
    assert "Skriv et svar, eller vedhæft et billede" in response.content.decode()


def test_a_reply_can_be_a_photo_with_no_text(
    client: Client,
    make_resident: Callable[..., Resident],
    settings: object,
    tmp_path: Path,
) -> None:
    """ "Her, se" is a whole answer in a house chat, and requiring a caption for it only produced
    replies reading "billede" and ".".

    The ordering inside views.create_comment is what this pins: the upload has to be resolved BEFORE
    the emptiness check, or a blank `content` is rejected while the photo is still sitting unread in
    request.FILES."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    helper = make_resident(email="b@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Hvilken slags pære?")
    client.force_login(helper)
    image = SimpleUploadedFile("paere.jpg", bytes.fromhex("ffd8ff") + b"x" * 512, content_type="image/jpeg")

    response = client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "", "image": image})

    assert response.status_code in (200, 302)
    comment = QuickComment.objects.get()
    assert comment.content == ""
    assert comment.image.name.startswith("quick_comments/")


def test_a_reply_with_neither_text_nor_photo_is_still_refused(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Dropping `required` from the input moved this check to the server; it did not remove it.
    An empty press must still produce nothing but a message."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    client.force_login(author)

    response = client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "   "}, HTTP_HX_REQUEST="true")

    assert QuickComment.objects.count() == 0
    assert "Skriv et svar, eller vedhæft et billede" in response.content.decode()


def test_a_rejected_photo_with_no_text_reports_both_what_and_why(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """_validated_image returns None for "nothing attached" and for "attached but refused" alike, so
    a bad photo with no caption falls through to the empty-reply branch. That is the right landing
    place — there is genuinely nothing to save — but on its own it would explain only half of it, so
    the upload warning has to arrive beside it or the photo silently "did not count"."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Hvilken slags pære?")
    client.force_login(author)
    # An SVG: refused by core.uploads because it executes script when opened from our own /media/.
    bad = SimpleUploadedFile(
        "evil.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>", content_type="image/svg+xml"
    )

    response = client.post(
        f"{FEED_URL}{post.pk}/kommentar", {"content": "", "image": bad}, HTTP_HX_REQUEST="true"
    )
    body = response.content.decode()

    assert QuickComment.objects.count() == 0
    assert "Billedet blev ikke gemt" in body  # why the photo did not count
    assert "Skriv et svar, eller vedhæft et billede" in body  # and why the reply did not land


def test_a_photo_only_reply_notifies_with_a_body_rather_than_a_blank(
    client: Client,
    make_resident: Callable[..., Resident],
    pushes: list,
    tmp_path: Path,
    settings: object,
) -> None:
    """push.preview("") is "", and a notification with an empty body reads on a lock screen as
    though it failed to load."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    helper = make_resident(email="b@gahk.dk")
    subscribe(author, "https://push.example/author")
    post = QuickPost.objects.create(author=author, content="Hvilken slags pære?")
    client.force_login(helper)
    image = SimpleUploadedFile("paere.jpg", bytes.fromhex("ffd8ff") + b"x" * 512, content_type="image/jpeg")

    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "", "image": image})

    (recipients, payload) = pushes[0]
    assert recipients == [author.pk]
    assert payload["body"].strip(), "a blank body reads as a failed notification"
    assert "Billede" in payload["body"]
    assert helper.full_name in payload["head"]


def test_an_archived_thread_still_opens_but_read_only_and_without_polling(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """This used to answer "gone" on both halves, which was true then and is a lie now.

    It is also the case that matters most for the deep link: a reply notification sends a
    ?traad=<pk> URL and is routinely opened the next morning, by which time the message has
    archived. The conversation renders; the reply form does not; and the panel drops its 5s poll,
    because nothing about an archived message can ever change."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(
        author=author, content="Kaffe", expires_at=timezone.now() - timedelta(minutes=1)
    )
    client.force_login(author)

    fragment = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true")
    assert fragment.status_code == 200
    body = fragment.content.decode()
    assert "Kaffe" in body
    assert "hx-trigger" not in body, "an archived panel polls for an answer that cannot change"
    assert "reply-form" not in body, "an archived thread offers nowhere to reply"

    page = client.get(f"{FEED_URL}{post.pk}/traad")
    assert page.status_code == 200
    assert "Kaffe" in page.content.decode()


def test_a_deleted_post_still_gives_a_notice_to_the_panel_and_404_to_the_page(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The "gone" branch survives archiving — it just stopped being reachable by expiry. A message
    an administrator removed still has to answer something, and the fragment must not poll for it."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    pk = post.pk
    client.force_login(author)
    post.delete()

    fragment = client.get(f"{FEED_URL}{pk}/traad", HTTP_HX_REQUEST="true")
    assert fragment.status_code == 200
    assert "findes ikke længere" in fragment.content.decode()
    assert "hx-trigger" not in fragment.content.decode()

    assert client.get(f"{FEED_URL}{pk}/traad").status_code == 404


def test_a_thread_in_a_restricted_channel_is_404(
    client: Client, make_resident: Callable[..., Resident], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-post endpoints resolve a post by pk alone, which says nothing about whether the
    caller may read the CHANNEL it lives in. That mattered less while they were all writes; a
    thread is a READ, so guessing a pk would otherwise hand over a restricted channel's
    contents."""
    secret = Channel("internt", "Internt", "flash", "", roles=(Role.INSPEKTION,))
    monkeypatch.setattr(channels, "CHANNELS", (*channels.CHANNELS, secret))
    monkeypatch.setattr(channels, "BY_SLUG", {c.slug: c for c in channels.CHANNELS})
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Fortroligt", channel="internt")
    client.force_login(make_resident(email="b@gahk.dk"))

    assert client.get(f"{FEED_URL}{post.pk}/traad").status_code == 404
    # The writes go through the same helper, so they answer the same way.
    assert client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "hej"}).status_code == 404
    assert client.post(f"{FEED_URL}{post.pk}/reaktion", {"emoji": THUMB}).status_code == 404


def test_the_thread_page_stands_alone_without_htmx(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The reply preview has a real href, so the thread works with no JavaScript at all — that is
    what keeps the no-JS path the old <details> had."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    QuickComment.objects.create(post=post, author=author, content="Ja, kom forbi")
    client.force_login(author)

    body = client.get(f"{FEED_URL}{post.pk}/traad").content.decode()

    assert "<html" in body  # a whole page, not a fragment
    assert "Boremaskine?" in body
    assert "Ja, kom forbi" in body
    assert "reply-form" in body


def test_reactions_still_work_from_inside_a_thread(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The panel is deliberately an in-flow box with no z-index and no resting transform, because a
    stacking context would trap every `.pop` inside it. The pickers being present here is the half
    of that contract a server test can hold."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    QuickReaction.objects.create(post=post, author=author, emoji=THUMB)
    client.force_login(author)

    fragment = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()

    assert f'hx-post="{FEED_URL}{post.pk}/reaktion"' in fragment
    assert "pop-backdrop" in fragment
    assert "emoji-picker" in fragment


def test_a_reply_notification_deep_links_to_the_thread(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """Tapping "Anders svarede" used to land at the bottom of the channel, leaving you to find the
    message it was about — which, in a feed where everything expires, may already be gone."""
    author = make_resident(email="a@gahk.dk")
    commenter = make_resident(email="b@gahk.dk")
    subscribe(author, "https://push.example/author")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")

    client.force_login(commenter)
    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "Ja"})

    (_recipients, payload) = pushes[0]
    assert payload["url"] == push.absolute(f"{FEED_URL}?traad={post.pk}")


def test_the_channel_page_pre_opens_a_requested_thread(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """What makes that deep link work: ?traad= wires the empty panel container to fetch on load."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)

    body = client.get(f"{FEED_URL}?traad={post.pk}").content.decode()

    assert f'hx-get="{FEED_URL}{post.pk}/traad"' in body
    assert 'hx-trigger="load"' in body
    # Junk must not blow the page up — the panel's own request does the validating.
    assert client.get(f"{FEED_URL}?traad=nonsense").status_code == 200


def test_the_feed_morphs_its_poll_instead_of_replacing_the_list(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The poll patches the existing DOM rather than swapping it out.

    A plain innerHTML swap threw away scroll position, collapsed open reply threads and deleted
    half-typed replies, which is why ~40 lines of frontend/src/feed.ts existed to defend against the
    page's own refresh. Morphing leaves untouched nodes untouched, so that defence is gone -- and if
    this attribute ever reverts to a plain swap, the guards will not come back with it.
    """
    client.force_login(make_resident(email="a@gahk.dk"))

    body = client.get(FEED_URL).content.decode()

    assert 'hx-ext="morph"' in body
    assert 'hx-swap="morph:innerHTML"' in body


def test_the_feed_falls_back_to_polling_every_five_seconds(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """20s read as broken in a chat. The interval only became safe to shorten once the swap stopped
    being destructive -- the two changes belong together, so this pins the pair. The feed is live
    over a WebSocket now, and 5s is what it falls back to while that is down (test_live.py)."""
    client.force_login(make_resident(email="a@gahk.dk"))

    body = client.get(FEED_URL).content.decode()

    assert 'hx-trigger="gahk-live, every 5s [' in body


def test_the_poll_still_returns_the_whole_list(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Deliberately NOT an incremental "only what is new" endpoint. Traffic was never the problem at
    this scale, and sending everything is what keeps deletions, expiry, reaction counts and new
    replies correct without a second reconciliation path. Morphing makes the full response cheap to
    apply, so the two decisions depend on each other."""
    author = make_resident(email="a@gahk.dk")
    for n in range(3):
        QuickPost.objects.create(author=author, content=f"Besked {n}")
    client.force_login(author)

    body = client.get(FEED_URL + "opslag").content.decode()

    for n in range(3):
        assert f"Besked {n}" in body


# --- the archive ---------------------------------------------------------------------------------
#
# Messages leave the feed on a timer and are ARCHIVED, never deleted (den_hurtige/models.py). These
# tests cover the two halves of that promise: everything is still there, and none of it can be
# written to any more.

ARCHIVE_URL = FEED_URL + "arkiv"


def archived_post(author: Resident, content: str, *, days_ago: float = 1.0, **kwargs: object) -> QuickPost:
    """A post whose timer ran out `days_ago` days ago, written a minute before that.

    `created_at` is auto_now_add, so it has to be forced with an UPDATE afterwards — which is
    exactly why it is worth a helper: every archive test needs a message with a real position in
    history, and a queryset `.update()` is the only way to put one there.
    """
    written = timezone.now() - timedelta(days=days_ago)
    post = QuickPost.objects.create(
        author=author, content=content, expires_at=written + timedelta(minutes=1), **kwargs
    )
    QuickPost.objects.filter(pk=post.pk).update(created_at=written)
    post.refresh_from_db()
    return post


def test_the_archive_lists_what_has_left_the_feed_and_nothing_that_has_not(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "Kaffe i gaar")
    QuickPost.objects.create(author=author, content="Kaffe lige nu")
    client.force_login(author)

    body = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()

    assert "Kaffe i gaar" in body
    assert "Kaffe lige nu" not in body, "the archive is the other half of the feed, not a superset"


def test_the_archive_reads_forwards_into_the_live_feed(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """A chunk is PREPENDED above the live messages, so it has to read downwards into them like the
    rest of the conversation: oldest at the top, newest against the divider. The query still walks
    backwards — the interesting end of an archive is the recent one — so this pins the turn-around,
    which is the part that would silently invert."""
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "gammel-foerst", days_ago=3.0)
    archived_post(author, "gammel-sidst", days_ago=2.9)
    archived_post(author, "ny-foerst", days_ago=1.0)
    archived_post(author, "ny-sidst", days_ago=0.9)
    client.force_login(author)

    body = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()
    order = [body.index(t) for t in ("gammel-foerst", "gammel-sidst", "ny-foerst", "ny-sidst")]

    assert order == sorted(order), "the chunk must read oldest-first, straight into the live feed"


def test_the_archive_is_scoped_to_the_channel_it_was_opened_from(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "Herinde")
    archived_post(author, "Ovre i den anden", channel=OTHER)
    client.force_login(author)

    body = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()

    assert "Herinde" in body
    assert "Ovre i den anden" not in body


def test_the_archive_of_a_restricted_channel_is_refused(
    client: Client, make_resident: Callable[..., Resident], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive is a READ over every message a channel has ever held, so it is the widest leak
    in the feature if it forgets the per-channel roles. Same answer as every other surface: the
    page 404s rather than 403ing, because a 403 confirms the channel exists."""
    secret = Channel("internt", "Internt", "flash", "", roles=(Role.INSPEKTION,))
    monkeypatch.setattr(channels, "CHANNELS", (*channels.CHANNELS, secret))
    monkeypatch.setattr(channels, "BY_SLUG", {c.slug: c for c in channels.CHANNELS})
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "Hemmeligt", channel="internt")
    client.force_login(author)

    assert client.get(ARCHIVE_URL + "?kanal=internt").status_code == 404
    fragment = client.get(ARCHIVE_URL + "?kanal=internt", HTTP_HX_REQUEST="true")
    assert fragment.status_code == 204, "an error body swapped into the panel is worse than nothing"
    assert b"Hemmeligt" not in fragment.content


def test_the_archive_returns_204_for_an_expired_session(client: Client) -> None:
    """Same gate as the poll and the thread panel: htmx follows redirects, so @access_required here
    would swap the login page into the archive panel."""
    response = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true")

    assert response.status_code == 204
    assert response.content == b""


def test_an_archived_message_cannot_be_replied_to(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    post = archived_post(author, "Kaffe")
    client.force_login(author)

    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "for sent"})

    assert not QuickComment.objects.exists()


def test_an_archived_message_cannot_be_reacted_to(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    post = archived_post(author, "Kaffe")
    client.force_login(author)

    response = react(client, post, THUMB)

    assert not QuickReaction.objects.exists()
    # Answered with the row as it stands rather than a 404: the archive draws no pressable pills, so
    # reaching here means the page went stale under somebody's thumb, and a 404 would leave the
    # live-looking row on screen with the tap appearing to have been lost.
    assert response.status_code == 200


def test_an_archived_message_cannot_be_deleted_by_its_author(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    post = archived_post(author, "Kaffe")
    client.force_login(author)

    client.post(f"{FEED_URL}{post.pk}/slet")

    assert QuickPost.objects.filter(pk=post.pk).exists()


def test_an_archived_message_cannot_be_deleted_by_a_moderator_either(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The check is ordered BEFORE the permission check on purpose: the two answers are "you may
    not" and "this cannot be done", and the second is the true one. Ordered the other way, a
    moderator would get a 403 and an author a friendly message, for identical requests."""
    author = make_resident(email="a@gahk.dk")
    post = archived_post(author, "Kaffe")
    moderator = make_resident(email="mod@gahk.dk", roles=[Role.INSPEKTION])
    client.force_login(moderator)

    response = client.post(f"{FEED_URL}{post.pk}/slet")

    assert response.status_code == 302, "refused with a message, not a 403"
    assert QuickPost.objects.filter(pk=post.pk).exists()


def test_a_live_message_can_still_be_deleted(client: Client, make_resident: Callable[..., Resident]) -> None:
    """The counterweight to the four tests above. "Archived messages cannot be deleted" must not
    quietly become "nothing can be deleted" — an author who has just posted to the wrong channel
    still needs to take it back."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Ups")
    client.force_login(author)

    client.post(f"{FEED_URL}{post.pk}/slet")

    assert not QuickPost.objects.filter(pk=post.pk).exists()


def test_the_archive_renders_no_control_that_would_write(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The server refuses all three regardless; this is about not offering them. A reaction picker
    or a delete cross that answers "no" is a worse answer than one that is not there."""
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "Kaffe")
    client.force_login(author)

    body = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()

    assert "emoji-picker" not in body, "nothing to react with"
    assert "msg-del" not in body, "nothing to delete with"
    assert "data-msg-swipe" not in body, "no gesture that fires a control which is not there"
    assert "msg-expiry" not in body, "a countdown to a moment that has passed"


def test_an_archived_message_links_to_its_thread_like_any_other(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The archive draws the same reply preview the live feed does, linking to the same panel.

    The thread was briefly inlined in full behind a <details>, which meant a reader had to learn a
    second control to open the same conversation one screen higher up. What makes an archived
    thread safe is that the PANEL refuses writes (no reply form, no reactions, no poll), and that
    the message offers no "Svar" — not that the conversation is hidden."""
    author = make_resident(email="a@gahk.dk")
    post = archived_post(author, "Hvem har min boremaskine")
    QuickComment.objects.create(post=post, author=author, content="Den staar i kaelderen")
    client.force_login(author)

    body = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()

    assert "1 svar" in body
    assert f"/den-hurtige/{post.pk}/traad" in body
    assert "Den staar i kaelderen" in body, "the preview, as on the live feed"
    assert "data-reply-url" not in body, "nothing in the archive can be answered"

    panel = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()
    assert "Den staar i kaelderen" in panel
    assert "reply-form" not in panel, "read the thread, do not answer it"


def test_the_archive_pages_with_a_cursor_and_keeps_a_day_whole(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Two rules in one scroll, because they only interact at the chunk boundary.

    The cursor is an instant rather than an offset: new messages arrive at the TOP of this list, so
    `?side=2` would slide by however many archived in between and show one twice. And a day is never
    split, so its heading appears once with everything under it — which means the first chunk stops
    short of ARCHIVE_PAGE rather than cutting a day in half.
    """
    author = make_resident(email="a@gahk.dk")
    # Four days of twelve. Two days fit inside a chunk of ARCHIVE_PAGE (30) and the third does not,
    # so the first chunk has to stop at 24 rather than cut the third day in half — which is the
    # behaviour under test, and is invisible if every day happens to fill a chunk on its own.
    # Each day is anchored to local noon: the twelve messages of a day are spread over ~3 hours, and
    # anchored to `now` they straddled local midnight whenever the suite ran shortly after it, which
    # split a day in two and moved the chunk boundary this test asserts on.
    now = timezone.localtime()
    since_noon = (now - now.replace(hour=12, minute=0, second=0, microsecond=0)).total_seconds() / 86400
    for day in (1, 2, 3, 4):
        for n in range(12):
            archived_post(author, f"d{day}-n{n}", days_ago=day + since_noon + n / 100)
    client.force_login(author)

    first = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()
    cursor = re.search(r"inden=([^&\"]+)", first)
    assert cursor, "a chunk that left messages behind must carry a cursor to them"

    assert "d1-n0" in first and "d2-n11" in first
    assert "d3-n0" not in first, "the chunk stopped short rather than splitting the third day"

    second = client.get(
        f"{ARCHIVE_URL}?mere=1&inden={cursor.group(1)}", HTTP_HX_REQUEST="true"
    ).content.decode()
    assert "d3-n0" in second and "d4-n11" in second
    assert "d1-n0" not in second, "the cursor must not hand back what the first chunk already had"
    assert "d2-n11" not in second, "nor the message the cursor was taken from"


def test_a_junk_cursor_reopens_the_archive_at_the_top(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """A mangled cursor is a reader's worst case, not a 400 in the middle of an infinite scroll."""
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "Kaffe")
    client.force_login(author)

    response = client.get(ARCHIVE_URL + "?inden=ikke-en-dato", HTTP_HX_REQUEST="true")

    assert response.status_code == 200
    assert "Kaffe" in response.content.decode()


def test_the_feed_says_the_archive_is_up_there_but_does_not_fetch_it(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The divider is the instruction; the sentinel waits for a gesture and nothing else.

    `intersect` used to sit on that sentinel, and on the commonest page there is — a channel holding
    one short message, which does not fill the screen — it was visible on load, fired immediately,
    and buried today's message under a screenful of last month. Nothing htmx can raise on its own
    may open the archive."""
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "noget gammelt")
    QuickPost.objects.create(author=author, content="dagens eneste besked")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert "feed-divider" in body
    assert "Træk op" in body
    assert 'hx-trigger="gahk-open-archive"' in body
    assert "intersect" not in body, "the first chunk must not be fetched without being asked for"
    assert "noget gammelt" not in body, "and it must not arrive with the page either"
    assert "dagens eneste besked" in body


def test_an_empty_archive_is_not_advertised(client: Client, make_resident: Callable[..., Resident]) -> None:
    """The counterweight. On a channel whose first message is still live, telling somebody to drag
    up into an empty archive is a worse first impression than saying nothing."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="kun live")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()

    assert "feed-divider" not in body
    assert "gahk-open-archive" not in body


def test_the_archive_page_works_without_htmx(client: Client, make_resident: Callable[..., Resident]) -> None:
    """The no-JS half of the same link, and a URL somebody can bookmark."""
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "Kaffe i gaar")
    client.force_login(author)

    response = client.get(ARCHIVE_URL)

    assert response.status_code == 200
    assert "Kaffe i gaar" in response.content.decode()


def test_the_scroll_ends_with_a_marker_rather_than_running_out(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The last chunk carries no sentinel — otherwise something would be left on the page still
    asking for more — so it says where the archive stops instead."""
    author = make_resident(email="a@gahk.dk")
    archived_post(author, "den allerfoerste")
    client.force_login(author)

    body = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()

    assert "Her begynder" in body
    assert "intersect" not in body, "a sentinel with nothing behind it observes forever"


def test_chunks_after_the_first_keep_loading_as_you_scroll(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Opening the archive is a decision; continuing through it is just scrolling. So the sentinel
    INSIDE a chunk goes back to watching for visibility — stopping to ask again at every chunk
    boundary would be worse than useless."""
    author = make_resident(email="a@gahk.dk")
    for n in range(ARCHIVE_PAGE + 5):
        archived_post(author, f"besked {n}", days_ago=1 + n / 100)
    client.force_login(author)

    body = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()

    assert 'hx-trigger="intersect once root:#js-feed"' in body
    assert "gahk-open-archive" not in body, "that gate is for the first chunk alone"


def test_the_standalone_page_pages_with_plain_links(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The no-JS half. There is no scrolling-to-load without JavaScript, so the page walks the same
    cursor with an "ældre" link — and suppresses the scroll sentinel, or a browser WITH JavaScript
    would have two ways of asking for the same chunk, one of them invisible."""
    author = make_resident(email="a@gahk.dk")
    for n in range(ARCHIVE_PAGE + 5):
        archived_post(author, f"besked {n}", days_ago=1 + n / 100)
    client.force_login(author)

    body = client.get(ARCHIVE_URL).content.decode()

    assert "archive-pager" in body
    assert "inden=" in body, "the pager must carry the cursor to the older chunk"
    assert "intersect once" not in body, "the paged page must not also scroll-load"


def test_the_dev_clock_moves_messages_into_the_archive(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Fast-forward a month and yesterday's chat is history — no waiting, no editing timestamps."""
    from django.test import override_settings

    from core.models import DevClock

    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="SEED Kaffe i koekkenet nu")
    client.force_login(author)

    assert "SEED Kaffe i koekkenet nu" in client.get(FEED_URL).content.decode()

    DevClock.objects.update_or_create(
        pk=1, defaults={"simulated_date": timezone.localdate() + timedelta(days=30)}
    )
    with override_settings(DEBUG=True):
        feed = client.get(FEED_URL).content.decode()
        archive = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()

    assert "SEED Kaffe i koekkenet nu" not in feed, "a month on, it is not live any more"
    assert "SEED Kaffe i koekkenet nu" in archive


def test_a_message_written_under_the_dev_clock_gets_its_full_life(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The other half, and the one that is wrong if only the queryset is fixed: an expiry measured
    from the real clock while the feed filters on the simulated one is born archived."""
    from django.test import override_settings

    from core.models import DevClock

    author = make_resident(email="a@gahk.dk")
    client.force_login(author)
    DevClock.objects.update_or_create(
        pk=1, defaults={"simulated_date": timezone.localdate() + timedelta(days=30)}
    )

    with override_settings(DEBUG=True):
        client.post(FEED_URL + "opret", {"content": "SEED Skrevet i fremtiden", "duration": "2880"})
        body = client.get(FEED_URL).content.decode()

    assert "SEED Skrevet i fremtiden" in body, "written under the dev clock, live under the dev clock"
    assert "2 døgn" in body, "and counting down from it, not from the real clock a month behind"


def test_the_real_clock_is_untouched_when_debug_is_off(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The gate that makes the whole mechanism safe to ship: a DevClock row left in a production
    database must not shift anything. Held here as well as in test_soegvaerelse, because this is
    now the feature with the most to lose from a clock that can be moved."""
    from django.test import override_settings

    from core.models import DevClock

    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="SEED Stadig live")
    client.force_login(author)
    DevClock.objects.update_or_create(
        pk=1, defaults={"simulated_date": timezone.localdate() + timedelta(days=30)}
    )

    with override_settings(DEBUG=False):
        body = client.get(FEED_URL).content.decode()

    assert "SEED Stadig live" in body


def test_reading_the_clock_costs_one_query_however_many_messages(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The reason core.clock memoises. The expiry label alone renders three times per bubble, so an
    un-cached DevClock lookup was a SELECT per read — and the feature that needs the clock most was
    the one that could not afford to ask."""
    from django.test import override_settings

    from core.models import DevClock

    author = make_resident(email="a@gahk.dk")
    for n in range(10):
        QuickPost.objects.create(author=author, content=f"SEED besked {n}")
    client.force_login(author)
    DevClock.objects.update_or_create(pk=1, defaults={"simulated_date": None})

    with override_settings(DEBUG=True), CaptureQueriesContext(connection) as captured:
        client.get(FEED_URL)

    clock_queries = [q for q in captured.captured_queries if "devclock" in q["sql"].lower()]
    assert len(clock_queries) <= 1, f"the clock was read {len(clock_queries)} times in one request"


def test_the_archive_offers_no_reply_affordance_on_a_message_nobody_answered(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Empty, the "N svar" element is an affordance and nothing else — it reads "Svar" and its whole
    job is to say you may answer. In the archive you may not, so on a message nobody ever replied to
    it named an action that is refused. With replies it is doing its other job, which survives
    archiving intact: it is the only evidence a conversation happened, and opening one is a read."""
    author = make_resident(email="a@gahk.dk")
    lonely = archived_post(author, "ingen svarede")
    answered = archived_post(author, "her blev der svaret", days_ago=1.1)
    QuickComment.objects.create(post=answered, author=author, content="et svar")
    client.force_login(author)

    body = client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()

    # The aria-label is the unique marker for the EMPTY affordance; the visible "Svar" is wrapped
    # in template whitespace, and "svar" on its own also matches the "1 svar" case.
    assert "Svar på beskeden" not in body, "there is nothing to answer with in the archive"
    assert "1 svar" in body
    assert f"/den-hurtige/{answered.pk}/traad" in body
    assert f"/den-hurtige/{lonely.pk}/traad" not in body


def test_the_live_feed_still_offers_it(client: Client, make_resident: Callable[..., Resident]) -> None:
    """The counterweight: "Svar" disappearing from the ARCHIVE must not quietly remove it from the
    feed, where an unanswered message is exactly the one that wants inviting."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="ingen svarede endnu")
    client.force_login(author)

    assert "Svar på beskeden" in client.get(FEED_URL).content.decode()


# --- deleting a message: the grace period and the tombstone ---------------------------------------
#
# Two acts split by models.DELETE_GRACE: inside five minutes the row is destroyed, after it the
# message becomes a tombstone. Refusal on archived messages is covered in the archive section above.


def aged(author: Resident, content: str, *, minutes: float = 30, **kwargs: object) -> QuickPost:
    """A live message written `minutes` ago — past DELETE_GRACE by default, and never archived, so
    these tests exercise the grace period alone."""
    written = timezone.now() - timedelta(minutes=minutes)
    post = QuickPost.objects.create(author=author, content=content, **kwargs)
    QuickPost.objects.filter(pk=post.pk).update(created_at=written)
    post.refresh_from_db()
    return post


def test_deleting_within_five_minutes_leaves_nothing_behind(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The slip nobody has read yet — a tombstone would advertise it more loudly than the message."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Ups", minutes=1)
    client.force_login(author)

    client.post(f"{FEED_URL}{post.pk}/slet")

    assert not QuickPost.objects.filter(pk=post.pk).exists()


def test_deleting_after_five_minutes_leaves_a_tombstone(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The row survives, holding the message's place; the message does not."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Noget jeg fortryder")
    client.force_login(author)

    client.post(f"{FEED_URL}{post.pk}/slet")

    post.refresh_from_db()
    assert post.deleted_at is not None
    assert post.is_deleted
    assert post.content == "", "the words are gone, not hidden"


def test_the_grace_period_is_measured_from_writing_not_from_expiry(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Both plausible off-by-ones fail silently: `<=` would destroy a message somebody had just
    answered, and measuring from `expires_at` would tie the grace period to the chosen duration."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Lige på stregen", minutes=DELETE_GRACE.total_seconds() / 60)
    client.force_login(author)

    client.post(f"{FEED_URL}{post.pk}/slet")

    assert QuickPost.objects.filter(pk=post.pk).exists(), "on the line is past it"
    post.refresh_from_db()
    assert post.is_deleted


def test_a_tombstone_keeps_the_replies_other_people_wrote(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The reason the tombstone exists: deleting your own message is not authority over the answers
    to it."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    post = aged(author, "Nogen der har en boremaskine?")
    QuickComment.objects.create(post=post, author=other, content="Ja, kom forbi")
    client.force_login(author)

    client.post(f"{FEED_URL}{post.pk}/slet")

    assert QuickComment.objects.filter(post=post).count() == 1
    assert QuickComment.objects.get(post=post).content == "Ja, kom forbi"


def test_a_tombstone_drops_the_reactions_that_were_on_it(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Unlike the replies: a reaction is an opinion about content nobody can read any more."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    post = aged(author, "Kage i køkkenet")
    QuickReaction.objects.create(post=post, author=other, emoji="👍")
    client.force_login(author)

    client.post(f"{FEED_URL}{post.pk}/slet")

    assert not QuickReaction.objects.filter(post=post).exists()


def test_a_tombstones_photograph_is_erased_from_storage(
    client: Client,
    make_resident: Callable[..., Resident],
    settings: object,
    tmp_path: Path,
    django_capture_on_commit_callbacks: Callable,
) -> None:
    """The row survives, so the post_delete receiver never fires — without soft_delete calling
    core.files itself the photograph would stay in the bucket with nothing pointing at it."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    post = aged(
        author,
        "Se her",
        image=SimpleUploadedFile("k.jpg", b"jpegbytes", content_type="image/jpeg"),
    )
    stored = tmp_path / post.image.name
    assert stored.is_file()
    client.force_login(author)

    with django_capture_on_commit_callbacks(execute=True):
        client.post(f"{FEED_URL}{post.pk}/slet")

    assert not stored.exists(), "the file goes even though the row stays"
    post.refresh_from_db()
    assert post.image.name == ""


def test_the_feed_draws_a_tombstone_where_the_message_was(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Hemmeligheden")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")

    body = client.get(FEED_URL).content.decode()

    assert "Besked slettet" in body
    assert "Hemmeligheden" not in body, "the text must not survive anywhere in the render"
    assert f'id="msg-{post.pk}"' in body, "it still holds its place in the conversation"


def test_a_tombstone_offers_no_control_that_would_write(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The server refuses all of these regardless; this is about not offering them."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Noget")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")

    body = client.get(FEED_URL).content.decode()

    assert "msg-del" not in body, "nothing left to delete"
    assert "emoji-picker" not in body, "nothing to react to"
    assert "msg-expiry" not in body, "a countdown on behalf of a message nobody can read"
    assert "Svar på beskeden" not in body, "no invitation to answer a message that is gone"


def test_a_tombstone_still_links_to_the_thread_it_started(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The counterweight: the replies outlive the message and this link is the only way to them."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    post = aged(author, "Nogen der har en boremaskine?")
    QuickComment.objects.create(post=post, author=other, content="Ja, kom forbi")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")

    body = client.get(FEED_URL).content.decode()

    assert "1 svar" in body
    assert f"/den-hurtige/{post.pk}/traad" in body


def test_a_tombstone_cannot_be_replied_to(client: Client, make_resident: Callable[..., Resident]) -> None:
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    post = aged(author, "Noget")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")
    client.force_login(other)

    client.post(f"{FEED_URL}{post.pk}/kommentar", {"content": "et svar"})

    assert not QuickComment.objects.filter(post=post).exists()


def test_a_tombstone_cannot_be_reacted_to(client: Client, make_resident: Callable[..., Resident]) -> None:
    """Answered with the now-empty row rather than a 404, for the same reason the archive is: a 404
    would leave the live-looking row on screen and the tap appearing to have been lost."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    post = aged(author, "Noget")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")
    client.force_login(other)

    response = client.post(f"{FEED_URL}{post.pk}/reaktion", {"emoji": "👍"})

    assert response.status_code == 200
    assert not QuickReaction.objects.filter(post=post).exists()


def test_a_tombstone_cannot_be_deleted_a_second_time(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Refused outright, rather than succeeding at doing nothing and reporting success."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Noget")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")
    first = QuickPost.objects.get(pk=post.pk).deleted_at

    response = client.post(f"{FEED_URL}{post.pk}/slet")

    assert response.status_code == 302, "refused with a message, not a 403"
    assert QuickPost.objects.get(pk=post.pk).deleted_at == first, "not re-stamped"


def test_a_moderator_deleting_an_old_message_leaves_the_same_tombstone(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Moderators are not a special case: a takedown leaves the same visible marker."""
    author = make_resident(email="a@gahk.dk")
    moderator = make_resident(email="mod@gahk.dk", roles=[Role.INSPEKTION])
    post = aged(author, "Noget upassende")
    client.force_login(moderator)

    client.post(f"{FEED_URL}{post.pk}/slet")

    post.refresh_from_db()
    assert post.is_deleted
    assert post.content == ""


def test_a_moderator_inside_the_grace_period_still_removes_it_outright(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The split is decided by the message's age, not by who is deleting it."""
    author = make_resident(email="a@gahk.dk")
    moderator = make_resident(email="mod@gahk.dk", roles=[Role.INSPEKTION])
    post = aged(author, "Noget upassende", minutes=1)
    client.force_login(moderator)

    client.post(f"{FEED_URL}{post.pk}/slet")

    assert not QuickPost.objects.filter(pk=post.pk).exists()


def test_a_plain_resident_still_cannot_delete_someone_elses_message(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The permission check now runs after the two "cannot be done" checks; it still runs."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    post = aged(author, "Mit opslag")
    client.force_login(other)

    assert client.post(f"{FEED_URL}{post.pk}/slet").status_code == 403
    assert not QuickPost.objects.get(pk=post.pk).is_deleted


def test_a_tombstone_archives_on_its_original_timer_like_any_other_message(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """`deleted_at` is not part of the active()/archived() partition. A tombstone that fell out of
    both would not be hidden, it would be lost."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Noget")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")

    QuickPost.objects.filter(pk=post.pk).update(expires_at=timezone.now() - timedelta(minutes=1))

    assert QuickPost.objects.archived().filter(pk=post.pk).exists()
    assert "Besked slettet" in client.get(ARCHIVE_URL, HTTP_HX_REQUEST="true").content.decode()


def test_the_channel_strip_does_not_count_tombstones(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """A deleted message is not something to go and read."""
    author = make_resident(email="a@gahk.dk")
    QuickPost.objects.create(author=author, content="Stadig her")
    gone = aged(author, "Vaek")
    client.force_login(author)
    client.post(f"{FEED_URL}{gone.pk}/slet")

    assert channel_counts() == {channels.DEFAULT.slug: 1}


def test_the_thread_panel_of_a_tombstone_is_read_only(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Still shows the conversation, with nowhere to add to it and no poll for an answer that
    cannot change."""
    author = make_resident(email="a@gahk.dk")
    other = make_resident(email="b@gahk.dk")
    post = aged(author, "Nogen der har en boremaskine?")
    QuickComment.objects.create(post=post, author=other, content="Ja, kom forbi")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")

    body = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()

    assert "Ja, kom forbi" in body, "the replies are still readable"
    assert "reply-form" not in body, "nowhere to answer a message that is gone"
    assert "every 5s" not in body, "nothing about a tombstone can change"
    assert "slettet" in body


def test_the_standalone_thread_page_of_a_tombstone_says_so(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The no-JS half of the same rule."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Nogen der har en boremaskine?")
    QuickComment.objects.create(post=post, author=author, content="et svar")
    client.force_login(author)
    client.post(f"{FEED_URL}{post.pk}/slet")

    body = client.get(f"{FEED_URL}{post.pk}/traad").content.decode()

    assert "Beskeden er slettet. Der kan ikke længere svares på den." in body
    assert "reply-form" not in body


def test_soft_deleting_a_row_that_vanished_underneath_reports_rather_than_raises(
    make_resident: Callable[..., Resident],
) -> None:
    """The interleaving a request cannot be held open long enough to show: delete_post fetched the
    post, another delete hard-removed the row, and only then did this one write. There is no
    transaction around the request, so save(update_fields=...) raised "Save with update_fields did
    not affect any rows" here — a 500 on the one gesture people double-tap."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Noget")  # the instance delete_post is holding
    QuickPost.objects.filter(pk=post.pk).delete()  # the other request, committed in between

    assert post.soft_delete() is False


def test_two_overlapping_soft_deletes_only_one_takes_effect(
    make_resident: Callable[..., Resident],
) -> None:
    """Both callers passed the is_deleted guard before either wrote. The tombstone is a claim, so
    the second reports failure rather than re-stamping deleted_at."""
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Noget")
    racer = QuickPost.objects.get(pk=post.pk)  # a second request's copy of the same row

    assert post.soft_delete() is True
    assert racer.soft_delete() is False, "the loser must not overwrite the winner's timestamp"

    post.refresh_from_db()
    assert QuickPost.objects.get(pk=post.pk).deleted_at == post.deleted_at


def test_the_photograph_survives_a_soft_delete_that_does_not_happen(
    make_resident: Callable[..., Resident],
    settings: object,
    tmp_path: Path,
    django_capture_on_commit_callbacks: Callable,
) -> None:
    """core.files defers the unlink to commit, so it must be inside soft_delete's transaction: a
    caller that loses the claim has to leave the winner's file alone."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    post = aged(author, "Se her", image=SimpleUploadedFile("k.jpg", b"jpegbytes", content_type="image/jpeg"))
    stored = tmp_path / post.image.name
    racer = QuickPost.objects.get(pk=post.pk)
    QuickPost.objects.filter(pk=post.pk).update(deleted_at=timezone.now())  # somebody else won

    with django_capture_on_commit_callbacks(execute=True):
        assert racer.soft_delete() is False

    assert stored.is_file(), "a lost claim must not unlink the file"


# ---- date headings on the live feed (#197) ------------------------------------------------------
#
# The bubble carries a clock and nothing else, so without a heading a message from yesterday is
# indistinguishable from one an hour old. The archive already read this way; the feed holds up to
# two days of messages and did not.


def _post_at(author: Resident, when: datetime, content: str) -> QuickPost:
    """A message whose created_at is backdated — auto_now_add has to be overwritten after the fact."""
    post = QuickPost.objects.create(author=author, content=content)
    QuickPost.objects.filter(pk=post.pk).update(created_at=when)
    return QuickPost.objects.get(pk=post.pk)


def test_the_feed_groups_messages_under_a_date_heading(
    make_resident: Callable[..., Resident],
) -> None:
    author = make_resident(email="a@gahk.dk")
    now = timezone.now()
    _post_at(author, now - timedelta(days=1), "I gaar")
    _post_at(author, now, "I dag")

    request = RequestFactory().get(FEED_URL)
    request.user = author
    days = posts_for(request, channels.DEFAULT)

    assert [day.label for day in days] == ["i går", "i dag"]
    assert [[p.content for p in day.posts] for day in days] == [["I gaar"], ["I dag"]]


def test_a_run_does_not_span_midnight(make_resident: Callable[..., Resident]) -> None:
    """A date heading interrupts a run visually, so the same author either side of midnight must
    read as two runs — not one group with the heading wedged into the middle of it."""
    author = make_resident(email="a@gahk.dk")
    now = timezone.now()
    _post_at(author, now - timedelta(days=1), "Sent i gaar")
    _post_at(author, now, "Tidligt i dag")

    request = RequestFactory().get(FEED_URL)
    request.user = author
    days = posts_for(request, channels.DEFAULT)

    # Each day's first message starts its own run, and each day's last ends one.
    assert [p.grouped for p in _messages(days)] == [False, False]
    assert [p.group_end for p in _messages(days)] == [True, True]


def test_the_heading_is_rendered_in_the_feed(client: Client, make_resident: Callable[..., Resident]) -> None:
    author = make_resident(email="a@gahk.dk")
    client.force_login(author)
    _post_at(author, timezone.now() - timedelta(days=1), "Gammel besked")

    html = client.get(FEED_URL).content.decode()

    assert 'class="day-chip"' in html
    assert "i går" in html


def test_the_poll_fragment_carries_the_headings_too(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """#js-feed is morphed wholesale from this fragment, so a heading missing here would vanish
    from the feed 20 seconds after the page loaded."""
    author = make_resident(email="a@gahk.dk")
    client.force_login(author)
    _post_at(author, timezone.now(), "Ny besked")

    html = client.get(f"{FEED_URL}opslag?kanal={channels.DEFAULT.slug}").content.decode()

    assert 'class="day-chip"' in html and "i dag" in html


# ---- the composer asks for a duration, it does not assume one (#192) ----------------------------


def test_the_composer_preselects_no_duration(client: Client, make_resident: Callable[..., Resident]) -> None:
    """A preselected 2 døgn is the whole reason nothing ever left the feed."""
    client.force_login(make_resident(email="a@gahk.dk"))

    html = client.get(FEED_URL).content.decode()
    picker = html.split('name="duration"', 1)[1].split("</select>", 1)[0]

    assert picker.count("selected") == 1  # exactly one, and it is the empty placeholder
    assert '<option value="" selected>' in picker


def test_the_no_js_picker_is_required(client: Client, make_resident: Callable[..., Resident]) -> None:
    """Without JavaScript there is no sheet, so the browser's own required check is what forces the
    choice. feed.ts drops the attribute when it takes over."""
    client.force_login(make_resident(email="a@gahk.dk"))

    html = client.get(FEED_URL).content.decode()

    assert '<select name="duration" id="id_duration" required>' in html


def test_the_composer_offers_the_sheet_with_every_duration(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    client.force_login(make_resident(email="a@gahk.dk"))

    html = client.get(FEED_URL).content.decode()
    sheet = html.split('id="js-duration-sheet"', 1)[1].split("</details>", 1)[0]

    for minutes, label in DURATION_CHOICES:
        assert f'data-duration="{minutes}"' in sheet
        assert label in sheet
    assert "Slå op" in sheet and "Annullér" in sheet


def test_a_rejected_post_does_not_keep_the_draft_forever(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The draft is handed back once. Left in the session it would reappear in the box on the next
    visit, next to messages that were posted since."""
    client.force_login(make_resident(email="a@gahk.dk"))
    client.post(FEED_URL + "opret", {"content": "Mislykket"})

    assert "Mislykket" in client.get(FEED_URL).content.decode()
    assert "Mislykket" not in client.get(FEED_URL).content.decode()


def test_a_post_with_a_valid_duration_still_goes_straight_through(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """The sheet is the only new gate; a complete submission is unchanged."""
    client.force_login(make_resident(email="a@gahk.dk"))

    response = client.post(FEED_URL + "opret", {"content": "Kaffe nu", "duration": "60"})

    assert response.status_code == 302
    assert QuickPost.objects.get().minutes_left <= 60


# ---- the composer sends with htmx (#365) ---------------------------------------------------------

HX = {"HX-Request": "true"}


def test_the_composer_posts_with_htmx_into_the_live_list(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Posted the ordinary way, each message was a new page: Back showed the page from before the send
    with the text still typed. method/action stay for the no-JS path."""
    client.force_login(make_resident(email="a@gahk.dk"))

    form = client.get(FEED_URL).content.decode().split('id="js-composer"', 1)[1].split(">", 1)[0]

    assert 'hx-post="/den-hurtige/opret"' in form
    assert 'hx-target="#js-live"' in form


def test_a_message_sent_with_htmx_answers_with_the_live_list(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    client.force_login(make_resident(email="a@gahk.dk"))

    response = client.post(FEED_URL + "opret", {"content": "Kaffe nu", "duration": "60"}, headers=HX)

    assert response.status_code == 200
    assert "HX-Refresh" not in response.headers
    assert "Kaffe nu" in response.content.decode()
    assert QuickPost.objects.get().content == "Kaffe nu"


def test_a_message_refused_over_htmx_reloads_with_the_text_kept(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """A 422, so the composer keeps its text instead of emptying itself; the reload shows the warning
    and the draft."""
    client.force_login(make_resident(email="a@gahk.dk"))

    response = client.post(FEED_URL + "opret", {"content": "Mislykket"}, headers=HX)

    assert response.status_code == 422
    assert response.headers["HX-Refresh"] == "true"
    html = client.get(FEED_URL).content.decode()
    assert "Mislykket" in html and "Vælg hvor længe" in html


def test_an_empty_message_over_htmx_reloads_with_the_warning(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    client.force_login(make_resident(email="a@gahk.dk"))

    response = client.post(FEED_URL + "opret", {"content": "  ", "duration": "60"}, headers=HX)

    assert response.status_code == 422
    assert "Skriv en besked" in client.get(FEED_URL).content.decode()


def test_a_rejected_image_over_htmx_reloads_to_show_the_warning(
    client: Client, make_resident: Callable[..., Resident], pushes: list, settings: object, tmp_path: Path
) -> None:
    """The message is posted, but the warning only shows on a fresh page."""
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    client.force_login(make_resident(email="a@gahk.dk"))

    response = client.post(
        FEED_URL + "opret",
        {
            "content": "Se her",
            "duration": "60",
            "image": SimpleUploadedFile("evil.pdf", b"x" * 100, content_type="application/pdf"),
        },
        headers=HX,
    )

    assert response.status_code == 200
    assert response.headers["HX-Refresh"] == "true"
    assert QuickPost.objects.get().content == "Se her"
    assert "blev ikke gemt" in client.get(FEED_URL).content.decode()


def test_the_authors_name_links_to_their_profile(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    from django.urls import reverse

    author = make_resident(email="a@gahk.dk")
    reader = make_resident(email="b@gahk.dk")
    QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(reader)

    body = client.get(FEED_URL).content.decode()

    assert f'href="{reverse("resident_profile", args=[author.pk])}">{author.full_name}</a>' in body


# --- replies as a conversation: bubbles, reactions, and answering from the feed --------------------


def reply_to(
    post: QuickPost, author: Resident, content: str = "Svar", *, minutes_ago: float = 0
) -> QuickComment:
    """A reply written `minutes_ago` — created_at is auto_now_add, so it is forced afterwards."""
    reply = QuickComment.objects.create(post=post, author=author, content=content)
    if minutes_ago:
        QuickComment.objects.filter(pk=reply.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes_ago)
        )
        reply.refresh_from_db()
    return reply


def react_to_reply(client: Client, reply: QuickComment, emoji: str) -> object:
    return client.post(f"{FEED_URL}svar/{reply.pk}/reaktion", {"emoji": emoji})


def from_composer(client: Client, post: QuickPost, data: dict) -> object:
    """A reply sent by the feed's composer, as frontend/src/feed.ts sends it."""
    return client.post(
        f"{FEED_URL}{post.pk}/kommentar", data, HTTP_HX_REQUEST="true", HTTP_HX_TARGET="js-composer"
    )


def test_a_reply_takes_one_reaction_per_person_like_a_message(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The message's toggle, one level down (core.reactions.apply_toggle): a new emoji replaces
    yours, the same one clears it, and only the reply's own row is sent back."""
    author = make_resident(email="a@gahk.dk")
    reader = make_resident(email="b@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    reply = reply_to(post, author, "Den står i kælderen")
    client.force_login(reader)

    first = react_to_reply(client, reply, THUMB)
    assert first.status_code == 200
    assert f'id="reactions-svar-{reply.pk}"' in first.content.decode()
    assert list(QuickCommentReaction.objects.values_list("emoji", flat=True)) == [THUMB]

    react_to_reply(client, reply, "🎉")
    assert list(QuickCommentReaction.objects.values_list("emoji", flat=True)) == ["🎉"]

    react_to_reply(client, reply, "🎉")
    assert not QuickCommentReaction.objects.exists()
    assert not QuickReaction.objects.exists(), "the message's own reactions are a different table"


def test_a_reply_and_a_message_with_the_same_pk_keep_separate_reaction_rows(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Both rows can be on screen at once — the thread panel draws the message above its replies —
    and every id inside a row is suffixed with its key, so "7" and "svar-7" must never meet."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    reply = reply_to(post, author)
    QuickComment.objects.filter(pk=reply.pk).update(id=post.pk)
    client.force_login(author)

    panel = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()

    assert panel.count(f'id="reactions-{post.pk}"') == 1
    assert panel.count(f'id="reactions-svar-{post.pk}"') == 1
    assert f'hx-post="{FEED_URL}svar/{post.pk}/reaktion"' in panel
    assert f'hx-post="{FEED_URL}{post.pk}/reaktion"' in panel


def test_reacting_to_a_reply_tells_the_reply_author_and_nobody_else(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    """It is about what THEY wrote, so it is addressed to them and not to the message's author —
    under the same low-importance category as reactions to messages, grouped per reply."""
    author = make_resident(email="a@gahk.dk")
    replier = make_resident(email="b@gahk.dk")
    reactor = make_resident(email="c@gahk.dk", first_name="Magnus", last_name="Pedersen")
    for user in (author, replier, reactor):
        subscribe(user, f"https://push.example/{user.pk}")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    reply = reply_to(post, replier, "Den står i kælderen")
    pushes.clear()

    client.force_login(reactor)
    react_to_reply(client, reply, THUMB)

    [(recipients, payload)] = pushes
    assert recipients == [replier.pk]
    assert payload["head"] == "Magnus Pedersen reagerede på dit svar"
    assert payload["body"] == f"{THUMB} Den står i kælderen"
    assert payload["url"] == push.absolute(f"{FEED_URL}?traad={post.pk}")
    row = Notification.objects.get(recipient=replier)
    assert row.category == categories.CHAT_LIKES
    assert row.group_key == f"chat.likes.svar:{reply.pk}"
    assert not Notification.objects.filter(recipient=author, category=categories.CHAT_LIKES).exists()


def test_reacting_to_your_own_reply_notifies_nobody(
    client: Client, make_resident: Callable[..., Resident], pushes: list
) -> None:
    author = make_resident(email="a@gahk.dk")
    subscribe(author, "https://push.example/author")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    reply = reply_to(post, author)
    client.force_login(author)

    react_to_reply(client, reply, THUMB)

    assert QuickCommentReaction.objects.count() == 1
    assert pushes == []
    assert not Notification.objects.filter(category=categories.CHAT_LIKES).exists()


def test_a_reply_in_an_archived_or_deleted_thread_cannot_be_reacted_to(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The message's rules, because the reply is resolved through its message: nothing is written,
    and the row comes back read-only — the panel drew it that way already, so this is a stale page."""
    author = make_resident(email="a@gahk.dk")
    old = archived_post(author, "Gammel")
    gone = aged(author, "Fortrudt")
    old_reply = reply_to(old, author)
    gone_reply = reply_to(gone, author)
    client.force_login(author)
    client.post(f"{FEED_URL}{gone.pk}/slet")  # past the grace period: a tombstone that keeps its replies

    for reply in (old_reply, gone_reply):
        response = react_to_reply(client, reply, THUMB)
        assert response.status_code == 200
        assert "emoji-picker" not in response.content.decode()
    assert not QuickCommentReaction.objects.exists()


def test_a_reply_in_a_restricted_channel_cannot_be_reacted_to(
    client: Client, make_resident: Callable[..., Resident], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Addressed by the reply's own pk, which says nothing about its channel — so the message's
    channel check runs first, and a guessed pk answers 404 like the message's endpoints do."""
    secret = Channel("internt", "Internt", "flash", "", roles=(Role.INSPEKTION,))
    monkeypatch.setattr(channels, "CHANNELS", (*channels.CHANNELS, secret))
    monkeypatch.setattr(channels, "BY_SLUG", {c.slug: c for c in channels.CHANNELS})
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Fortroligt", channel="internt")
    reply = reply_to(post, author)
    client.force_login(make_resident(email="b@gahk.dk"))

    assert react_to_reply(client, reply, THUMB).status_code == 404
    assert not QuickCommentReaction.objects.exists()


def test_a_reply_reaction_goes_with_its_reply(make_resident: Callable[..., Resident]) -> None:
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    reply = reply_to(post, author)
    QuickCommentReaction.objects.create(comment=reply, author=author, emoji=THUMB)

    post.delete()

    assert not QuickCommentReaction.objects.exists()


def test_the_thread_draws_replies_as_chat_bubbles_in_runs(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The same shape as the feed: a burst from one person is one run (the name once, at its start;
    the avatar and the tail at its end), and your own replies are marked for the right-hand side."""
    author = make_resident(email="a@gahk.dk", first_name="Anders", last_name="Kjær")
    helper = make_resident(email="b@gahk.dk", first_name="Bente", last_name="Lund")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    first = reply_to(post, helper, "Jeg har en", minutes_ago=10)
    second = reply_to(post, helper, "Den står i kælderen", minutes_ago=9)
    mine = reply_to(post, author, "Tak!", minutes_ago=5)
    client.force_login(author)

    panel = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()

    def bubble(reply: QuickComment) -> str:
        return panel.split(f'id="svar-{reply.pk}"')[0].rsplit("<article", 1)[1]

    assert "msg-grouped" not in bubble(first) and "msg-tail" not in bubble(first)
    assert "msg-grouped" in bubble(second) and "msg-tail" in bubble(second)
    assert "msg-own" in bubble(mine) and "msg-own" not in bubble(first)
    assert panel.count("Bente Lund</a>") == 1, "the name once per run"


def test_a_reply_shows_its_photo_and_its_reactions_inside_the_thread(
    client: Client, make_resident: Callable[..., Resident], settings: object, tmp_path: Path
) -> None:
    settings.MEDIA_ROOT = tmp_path  # type: ignore[attr-defined]
    author = make_resident(email="a@gahk.dk")
    helper = make_resident(email="b@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Hvilken pære?")
    image = SimpleUploadedFile("paere.jpg", bytes.fromhex("ffd8ff") + b"x" * 512, content_type="image/jpeg")
    reply = QuickComment.objects.create(post=post, author=helper, content="Den her", image=image)
    QuickCommentReaction.objects.create(comment=reply, author=author, emoji=THUMB)
    client.force_login(author)

    panel = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()
    article = panel.split(f'id="svar-{reply.pk}"')[1].split("</article>")[0]

    assert 'class="msg-bubble"' in article
    assert 'class="msg-image"' in article.split('class="msg-actions"')[0], "the photo is in the bubble"
    assert f'{THUMB} <span class="n">1</span>' in article
    assert 'aria-pressed="true"' in article, "it is mine"
    assert f'id="picker-svar-{reply.pk}"' in article


def test_an_archived_thread_draws_reply_reactions_read_only(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    post = archived_post(author, "Gammel")
    reply = reply_to(post, author)
    QuickCommentReaction.objects.create(comment=reply, author=author, emoji=THUMB)
    client.force_login(author)

    panel = client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true").content.decode()

    assert "emoji-picker" not in panel
    assert "reaction is-static" in panel, "the count is still there, as a fact rather than a button"


def test_a_thread_costs_the_same_queries_however_many_replies_have_reactions(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Replies with their authors, then their reactions with theirs: two queries for the replies
    whether there are two of them or ten, with reactions or without (views._thread_replies)."""
    author = make_resident(email="a@gahk.dk")
    small = QuickPost.objects.create(author=author, content="Lille")
    for _ in range(2):
        reply_to(small, author)
    big = QuickPost.objects.create(author=author, content="Stor")
    for n in range(10):
        reply = reply_to(big, make_resident(email=f"r{n}@gahk.dk"))
        QuickCommentReaction.objects.create(comment=reply, author=author, emoji=THUMB)
    client.force_login(author)
    client.get(f"{FEED_URL}{small.pk}/traad", HTTP_HX_REQUEST="true")  # warm

    def cost(post: QuickPost) -> int:
        with CaptureQueriesContext(connection) as captured:
            client.get(f"{FEED_URL}{post.pk}/traad", HTTP_HX_REQUEST="true")
        return len(captured.captured_queries)

    assert cost(small) == cost(big)


def test_a_message_with_replies_ends_its_run(make_resident: Callable[..., Resident]) -> None:
    """Its preview is drawn under it, between it and the next message, so the two cannot be joined
    into one shape however close together they were written."""
    author = make_resident(email="a@gahk.dk")
    threaded = QuickPost.objects.create(author=author, content="Først")
    reply_to(threaded, author)
    QuickPost.objects.create(author=author, content="Lige efter")
    request = RequestFactory().get(FEED_URL)
    request.user = author

    first, second = _messages(posts_for(request, channels.DEFAULT))

    assert first.group_end is True
    assert second.grouped is False


def test_the_preview_quotes_a_reply_without_links_inside_its_own_link(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The whole preview is the link into the thread, and a link inside a link is invalid HTML that
    a browser untangles by breaking the outer one apart — so a mention reads as @Name and a URL as
    its short text there (|plain), while the thread itself still links both."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Hvem ved det?")
    reply_to(post, author, f"@[Anders Hansen]({author.pk}) se https://example.com/vaskeri")
    client.force_login(author)

    body = client.get(FEED_URL).content.decode()
    preview = body.split('class="thread-preview"')[1].split("</a>")[0]

    assert "@Anders Hansen se example.com/vaskeri" in preview
    assert "<a " not in preview


def test_a_reply_from_the_feed_composer_is_answered_with_a_status(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """The composer is not looking at the thread, so it gets no reply list — just whether the reply
    was stored (201) and any messages as JSON. "Underret alle" travels with it like from the panel."""
    author = make_resident(email="a@gahk.dk")
    helper = make_resident(email="b@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Boremaskine?")
    client.force_login(helper)

    response = from_composer(client, post, {"content": "Jeg har en", "notify": "alle", "duration": ""})

    assert response.status_code == 201
    assert response.json() == {"messages": []}
    reply = QuickComment.objects.get()
    assert (reply.post_id, reply.author_id, reply.content) == (post.pk, helper.pk, "Jeg har en")
    assert reply.notify_everyone is True


def test_a_refused_reply_from_the_composer_says_why_and_stores_nothing(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    author = make_resident(email="a@gahk.dk")
    live = QuickPost.objects.create(author=author, content="Kaffe")
    old = archived_post(author, "Gammel")
    client.force_login(author)

    empty = from_composer(client, live, {"content": "   "})
    late = from_composer(client, old, {"content": "For sent"})

    assert empty.status_code == 422
    assert empty.json()["messages"] == [
        {"level": "error", "text": "Skriv et svar, eller vedhæft et billede."}
    ]
    assert late.status_code == 422
    assert "arkiveret" in late.json()["messages"][0]["text"]
    assert not QuickComment.objects.exists()


def test_a_reply_from_the_composer_keeps_its_text_when_the_photo_is_refused(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """Stored, so 201 — but the warning about the photo comes with it, for the composer to show."""
    author = make_resident(email="a@gahk.dk")
    post = QuickPost.objects.create(author=author, content="Kaffe")
    client.force_login(author)
    bad = SimpleUploadedFile(
        "evil.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>", content_type="image/svg+xml"
    )

    response = from_composer(client, post, {"content": "Her", "image": bad})

    assert response.status_code == 201
    [note] = response.json()["messages"]
    assert note["level"] == "warning"
    assert "Billedet blev ikke gemt" in note["text"]
    assert QuickComment.objects.get().content == "Her"


def test_only_a_message_that_can_be_answered_offers_the_composer_a_target(
    client: Client, make_resident: Callable[..., Resident]
) -> None:
    """data-reply-* is the composer's whole permission: present on a live message, absent on a
    tombstone, whose right swipe opens the thread it left behind instead."""
    author = make_resident(email="a@gahk.dk")
    live = QuickPost.objects.create(author=author, content="Kaffe")
    gone = aged(author, "Fortrudt")
    reply_to(gone, author, "Svar der bliver")
    client.force_login(author)
    client.post(f"{FEED_URL}{gone.pk}/slet")

    body = client.get(FEED_URL).content.decode()
    live_msg = body.split(f'id="msg-{live.pk}"')[1].split(">")[0]
    tombstone = body.split(f'id="msg-{gone.pk}"')[1].split("</article>")[0]

    assert f'data-reply-url="{FEED_URL}{live.pk}/kommentar"' in live_msg
    assert "data-reply-url" not in tombstone
    assert "msg-hint-thread" in tombstone and "msg-hint-reply" not in tombstone
    assert "Svar der bliver" in tombstone, "the preview of the replies it kept"
