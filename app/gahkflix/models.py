"""GAHKFlix: films the residents made, with series, cast, tags and two renditions each.

A video is a DRAFT until its uploader publishes it, which needs a finished encode, a thumbnail and a
banner. A draft is the uploader's own business: only they and the administrators see it, and the
time-limited rules below do not apply to it. A resident has at most MAX_DRAFTS of them at a time.

A published video may be a PREMIERE (Video.premiere_at): until that moment it is UPCOMING, listed with
its title, its series and season, the moment and its thumbnail (blurred as the uploader chose), but its
page and files are still only its uploader's and the administrators'. Everybody is told when it comes
out: at publishing, or at its premiere (Video.announced_at). Once published:

  * for 7 days after the upload, the uploader (or an administrator) may bin it or upload a new
    version of the file; after that only an administrator may ASK to bin it, and two other
    administrators must agree (ChangeRequest.Kind.DELETE);
  * for 30 days after the upload, the uploader and the administrators edit its details directly;
    after that a change is a proposal one other administrator must accept (ChangeRequest.Kind.EDIT).

A premiere still ahead when the video is published counts as the upload here: until its minute it is
open as a draft is, and the windows run from it (Video.window_start). A premiere already past then only
records when the film was first shown.

"Administrators" here, as everywhere in GAHKFlix, means the administrator role and Fotogruppen
(gahkflix.access.is_administrator).

The file and the row are separate on purpose (VideoFile): a re-upload is processed beside the live
version, which keeps playing until the new one is ready, and only then takes its place.
"""

import unicodedata
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.base import ModelBase
from django.db.models.fields.files import FieldFile
from django.db.models.functions import Lower
from django.template.defaultfilters import filesizeformat
from django.utils import timezone
from django.utils.formats import date_format

from photo_album.models import TAG_MAX_LENGTH, validate_tag_name

from .dating import DatePrecision, DateSource, PartialDate, premiere_label
from .storage import get_video_storage

# The windows in the spec, all counted from the upload (Video.created_at) — or from the premiere it
# comes out at, which nobody has seen before (Video.window_start).
REVISION_WINDOW = timedelta(days=7)
DIRECT_DELETE_WINDOW = timedelta(days=7)
EDIT_WINDOW = timedelta(days=30)
# How long binned videos and open requests are kept.
BIN_RETENTION = timedelta(days=30)
REQUEST_TTL = timedelta(days=30)
# A draft never published is deleted this many days after the day it was uploaded. Counted in
# calendar days, so its deletion date is one date anybody can be told (Video.draft_deleted_on).
DRAFT_TTL_DAYS = 90
# An episode may come in parts, I to X, written after a dot: "1.II". Episode 0 is a trailer, so a
# season's trailers are "0.I", "0.II" (Video.part, Video.episode_number).
PART_MAX = 10
ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")


def roman(part: int) -> str:
    """A part as the Roman numeral it is shown as: 2 → "II"."""
    return ROMAN[part - 1]


# Drafts older than this are in the weekly reminders; nobody is nagged about one they just uploaded.
DRAFT_REMINDER_AFTER = timedelta(days=7)
# How many unpublished drafts one resident may have at a time; uploads still being processed count.
MAX_DRAFTS = 10
# How long after a video comes out its uploader may still take it back: make it a draft again, or
# give it a premiere later. Counted from when it came out: its premiere, else its publishing.
TAKE_BACK_WINDOW = timedelta(hours=24)
# How far ahead a premiere may be set: a typo should not hide a film for decades.
PREMIERE_MAX_AHEAD = timedelta(days=366)
# Approvals needed, from administrators other than the one who asked.
DELETE_APPROVALS = 2
EDIT_APPROVALS = 1

# Views by one resident closer together than this count once, as in the photo album.
VIEW_DEDUPE_WINDOW = timedelta(minutes=10)
# What "Trending nu" ranks by: unique viewers within this window.
TRENDING_WINDOW = timedelta(days=7)
# How many candidate frames the uploader picks the thumbnail and the banner from.
FRAMES_PER_DRAW = 10


