"""Asking for an item of a LOCKED album to be deleted, and deciding it (GitHub #377, #194).

A locked album's media cannot be deleted by anyone (spec/features/Photo-album.md). A resident who
needs one gone — a photo of them they do not want there — asks, with a reason, and the approvers
(access.DELETION_APPROVER_GROUPS) decide. Approved, the item goes to the bin through
services.delete, the one way past the lock, so Fotogruppen can still restore it for 30 days before
the nightly purge removes it. Rejected, it stays, and the resident is told why. Nobody deciding for
30 days lets it lapse. Modelled on GAHKFlix's ChangeRequest (gahkflix.services.vote).
"""

from datetime import datetime

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from residents.models import Resident

from . import access, notify, services
from .models import DELETION_REQUEST_TTL, Media, MediaDeletionRequest, MediaDeletionVote

REASON_MAX_LENGTH = 1000


def request(media: Media, resident: Resident, reason: str) -> MediaDeletionRequest:
    """Open a request. The view has checked access.can_request_deletion; this keeps the rules that
    must hold however it is called: a reason, a locked album, and one open request per item."""
    reason = reason.strip()
    if not reason:
        raise ValidationError("Skriv, hvorfor mediet skal slettes.")
    if media.deleted_at is not None or not media.album.is_locked():
        raise ValidationError("Mediet ligger ikke i et låst album, så der skal ikke anmodes om sletning.")
    try:
        with transaction.atomic():
            change = MediaDeletionRequest.objects.create(
                media=media, requested_by=resident, reason=reason[:REASON_MAX_LENGTH]
            )
            transaction.on_commit(lambda: notify.deletion_requested(change))
    except IntegrityError as exc:  # uniq_open_media_deletion_request
        raise ValidationError("Der er allerede en anmodning om at slette mediet.") from exc
    return change


def _close(change: MediaDeletionRequest, state: str, note: str = "") -> None:
    change.state = state
    change.decided_at = timezone.now()
    change.note = note[:255]
    change.save(update_fields=["state", "decided_at", "note"])


def _tell_requester(change: MediaDeletionRequest) -> None:
    transaction.on_commit(lambda: notify.deletion_decided(change))


def missing_groups(change: MediaDeletionRequest) -> list[access.ApproverGroup]:
    """The approver groups that have not approved it yet."""
    approved = set(change.votes.filter(approve=True).values_list("group", flat=True))
    return [group for group in access.deletion_approver_groups() if group.key not in approved]


def vote(
    change: MediaDeletionRequest, voter: Resident, *, approve: bool, comment: str = ""
) -> MediaDeletionRequest:
    """One approver's decision. A rejection closes the request; an approval from every group bins the
    item. The vote counts for the first group still missing that the voter belongs to, so one person
    never stands for two groups."""
    with transaction.atomic():
        change = (
            MediaDeletionRequest.objects.select_for_update(of=("self",))
            .select_related("media", "media__album", "requested_by")
            .get(pk=change.pk)
        )
        if not change.is_open:
            raise ValidationError("Anmodningen er allerede afgjort.")
        if change.requested_by_id == voter.pk:
            raise ValidationError("Du kan ikke tage stilling til din egen anmodning.")
        groups = access.approver_groups_of(voter)
        if not groups:
            raise ValidationError("Du kan ikke tage stilling til anmodninger om sletning.")
        missing = {group.key for group in missing_groups(change)}
        group = next((group for group in groups if group.key in missing), None)
        if approve and group is None:
            raise ValidationError("Din gruppe har allerede godkendt sletningen.")
        try:
            with transaction.atomic():
                MediaDeletionVote.objects.create(
                    request=change,
                    voter=voter,
                    group=(group or groups[0]).key,
                    approve=approve,
                    comment=comment.strip()[:255],
                )
        except IntegrityError as exc:
            raise ValidationError("Du har allerede taget stilling.") from exc
        if not approve:
            _close(change, MediaDeletionRequest.State.REJECTED, comment.strip())
        elif not missing_groups(change):
            _close(change, MediaDeletionRequest.State.APPROVED, _carry_out(change, voter))
        if not change.is_open:
            _tell_requester(change)
    return change


def _carry_out(change: MediaDeletionRequest, approver: Resident) -> str:
    """Bin the item, unless it has gone to the bin some other way meanwhile. Returns a note."""
    media = Media.objects.select_for_update().get(pk=change.media_id)
    if media.deleted_at is not None:
        return "Mediet lå allerede i papirkurven."
    services.delete(media, approver, closing=change)
    return ""


def withdraw(change: MediaDeletionRequest) -> None:
    with transaction.atomic():
        change = MediaDeletionRequest.objects.select_for_update().get(pk=change.pk)
        if change.is_open:
            _close(change, MediaDeletionRequest.State.WITHDRAWN)


def expire(now: datetime | None = None) -> int:
    """Close the requests nobody decided within 30 days, and tell whoever asked. Nightly."""
    expired = MediaDeletionRequest.objects.filter(
        state=MediaDeletionRequest.State.OPEN, created_at__lt=(now or timezone.now()) - DELETION_REQUEST_TTL
    )
    count = 0
    for change in expired.select_related("media", "media__album", "requested_by"):
        with transaction.atomic():
            _close(
                change, MediaDeletionRequest.State.EXPIRED, "Ingen nåede at tage stilling inden for 30 dage."
            )
            _tell_requester(change)
        count += 1
    return count


def open_requests() -> list[MediaDeletionRequest]:
    """What waits for a decision, oldest first, for the approvals page."""
    return list(
        MediaDeletionRequest.objects.filter(state=MediaDeletionRequest.State.OPEN)
        .select_related("media", "media__album", "requested_by")
        .order_by("created_at", "pk")
    )
