"""GAHKFlix's pages, its file routes and the JSON the player and the editors talk to.

EVERY FILE GOES THROUGH A VIEW HERE. Pictures, streams and originals are all looked up by the video
they belong to, checked against access.can_see, and only then served from the local cache or
redirected to a short-lived signed URL — never a bucket URL rendered into a page (storage.py).
"""

import base64
import json
import logging
import math
import mimetypes
import zipfile
import zlib
from datetime import timedelta
from io import BytesIO
from typing import Any

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Prefetch, Q, QuerySet
from django.db.models.functions import Lower
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
    JsonResponse,
)
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.views.decorators.http import require_GET, require_POST

from core.downloads import content_disposition
from core.media import REDIRECT_CACHE_CONTROL
from residents.models import Resident
from residents.permissions import current_resident

from . import access, cache, dating, encoding, services, subtitle_files
from .forms import (
    DeletionRequestForm,
    SeriesForm,
    SubtitleLanguageForm,
    SubtitleUploadForm,
    VideoDetailsForm,
    VoteForm,
)
from .models import (
    MAX_DRAFTS,
    PART_MAX,
    CastMember,
    ChangeRequest,
    FileState,
    PremiereBlur,
    Series,
    Tag,
    Video,
    VideoEvent,
    VideoFile,
    VideoFrame,
    VideoSubtitle,
    ViewEvent,
    key_of,
    roman,
)
from .storage import STREAM_URL_TTL, get_video_storage, presigned_post, signed_url, stored_size
from .subtitle_files import subtitle_label as _subtitle_label
from .templatetags.gahkflix import picture_url
from .uploads import UploadTicket, max_upload_bytes

logger = logging.getLogger(__name__)

# A picture's URL carries its key (?v=…), and a key never changes meaning, so the browser may keep it.
PICTURE_CACHE_CONTROL = "private, max-age=604800"
ROW_LENGTH = 20
# How far back the upload page lists the uploader's published videos.
RECENT_UPLOADS = timedelta(days=7)
# Each picture kind: (what it is called in a label, "the new …" proposed, "the …" changed).
PICTURES = {
    "thumbnail": ("Miniature", "Den nye miniature", "Miniaturen"),
    "banner": ("Banner", "Det nye banner", "Banneret"),
}
# How many of the thumbnails and the banners a video had before the edit page offers to bring back;
# the history has every one.
PAST_PICTURES_SHOWN = 6


def _json_body(request: HttpRequest) -> dict[str, Any]:
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({"error": message}, status=status)


def _visible_video(request: HttpRequest, pk: int) -> Video:
    """The video, or a 404 — also for one the reader may not see, so its existence stays private."""
    video = get_object_or_404(Video.objects.select_related("file", "series", "uploaded_by"), pk=pk)
    if not access.can_see(request, video):
        raise Http404("no such video")
    return video


def _with_progress(request: HttpRequest, videos: list[Video]) -> list[Video]:
    progress = services.progress_by_video(current_resident(request), videos)
    for video in videos:
        video.progress = progress.get(video.pk)  # type: ignore[attr-defined]
    return videos


def _base_context(request: HttpRequest) -> dict[str, Any]:
    resident = current_resident(request)
    return {
        "is_administrator": access.is_administrator(request),
        "limited_rollout": access.gate.is_limited(),
        "open_requests": (
            ChangeRequest.objects.filter(state=ChangeRequest.State.OPEN)
            .exclude(requested_by=resident)
            .exclude(votes__voter=resident)
            .count()
            if access.is_administrator(request)
            else 0
        ),
    }


def _render(request: HttpRequest, template: str, context: dict[str, Any] | None = None) -> HttpResponse:
    return render(request, template, {**_base_context(request), **(context or {})})


# --- Browsing -----------------------------------------------------------------------------------


@access.access_required
def home(request: HttpRequest) -> HttpResponse:
    resident = current_resident(request)
    newest = list(services.released().order_by(*services.newest_first())[:ROW_LENGTH])
    trending = services.trending()
    series = list(services.series_with_episodes().order_by(Lower("title"))[:ROW_LENGTH])
    rows: list[dict[str, Any]] = []
    if resume := services.continue_watching(resident):
        rows.append({"title": "Fortsæt med at se", "videos": resume, "resume": True})
    if upcoming := services.upcoming()[:ROW_LENGTH]:
        rows.append({"title": "Kommer snart", "videos": upcoming})
    if trending:
        rows.append({"title": "Top 10 på GAHKFlix lige nu", "videos": trending, "ranked": True})
    if newest:
        rows.append({"title": "Nyeste", "videos": newest})
    for tag, videos in services.tag_rows():
        rows.append(
            {"title": f"#{tag.name}", "videos": videos, "url": reverse("gahkflix:tag", args=[tag.name])}
        )
    for row in rows:
        _with_progress(request, row["videos"])
    return _render(
        request,
        "gahkflix/home.html",
        {
            "hero": services.hero(trending or newest),
            "rows": rows,
            "series": series,
            "covers": services.covers(series),
        },
    )


@access.access_required
def series_list(request: HttpRequest) -> HttpResponse:
    series = list(services.series_with_episodes())
    counts = services.episode_counts(series)
    for show in series:
        show.n = counts.get(show.pk, 0)  # type: ignore[attr-defined]  # the card's "N afsnit"
    own_empty = Series.objects.filter(created_by=current_resident(request)).exclude(
        pk__in=[s.pk for s in series]
    )
    return _render(
        request,
        "gahkflix/series_list.html",
        {"series": series, "covers": services.covers(series), "own_empty": own_empty},
    )


@access.access_required
def series_detail(request: HttpRequest, pk: int) -> HttpResponse:
    series = get_object_or_404(Series, pk=pk)
    seasons = services.episodes(series)
    for _season, videos in seasons:
        _with_progress(request, videos)
    return _render(
        request,
        "gahkflix/series_detail.html",
        {
            "series": series,
            "seasons": seasons,
            "cover": services.series_cover(series),
            "can_edit": access.can_edit_series(request, series),
            "can_delete": access.can_delete_series(request, series),
            "open_edit": services.open_request(series, ChangeRequest.Kind.EDIT),
        },
    )


@access.access_required
def series_create(request: HttpRequest) -> HttpResponse:
    """A new series. The edit page's dialog asks for JSON (`?format=json`) and picks the series
    itself; coming from a page of its own, the edit page is sent back with it picked (`?serie=`)."""
    form = SeriesForm(request.POST or None)
    wants_json = request.GET.get("format") == "json"
    if request.method == "POST" and form.is_valid():
        series = form.save(commit=False)
        series.created_by = current_resident(request)
        series.save()
        if wants_json:
            return JsonResponse({"id": series.pk, "title": series.title}, status=201)
        back = request.POST.get("next", "")
        if back.startswith(reverse("gahkflix:home")):
            messages.success(request, f"Serien {series.title} er oprettet og valgt herunder. Husk at gemme.")
            return redirect(f"{back}?{urlencode({'serie': series.pk})}")
        messages.success(
            request, f"Serien {series.title} er oprettet. Læg dine videoer i den fra deres redigeringsside."
        )
        return redirect("gahkflix:series", series.pk)
    if wants_json:
        errors = " ".join(str(message) for field in form.errors.values() for message in field)
        return JsonResponse({"error": errors or "Serien kunne ikke oprettes."}, status=400)
    return _render(request, "gahkflix/series_form.html", {"form": form, "next": request.GET.get("next", "")})


@access.access_required
def series_edit(request: HttpRequest, pk: int) -> HttpResponse:
    series = get_object_or_404(Series, pk=pk)
    if not access.can_edit_series(request, series):
        raise PermissionDenied
    needs_approval = access.series_edit_needs_approval(series)
    form = SeriesForm(request.POST or None, instance=Series.objects.get(pk=pk))
    if request.method == "POST" and form.is_valid():
        try:
            outcome = services.edit_series(
                series,
                {
                    "title": form.cleaned_data["title"],
                    "description": form.cleaned_data["description"].strip(),
                },
                current_resident(request),
                needs_approval=needs_approval,
            )
        except ValidationError as exc:
            for message in exc.messages:
                messages.error(request, message)
        else:
            _report(request, outcome)
            return redirect("gahkflix:series", series.pk)
    return _render(
        request,
        "gahkflix/series_form.html",
        {"form": form, "series": series, "needs_approval": needs_approval},
    )