def normalize_name(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _video_key(video_uuid: object, *parts: str) -> str:
    return "/".join(["gahkflix", str(video_uuid), *parts])


def original_key(video_uuid: object, file_uuid: object, filename: str) -> str:
    """Decided by the server when the upload begins; the browser POSTs to exactly this key."""
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in Path(filename).name) or "video"
    return _video_key(video_uuid, str(file_uuid), "original", safe[-120:])


def full_hd_path(instance: "VideoFile", filename: str) -> str:
    return _video_key(instance.video.uuid, str(instance.uuid), "full-hd", Path(filename).name)


def hd_path(instance: "VideoFile", filename: str) -> str:
    return _video_key(instance.video.uuid, str(instance.uuid), "hd", Path(filename).name)


def subtitle_path(instance: "VideoSubtitle", filename: str) -> str:
    return _video_key(instance.file.video.uuid, str(instance.file.uuid), "subtitles", Path(filename).name)


def subtitle_source_path(instance: "VideoSubtitle", filename: str) -> str:
    """The subtitle file as an editor uploaded it, under a folder of its own so its name stays as it was."""
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in Path(filename).name) or "undertekster"
    return _video_key(
        instance.file.video.uuid, str(instance.file.uuid), "subtitles", "originals", uuid4().hex, safe[-120:]
    )


def frame_path(instance: "VideoFrame", filename: str) -> str:
    return _video_key(instance.video.uuid, "frames", f"{uuid4()}.jpg")


def picture_path(instance: "Video", filename: str) -> str:
    """Thumbnails and banners, each under a NEW key every time: keys are cached as immutable."""
    return _video_key(instance.uuid, "pictures", f"{uuid4()}-{Path(filename).name}")


def key_of(field: FieldFile) -> str:
    """A stored file's key, "" when there is none (django-stubs types FieldFile.name as optional)."""
    return field.name or ""


def _save_normalised(instance: models.Model, attribute: str) -> None:
    setattr(instance, attribute, normalize_name(getattr(instance, attribute)))


