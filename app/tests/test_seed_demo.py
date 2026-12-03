"""Smoke test for the seed_demo dev fixture command: it should run, be idempotent, and produce
data that lights up the app's real queries (active period, roles, derived ølkælder balances)."""

from datetime import date
from typing import Any

import pytest
from django.core.management import call_command
from django.test import Client

from audit import trail
from audit.models import AuditEvent
from den_hurtige.models import QuickPost
from drive.access import Viewer
from drive.models import Folder
from oelkaelder.models import Shopper
from residents.models import Resident, active_period
from residents.permissions import real_roles


@pytest.mark.django_db
def test_seed_demo_populates_and_is_idempotent() -> None:
    # --force because Django's test runner forces DEBUG=False, which the safety guard blocks.
    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
    # 12 seeded residents, one of whom then moves out and is replaced by a newly created one, so the
    # current month stays full (see _seed_residencies). That keeps a leaver for the regnskab page
    # without leaving the alumneliste a person short.
    first_count = Resident.objects.count()
    assert first_count == 13
    first_trail = AuditEvent.objects.count()

    # Re-running with --fresh must not duplicate or raise (idempotent).
    # --force because Django's test runner forces DEBUG=False, which the safety guard blocks.
    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
    assert Resident.objects.count() == first_count
    # The append-only trail too: emptied and written again, not doubled.
    assert AuditEvent.objects.count() == first_trail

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

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)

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

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)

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
    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)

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

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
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

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)  # still idempotent
    again = Notification.objects.filter(recipient__email="beboer@gahk.dk")
    assert again.exclude(category=categories.GAHKFLIX_UPLOADS).count() == 9


@pytest.mark.django_db
def test_seed_demo_writes_weeks_of_audit_history(settings: Any) -> None:  # noqa: ANN401
    """The rest of the seed is unaudited (loading demo data is nobody's action), so without its own
    step the audit page would be empty on a fresh checkout. The step writes the weeks before today:
    every kind of line the page shows, by different people from different addresses, with before and
    after values that are true because the history ends at the seeded data."""
    from datetime import timedelta

    from django.test import Client
    from django.utils import timezone

    from residents.models import Role, RoleAssignment

    settings.AUDIT_FALLBACK = True  # as outside the tests, so the shell fix is recorded (as System)
    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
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
    # The page lists by id, so the history was written in time order. Drive's demo comes after it,
    # its events dated by its own steps (drive.demo).
    times = list(events.exclude(action__startswith="drive.").order_by("id").values_list("at", flat=True))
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
    # Drive's demo is written last (core seed_demo), so its events lead the page.
    assert "mislykket login" in client.get("/admin/audit?area=auth").content.decode()
    assert "Uden handling" in client.get("/admin/audit?unclaimed=1").content.decode()


@pytest.mark.django_db
def test_seed_demo_fills_drive_for_every_login() -> None:
    """Drive starts empty, so a fresh checkout needs something in every state each part of Drive
    has. One seed for all of them, as a seed run is slow, with the default number of residents:
    some cases are a colleague's change to a login's file, so a group needs more than one member.
    The first test above covers a second --fresh run over Drive's rows."""
    call_command("seed_demo", "--fresh", "--force", verbosity=0)
    seeded = _DriveSeed()

    _check_drive_structure(seeded)
    _check_drive_files(seeded)
    _check_drive_locks(seeded)
    _check_drive_shared(seeded)
    _check_drive_sharing(seeded)
    _check_drive_standing(seeded)
    _check_drive_preview(seeded)
    _check_drive_search(seeded)
    _check_drive_office(seeded)
    _check_drive_readme(seeded)
    _check_drive_text(seeded)