@access.access_required
@require_POST
def series_delete(request: HttpRequest, pk: int) -> HttpResponse:
    series = get_object_or_404(Series, pk=pk)
    if not access.can_delete_series(request, series):
        messages.error(request, "En serie kan kun slettes, når der ingen videoer er i den.")
        return redirect("gahkflix:series", series.pk)
    series.delete()
    messages.success(request, "Serien er slettet.")
    return redirect("gahkflix:series_list")


@access.access_required
def timeline(request: HttpRequest) -> HttpResponse:
    years = services.timeline()
    for _year, months in years:
        for _month, videos in months:
            _with_progress(request, videos)
    return _render(request, "gahkflix/timeline.html", {"years": years})


@access.access_required
def search(request: HttpRequest) -> HttpResponse:
    query = request.GET.get("q", "").strip()[:100]
    context: dict[str, Any] = {"query": query}
    if query:
        context["videos"] = _with_progress(request, list(services.search(query)[:60]))
        context["series"] = list(
            services.series_with_episodes().filter(
                Q(title__icontains=query) | Q(description__icontains=query)
            )[:12]
        )
        context["covers"] = services.covers(context["series"])
        context["people"] = _people_matching(query)
    template = "gahkflix/_search_results.html" if request.GET.get("partial") else "gahkflix/search.html"
    return _render(request, template, context)


def _people_matching(query: str) -> list[dict[str, Any]]:
    """Credited people whose name matches: residents first, then external names."""
    credits = CastMember.objects.filter(video__in=Video.objects.released())
    people: list[dict[str, Any]] = []
    residents = Resident.objects.filter(pk__in=credits.exclude(resident=None).values("resident_id"))
    for word in query.split()[:4]:
        residents = residents.filter(Q(first_name__icontains=word) | Q(last_name__icontains=word))
    for resident in residents.order_by("first_name", "last_name")[:12]:
        people.append(
            {
                "name": resident.full_name,
                "url": reverse("gahkflix:cast", args=[resident.pk]),
                "resident": resident,
            }
        )
    names = credits.filter(resident=None, name__icontains=query).values_list("name", flat=True).distinct()
    for name in sorted(set(names), key=str.lower)[:12]:
        people.append({"name": name, "url": f"{reverse('gahkflix:cast_name')}?{urlencode({'navn': name})}"})
    return people


@access.access_required
def tag(request: HttpRequest, name: str) -> HttpResponse:
    tag = get_object_or_404(Tag, name__iexact=name)
    videos = _with_progress(
        request, list(services.released().filter(tags=tag).order_by(*services.sort_date_ordering()))
    )
    return _render(request, "gahkflix/grid.html", {"title": f"#{tag.name}", "videos": videos})


@access.access_required
def cast(request: HttpRequest, pk: int) -> HttpResponse:
    person = get_object_or_404(Resident, pk=pk)
    credits = services.credits_of(person).order_by(*services.sort_date_ordering())
    return _render(
        request,
        "gahkflix/grid.html",
        {
            "title": person.full_name,
            "person": person,
            "videos": _with_progress(request, list(credits)),
            "roles": _roles_by_video(CastMember.objects.filter(resident=person)),
        },
    )


@access.access_required
def cast_name(request: HttpRequest) -> HttpResponse:
    name = request.GET.get("navn", "").strip()
    if not name:
        raise Http404("no name")
    credits = list(services.credits_named(name).order_by(*services.sort_date_ordering()))
    if not credits:
        raise Http404("nobody by that name")
    return _render(
        request,
        "gahkflix/grid.html",
        {
            "title": name,
            "external": True,
            "videos": _with_progress(request, credits),
            "roles": _roles_by_video(CastMember.objects.filter(resident=None, name__iexact=name)),
        },
    )


def _roles_by_video(credits: QuerySet[CastMember]) -> dict[int, str]:
    return {credit.video_id: credit.role for credit in credits if credit.role}


def _with_latest_file(videos: QuerySet[Video]) -> list[Video]:
    """The videos, each with `latest_file`: its newest upload, which says whether it is processing."""
    rows: list[Video] = list(
        videos.select_related("file", "series").prefetch_related(Prefetch("files", to_attr="all_files"))
    )
    for video in rows:
        files = getattr(video, "all_files", [])
        video.latest_file = files[0] if files else None  # type: ignore[attr-defined]
    return rows


@access.access_required
def mine(request: HttpRequest) -> HttpResponse:
    resident = current_resident(request)
    videos = _with_latest_file(Video.objects.filter(uploaded_by=resident).order_by("-created_at"))
    drafts: list[Video] = []
    upcoming: list[Video] = []
    live: list[Video] = []
    binned: list[Video] = []
    for video in videos:
        if video.is_binned:
            binned.append(video)
        elif video.is_draft:
            drafts.append(video)
        else:
            (upcoming if video.is_upcoming else live).append(video)
    if request.GET.get("partial") == "drafts":
        # The drafts alone, which the page fetches again while any of them is processed (gahkflix.ts).
        return render(request, "gahkflix/_draft_list.html", {"drafts": drafts})
    upcoming.sort(key=lambda video: video.premiere_at)  # type: ignore[arg-type, return-value]
    requests = ChangeRequest.objects.filter(requested_by=resident).select_related("video", "series")[:20]
    return _render(
        request,
        "gahkflix/mine.html",
        {
            "drafts": drafts,
            "upcoming": upcoming,
            "live": _with_progress(request, live),
            "binned": binned,
            "requests": requests,
            "max_drafts": MAX_DRAFTS,
        },
    )


# --- One video ----------------------------------------------------------------------------------


@access.access_required
def detail(request: HttpRequest, pk: int) -> HttpResponse:
    video = _visible_video(request, pk)
    resident = current_resident(request)
    if video.file is not None:
        services.fill_rendition_sizes(video.file)
    counts = services.view_counts([video]).get(video.pk, (0, 0))
    seasons = services.episodes(video.series) if video.series_id and video.series else []
    for _season, episodes in seasons:
        _with_progress(request, episodes)
    return _render(
        request,
        "gahkflix/detail.html",
        {
            "video": video,
            "cast": video.cast.select_related("resident"),
            "tags": video.tags.all(),
            "views": counts[0],
            "viewers": counts[1],
            "resume_at": services.resume_position(video, resident),
            "seasons": seasons,
            "similar": _with_progress(request, services.similar(video)),
            "stats": services.view_stats(video) if access.can_view_stats(request, video) else None,
            "can_edit": access.can_edit(request, video),
            "can_restore": access.can_restore(request, video),
            "can_view_history": access.can_view_history(request, video),
            "can_download": access.can_download(request, video),
            "subtitle_count": video.file.subtitles.count() if video.file else 0,
            # Opened before its premiere only because the reader is in it (the page says so).
            "cast_preview": not access.can_edit(request, video)
            and access.can_preview_as_cast(request, video),
        },
    )


QUALITY_LABELS = {"fullhd": "Full HD", "hd": "HD"}


def _subtitle_tracks(video_file: VideoFile, video: Video) -> list[dict[str, Any]]:
    return [
        {
            "id": track.pk,
            "label": _subtitle_label(track, number),
            "language": track.language,
            "url": reverse("gahkflix:subtitles", args=[video.pk, track.pk]),
            "default": track.is_default,
            "forced": track.is_forced,
        }
        for number, track in enumerate(video_file.subtitles.all(), start=1)
    ]


UP_NEXT_DESCRIPTION = 200