class Tag(models.Model):
    """A label on videos. Same naming rules as the photo album's tags, but GAHKFlix's own table."""

    name = models.CharField(max_length=TAG_MAX_LENGTH, validators=[validate_tag_name])

    class Meta:
        ordering = [Lower("name")]
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="uniq_gahkflix_tag_name",
                violation_error_message="Det tag findes allerede.",
            )
        ]

    def __str__(self) -> str:
        return self.name

    def save(
        self,
        *,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        _save_normalised(self, "name")
        super().save(
            force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields
        )


class Series(models.Model):
    """A show. Any resident may create one and put their own videos in it.

    It has no pictures of its own: its cards and banner are those of its first episode.
    """

    title = models.CharField(max_length=140, verbose_name="Titel")
    description = models.TextField(blank=True, verbose_name="Beskrivelse")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="gahkflix_series"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = [Lower("title")]
        verbose_name_plural = "series"
        constraints = [
            models.UniqueConstraint(
                Lower("title"),
                name="uniq_gahkflix_series_title",
                violation_error_message="Der findes allerede en serie med den titel.",
            )
        ]

    def __str__(self) -> str:
        return self.title

    def save(
        self,
        *,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        _save_normalised(self, "title")
        super().save(
            force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields
        )

    @property
    def edit_window_ends(self) -> datetime:
        return self.created_at + EDIT_WINDOW


class PremiereBlur(models.TextChoices):
    """How blurred an upcoming premiere's thumbnail is shown (encoding.premiere_jpeg)."""

    NONE = "none", "Ikke sløret"
    LIGHT = "light", "Lidt sløret"
    MEDIUM = "medium", "Middel sløret"
    HEAVY = "heavy", "Meget sløret"


class VideoQuerySet(models.QuerySet["Video"]):
    def published(self) -> "VideoQuerySet":
        """Published and not in the bin: out, or an upcoming premiere."""
        return self.filter(published_at__isnull=False, deleted_at__isnull=True)

    def released(self, now: datetime | None = None) -> "VideoQuerySet":
        """What every resident with access may open: published, and past its premiere if it has one."""
        return self.published().filter(
            Q(premiere_at__isnull=True) | Q(premiere_at__lte=now or timezone.now())
        )

    def upcoming(self, now: datetime | None = None) -> "VideoQuerySet":
        """Published premieres still to come."""
        return self.published().filter(premiere_at__gt=now or timezone.now())

    def drafts(self) -> "VideoQuerySet":
        return self.filter(published_at__isnull=True, deleted_at__isnull=True)

    def binned(self) -> "VideoQuerySet":
        return self.filter(deleted_at__isnull=False)


class Video(models.Model):
    uuid = models.UUIDField(default=uuid4, unique=True, editable=False)
    title = models.CharField(max_length=200, verbose_name="Titel")
    description = models.TextField(blank=True, verbose_name="Beskrivelse")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="gahkflix_uploads"
    )
    # The upload. Every time window in the policy (module docstring) runs from here, or from the
    # premiere it comes out at (window_start).
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(null=True, blank=True)
    # The film's own date, as much of it as is known: a day, a month or a year (dating.py), stored
    # as its first day. Filled in by the uploader, at least the year; the file's guess
    # (VideoFile.date_guess) is only offered. Videos from before that may have a guessed one.
    released_on = models.DateField(null=True, blank=True, verbose_name="Udgivelsesdato")
    release_precision = models.CharField(
        max_length=5, choices=DatePrecision.choices, default=DatePrecision.DAY
    )
    # Where it came from: "manual", or for an older video the guess it was; "" when there is none.
    release_source = models.CharField(max_length=8, choices=DateSource.choices, blank=True)
    # A premiere: the minute it comes out, which may be in the future. Its day is `released_on`.
    premiere_at = models.DateTimeField(null=True, blank=True, verbose_name="Premiere")
    # How its thumbnail is shown until then.
    premiere_blur = models.CharField(
        max_length=6,
        choices=PremiereBlur.choices,
        default=PremiereBlur.NONE,
        verbose_name="Miniature før premieren",
    )
    # Whether the residents credited in it (CastMember.resident) may watch it before its premiere,
    # as its uploader and the administrators may (access.can_preview_as_cast). Off unless the uploader
    # or an administrator turns it on; it does nothing for a draft, nor once the video is out.
    cast_preview = models.BooleanField(default=False, verbose_name="Medvirkende må se den før premieren")
    # When everybody was told it is out: when it was published, or at its premiere (services.announce).
    announced_at = models.DateTimeField(null=True, blank=True)
    # When it was last made a draft again (services.unpublish). Its time as a draft — the deletion date,
    # the reminders — runs from here rather than from the upload.
    draft_since = models.DateTimeField(null=True, blank=True)
    series = models.ForeignKey(
        Series, null=True, blank=True, on_delete=models.PROTECT, related_name="videos", verbose_name="Serie"
    )
    season = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="Sæson")
    # 0 is the season's trailer.
    episode = models.PositiveSmallIntegerField(null=True, blank=True, verbose_name="Afsnit")
    # Which part of the episode, 1–10, shown as I–X after a dot ("1.II", trailer "0.I"); null for an
    # episode in one piece, as every episode was before parts. Only an episode has parts.
    part = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(PART_MAX)],
        verbose_name="Del",
    )
    tags = models.ManyToManyField(Tag, blank=True, related_name="videos")
    # The version that plays. Null until the first upload has been processed.
    file = models.OneToOneField(
        "VideoFile", null=True, blank=True, on_delete=models.SET_NULL, related_name="live_for"
    )
    thumbnail = models.FileField(
        upload_to=picture_path, storage=get_video_storage, max_length=500, blank=True
    )
    banner = models.FileField(upload_to=picture_path, storage=get_video_storage, max_length=500, blank=True)
    # Which frame each was cut from, to mark it in the picker; null for a custom thumbnail.
    thumbnail_frame = models.ForeignKey(
        "VideoFrame", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    banner_frame = models.ForeignKey(
        "VideoFrame", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="gahkflix_deletions",
    )
    # When the uploader and the administrators were warned, the day before, that this draft is
    # about to be deleted — so the warning goes out once however often the job runs.
    draft_warned_at = models.DateTimeField(null=True, blank=True)

    objects = VideoQuerySet.as_manager()

    class Meta:
        ordering = ["-published_at", "-pk"]
        constraints = [
            # Which numbers a season may hold is the form's to say (forms.VideoDetailsForm.clean): no
            # unique constraint, as videos from before it was checked may share one.
            models.CheckConstraint(
                condition=Q(part__isnull=True) | (Q(episode__isnull=False) & Q(part__range=(1, PART_MAX))),
                name="gahkflix_video_part",
            )
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def is_published(self) -> bool:
        return self.published_at is not None

    @property
    def is_draft(self) -> bool:
        return self.published_at is None

    @property
    def is_binned(self) -> bool:
        return self.deleted_at is not None

    @property
    def is_upcoming(self) -> bool:
        """Published, but its premiere is still to come."""
        return self.is_published and self.premiere_to_come

    @property
    def premiere_to_come(self) -> bool:
        """It has a premiere, and it is still ahead — published yet or not."""
        return self.premiere_at is not None and self.premiere_at > timezone.now()

    @property
    def is_released(self) -> bool:
        return self.is_published and not self.is_upcoming

    @property
    def out_at(self) -> datetime | None:
        """When it came out: its premiere, or its publishing if that was later. None before."""
        if not self.is_released or self.published_at is None:
            return None
        return max(self.published_at, self.premiere_at or self.published_at)

    @property
    def take_back_until(self) -> datetime | None:
        """Until when it may be made a draft again, or given a premiere later; None while it is not
        out (a draft, or an upcoming premiere, which may be taken back at any time — its cast's early
        look included, which is a preview of something not yet out)."""
        out_at = self.out_at
        return out_at + TAKE_BACK_WINDOW if out_at else None

    @property
    def can_be_taken_back(self) -> bool:
        """An upcoming premiere, or a video out for less than TAKE_BACK_WINDOW."""
        until = self.take_back_until
        return self.is_upcoming or (until is not None and timezone.now() < until)

    @property
    def premiere_label(self) -> str:
        """ "24. december 2026 kl. 20.00"."""
        return premiere_label(self.premiere_at)

    @property
    def comes_out_at_premiere(self) -> bool:
        """It has a premiere after its publishing (or, for a draft, after its upload), so it comes out
        there. A premiere already past at publishing only records when the film was first shown: the
        video is out at once, and is no premiere on GAHKFlix (forms.py keeps one from being set later
        than the publishing yet already past, which would move when it came out)."""
        after = self.published_at or self.created_at
        return self.premiere_at is not None and self.premiere_at > after

    @property
    def window_start(self) -> datetime:
        """Where the time windows run from: the upload, or the premiere it comes out at. Nobody but its cast
        (cast_preview) sees a premiere before its minute, and they are shown it early, not given it: until
        then it is open as a draft is, and its windows run from then."""
        if self.comes_out_at_premiere and self.premiere_at is not None:
            return self.premiere_at
        return self.created_at

    @property
    def windows_from_premiere(self) -> bool:
        return self.window_start != self.created_at

    @property
    def revision_window_ends(self) -> datetime:
        return self.window_start + REVISION_WINDOW

    @property
    def direct_delete_window_ends(self) -> datetime:
        return self.window_start + DIRECT_DELETE_WINDOW

    @property
    def edit_window_ends(self) -> datetime:
        return self.window_start + EDIT_WINDOW

    @property
    def purge_at(self) -> datetime | None:
        return self.deleted_at + BIN_RETENTION if self.deleted_at else None

    @property
    def draft_deleted_on(self) -> date:
        """The night a draft that is still unpublished is deleted (services.purge)."""
        return timezone.localdate(self.draft_since or self.created_at) + timedelta(days=DRAFT_TTL_DAYS)

    @property
    def release(self) -> PartialDate | None:
        return PartialDate(self.released_on, self.release_precision) if self.released_on else None

    @property
    def display_date(self) -> date:
        """The date it is sorted by: its release date (the first day of what is known), else the
        day it was uploaded."""
        return self.released_on or timezone.localdate(self.created_at)

    @property
    def date_label(self) -> str:
        """ "12. marts 2015", "marts 2015" or "2015" — no more than is known."""
        if (release := self.release) is not None:
            return release.label()
        return date_format(timezone.localdate(self.created_at), "j. F Y")

    @property
    def display_month(self) -> int | None:
        """The month the timeline files it under; None when only the year is known."""
        release = self.release
        return release.month if release is not None else self.display_date.month

    @property
    def is_trailer(self) -> bool:
        return self.episode == 0

    @property
    def episode_number(self) -> str:
        """ "3", "1.II", "0.I", or "" — the episode with its part, if it has one."""
        if self.episode is None:
            return ""
        return f"{self.episode}.{roman(self.part)}" if self.part else str(self.episode)

    @property
    def episode_label(self) -> str:
        """ "S2:A3", "Afsnit 3", "S1:A1.II", or "" — Netflix's short form. A trailer is called one:
        "S1:Trailer", or with its number when the season has more of them, "S1:Trailer 0.II"."""
        if self.is_trailer:
            name = f"Trailer {self.episode_number}" if self.part else "Trailer"
            return f"S{self.season}:{name}" if self.season else name
        if self.season and self.episode:
            return f"S{self.season}:A{self.episode_number}"
        if self.episode:
            return f"Afsnit {self.episode_number}"
        if self.season:
            return f"Sæson {self.season}"
        return ""

    @property
    def cast_may_preview(self) -> bool:
        """Whether anybody may watch it early as its cast (access.can_preview_as_cast): the preview is
        on, and a resident is credited — a name alone lets nobody in. What the pages tell the uploader."""
        return self.cast_preview and self.cast.exclude(resident=None).exists()

    @property
    def part_numeral(self) -> str:
        """ "II", or "" for an episode in one piece."""
        return roman(self.part) if self.part else ""

    @property
    def has_pictures(self) -> bool:
        return bool(self.thumbnail) and bool(self.banner)

    @property
    def duration(self) -> float | None:
        return self.file.duration if self.file_id and self.file else None


def episode_number_clash(
    series: Series, season: int | None, episode: int, part: int | None, *, exclude_pk: int
) -> Video | None:
    """The video already holding this number in the season, if one does. Within a season an episode
    number is used once in one piece, or only in parts, each part once: 1, or 1.I and 1.II — never 1
    beside 1.I, which would leave it unclear which comes first. So, too, a season's trailers: one "0",
    or "0.I", "0.II". Asked by the edit form, and again when a proposal is approved (services.
    apply_changes), as the number may have been taken while it waited."""
    same_number = Video.objects.filter(
        series=series, season=season, episode=episode, deleted_at__isnull=True
    ).exclude(pk=exclude_pk)
    return (same_number if part is None else same_number.filter(Q(part=part) | Q(part=None))).first()


class FileState(models.TextChoices):
    QUEUED = "queued", "I kø"
    PROCESSING = "processing", "Behandles"
    READY = "ready", "Klar"
    FAILED = "failed", "Mislykkedes"


class VideoFile(models.Model):
    """One upload of a video's file and the two renditions encoded from it.

    The original keeps the exact bytes that were uploaded (it is what "Download original" hands
    back). Full HD is only made when the original is larger than HD; neither is ever upscaled.
    """

    uuid = models.UUIDField(default=uuid4, unique=True, editable=False)
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="files")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="gahkflix_files"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    original = models.FileField(storage=get_video_storage, max_length=500)
    original_name = models.CharField(max_length=255)
    size = models.BigIntegerField()
    content_type = models.CharField(max_length=100, blank=True)
    # SHA-256 of the file's size, first and last 4 MB, computed by the browser before it sends
    # anything: catches the same file uploaded twice without making the browser read 5 GB.
    fingerprint = models.CharField(max_length=64, db_index=True)
    # The real SHA-256 of the whole file, computed by the worker; the authoritative duplicate check.
    sha256 = models.CharField(max_length=64, blank=True, db_index=True)
    # The file's own last-modified time from the browser: the date of last resort.
    file_modified_at = models.DateTimeField(null=True, blank=True)
    state = models.CharField(max_length=12, choices=FileState.choices, default=FileState.QUEUED)
    progress = models.PositiveSmallIntegerField(default=0)
    error = models.CharField(max_length=255, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    # The job that claimed it last. A message Celery sends again after its worker died finds its own
    # id here, and so knows the earlier run of it is dead (tasks.process_video_file).
    task_id = models.CharField(max_length=36, blank=True)
    # Refreshed while the encode runs. A stale one is a worker that died (tasks.recover_stalled).
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    duration = models.FloatField(null=True, blank=True)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    # When the camera says it was recorded (container metadata).
    recorded_at = models.DateTimeField(null=True, blank=True)
    # The film's release date as guessed from this file when it was processed (dating.guess), as
    # ISO 8601 cut to its precision ("2015", "2015-03", "2015-03-12"), and where it came from. Only
    # offered on the edit page ("Brug videoens dato"): the release date is always filled in by hand.
    date_guess = models.CharField(max_length=10, blank=True)
    date_guess_source = models.CharField(max_length=8, choices=DateSource.choices, blank=True)
    full_hd = models.FileField(upload_to=full_hd_path, storage=get_video_storage, max_length=500, blank=True)
    hd = models.FileField(upload_to=hd_path, storage=get_video_storage, max_length=500, blank=True)
    # Their sizes in bytes, for the download menu.
    full_hd_size = models.BigIntegerField(null=True, blank=True)
    hd_size = models.BigIntegerField(null=True, blank=True)
    # Which subtitle tracks the renditions carry inside them, as services.subtitle_fingerprint has the
    # set: "" for none, as an encode leaves them. While it differs from the tracks the file has, the
    # renditions are remuxed (services.embed_subtitles) and not handed out as downloads.
    embedded_subtitles = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return self.original_name

    @property
    def is_pending(self) -> bool:
        return self.state in (FileState.QUEUED, FileState.PROCESSING)

    @property
    def guessed_date(self) -> PartialDate | None:
        return PartialDate.parse(self.date_guess)

    @property
    def qualities(self) -> list[str]:
        """The renditions there are, best first — what the player's quality toggle offers."""
        return [name for name, field in (("fullhd", self.full_hd), ("hd", self.hd)) if field]

    @property
    def name_and_size(self) -> str:
        """'revy.mov (2,3 GB)', for the job log."""
        return f"{self.original_name} ({filesizeformat(self.size)})"


# The stored name of a track an editor uploaded (services.add_subtitle), as opposed to one read from
# the video file: processing the file again leaves those, and a new version of the file takes them on.
UPLOADED_SUBTITLE_PREFIX = "uploaded-"


class VideoSubtitle(models.Model):
    """One text subtitle track of an upload, kept as WebVTT, the format a browser's player reads.

    Read from the file when it is processed, in the file's own order, and offered by the player's
    subtitles menu (views.subtitles serves them). Picture subtitles (DVD, Blu-ray) cannot become
    text, so only the original keeps those. An editor may add more from SRT, WebVTT or TTML files
    (services.add_subtitle), after the file's own; `is_uploaded` tells those apart.

    An uploaded track also keeps the file as it was uploaded, byte for byte (`source`), for the editors
    to download again. Tracks uploaded before that was kept have only their WebVTT.
    """

    file = models.ForeignKey(VideoFile, on_delete=models.CASCADE, related_name="subtitles")
    track = models.FileField(upload_to=subtitle_path, storage=get_video_storage, max_length=500)
    source = models.FileField(
        upload_to=subtitle_source_path, storage=get_video_storage, max_length=500, blank=True
    )
    # The uploaded file's own name ("Revy 2024.da.srt").
    source_name = models.CharField(max_length=255, blank=True)
    position = models.PositiveSmallIntegerField()
    # As the file names it, an ISO 639-2 code ("dan", "eng"); "" when it does not say.
    language = models.CharField(max_length=16, blank=True)
    title = models.CharField(max_length=255, blank=True)
    # The file's own flags: shown unless switched off, and shown even then (signs, foreign speech).
    is_default = models.BooleanField(default=False)
    is_forced = models.BooleanField(default=False)

    class Meta:
        ordering = ["position", "pk"]

    def __str__(self) -> str:
        return self.title or self.language or f"Spor {self.position + 1}"

    @property
    def is_uploaded(self) -> bool:
        return Path(self.track.name or "").name.startswith(UPLOADED_SUBTITLE_PREFIX)


class VideoFrame(models.Model):
    """One of the random frames the uploader picks the thumbnail and the banner from."""

    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="frames")
    image = models.FileField(upload_to=frame_path, storage=get_video_storage, max_length=500)
    at_seconds = models.FloatField()
    # Each "Vis 10 nye billeder" is a new batch; the picker shows the newest.
    batch = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["batch", "at_seconds", "pk"]


class CastMember(models.Model):
    """A credit: a resident, or somebody from outside known only by name.

    `name` is filled for residents too — a copy of their name when credited — so a credit survives
    the resident being deleted, and an external name can be found again on its cast page.
    """

    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="cast")
    resident = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="gahkflix_credits",
    )
    name = models.CharField(max_length=120)
    role = models.CharField(max_length=120, blank=True)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["position", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["video", "resident"], condition=Q(resident__isnull=False), name="uniq_gahkflix_credit"
            )
        ]

    def __str__(self) -> str:
        return self.display_name

    @property
    def display_name(self) -> str:
        return self.resident.full_name if self.resident_id and self.resident else self.name