class _DriveSeed:
    def __init__(self) -> None:
        from django.utils import timezone

        from drive.periods import period_containing

        self.today = timezone.localdate()
        self.current = period_containing(self.today)
        self.by_email = {r.email: r for r in Resident.objects.all()}

    def viewer(self, email: str, *, oversees: bool = False) -> Viewer:
        return Viewer.build(self.by_email[email].pk, oversees=oversees, today=self.today)

    def group(self, email: str) -> Folder:
        """The login's group folder this month."""
        residency = self.by_email[email].residencies.get(year=self.today.year, month=self.today.month)
        return Folder.objects.get(kind=Folder.Kind.GROUP, workgroup=residency.workgroup)

    def period(self, email: str, start: date) -> Folder:
        return self.group(email).children.get(period_start=start)


def _check_drive_structure(seeded: _DriveSeed) -> None:
    """Folders some logins may open, some only see the size of, and some not see at all."""
    from drive import services
    from drive.access import Level
    from drive.models import File

    today, current = seeded.today, seeded.current
    now_folder = seeded.period("regnskab@gahk.dk", current.start)
    older = seeded.period("regnskab@gahk.dk", current.previous().previous().start)
    assert File.objects.filter(folder__path__startswith=now_folder.path).count() >= 4
    assert seeded.viewer("regnskab@gahk.dk").level(now_folder) == Level.WRITE
    # The period before, whatever today's date: they were in the group then too (drive.demo).
    previous = seeded.period("regnskab@gahk.dk", current.previous().start)
    assert seeded.viewer("regnskab@gahk.dk").level(previous) == Level.WRITE
    assert seeded.viewer("regnskab@gahk.dk").level(older) == Level.READ
    # The overseers read earlier periods, and see only the name and size of a current one of a group
    # they are not in themselves.
    formand = seeded.viewer("formand@gahk.dk", oversees=True)
    assert formand.level(older) == Level.READ
    others = [
        seeded.period(email, current.start)
        for email in ("regnskab@gahk.dk", "ak@gahk.dk", "oel@gahk.dk")
        if seeded.group(email) != seeded.group("formand@gahk.dk")
    ]
    assert others
    assert all(formand.level(folder) == Level.META for folder in others)
    # A plain resident sees only the groups they have been in, and their note is in this month's.
    beboer = seeded.viewer("beboer@gahk.dk")
    groups = list(Folder.objects.filter(kind=Folder.Kind.GROUP))
    visible = [group for group in groups if beboer.level(group) > Level.NONE]
    assert 0 < len(visible) < len(groups)
    own = seeded.group("beboer@gahk.dk")
    assert own in visible
    assert File.objects.filter(
        folder__path__startswith=own.path, created_by=seeded.by_email["beboer@gahk.dk"]
    ).exists()

    # Fælles: this year and last year to write in, the year before to read only.
    years = {f.period_start.year: f for f in Folder.objects.filter(kind=Folder.Kind.YEAR)}
    assert beboer.level(years[today.year]) == Level.WRITE
    assert beboer.level(years[today.year - 1]) == Level.WRITE
    assert beboer.level(years[today.year - 2]) == Level.READ
    assert all(File.objects.filter(folder=years[y]).exists() for y in (today.year - 1, today.year - 2))

    # Real bytes of many kinds, so each downloads and opens.
    names = list(File.objects.values_list("name", flat=True))
    assert {n.rsplit(".", 1)[-1] for n in names} >= {"pdf", "xlsx", "docx", "csv", "md", "png", "jpg", "txt"}
    for file in File.objects.all():
        version = file.latest_version()
        with services.storage().open(version.key, "rb") as stored:
            assert len(stored.read()) == file.size > 0


