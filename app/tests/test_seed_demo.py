"""Smoke test for the seed_demo dev fixture command: it should run, be idempotent, and produce
data that lights up the app's real queries (active period, roles, derived ølkælder balances).

A seed takes up to a minute, most of it encoding GAHKFlix's films, so the tests here share one
(`seeded`): each starts from it and has its own changes rolled back. Only
test_seeding_again_replaces_everything seeds once more."""

import random
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.core import mail as django_mail
from django.core.management import call_command
from django.db import transaction
from django.test import Client, override_settings
from pytest_django import DjangoDbBlocker

from audit import trail
from audit.models import AuditEvent
from den_hurtige.models import QuickPost
from oelkaelder.models import Shopper
from photo_album.models import Media
from residents.models import Resident, active_period
from residents.permissions import real_roles

# Low enough for the demo's dozen residents' ølkælder overview to fill the window (dev's is 10).
MAIL_RATE_LIMIT = 3


@dataclass(frozen=True)
class Seeded:
    now: datetime  # the moment the demo is dated from: when the seed began
    media: Path
    mails_sent: int


def _seed() -> datetime:
    from core.management.commands.seed_demo import Command

    command = Command()
    # --force because Django's test runner forces DEBUG=False, which the safety guard blocks. Audited as
    # outside the tests, so the history's shell fixes are recorded (as System).
    with override_settings(AUDIT_FALLBACK=True):
        call_command(command, "--fresh", "--force", "--residents", "12", verbosity=0)
    return command.now


@pytest.fixture(scope="module")
def seeded(
    django_db_setup: None,
    django_db_blocker: DjangoDbBlocker,
    isolated_settings: Callable[[Path], dict[str, object]],
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Seeded]:
    """The database as one seed leaves it, in a transaction around the whole module's tests: each
    test's own transaction is a savepoint in it."""
    from core import mail as outbox

    media = tmp_path_factory.mktemp("seed") / "media"
    around_the_module = transaction.atomic()
    with django_db_blocker.unblock():
        around_the_module.__enter__()
        try:
            with (
                override_settings(**{**isolated_settings(media), "MAIL_RATE_LIMIT": MAIL_RATE_LIMIT}),
                pytest.MonkeyPatch.context() as monkeypatch,
            ):
                # As conftest does for a test: a mail whose delivery is started goes out there and then.
                monkeypatch.setattr(outbox, "_schedule_delivery", lambda mail_kind: outbox.deliver())
                django_mail.outbox = []
                now = _seed()
                seeded = Seeded(now, media, len(django_mail.outbox))
        except BaseException:
            transaction.set_rollback(True)
            around_the_module.__exit__(None, None, None)
            raise
    yield seeded
    with django_db_blocker.unblock():
        transaction.set_rollback(True)
        around_the_module.__exit__(None, None, None)


@pytest.fixture(autouse=True)
def _with_the_seeds_settings(seeded: Seeded, settings: object) -> None:
    settings.MEDIA_ROOT = seeded.media  # type: ignore[attr-defined]
    settings.MAIL_RATE_LIMIT = MAIL_RATE_LIMIT  # type: ignore[attr-defined]


def _demo_files() -> set[str]:
    """Every stored file under the photo album's and GAHKFlix's prefixes."""
    from core.management.commands.seed_demo import WIPED_STORAGE_PREFIXES
    from photo_album.management.commands.delete_photo_album import _keys_under

    return {
        key
        for get_storage, prefixes in WIPED_STORAGE_PREFIXES
        for prefix in prefixes
        for key in _keys_under(get_storage(), prefix)
    }


@pytest.mark.django_db
def test_seed_demo_populates_residents_and_residencies() -> None:
    # 12 seeded residents, one of whom then moves out and is replaced by a newly created one, so the
    # current month stays full (see _seed_residencies). That keeps a leaver for the regnskab page
    # without leaving the alumneliste a person short.
    assert Resident.objects.count() == 13

    # The documented logins (README.md) are hashed as any account; everyone else quickly, but validly.
    quick_hash = "pbkdf2_sha256$10$"
    quick = Resident.objects.filter(password__startswith=quick_hash)
    assert set(Resident.objects.exclude(password__startswith=quick_hash).values_list("email", flat=True)) == {
        f"{login}@gahk.dk"
        for login in ("admin", "formand", "ak", "oel", "regnskab", "beboer", "koekken", "inspektion")
    }
    assert all(PBKDF2PasswordHasher().verify("demo1234", r.password) for r in quick)

    # active_period follows the seeded current-month residencies.
    year, month = active_period()
    from django.utils import timezone

    today = timezone.localdate()
    assert (year, month) == (today.year, today.month)

    # Documented logins exist with the expected roles and password.
    formand = Resident.objects.get(email="formand@gahk.dk")
    assert "administrator" in real_roles(formand)
    assert formand.check_password("demo1234")

    # Two alumni in the current month lack an e-conomic kontonr., for trying the regnskab page's
    # "Mangler e-conomic kontonr." list; everyone else has one.
    missing = Resident.objects.filter(economic_account_number__isnull=True)
    assert missing.count() == 2
    assert all(r.residencies.filter(year=year, month=month).exists() for r in missing)

    # Derived ølkælder balance is computable (no crash, integer øre).
    shopper = Shopper.objects.first()
    assert isinstance(shopper.balance_ore, int)

    # The leaver/replacement pair: exactly one resident moved out this month and exactly one new
    # one arrived, so the regnskab page has a fraflytter while the alumneliste stays full.
    from datetime import date

    from residents.models import Residency

    leavers = [r for r in Resident.objects.all() if r.move_out_date is not None]
    assert len(leavers) == 1
    leaver = leavers[0]
    assert not leaver.residencies.filter(year=year, month=month).exists(), "a leaver is off this month"
    assert leaver.residencies.exists(), "a leaver was on earlier months, so there is history to settle"

    this_month = Residency.objects.filter(year=year, month=month)
    # Everyone except the one leaver is on this month's list: a full alumneliste, not one short.
    assert this_month.count() == Resident.objects.count() - 1
    assert not this_month.filter(resident=leaver).exists()
    room_ids = list(this_month.values_list("room_id", flat=True))
    assert len(room_ids) == len(set(room_ids)), "one resident per room this month"
    newcomer = Resident.objects.get(move_in_date=date(year, month, 1))
    assert this_month.filter(resident=newcomer).exists()


