"""Asking for an item of a locked album to be deleted, and deciding it (photo_album.deletion_requests)."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from residents.permissions import current_resident

from . import access, deletion_requests
from .forms import DeletionRequestForm, DeletionVoteForm
from .models import Media, MediaDeletionRequest


@login_required
def request_deletion(request: HttpRequest, pk: int) -> HttpResponse:
    """`Anmod om sletning`: the form, with the item and its album, and sending it."""
    media = get_object_or_404(Media.objects.select_related("album", "requested_by"), pk=pk)
    if not access.can_request_deletion(media, request):
        existing = access.open_deletion_request(media)
        if existing is not None and access.can_view_deletion_request(existing, request):
            messages.info(request, "Der er allerede anmodet om at slette mediet.")
            return redirect("photo_album:deletion_request", existing.pk)
        raise PermissionDenied
    form = DeletionRequestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            change = deletion_requests.request(media, current_resident(request), form.cleaned_data["reason"])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "Anmodningen er sendt. Du får besked, når den er afgjort.")
            return redirect("photo_album:deletion_request", change.pk)
    return render(
        request,
        "photo_album/deletion_request_form.html",
        {"media": media, "form": form, "groups": access.deletion_approver_groups()},
    )


def _readable(request: HttpRequest, pk: int) -> MediaDeletionRequest:
    change = get_object_or_404(
        MediaDeletionRequest.objects.select_related("media", "media__album", "requested_by"), pk=pk
    )
    if not access.can_view_deletion_request(change, request):
        raise PermissionDenied
    return change


@login_required
def deletion_request(request: HttpRequest, pk: int) -> HttpResponse:
    """One request: the item, its album, who asked and why, the decisions so far, and the buttons."""
    change = _readable(request, pk)
    missing = deletion_requests.missing_groups(change) if change.is_open else []
    return render(
        request,
        "photo_album/deletion_request.html",
        {
            "change": change,
            "media": change.media,
            "votes": change.votes.select_related("voter"),
            "missing": missing,
            "can_decide": access.can_decide_deletion(change, request),
            "can_withdraw": access.can_withdraw_deletion(change, request),
            "is_approver": access.is_deletion_approver(request),
            # Once binned, only those who manage the album may still open the picture (serve_media).
            "show_picture": change.media.has_derivatives
            and (change.media.deleted_at is None or access.can_manage_media(request)),
            "form": DeletionVoteForm(),
        },
    )


@login_required
@require_POST
def deletion_vote(request: HttpRequest, pk: int) -> HttpResponse:
    change = _readable(request, pk)
    if not access.can_decide_deletion(change, request):
        raise PermissionDenied
    form = DeletionVoteForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("unknown decision")
    try:
        change = deletion_requests.vote(
            change,
            current_resident(request),
            approve=form.cleaned_data["decision"] == "approve",
            comment=form.cleaned_data["comment"],
        )
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
    else:
        if change.state == MediaDeletionRequest.State.APPROVED:
            messages.success(request, "Sletningen er godkendt. Mediet ligger i papirkurven i 30 dage.")
        elif change.state == MediaDeletionRequest.State.REJECTED:
            messages.success(request, "Anmodningen er afvist. Mediet bliver i albummet.")
        else:
            messages.success(request, "Din godkendelse er registreret. Der mangler stadig en.")
    return redirect("photo_album:deletion_request", change.pk)


@login_required
@require_POST
def deletion_withdraw(request: HttpRequest, pk: int) -> HttpResponse:
    change = _readable(request, pk)
    if not access.can_withdraw_deletion(change, request):
        raise PermissionDenied
    deletion_requests.withdraw(change)
    messages.success(request, "Anmodningen er trukket tilbage.")
    return redirect("photo_album:deletion_request", change.pk)