def _check_drive_files(seeded: _DriveSeed) -> None:
    """The bin, versions and history: each needs something done to a file after it was uploaded."""
    from datetime import timedelta

    from django.utils import timezone

    from drive import history, services
    from drive.models import BIN_DAYS, File
    from notifications.models import Notification

    regnskab = seeded.by_email["regnskab@gahk.dk"]
    # In the bin: one deleted by a colleague (its creator is told), one about to go for good, and a
    # deleted folder kept for the binned file in it.
    binned = File.objects.filter(deleted_at__isnull=False)
    receipt = binned.get(name="Kvittering 3.jpg")
    assert receipt.deleted_by != regnskab
    assert Notification.objects.filter(recipient=regnskab, url__endswith="/bin").exists()
    assert binned.filter(deleted_at__lt=timezone.now() - timedelta(days=BIN_DAYS - 5)).exists()
    assert binned.filter(folder__deleted_at__isnull=False).exists()
    # Versions: a colleague's version after regnskab@ downloaded the file warns on replacing it, and
    # an old version restored on top.
    budget = File.objects.get(name=f"Budget {seeded.current.name}.xlsx")
    try:
        services.check_stale(budget, regnskab.pk)
        raise AssertionError("replacing the budget should warn that a colleague changed it")
    except services.Stale:
        pass
    assert File.objects.get(name="Kontoplan.xlsx").versions.filter(restored_from=1).exists()
    # History: every kind of line, and ak@ told that somebody renamed their file.
    lines = {line.action for line in history.all_lines()}
    assert lines >= {
        "created",
        "version",
        "version_restored",
        "renamed",
        "moved",
        "copied",
        "deleted",
        "restored",
    }
    assert Notification.objects.filter(recipient__email="ak@gahk.dk", title__contains="omdøbte").exists()
    assert Folder.objects.filter(deleted_at__isnull=False).count() == 1


def _check_drive_locks(seeded: _DriveSeed) -> None:
    """Locks and the requests page: pending, approved and rejected unlocks and purges."""
    from django.utils import timezone

    from drive import history
    from drive.models import ApprovalRequest, File, Folder

    requests = ApprovalRequest.objects.all()
    for kind in ApprovalRequest.Kind.values:
        for state in ApprovalRequest.State.values:
            assert requests.filter(kind=kind, state=state).exists(), (kind, state)
    # Pending ones are for admin@ and formand@ to decide: neither of them asked.
    pending = requests.filter(state=ApprovalRequest.State.PENDING)
    assert not pending.filter(requested_by__email__in=["admin@gahk.dk", "formand@gahk.dk"]).exists()
    # Locked by the nightly task and by hand, a locked folder, and a file unlocked for now.
    assert File.objects.filter(locked_at__isnull=False, locked_by__isnull=True).exists()
    assert File.objects.filter(locked_at__isnull=False, locked_by__isnull=False).exists()
    assert Folder.objects.filter(kind=Folder.Kind.FOLDER, locked_at__isnull=False).exists()
    assert File.objects.filter(unlocked_until__gt=timezone.now()).exists()
    lines = {line.action for line in history.all_lines()}
    assert lines >= {
        "locked",
        "unlock_requested",
        "unlock_decided",
        "purge_requested",
        "purge_decided",
        "purged",
    }
    # The space's activity page has lines with their place.
    assert all(line.space for line in history.all_lines())


def _check_drive_shared(seeded: _DriveSeed) -> None:
    """Delte mapper: one per moderator login, a member's view and an outsider's, one near its expiry,
    one archived, and every kind of member change in the activity."""
    from drive import history
    from drive.access import Level
    from drive.models import ApprovalRequest, Folder, SharedFolder

    tops = {f.name: f for f in Folder.objects.filter(kind=Folder.Kind.SHARED)}
    theme, trip, harvest = tops["Temafest"], tops["Studietur"], tops["Høstfest"]
    assert seeded.viewer("beboer@gahk.dk").moderates(theme.shared_id)
    assert seeded.viewer("formand@gahk.dk", oversees=True).level(trip) >= Level.READ
    # admin@ is in none of them: the number, size and count only.
    admin = seeded.viewer("admin@gahk.dk", oversees=True)
    assert admin.level(theme) == admin.level(trip) == Level.META
    # Archived: readable by everyone, under Delte mapper/<year>.
    assert harvest.shared.archived_at is not None
    assert harvest.parent.kind == Folder.Kind.ARCHIVE_YEAR
    assert seeded.viewer("beboer@gahk.dk").level(harvest) == Level.READ
    # Warned about its expiry, and a purge waiting for beboer@ as moderator.
    assert SharedFolder.objects.filter(warned_for__isnull=False, archived_at__isnull=True).exists()
    assert ApprovalRequest.objects.filter(shared=theme.shared, state=ApprovalRequest.State.PENDING).exists()
    lines = {line.action for line in history.all_lines() if line.shared == theme.shared_id}
    assert lines >= {"member_added", "member_removed", "member_left", "role_changed", "expiry_changed"}
    assert any(line.action == "archived" for line in history.all_lines())