@pytest.mark.django_db
def test_seed_demo_fills_the_board_including_the_two_awkward_cases() -> None:
    """The board needs demo content, but two specific rows are what make it useful locally: a pinned
    post (so the pinned-first layout and the 📌 marker are visible without anyone pinning something)
    and one several years old (the board keeps its archive, so the demo should show a genuinely old
    opslag still sitting there and paginating)."""
    from datetime import timedelta

    from django.utils import timezone

    from opslagstavle.models import Notice

    assert Notice.objects.count() >= 6
    assert Notice.objects.pinned().count() == 1
    assert Notice.objects.pinned().first().pinned_by is not None, "a pin with no attributor"
    # An old post is kept on purpose: the board has no retention, so the demo should show that a
    # years-old opslag is still there rather than that something is about to remove it.
    old = timezone.now() - timedelta(days=365 * 2)
    assert Notice.objects.filter(created_at__lt=old).exists(), "no archive post in the demo board"
    # Every category represented, so the filter chips are all reachable in the demo.
    assert len({n.category for n in Notice.objects.all()}) >= 5
    # Posts embedding a demo album and a demo film, so their widgets show without anyone posting one.
    assert Notice.objects.filter(body__contains="](album:").exists()
    assert Notice.objects.filter(body__contains="](gahkflix:").exists()
    assert not hasattr(Notice.objects, "expired"), (
        "retention was removed from opslagstavlen; a reinstated expired() needs the spec updated too"
    )


@pytest.mark.django_db
def test_seed_demo_gives_the_gahkflix_player_everything_it_offers() -> None:
    """The player's menus only show what a film has: subtitles from the file, a second quality from a
    Full HD original. The demo has both, and a film with neither for their empty states."""
    from gahkflix import services
    from gahkflix.models import Video
    from gahkflix.views import _subtitle_tracks

    def menu(title: str) -> list[tuple[str, bool, bool]]:
        video = Video.objects.get(title=title)
        return [(t["label"], t["default"], t["forced"]) for t in _subtitle_tracks(video.file, video)]

    assert menu("Pilot") == menu("Opvasken") == [("Dansk", True, False), ("Engelsk", False, False)]
    assert menu("Revy") == [
        ("Dansk", True, False),
        ("Engelsk (Kommentarer)", False, False),
        ("Dansk (Skilte) – kun tvungne", False, True),
    ]
    assert menu("Julefrokost") == []
    revy = Video.objects.get(title="Revy")
    assert revy.file.qualities == ["fullhd", "hd"]
    assert all(Video.objects.get(title=t).file.qualities == ["hd"] for t in ("Pilot", "Julefrokost"))
    upright = Video.objects.get(title="Julefrokost").file
    assert upright.height > upright.width
    # Long enough for `Næste afsnit` (the last 20 seconds) to come after the start, and to resume in.
    assert Video.objects.get(title="Pilot").duration > 20
    beboer = Resident.objects.get(email="beboer@gahk.dk")
    assert services.continue_watching(beboer) == [revy]
    assert services.resume_position(revy, beboer) == 12.0


@pytest.mark.django_db
def test_seed_demo_leaves_one_tombstone_with_its_replies_intact() -> None:
    """Awkward to reach by hand — deleting a freshly posted message takes the silent path — so the
    seeder makes one, with replies."""

    tombstones = QuickPost.objects.filter(deleted_at__isnull=False)

    assert tombstones.count() == 1
    tombstone = tombstones.get()
    assert tombstone.content == "", "a tombstone holds no content"
    assert tombstone.comments.exists(), "the replies outlive the message"