class Watch(models.Model):
    """One resident and one video: how often they have watched it and where they stopped."""

    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="watches")
    resident = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="gahkflix_watches"
    )
    views = models.PositiveIntegerField(default=0)
    last_viewed_at = models.DateTimeField(null=True, blank=True)
    position = models.FloatField(default=0)
    position_at = models.DateTimeField(null=True, blank=True)
    finished = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["video", "resident"], name="uniq_gahkflix_watch")]


class ViewEvent(models.Model):
    """One viewing: a resident opening a video in the player, and what came of it.

    It counts as a view (`viewed_at`) once a few seconds have played, unless the same resident's
    last view of the video was less than VIEW_DEDUPE_WINDOW before. Opening the player again within
    that window of leaving it, short of the end, goes on with the same viewing. Kept for trending
    and the statistics: how often a video is opened, how long it plays, and whether it is watched
    to the end.
    """

    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="view_events")
    resident = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    opened_at = models.DateTimeField(default=timezone.now)
    # When it counted as a view; null while it has not.
    viewed_at = models.DateTimeField(null=True, blank=True)
    # The player's last report on it.
    active_at = models.DateTimeField(default=timezone.now)
    # Seconds of the film that actually played: skipping ahead adds nothing, watching again adds.
    watched = models.FloatField(default=0)
    # Whether it reached the end (the point where a video counts as watched; services.FINISHED_MARGIN).
    finished = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=["viewed_at", "video"], name="gahkflix_view_time_idx")]