def _check_drive_sharing(seeded: _DriveSeed) -> None:
    """`Delt med mig` for the logins, `Delt med <gruppe>` for beboer@'s group, and both kinds of
    edit share used."""
    from drive import history, sharing
    from drive.access import Level
    from drive.models import File, Share

    for email in ("ak@gahk.dk", "oel@gahk.dk", "regnskab@gahk.dk"):
        assert sharing.shared_with_me(seeded.viewer(email)), email
    assert not Share.objects.filter(resident__email="beboer@gahk.dk").exists()  # see drive.demo
    beboer = seeded.viewer("beboer@gahk.dk")
    for_group = Share.objects.filter(workgroup__isnull=False)
    assert for_group.filter(file__folder__period_start__isnull=True).exists()
    assert for_group.filter(file__folder__period_start__isnull=False).exists()
    shared_files = [row.file for row in for_group if row.file is not None]
    assert any(beboer.file_level(file) >= Level.READ for file in shared_files)
    # Edit shares used: a version added to a file, and a file added in a folder, by the recipients.
    plan = File.objects.get(name="Arbejdsplan.csv")
    assert plan.versions.filter(created_by=seeded.by_email["regnskab@gahk.dk"]).exists()
    assert File.objects.filter(
        name="Kvittering Ølkælderen.jpg", created_by=seeded.by_email["oel@gahk.dk"]
    ).exists()
    assert any(line.action == "unshared" for line in history.all_lines())


def _check_drive_standing(seeded: _DriveSeed) -> None:
    """Fællesmøder across two years, written by admins and Inspektionen only, and a group's standing
    folders defined for next period and stopped."""
    from drive import standing
    from drive.models import StandingFolder

    meetings = StandingFolder.objects.get(name="Fællesmøder")
    copies = standing.copies(meetings)
    assert {copy.period_start.year for copy in copies} == {seeded.today.year, seeded.today.year - 1}
    beboer = seeded.viewer("beboer@gahk.dk")
    entries = standing.combined(beboer, meetings)
    assert len({entry.copy.pk for entry in entries}) == 2
    current = next(copy for copy in copies if copy.period_start.year == seeded.today.year)
    assert not beboer.can_create_in(current)
    assert seeded.viewer("formand@gahk.dk", oversees=True).can_create_in(current)
    groups = StandingFolder.objects.filter(space="group")
    assert groups.filter(stopped_at__isnull=False).exists()
    assert groups.filter(stopped_at__isnull=True, starts_on__gt=seeded.today).exists()


def _check_drive_preview(seeded: _DriveSeed) -> None:
    """A file of every kind the preview knows (presentations come with live editing's blank one),
    images with their thumbnails made, one that cannot be shown, and the text cases."""
    from drive import preview
    from drive.models import File, ImagePreview

    kinds = {preview.kind_of(name) for name in File.objects.values_list("name", flat=True)}
    assert kinds >= set(preview.Kind) - {preview.Kind.PRESENTATION}
    previews = ImagePreview.objects.all()
    assert previews.filter(state=ImagePreview.State.READY).count() >= 10
    assert not previews.filter(state=ImagePreview.State.PENDING).exists()
    assert previews.filter(state=ImagePreview.State.FAILED).count() == 1
    # Excel's CSV: semicolons in Windows' encoding, read as a table with its Danish letters.
    till = File.objects.get(name="Kasseopgørelse.csv")
    assert ["", "I alt", "", "631,00"] in preview.text(till.latest_version(), till.name).rows
    assert "Beløb" in preview.text(till.latest_version(), till.name).text
    sales = File.objects.get(name="Salgshistorik.csv")
    assert preview.text(sales.latest_version(), sales.name).more_rows