def _up_next(following: Video | None) -> dict[str, Any] | None:
    """The end card's video: what it is, and a picture of it."""
    if following is None:
        return None
    description = following.description
    if len(description) > UP_NEXT_DESCRIPTION:
        description = description[:UP_NEXT_DESCRIPTION].rsplit(" ", 1)[0] + " …"
    label = ""
    if following.series:
        label = " · ".join(filter(None, [following.series.title, following.episode_label]))
    return {
        "url": reverse("gahkflix:play", args=[following.pk]),
        "title": following.title,
        "kind": "episode" if following.series else "film",
        "label": label,
        "description": description,
        "image": picture_url(following, "banner") or picture_url(following, "thumbnail"),
    }


def _player_config(video: Video, start_at: float, resident: Resident) -> dict[str, Any]:
    """Everything the player needs for one film: the play page renders it, the overlay fetches it."""
    assert video.file is not None  # noqa: S101  # nosec B101 — play() checks
    play_url = reverse("gahkflix:play", args=[video.pk])
    if video.series:
        title = f"{video.series.title} · {video.episode_label}" if video.episode_label else video.series.title
        subtitle = video.title
    else:
        title, subtitle = video.title, ""
    return {
        "title": title,
        "subtitle": subtitle,
        "streams": {q: reverse("gahkflix:stream", args=[video.pk, q]) for q in video.file.qualities},
        "qualityLabels": QUALITY_LABELS,
        "subtitles": _subtitle_tracks(video.file, video),
        "startAt": start_at,
        "viewUrl": reverse("gahkflix:record_view", args=[video.pk]),
        "positionUrl": reverse("gahkflix:position", args=[video.pk]),
        "playUrl": play_url,
        "backUrl": reverse("gahkflix:detail", args=[video.pk]),
        "next": _up_next(services.up_next(video, resident)),
    }


@access.access_required
def play(request: HttpRequest, pk: int) -> HttpResponse:
    """The player. As a page for a link opened directly; as JSON (`?format=json`) for the player that
    opens over the page the reader clicked "Afspil" on — which is what lets the intro start with
    sound, because a browser only allows that inside the click that asked for it."""
    video = _visible_video(request, pk)
    wants_json = request.GET.get("format") == "json"
    if video.file is None:
        if wants_json:
            return _error("Videoen er ikke færdigbehandlet endnu.", 409)
        messages.error(request, "Videoen er ikke færdigbehandlet endnu.")
        return redirect("gahkflix:detail", video.pk)
    start = request.GET.get("t", "")
    resident = current_resident(request)
    resume = services.resume_position(video, resident)
    config = _player_config(
        video, float(start) if start.replace(".", "", 1).isdecimal() else resume, resident
    )
    # Opened in the player: a viewing for the statistics, which the player reports on. A draft's or an
    # upcoming premiere's uploader trying it out is not one.
    config["viewing"] = services.open_viewing(video, resident).pk if video.is_released else None
    if wants_json:
        return JsonResponse(config)
    return _render(request, "gahkflix/play.html", {"video": video, "player": config})


def _serve(
    key: str,
    *,
    content_type: str,
    attachment: str = "",
    expire: int | None = None,
    cache_control: str = REDIRECT_CACHE_CONTROL,
) -> HttpResponseBase:
    parameters = {"ResponseContentType": content_type}
    if attachment:
        parameters["ResponseContentDisposition"] = content_disposition(attachment)
    target = signed_url(key, expire=expire, parameters=parameters)
    if target is not None:
        response = HttpResponseRedirect(target)
        response.headers["Cache-Control"] = cache_control
        response.headers["Vary"] = "Cookie"
        return response
    storage = get_video_storage()
    try:
        handle = storage.open(key, "rb")
    except (FileNotFoundError, OSError) as exc:
        raise Http404("file not found") from exc
    if attachment:
        return FileResponse(handle, as_attachment=True, filename=attachment, content_type=content_type)
    served = FileResponse(handle, content_type=content_type)
    if cache_control == "no-store":  # served from here (no bucket): not kept either
        served.headers["Cache-Control"] = cache_control
    return served


@access.access_required
def stream(request: HttpRequest, pk: int, quality: str) -> HttpResponseBase:
    video = _visible_video(request, pk)
    field = {"fullhd": "full_hd", "hd": "hd"}.get(quality)
    if video.file is None or field is None or not getattr(video.file, field):
        raise Http404("no such rendition")
    return _serve(
        key_of(getattr(video.file, field)),
        content_type="video/mp4",
        expire=STREAM_URL_TTL,
        cache_control=_uncached_for_cast(request, video, REDIRECT_CACHE_CONTROL),
    )


@access.access_required
def subtitles(request: HttpRequest, pk: int, track: int) -> HttpResponseBase:
    """A subtitle track, from here rather than redirected to the bucket: a browser reads a <track> only
    from the page's own origin (or with CORS the bucket does not send), and the files are small."""
    video = _visible_video(request, pk)
    if video.file is None:
        raise Http404("no file")
    subtitle = get_object_or_404(VideoSubtitle, pk=track, file=video.file)
    try:
        with get_video_storage().open(key_of(subtitle.track), "rb") as handle:
            body = handle.read()
    except (FileNotFoundError, OSError) as exc:
        raise Http404("subtitle file not found") from exc
    response = HttpResponse(body, content_type="text/vtt; charset=utf-8")
    response.headers["Cache-Control"] = _uncached_for_cast(request, video, "private, max-age=3600")
    return response


# What "Hent" offers: variant -> (field on VideoFile, label).
DOWNLOADS = {"hd": ("hd", "HD"), "fullhd": ("full_hd", "Full HD"), "original": ("original", "Original")}


def _download_name(title: str, label: str, extension: str = "mp4") -> str:
    """A title as a filename on any system: no separators or other characters Windows refuses."""
    safe = "".join(c for c in title if c.isprintable() and c not in '<>:"/\\|?*').strip(" .")
    return f"{safe or 'video'} ({label}).{extension}"


@access.access_required
def download(request: HttpRequest, pk: int, variant: str) -> HttpResponseBase:
    """A rendition or the original, to keep. Not for the cast watching a premiere early
    (access.can_download): they may stream it, as the page they may open says."""
    video = _visible_video(request, pk)
    if not access.can_download(request, video):
        raise Http404("no such download")
    if video.file is None or variant not in DOWNLOADS:
        raise Http404("no such download")
    field_name, label = DOWNLOADS[variant]
    field = getattr(video.file, field_name)
    if not field:
        raise Http404("no such rendition")
    if variant == "original":
        # The stored bytes as they were uploaded, whatever subtitles the video has: those are a ZIP
        # of their own (subtitle_zip).
        filename = video.file.original_name
        content_type = video.file.content_type or "application/octet-stream"
    else:
        if services.needs_embedding(video.file):
            return _subtitles_being_embedded(request, video)
        filename, content_type = _download_name(video.title, label), "video/mp4"
    return _serve(key_of(field), content_type=content_type, attachment=filename)


# How often a page waiting for the subtitles to be put into the video asks again, in seconds, and how
# long it waits before it sends the job once more, in case the one sent was lost.
EMBED_RETRY_SECONDS = 15
EMBED_RESEND_AFTER = 10 * 60


def _subtitles_being_embedded(request: HttpRequest, video: Video) -> HttpResponse:
    """A rendition whose subtitle tracks are still being put in (services.needs_embedding): never the
    file without them, but a page that says so and tries again by itself."""
    from django.core.cache import cache as django_cache

    from .tasks import embed_subtitles

    assert video.file is not None  # noqa: S101  # nosec B101 — download() checks
    if django_cache.add(f"gahkflix-embed-sent-{video.file.pk}", True, EMBED_RESEND_AFTER):
        embed_subtitles.delay(video.file.pk)
    response = _render(
        request,
        "gahkflix/embedding.html",
        {"video": video, "retry_seconds": EMBED_RETRY_SECONDS, "retry_url": request.get_full_path()},
    )
    response.status_code = 503
    response.headers["Retry-After"] = str(EMBED_RETRY_SECONDS)
    response.headers["Refresh"] = str(EMBED_RETRY_SECONDS)  # the page asks again by itself
    response.headers["Cache-Control"] = "no-store"
    return response