class ChangeRequest(models.Model):
    """A change that needs other administrators to agree: a late edit, or binning an old video.

    An EDIT carries the whole proposal in `changes`, as the form would have saved it, and is applied
    as it stands when it is approved. Pictures proposed in one are already stored, under keys
    nothing else uses, and are deleted again if the proposal is turned down.
    """

    class Kind(models.TextChoices):
        EDIT = "edit", "Ændring"
        DELETE = "delete", "Sletning"

    class State(models.TextChoices):
        OPEN = "open", "Afventer"
        APPROVED = "approved", "Godkendt"
        REJECTED = "rejected", "Afvist"
        WITHDRAWN = "withdrawn", "Trukket tilbage"
        EXPIRED = "expired", "Udløbet"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    video = models.ForeignKey(
        Video, null=True, blank=True, on_delete=models.CASCADE, related_name="change_requests"
    )
    series = models.ForeignKey(
        Series, null=True, blank=True, on_delete=models.CASCADE, related_name="change_requests"
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="gahkflix_requests"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    changes = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)
    state = models.CharField(max_length=10, choices=State.choices, default=State.OPEN)
    decided_at = models.DateTimeField(null=True, blank=True)
    # Why an approved edit could not be applied in full (a series deleted meanwhile, …).
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(Q(video__isnull=False) & Q(series__isnull=True))
                | (Q(video__isnull=True) & Q(series__isnull=False) & Q(kind="edit")),
                name="gahkflix_request_target",
            )
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.target}"

    @property
    def target(self) -> Video | Series | None:
        return self.video or self.series

    @property
    def approvals_needed(self) -> int:
        return DELETE_APPROVALS if self.kind == self.Kind.DELETE else EDIT_APPROVALS

    @property
    def expires_at(self) -> datetime:
        return self.created_at + REQUEST_TTL

    @property
    def is_open(self) -> bool:
        return self.state == self.State.OPEN