@pytest.mark.django_db
def test_seed_demo_gives_the_logins_notifications_in_every_state() -> None:
    """The bell and the notifications page need something to show on a fresh checkout."""
    from notifications import categories, services
    from notifications.categories import Importance
    from notifications.models import Notification

    beboer = Resident.objects.get(email="beboer@gahk.dk")
    # Leave out what GAHKFlix tells beboer@ about their own uploads (gahkflix.demo): this test is about
    # the rows notifications.demo seeds.
    uploads = Notification.objects.filter(recipient=beboer, category=categories.GAHKFLIX_UPLOADS)
    mine = Notification.objects.filter(recipient=beboer).exclude(pk__in=uploads)

    assert uploads.exists()
    assert services.unseen_count(beboer.pk) - uploads.visible().unseen().count() == 4
    assert mine.visible().filter(importance=Importance.KRITISK).exists()
    assert mine.visible().filter(seen_at__isnull=False).count() == 4
    assert mine.visible().done().count() == 2
    # Kritisk: one read but not done, which the dropdown keeps; one done, which it drops.
    kritisk = mine.visible().filter(importance=Importance.KRITISK)
    assert kritisk.in_dropdown().filter(seen_at__isnull=False).exists()
    assert kritisk.done().exists() and not kritisk.done().in_dropdown().exists()
    done = list(mine.visible().done().order_by("-done_at"))
    assert done[0].created_at < done[1].created_at, "Færdige sorts by when it was done, not by age"
    assert any(len(n.actors) == 2 for n in mine)  # "Mette og Jonas svarede"
    assert services.purge_expired() == 5  # one long-expired row per documented login
    assert beboer.notification_preferences.filter(push=False).exists()


@pytest.mark.django_db
def test_seed_demo_writes_weeks_of_audit_history() -> None:
    """The rest of the seed is unaudited (loading demo data is nobody's action), so without its own
    step the audit page would be empty on a fresh checkout. The step writes the weeks before today:
    every kind of line the page shows, by different people from different addresses, with before and
    after values that are true because the history ends at the seeded data."""
    from datetime import timedelta

    from django.test import Client
    from django.utils import timezone

    from residents.models import Role, RoleAssignment

    events = AuditEvent.objects.all()

    assert {
        "auth.login",
        "auth.login.failed",
        "auth.logout",
        "auth.password.changed",
        "auth.password_reset.requested",
        "auth.password_reset.completed",
        "auth.access.denied",
        "residents.role.added",
        "residents.role.removed",
        "residents.admin_access.approved",
        "residents.admin_access.denied",
        "residents.resident.updated",
        "residents.profile.updated",
        "residents.month_list.saved",
        "residents.month_list.added",
        "residents.preview.set",
        "residents.preview.cleared",
        "rooms.round.ended",
        "regnskab.account_number.updated",
    } <= set(events.values_list("action", flat=True))
    failed = events.filter(action="auth.login.failed")
    assert {e.details["reason"] for e in failed} == {"wrong password", "no account"}
    typed = failed.get(details__email_hash=trail.address_hash("formånd@gahk.dk"))
    assert typed.details["email_domain"] == "gahk.dk", "the typed å, kept only as domain and hash"
    # "Uden handling" both ways: the Django admin (whoever was logged in) and a shell (nobody).
    assert events.filter(unclaimed=True, source="web", actor_name="Admin Istrator").exists()
    assert events.filter(unclaimed=True, source="system", actor=None).exists()

    # Spread out like a real trail: people, addresses (an IPv6 one too), weeks; never in the future.
    now = timezone.now()
    assert events.exclude(actor=None).values("actor").distinct().count() >= 8
    addresses = set(events.exclude(ip=None).values_list("ip", flat=True))
    assert len(addresses) >= 4 and any(":" in ip for ip in addresses)
    assert events.order_by("at").first().at < now - timedelta(days=21)
    assert not events.filter(at__gt=now).exists()
    # The page lists by id, so the history was written in time order.
    times = list(events.order_by("id").values_list("at", flat=True))
    assert times == sorted(times)

    # The history ends at the seeded data: the two administrators it approved and refused lost the
    # role again, and the passwords it changed are still the documented one.
    assert set(
        RoleAssignment.objects.filter(role=Role.ADMINISTRATOR).values_list("resident__email", flat=True)
    ) == {"formand@gahk.dk"}
    for email in ("ak@gahk.dk", "oel@gahk.dk"):
        assert Resident.objects.get(email=email).check_password("demo1234")

    client = Client()
    client.force_login(Resident.objects.get(email="formand@gahk.dk"))
    page = client.get("/admin/audit").content.decode()
    assert "Ældre" in page, "more than one page of history"
    assert "mislykket login" in page
    assert "Uden handling" in client.get("/admin/audit?unclaimed=1").content.decode()


@pytest.mark.django_db
def test_seed_demo_has_a_match_for_every_search_group() -> None:
    """The top bar's search groups its results by feature; each group should find something on a
    fresh checkout, Reparationer's archived tickets included."""
    from django.test import Client
    from django.urls import reverse

    client = Client()
    client.force_login(Resident.objects.get(email="formand@gahk.dk"))  # a CMS editor: Hjemmeside too

    def groups(q: str) -> dict[str, list[str]]:
        sections = client.get(reverse("search:results"), {"q": q}).context["sections"]
        return {section.key: [hit.detail for hit in section.hits] for section in sections}

    found = {key for q in ["kalender", "bente", "fællesspisning", "sommerfest", "revy"] for key in groups(q)}
    found |= groups("vaskemaskine").keys()
    found |= groups("optagelse").keys()
    assert found == {"pages", "residents", "notices", "events", "albums", "films", "repairs", "website"}
    # An archived ticket is found too, after the open ones.
    assert any(detail.startswith("Arkiveret") for detail in groups("køleskab")["repairs"])