@access.access_required
def subtitle_zip(request: HttpRequest, pk: int) -> HttpResponseBase:
    """Every subtitle track of the video in one ZIP, beside the original (which is never wrapped in
    one): the files as they were uploaded where they were kept, else their WebVTT. Only for a video
    that has tracks: no empty ZIP."""
    video = _visible_video(request, pk)
    if not access.can_download(request, video) or video.file is None:
        raise Http404("no such download")
    tracks = list(video.file.subtitles.all())
    if not tracks:
        raise Http404("no subtitles")
    downloads = [
        subtitle_files.download_for(track, number, video.title) for number, track in enumerate(tracks, 1)
    ]
    names = subtitle_files.unique_names([download.filename for download in downloads])
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for track, download, name in zip(tracks, downloads, names, strict=True):
            archive.writestr(name, _subtitle_bytes(track, original=download.is_original))
    response = HttpResponse(buffer.getvalue(), content_type="application/zip")
    response.headers["Content-Disposition"] = content_disposition(
        _download_name(video.title, "undertekster", "zip")
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _subtitle_bytes(track: VideoSubtitle, *, original: bool) -> bytes:
    """The track's file as it was uploaded (`original`), or its WebVTT."""
    try:
        with get_video_storage().open(key_of(track.source if original else track.track), "rb") as handle:
            return handle.read()
    except (FileNotFoundError, OSError) as exc:
        raise Http404("subtitle file not found") from exc


def _uncached_for_cast(request: HttpRequest, video: Video, cache_control: str) -> str:
    """`cache_control`, or no-store for a reader who sees the video only as its cast before the
    premiere (access.sees_only_as_cast): turning that off holds from their next request."""
    return "no-store" if access.sees_only_as_cast(request, video) else cache_control


def _picture_response(key: str, cache_control: str = PICTURE_CACHE_CONTROL) -> HttpResponseBase:
    if not key:
        raise Http404("no picture")
    cached = cache.cached_picture(key)
    if cached is not None:
        try:
            body = cached.read_bytes()
        except OSError:
            pass
        else:
            response = HttpResponse(body, content_type=mimetypes.guess_type(key)[0] or "image/jpeg")
            response.headers["Cache-Control"] = cache_control
            response.headers["Vary"] = "Cookie"
            return response
    return _serve(
        key,
        content_type="image/jpeg",
        cache_control=REDIRECT_CACHE_CONTROL if cache_control == PICTURE_CACHE_CONTROL else cache_control,
    )


def _premiere_response(video: Video, level: str, *, cacheable: bool) -> HttpResponseBase:
    """The thumbnail as an upcoming premiere shows it: blurred as `level` says."""
    key = key_of(video.thumbnail)
    if level == PremiereBlur.NONE:
        return _picture_response(key, PICTURE_CACHE_CONTROL if cacheable else "no-store")
    if not key:
        raise Http404("no picture")
    data = None
    if (cached := cache.cached_picture(key)) is not None:
        try:
            data = cached.read_bytes()
        except OSError:
            pass  # swept meanwhile: from storage, as _picture_response does
    if data is None:
        try:
            with get_video_storage().open(key, "rb") as handle:
                data = handle.read()
        except OSError as exc:
            raise Http404("file not found") from exc
    response = HttpResponse(encoding.premiere_jpeg(data, level), content_type="image/jpeg")
    response.headers["Cache-Control"] = PICTURE_CACHE_CONTROL if cacheable else "no-store"
    response.headers["Vary"] = "Cookie"
    return response


@access.access_required
def picture(request: HttpRequest, pk: int, kind: str) -> HttpResponseBase:
    """A thumbnail or a banner. `?premiere=<blur>` asks for the thumbnail as an upcoming premiere
    shows it (picture_url adds it), which the uploader and the administrators may also ask for at
    any level to see what it looks like. Anybody else gets an upcoming premiere's thumbnail only as
    its uploader chose, and never its banner."""
    video = get_object_or_404(Video.objects.select_related("file", "series", "uploaded_by"), pk=pk)
    if kind not in PICTURES:
        raise Http404("no such picture")
    level = request.GET.get("premiere", "")
    if access.can_see(request, video):
        cached = not access.sees_only_as_cast(request, video)
        if kind == "thumbnail" and level in PremiereBlur.values:
            return _premiere_response(video, level, cacheable=cached)
        return _picture_response(
            key_of(getattr(video, kind)), PICTURE_CACHE_CONTROL if cached else "no-store"
        )
    if kind == "thumbnail" and access.can_see_premiere(video):
        # A URL that names the blur it gets may be kept; any other must not outlive the premiere.
        return _premiere_response(video, video.premiere_blur, cacheable=level == video.premiere_blur)
    raise Http404("no such video")


@access.access_required
def frame_image(request: HttpRequest, pk: int, frame: int) -> HttpResponseBase:
    video = _visible_video(request, pk)
    if not access.can_edit(request, video):
        raise Http404("no such frame")
    return _picture_response(key_of(get_object_or_404(VideoFrame, pk=frame, video=video).image))


def _viewing(request: HttpRequest, video: Video, data: dict[str, Any]) -> ViewEvent | None:
    """The viewing the player reports on (`viewing` in its config), if it is the reader's own."""
    pk = data.get("viewing")
    if not isinstance(pk, int) or isinstance(pk, bool):
        return None
    return ViewEvent.objects.filter(pk=pk, video=video, resident=current_resident(request)).first()


@access.access_required
@require_POST
def record_view(request: HttpRequest, pk: int) -> JsonResponse:
    video = _visible_video(request, pk)
    if not video.is_released:
        return JsonResponse({"counted": False})
    viewing = _viewing(request, video, _json_body(request))
    return JsonResponse({"counted": services.record_view(video, current_resident(request), viewing=viewing)})


@access.access_required
@require_POST
def save_position(request: HttpRequest, pk: int) -> JsonResponse:
    video = _visible_video(request, pk)
    data = _json_body(request)
    try:
        position = float(data.get("position", request.POST.get("position", 0)))
        watched = float(data.get("watched", 0) or 0)
    except (TypeError, ValueError):
        return _error("Ugyldig position.")
    if not all(math.isfinite(value) and value >= 0 for value in (position, watched)):
        return _error("Ugyldig position.")
    watch = services.save_position(
        video, current_resident(request), position, viewing=_viewing(request, video, data), watched=watched
    )
    return JsonResponse({"position": watch.position, "finished": watch.finished})


# --- Uploading ----------------------------------------------------------------------------------


def _upload_config(video: Video | None = None, *, drafts_left: int = 1) -> dict[str, Any]:
    return {
        "beginUrl": reverse("gahkflix:upload_begin"),
        "commitUrl": reverse("gahkflix:upload_commit"),
        "video": video.pk if video else None,
        "maxBytes": max_upload_bytes(),
        # How many files may be picked at once: a new version is one file, new videos one each up to
        # the limit on drafts (services.drafts_left).
        "maxFiles": 1 if video else drafts_left,
        "maxDrafts": MAX_DRAFTS,
    }


@access.access_required
def upload(request: HttpRequest) -> HttpResponse:
    resident = current_resident(request)
    # Shown first, so a video already uploaded is not uploaded again: every unpublished one (still
    # processing, or waiting to be finished), and those uploaded in the last week.
    recent = _with_latest_file(
        Video.objects.filter(uploaded_by=resident, deleted_at__isnull=True)
        .filter(Q(published_at__isnull=True) | Q(created_at__gt=timezone.now() - RECENT_UPLOADS))
        .order_by("-created_at")
    )
    if request.GET.get("partial") == "recent":
        # The list alone, which the page fetches again as files arrive and are processed (gahkflix.ts).
        return render(request, "gahkflix/_recent_list.html", {"recent": recent})
    drafts_left = services.drafts_left(resident)
    return _render(
        request,
        "gahkflix/upload.html",
        {
            "max_gb": max_upload_bytes() / 1024**3,
            "drafts_left": drafts_left,
            "draft_count": services.draft_count(resident),
            "max_drafts": MAX_DRAFTS,
            "upload_config": _upload_config(drafts_left=drafts_left),
            "recent": recent,
        },
    )


@access.access_required
@require_POST
def upload_begin(request: HttpRequest) -> JsonResponse:
    data = _json_body(request)
    resident = current_resident(request)
    video = None
    if data.get("video"):
        video = Video.objects.filter(pk=data["video"]).first()
        if video is None or not access.can_upload_revision(request, video):
            return _error("Du kan ikke uploade en ny version af den video.", 403)
    try:
        size = int(data.get("size", 0) or 0)
    except (TypeError, ValueError):
        return _error("Ugyldig filstørrelse.")
    try:
        ticket = services.begin_upload(
            resident,
            name=str(data.get("name", "")),
            size=size,
            content_type=str(data.get("type", "") or ""),
            fingerprint=str(data.get("fingerprint", "")),
            last_modified=str(data.get("lastModified", "") or ""),
            video=video,
        )
    except ValidationError as exc:
        return _error(" ".join(exc.messages), 409 if "allerede" in " ".join(exc.messages) else 400)
    policy = presigned_post(ticket.key, max_upload_bytes(), ticket.content_type)
    plan = (
        {"mode": "s3", "url": policy["url"], "fields": policy["fields"]}
        if policy is not None
        else {"mode": "direct", "url": reverse("gahkflix:upload_direct")}
    )
    return JsonResponse({"token": ticket.sign(), "upload": plan})


@access.access_required
@require_POST
def upload_direct(request: HttpRequest) -> JsonResponse:
    """The no-bucket path (the test suite): the file comes through Django. Refused when there is a
    bucket, or this would become the quiet way a 5 GB film goes through the app server after all."""
    if presigned_post("probe", 1, "") is not None:
        raise PermissionDenied("direct upload is only for local storage")
    ticket = UploadTicket.load(request.POST.get("token", ""))
    upload_file = request.FILES.get("file")
    if ticket is None or ticket.resident != current_resident(request).pk or upload_file is None:
        return _error("Ugyldig upload.")
    if (upload_file.size or 0) > max_upload_bytes():
        return _error("Videoen er for stor.")
    get_video_storage().save(ticket.key, upload_file)
    return JsonResponse({"ok": True})


@access.access_required
@require_POST
def upload_commit(request: HttpRequest) -> JsonResponse:
    ticket = UploadTicket.load(str(_json_body(request).get("token", "")))
    if ticket is None:
        return _error("Uploaden er udløbet eller ugyldig. Start forfra.")
    try:
        video = services.commit_upload(ticket, current_resident(request), stored_size(ticket.key))
    except ValidationError as exc:
        return _error(" ".join(exc.messages), 409)
    return JsonResponse({"ok": True, "editUrl": reverse("gahkflix:edit", args=[video.pk])}, status=201)


@access.access_required
def status(request: HttpRequest, pk: int) -> JsonResponse:
    """What the edit page polls while the file is processed, or new frames are drawn."""
    video = _visible_video(request, pk)
    if not access.can_edit(request, video):
        raise Http404("no such video")
    latest = video.files.order_by("-created_at", "-pk").first()
    return JsonResponse(
        {
            "state": latest.state if latest else "",
            "progress": latest.progress if latest else 0,
            "error": latest.error if latest else "",
            # While it waits its turn: how many go before it.
            "ahead": services.queue_ahead(latest) if latest and latest.state == FileState.QUEUED else 0,
            "live": video.file_id is not None,
            "frames": len(services.current_frames(video)),
            "batch": services.frame_batch(video),
        }
    )


# --- Editing ------------------------------------------------------------------------------------


def _episode_numbers(request: HttpRequest, video: Video) -> dict[str, list[dict[str, Any]]]:
    """Every series' seasons and episodes as numbers, for the pickers on the edit page — so the next
    free number is plain to see. A draft the reader may not see is listed as taken, untitled."""
    resident = current_resident(request)
    administrator = access.is_administrator(request)
    rows = (
        Video.objects.filter(series__isnull=False, deleted_at__isnull=True)
        .exclude(pk=video.pk)
        .values("series_id", "season", "episode", "part", "title", "published_at", "uploaded_by_id")
    )
    numbers: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        visible = row["published_at"] is not None or administrator or row["uploaded_by_id"] == resident.pk
        numbers.setdefault(str(row["series_id"]), []).append(
            {
                "season": row["season"],
                "episode": row["episode"],
                "part": row["part"],
                "title": row["title"] if visible else "Kladde",
            }
        )
    return numbers


def _editable(request: HttpRequest, pk: int) -> Video:
    video = _visible_video(request, pk)
    if not access.can_edit(request, video):
        raise PermissionDenied
    return video


def _report(request: HttpRequest, outcome: services.Outcome) -> None:
    if outcome.proposal is not None:
        messages.info(request, "Ændringen er sendt til godkendelse hos en anden administrator.")
    elif outcome.applied:
        messages.success(request, "Ændringerne er gemt.")
    else:
        messages.info(request, "Der var ingen ændringer at gemme.")
    for note in outcome.notes:
        messages.warning(request, note)


@access.access_required
def edit(request: HttpRequest, pk: int) -> HttpResponse:
    video = _editable(request, pk)
    if request.method == "POST":
        form = VideoDetailsForm(request.POST, video=video)
        if form.is_valid():
            try:
                outcome = services.edit_video(
                    video,
                    form.details(),
                    current_resident(request),
                    needs_approval=access.edit_needs_approval(video),
                )
            except ValidationError as exc:
                for message in exc.messages:
                    messages.error(request, message)
            else:
                _report(request, outcome)
                return redirect("gahkflix:edit", video.pk)
        return _edit_page(request, video, form)
    initial = services.snapshot(video)
    initial.update(VideoDetailsForm.release_initial(initial.pop("released_on"), initial.pop("premiere_at")))
    # The editors (gahkflix.ts) read and write these two as JSON in their hidden inputs.
    initial["cast"] = json.dumps(initial["cast"], ensure_ascii=False)
    initial["tags"] = json.dumps(initial["tags"], ensure_ascii=False)
    # A series just created on a page of its own (series_create), picked, to be saved with the rest.
    if (created := request.GET.get("serie", "")).isdecimal() and Series.objects.filter(pk=created).exists():
        initial["series"] = int(created)
    return _edit_page(request, video, VideoDetailsForm(initial=initial, video=video))


def _edit_page(request: HttpRequest, video: Video, form: VideoDetailsForm) -> HttpResponse:
    latest = video.files.order_by("-created_at", "-pk").first()
    now = timezone.now()
    return _render(
        request,
        "gahkflix/edit.html",
        {
            "video": video,
            "form": form,
            "latest_file": latest,
            "frames": services.current_frames(video),
            "needs_approval": access.edit_needs_approval(video),
            "open_edit": services.open_request(video, ChangeRequest.Kind.EDIT),
            "open_delete": services.open_request(video, ChangeRequest.Kind.DELETE),
            "missing": services.missing_for_publishing(video) if video.is_draft else [],
            # What the details sent with "Udgiv" cannot fix: the button waits for it.
            "publish_blocked": bool(services.missing_for_publishing(video, details=False)),
            "past_pictures": [
                picture
                for kind in PICTURES
                for picture in services.past_pictures(video, kind)[:PAST_PICTURES_SHOWN]
            ],
            "can_upload_revision": access.can_upload_revision(request, video),
            "can_unpublish": access.can_unpublish(request, video),
            "can_delete": access.can_delete_directly(request, video),
            "can_request_deletion": access.can_request_deletion(request, video),
            "days_left": {"edit": max(0, (video.edit_window_ends - now).days)},
            "processing": latest is not None and latest.is_pending,
            "episode_numbers": _episode_numbers(request, video),
            "upload_config": _upload_config(video),
            "max_gb": max_upload_bytes() / 1024**3,
            "subtitle_form": SubtitleUploadForm(),
            "subtitle_tracks": [
                {
                    "track": track,
                    "label": _subtitle_label(track, number),
                    "download": subtitle_files.download_for(track, number, video.title),
                }
                for number, track in enumerate(video.file.subtitles.all() if video.file else [], start=1)
            ],
            "subtitle_max_mb": settings.GAHKFLIX_SUBTITLE_MAX_MB,
            "subtitle_pending": _pending_subtitle(request, video),
            "subtitle_language_form": SubtitleLanguageForm(),
        },
    )


SUBTITLES_ANCHOR = "#undertekster"
# Said after "added", by where the language was found.
SUBTITLE_LANGUAGE_FOUND = {
    "file": " Sproget står i filen.",
    "filename": " Sproget står i filnavnet.",
    "editor": "",
}


def _pending_key(video: Video) -> str:
    return f"gahkflix-subtitle-pending-{video.pk}"


def _pending_subtitle(request: HttpRequest, video: Video) -> dict[str, str] | None:
    """The uploaded subtitle file of this video that waits for the editor to say its language: its
    "name", "title" and, compressed, its "webvtt" (subtitle_upload). None when there is none."""
    pending = request.session.get(_pending_key(video))
    return pending if isinstance(pending, dict) else None


@access.access_required
@require_POST
def subtitle_upload(request: HttpRequest, pk: int) -> HttpResponse:
    """An SRT, WebVTT or TTML file as one more subtitle track of the video (services.add_subtitle), in
    the language found in the file or its name (subtitle_files.detect_language). When neither says it,
    the file is read and kept in the session, and the edit page asks the editor for the language
    (subtitle_language): they are asked only then, and need not upload the file again."""
    video = _editable(request, pk)
    form = SubtitleUploadForm(request.POST, request.FILES)
    target = f"{reverse('gahkflix:edit', args=[video.pk])}{SUBTITLES_ANCHOR}"
    if not form.is_valid():
        for errors in form.errors.values():
            for message in errors:
                messages.error(request, str(message))
        return redirect(target)
    request.session.pop(_pending_key(video), None)  # a new file replaces one still waiting
    try:
        upload = subtitle_files.read_upload(form.cleaned_data["file"])
        if upload.language is None:
            request.session[_pending_key(video)] = {
                "name": (form.cleaned_data["file"].name or "")[:200],
                "title": form.cleaned_data["title"],
                "webvtt": _pack(upload.webvtt.encode()),
                "source": _pack(upload.data),
            }
            return redirect(target)
        _add_subtitle(
            request,
            video,
            upload.webvtt,
            *upload.language,
            form.cleaned_data["title"],
            source=upload.data,
            source_name=upload.name,
        )
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
    return redirect(target)


def _pack(data: bytes) -> str:
    """Bytes as the session keeps them: compressed, as text."""
    return base64.b64encode(zlib.compress(data)).decode()


def _unpack(text: str) -> bytes:
    return zlib.decompress(base64.b64decode(text))


def _add_subtitle(
    request: HttpRequest,
    video: Video,
    webvtt: str,
    language: str,
    found_in: str,
    title: str,
    *,
    source: bytes | None,
    source_name: str,
) -> None:
    subtitle = services.add_subtitle(
        video, webvtt, language, title, current_resident(request), source=source, source_name=source_name
    )
    label = _subtitle_label(subtitle, subtitle.position + 1)
    messages.success(request, f"Underteksterne »{label}« er tilføjet.{SUBTITLE_LANGUAGE_FOUND[found_in]}")


@access.access_required
@require_POST
def subtitle_language(request: HttpRequest, pk: int) -> HttpResponse:
    """The language of the uploaded file that did not say it (subtitle_upload), and so the track
    added; or, with "cancel", the file dropped."""
    video = _editable(request, pk)
    target = f"{reverse('gahkflix:edit', args=[video.pk])}{SUBTITLES_ANCHOR}"
    pending = _pending_subtitle(request, video)
    if pending is None:
        messages.error(request, "Undertekstfilen er ikke gemt længere. Upload den igen.")
        return redirect(target)
    if "cancel" in request.POST:
        request.session.pop(_pending_key(video), None)
        return redirect(target)
    form = SubtitleLanguageForm(request.POST)
    if not form.is_valid():
        for errors in form.errors.values():
            for message in errors:
                messages.error(request, str(message))
        return redirect(target)
    try:
        webvtt = _unpack(pending["webvtt"]).decode()
        # A file left waiting by a page from before the original was kept has none.
        source = _unpack(pending["source"]) if "source" in pending else None
        _add_subtitle(
            request,
            video,
            webvtt,
            form.cleaned_data["language"],
            "editor",
            pending["title"],
            source=source,
            source_name=pending["name"],
        )
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
        return redirect(target)
    request.session.pop(_pending_key(video), None)
    return redirect(target)


@access.access_required
@require_GET
def subtitle_file(request: HttpRequest, pk: int, track: int) -> HttpResponseBase:
    """One track to download, for its editors: the file as it was uploaded, byte for byte, under its
    own name; or, where that was not kept, its WebVTT, named as converted (subtitle_files.download_for)."""
    video = _editable(request, pk)
    if video.file is None:
        raise Http404("no file")
    tracks = list(video.file.subtitles.all())
    number, subtitle = next(
        ((number, t) for number, t in enumerate(tracks, start=1) if t.pk == track), (0, None)
    )
    if subtitle is None:
        raise Http404("no such track")
    download = subtitle_files.download_for(subtitle, number, video.title)
    body = _subtitle_bytes(subtitle, original=download.is_original)
    content_type = subtitle_files.content_type(download.filename) if download.is_original else "text/vtt"
    response = HttpResponse(body, content_type=content_type)
    response.headers["Content-Disposition"] = content_disposition(download.filename)
    response.headers["Cache-Control"] = "no-store"
    return response


@access.access_required
@require_POST
def subtitle_delete(request: HttpRequest, pk: int, track: int) -> HttpResponse:
    """Take an uploaded subtitle track away again."""
    video = _editable(request, pk)
    if video.file is None:
        raise Http404("no file")
    subtitle = get_object_or_404(VideoSubtitle, pk=track, file=video.file)
    label = _subtitle_label(subtitle, subtitle.position + 1)
    try:
        services.remove_subtitle(video, subtitle, current_resident(request))
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
    else:
        messages.success(request, f"Underteksterne »{label}« er slettet.")
    return redirect(f"{reverse('gahkflix:edit', args=[video.pk])}{SUBTITLES_ANCHOR}")


@access.access_required
@require_POST
def choose_picture(request: HttpRequest, pk: int) -> HttpResponse:
    """Use a frame, a moment picked in the player, an uploaded picture or one the video had before
    as the thumbnail or the banner."""
    video = _editable(request, pk)
    kind = request.POST.get("kind", "")
    if kind not in PICTURES:
        return HttpResponseBadRequest("unknown picture")
    frame = None
    origin = ""
    try:
        if frame_id := request.POST.get("frame", ""):
            frame = get_object_or_404(
                VideoFrame, pk=int(frame_id) if frame_id.isdecimal() else 0, video=video
            )
            data = services.picture_from_frame(frame, kind)
        elif (at := request.POST.get("at", "")) and at.replace(".", "", 1).isdecimal():
            # A moment the uploader picked in the player themselves.
            data = services.picture_at(video, float(at), kind)
        elif (upload_file := request.FILES.get("picture")) is not None:
            data = services.picture_from_upload(upload_file, kind)
        elif ref := request.POST.get("previous", ""):
            # One the video had before, as its history names it.
            earlier = services.past_picture(video, kind, ref)
            data, origin = services.copy_of(earlier), earlier.origin
            frame = (
                VideoFrame.objects.filter(pk=earlier.frame, video=video).first() if earlier.frame else None
            )
        else:
            messages.error(request, "Vælg et billede.")
            return redirect("gahkflix:edit", video.pk)
        key = services.store_picture(video, kind, data)
        outcome = services.set_picture(
            video,
            kind,
            key,
            frame,
            current_resident(request),
            needs_approval=access.edit_needs_approval(video),
            origin=origin,
        )
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
        return redirect("gahkflix:edit", video.pk)
    if outcome.proposal is not None:
        messages.info(request, f"{PICTURES[kind][1]} er sendt til godkendelse.")
    elif origin:
        messages.success(request, f"{PICTURES[kind][2]} er sat tilbage til et tidligere billede.")
    else:
        messages.success(request, f"{PICTURES[kind][2]} er skiftet.")
    return redirect(f"{reverse('gahkflix:edit', args=[video.pk])}#billeder")


@access.access_required
@require_POST
def new_frames(request: HttpRequest, pk: int) -> HttpResponse:
    """Ten new frames to pick from, drawn by the worker. The edit page asks for JSON (`?format=json`):
    the batch there is now, to wait for the next one and swap it in without reloading."""
    video = _editable(request, pk)
    wants_json = request.GET.get("format") == "json"
    if video.file is None:
        if wants_json:
            return _error("Videoen er ikke færdigbehandlet endnu.", 409)
        messages.error(request, "Videoen er ikke færdigbehandlet endnu.")
        return redirect(f"{reverse('gahkflix:edit', args=[video.pk])}#billeder")
    from .tasks import redraw_frames

    batch = services.frame_batch(video)
    redraw_frames.delay(video.pk)
    if wants_json:
        return JsonResponse({"batch": batch})
    messages.info(
        request, "Der tages 10 nye billeder fra videoen. Genindlæs siden om et øjeblik for at se dem."
    )
    return redirect(f"{reverse('gahkflix:edit', args=[video.pk])}#billeder")


@access.access_required
@require_POST
def publish(request: HttpRequest, pk: int) -> HttpResponse:
    """Publish a draft. The edit page sends its details along (the button belongs to that form), and
    what is typed there is saved first: a draft is never published under what it said before."""
    video = _editable(request, pk)
    if not video.is_draft:
        return redirect("gahkflix:detail", video.pk)
    resident = current_resident(request)
    if "title" in request.POST:
        form = VideoDetailsForm(request.POST, video=video, publishing=True)
        if not form.is_valid():
            return _edit_page(request, video, form)
        try:
            saved = services.edit_video(
                video, form.details(), resident, needs_approval=access.edit_needs_approval(video)
            )
        except ValidationError as exc:
            for message in exc.messages:
                messages.error(request, message)
            return _edit_page(request, video, form)
        for note in saved.notes:
            messages.warning(request, note)
        video.refresh_from_db()
    try:
        services.publish(video, resident)
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
        return redirect("gahkflix:edit", video.pk)
    if video.is_upcoming:
        messages.success(
            request,
            f"{video.title} er udgivet og har premiere {video.premiere_label}. Indtil da kan alle se titlen, "
            "tidspunktet og miniaturen, men kun du og administratorerne"
            f"{' og de medvirkende' if video.cast_may_preview else ''} kan åbne den.",
        )
    else:
        messages.success(request, f"{video.title} er udgivet.")
    return redirect("gahkflix:detail", video.pk)


@access.access_required
@require_POST
def unpublish(request: HttpRequest, pk: int) -> HttpResponse:
    """Make a video a draft again: an upcoming premiere, or one out for less than a day."""
    video = _editable(request, pk)
    if not access.can_unpublish(request, video):
        messages.error(
            request, "Videoen har været ude i mere end et døgn og kan ikke gøres til en kladde igen."
        )
        return redirect("gahkflix:edit", video.pk)
    services.unpublish(video, current_resident(request))
    messages.success(
        request,
        f"{video.title} er en kladde igen: kun du og administratorerne kan se den. Udgiv den, når den er klar.",
    )
    return redirect("gahkflix:edit", video.pk)


# --- History ------------------------------------------------------------------------------------


def _change_rows(
    event: VideoEvent, series_names: dict[int, str], in_use: dict[str, set[str]] | None
) -> list[dict[str, Any]]:
    """What a line of history changed, as rows of (what, before, after). A picture other than the
    one in use now (services.pictures_in_use) can be brought back from its row, by a reader who may
    edit the video (`in_use` given)."""
    rows: list[dict[str, Any]] = []
    for key, entry in event.changes.items():
        if not isinstance(entry, dict) or "after" not in entry:
            continue  # what the line says about itself: the file, the error
        if key in PICTURES:
            sides = {picture.side: picture for picture in services.pictures_named(event, key)}
            rows.append(
                {
                    "label": DETAIL_LABELS[key],
                    "picture": True,
                    "before": sides.get("before"),
                    "after": sides.get("after"),
                    "restorable": [
                        side
                        for side, picture in sides.items()
                        if in_use is not None and picture.origin not in in_use[key]
                    ],
                }
            )
            continue
        rows.append(
            {
                "label": DETAIL_LABELS.get(key, key),
                "before": _shown(key, entry.get("before"), series_names),
                "after": _shown(key, entry["after"], series_names),
            }
        )
    return rows


@access.access_required
def history(request: HttpRequest, pk: int) -> HttpResponse:
    """Everything that happened to a video: who changed what, and when, with every picture it had."""
    video = _visible_video(request, pk)
    if not access.can_view_history(request, video):
        raise Http404("no such video")
    can_edit = access.can_edit(request, video)
    in_use = {kind: services.pictures_in_use(video, kind) for kind in PICTURES} if can_edit else None
    series_names = dict(Series.objects.values_list("pk", "title"))
    events = list(video.events.select_related("actor", "request"))
    requests = video.change_requests.select_related("requested_by")
    if not access.is_administrator(request):
        # What other administrators asked or decided about it is theirs to read.
        requests = requests.filter(requested_by=current_resident(request))
    return _render(
        request,
        "gahkflix/history.html",
        {
            "video": video,
            "events": [
                {"event": event, "rows": _change_rows(event, series_names, in_use)} for event in events
            ],
            # A video uploaded before there was a history has only what happened since.
            "predates_history": not any(event.kind == VideoEvent.Kind.UPLOADED for event in events),
            "requests": requests,
            "can_edit": can_edit,
        },
    )


@access.access_required
def history_picture(request: HttpRequest, pk: int, event: int, kind: str, side: str) -> HttpResponseBase:
    video = _visible_video(request, pk)
    if not access.can_view_history(request, video) or kind not in PICTURES:
        raise Http404("no such picture")
    line = get_object_or_404(VideoEvent, pk=event, video=video)
    for picture in services.pictures_named(line, kind):
        if picture.side == side:
            return _picture_response(picture.key)
    raise Http404("no such picture")


# --- Deleting -----------------------------------------------------------------------------------


@access.access_required
@require_POST
def delete(request: HttpRequest, pk: int) -> HttpResponse:
    video = _visible_video(request, pk)
    if not access.can_delete_directly(request, video):
        raise PermissionDenied
    if video.is_draft:
        services.delete_permanently(video)
        messages.success(request, "Kladden er slettet.")
        return redirect("gahkflix:mine")
    services.bin_video(video, current_resident(request))
    messages.success(request, f"{video.title} er lagt i papirkurven. Den slettes helt om 30 dage.")
    return redirect("gahkflix:home")


@access.access_required
def request_deletion(request: HttpRequest, pk: int) -> HttpResponse:
    video = _visible_video(request, pk)
    if not access.can_request_deletion(request, video):
        raise PermissionDenied
    form = DeletionRequestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            change = services.request_deletion(video, current_resident(request), form.cleaned_data["reason"])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "Anmodningen er sendt. To andre administratorer skal godkende den.")
            return redirect("gahkflix:request", change.pk)
    return _render(request, "gahkflix/request_deletion.html", {"video": video, "form": form})


