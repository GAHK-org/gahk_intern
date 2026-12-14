"""Who is told what, and how — the one place every feature notifies through.

Features decide the AUDIENCE (who could care: a channel's readers, an event's invitees, the person
whose post was answered) and the WORDING. This module decides everything after that, from the
resident's own settings:

  * whether they get an in-app row, a push, both or neither (NotificationPreference, per category);
  * whether the push vibrates (NotificationSettings plus the category's vibrate toggle);
  * how long it lives (the TTL, also handed to the push service so a stale push is dropped there).

KRITISK overrides every setting: the in-app row (where the category has one) and the push both go
out, vibrating. That is what the level is for, and the only reason an administrator would pick it.

ONE PUSH PAYLOAD PER FAN-OUT, NOT PER RECIPIENT. Every row of one `notify` call shares a `batch`
UUID, and the payload's open-link carries it: /notifikationer/aabn/<batch>/ marks the
*requesting* resident's row seen and redirects to its url. So a dorm-wide message is still one
payload (or two: one vibrating, one silent), not a hundred.

Delivery runs after commit on a background thread (core.push.send_many); rows are written inline,
so the dropdown is right the moment the request returns.
"""

import datetime
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from django.db import transaction
from django.db.models import F, Q, QuerySet, Value
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from access.api import KITCHEN, ROLE_CODES, STAGES, holding, may_open_many
from core import push
from core.clock import current_datetime
from core.models import PushSubscription
from residents.models import Account, Residency, active_period

from . import categories, live
from .categories import Importance
from .models import Notification, NotificationPreference, NotificationSettings

# The TTL of anything that does not bring its own. A Den Hurtige message brings its expiry.
DEFAULT_TTL = datetime.timedelta(days=7)


def _default_expiry(now: datetime.datetime) -> datetime.datetime:
    """`now` plus DEFAULT_TTL as elapsed time: exactly seven times 24 hours.

    `now` is local time (core.clock.current_datetime), and Python adds a timedelta to an aware
    datetime on the wall clock. Across a change to or from summer time "+7 days" would then be an
    hour more or less than seven days — longer than the TTL handed to the push service. In UTC there
    is no such change.
    """
    return now.astimezone(datetime.UTC) + DEFAULT_TTL


# How many actors a grouped row remembers. Only the first two are ever named; the rest are a count,
# so keeping every liker of a popular post would grow the row for nothing.
MAX_ACTORS = 50

Recipients = QuerySet[Account] | Iterable[int]


def is_site_path(url: str) -> bool:
    """A path on this site and nothing else. `url_has_allowed_host_and_scheme` with no hosts allowed
    is Django's own guard: it also refuses the forms browsers quietly turn into another host,
    such as a slash followed by a backslash, which a plain `startswith("/")` lets through."""
    return url.startswith("/") and url_has_allowed_host_and_scheme(url, allowed_hosts=None)


def everyone() -> QuerySet[Account]:
    """The whole kollegium, as an audience: anyone living here this month, anyone holding a role
    this month (administrators need not live here), superusers — and anyone with a push device.

    The last one is what the audience used to BE (everyone who had pressed a subscribe button), so
    nobody who was being notified before stops being notified because the residency list is a month
    behind. Features narrow this further with their rollout gate (access.allowed_residents).
    """
    year, month = active_period()
    living = Residency.objects.filter(year=year, month=month).values("resident_id")
    roles = holding(ROLE_CODES - STAGES - {KITCHEN}).values("pk")
    devices = PushSubscription.objects.values("user_id")
    # Not the kitchen staff: a push device would otherwise put them in every feature's audience.
    return (
        Account.objects.filter(is_active=True)
        .filter(Q(person__resident__in=living) | Q(pk__in=roles) | Q(pk__in=devices) | Q(is_superuser=True))
        .exclude(pk__in=kitchen().values("pk"))
    )


def kitchen() -> QuerySet[Account]:
    """The kitchen staff, whom everyone() leaves out. Added back by the audiences they can open:
    their Den Hurtige channel and the admin broadcast."""
    return holding({KITCHEN})


