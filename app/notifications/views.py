"""The resident's notification pages: the bell's dropdown, the list, the settings, and the one
device-subscribe endpoint.

Every view is @login_required and nothing more. Notifications are not a feature behind a rollout
gate — they are how the gated features reach people — and every query here is scoped to the
requesting resident's own rows, so there is nothing of anyone else's to gate.
"""

import datetime
import uuid
from collections.abc import Callable

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import QuerySet
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from core import push
from core.back_navigation import not_a_write
from core.clock import current_datetime
from gahkflix import access as gahkflix_access
from residents.permissions import current_resident, is_kitchen

from . import categories, services
from .categories import IMPORTANCE_CHOICES, Importance
from .models import Notification, NotificationPreference, NotificationSettings

# How many the bell's dropdown shows. The page shows the rest.
DROPDOWN_SIZE = 10

VIEWS = (("kronologisk", "Kronologisk"), ("kategori", "Efter kategori"))
TABS = (("current", "Aktuelle"), ("done", "Færdige"))

# A read notification last touched longer ago than this moves from Aktuelle's main list into its
# "Ældre" section, so what is still news is not buried under the week's read likes. Kritisk stays
# up top: it is there until it is marked done.
OLDER_AFTER = datetime.timedelta(days=3)


def _is_older(row: Notification, cutoff: datetime.datetime) -> bool:
    return row.is_seen and row.importance < Importance.KRITISK and row.updated_at < cutoff


def _by_group(rows: list[Notification]) -> list[tuple[str, list[Notification]]]:
    by_group: dict[str, list[Notification]] = {}
    for row in rows:
        by_group.setdefault(row.group, []).append(row)
    return [(name, by_group[key]) for key, name in categories.GROUPS if key in by_group]


def _safe(url: str) -> str:
    """Redirect target for a stored row. Rows are written by our own code with site-relative paths;
    this refuses anything else anyway, so a bad row can never become an open redirect."""
    return url if services.is_site_path(url) else reverse("notifications:index")


@login_required
def index(request: HttpRequest) -> HttpResponse:
    """Every active notification, in two tabs: the current ones (unseen first, then most important,
    then newest; read ones older than OLDER_AFTER under "Ældre" at the bottom) and `?tab=done`, the
    ones marked done (most recently done first). `?visning=kategori` groups either tab under the
    categories' groups instead."""
    resident = current_resident(request)
    view = request.GET.get("visning", "kronologisk")
    if view not in dict(VIEWS):
        view = "kronologisk"
    tab = request.GET.get("tab", "current")
    if tab not in dict(TABS):
        tab = "current"
    mine = Notification.objects.filter(recipient=resident).visible()
    older: list[Notification] = []
    if tab == "done":
        rows = list(mine.done().order_by("-done_at", "-pk"))
    else:
        cutoff = current_datetime() - OLDER_AFTER
        current = list(mine.not_done().ranked())
        rows = [row for row in current if not _is_older(row, cutoff)]
        # Newest first: they are all read and none is Kritisk, so that is all `ranked` would sort by.
        older = sorted(
            (row for row in current if _is_older(row, cutoff)),
            key=lambda r: (r.updated_at, r.pk),
            reverse=True,
        )
    groups = _by_group(rows) if view == "kategori" else []
    return render(
        request,
        "notifications/index.html",
        {
            "rows": rows,
            "groups": groups,
            "older": older,
            "view": view,
            "views": VIEWS,
            "tab": tab,
            "tabs": TABS,
            "category_names": {c.key: c.name for c in categories.CATEGORIES},
        },
    )


@login_required
def dropdown(request: HttpRequest) -> HttpResponse:
    """The bell's panel, fetched by htmx each time it opens — so a page render costs one COUNT for the
    badge, not ten rows nobody looked at. Only what is still to deal with: see `in_dropdown`."""
    resident = current_resident(request)
    rows = Notification.objects.filter(recipient=resident).in_dropdown().ranked()[:DROPDOWN_SIZE]
    return render(request, "notifications/_dropdown.html", {"rows": rows})


def badge(request: HttpRequest) -> HttpResponse:
    """Just the bell's badge, for a live signal (notifications.live) to re-read.

    Not @login_required, for the reason den_hurtige.views.feed_items gives: a redirect to the login
    page would be swapped in where the badge was. A logged-out page gets 204 and keeps what it has.
    """
    if not request.user.is_authenticated:
        return HttpResponse(status=204)
    return render(request, "notifications/_badge.html")


