"""Populate the database with realistic **fake** data for local development and demos.

Why a command (not a JSON fixture): fixtures rot on every schema change, can't produce hashed
passwords, and are painful to scale. This generator stays close to the models, is deterministic
(fixed seed → identical data for everyone), and is safe to re-run.

Usage:
    task seed                      # wipe demo tables + regenerate (dev only)
    python manage.py seed_demo --fresh --residents 40

Safety: refuses to run when DEBUG is off unless --force is given, so it can never wipe a prod DB
by accident. --fresh deletes the demo-managed tables (everything below) inside one transaction, and
empties the audit trail, whose made-up history (audit.demo) is written last. Once the new data is
in, it also removes the previous seed's photo album and GAHKFlix files (WIPED_STORAGE_PREFIXES).

Deterministic logins (all password `demo1234`):
    admin@gahk.dk      superuser (all access)
    formand@gahk.dk    administrator role (all internal tools)
    ak@gahk.dk         AK role
    oel@gahk.dk        Ølkælder role
    regnskab@gahk.dk   Regnskab role
    beboer@gahk.dk     plain resident (no roles)
    koekken@gahk.dk    Køkkengruppen role (kitchen administration and overview)
    inspektion@gahk.dk Inspektionen role (sees the kitchen overview, administers nothing there)
"""

import argparse
import random
import unicodedata
from collections import Counter
from datetime import date, timedelta
from io import BytesIO

from django.conf import settings
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, models, transaction
from django.utils import timezone
from storages.backends.s3 import S3Storage
from storages.utils import clean_name

from admissions.models import Application
from ak.models import AkEntry, AkMonthlyCharge
from ak.services import apply_monthly_charge
from audit import trail
from audit.demo import seed as seed_audit_trail
from audit.models import AuditChange, AuditEntity, AuditEvent
from calendars.demo import seed as seed_calendars
from calendars.models import CalendarSubscription
from cms.demo import history as cms_history

# CmsEvent, never Event: the internal events app has one of the same name, and both are seeded
# here. See events.models on the three-way collision.
from cms.models import Event as CmsEvent
from cms.models import NewsItem, Page, PageVersion, PylonEvent
from core.demo import seed as seed_mail
from core.models import Cleaning, OutgoingMail, Room, WorkerJobLog, Workgroup
from core.worker_jobs_demo import seed as seed_worker_jobs
from core.worker_jobs_demo import wipe as wipe_worker_job_results
from den_hurtige.demo import seed as seed_den_hurtige
from den_hurtige.models import QuickComment, QuickPost, QuickReaction
from events.demo import seed as seed_events
from events.models import Event, EventInvite, Rsvp
from gahkflix.demo import seed as seed_gahkflix
from gahkflix.models import ChangeRequest as GahkflixRequest
from gahkflix.models import Series as GahkflixSeries
from gahkflix.models import Tag as GahkflixTag
from gahkflix.models import Video as GahkflixVideo
from gahkflix.storage import get_video_storage
from kitchen.demo import seed as seed_kitchen
from kitchen.models import KitchenAssignment, KitchenMonthlyState, KitchenPointEntry, KitchenShift
from notifications.demo import seed as seed_notifications
from notifications.models import Notification, NotificationPreference, NotificationSettings
from oelkaelder.models import (
    Deposit,
    Product,
    PurchaseShare,
    Shopper,
    Transaction,
    TransactionItem,
)
from opslagstavle.demo import seed as seed_opslagstavle
from opslagstavle.demo import seed_embeds as seed_opslagstavle_embeds
from opslagstavle.models import Notice, NoticeComment, NoticeReaction
from photo_album.demo import seed as seed_photo_album
from photo_album.management.commands.delete_photo_album import _keys_under
from photo_album.models import Album, Media
from photo_album.storage import get_photo_album_storage
from regnskab.models import AlumneregningSend, EconomicLedgerEntry
from reparationer.demo import seed as seed_reparationer
from reparationer.models import RepairComment, RepairImage, RepairTask
from residents.models import (
    WORKGROUP_ROLE,
    Residency,
    Resident,
    Role,
    RoleAssignment,
)
from rooms.models import (
    KvotientApplication,
    KvotientPriority,
    RoomCondition,
    RoomConditionScore,
    RoomCriterion,
    RoomOffer,
)
from stats.models import DailyVisitCount, PageViewDay

from .seed_rooms import build_rooms

DEMO_PASSWORD = "demo1234"  # noqa: S105 — public demo credential, not a secret
# For everyone but the documented logins. Django's default takes about a second per hash, which was a
# minute of every seed. Such a resident can still log in; Django then stores a full-strength hash.
QUICK_HASH_ITERATIONS = 10