def _check_drive_search(seeded: _DriveSeed) -> None:
    """Search finds a name in several places, filtered by who may see them, and a folder has enough
    files to sort."""
    from drive import search
    from drive.models import Folder

    def found(email: str, text: str, **filters: str) -> set[str]:
        hits = search.search(seeded.viewer(email, oversees=email == "formand@gahk.dk"), text, **filters).hits
        return {hit.where for hit in hits}

    regnskab = found("regnskab@gahk.dk", "referat")
    assert len(regnskab) >= 3
    assert len(found("regnskab@gahk.dk", "budget")) > len(found("beboer@gahk.dk", "budget"))
    assert found("oel@gahk.dk", "referat", space="group")
    assert Folder.objects.get(name="Indkøb").files.filter(deleted_at__isnull=True).count() >= 12


def _check_drive_office(seeded: _DriveSeed) -> None:
    """Live editing's cases: every office kind to open, a version with its live session's editors,
    and an older format to view and copy."""
    from drive import office, preview
    from drive.models import File, FileVersion

    names = list(File.objects.values_list("name", flat=True))
    assert {preview.kind_of(name) for name in names} >= set(preview.Kind)
    assert {office.document_type(name) for name in names} >= {"word", "cell", "slide"}
    assert any(office.document_type(name) and not office.editable(name) for name in names)
    assert any(version.editors.count() >= 3 for version in FileVersion.objects.filter(editors__isnull=False))


def _check_drive_readme(seeded: _DriveSeed) -> None:
    """READMEs in three cases of the name, one with HTML that must not come through."""
    from drive import preview
    from drive.models import File

    readmes = File.objects.filter(name_key=preview.README, deleted_at__isnull=True)
    assert {file.name for file in readmes} == {"README.md", "Readme.md", "readme.md"}
    for file in readmes:
        shown = preview.readme(file.latest_version())
        assert shown is not None and shown.html
        assert "<span" not in shown.html


def _check_drive_text(seeded: _DriveSeed) -> None:
    """Files made with `Ny fil` and written in the editor, a Windows file edited with its line endings
    kept, and a text too long for the editor."""
    from drive import services, text
    from drive.models import File

    def stored(file: File) -> bytes:
        with services.storage().open(file.latest_version().key, "rb") as source:
            return source.read()

    note, table = File.objects.get(name="Huskeliste.md"), File.objects.get(name="Kassebeholdning.csv")
    for made in (note, table):
        assert made.versions.get(number=1).size == 0
        assert made.latest_version().number == 2
    assert stored(table).startswith(b"\xef\xbb\xbf")
    keys = File.objects.get(name="Nøgleliste.txt")
    assert keys.versions.count() == 2 and b"\r\n" in stored(keys)
    assert not text.editable(File.objects.get(name="Varmeanlæg fuld log.log"))


@pytest.mark.django_db
def test_seed_demo_has_a_match_for_every_search_group() -> None:
    """The top bar's search groups its results by feature; each group should find something on a
    fresh checkout, Reparationer's archived tickets included."""
    from django.test import Client
    from django.urls import reverse

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
    client = Client()
    client.force_login(Resident.objects.get(email="formand@gahk.dk"))  # a CMS editor: Hjemmeside too

    def groups(q: str) -> dict[str, list[str]]:
        sections = client.get(reverse("search:results"), {"q": q}).context["sections"]
        return {section.key: [hit.detail for hit in section.hits] for section in sections}

    found = {key for q in ["kalender", "bente", "fællesspisning", "sommerfest", "revy"] for key in groups(q)}
    found |= groups("vaskemaskine").keys()
    found |= groups("optagelse").keys()
    found |= groups("husorden").keys()  # Drive: Fælles' house rules
    assert found == {
        "pages",
        "residents",
        "notices",
        "events",
        "albums",
        "films",
        "drive",
        "repairs",
        "website",
    }
    # An archived ticket is found too, after the open ones.
    assert any(detail.startswith("Arkiveret") for detail in groups("køleskab")["repairs"])