@login_required
def open_item(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    """Clicking a notification in the app: mark it seen, go where it points."""
    row = get_object_or_404(Notification, pk=pk, recipient=current_resident(request))
    services.mark_seen(Notification.objects.filter(pk=row.pk))
    return redirect(_safe(row.url))


@login_required
def open_batch(request: HttpRequest, batch: uuid.UUID) -> HttpResponseRedirect:
    """Tapping a push: the payload is shared by every recipient of one fan-out, so it names the
    batch and this finds the tapping resident's own row in it. No row (purged, or the push was for
    someone else who used to own this browser) lands on the list rather than erroring."""
    row = Notification.objects.filter(recipient=current_resident(request), batch=batch).first()
    if row is None:
        return redirect("notifications:index")
    services.mark_seen(Notification.objects.filter(pk=row.pk))
    return redirect(_safe(row.url))


def _mark(
    request: HttpRequest, pk: int, action: Callable[[QuerySet[Notification]], int]
) -> HttpResponseRedirect:
    """One of the item's buttons, then back to `next`: the page the button was on, or the dropdown's
    own URL when it sat in the bell's panel. Both post with htmx (notifications/_item.html), which
    follows the redirect and swaps in the fresh list, so the reader keeps their place."""
    rows = Notification.objects.filter(pk=pk, recipient=current_resident(request))
    if not rows.exists():
        raise Http404
    action(rows)
    target = request.POST.get("next", "")
    return redirect(target if services.is_site_path(target) else reverse("notifications:index"))


@require_POST
@login_required
def mark_seen(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    return _mark(request, pk, services.mark_seen)


@require_POST
@login_required
def mark_done(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    return _mark(request, pk, services.mark_done)


@require_POST
@login_required
def mark_not_done(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    return _mark(request, pk, services.mark_not_done)


@login_required
def preferences(request: HttpRequest) -> HttpResponse:
    """The resident's settings: per category in-app / push / vibration, the vibration switches,
    and this device's push subscription.

    Saved as exceptions: a category back at the default (everything on) has its row deleted, so the
    table only ever holds what somebody changed — see models' module docstring.
    """
    resident = current_resident(request)
    settings_row = NotificationSettings.objects.filter(resident=resident).first() or NotificationSettings(
        resident=resident
    )
    saved = {p.category: p for p in NotificationPreference.objects.filter(resident=resident)}
    kitchen = is_kitchen(request)

    def shown(category: categories.Category) -> bool:
        """The kitchen account only sees the categories it can ever be sent."""
        return not kitchen or category.key in categories.KITCHEN_CATEGORIES

    if request.method == "POST":
        with transaction.atomic():
            for category in filter(shown, categories.CATEGORIES):
                # A category without an optional in-app row is stored as on whatever is posted.
                optional = category.in_app and category.in_app_optional
                in_app = (f"{category.key}__in_app" in request.POST) if optional else True
                push_on = f"{category.key}__push" in request.POST
                vibrate = f"{category.key}__vibrate" in request.POST
                if in_app and push_on and vibrate:
                    NotificationPreference.objects.filter(resident=resident, category=category.key).delete()
                else:
                    NotificationPreference.objects.update_or_create(
                        resident=resident,
                        category=category.key,
                        defaults={"in_app": in_app, "push": push_on, "vibrate": vibrate},
                    )
            settings_row, _ = NotificationSettings.objects.get_or_create(resident=resident)
            settings_row.vibrate = "vibrate" in request.POST
            try:
                level = Importance(int(request.POST.get("vibrate_min_importance", Importance.LAV)))
            except ValueError:
                level = Importance.LAV
            settings_row.vibrate_min_importance = level
            settings_row.save()
        messages.success(request, "Dine notifikationsindstillinger er gemt.")
        return redirect("notifications:preferences")

    groups = []
    for key, name, leaves in categories.grouped():
        # Follows GAHKFlix's rollout gate (open today): nobody outside it can get these.
        if key == "gahkflix" and not gahkflix_access.request_allowed(request):
            continue
        rows = []
        for category in filter(shown, leaves):
            pref = saved.get(category.key)
            rows.append(
                {
                    "category": category,
                    "in_app": (pref.in_app if pref else True) or not category.in_app_optional,
                    "push": pref.push if pref else True,
                    "vibrate": pref.vibrate if pref else True,
                    "anchor": (
                        "rum-" + category.key.removeprefix(categories.CHAT_ROOM_PREFIX)
                        if category.key.startswith(categories.CHAT_ROOM_PREFIX)
                        else ""
                    ),
                }
            )
        if rows:
            groups.append({"key": key, "name": name, "rows": rows})
    return render(
        request,
        "notifications/preferences.html",
        {
            "groups": groups,
            "settings": settings_row,
            "importance_choices": IMPORTANCE_CHOICES,
            "push_configured": push.is_configured(),
            "vapid_public_key": push.vapid_public_key(),
        },
    )


@not_a_write  # sent by push.ts on page load, to check this device's state
@require_POST
@login_required
def subscription(request: HttpRequest) -> HttpResponse:
    """This device's push subscription: subscribe / unsubscribe / status. See
    core.push.handle_subscription_request."""
    return push.handle_subscription_request(request)