@dataclass(frozen=True)
class Decision:
    """How one resident gets one notification."""

    in_app: bool
    push: bool
    vibrate: bool


def _decisions(ids: list[int], category: categories.Category, importance: Importance) -> dict[int, Decision]:
    """Each recipient's Decision, from at most two queries however many recipients there are.
    Missing rows are the defaults — everything on — see models' module docstring."""
    prefs = {
        p.resident_id: p
        for p in NotificationPreference.objects.filter(resident_id__in=ids, category=category.key)
    }
    settings = {s.resident_id: s for s in NotificationSettings.objects.filter(resident_id__in=ids)}
    out: dict[int, Decision] = {}
    for rid in ids:
        if importance >= Importance.KRITISK:
            out[rid] = Decision(in_app=category.in_app, push=True, vibrate=True)
            continue
        pref = prefs.get(rid)
        setting = settings.get(rid)
        vibrate = (
            (pref is None or pref.vibrate)
            and (setting is None or setting.vibrate)
            and (setting is None or importance >= setting.vibrate_min_importance)
        )
        out[rid] = Decision(
            in_app=category.in_app and (pref is None or pref.in_app or not category.in_app_optional),
            push=pref is None or pref.push,
            vibrate=bool(vibrate),
        )
    return out


def _ids(recipients: Recipients) -> list[int]:
    if isinstance(recipients, QuerySet):
        return list(recipients.values_list("pk", flat=True).distinct())
    return list(dict.fromkeys(recipients))


def _with_devices(ids: Iterable[int]) -> set[int]:
    """The recipients a push could reach at all. Empty when push is not configured (dev), which
    makes push-only categories quietly produce nothing there rather than unreachable rows."""
    if not push.is_configured():
        return set()
    return set(PushSubscription.objects.filter(user_id__in=list(ids)).values_list("user_id", flat=True))


def open_url(batch: uuid.UUID) -> str:
    return reverse("notifications:open_batch", args=[batch])


def _deliveries(
    vibrating: list[int],
    silent: list[int],
    *,
    title: str,
    body: str,
    url: str,
    batch: uuid.UUID,
    tag: str,
    importance: Importance,
    ttl: int,
) -> list[push.Delivery]:
    out: list[push.Delivery] = []
    for ids, vibrate in ((vibrating, True), (silent, False)):
        if not ids:
            continue
        payload = push._payload(
            title, body, url, open_url=open_url(batch), tag=tag, vibrate=vibrate, importance=int(importance)
        )
        out.append((PushSubscription.objects.filter(user_id__in=ids), payload, ttl))
    return out


def notify(
    recipients: Recipients,
    *,
    category: str,
    title: str,
    url: str,
    body: str = "",
    importance: Importance | None = None,
    expires_at: datetime.datetime | None = None,
    exclude: int | None = None,
    background: bool = True,
) -> int:
    """Tell `recipients` about one thing. Returns how many residents were reached either way.

    `exclude` is the resident who caused it — nobody is notified about their own post. `background`
    is core.push.send_many's: a management command must pass False.
    """
    cat = categories.get(category)
    level = Importance(importance or cat.importance)
    now = current_datetime()
    expires_at = expires_at or _default_expiry(now)
    if expires_at <= now:
        return 0
    # Nobody is told about a page they cannot open: someone who once commented on a post in a
    # feature they have since lost (moving out) gets no replies from it.
    ids = may_open_many([rid for rid in _ids(recipients) if rid != exclude], url)
    if not ids:
        return 0

    decisions = _decisions(ids, cat, level)
    reachable = _with_devices(rid for rid, d in decisions.items() if d.push)
    batch = uuid.uuid4()
    rows: list[Notification] = []
    vibrating: list[int] = []
    silent: list[int] = []
    for rid in ids:
        decision = decisions[rid]
        pushed = decision.push and rid in reachable
        if not (decision.in_app or pushed):
            continue
        rows.append(
            Notification(
                recipient_id=rid,
                category=cat.key,
                importance=level,
                title=title[:200],
                body=body[:300],
                url=url,
                batch=batch,
                in_app=decision.in_app,
                pushed=pushed,
                created_at=now,
                updated_at=now,
                expires_at=expires_at,
            )
        )
        if pushed:
            (vibrating if decision.vibrate else silent).append(rid)
    Notification.objects.bulk_create(rows)
    live.inbox_changed(row.recipient_id for row in rows if row.in_app)

    push.send_many(
        _deliveries(
            vibrating,
            silent,
            title=title,
            body=body,
            url=url,
            batch=batch,
            tag="",
            importance=level,
            ttl=push.ttl_until(expires_at),
        ),
        background=background,
    )
    return len(rows)


