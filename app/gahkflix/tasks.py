"""GAHKFlix's background jobs. The encodes run on the `media` queue, one at a time (settings.py).

THE CLAIM IS THE LOCK, as in photo_album.tasks: a file moves QUEUED -> PROCESSING in one UPDATE, so
of two workers handed the same id exactly one gets it. A worker that dies mid-encode stops its
heartbeat, and `recover_stalled` puts the file back in the queue — at most MAX_ATTEMPTS times, so a
file that kills the worker every time is given up on instead of killing it every quarter hour.

A FILE THAT COULD NOT BE PROCESSED IS A FAILED JOB. process_video_file raises rather than returning
False, so the worker-jobs page lists it as failed, with why, and not as a success.
"""

import logging

from celery import Task, shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.db.models import F, Q
from django.utils import timezone

from core.job_progress import stopped_reason

from . import services
from .models import FileState, Video, VideoFile

logger = logging.getLogger(__name__)

# A two-hour film at Full HD and HD on a small box takes a while. What tells a slow encode from a
# dead one is its heartbeat (services.HEARTBEAT_TIMEOUT), and one that runs but gets nowhere is
# stopped by the watchdog (core.job_progress), so this is only the ceiling: the photo album's.
PROCESS_TIME_LIMIT = 12 * 60 * 60
PROCESS_SOFT_TIME_LIMIT = PROCESS_TIME_LIMIT - 300


class WorkerLost(Exception):
    """A message sent again after its worker died found the file still claimed by its own first run."""


def _claim(file_id: int, task_id: str) -> bool:
    return bool(
        VideoFile.objects.filter(pk=file_id, state=FileState.QUEUED).update(
            state=FileState.PROCESSING,
            task_id=task_id,
            heartbeat_at=timezone.now(),
            attempts=F("attempts") + 1,
            progress=0,
            error="",
        )
    )


def _give_up(video_file: VideoFile, reason: str) -> None:
    VideoFile.objects.filter(pk=video_file.pk).update(
        state=FileState.FAILED, error=reason, completed_at=timezone.now()
    )
    services.record_failure(video_file, reason)


@shared_task(bind=True, time_limit=PROCESS_TIME_LIMIT, soft_time_limit=PROCESS_SOFT_TIME_LIMIT)
def process_video_file(self: Task, file_id: int) -> bool:
    """Encode one committed upload, if it is still waiting and nobody else has it.

    Returns False when there is nothing for it to do (another worker has the file, or it is done) or
    the file was refused (a duplicate, no video in it). A file that could not be encoded, or whose
    worker died encoding it, raises.
    """
    task_id = self.request.id or ""
    if not _claim(file_id, task_id):
        # Sent again after its worker was killed (CELERY_TASK_REJECT_ON_WORKER_LOST): the file is
        # still claimed under this very message's id, and nobody is coming back to it. The dead run
        # counted its attempt; recover_stalled sends the file again once its heartbeat is old.
        mine = VideoFile.objects.filter(pk=file_id, state=FileState.PROCESSING, task_id=task_id)
        if task_id and (lost := mine.first()) is not None:
            raise WorkerLost(
                f"The worker processing {lost.name_and_size} was lost (killed: out of memory, or a "
                f"redeploy). recover_stalled sends it again within half an hour, up to {services.MAX_ATTEMPTS} "
                "attempts in all."
            )
        return False
    video_file = VideoFile.objects.select_related("video", "video__uploaded_by").get(pk=file_id)
    logger.info(
        "Processing %s, attempt %d, for video %s (%s)",
        video_file.name_and_size,
        video_file.attempts,
        video_file.video_id,
        video_file.video.title,
    )
    try:
        return services.process_file(video_file)
    except services.NotProcessed:
        raise  # already FAILED, and the uploader told
    except SoftTimeLimitExceeded as exc:
        if why := stopped_reason():  # the watchdog: it stopped getting anywhere
            _give_up(video_file, "Behandlingen gik i stå.")
            raise services.NotProcessed(f"{video_file.name_and_size}: {why} Gave up.") from exc
        _give_up(video_file, "Behandlingen tog for lang tid.")
        raise services.NotProcessed(f"{video_file.name_and_size} ran past its time limit; gave up.") from exc
    except Exception:
        if video_file.attempts >= services.MAX_ATTEMPTS:
            _give_up(video_file, "Behandlingen mislykkedes gentagne gange.")
        else:
            # Back in the queue; recover_stalled sends it again once the heartbeat is old enough.
            VideoFile.objects.filter(pk=file_id, state=FileState.PROCESSING).update(state=FileState.QUEUED)
        raise