@access.access_required
@require_POST
def restore(request: HttpRequest, pk: int) -> HttpResponse:
    video = get_object_or_404(Video, pk=pk)
    if not access.can_restore(request, video):
        raise PermissionDenied
    services.restore(video, current_resident(request))
    messages.success(request, f"{video.title} er gendannet.")
    return redirect("gahkflix:bin")


@access.access_required
def drafts(request: HttpRequest) -> HttpResponse:
    """Every unpublished draft, for the administrators: who has one lying, and when it goes."""
    if not access.is_administrator(request):
        raise PermissionDenied
    videos = _with_latest_file(
        Video.objects.drafts().select_related("uploaded_by").order_by("created_at", "pk")
    )
    return _render(request, "gahkflix/drafts.html", {"videos": videos})


@access.access_required
def bin(request: HttpRequest) -> HttpResponse:
    if not access.is_administrator(request):
        raise PermissionDenied
    videos = (
        Video.objects.binned().select_related("file", "uploaded_by", "deleted_by").order_by("-deleted_at")
    )
    return _render(request, "gahkflix/bin.html", {"videos": videos})


# --- Requests -----------------------------------------------------------------------------------


def _readable_request(request: HttpRequest, pk: int) -> ChangeRequest:
    change = get_object_or_404(ChangeRequest.objects.select_related("video", "series", "requested_by"), pk=pk)
    if not (access.is_administrator(request) or change.requested_by_id == current_resident(request).pk):
        raise Http404("no such request")
    return change