@pytest.mark.django_db
def test_seed_demo_gives_the_hjemmeside_change_log_weeks_of_edits(settings: Any) -> None:  # noqa: ANN401
    """The content is seeded unaudited, so the change log needs its own history: every type and
    person its filters offer, text diffs, a rename, a restore, and a change made outside the editor."""
    from datetime import timedelta

    from django.test import Client
    from django.urls import reverse
    from django.utils import timezone

    from audit.models import AuditEntity
    from cms.models import Page, PageVersion
    from cms.views import LOG_KINDS

    settings.AUDIT_FALLBACK = True  # as outside the tests, so the shell fix is recorded (as System)
    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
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

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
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
def test_seed_demo_fills_the_outbox_with_every_kind_and_status(settings: object) -> None:
    """The mail page needs a mail in every state, and seeding must send none of them (core.demo)."""
    from datetime import timedelta

    from django.conf import settings as django_settings
    from django.core import mail as django_mail
    from django.utils import timezone

    from core import mail as outbox
    from core.models import OutgoingMail

    Status, Kind = OutgoingMail.Status, OutgoingMail.Kind
    # Low enough for the demo's dozen residents' ølkælder overview to fill the window (dev's is 10).
    settings.MAIL_RATE_LIMIT = 3  # type: ignore[attr-defined]

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
    now = timezone.now()
    mails = OutgoingMail.objects.all()

    # Nothing went out: conftest delivers any mail whose delivery is started, through locmem.
    assert django_mail.outbox == []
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
def test_seed_demo_leaves_no_mail_waiting_for_a_backend_that_really_sends(settings: object) -> None:
    """A queued mail is sent by deliver_mail's next run: with SMTP configured, to the demo's gahk.dk addresses."""
    from core.models import OutgoingMail

    settings.MAIL_DELIVERY_BACKEND = "django.core.mail.backends.smtp.EmailBackend"  # type: ignore[attr-defined]
    settings.MAIL_RATE_LIMIT = 3  # type: ignore[attr-defined]

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)

    assert not OutgoingMail.objects.filter(status=OutgoingMail.Status.QUEUED).exists()
    assert OutgoingMail.objects.filter(status=OutgoingMail.Status.FAILED).exists()


@pytest.mark.django_db
def test_seed_demo_gives_the_logins_calendar_subscriptions_in_each_state() -> None:
    """/calendar/settings shows when the address was last fetched and warns after a week; the settings change
    what the feed holds. A subscription is otherwise only made on the first visit, never fetched."""
    from django.test import Client
    from django.urls import reverse

    from calendars.models import CalendarSubscription

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)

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
def test_the_seeded_outbox_shows_on_the_mail_page(settings: object) -> None:
    """`task seed` gives Administration → Mails something in every place: each status in the filter,
    the bulk mails the rate limit holds back, the mails waiting again, a failure to send again — and
    the admin summary's MAILS section a failure of last month."""
    from django.test import Client
    from django.urls import reverse

    from core.models import OutgoingMail

    settings.MAIL_RATE_LIMIT = 3  # type: ignore[attr-defined]  # see the test above
    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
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

    settings.MAIL_RATE_LIMIT = 3  # type: ignore[attr-defined]  # see the outbox test above
    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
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

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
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

    # Seeding again replaces the jobs rather than adding to them.
    total = WorkerJobLog.objects.count()
    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
    assert WorkerJobLog.objects.count() == total


@pytest.mark.django_db
def test_seed_demo_gives_gahkflix_premieres_partial_dates_and_drafts_in_every_state() -> None:
    """What the premieres and the drafts look like is hard to reach by hand: a premiere only comes out
    at its minute, and a draft is processing for seconds. The demo holds each state still."""
    from datetime import timedelta

    from django.utils import timezone

    from gahkflix import services
    from gahkflix.dating import DatePrecision, DateSource
    from gahkflix.models import MAX_DRAFTS, FileState, PremiereBlur, Video, VideoEvent

    call_command("seed_demo", "--fresh", "--force", "--residents", "12", verbosity=0)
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