class ChangeVote(models.Model):
    request = models.ForeignKey(ChangeRequest, on_delete=models.CASCADE, related_name="votes")
    voter = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="gahkflix_votes"
    )
    approve = models.BooleanField()
    comment = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        constraints = [models.UniqueConstraint(fields=["request", "voter"], name="uniq_gahkflix_vote")]


class VideoEvent(models.Model):
    """One line of a video's history: what happened to it, when, and who did it.

    An edit carries each detail it changed as {"before": …, "after": …}, as services.snapshot has
    them, and a new thumbnail or banner both pictures, each as {"key", "frame"} (and "from": the
    picture it is a copy of, when an old one was brought back). The pictures a video has had stay
    stored as long as the video does, so any of them can be brought back.
    """

    class Kind(models.TextChoices):
        UPLOADED = "uploaded", "Uploadet"
        NEW_VERSION = "new_version", "Ny version uploadet"
        PROCESSED = "processed", "Færdigbehandlet"
        FAILED = "failed", "Kunne ikke behandles"
        EDITED = "edited", "Ændret"
        PUBLISHED = "published", "Udgivet"
        PREMIERED = "premiered", "Havde premiere"
        UNPUBLISHED = "unpublished", "Gjort til kladde igen"
        BINNED = "binned", "Lagt i papirkurven"
        RESTORED = "restored", "Hentet tilbage fra papirkurven"

    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    # Who did it; null for what the worker did, and for a resident since deleted.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(default=timezone.now)
    changes = models.JSONField(default=dict, blank=True)
    # The request this carried out, when other administrators had to agree to it.
    request = models.ForeignKey(
        ChangeRequest, null=True, blank=True, on_delete=models.SET_NULL, related_name="events"
    )

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.video}"
