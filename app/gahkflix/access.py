"""Who may reach GAHKFlix, and who may do what to a video.

The staged rollout is over: it was tried out by administrators and Fotogruppen, ACCESS_ROLES is now
None and every resident is in.

    TO RE-GATE IT: set ACCESS_ROLES to a tuple of roles.

That one edit narrows the views, the sidebar entry, the "Under test" chip, the resident profile's
"Medvirker i" strip and the audience of the "new video" notification together (core.rollout).

"ADMINISTRATORS" in the spec are the administrator role and Fotogruppen, and that is what
`is_administrator` answers — an administrator holds every role, so asking for Fotogruppen's covers
both. They are the people who may bin an old video (with two others agreeing), approve late changes
and restore from the bin.

Every rule that depends on time runs from the upload (models.Video.created_at), and none of them
applies to a draft: until it is published a video is its uploader's own, which they may edit, replace
and delete as they like. The only other people who see a draft are the administrators.
"""

from collections.abc import Collection
from datetime import datetime

from django.db.models import Q, QuerySet
from django.http import HttpRequest
from django.utils import timezone

from core.rollout import Gate
from residents.models import Resident, Role, RoleAssignment, active_period
from residents.permissions import current_resident, request_has_role

from .models import CastMember, ChangeRequest, Series, Video

# None = every logged-in resident. A tuple = only those roles; list Role.ADMINISTRATOR in it too,
# because the notification audience is matched on role assignments (for the views an administrator
# holds every role anyway). The trial ran with (Role.ADMINISTRATOR, Role.FOTO).
ACCESS_ROLES: tuple[str, ...] | None = None

# Read through a lambda, never passed by value: this global is what tests rebind and what re-gating
# would flip, and a Gate holding the value would freeze at import. See core.rollout.
gate = Gate(lambda: ACCESS_ROLES)
access_required = gate.required

ADMINISTRATOR_ROLES = (Role.ADMINISTRATOR, Role.FOTO)


def roles_allowed(roles: Collection[str]) -> bool:
    return gate.roles_allowed(roles)


def request_allowed(request: HttpRequest) -> bool:
    return gate.request_allowed(request)


def _with_roles(residents: QuerySet[Resident], roles: Collection[str]) -> QuerySet[Resident]:
    year, month = active_period()
    holders = RoleAssignment.objects.filter(role__in=roles, year=year, month=month).values("resident_id")
    return residents.filter(Q(pk__in=holders) | Q(is_superuser=True)).filter(is_active=True)


def audience(residents: QuerySet[Resident]) -> QuerySet[Resident]:
    """`residents` narrowed to those who can open GAHKFlix — a notification must not lead to a 403."""
    if ACCESS_ROLES is None:
        return residents
    return _with_roles(residents, ACCESS_ROLES)


def administrators() -> QuerySet[Resident]:
    """Everyone who may approve requests this month, as a notification audience."""
    return _with_roles(Resident.objects.all(), ADMINISTRATOR_ROLES)


def is_administrator(request: HttpRequest) -> bool:
    return request_has_role(request, Role.FOTO)


def _now(now: datetime | None) -> datetime:
    return now or timezone.now()


def is_uploader(request: HttpRequest, video: Video) -> bool:
    return video.uploaded_by_id == current_resident(request).pk


def _owns_or_administers(request: HttpRequest, video: Video) -> bool:
    return is_uploader(request, video) or is_administrator(request)


def _credited_in_upcoming(request: HttpRequest, video: Video) -> bool:
    """Whether the reader is in the cast of this upcoming premiere as themselves — a credit by name
    only is nobody's. One query per request, however many premiere cards a page asks about: the
    reader's credits in premieres still to come, kept on the request."""
    credited: set[int] | None = getattr(request, "_gahkflix_upcoming_credits", None)
    if credited is None:
        credited = set(
            CastMember.objects.filter(
                resident=current_resident(request), video__premiere_at__gt=timezone.now()
            ).values_list("video_id", flat=True)
        )
        request._gahkflix_upcoming_credits = credited  # type: ignore[attr-defined]
    return video.pk in credited


def can_preview_as_cast(request: HttpRequest, video: Video) -> bool:
    """The cast watching an upcoming premiere before everybody else (Video.cast_preview): a published
    video whose premiere is still ahead, not a draft and not binned. It opens the page and the player
    — streams, subtitles, the progress it reports — and nothing more; see can_download."""
    return (
        video.cast_preview
        and video.is_upcoming
        and not video.is_binned
        and _credited_in_upcoming(request, video)
    )