@shared_task(time_limit=60 * 60, soft_time_limit=55 * 60)
def redraw_frames(video_id: int) -> int:
    video = Video.objects.select_related("file").filter(pk=video_id).first()
    return services.redraw_frames(video) if video else 0


@shared_task(time_limit=2 * 60 * 60, soft_time_limit=2 * 60 * 60 - 300)
def embed_subtitles(file_id: int) -> bool:
    """Put a file's subtitle tracks into its renditions (services.embed_subtitles), if they are not
    there yet. A remux that fails raises, so the job is listed as failed; the nightly housekeeping
    sends the file again."""
    video_file = VideoFile.objects.select_related("video").filter(pk=file_id).first()
    if video_file is None:
        return False
    try:
        return services.embed_subtitles(video_file)
    except SoftTimeLimitExceeded as exc:
        raise services.NotProcessed(
            f"Putting the subtitles into {video_file.name_and_size} ran too long."
        ) from exc


@shared_task
def delete_unused_renditions(keys: list[str]) -> int:
    """Renditions a remux replaced, once no player may still be reading them (services.delete_later)."""
    return services.delete_unused_renditions(keys)


@shared_task
def recover_stalled() -> int:
    """Every quarter hour: send again what a lost worker or a lost message left waiting."""
    cutoff = timezone.now() - services.HEARTBEAT_TIMEOUT
    dead = VideoFile.objects.filter(state=FileState.PROCESSING, heartbeat_at__lt=cutoff)
    for video_file in dead.filter(attempts__gte=services.MAX_ATTEMPTS).select_related("video"):
        _give_up(video_file, "Behandlingen blev afbrudt for mange gange.")
    dead.update(state=FileState.QUEUED)
    waiting = VideoFile.objects.filter(state=FileState.QUEUED).filter(
        Q(heartbeat_at__lt=cutoff) | Q(heartbeat_at__isnull=True, created_at__lt=cutoff)
    )
    count = 0
    for file_id in waiting.values_list("pk", flat=True):
        VideoFile.objects.filter(pk=file_id).update(heartbeat_at=timezone.now())
        process_video_file.delay(file_id)
        count += 1
    return count


@shared_task
def housekeeping() -> str:
    """Nightly: empty the bin after 30 days and unpublished drafts after 90, let old requests expire,
    delete stored files nothing refers to, and send a few files whose renditions do not carry their
    subtitle tracks yet (services.queue_missing_embeds)."""
    binned, drafts = services.purge()
    expired = services.expire_requests()
    sweep = services.sweep_orphans()
    embeds = services.queue_missing_embeds()
    logger.info(
        "Purged %d binned video(s) and %d abandoned draft(s); %d request(s) expired; "
        "%d unreferenced file(s) deleted of %d stored%s; %d file(s) sent to have their subtitles put in.",
        binned,
        drafts,
        expired,
        len(sweep.deleted),
        sweep.stored,
        " (sweep refused)" if sweep.refused else "",
        embeds,
    )
    return (
        f"{binned} binned, {drafts} drafts, {expired} requests, {len(sweep.deleted)} orphans, "
        f"{embeds} subtitle embeds"
    )


@shared_task
def announce_released() -> int:
    """At a premiere's minute (services._line_up): tell everybody about what has come out."""
    return services.announce_released()


@shared_task
def announce_premieres() -> str:
    """Every quarter hour: announce what has come out unannounced, and line up the premieres of the
    next 20 minutes to be announced on their minute."""
    announced, lined_up = services.announce_premieres()
    return f"{announced} announced, {lined_up} lined up"


@shared_task
def warn_unpublished_premieres() -> int:
    """Daily: tell uploaders about their drafts with a premiere ahead that are not published."""
    return services.warn_unpublished_premieres()


@shared_task
def weekly_draft_reminders() -> int:
    """Mondays: remind uploaders of their unpublished drafts, and give the administrators an overview."""
    return services.send_weekly_draft_reminders()


@shared_task
def warn_expiring_drafts() -> int:
    """Daily: the day before a draft is deleted, warn its uploader and the administrators."""
    return services.warn_expiring_drafts()