def grouped_title(actors: list[dict[str, object]], verb: str) -> str:
    """ "Anders svarede", "Anders og Bente svarede", "3 personer svarede". Newest actor first."""
    names = [str(a["name"]) for a in actors]
    if len(names) == 1:
        return f"{names[0]} {verb}"
    if len(names) == 2:
        return f"{names[0]} og {names[1]} {verb}"
    return f"{len(names)} personer {verb}"


def notify_grouped(
    recipient_id: int,
    *,
    category: str,
    group_key: str,
    actor: Account,
    verb: str,
    url: str,
    body: str = "",
    importance: Importance | None = None,
    expires_at: datetime.datetime | None = None,
    background: bool = True,
) -> Notification | None:
    """Tell ONE resident, folding into their existing row for `group_key` if there is one.

    "Anders reagerede på din besked", then "Anders og Bente reagerede på din besked", then
    "3 personer reagerede på din besked" — one row, rewritten, unseen again and moved to the top.
    The push carries `group_key` as its tag, so on the device the new banner replaces the old one
    instead of stacking under it.

    A row whose TTL has run out is revived rather than duplicated (the unique constraint holds over
    expired rows too) — and starts its actor list over: last week's likers are not news.
    """
    if actor.pk == recipient_id:
        return None
    cat = categories.get(category)
    level = Importance(importance or cat.importance)
    now = current_datetime()
    expires_at = expires_at or _default_expiry(now)
    if expires_at <= now:
        return None

    if not may_open_many([recipient_id], url):
        return None
    decision = _decisions([recipient_id], cat, level)[recipient_id]
    pushed = decision.push and recipient_id in _with_devices([recipient_id])
    if not (decision.in_app or pushed):
        return None

    me = {"id": actor.pk, "name": actor.full_name}
    with transaction.atomic():
        row, created = Notification.objects.select_for_update().get_or_create(
            recipient_id=recipient_id,
            group_key=group_key,
            defaults={
                "category": cat.key,
                "importance": level,
                "title": "",
                "url": url,
                "expires_at": expires_at,
                "created_at": now,
                "actors": [],
            },
        )
        revived = not created and row.expires_at <= now
        if revived:
            row.created_at = now
        previous = [] if created or revived else list(row.actors)
        actors = [me, *(a for a in previous if a.get("id") != actor.pk)][:MAX_ACTORS]
        row.actors = actors
        row.category = cat.key
        row.importance = level
        row.title = grouped_title(actors, verb)[:200]
        row.body = body[:300]
        row.url = url
        if pushed:
            # The banner on the device carries the batch; keep it valid until a new push replaces it.
            row.batch = uuid.uuid4()
        row.in_app = decision.in_app
        row.pushed = row.pushed or pushed
        row.updated_at = now
        row.expires_at = expires_at
        row.seen_at = None
        # News again, so back out of the "Færdige" tab and into the dropdown.
        row.done_at = None
        row.save()
    if decision.in_app:
        live.inbox_changed([recipient_id])

    if pushed:
        push.send_many(
            _deliveries(
                [recipient_id] if decision.vibrate else [],
                [] if decision.vibrate else [recipient_id],
                title=row.title,
                body=row.body,
                url=url,
                batch=row.batch,
                tag=group_key,
                importance=level,
                ttl=push.ttl_until(row.expires_at),
            ),
            background=background,
        )
    return row


# What a collected row is rendered from: its items, newest first → (title, body, url).
Render = Callable[[list[dict[str, Any]]], tuple[str, str, str]]