@access.access_required
def approvals(request: HttpRequest) -> HttpResponse:
    resident = current_resident(request)
    if not access.is_administrator(request):
        return redirect("gahkflix:mine")
    open_requests = list(
        ChangeRequest.objects.filter(state=ChangeRequest.State.OPEN)
        .select_related("video", "series", "requested_by")
        .prefetch_related("votes__voter")
    )
    for change in open_requests:
        change.can_vote = access.can_vote(request, change)  # type: ignore[attr-defined]
        change.rows = describe(change)  # type: ignore[attr-defined]
    recent = (
        ChangeRequest.objects.exclude(state=ChangeRequest.State.OPEN)
        .filter(decided_at__gte=timezone.now() - timedelta(days=30))
        .select_related("video", "series", "requested_by")[:30]
    )
    return _render(
        request,
        "gahkflix/approvals.html",
        {"open_requests": open_requests, "recent": recent, "resident": resident},
    )


@access.access_required
def request_detail(request: HttpRequest, pk: int) -> HttpResponse:
    change = _readable_request(request, pk)
    return _render(
        request,
        "gahkflix/request_detail.html",
        {
            "change": change,
            "rows": describe(change),
            "votes": change.votes.select_related("voter"),
            "can_vote": access.can_vote(request, change),
            "can_withdraw": access.can_withdraw(request, change),
            "form": VoteForm(),
        },
    )


