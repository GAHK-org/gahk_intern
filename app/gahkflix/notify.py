"""What GAHKFlix tells people, through the notifications app. Wording and audiences only."""

from collections.abc import Iterable
from datetime import datetime, time, timedelta
from typing import Any

from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from notifications import categories
from notifications.categories import Importance
from notifications.models import Notification
from notifications.services import everyone, notify, notify_collected, withdraw, withdraw_collected
from residents.models import Resident

from . import access
from .models import ChangeRequest, Video


def _video_url(video: Video) -> str:
    return reverse("gahkflix:detail", args=[video.pk])


def _edit_url(video: Video) -> str:
    return reverse("gahkflix:edit", args=[video.pk])


# New videos out within a day of one another are told as one notification per resident, rewritten as
# each comes out: "Ny på GAHKFlix: A", then "Ny på GAHKFlix: B og A", then "Ny på GAHKFlix: C og 2
# andre". A WINDOW opens at the moment the first of them came out (Video.out_at: its publishing, or its
# premiere) and holds every video that comes out before it has run 24 hours — so all in one group are
# within a day of one another. The first video out at or after its end opens the next window. The
# window's opening second is in the group key (NEW_GROUP + epoch seconds), which is what lets the next
# video find it.
NEW_WINDOW = timedelta(hours=24)
NEW_GROUP = f"{categories.GAHKFLIX_NEW}:"


def _new_window(out_at: datetime) -> str:
    """The group key of the window `out_at` falls in: the latest one opened at or before it and not
    yet 24 hours old then, else a new one opening at `out_at`."""
    keys = (
        Notification.objects.filter(
            category=categories.GAHKFLIX_NEW,
            group_key__startswith=NEW_GROUP,
            # A window's rows are written when its first video is announced, never before it came out.
            created_at__gt=out_at - NEW_WINDOW - timedelta(seconds=1),
        )
        .values_list("group_key", flat=True)
        .distinct()
    )
    moment = int(out_at.timestamp())
    opened = [int(key.removeprefix(NEW_GROUP)) for key in keys if key.removeprefix(NEW_GROUP).isdigit()]
    window = NEW_WINDOW.total_seconds()
    current = [start for start in opened if start <= moment < start + window]
    return f"{NEW_GROUP}{max(current) if current else moment}"


def _render_new(videos: list[dict[str, Any]]) -> tuple[str, str, str]:
    """Title, body and link for the videos a resident has been told about in one window, newest first."""
    newest = videos[0]
    if len(videos) == 1:
        word = "Premiere" if newest.get("premiere") else "Ny"
        return f"{word} på GAHKFlix: {newest['name']}", newest.get("body", ""), str(newest["url"])
    names = [str(v["name"]) for v in videos]
    if len(videos) == 2:
        title = f"Ny på GAHKFlix: {names[0]} og {names[1]}"
    else:
        title = f"Ny på GAHKFlix: {names[0]} og {len(names) - 1} andre"
    body = ", ".join(names[:-1]) + f" og {names[-1]}"
    return title, body, reverse("gahkflix:home")


def published(video: Video) -> None:
    """A video is out: published, or at its premiere. Folded into the window it came out in."""
    out_at = video.out_at or timezone.now()
    notify_collected(
        access.audience(everyone()),
        category=categories.GAHKFLIX_NEW,
        group_key=_new_window(out_at),
        item={
            "id": video.pk,
            "name": video.title,
            "premiere": video.comes_out_at_premiere,
            "body": video.description[:140],
            "url": _video_url(video),
        },
        render=_render_new,
        exclude=video.uploaded_by_id,
    )


def credited(video: Video, residents: Iterable[int], by: Resident) -> None:
    """Residents newly added to a video's cast. Only once it is out: a draft is private, and an upcoming
    premiere's cast is told at its premiere."""
    ids = [pk for pk in residents if pk != by.pk]
    if not ids or not video.is_released:
        return
    recipients = access.audience(Resident.objects.filter(pk__in=ids))
    notify(
        recipients,
        category=categories.GAHKFLIX_CAST,
        title=f"Du medvirker i {video.title}",
        body=f"{by.full_name} har krediteret dig på GAHKFlix.",
        url=_video_url(video),
    )


def withdraw_announcement(video: Video) -> int:
    """It is not out after all — a draft again, or a premiere later: the notifications that said it was,
    and that told its cast, are taken back. A new-video notification it shares with others keeps them
    and loses only it. A push already shown on a phone cannot be."""
    collected = withdraw_collected(
        category=categories.GAHKFLIX_NEW, group_prefix=NEW_GROUP, item_id=video.pk, render=_render_new
    )
    # The cast's, and any new-video notification from before they were collected. Ungrouped rows
    # only: a collected row is withdraw_collected's, even one that links here.
    deleted = withdraw(
        url=_video_url(video),
        category_in=(categories.GAHKFLIX_NEW, categories.GAHKFLIX_CAST),
        group_key="",
    )
    return collected + deleted