def notify_collected(
    recipients: Recipients,
    *,
    category: str,
    group_key: str,
    item: dict[str, Any],
    render: Render,
    importance: Importance | None = None,
    exclude: int | None = None,
    background: bool = True,
) -> int:
    """Tell `recipients` about one more ITEM of a group — "Ny på GAHKFlix: A og B" — folding it into
    each recipient's row for `group_key`. notify_grouped's fan-out sibling: there the row gathers who
    did something, here it gathers the things themselves (`item`, a dict with at least an "id", kept
    in `actors`), and the feature renders the row from them. Returns how many residents were told.

    Each recipient's row holds only what THEY were told: the uploader excluded from one item may hold
    the others, and someone who joined the audience midway starts with the item at hand. An item a
    recipient's row already holds is skipped for them — no second push, no rewrite — so announcing
    the same item twice (a retried job) changes nothing. An expired row is revived and starts over.
    """
    cat = categories.get(category)
    level = Importance(importance or cat.importance)
    now = current_datetime()
    expires_at = _default_expiry(now)
    # As in notify(): nobody is told about a page they cannot open, here the item's own page.
    ids = may_open_many([rid for rid in _ids(recipients) if rid != exclude], render([item])[2])
    if not ids:
        return 0

    decisions = _decisions(ids, cat, level)
    reachable = _with_devices(rid for rid, d in decisions.items() if d.push)
    told: list[Notification] = []
    # One push payload per distinct rendering: recipients holding the same items share it.
    pushes: dict[tuple[str, str, str, bool], list[Notification]] = {}
    with transaction.atomic():
        existing = {
            row.recipient_id: row
            for row in Notification.objects.select_for_update().filter(
                group_key=group_key, recipient_id__in=ids
            )
        }
        new_rows: list[Notification] = []
        for rid in ids:
            decision = decisions[rid]
            pushed = decision.push and rid in reachable
            if not (decision.in_app or pushed):
                continue
            row = existing.get(rid)
            live_row = row is not None and row.expires_at > now
            previous = list(row.actors) if row is not None and live_row else []
            if any(a.get("id") == item["id"] for a in previous):
                continue
            items = [item, *previous][:MAX_ACTORS]
            title, body, url = render(items)
            if row is None:
                row = Notification(recipient_id=rid, group_key=group_key, created_at=now)
                new_rows.append(row)
            elif not live_row:
                row.created_at = now
            row.actors = items
            row.category = cat.key
            row.importance = level
            row.title = title[:200]
            row.body = body[:300]
            row.url = url
            row.in_app = decision.in_app
            row.pushed = row.pushed or pushed
            row.updated_at = now
            row.expires_at = expires_at
            # News again: unseen, and back out of the "Færdige" tab.
            row.seen_at = None
            row.done_at = None
            told.append(row)
            if pushed:
                pushes.setdefault((row.title, row.body, url, decision.vibrate), []).append(row)
        for (_title, _body, _url, _vibrate), rows in pushes.items():
            batch = uuid.uuid4()
            for row in rows:
                row.batch = batch
        updated = [row for row in told if row.pk is not None]
        if updated:
            Notification.objects.bulk_update(
                updated,
                [
                    "actors", "category", "importance", "title", "body", "url", "in_app", "pushed",
                    "created_at", "updated_at", "expires_at", "seen_at", "done_at", "batch",
                ],
            )  # fmt: skip
        # A concurrent fan-out for the same group may have created a row first; that one stands.
        Notification.objects.bulk_create(new_rows, ignore_conflicts=True)
    live.inbox_changed(row.recipient_id for row in told if row.in_app)

    deliveries: list[push.Delivery] = []
    for (title, body, url, vibrate), rows in pushes.items():
        rids = [row.recipient_id for row in rows]
        deliveries += _deliveries(
            rids if vibrate else [],
            [] if vibrate else rids,
            title=title,
            body=body,
            url=url,
            batch=rows[0].batch,
            tag=group_key,
            importance=level,
            ttl=push.ttl_until(expires_at),
        )
    push.send_many(deliveries, background=background)
    return len(told)


