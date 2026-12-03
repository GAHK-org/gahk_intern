"""Creating a Delt mappe, and its page of members and expiry. The rules are in shared.py."""

from datetime import date
from uuid import UUID

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.send_once import send_once
from residents.permissions import current_resident

from . import access, shared
from .access import Level, Viewer
from .models import MIN_SHARED_MEMBERS, SharedFolder, SharedMember
from .views import _render


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _ids(request: HttpRequest) -> list[int]:
    return [int(value) for value in request.POST.getlist("members") if value.isdigit()]


@access.access_required
def create(request: HttpRequest) -> HttpResponse:
    viewer = Viewer.for_request(request)
    me = current_resident(request)
    if request.method == "POST":
        try:
            # A retry of the same send (a dropped connection) makes no second one: two Delte mapper
            # may share a name, so nothing else would stop it. The copy goes where the first went.
            with send_once(request) as send:
                if send.repeated:
                    return redirect(send.landed or "drive:home")
                folder = shared.create(
                    viewer,
                    name=request.POST.get("name", ""),
                    members=_ids(request),
                    expires_on=_date(request.POST.get("expires_on", "")),
                    on_expiry=request.POST.get("on_expiry", ""),
                    actor=me,
                )
                send.landed = reverse("drive:folder", args=[folder.uuid])
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            return redirect("drive:folder", folder.uuid)
    chosen = set(_ids(request))
    return _render(
        request,
        "drive/shared_new.html",
        {
            "residents": [r for r in shared.residents_to_invite() if r.pk != me.pk],
            "chosen": chosen,
            "name": request.POST.get("name", ""),
            "expires_on": request.POST.get("expires_on") or shared.default_expiry().isoformat(),
            "latest": shared.latest_new_expiry().isoformat(),
            "on_expiry": request.POST.get("on_expiry", SharedFolder.OnExpiry.ARCHIVE),
            "min_others": MIN_SHARED_MEMBERS - 1,
        },
    )


def _shared(request: HttpRequest, uuid: UUID) -> tuple[SharedFolder, Viewer]:
    """A Delt mappe its members may see; to anyone else it does not exist."""
    item = get_object_or_404(SharedFolder, uuid=uuid)
    viewer = Viewer.for_request(request)
    top = item.top()
    if top.deleted_at is not None or viewer.level(top) < Level.READ:
        raise Http404("no such shared folder")
    return item, viewer


@access.access_required
def page(request: HttpRequest, uuid: UUID) -> HttpResponse:
    item, viewer = _shared(request, uuid)
    me = current_resident(request)
    members = list(
        item.members.select_related("resident").order_by("resident__first_name", "resident__last_name")
    )
    taken = {member.resident_id for member in members}
    top = item.top()
    return _render(
        request,
        "drive/shared.html",
        {
            "shared": item,
            "folder": top,
            "ancestors": [*top.ancestors(), top],
            "members": members,
            "moderates": viewer.moderates(item.pk),
            "is_member": item.pk in viewer.shared_roles,
            "me": me.pk,
            "roles": SharedMember.Role.choices,
            "others": [r for r in shared.residents_to_invite() if r.pk not in taken],
            "latest": item.latest_expiry().isoformat(),
            "can_archive": item.on_expiry == SharedFolder.OnExpiry.ARCHIVE,
        },
    )


def _act(request: HttpRequest, uuid: UUID, action, done: str = "") -> HttpResponse:  # noqa: ANN001
    """Run `action(viewer, item, me)` and say `done` when it went through."""
    item, viewer = _shared(request, uuid)
    try:
        action(viewer, item, current_resident(request))
    except PermissionDenied:
        messages.error(request, "Det kan kun mappens moderatorer.")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        if done:
            messages.success(request, done)
    return redirect("drive:shared", item.uuid)


def _resident(request: HttpRequest) -> int:
    value = request.POST.get("resident", "")
    return int(value) if value.isdigit() else 0


@access.access_required
@require_POST
def add_member(request: HttpRequest, uuid: UUID) -> HttpResponse:
    return _act(
        request,
        uuid,
        lambda viewer, item, me: shared.add_member(
            viewer, item, _resident(request), request.POST.get("role", ""), me
        ),
        "Medlemmet er tilføjet.",
    )


@access.access_required
@require_POST
def set_role(request: HttpRequest, uuid: UUID) -> HttpResponse:
    return _act(
        request,
        uuid,
        lambda viewer, item, me: shared.set_role(
            viewer, item, _resident(request), request.POST.get("role", ""), me
        ),
        "Rollen er ændret.",
    )


@access.access_required
@require_POST
def remove_member(request: HttpRequest, uuid: UUID) -> HttpResponse:
    resident = _resident(request)
    me = current_resident(request)
    item, viewer = _shared(request, uuid)
    try:
        shared.remove_member(viewer, item, resident, me)
    except PermissionDenied:
        messages.error(request, "Det kan kun mappens moderatorer.")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        if resident == me.pk:
            messages.success(request, "Du har forladt mappen.")
            return redirect("drive:home")
        messages.success(request, "Medlemmet er fjernet.")
    return redirect("drive:shared", item.uuid)


@access.access_required
@require_POST
def set_expiry(request: HttpRequest, uuid: UUID) -> HttpResponse:
    return _act(
        request,
        uuid,
        lambda viewer, item, me: shared.set_expiry(
            viewer, item, _date(request.POST.get("expires_on", "")), request.POST.get("on_expiry", ""), me
        ),
        "Udløbet er gemt.",
    )


@access.access_required
@require_POST
def rename(request: HttpRequest, uuid: UUID) -> HttpResponse:
    return _act(
        request,
        uuid,
        lambda viewer, item, me: shared.rename(viewer, item, request.POST.get("name", ""), me),
    )


@access.access_required
@require_POST
def delete(request: HttpRequest, uuid: UUID) -> HttpResponse:
    item, viewer = _shared(request, uuid)
    try:
        shared.delete(viewer, item, current_resident(request))
    except PermissionDenied:
        messages.error(request, "Det kan kun mappens moderatorer.")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("drive:shared", item.uuid)
    messages.success(request, "Den delte mappe er lagt i papirkurven.")
    return redirect("drive:home")