# Where the photo album and GAHKFlix keep their files: prefixes of their own, every file in them owned
# by a row the wipe deletes. Deleting those rows removes no file (a service does that, not the model),
# so without clearing these each reseed left the previous run's photos and films in the bucket. They
# are emptied whole, which is right because a dev bucket serves this one database and nothing else.
WIPED_STORAGE_PREFIXES = (
    (get_photo_album_storage, ("photo-album", "photo-album-imports", "photo-album-zips")),
    (get_video_storage, ("gahkflix",)),
)
# The most keys one S3 DeleteObjects request takes.
DELETE_BATCH = 1000
SEED = 1908  # the year GAHK was founded — any fixed value works, we just want reproducibility

# Non-privileged chore groups (no site role) mixed in with the privileged ones from WORKGROUP_ROLE.
EXTRA_WORKGROUPS = ["Haven", "Vinklubben", "Festudvalget", "Bladet", "IT / Netværk"]
CLEANING_GROUPS = ["Køkken", "Bad 1. sal", "Bad 2. sal", "Trappe", "Kælder", "Fællesrum"]
# (code, name, options, description) — real rows from intern_room_criteria covering all three scale
# shapes, so the værelsestjek score explainer is visible in dev. See RoomCriterion.score_values.
ROOM_CRITERIA = [
    (
        "walls",
        "Vægge",
        5,
        (
            "Maling.\n1: Nymalet/pæn stand,\n2: Få pletter eller misfarvninger,\n"
            "3: Større pletter og misfarvninger,\n4: Revner,\n5: Huller el. svamp"
        ),
    ),
    (
        "floor",
        "Gulve",
        5,
        (
            "Lakering og slibning.\n1: God/pæn stand,\n2: Få ridser og pletter,\n"
            "3: Større ridser og pletter,\n4: Mellem de to,\n5: Huller i gulvet eller skibslak"
        ),
    ),
    (
        "windows",
        "Vinduer",
        3,
        "0: Virker/fin stand,\n1: Tætningslister eller hasper mangler,\n2: Virker ikke",
    ),
    ("curtains", "Gardiner", 2, "0: Er der\n1: Mangler"),
]

# Deletion order: children before parents so PROTECT FKs don't block the wipe.
WIPE_ORDER: list[type[models.Model]] = [
    Rsvp,
    EventInvite,
    CalendarSubscription,
    Event,
    NoticeReaction,
    NoticeComment,
    Notice,
    PurchaseShare,
    TransactionItem,
    Transaction,
    Deposit,
    Shopper,
    Product,
    RoomConditionScore,
    RoomCondition,
    RoomCriterion,
    KvotientPriority,
    KvotientApplication,
    RoomOffer,
    AkEntry,
    KitchenPointEntry,
    KitchenAssignment,
    KitchenShift,
    KitchenMonthlyState,
    Application,
    RoleAssignment,
    Residency,
    PageVersion,
    Page,
    NewsItem,
    CmsEvent,
    PylonEvent,
    DailyVisitCount,
    PageViewDay,
    QuickReaction,
    QuickComment,
    QuickPost,
    # Every job, like Celery's result rows (core.demo.wipe): jobs naming wiped media and films.
    WorkerJobLog,
    Media,
    Album,
    Notification,
    NotificationPreference,
    NotificationSettings,
    # Before Resident, though a deleted Resident would cascade to them anyway: RepairImage's files go
    # with its post_delete signal either way, and listing them keeps the wipe readable.
    RepairImage,
    RepairComment,
    RepairTask,
    # Before Resident: uploaders, series creators and requesters are all PROTECTed.
    GahkflixRequest,
    GahkflixVideo,
    GahkflixSeries,
    GahkflixTag,
    # Also before Resident: both PROTECT their resident — audit records (the local immutable mirror
    # of e-conomic postings, and what was actually billed) should never silently vanish because a
    # Resident row was deleted.
    EconomicLedgerEntry,
    AlumneregningSend,
    # The demo outbox (core.demo). After AlumneregningSend, whose mail it would otherwise only null.
    OutgoingMail,
    Resident,
    Room,
    Workgroup,
    Cleaning,
]


def _ascii_slug(text: str) -> str:
    """Fold Danish letters to ASCII for email local-parts (Bjørn -> bjorn)."""
    swaps = {"æ": "ae", "ø": "oe", "å": "aa", "Æ": "ae", "Ø": "oe", "Å": "aa"}
    text = "".join(swaps.get(c, c) for c in text)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return "".join(c for c in text.lower() if c.isalnum())


def _quick_hash() -> str:
    hasher = PBKDF2PasswordHasher()
    return hasher.encode(DEMO_PASSWORD, hasher.salt(), iterations=QUICK_HASH_ITERATIONS)