@pytest.mark.django_db
def test_seed_demo_gives_the_hjemmeside_change_log_weeks_of_edits() -> None:
    """The content is seeded unaudited, so the change log needs its own history: every type and
    person its filters offer, text diffs, a rename, a restore, and a change made outside the editor."""
    from datetime import timedelta

    from django.test import Client
    from django.urls import reverse
    from django.utils import timezone

    from audit.models import AuditEntity
    from cms.models import Page, PageVersion
    from cms.views import LOG_KINDS

    cms_events = AuditEvent.objects.filter(
        pk__in=AuditEntity.objects.filter(kind__startswith="cms.").values("event_id")
    )

    for key, (_label, kinds) in LOG_KINDS.items():
        assert AuditEntity.objects.filter(kind__in=kinds).exists(), f"nothing for the {key} filter"
    assert {
        "cms.page.created",
        "cms.page.updated",
        "cms.page.restored",
        "cms.news.created",
        "cms.news.deleted",
        "cms.event.created",
        "cms.event.updated",
        "cms.event.deleted",
        "cms.image.uploaded",
        "cms.image.updated",
        "cms.menu.updated",
        "cms.redirect.created",
        "cms.settings.updated",
        "cms.site.published",
        "cms.site.update_requested",
    } <= set(cms_events.values_list("action", flat=True))
    assert cms_events.exclude(actor=None).values("actor").distinct().count() >= 3
    assert cms_events.filter(actor=None, unclaimed=True, source="system").exists(), (
        "System, outside the editor"
    )
    assert "version_from" in cms_events.get(action="cms.page.restored").details

    # The editor's bookkeeping is dated with the trail: versions weeks old, and the newest save hours
    # old, so a page's editor has a recent "saved by" to show.
    now = timezone.now()
    assert PageVersion.objects.filter(created_at__lt=now - timedelta(days=7)).exists()
    newest = cms_events.filter(action="cms.page.updated").order_by("-at").first()
    assert now - timedelta(days=1) < newest.at < now
    assert Page.objects.get(slug="arkiv/gamle-sider").redirects.filter(old_path="arkiv/gammel-side").exists()

    client = Client()
    client.force_login(Resident.objects.get(email="formand@gahk.dk"))
    log = reverse("cms:change_log")
    page = client.get(log).content.decode()
    assert "Gendannede siden" in page and "Uden for editoren" in page
    assert "Ændrede menuen" in client.get(f"{log}?type=menu").content.decode()
    assert "Rettede nyheden" in client.get(f"{log}?person=system").content.decode()


@pytest.mark.django_db
def test_seed_demo_gives_the_godkend_page_a_request_of_every_kind(client: Client) -> None:
    """Fotogruppen's approval page is empty unless residents outside it upload, so the seed does it:
    for formand@ to approve and beboer@ to see their own waiting album."""
    from django.urls import reverse
    from django.utils import timezone

    from notifications.categories import PHOTO_ALBUM_APPROVALS, Importance
    from notifications.models import Notification
    from photo_album import approvals
    from photo_album.models import Album, Media, MediaStatus

    formand = Resident.objects.get(email="formand@gahk.dk")
    beboer = Resident.objects.get(email="beboer@gahk.dk")
    requests = approvals.pending_requests()
    by_album: dict[str, list[approvals.Request]] = {}
    for request in requests:
        by_album.setdefault(request.album.name, []).append(request)
    assert sorted(by_album) == ["Brætspilsaften", "Halloween", "Juleklip", "Sommerfest", "Studietur"]

    # Two residents' uploads to one album: two requests, one with a new sub-album, one over two
    # levels of sub-albums.
    sommerfest = {request.uploader: request for request in by_album["Sommerfest"]}
    assert len(sommerfest) == 2
    bente, other = sommerfest[beboer], next(r for u, r in sommerfest.items() if u != beboer)
    assert {item.album.name for item in bente.media} == {"Sommerfest", "Lørdag", "Natten"}
    assert [album.name for album in other.tops] == ["Søndag"] and other.media
    # A sub-album's uploads, the oldest request, close enough to the purge to make the reminder Høj.
    assert requests[0].album.name == "Studietur"
    assert {item.album.name for item in requests[0].media} == {"Prag"}
    assert requests[0].expires_at - timezone.now() <= approvals.URGENT_BEFORE
    # beboer@'s own new album, its sub-album inside, and an approved one of its name made since.
    (halloween,) = by_album["Halloween"]
    assert halloween.uploader == beboer
    assert [album.name for album in halloween.new_albums] == ["Halloween", "Kostumer"]
    assert Album.objects.filter(name="Halloween", parent=None, folder="2026", pending=False).exists()
    # An album asked for with nothing in it yet, and one whose approval's merge failed.
    (empty,) = by_album["Brætspilsaften"]
    assert empty.new_album and not empty.media
    (failed,) = by_album["Juleklip"]
    assert failed.failed_merges and failed.media
    # A rejection's leftovers: binned items, and a pending album holding only those, in no request.
    rejected = Media.objects.filter(status=MediaStatus.REJECTED, deleted_at__isnull=False)
    assert {item.album.name for item in rejected} == {"Tagterrassen", "Hyttetur"}
    assert Album.objects.get(name="Tagterrassen").pending

    # The page, for an administrator: the list, and the name clash on beboer@'s request.
    client.force_login(formand)
    page = client.get(reverse("photo_album:approvals"))
    assert page.status_code == 200
    assert beboer.full_name in page.content.decode()
    clash = client.get(reverse("photo_album:approval", args=[halloween.album.pk, beboer.pk]))
    assert "approval-clash" in clash.content.decode()
    assert (
        "mislykkedes"
        in client.get(
            reverse("photo_album:approval", args=[failed.album.pk, failed.uploader_pk])
        ).content.decode()
    )
    approvals_rows = Notification.objects.filter(recipient=formand, category=PHOTO_ALBUM_APPROVALS)
    assert approvals_rows.filter(importance=Importance.HOEJ).exists(), "the reminder, Høj"
    assert approvals_rows.exclude(group_key="").get().actors

    # A pending album is its maker's (and Fotogruppen's) alone.
    client.force_login(beboer)
    assert client.get(reverse("photo_album:detail", args=[halloween.album.pk])).status_code == 200
    client.force_login(Resident.objects.get(email="ak@gahk.dk"))
    assert client.get(reverse("photo_album:detail", args=[halloween.album.pk])).status_code == 404

    # A re-seed adds nothing.
    from photo_album import demo

    notifications = Notification.objects.count()
    assert demo.seed(list(Resident.objects.order_by("pk")), timezone.now(), None) == 0  # type: ignore[arg-type]
    assert len(approvals.pending_requests()) == len(requests)
    assert Notification.objects.count() == notifications