@access.access_required
@require_POST
def request_vote(request: HttpRequest, pk: int) -> HttpResponse:
    change = _readable_request(request, pk)
    if not access.can_vote(request, change):
        raise PermissionDenied
    form = VoteForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("unknown decision")
    try:
        change = services.vote(
            change,
            current_resident(request),
            approve=form.cleaned_data["decision"] == "approve",
            comment=form.cleaned_data["comment"],
        )
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
    else:
        if change.is_open:
            messages.success(request, "Din godkendelse er registreret. Der mangler stadig en.")
        else:
            messages.success(request, f"Anmodningen er {change.get_state_display().lower()}.")
    back = request.POST.get("next", "")
    return redirect(
        back if back.startswith(reverse("gahkflix:home")) else reverse("gahkflix:request", args=[change.pk])
    )


@access.access_required
@require_POST
def request_withdraw(request: HttpRequest, pk: int) -> HttpResponse:
    change = _readable_request(request, pk)
    if not access.can_withdraw(request, change):
        raise PermissionDenied
    services.withdraw(change)
    messages.success(request, "Anmodningen er trukket tilbage.")
    return redirect("gahkflix:request", change.pk)


@access.access_required
def request_picture(request: HttpRequest, pk: int, kind: str) -> HttpResponseBase:
    change = _readable_request(request, pk)
    proposed = change.changes.get(kind) if kind in PICTURES else None
    if not isinstance(proposed, dict):
        raise Http404("no such picture")
    return _picture_response(proposed["key"])