def can_see(request: HttpRequest, video: Video) -> bool:
    """The video's page and files. An upcoming premiere is listed for everybody, but until it comes
    out only its uploader, the administrators and — unless that is turned off — its cast may open
    it (see can_see_premiere, can_preview_as_cast). A draft is its uploader's and the
    administrators' only, whoever is in it."""
    if video.is_binned:
        return is_administrator(request)
    if video.is_draft:
        return _owns_or_administers(request, video)
    if video.is_upcoming:
        return _owns_or_administers(request, video) or can_preview_as_cast(request, video)
    return True


def sees_only_as_cast(request: HttpRequest, video: Video) -> bool:
    """Whether the reader sees this video only because they are in an upcoming premiere's cast. What
    they are sent is then never cached (views.picture, views.stream): the uploader may turn the
    preview off, or take them out of the cast, and that must hold from the next request."""
    return video.is_upcoming and not _owns_or_administers(request, video) and can_see(request, video)


def can_download(request: HttpRequest, video: Video) -> bool:
    """The "Hent" menu: whoever may see the video — except the cast watching a premiere early, who
    are shown it rather than handed it. That is a courtesy, not a lock: what a browser plays can be
    saved (the stream is a signed MP4 URL), so this keeps the easy way out of the premiere, no more."""
    if not can_see(request, video):
        return False
    return not video.is_upcoming or _owns_or_administers(request, video)


def can_see_premiere(video: Video) -> bool:
    """Whether its premiere card is shown to everybody: the title, series, moment and thumbnail
    (blurred as chosen) of an upcoming premiere."""
    return video.is_upcoming and not video.is_binned


def can_edit(request: HttpRequest, video: Video) -> bool:
    """Whether the edit page is open to this reader at all; see `edit_needs_approval` for how."""
    return not video.is_binned and _owns_or_administers(request, video)


def can_unpublish(request: HttpRequest, video: Video) -> bool:
    """Make it a draft again: an upcoming premiere, or a video out for less than a day."""
    return can_edit(request, video) and video.can_be_taken_back


def edit_needs_approval(video: Video, now: datetime | None = None) -> bool:
    """After 30 days a change is a proposal, which one other administrator must accept."""
    return video.is_published and _now(now) >= video.edit_window_ends


def can_upload_revision(request: HttpRequest, video: Video, now: datetime | None = None) -> bool:
    return can_edit(request, video) and (video.is_draft or _now(now) < video.revision_window_ends)


def can_delete_directly(request: HttpRequest, video: Video, now: datetime | None = None) -> bool:
    """A draft at any time (it is deleted outright); a published video within 7 days (to the bin)."""
    return can_edit(request, video) and (video.is_draft or _now(now) < video.direct_delete_window_ends)


def can_request_deletion(request: HttpRequest, video: Video, now: datetime | None = None) -> bool:
    return (
        is_administrator(request)
        and video.is_published
        and not video.is_binned
        and _now(now) >= video.direct_delete_window_ends
    )


def can_restore(request: HttpRequest, video: Video) -> bool:
    return video.is_binned and is_administrator(request)


def can_view_stats(request: HttpRequest, video: Video) -> bool:
    return _owns_or_administers(request, video)


def can_view_history(request: HttpRequest, video: Video) -> bool:
    """The uploader and the administrators — of a binned video too, as can_see allows."""
    return _owns_or_administers(request, video)


def can_vote(request: HttpRequest, change: ChangeRequest) -> bool:
    """An administrator other than the one who asked, once per request."""
    resident = current_resident(request)
    return (
        change.is_open
        and is_administrator(request)
        and change.requested_by_id != resident.pk
        and not change.votes.filter(voter=resident).exists()
    )


def can_read_request(request: HttpRequest, change: ChangeRequest) -> bool:
    """A request and what it proposes: the administrators', and the one who asked."""
    return is_administrator(request) or change.requested_by_id == current_resident(request).pk


def can_withdraw(request: HttpRequest, change: ChangeRequest) -> bool:
    return change.is_open and change.requested_by_id == current_resident(request).pk


def can_edit_series(request: HttpRequest, series: Series) -> bool:
    return series.created_by_id == current_resident(request).pk or is_administrator(request)


def series_edit_needs_approval(series: Series, now: datetime | None = None) -> bool:
    return _now(now) >= series.edit_window_ends


def can_delete_series(request: HttpRequest, series: Series) -> bool:
    """Only an empty series — drafts and binned videos count — so no video loses its show."""
    return can_edit_series(request, series) and not series.videos.exists()