@pytest.mark.django_db
def test_seed_demo_fills_the_outbox_with_every_kind_and_status(seeded: Seeded) -> None:
    """The mail page needs a mail in every state, and seeding must send none of them (core.demo)."""
    from datetime import timedelta

    from django.conf import settings as django_settings

    from core import mail as outbox
    from core.models import OutgoingMail

    Status, Kind = OutgoingMail.Status, OutgoingMail.Kind
    # The seed's own moment, not the clock: the greylisted reset is due a minute after it, which a slow
    # seed outlasts.
    now = seeded.now
    mails = OutgoingMail.objects.all()

    # Nothing went out: any mail whose delivery is started is delivered, through locmem (see `seeded`).
    assert seeded.mails_sent == 0
    assert {m.status for m in mails} == set(Status.values)
    assert {m.kind for m in mails} == set(Kind.values)
    residents = set(Resident.objects.values_list("email", flat=True))
    assert all(m.recipients in residents for m in mails.exclude(subject__contains="henvendelse"))

    # The bulk send under way: the window full, three overviews held back by it.
    assert outbox.quota_wait(now) is not None
    assert outbox._due(now, [Kind.BULK]).count() == 3
    # Waiting again after a failed try: a full mailbox (bulk) and a greylisted reset (interactive).
    retrying = mails.filter(status=Status.QUEUED).exclude(error="")
    assert {m.kind for m in retrying} == {Kind.BULK, Kind.INTERACTIVE}
    assert all(m.next_attempt_at > now and m.payload for m in retrying)

    # Stored as the deliverer leaves them: content gone once sent or expired, kept while it may be resent.
    assert not mails.filter(status__in=[Status.SENT, Status.EXPIRED]).exclude(payload={}).exists()
    assert all(m.error.startswith(outbox.EXPIRED_ERROR) for m in mails.filter(status=Status.EXPIRED))
    assert mails.get(status=Status.UNKNOWN).error == outbox.LOST_ERROR
    failed = list(mails.filter(status=Status.FAILED))
    assert any(outbox.can_send_again(m, now) for m in failed), "a failure to try Send igen on"
    assert any(not m.payload for m in failed), "an old failure the purge has emptied"
    # Made as the sending code makes them: from the one sender, with a Reply-To and the automatic headers.
    kept = [m.payload for m in mails.exclude(payload={})]
    assert kept
    assert all(p["from_email"].endswith(f"<{django_settings.MAIL_SENDER}>") for p in kept)
    assert all(p["reply_to"] and p["headers"]["Auto-Submitted"] == "auto-generated" for p in kept)

    # Spread over time, so each period filter shows a different set.
    ages = [now - m.created_at for m in mails]
    assert min(ages) < timedelta(minutes=5)
    assert any(timedelta(days=1) < age < timedelta(days=7) for age in ages)
    assert any(timedelta(days=7) < age < outbox.RETENTION for age in ages)