# What each detail is called where a change to it is shown: a proposal, the history.
DETAIL_LABELS = {
    "title": "Titel",
    "subtitles": "Undertekster",
    "description": "Beskrivelse",
    "released_on": "Udgivelsesdato",
    "premiere_at": "Premiere",
    "premiere_blur": "Miniature før premieren",
    "cast_preview": "Medvirkende må se den før premieren",
    "series": "Serie",
    "season": "Sæson",
    "episode": "Afsnit",
    "part": "Del",
    "cast": "Medvirkende",
    "tags": "Tags",
    **{kind: names[0] for kind, names in PICTURES.items()},
}


def _shown(key: str, value: Any, series_names: dict[int, str]) -> str:  # noqa: ANN401 — any detail value
    """A detail's value (as services.snapshot has it) for people to read."""
    if value in (None, "", []):
        return "—"
    if key == "series":
        return series_names.get(value, "(slettet serie)")
    if key == "cast":
        return ", ".join(f"{m['name']} ({m['role']})" if m.get("role") else m["name"] for m in value)
    if key == "tags":
        return ", ".join(f"#{name}" for name in value)
    if key == "released_on":
        return dating.label(value) or str(value)
    if key == "premiere_at":
        return dating.premiere_label(dating.parse_premiere(value)) or str(value)
    if key == "premiere_blur":
        return PremiereBlur(value).label if value in PremiereBlur.values else str(value)
    if key == "episode" and value == 0:
        return "0 (trailer)"
    if key == "part" and isinstance(value, int) and 1 <= value <= PART_MAX:
        return roman(value)
    if isinstance(value, bool):
        return "Ja" if value else "Nej"
    return str(value)


def describe(change: ChangeRequest) -> list[dict[str, Any]]:
    """A proposal as rows of (what, before, after) for people to judge."""
    if change.kind == ChangeRequest.Kind.DELETE:
        return []
    if change.series is not None:
        current: dict[str, Any] = {"title": change.series.title, "description": change.series.description}
    elif change.video is not None:
        current = services.snapshot(change.video)
    else:
        return []
    series_names = dict(Series.objects.values_list("pk", "title"))
    rows = []
    for key, value in change.changes.items():
        if key in PICTURES:
            rows.append(
                {
                    "label": DETAIL_LABELS[key],
                    "picture": True,
                    "before": reverse("gahkflix:picture", args=[change.video_id, key])
                    if change.video_id
                    else "",
                    "after": reverse("gahkflix:request_picture", args=[change.pk, key]),
                }
            )
            continue
        rows.append(
            {
                "label": DETAIL_LABELS.get(key, key),
                "before": _shown(key, current.get(key), series_names),
                "after": _shown(key, value, series_names),
            }
        )
    return rows


# --- Lookups for the editors --------------------------------------------------------------------


@access.access_required
@require_GET
def residents_lookup(request: HttpRequest) -> JsonResponse:
    query = request.GET.get("q", "").strip()
    residents = Resident.objects.filter(is_active=True).exclude(first_name="System")
    for word in query.split()[:4]:
        residents = residents.filter(Q(first_name__icontains=word) | Q(last_name__icontains=word))
    found = residents.order_by("first_name", "last_name")[:10] if query else []
    return JsonResponse({"residents": [{"id": r.pk, "name": r.full_name} for r in found]})


@access.access_required
@require_GET
def tags_lookup(request: HttpRequest) -> JsonResponse:
    return JsonResponse({"tags": services.search_tags(request.GET.get("q", ""))})


@access.access_required
def processing_states(request: HttpRequest) -> JsonResponse:
    """For "Mine videoer": the progress of the resident's uploads still being processed."""
    files = (
        current_resident(request)
        .gahkflix_files.filter(state__in=(FileState.QUEUED, FileState.PROCESSING))
        .values("video_id", "state", "progress")
    )
    return JsonResponse({"files": list(files)})