def withdraw_collected(*, category: str, group_prefix: str, item_id: object, render: Render) -> int:
    """Take one item back out of every collected row holding it (notify_collected): a row left
    with others is rendered again from them, quietly — no push, its seen state kept — and a row
    left empty is deleted. Returns how many rows changed. A push already shown cannot be taken back."""
    rows = [
        row
        for row in Notification.objects.filter(category=category, group_key__startswith=group_prefix)
        if any(a.get("id") == item_id for a in row.actors)
    ]
    emptied: list[int] = []
    kept: list[Notification] = []
    for row in rows:
        items = [a for a in row.actors if a.get("id") != item_id]
        if not items:
            emptied.append(row.pk)
            continue
        title, body, url = render(items)
        row.actors, row.title, row.body, row.url = items, title[:200], body[:300], url
        kept.append(row)
    with transaction.atomic():
        Notification.objects.filter(pk__in=emptied).delete()
        Notification.objects.bulk_update(kept, ["actors", "title", "body", "url"])
    live.inbox_changed(row.recipient_id for row in rows if row.in_app)
    return len(rows)


def mark_seen(rows: QuerySet[Notification]) -> int:
    unseen = rows.filter(seen_at__isnull=True)
    # Whose badges this clears, read before the UPDATE makes them indistinguishable from the rest.
    recipients = list(unseen.values_list("recipient_id", flat=True).distinct())
    marked = unseen.update(seen_at=current_datetime())
    if marked:
        live.inbox_changed(recipients)
    return marked


def mark_done(rows: QuerySet[Notification]) -> int:
    """Done is also seen: a row marked done without having been read gets both stamps, and one read
    earlier keeps its own "seen at"."""
    pending = rows.filter(done_at__isnull=True)
    recipients = list(pending.values_list("recipient_id", flat=True).distinct())
    now = current_datetime()
    marked = pending.update(done_at=now, seen_at=Coalesce(F("seen_at"), Value(now)))
    if marked:
        live.inbox_changed(recipients)
    return marked


def mark_not_done(rows: QuerySet[Notification]) -> int:
    """Back from the "Færdige" tab. It stays seen, so only a Kritisk one returns to the dropdown."""
    done = rows.filter(done_at__isnull=False)
    recipients = list(done.values_list("recipient_id", flat=True).distinct())
    restored = done.update(done_at=None)
    if restored:
        live.inbox_changed(recipients)
    return restored


def withdraw(*, url: str, category_in: Iterable[str], group_key: str | None = None) -> int:
    """Take back what was said about `url` in the categories `category_in`: delete those rows, and
    refresh the open bells of whoever could see one, so neither badge nor panel shows what is gone.
    Read, unread and done rows alike: a withdrawn row leaves the "Færdige" tab too, read and done
    state with it. A push already shown on a phone cannot be taken back. Returns how many rows were
    deleted.

    `group_key` narrows it to the rows with that key — "" for ungrouped rows only. A feature that
    also collects (notify_collected) passes "", so a collected row that still names other items is
    never deleted here; withdraw_collected takes the item out of those."""
    rows = Notification.objects.filter(url=url, category__in=list(category_in))
    if group_key is not None:
        rows = rows.filter(group_key=group_key)
    # Read before the DELETE: afterwards there is nothing left to say whose they were.
    recipients = list(rows.filter(in_app=True).values_list("recipient_id", flat=True).distinct())
    deleted, _ = rows.delete()
    if recipients:
        live.inbox_changed(recipients)
    return deleted


def unseen_count(resident_id: int) -> int:
    """The bell's badge. Only what the dropdown can show — a push-only row is not unseen in-app."""
    return Notification.objects.filter(recipient_id=resident_id).visible().unseen().count()


def purge_expired(older_than: datetime.timedelta = datetime.timedelta(days=30)) -> int:
    """Delete rows whose TTL ran out more than `older_than` ago. They stop showing at expiry; they
    are kept that long after only so the admin statistics have a month to count."""
    deleted, _ = Notification.objects.filter(expires_at__lt=current_datetime() - older_than).delete()
    return deleted