@pytest.mark.django_db
def test_seed_demo_leaves_no_mail_waiting_for_a_backend_that_really_sends(
    seeded: Seeded, settings: object
) -> None:
    """A queued mail is sent by deliver_mail's next run: with SMTP configured, to the demo's gahk.dk addresses."""
    from core.demo import seed as seed_mail
    from core.models import OutgoingMail

    settings.MAIL_DELIVERY_BACKEND = "django.core.mail.backends.smtp.EmailBackend"  # type: ignore[attr-defined]

    # Only the mails, again: the rest of the seed does not look at the backend.
    OutgoingMail.objects.all().delete()
    seed_mail(list(Resident.objects.order_by("pk")), seeded.now, random.Random(1))

    assert not OutgoingMail.objects.filter(status=OutgoingMail.Status.QUEUED).exists()
    assert OutgoingMail.objects.filter(status=OutgoingMail.Status.FAILED).exists()


@pytest.mark.django_db
def test_seed_demo_gives_the_logins_calendar_subscriptions_in_each_state() -> None:
    """/calendar/settings shows when the address was last fetched and warns after a week; the settings change
    what the feed holds. A subscription is otherwise only made on the first visit, never fetched."""
    from django.test import Client
    from django.urls import reverse

    from calendars.models import CalendarSubscription

    def page(email: str) -> str:
        client = Client()
        client.force_login(Resident.objects.get(email=email))
        return client.get(reverse("calendars:settings")).content.decode()

    assert "Sidst hentet" in page("beboer@gahk.dk")
    assert "ikke hentet adressen i over en uge" in page("formand@gahk.dk")
    assert "Ikke hentet af en kalender-app endnu" in page("oel@gahk.dk")
    assert not CalendarSubscription.objects.filter(resident__email="admin@gahk.dk").exists()
    assert "Ikke hentet af en kalender-app endnu" in page("admin@gahk.dk"), "made on the first visit"

    def feed(email: str) -> str:
        token = CalendarSubscription.objects.get(resident__email=email).token
        return Client().get(reverse("calendars:feed", args=[token])).content.decode()

    everything, accepted_only = feed("beboer@gahk.dk"), feed("ak@gahk.dk")
    for entry in ("Ikke svaret: ", "Venteliste: ", "Aflyst: ", "fylder"):
        assert entry in everything, entry
    assert "Ikke svaret: " not in accepted_only and "fylder" not in accepted_only
    assert CalendarSubscription.objects.get(resident__email="ak@gahk.dk").rotated_at is not None