class Command(BaseCommand):
    help = "Seed the DB with realistic fake data for dev/demo (deterministic, idempotent)."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--fresh", action="store_true", help="Delete existing demo data first.")
        parser.add_argument("--residents", type=int, default=61, help="How many residents to create.")
        parser.add_argument("--force", action="store_true", help="Allow running when DEBUG is off.")

    def handle(self, *args, **opts) -> None:  # noqa: ANN002, ANN003
        if not settings.DEBUG and not opts["force"]:
            raise CommandError("Refusing to seed with DEBUG=off. Pass --force if you really mean it.")

        try:
            from faker import Faker
        except ImportError as exc:  # dev-only dependency
            raise CommandError("Faker is not installed. Run `uv sync` (it is a dev dependency).") from exc

        self.fake = Faker("da_DK")
        Faker.seed(SEED)
        self.rng = random.Random(SEED)  # noqa: S311 — demo data only, not security-sensitive
        self.now = timezone.now()
        today = timezone.localdate()
        self.year, self.month = today.year, today.month
        self.stale_files: list[tuple[Storage, list[str]]] = []

        with transaction.atomic():
            # Loading demo data is nobody's action: not one audit event per row.
            with trail.unaudited():
                residents = self._seed_data(opts)
            # Then, on purpose and audited, the weeks of history before today, for the audit page.
            seed_audit_trail(residents, self.now, self.rng, cms_history)

        # Only once the new data is in: a seed that fails leaves the old rows, so their files stay.
        self._remove_stale_files()
        self._report(residents)

    def _seed_data(self, opts: dict) -> list[Resident]:
        if opts["fresh"]:
            self._wipe()
        rooms = self._seed_rooms()
        workgroups, cleanings = self._seed_lookups(opts["residents"])
        residents = self._seed_residents(opts["residents"])
        # Returns the list plus the newcomer who took over the leaver's room, so the new resident
        # takes part in the seeding below like everyone else (roles, AK, ølkælder, posts, ...).
        residents = self._seed_residencies(residents, rooms, workgroups, cleanings)
        self._seed_roles(residents)
        self._seed_profile_pictures(residents)
        self._seed_ak(residents)
        # Its own generator: the kitchen's demo draws a great many numbers, and sharing self.rng
        # would reshuffle every feature seeded after it whenever it changed.
        seed_kitchen(residents, self.now, random.Random(SEED))  # noqa: S311 — demo data only
        self._seed_oelkaelder(residents)
        self._seed_admissions(residents)
        self._seed_cms()
        self._seed_room_conditions(rooms, residents)
        self._seed_kvotient(residents, rooms)
        self._seed_stats()
        seed_opslagstavle(residents, self.now, self.rng)
        seed_events(residents, self.now, self.rng)
        seed_calendars(residents, self.now, self.rng)
        seed_photo_album(residents, self.now, self.rng)
        seed_gahkflix(residents, self.now, self.rng)
        # After both: these posts embed an album and a film seeded just above.
        seed_opslagstavle_embeds(residents, self.now)
        seed_den_hurtige(residents, self.now, self.rng)
        seed_reparationer(residents, self.now, self.rng)
        # Last: its rows link to the events, opslag and Den Hurtige posts seeded above.
        seed_notifications(residents, self.now, self.rng)
        # After the ølkælder and admissions: its mails are theirs (core.demo).
        seed_mail(residents, self.now, self.rng)
        # After the photo album and GAHKFlix: its jobs name their photos, albums and films.
        seed_worker_jobs(residents, self.now, self.rng)
        return residents

    # ---------------------------------------------------------------- wipe
    def _wipe(self) -> None:
        # Listed before the seed stores its own files under the same prefixes, removed after it.
        self.stale_files = [
            (storage, keys)
            for get_storage, prefixes in WIPED_STORAGE_PREFIXES
            for storage in [get_storage()]
            for prefix in prefixes
            if (keys := _keys_under(storage, prefix))
        ]
        for model in WIPE_ORDER:
            if model is Album:
                # A sub-album PROTECTs its parent, so the tree is cleared from the leaves up.
                for depth in sorted(set(Album.objects.values_list("depth", flat=True)), reverse=True):
                    Album.objects.filter(depth=depth).delete()
                continue
            model._default_manager.all().delete()
        wipe_worker_job_results()
        # The trail is append-only: its rows refuse DELETE, in the models and in the database. A demo
        # database starts its history again, so its tables are emptied the one way they allow, by
        # their owner (the same TRUNCATE the test suite's flush uses). Postgres refuses to truncate a
        # table with foreign-key checks still pending in this transaction (a second seed in one test),
        # so those run first.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute(
                f"TRUNCATE {', '.join(m._meta.db_table for m in (AuditChange, AuditEntity, AuditEvent))}"
            )
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        self.stdout.write("  wiped existing demo data")

    def _remove_stale_files(self) -> None:
        failed = 0
        for storage, keys in self.stale_files:
            try:
                if isinstance(storage, S3Storage):
                    # In batches: a request per file would add seconds to every seed.
                    for start in range(0, len(keys), DELETE_BATCH):
                        batch = keys[start : start + DELETE_BATCH]
                        objects = [{"Key": storage._normalize_name(clean_name(key))} for key in batch]
                        response = storage.bucket.delete_objects(Delete={"Objects": objects, "Quiet": True})
                        failed += len(response.get("Errors", []))
                else:
                    for key in keys:
                        storage.delete(key)
            except Exception:  # the seed itself is done; stray files are not worth failing it
                failed += len(keys)
        if failed:
            self.stdout.write(f"  could not remove {failed} of the previous seed's files (see audit_media)")

    # ------------------------------------------------------------- lookups
    def _seed_rooms(self) -> list[Room]:
        for r in build_rooms():
            Room.objects.update_or_create(legacy_index=r["legacy_index"], defaults=r)
        return list(Room.objects.all())

    def _seed_lookups(self, total_residents: int) -> tuple[list[Workgroup], list[Cleaning]]:
        # Henter og sorterer ALLE grupper (både faste og ekstra) for at sikre determinisme
        all_names = sorted(list(WORKGROUP_ROLE.keys()) + EXTRA_WORKGROUPS)

        # Matematisk fordeling så summen af 'size' bliver eksakt lig 'total_residents' (61)
        base_size = total_residents // len(all_names)
        remainder = total_residents % len(all_names)

        workgroups = []
        for i, name in enumerate(all_names):
            target_size = base_size + (1 if i < remainder else 0)

            wg, _ = Workgroup.objects.get_or_create(name=name)
            if wg.size != target_size:
                wg.size = target_size
                wg.save(update_fields=["size"])
            workgroups.append(wg)

        cleanings = [Cleaning.objects.get_or_create(name=n)[0] for n in CLEANING_GROUPS]
        return workgroups, cleanings

    # ----------------------------------------------------------- residents
    def _seed_residents(self, count: int) -> list[Resident]:
        residents = []
        seen_emails = set()

        # Fixed, documented accounts first so devs always have known logins.
        fixtures: list[tuple[str, str, str, dict[str, object]]] = [
            ("admin@gahk.dk", "Admin", "Istrator", {"is_superuser": True, "is_staff": True}),
            ("formand@gahk.dk", "Frederik", "Formand", {}),
            ("ak@gahk.dk", "Astrid", "Krydsen", {}),
            ("oel@gahk.dk", "Ole", "Ølmand", {}),
            ("regnskab@gahk.dk", "Regina", "Regnskab", {}),
            ("beboer@gahk.dk", "Bente", "Beboer", {}),
            # After the others, so the residents the other demos pick by position stay the same.
            ("koekken@gahk.dk", "Karen", "Køkken", {}),
            ("inspektion@gahk.dk", "Ivan", "Inspektør", {}),
        ]
        for email, first, last, extra in fixtures:
            r = self._make_resident(email, first, last, **extra)
            r.set_password(DEMO_PASSWORD)  # hashed as any real account's: these are the ones logged in to
            r.save(update_fields=["password"])
            residents.append(r)
            seen_emails.add(email)

        for _ in range(max(0, count - len(fixtures))):
            first = self.fake.first_name()
            last = self.fake.last_name()
            base = f"{_ascii_slug(first)}.{_ascii_slug(last)}"
            email = f"{base}@gahk.dk"
            n = 1
            while email in seen_emails:
                n += 1
                email = f"{base}{n}@gahk.dk"
            seen_emails.add(email)
            residents.append(self._make_resident(email, first, last))

        # An e-conomic kontonr. for every alumne, numbered from 4201 like GAHK's real alumne accounts,
        # except two of them, so the regnskab page's "Mangler e-conomic kontonr." list has someone on
        # it to try setting one for.
        without_number = residents[-3:-1] if len(residents) > len(fixtures) + 2 else []
        for i, r in enumerate(residents):
            r.economic_account_number = None if r in without_number else 4201 + i
        Resident.objects.bulk_update(residents, ["economic_account_number"])

        # Lineage: give most residents a sponsor (fylgje) picked from someone created earlier.
        for i, r in enumerate(residents):
            if i > 4 and self.rng.random() < 0.8:
                r.sponsor = residents[self.rng.randint(0, i - 1)]
                r.save(update_fields=["sponsor"])
        return residents

    def _make_resident(self, email: str, first: str, last: str, **extra) -> Resident:  # noqa: ANN003
        r = Resident(
            email=email,
            first_name=first,
            last_name=last,
            phone=self.fake.phone_number(),
            birthday=self.fake.date_between(start_date="-30y", end_date="-19y"),
            move_in_date=self.fake.date_between(start_date="-6y", end_date="-3m"),
            study=self.rng.choice(
                [
                    "Medicin, KU",
                    "Statskundskab, KU",
                    "Software, DTU",
                    "Jura, KU",
                    "Fysik, KU",
                    "Arkitektur, KADK",
                    "Økonomi, CBS",
                    "Matematik, DTU",
                ]
            ),
            **extra,
        )
        r.password = _quick_hash()
        r.save()
        return r

    # --------------------------------------------------------- residencies
    def _iter_recent_months(self, n: int = 3) -> list[tuple[int, int]]:
        """The current month and the n-1 months before it, as (year, month) tuples (oldest first)."""
        y, m = self.year, self.month
        months = []
        for _ in range(n):
            months.append((y, m))
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        return list(reversed(months))

    def _seed_residencies(
        self,
        residents: list[Resident],
        rooms: list[Room],
        workgroups: list[Workgroup],
        cleanings: list[Cleaning],
    ) -> list[Resident]:
        """Fill the three recent months, leaving one leaver plus the newcomer who replaces them."""
        fixed_groups = {
            "ak@gahk.dk": "AK-gruppen",
            "oel@gahk.dk": "Ølkælderen",
            "regnskab@gahk.dk": "Regnskabsgruppen",
            "koekken@gahk.dk": "Køkkengruppen",
            "inspektion@gahk.dk": "Inspektionen",
        }
        workgroups_by_name = {workgroup.name: workgroup for workgroup in workgroups}

        for y, m in self._iter_recent_months(3):
            wg_counts = {wg.name: 0 for wg in workgroups}

            chosen_rooms = self.rng.sample(rooms, k=min(len(residents), len(rooms)))
            for resident, room in zip(residents, chosen_rooms, strict=False):
                target_wg_name = fixed_groups.get(resident.email)
                wg = None

                # 1. Prøv faste roller først
                if target_wg_name and target_wg_name in workgroups_by_name:
                    preferred_wg = workgroups_by_name[target_wg_name]
                    if preferred_wg.size == 0 or wg_counts[preferred_wg.name] < preferred_wg.size:
                        wg = preferred_wg

                # 2. Fyld op i grupper, der mangler folk
                if not wg:
                    strict_wgs = [w for w in workgroups if w.size > 0 and wg_counts[w.name] < w.size]
                    if strict_wgs:
                        wg = self.rng.choice(strict_wgs)
                    else:
                        available_wgs = [w for w in workgroups if w.size == 0 or wg_counts[w.name] < w.size]
                        wg = self.rng.choice(available_wgs or workgroups)

                wg_counts[wg.name] += 1

                Residency.objects.update_or_create(
                    resident=resident,
                    year=y,
                    month=m,
                    defaults={
                        "room": room,
                        "workgroup": wg,
                        "cleaning": self.rng.choice(cleanings),
                    },
                )

        if residents:
            leaver = residents[-1]
            Residency.objects.filter(resident=leaver, year=self.year, month=self.month).delete()
            leaver.move_out_date = date(self.year, self.month, 1)  # moved out on the 1st of this month
            leaver.save(update_fields=["move_out_date"])
            self._seed_successor(residents, rooms, workgroups, cleanings, len(residents))
        return residents

    def _seed_successor(
        self,
        residents: list[Resident],
        rooms: list[Room],
        workgroups: list[Workgroup],
        cleanings: list[Cleaning],
        account_number: int,
    ) -> Resident:
        """Add a new resident this month and put them in the free room and the short embedsgruppe.

        The leaver's old room is not reused: every month gets its own random room assignment, so the
        room the leaver had last month is usually someone else's now. What has to hold is the month
        being seeded — one resident per room, and every fixed-size embedsgruppe exactly full — which is
        what the indstilling "Erstatter" flow does when a resident leaves and another arrives.
        """
        taken_emails = set(Resident.objects.values_list("email", flat=True))
        first, last = self.fake.first_name(), self.fake.last_name()
        base = f"{_ascii_slug(first)}.{_ascii_slug(last)}"
        email = f"{base}@gahk.dk"
        n = 1
        while email in taken_emails:  # same suffixing rule as _seed_residents
            n += 1
            email = f"{base}{n}@gahk.dk"

        newcomer = Resident(
            email=email,
            first_name=first,
            last_name=last,
            phone=self.fake.phone_number(),
            birthday=self.fake.date_between(start_date="-30y", end_date="-19y"),
            move_in_date=date(self.year, self.month, 1),  # arrived the day the leaver left
            study=self.rng.choice([r.study for r in residents if r.study] or [""]),
            economic_account_number=4201 + account_number,
        )
        newcomer.password = _quick_hash()
        newcomer.save()

        this_month = Residency.objects.filter(year=self.year, month=self.month)
        occupied = set(this_month.values_list("room_id", flat=True))
        free_rooms = [r for r in rooms if r.id not in occupied]
        if not free_rooms:  # every room already taken, so there is nowhere to put anyone
            return newcomer
        counts = Counter(this_month.values_list("workgroup_id", flat=True))
        short = [w for w in workgroups if w.size > 0 and counts.get(w.id, 0) < w.size]
        workgroup = self.rng.choice(short) if short else self.rng.choice(workgroups)
        Residency.objects.update_or_create(
            resident=newcomer,
            year=self.year,
            month=self.month,
            defaults={
                "room": self.rng.choice(free_rooms),
                "workgroup": workgroup,
                "cleaning": self.rng.choice(cleanings),
            },
        )
        return newcomer

    # --------------------------------------------------------------- roles
    def _seed_roles(self, residents: list[Resident]) -> None:
        by_email = {r.email: r for r in residents}
        # Documented accounts get specific roles.
        fixed = {
            "formand@gahk.dk": [Role.ADMINISTRATOR],
            "ak@gahk.dk": [Role.AK],
            "oel@gahk.dk": [Role.OELKAELDER],
            "regnskab@gahk.dk": [Role.REGNSKAB],
            "koekken@gahk.dk": [Role.KOKKENGRUPPE],
            "inspektion@gahk.dk": [Role.INSPEKTION],
        }
        assigned = set()
        for email, roles in fixed.items():
            for role in roles:
                RoleAssignment.objects.get_or_create(
                    resident=by_email[email], role=role, year=self.year, month=self.month
                )
                assigned.add(by_email[email].pk)

        # Sprinkle the remaining privileged roles across other residents for the current month.
        pool = [r for r in residents if r.email not in fixed and not r.email.startswith(("admin", "beboer"))]
        for role in [
            Role.INDSTILLING,
            Role.INSPEKTION,
            Role.KOKKENGRUPPE,
            Role.AK,
            Role.OELKAELDER,
            Role.REGNSKAB,
        ]:
            for r in self.rng.sample(pool, k=min(3, len(pool))):
                RoleAssignment.objects.get_or_create(resident=r, role=role, year=self.year, month=self.month)
                assigned.add(r.pk)

        Resident.objects.filter(pk__in=assigned).update(is_staff=True)

    def _seed_profile_pictures(self, residents: list[Resident]) -> None:
        for index, resident in enumerate(residents[:8]):
            if resident.profile_picture:
                continue
            resident.profile_picture.save(
                f"{_ascii_slug(resident.full_name)}.jpg",
                ContentFile(self._profile_image(resident.full_name, index)),
                save=True,
            )

    def _profile_image(self, name: str, index: int) -> bytes:
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            return name.encode()
        image = Image.new("RGB", (480, 480), ["#315b8d", "#1f6c64", "#8a4e70", "#517544"][index % 4])
        ImageDraw.Draw(image).text((36, 36), name, fill="white")
        output = BytesIO()
        image.save(output, format="JPEG", quality=82)
        return output.getvalue()

    # ------------------------------------------------------------------ AK
    def _seed_ak(self, residents: list[Resident]) -> None:
        entries = []
        for r in residents:
            entries.append(
                AkEntry(
                    resident=r,
                    delta=self.rng.randint(-4, 8),
                    kind=AkEntry.Kind.OPENING,
                    reason="Startsaldo (demo)",
                    created_at=self.now - timedelta(days=120),
                )
            )
            # Some labour history so balances vary.
            for months_ago in (2, 1):
                if self.rng.random() < 0.6:
                    entries.append(
                        AkEntry(
                            resident=r,
                            delta=self.rng.randint(1, 4),
                            kind=AkEntry.Kind.LABOUR,
                            reason="Udført arbejde",
                            created_at=self.now - timedelta(days=30 * months_ago - 5),
                        )
                    )
        AkEntry.objects.bulk_create(entries)

        # The 12-month schedule rows are created by the migration; make sure they exist (belt-and-braces
        # for a --fresh run) then apply the monthly deduction through the real service for the recent
        # months that are over (the current one is charged on the 1st of the next), so demo MONTHLY
        # entries respect alumneliste membership.
        for month in range(1, 13):
            AkMonthlyCharge.objects.get_or_create(month=month, defaults={"active": True, "krydser": 2})
        for y, m in self._iter_recent_months(3)[:-1]:
            apply_monthly_charge(y, m)

    # ----------------------------------------------------------- ølkælder
    def _seed_oelkaelder(self, residents: list[Resident]) -> None:
        products = [
            Product.objects.create(name=n, price_ore=p, active=True, highlighted=h)
            for n, p, h in [
                ("Grøn Tuborg", 700, True),
                ("Carlsberg", 700, False),
                ("Sodavand", 500, False),
                ("Fadøl", 1000, True),
                ("Vand", 300, False),
                ("Snacks", 1200, False),
            ]
        ]
        # Roughly 2/3 of residents shop in the cellar.
        shoppers = [
            Shopper.objects.create(resident=r, active=True) for r in residents if self.rng.random() < 0.66
        ]
        for s in shoppers:
            for _ in range(self.rng.randint(1, 3)):
                Deposit.objects.create(
                    shopper=s,
                    amount_ore=self.rng.choice([5000, 10000, 20000]),
                    created_at=self.now - timedelta(days=self.rng.randint(1, 90)),
                )

        for _ in range(80):  # 80 fake purchases
            buyers = self.rng.sample(shoppers, k=self.rng.randint(1, min(4, len(shoppers))))
            txn = Transaction.objects.create(created_at=self.now - timedelta(days=self.rng.randint(0, 60)))
            total = 0
            for _ in range(self.rng.randint(1, 3)):
                prod = self.rng.choice(products)
                qty = self.rng.randint(1, 3)
                line = prod.price_ore * qty
                total += line
                TransactionItem.objects.create(transaction=txn, product=prod, quantity=qty, price_ore=line)
            # Largest-remainder split so shares sum exactly to the total (mirrors the real POS).
            base, extra = divmod(total, len(buyers))
            for i, b in enumerate(buyers):
                PurchaseShare.objects.create(
                    transaction=txn, shopper=b, share_ore=base + (1 if i < extra else 0)
                )

    # ------------------------------------------------------------ admissions
    def _seed_admissions(self, residents: list[Resident]) -> None:
        officers = [r for r in residents if r.is_staff]
        apps = []
        for _ in range(25):
            is_tour = self.rng.random() < 0.7
            submitted = self.now - timedelta(days=self.rng.randint(0, 200))
            received = self.rng.random() < 0.5
            apps.append(
                Application(
                    type=Application.Type.TOUR if is_tour else Application.Type.SUBLET,
                    full_name=self.fake.name(),
                    email=self.fake.ascii_email(),
                    gender=self.rng.choice([g.value for g in Application.Gender]),
                    age=str(self.rng.randint(19, 28)),
                    study_year=self.rng.choice(["1", "2", "3", ""]) if is_tour else "",
                    university=self.rng.choice(["KU", "DTU", "CBS", ""]) if is_tour else "",
                    field_of_study=self.fake.job() if is_tour else "",
                    occupation="" if is_tour else self.rng.choice(["Studerende", "I arbejde"]),
                    heard_about_us=self.rng.choice(["Ven", "Avis", "Hjemmeside", "Facebook"]),
                    motivation=self.fake.paragraph(nb_sentences=3),
                    submitted_at=submitted,
                    received_by=self.rng.choice(officers) if (received and officers) else None,
                    received_at=submitted + timedelta(days=2) if received else None,
                )
            )
        Application.objects.bulk_create(apps)

    # ------------------------------------------------------------------ cms
    def _seed_cms(self) -> None:
        # The front page is id 1 (cms.models.FRONT_PAGE_ID), the rest follow the seeded menu
        # (cms migration 0006), including sub-pages, so gahk.dk's section lists and the editor's
        # "not in the menu" warning both have something to show in dev.
        Page.put_front_page(
            slug="velkommen",
            header="Velkommen",
            body="<p>G. A. Hagemanns Kollegium blev grundlagt i 1908.</p>",
            menu_category=1,
        )
        pages = [
            ("kollegielivet", "Kollegielivet", "<p>Livet på kollegiet.</p>"),
            ("kollegielivet/historie", "Historie", "<p>Kollegiets historie siden 1908.</p>"),
            ("vision", "Vision", "<p>Kollegiets vision.</p>"),
            ("faciliteter", "Faciliteter", "<p>Kollegiets faciliteter.</p>"),
            ("faciliteter/kokken", "Køkkenet", "<p>Fælleskøkkenet på hver gang.</p>"),
            ("legater", "Legater", "<p>Legater til alumner.</p>"),
            ("kontakt", "Kontakt", "<p>Skriv til os.</p>"),
            (
                "optagelse",
                "Optagelse",
                (
                    '<p>Sådan søger du ind.</p><ul><li><a href="/optagelse/ansoeg">Anmod om rundvisning</a></li>'
                    '<li><a href="/optagelse/fremlej">Ansøg om fremleje</a></li></ul>'
                ),
            ),
            ("arkiv/gammel-side", "En side uden for menuen", "<p>Kun med et direkte link.</p>"),
        ]
        for slug, header, body in pages:
            Page.objects.update_or_create(
                slug=slug, defaults={"header": header, "body": body, "menu_category": 1}
            )
        for _ in range(6):
            NewsItem.objects.create(
                title=self.fake.sentence(nb_words=6),
                body=self.fake.paragraph(nb_sentences=4),
                published_at=self.now - timedelta(days=self.rng.randint(1, 300)),
            )
        today = timezone.localdate()
        for _ in range(8):
            CmsEvent.objects.create(
                title=self.rng.choice(
                    ["Fællesspisning", "Havedag", "Julefrokost", "Rusarrangement", "Generalforsamling"]
                ),
                description=self.fake.sentence(),
                starts_on=today + timedelta(days=self.rng.randint(1, 90)),
            )
        PylonEvent.objects.create(
            title="Arkiveret begivenhed", description="(migreret)", starts_on=today - timedelta(days=400)
        )

    # ------------------------------------------------------ room conditions
    def _seed_room_conditions(self, rooms: list[Room], residents: list[Resident]) -> None:
        # Four real criteria from intern_room_criteria, chosen to cover all three scale shapes
        # (5 -> 1..5, 3 -> 0..2, 2 -> 0..1) with their real Danish legends, so the score explainer and
        # the range validation are both visible in dev. The previous invented set used options=4 —
        # a shape no real criterion has — with no descriptions, which made the feature untestable.
        # update_or_create, not get_or_create: re-seeding without --wipe must refresh stale rows.
        criteria = [
            RoomCriterion.objects.update_or_create(
                code=code, defaults={"name": name, "options": options, "description": description}
            )[0]
            for code, name, options, description in ROOM_CRITERIA
        ]
        for room in self.rng.sample(rooms, k=min(15, len(rooms))):
            # A couple of superseded reports per room so the "vis tidligere rapport" dropdown has
            # something to show (the real ones come from backfill_room_history).
            for age, current in ((self.rng.randint(400, 700), False), (self.rng.randint(1, 300), True)):
                cond = RoomCondition.objects.create(
                    room=room,
                    resident=self.rng.choice(residents),
                    recorded_by_name=self.rng.choice(residents).full_name,
                    recorded_at=self.now - timedelta(days=age),
                    is_current=current,
                )
                for crit in criteria:
                    RoomConditionScore.objects.create(
                        condition=cond,
                        criterion=crit,
                        score=self.rng.choice(crit.score_values),  # always on-scale
                        comment=self.rng.choice(["", "Fin stand", "Slitage", "Skal males"]),
                    )

    # -------------------------------------------------------------- kvotient
    def _seed_kvotient(self, residents: list[Resident], rooms: list[Room]) -> None:
        month_no = 12 * self.year + self.month
        for room in self.rng.sample(rooms, k=min(6, len(rooms))):
            RoomOffer.objects.get_or_create(room=room, month=month_no)
        for r in self.rng.sample(residents, k=min(12, len(residents))):
            app = KvotientApplication.objects.create(
                resident=r,
                move_month=month_no + 2,
                move_in_month=month_no + 3,
                done_studying_month=month_no + self.rng.randint(6, 36),
                k=round(self.rng.uniform(0.5, 9.5), 2),
            )
            for prio, room in enumerate(self.rng.sample(rooms, k=3), start=1):
                KvotientPriority.objects.create(application=app, room=room, priority=prio)

    # ----------------------------------------------------------------- stats
    def _seed_stats(self) -> None:
        today = timezone.localdate()
        for i in range(60):
            DailyVisitCount.objects.update_or_create(
                date=today - timedelta(days=i), defaults={"count": self.rng.randint(5, 120)}
            )
        # gahk.dk's per-page totals for the last month, so "Mest besøgte sider" has rows.
        for i in range(30):
            for path in ("", "optagelse", "faciliteter", "kollegielivet", "begivenheder"):
                views = self.rng.randint(1, 80)
                PageViewDay.objects.update_or_create(
                    date=today - timedelta(days=i),
                    path=path,
                    defaults={"views": views, "visitors": self.rng.randint(1, views)},
                )

    # ---------------------------------------------------------------- report
    def _report(self, residents: list[Resident]) -> None:
        self.stdout.write(
            self.style.SUCCESS(
                f"\nSeeded demo data: {len(residents)} residents, "
                f"{Residency.objects.count()} residencies, {AkEntry.objects.count()} AK entries, "
                f"{Event.objects.count()} begivenheder, {Notification.objects.count()} notifikationer, "
                f"{KitchenShift.objects.count()} køkkenvagter, {KitchenPointEntry.objects.count()} køkkenposteringer, "
                f"{WorkerJobLog.objects.count()} worker jobs, "
                f"{Transaction.objects.count()} ølkælder purchases, {Application.objects.count()} applications, "
                f"{OutgoingMail.objects.count()} mails in the outbox, "
                f"{AuditEvent.objects.count()} audit events."
            )
        )
        self.stdout.write(f"\nDev logins (password: {DEMO_PASSWORD}):")
        for email, desc in [
            ("admin@gahk.dk", "superuser (all access)"),
            ("formand@gahk.dk", "administrator role"),
            ("ak@gahk.dk", "AK role"),
            ("oel@gahk.dk", "Ølkælder role"),
            ("regnskab@gahk.dk", "Regnskab role — /regnskab/, alumneregninger"),
            ("beboer@gahk.dk", "plain resident"),
            ("koekken@gahk.dk", "Køkkengruppen role"),
            ("inspektion@gahk.dk", "Inspektionen role"),
        ]:
            self.stdout.write(f"  {email:22} {desc}")
        self.stdout.write(
            "\nTo try alumneregninger locally: set an e-conomic kontonr. for the two residents the "
            "regnskab page lists as missing one (everyone else has 4201 and up). GAHK's real e-conomic "
            "credentials also need to be in your own .env "
            '(ECONOMIC_APP_SECRET_TOKEN/ECONOMIC_AGREEMENT_GRANT_TOKEN) — the DEBUG-default "demo" '
            "tokens hit e-conomic's own public demo company, which has none of GAHK's accounts. Without "
            "real credentials the residents just show up as failed, not a crash."
        )