def premieres_unpublished(drafts: list[Video], *, now: datetime) -> None:
    """The daily warning to one uploader about their drafts with a premiere ahead, the soonest first:
    unpublished, they will have no premiere. Urgent within the last day."""
    first = drafts[0]
    assert first.premiere_at is not None  # noqa: S101  # nosec B101 — services.warn_unpublished_premieres
    if len(drafts) == 1:
        title = f"{first.title} er ikke udgivet"
        url = _edit_url(first)
    else:
        title = f"{len(drafts)} videoer med premiere er ikke udgivet"
        url = reverse("gahkflix:mine")
    notify(
        [first.uploaded_by_id],
        category=categories.GAHKFLIX_UPLOADS,
        title=title,
        body=f"{first.title} har premiere {first.premiere_label}, men får ingen premiere, hvis den ikke er udgivet inden.",
        url=url,
        importance=Importance.HOEJ if first.premiere_at - now < timedelta(days=1) else None,
        expires_at=min(now + timedelta(days=1), first.premiere_at),
    )


def processed(video: Video, *, revision: bool) -> None:
    if revision:
        title = f"Den nye version af {video.title} er klar"
        body = "Den afspilles nu. Du kan vælge nye billeder, hvis du vil."
    else:
        title = f"{video.title} er klar"
        body = "Vælg miniature og banner, og udgiv videoen."
    notify(
        [video.uploaded_by_id],
        category=categories.GAHKFLIX_UPLOADS,
        title=title,
        body=body,
        url=_edit_url(video),
    )


def processing_failed(video: Video, reason: str) -> None:
    notify(
        [video.uploaded_by_id],
        category=categories.GAHKFLIX_UPLOADS,
        title=f"{video.title} kunne ikke behandles",
        body=reason,
        url=_edit_url(video),
    )


def request_opened(change: ChangeRequest) -> None:
    target = change.target
    what = "slette" if change.kind == ChangeRequest.Kind.DELETE else "ændre"
    notify(
        access.administrators(),
        category=categories.GAHKFLIX_APPROVALS,
        title=f"{change.requested_by.full_name} vil {what} {target}",
        body="Det kræver en anden administrators godkendelse.",
        url=reverse("gahkflix:request", args=[change.pk]),
        exclude=change.requested_by_id,
    )


def request_decided(change: ChangeRequest) -> None:
    what = "sletning" if change.kind == ChangeRequest.Kind.DELETE else "ændring"
    verdict = change.get_state_display().lower()
    notify(
        [change.requested_by_id],
        category=categories.GAHKFLIX_UPLOADS,
        title=f"Din anmodning om {what} af {change.target} er {verdict}",
        body=change.note,
        url=reverse("gahkflix:request", args=[change.pk]),
    )


def _day(video: Video) -> str:
    return date_format(video.draft_deleted_on, "j. F")


def _end_of(video: Video) -> datetime:
    """A reminder about a draft means nothing once the draft is gone."""
    return timezone.make_aware(datetime.combine(video.draft_deleted_on, time(6, 0)))


def drafts_reminder(drafts: list[Video]) -> None:
    """The weekly reminder to one uploader about their own unpublished drafts, first-deleted first."""
    first = drafts[0]
    if len(drafts) == 1:
        title = f"{first.title} er ikke udgivet endnu"
        url = _edit_url(first)
    else:
        title = f"Du har {len(drafts)} videoer, der ikke er udgivet"
        url = reverse("gahkflix:mine")
    notify(
        [first.uploaded_by_id],
        category=categories.GAHKFLIX_UPLOADS,
        title=title,
        body=f"Kladder slettes, hvis de ikke udgives. {first.title} slettes {_day(first)}.",
        url=url,
        expires_at=min(timezone.now() + timedelta(days=7), _end_of(first)),
    )


def drafts_overview(drafts: list[Video]) -> None:
    """The weekly overview of every unpublished draft, for the administrators."""
    first = drafts[0]
    count = len(drafts)
    notify(
        access.administrators(),
        category=categories.GAHKFLIX_DRAFTS,
        title=f"{count} video{'er' if count != 1 else ''} på GAHKFlix er ikke udgivet",
        body=f"Den første, {first.title} fra {first.uploaded_by.full_name}, slettes {_day(first)}.",
        url=reverse("gahkflix:drafts"),
        expires_at=min(timezone.now() + timedelta(days=7), _end_of(first)),
    )


def draft_expiring(video: Video) -> None:
    """The day before a draft is deleted: its uploader, and the administrators."""
    notify(
        [video.uploaded_by_id],
        category=categories.GAHKFLIX_UPLOADS,
        title=f"{video.title} slettes i nat",
        body="Kladden er ikke udgivet og slettes med alle sine filer. Udgiv den i dag, hvis den skal blive.",
        url=_edit_url(video),
        importance=Importance.HOEJ,
        expires_at=_end_of(video),
    )
    notify(
        access.administrators(),
        category=categories.GAHKFLIX_DRAFTS,
        title=f"Kladden {video.title} slettes i nat",
        body=f"{video.uploaded_by.full_name} har ikke udgivet den.",
        url=_edit_url(video),
        importance=Importance.HOEJ,
        exclude=video.uploaded_by_id,
        expires_at=_end_of(video),
    )