@pytest.mark.django_db
def test_the_seeded_outbox_shows_on_the_mail_page(seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """`task seed` gives Administration → Mails something in every place: each status in the filter,
    the bulk mails the rate limit holds back, the mails waiting again, a failure to send again — and
    the admin summary's MAILS section a failure of last month."""
    from django.test import Client
    from django.urls import reverse

    from core.models import OutgoingMail

    # The bulk mails are held back for minutes after the seed's moment, however long ago that is by now.
    monkeypatch.setattr("django.utils.timezone.now", lambda: seeded.now)
    client = Client()
    client.force_login(Resident.objects.get(email="formand@gahk.dk"))

    page = client.get(reverse("siteadmin:mails")).content.decode()

    for label in ("I kø", "Sendes", "Sendt", "Fejlet", "Udløbet", "Ukendt"):
        assert label in page
    assert "3 masseudsendelser venter" in page
    assert "Prøves igen (2)" in page
    failed = OutgoingMail.objects.filter(status=OutgoingMail.Status.FAILED).exclude(payload={}).first()
    assert "Send igen" in client.get(reverse("siteadmin:mail_detail", args=[failed.pk])).content.decode()
    # Last month's mail in the admin summary, a failure included.
    from core.admin_summary import compose

    assert "  Fejlet: 1" in compose()[1]


@pytest.mark.django_db
def test_the_seeded_mails_carry_their_groups_sender_and_reply_to(settings: object) -> None:
    """Made by the code that sends them, the demo's mails go through core.mail's sender logic: the
    ones still holding their content show the group's name, its Reply-To and the automatic headers."""
    from core import mail as outbox
    from core.models import OutgoingMail

    kept = OutgoingMail.objects.exclude(payload={})

    overview = kept.filter(subject__startswith="Ølkælderoversigt", status=OutgoingMail.Status.QUEUED).first()
    assert overview.payload["from_email"] == f"GAHK Ølkælderen <{settings.MAIL_SENDER}>"  # type: ignore[attr-defined]
    assert overview.payload["reply_to"] == [settings.OELKAELDER_EMAIL]  # type: ignore[attr-defined]
    reset = kept.get(kind=OutgoingMail.Kind.INTERACTIVE)
    assert reset.payload["reply_to"] == [settings.DEFAULT_REPLY_TO]  # type: ignore[attr-defined]
    assert all(m.payload["headers"] == outbox.AUTOMATIC_HEADERS for m in kept)


@pytest.mark.django_db
def test_seed_demo_fills_the_worker_jobs_page_in_every_state(client: Client) -> None:
    """No worker has run in a seeded database, and none on a Mac measures memory, so the page would
    be empty: every state it shows comes from the seed, through the page's own queries."""
    from django.urls import reverse
    from django.utils import timezone

    from core.models import WorkerJobLog
    from core.worker_jobs_demo import task_id
    from residents.views_admin import JobFilters, _child_jobs, _history_counts, _job_details, _running

    now = timezone.now()

    running = _running(now)
    live = [job for job in running if not job.over_time_limit]
    assert {job.task for job in live} == {
        "gahkflix.tasks.process_video_file",
        "photo_album.tasks.build_media_derivatives",
    }
    encode = next(job for job in live if job.progress is not None)
    assert encode.task_context.startswith("Video: ")
    assert encode.task_context.endswith("(Revy)")
    assert [job.task for job in running if job.over_time_limit] == ["gahkflix.tasks.recover_stalled"]

    counts = _history_counts(JobFilters(include_children=True))
    assert (counts["FAILURE"], counts["STARTED"]) == (3, 3)
    assert counts["SUCCESS"] > 40

    # Memory: so far while it runs, ffmpeg the largest; near the limit for the one that ran out; and
    # "–" where it was not measured.
    lost = WorkerJobLog.objects.get(task_id=task_id("encode-lost"))
    assert lost.peak_memory > 1400 * 1024 * 1024
    assert lost.peak_program == "ffmpeg"
    assert WorkerJobLog.objects.get(task_id=task_id("encode-unmeasured")).peak_memory is None
    assert WorkerJobLog.objects.get(task_id=task_id("upload/running")).peak_memory is None

    # The import names its ZIP and albums, and lists a thumbnail sub-job per picture.
    album_import, _record = _job_details(task_id("album-import"), now)
    assert album_import.task_context.startswith("ZIP: sommerfest-2026.zip (mappe: 2026); albummer: ")
    children, child_counts = _child_jobs(task_id("album-import"))
    assert child_counts == {"SUCCESS": 17}
    assert all(child.task_context.startswith("Medie: ") for child in children)

    client.force_login(Resident.objects.get(email="formand@gahk.dk"))
    assert client.get(reverse("siteadmin:worker_jobs")).status_code == 200
    page = client.get(reverse("siteadmin:worker_job_detail", args=[task_id("encode-running")]))
    assert "(ffmpeg) · indtil nu" in page.content.decode()


@pytest.mark.django_db
def test_seed_demo_gives_gahkflix_premieres_partial_dates_and_drafts_in_every_state() -> None:
    """What the premieres and the drafts look like is hard to reach by hand: a premiere only comes out
    at its minute, and a draft is processing for seconds. The demo holds each state still."""
    from datetime import timedelta

    from django.utils import timezone

    from gahkflix import services
    from gahkflix.dating import DatePrecision, DateSource
    from gahkflix.models import MAX_DRAFTS, FileState, PremiereBlur, Video, VideoEvent

    now = timezone.now()

    # `Kommer snart`, soonest first: the series' next episode, then beboer@'s own film.
    upcoming = list(Video.objects.upcoming().order_by("premiere_at"))
    assert [v.title for v in upcoming] == ["Fællesspisning", "Vinterbadning"]
    assert upcoming[0].series is not None and upcoming[0].episode == 3
    assert {v.premiere_blur for v in upcoming} == {PremiereBlur.LIGHT, PremiereBlur.HEAVY}
    assert upcoming[1].uploaded_by.email == "beboer@gahk.dk"
    assert all(v.announced_at is None for v in upcoming), "an upcoming premiere is announced at its minute"

    # Out a few hours ago, published before its premiere and announced at it; still takeable back.
    concert = Video.objects.get(title="Kælderkoncert")
    assert concert.is_released and concert.premiere_at < now
    assert concert.published_at < concert.premiere_at == concert.announced_at
    assert concert.can_be_taken_back
    assert concert.events.filter(kind=VideoEvent.Kind.PREMIERED).exists()

    # The three kinds of release date.
    precisions = set(Video.objects.released().values_list("release_precision", flat=True))
    assert precisions == {DatePrecision.DAY, DatePrecision.MONTH, DatePrecision.YEAR}

    # beboer@'s drafts, one of each kind, with room left to upload more.
    beboer = Resident.objects.get(email="beboer@gahk.dk")
    drafts = Video.objects.drafts().filter(uploaded_by=beboer)
    assert 1 <= MAX_DRAFTS - drafts.count() < MAX_DRAFTS
    states = {draft.title: draft.files.get().state for draft in drafts}
    assert states["Revyprøve"] == FileState.PROCESSING
    assert states["Gangmøde"] == FileState.QUEUED
    assert services.queue_ahead(drafts.get(title="Gangmøde").files.get()) == 1
    assert states["Lydoptagelse"] == FileState.FAILED
    summer = drafts.get(title="Sommerfest")
    assert summer.released_on is None, "the date is the uploader's to fill in"
    assert summer.file.date_guess_source == DateSource.NAME and summer.file.date_guess
    assert services.missing_for_publishing(summer) == ["Udfyld udgivelsesdatoen – mindst året."]
    party = drafts.get(title="Gangfest")
    assert party.premiere_at > now and not services.missing_for_publishing(party)
    trip = drafts.get(title="Rusturen")
    assert trip.draft_since is not None and trip.draft_since > trip.created_at + timedelta(days=60)
    assert trip.events.filter(kind=VideoEvent.Kind.UNPUBLISHED).exists()


@pytest.mark.django_db
def test_seed_demo_gives_the_kitchen_every_zone_verdict_and_plan_state() -> None:
    """kitchen.demo promises a picture: every zone today, every combination of the overview's two
    verdicts, statements that add up, and the plan's awkward states. Each is checked here, so a
    change to the rules that quietly empties one of them fails rather than leaving a blank cell."""
    import datetime

    from django.urls import reverse
    from django.utils import timezone

    from kitchen import demo, services
    from kitchen.models import KitchenAssignment, KitchenPointEntry, KitchenShift
    from residents.models import Residency

    now = timezone.now()

    # Statements: an unbroken chain of balances, in time order, ending where the profile said.
    for resident in Resident.objects.all():
        entries = list(resident.kitchen_entries.order_by("id"))
        balance = 0
        for entry in entries:
            assert (entry.balance_before, entry.balance_after) == (balance, balance + entry.amount)
            balance = entry.balance_after
        assert [e.created_at for e in entries] == sorted(e.created_at for e in entries)
    balances = KitchenPointEntry.balances()
    for email, (_profile, balance) in demo.LOGINS.items():
        assert balances[Resident.objects.get(email=email).pk] == balance, email
    kinds = set(KitchenPointEntry.objects.values_list("kind", flat=True))
    assert kinds == {"shift", "monthly", "absence", "trade", "manual"}

    # Every zone now, and every combination of "fine in 30 days" and "fine at the end".
    year, month = active_period()
    current = list(Resident.objects.filter(residencies__year=year, residencies__month=month))
    forecasts = services.forecasts(current)
    zones, verdicts = set(), set()
    for resident in current:
        steps, balance = forecasts[resident.pk], balances.get(resident.pk, 0)
        soon = services.balance_at(balance, steps, now + datetime.timedelta(days=services.OUTLOOK_DAYS))
        end = steps[-1].balance if steps else balance
        zones.add(services.zone(balance))
        verdicts.add((soon >= 0, end >= 0))
    assert zones == {"good", "warn", "neg", "alarm"}
    assert verdicts == {(True, True), (True, False), (False, True), (False, False)}

    # The plan: history behind, the calendar ahead, and the states that take effort to make by hand.
    assert KitchenShift.objects.filter(date=services.calendar_horizon()).exists()
    assert KitchenShift.objects.filter(ends_at__lte=now, completed_at__isnull=False).count() > 100
    assert services.unmanned_shifts(datetime.timedelta(hours=24)).exists()
    assert (
        KitchenShift.objects.filter(starts_at__gt=now, is_disabled=True).exclude(disabled_reason="").exists()
    )
    assert {"more", "less"} <= {s.points_trend for s in KitchenShift.objects.filter(starts_at__gt=now)}
    assert KitchenShift.objects.filter(starts_at__gt=now, kind="special").exists()
    ahead = KitchenAssignment.objects.filter(shift__starts_at__gt=now)
    assert ahead.filter(spots=2).exists(), "nobody holds both spots of an evening"
    assert ahead.filter(for_sale=True, sale_bonus__gt=0).exists() == services.SALE_BONUS_ENABLED
    beboer = Resident.objects.get(email="beboer@gahk.dk")
    assert ahead.filter(resident=beboer, for_sale=True).exists()
    assert any(services.can_unenroll(a) for a in ahead.filter(resident=beboer).select_related("shift")), (
        "beboer@ has no sign-up inside the regret window"
    )
    assert ahead.filter(self_enrolled_at__gt=now - datetime.timedelta(minutes=10)).count() == 1
    assert KitchenAssignment.objects.filter(is_absent=True).count() == 2
    assert Residency.objects.filter(resident__email="koekken@gahk.dk", year=year, month=month).exists()

    client = Client()
    for email, status in (("koekken@gahk.dk", 200), ("inspektion@gahk.dk", 200), ("beboer@gahk.dk", 403)):
        client.force_login(Resident.objects.get(email=email))
        assert client.get(reverse("kitchen:dashboard")).status_code == status, email


@pytest.mark.django_db
def test_seeding_again_replaces_everything(seeded: Seeded, settings: object, tmp_path: Path) -> None:
    """--fresh must not duplicate or raise. The append-only audit trail too: emptied and written again."""
    from core.models import WorkerJobLog
    from kitchen.models import KitchenPointEntry
    from notifications import categories
    from notifications.models import Notification

    # Its own copy of the files: the rows it deletes come back for the other tests, files would not.
    settings.MEDIA_ROOT = shutil.copytree(seeded.media, tmp_path / "seeded")  # type: ignore[attr-defined]

    def counts() -> dict[str, int]:
        return {
            m.__name__: m.objects.count() for m in (Resident, AuditEvent, WorkerJobLog, KitchenPointEntry)
        }

    before = counts()
    first_files = _demo_files()
    _seed()

    assert counts() == before
    # The first seed's photos and films went with their rows; the second seed's files are there.
    second_files = _demo_files()
    assert first_files and second_files
    assert not first_files & second_files
    assert {m.original.name for m in Media.objects.all()} <= second_files
    bell = Notification.objects.filter(recipient__email="beboer@gahk.dk")
    assert bell.exclude(category=categories.GAHKFLIX_UPLOADS).count() == 9
