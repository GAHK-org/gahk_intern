"""Django settings for the GAHK rewrite (config project).

Schema/decisions: see ../02-schema-etl.md. Target DB is PostgreSQL (via DATABASE_URL).
"""

import os
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import dj_database_url
from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-insecure-change-me")
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# Behind Coolify/Traefik, TLS is terminated at the proxy and plain HTTP is forwarded to uvicorn.
# Trust the forwarded-proto header so request.is_secure(), CSRF, and secure cookies see HTTPS —
# without this, every form POST (login included) fails CSRF in prod.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# Full https origins that may POST (scheme required, comma-separated), e.g.
# "https://intern.gahk.dk". Set in the environment for prod.
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o]
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
# Host-only cookies (no Domain attribute): the intranet's session must reach intern.gahk.dk and
# nothing else. It used to be ".gahk.dk", shared with the public site — which now runs on separate,
# less trusted webhosting that must never see an intranet session. New names as well, because a
# browser keeps the old ".gahk.dk" `sessionid` until it expires and would otherwise send two cookies
# of the same name to intern.gahk.dk.
# In production the names carry the __Host- prefix: the browser then accepts them only host-only,
# Secure and on Path=/, so a compromised gahk.dk cannot plant a ".gahk.dk" cookie of the same name
# that intern would read (it is same-site). Development serves plain http, where a __Host- cookie
# (which must be Secure) would be refused, so it keeps the bare names.
SESSION_COOKIE_DOMAIN = None
SESSION_COOKIE_NAME = "intern_sessionid" if DEBUG else "__Host-intern_sessionid"
CSRF_COOKIE_NAME = "intern_csrftoken" if DEBUG else "__Host-intern_csrftoken"
# When this browser last changed something here, so a page brought back by Back can tell it is out of
# date (core.back_navigation). Not a secret: it holds a time and nothing else.
LAST_WRITE_COOKIE_NAME = "intern_last_write" if DEBUG else "__Host-intern_last_write"

# Absolute base of THIS site, for links that leave the request: mail sent off the request thread
# (residents.tasks, core.admin_summary), push payloads opened by a service worker, calendar exports.
SITE_URL = os.environ.get("SITE_URL", "http://localhost:8000" if DEBUG else "https://intern.gahk.dk")
# The public site (gahk_web, separate hosting) — where "Til GAHK-forsiden" goes.
PUBLIC_SITE_URL = os.environ.get("PUBLIC_SITE_URL", "https://gahk.dk")
# Where cms.tasks reaches gahk.dk's sync API (/api/*), and the key both ends sign requests with
# (gahk.dk's config.ini `[sync] key`). Empty key: syncing is off — every gahk.dk task logs and does
# nothing, and the Hjemmeside editor still saves. In dev the default points at gahk_web's devserver.
GAHK_WEB_URL = os.environ.get("GAHK_WEB_URL", "http://127.0.0.1:8810" if DEBUG else "https://gahk.dk")
GAHK_WEB_KEY = os.environ.get("GAHK_WEB_KEY", "")
# The non-secret "gahk_editor=1" cookie intern keeps on a CMS editor's browser (cms.middleware), so
# gahk.dk can show its "Rediger siden" link (it only links here; intern still checks the role).
# Shared with gahk.dk through the parent domain; host-only in development, where the two run on
# different ports.
EDITOR_HINT_COOKIE_DOMAIN = os.environ.get("EDITOR_HINT_COOKIE_DOMAIN", "" if DEBUG else ".gahk.dk") or None

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_celery_beat",
    # GAHK domains
    "audit",
    "core",
    "residents",
    "admissions",
    "cms",
    "ak",
    "rooms",
    "oelkaelder",
    "stats",
    "den_hurtige",
    "opslagstavle",
    "events",
    "calendars",
    "reparationer",
    "photo_album",
    "notifications",
    "gahkflix",
    "drive",
    "regnskab",
    "search",
]

MIDDLEWARE = [
    # /healthz and /health, before anything checks the Host header — see core/health.py.
    "core.health.HealthCheckMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # Each request is one source of audit events: its resident, its address (audit.trail).
    "audit.middleware.AuditContext",
    # The "gahk_editor" hint cookie for gahk.dk's "Rediger siden" (EDITOR_HINT_COOKIE_DOMAIN).
    # Needs the user; set or deleted only when its state changes, never on static files or media.
    "cms.middleware.EditorHintCookie",
    "core.middleware.KitchenAccountGate",
    "django.contrib.messages.middleware.MessageMiddleware",
    # Stamps each page with its request time and sets the last-write cookie; see core/back_navigation.py.
    "core.back_navigation.LastWriteCookie",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # No visit counter: gahk.dk counts its own visits, and cms.tasks.sync_gahk_web pulls the totals.
    # DEBUG only: presigned URLs follow the host the page was opened on, so a phone on the LAN works.
    "core.middleware.PresignForRequestHost",
]

ROOT_URLCONF = "config.urls"
ASGI_APPLICATION = "config.asgi.application"

# Where live updates travel between the view that writes and the sockets that listen (core.live).
# In-memory, which is exactly right while `web` is ONE uvicorn process (DEPLOY.md §4): the view and
# every socket share that process, and there is nothing to run or to fail. It stops being right the
# moment there are two — `--workers 3` or a second replica — because a signal sent in one process
# never reaches sockets held by another. Pages then fall back to their slow poll and keep working,
# just less live; the fix is a shared layer (channels_redis and a Redis service), not this setting.
#
# group_expiry is raised from Channels' default of one day, which silently drops a socket from its
# topic 24 hours after it joined while the socket itself stays open. The page then believes it is
# live, has switched its 5s poll off, and hears nothing: a Den Hurtige tab left open on a desktop
# overnight would only update once a minute from then on. Membership is removed on disconnect
# anyway, so the expiry only guards against leaks, and in one process a leak cannot outlive it.
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
        "CONFIG": {"group_expiry": 60 * 60 * 24 * 365},
    }
}

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.navigation",
                "core.back_navigation.rendered",
                "notifications.context_processors.notifications",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    if DEBUG:
        DATABASE_URL = "postgres://gahk:gahk@localhost:5432/gahk"
    else:
        raise ImproperlyConfigured("DATABASE_URL must be configured outside development.")

DATABASES = {"default": dj_database_url.config(default=DATABASE_URL, conn_max_age=600)}

# Under ASGI (config/asgi.py sets DATABASE_POOL) Django runs each request on a thread of its own, and
# a persistent connection opened there is never closed: the request ends, its thread goes, and the
# connection stays open until the process exits. In production that filled Postgres's 100
# connections — a photo album's thumbnails are a request each, so browsing albums got there fast —
# and from then on every page was a 500 until the next redeploy. Django's advice for ASGI is a pool
# instead of persistent connections: a request borrows a connection and hands it back when it ends,
# and max_size bounds what the process holds however many requests run at once (a request beyond it
# waits for one, up to the pool's 30-second timeout).
# Celery, manage.py and the tests are not ASGI and keep conn_max_age: their threads live on.
if os.environ.get("DATABASE_POOL") == "1":
    DATABASES["default"]["CONN_MAX_AGE"] = 0  # the pool refuses to run alongside persistent connections
    DATABASES["default"].setdefault("OPTIONS", {})["pool"] = {"min_size": 2, "max_size": 20}

# --- Auth (01-infrastructure.md A4/A5; 02-schema-etl.md §1.6) ---
AUTH_USER_MODEL = "residents.Resident"

# First hasher = default for new/upgraded passwords. The legacy hasher (last) only verifies the old
# unsalted sha256 hashes, then Django re-hashes on next login (upgrade-on-login, scope §5).
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.ScryptPasswordHasher",
    "core.hashers.GahkLegacySHA256PasswordHasher",
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Password-reset links expire after 2 hours (F-014 decision, 2026-06).
PASSWORD_RESET_TIMEOUT = 7200

# The audit trail (audit.trail). A registered model written outside trail.event() is recorded as an
# "unclaimed" event; from a request or a job that is a missing event(), logged as a warning — except
# under these paths, where unclaimed is how writes are recorded: the Django admin has no events of its
# own, so each of its saves becomes "<kind>.updated" with the admin's resident and every field.
AUDIT_UNCLAIMED_PATHS = ("/django-admin/",)

LANGUAGE_CODE = "da"
TIME_ZONE = "Europe/Copenhagen"
USE_I18N = True
USE_TZ = True

# Celery persists queued messages and task results in PostgreSQL. Keeping this separate allows a
# dedicated queue database later, while local and production defaults share the Django database.
CELERY_DATABASE_URL = os.environ.get("CELERY_DATABASE_URL", DATABASE_URL)
# Django accepts `postgres://`; SQLAlchemy requires the explicit PostgreSQL dialect and driver.
if CELERY_DATABASE_URL.startswith("postgres://"):
    CELERY_DATABASE_URL = CELERY_DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif CELERY_DATABASE_URL.startswith("postgresql://"):
    CELERY_DATABASE_URL = CELERY_DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", f"sqla+{CELERY_DATABASE_URL}")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", f"db+{CELERY_DATABASE_URL}")
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
CELERY_TIMEZONE = TIME_ZONE
# Keep work on the broker until it completes. If a worker process is killed, Celery rejects the
# unacknowledged delivery so it can be picked up when a worker is available again.
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
# Without this, Celery stores only status/result/traceback and leaves `name`, `worker`, `queue` and
# `retries` NULL in celery_taskmeta — which are four of the columns the siteadmin worker-jobs page
# selects and displays, so "Worker", "Kø" and "Forsøg" were permanently blank there.
CELERY_RESULT_EXTENDED = True
# Never expire results by age: Celery's own cleanup would delete failed jobs along with the rest.
# core.tasks.purge_worker_job_results deletes successful ones after a month, and others only from
# piles of more than 1000 of one task and status, once 60 days old.
CELERY_RESULT_EXPIRES = None
# A management command run from a task (`purge_photo_album`, …) prints its summary to stdout, which
# the worker redirects into logging — at WARNING by default, so every routine "Removed 0 item(s)"
# showed up as a warning in the job's stored log (core/worker_logs.py) and the worker's own output.
CELERY_WORKER_REDIRECT_STDOUTS_LEVEL = "INFO"
# The default ceiling for a scheduled job: generous for a sweep, and short enough that a wedged one
# does not hold a worker slot all night. The two photo-album jobs legitimately run longer and set
# their own limits at the task — see photo_album/tasks.py::ENCODE_TASK_TIME_LIMIT.
#
# Redelivery from the two settings above does NOT re-run a lost download or import: by then its row
# is BUILDING under the message's own task id, which the task takes as its worker having died and
# marks failed (photo_album.tasks._claim_job). Redelivery is not the whole safety net, either — a
# worker container killed outright redelivers nothing — so fail_stalled_downloads and
# fail_stalled_imports also sweep for jobs that stopped reporting progress. A media row is rescued
# by its claim expiring.
CELERY_TASK_TIME_LIMIT = 900
# One message at a time per worker process. The default of four lets a process sit on three more
# while it runs an hour-long encode — messages the other worker could have started, and that are
# lost rather than redelivered if the container is killed with them in hand.
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# Two workers, so a quick job never waits behind an encode: everything defaults to "celery", run by
# `worker`; what reads or writes whole media files goes to "media", run by `worker-media` one job at
# a time (docker-compose.prod.yml). One at a time is also what keeps the box out of the OOM killer:
# an import, a ZIP build and an ffmpeg encode side by side is what ran it out of memory.
#
# Photo thumbnails are the exception, chosen when they are queued (photo_album.tasks.
# queue_derivatives): their own "thumbnails" queue, which `worker` takes from by turns with
# "celery". The route below is only the fallback for a derivative queued any other way.
# The Celery processes /health expects a fresh heartbeat from (core/heartbeat.py): each worker's
# node name before the "@" (the -n in docker-compose.prod.yml), and "beat".
HEALTH_PROCESSES = [p for p in os.environ.get("HEALTH_PROCESSES", "default,media,beat").split(",") if p]

CELERY_TASK_ROUTES = {
    # To the worker whose /tmp holds the job directories it clears (core.job_directories).
    "core.tasks.remove_abandoned_job_directories": {"queue": "media"},
    "photo_album.tasks.build_media_derivatives": {"queue": "media"},
    "photo_album.tasks.build_album_download": {"queue": "media"},
    "drive.tasks.build_zip": {"queue": "media"},
    "photo_album.tasks.process_album_import": {"queue": "media"},
    "photo_album.tasks.process_album_merge": {"queue": "media"},
    "photo_album.tasks.backfill_media_hashes": {"queue": "media"},
    "photo_album.tasks.reencode_enlarged_video": {"queue": "media"},
    "photo_album.tasks.settle_media_dates": {"queue": "media"},
    "photo_album.tasks.measure_photo_album_storage": {"queue": "media"},
    "gahkflix.tasks.process_video_file": {"queue": "media"},
    "gahkflix.tasks.redraw_frames": {"queue": "media"},
    # Explicitly the default queue: small HTTP exchanges with gahk.dk that an editor is waiting on,
    # which must not sit behind an hour of video encoding on "media". (A publish may read and send
    # a few images; the first one imports the legacy images once, which is the heaviest it gets.)
    "cms.tasks.publish_gahk_web": {"queue": "celery"},
    "cms.tasks.sync_gahk_web": {"queue": "celery"},
    "cms.tasks.rebuild_gahk_web": {"queue": "celery"},
    "cms.tasks.nudge_gahk_web_update": {"queue": "celery"},
}

# A local migration client uses this bearer token to submit album ZIP imports as the non-login
# System resident. Leave blank to disable token-authenticated imports.
PHOTO_ALBUM_IMPORT_TOKEN = os.environ.get("PHOTO_ALBUM_IMPORT_TOKEN", "")
PHOTO_ALBUM_SYSTEM_IMPORT_EMAIL = os.environ.get("PHOTO_ALBUM_SYSTEM_IMPORT_EMAIL", "system@gahk.dk")
# `manage.py delete_photo_album` refuses anything created or uploaded on or after this date
# (YYYY-MM-DD). Blank means the command's own default, 2026-10-01; a date in the future is refused.
PHOTO_ALBUM_DELETE_PROTECTED_FROM = os.environ.get("PHOTO_ALBUM_DELETE_PROTECTED_FROM", "")
CELERY_BEAT_SCHEDULE = {
    # gahk.dk (cms.tasks): every 2 minutes, compare content revisions (republish on a mismatch) and
    # pull the optagelse applications and visit counts waiting on the webhost. Often, because an
    # application waits there until this runs, and the webhost holds no durable copy of it.
    "sync-gahk-web": {
        "task": "cms.tasks.sync_gahk_web",
        "schedule": crontab(minute="*/2"),
    },
    # 00:05, just after midnight: gahk.dk re-renders, so "kommende begivenheder" drops yesterday's.
    "rebuild-gahk-web": {
        "task": "cms.tasks.rebuild_gahk_web",
        "schedule": crontab(minute=5, hour=0),
    },
    # The webhost's ONLY update trigger: there is no cron job there, by decision. Odd minutes, so it
    # never coincides with the 2-minute sync above.
    "nudge-gahk-web-update": {
        "task": "cms.tasks.nudge_gahk_web_update",
        "schedule": crontab(minute="1-59/15"),
    },
    "purge-expired-applications": {
        "task": "admissions.tasks.purge_expired_applications",
        "schedule": crontab(minute=20, hour=3),
    },
    # Rows stop showing at their TTL by comparison (Notification.objects.active); this only frees
    # the space, a month later, once the admin statistics are done counting them.
    "purge-expired-notifications": {
        "task": "notifications.tasks.purge_expired_notifications",
        "schedule": crontab(minute=30, hour=3),
    },
    "purge-orphaned-notice-images": {
        "task": "opslagstavle.tasks.purge_orphaned_images",
        "schedule": crontab(minute=40, hour=3),
    },
    "archive-finished-repairs": {
        "task": "reparationer.tasks.archive_finished_repairs",
        "schedule": crontab(minute=50, hour=3),
    },
    "purge-expired-events": {
        "task": "events.tasks.purge_expired_events",
        "schedule": crontab(minute=0, hour=4),
    },
    # 04:15: an upload finished but never submitted — 04:10 is the AK assessment on the 1st.
    "purge-orphaned-photo-album-import-archives": {
        "task": "photo_album.tasks.purge_orphaned_import_archives",
        "schedule": crontab(minute=15, hour=4),
    },
    "purge-expired-photo-album-downloads": {
        "task": "photo_album.tasks.purge_expired_downloads",
        "schedule": crontab(minute=20, hour=4),
    },
    # 04:30, not 04:10: at 04:10 it ran on top of `apply-ak-monthly-assessment` on the 1st of every
    # month. Every job here is staggered so two never run together on the one small box, and this
    # was the one pair that wasn't. (The collision is older than Celery — the cron table in
    # DEPLOY.md §4b had `purge_photo_album` and `ak_monthly_assessment` both at 04:10 — so it was
    # carried over rather than introduced, but it is fixed here rather than carried further.)
    "purge-expired-photo-album-media": {
        "task": "photo_album.tasks.purge_expired_media",
        "schedule": crontab(minute=30, hour=4),
    },
    "apply-ak-monthly-assessment": {
        "task": "ak.tasks.apply_monthly_assessment",
        "schedule": crontab(minute=10, hour=4, day_of_month=1),
    },
    # Each mail queues its own delivery, and a run the rate limit stops schedules the next; this
    # only sends what is left if one of those messages was lost (core.mail), and gives up on mail
    # whose lifetime has run out.
    "deliver-mail": {
        "task": "core.tasks.deliver_mail",
        "schedule": crontab(minute="*/5"),
    },
    # Every quarter of an hour, matching JOB_STALLED_AFTER: what it clears is a download the
    # resident is still watching a spinner for, so the gap between "the worker died" and "the page
    # says so" is the thing being minimised. Off the hour, like everything else here.
    "fail-stalled-photo-album-downloads": {
        "task": "photo_album.tasks.fail_stalled_downloads",
        "schedule": crontab(minute="5-59/15"),
    },
    # The same for imports, which the import page and the Dropbox script are waiting on.
    "fail-stalled-photo-album-imports": {
        "task": "photo_album.tasks.fail_stalled_imports",
        "schedule": crontab(minute="10-59/15"),
    },
    # And for album merges, which the album page is waiting on.
    "fail-stalled-photo-album-merges": {
        "task": "photo_album.tasks.fail_stalled_merges",
        "schedule": crontab(minute="7-59/15"),
    },
    # Sends again a GAHKFlix encode whose worker stopped reporting (gahkflix.tasks.recover_stalled).
    "recover-stalled-gahkflix-encodes": {
        "task": "gahkflix.tasks.recover_stalled",
        "schedule": crontab(minute="13-59/15"),
    },
    # Lines up each GAHKFlix premiere of the next 20 minutes to be announced on its minute, and
    # announces any that came out unannounced (gahkflix.services.announce_premieres). Not every
    # minute: that is 1440 jobs a day on the worker-jobs page for a handful of premieres a year.
    # Free quarter-hour minutes, off the */15 sweeps above and the 2-minute gahk.dk sync.
    "gahkflix-announce-premieres": {
        "task": "gahkflix.tasks.announce_premieres",
        "schedule": crontab(minute="3-59/15"),
    },
    # GAHKFlix's bin and expired requests after 30 days, unpublished drafts after 90, and stored files
    # nothing refers to (gahkflix.services.sweep_orphans).
    "gahkflix-housekeeping": {
        "task": "gahkflix.tasks.housekeeping",
        "schedule": crontab(minute=25, hour=4),
    },
    # Reminders about unpublished drafts go out in the day, not with the night's sweeps: they are
    # read by people, and a push at 04:25 wakes them.
    "gahkflix-weekly-draft-reminders": {
        "task": "gahkflix.tasks.weekly_draft_reminders",
        "schedule": crontab(minute=5, hour=10, day_of_week=1),
    },
    # In the day, like GAHKFlix's: Fotogruppen reads it, and nobody wants it at night.
    "photo-album-remind-approvals": {
        "task": "photo_album.tasks.remind_approvals",
        "schedule": crontab(minute=20, hour=10),
    },
    "gahkflix-warn-expiring-drafts": {
        "task": "gahkflix.tasks.warn_expiring_drafts",
        "schedule": crontab(minute=15, hour=10),
    },
    # Daily, after the draft warnings: a draft with a premiere ahead is not published yet, and will
    # have no premiere unless it is (gahkflix.services.warn_unpublished_premieres).
    "gahkflix-warn-unpublished-premieres": {
        "task": "gahkflix.tasks.warn_unpublished_premieres",
        "schedule": crontab(minute=20, hour=10),
    },
    "purge-worker-job-logs": {
        "task": "core.tasks.purge_worker_job_logs",
        "schedule": crontab(minute=40, hour=4),
    },
    # Hourly: a job whose worker died under it is otherwise listed as running for good. It can
    # only be told apart once it is past its time limit, so there is nothing to gain from sooner.
    "close-lost-worker-jobs": {
        "task": "core.tasks.close_lost_jobs",
        "schedule": crontab(minute=35),
    },
    # Hourly: the backstop for the sweep each new worker process does as it starts. On "media" it
    # waits behind a running encode, which is fine: that encode's own directory is the one in use.
    "remove-abandoned-job-directories": {
        "task": "core.tasks.remove_abandoned_job_directories",
        "schedule": crontab(minute=25),
    },
    "purge-worker-job-results": {
        "task": "core.tasks.purge_worker_job_results",
        "schedule": crontab(minute=45, hour=4),
    },
    # 04:50, after every other sweep: the rows it deletes are the messages those sweeps were
    # delivered on, so running it last keeps one night's work visible in the table while that work
    # is still happening.
    "purge-delivered-broker-messages": {
        "task": "core.tasks.purge_delivered_broker_messages",
        "schedule": crontab(minute=50, hour=4),
    },
    # 03:10: the audit trail's retention, a year for logins and reset requests and five years for the
    # rest (audit migration 0002).
    "purge-expired-audit-events": {
        "task": "audit.tasks.purge_expired",
        "schedule": crontab(minute=10, hour=3),
    },
    "purge-outgoing-mail": {
        "task": "core.tasks.purge_outgoing_mail",
        "schedule": crontab(minute=55, hour=4),
    },
    "process-photo-album-media": {
        "task": "photo_album.tasks.process_pending_media",
        # Uploads enqueue their own derivative build on commit. This is only the nightly recovery
        # pass for broker messages lost while unavailable or work stranded by a killed worker.
        "schedule": crontab(minute=0, hour=2),
    },
    # 02:40, after the derivative recovery pass at 02:00. Only rows stored before hashing existed
    # need it; each run reads originals for at most HASH_BACKFILL_BUDGET and leaves the rest for
    # the next night, so the deploy needs no manual step and the box is never held for long.
    "backfill-photo-album-hashes": {
        "task": "photo_album.tasks.backfill_media_hashes",
        "schedule": crontab(minute=40, hour=2),
    },
    # 03:05, once the hash backfill's twenty minutes are up. Reads originals stored before XMP and
    # IPTC were read for at most DATE_REREAD_BUDGET, then settles every album's approximate dates.
    "settle-photo-album-dates": {
        "task": "photo_album.tasks.settle_media_dates",
        "schedule": crontab(minute=5, hour=3),
    },
    # 05:00, after the night's purges, so the dashboard shows what is left. Lists the bucket's
    # photo-album prefixes: a thousand objects a request, a few minutes for the whole archive.
    "measure-photo-album-storage": {
        "task": "photo_album.tasks.measure_photo_album_storage",
        "schedule": crontab(minute=0, hour=5),
    },
    "remind-rsvp-deadlines": {
        "task": "events.tasks.remind_rsvp_deadlines",
        "schedule": crontab(minute=0, hour=17),
    },
    "email-oelkaelder-monthly-statements": {
        "task": "oelkaelder.tasks.send_monthly_statements",
        "schedule": crontab(minute=10, hour=6, day_of_month=1),
    },
    # The month that just ended, to everyone with Django-admin access. In the day, after the night's
    # sweeps and the AK charge: people read it.
    "email-admin-monthly-summary": {
        "task": "core.tasks.send_admin_monthly_summary",
        "schedule": crontab(minute=5, hour=9, day_of_month=1),
    },
    # Drive (drive.structure): a folder for every embedsgruppe, and the next period's and year's
    # folders from two weeks before they begin.
    "drive-ensure-structure": {
        "task": "drive.tasks.ensure_structure",
        "schedule": crontab(minute=20, hour=0),
    },
    # Drive (drive.operations.empty_bin): what has been in the bin for 30 days goes for good, with
    # the bytes no version points at any more.
    "drive-empty-bin": {
        "task": "drive.tasks.empty_bin",
        "schedule": crontab(minute=40, hour=3),
    },
    # Drive (drive.locks.auto_lock): files and folders with nothing new for a year are locked.
    "drive-auto-lock": {
        "task": "drive.tasks.auto_lock",
        "schedule": crontab(minute=50, hour=3),
    },
    # Drive (drive.shared.run_expiry): Delte mapper are deleted or archived the day after they
    # expire, and their moderators warned 14 days before. In the morning, so the warning is read.
    "drive-shared-expiry": {
        "task": "drive.tasks.shared_expiry",
        "schedule": crontab(minute=15, hour=7),
    },
    # Drive (drive.preview): an upload queues its own image preview; this queues again those a lost
    # message or a killed worker left waiting.
    "drive-image-previews": {
        "task": "drive.tasks.queue_stranded_previews",
        "schedule": crontab(minute=10, hour=2),
    },
    # Drive (drive.zips.expire): a zip can be fetched for a day, then goes with its bytes.
    "drive-expire-zips": {
        "task": "drive.tasks.expire_zips",
        "schedule": crontab(minute=30, hour=3),
    },
}

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]  # holds the Vite-built bundle (static/dist/)

# Media (user uploads) always go to object storage: Hetzner in production, SeaweedFS for local dev
# (docker-compose.yml's `s3` service) — there is no local-disk fallback. STORAGES["default"]
# below is unconditionally core.storage.MediaS3Storage, so a missing or wrong S3_BUCKET is a loud
# S3 error on the first upload, not a silent switch to writing files onto a disk nobody backs up.
#
# The one place local disk survives is the test suite: tests/conftest.py's autouse fixture
# overrides STORAGES["default"] to plain FileSystemStorage for every test, so pytest never touches
# a real bucket. That override is test-only — nothing here grants the same thing anywhere else.
#
# MEDIA_URL stays "/media/" regardless: it is a prefix of content stored in the database, and
# core.checks (core.E007-E009) refuses to start the process if it or the backend's URLs ever stop
# matching. core/storage.py has the full argument.
#
# Defaults describe the SeaweedFS container docker-compose.yml runs for local dev (bucket, credentials,
# endpoint, path-style addressing), not Hetzner — so S3 works out of the box on a fresh checkout with
# no app/.env at all. Gated on DEBUG rather than unconditional: DEPLOY.md requires DJANGO_DEBUG=0 in
# production, so these defaults can never be what a real deploy silently runs on.
S3_BUCKET = os.environ.get("S3_BUCKET", "gahk-s3" if DEBUG else "")
# fsn1 (Falkenstein) / nbg1 (Nuremberg) / hel1 (Helsinki). Keep this in the same location as the VM:
# traffic inside eu-central does not count against the account's egress allowance.
S3_LOCATION = os.environ.get("S3_LOCATION", "fsn1")

# Overridable for S3-compatible endpoints that are not Hetzner — namely the SeaweedFS container
# docker-compose.yml runs for local dev. Path-style addressing is required there: it has no
# wildcard TLS certificate for virtual-hosted-style requests, and unlike Hetzner it is reached over
# plain HTTP on the docker network.
S3_ENDPOINT_URL = os.environ.get(
    "S3_ENDPOINT_URL", "http://localhost:9000" if DEBUG else f"https://{S3_LOCATION}.your-objectstorage.com"
)
S3_ADDRESSING_STYLE = os.environ.get("S3_ADDRESSING_STYLE", "path" if DEBUG else "virtual")

# The endpoint a BROWSER can actually reach, for presigned URLs only — everything else (uploads,
# HEAD, delete, ...) keeps using S3_ENDPOINT_URL above, which this process itself resolves fine.
# The two differ only under `task dev` (the dockerized `web` service): Django reaches SeaweedFS over the
# compose network at http://s3:8333, but the browser that follows the presigned URL is on the
# HOST, which can only reach the published port at http://localhost:9000. Signing the URL with
# the wrong host is not cosmetic — SigV4 signs the Host header, so the bucket 403s a request whose
# Host does not match the one it was signed for, and rewriting the URL string afterwards cannot fix
# that either. `task dev:local` and production both leave this unset, since S3_ENDPOINT_URL there is
# already reachable from wherever the browser runs. In DEBUG, a page opened from another machine on
# the network signs for that machine's view of this host instead (core.storage.presigning_endpoint).
S3_PUBLIC_ENDPOINT_URL = os.environ.get("S3_PUBLIC_ENDPOINT_URL", "") or S3_ENDPOINT_URL

# botocore >= 1.36 defaults to sending x-amz-checksum-crc32 with aws-chunked framing on every PUT,
# which S3-compatible providers — Hetzner AND SeaweedFS — mis-store or reject. botocore reads these
# straight out of the environment itself, never through Django, so setdefault() here is what makes
# uploads work without an app/.env at all; .setdefault leaves an explicit .env/real env var alone.
os.environ.setdefault("AWS_REQUEST_CHECKSUM_CALCULATION", "when_required")
os.environ.setdefault("AWS_RESPONSE_CHECKSUM_VALIDATION", "when_required")

_MEDIA_S3_OPTIONS = {
    "bucket_name": S3_BUCKET,
    # gahkdev/gahkdevsecret (the pair docker-compose.yml's `s3` service is started with) when nothing is configured — see S3_BUCKET above.
    "access_key": os.environ.get("S3_ACCESS_KEY", "gahkdev" if DEBUG else ""),
    "secret_key": os.environ.get("S3_SECRET_KEY", "gahkdevsecret" if DEBUG else ""),
    "endpoint_url": S3_ENDPOINT_URL,
    "region_name": S3_LOCATION,
    # Virtual-host style is what Hetzner documents: https://<bucket>.<loc>.your-objectstorage.com.
    # The bucket name must therefore be DNS-safe — lowercase, and NO DOTS, or TLS SNI against their
    # wildcard certificate fails for every request. SeaweedFS (local dev) overrides this to "path" via
    # S3_ADDRESSING_STYLE, since it has no such certificate.
    "addressing_style": S3_ADDRESSING_STYLE,
    "signature_version": "s3v4",
    # None, not "private". Hetzner implements bucket policies and not S3 ACLs, and rejects the
    # x-amz-acl header outright.
    "default_acl": None,
    # The bucket is private; core.media.serve_media issues a presigned GET per request.
    "querystring_auth": True,
    # Kept in step with core.media.PRESIGN_TTL, which is what actually signs the URLs we serve.
    "querystring_expire": 3600,
    # FALSE, and django-storages defaults it to True — which skips Django's name-suffixing entirely.
    # Resident.profile_picture uploads to a flat "profile_pictures/" with no date and no uniquifier,
    # so with overwriting on, the second resident to upload an IMG_1234.jpg silently replaces the
    # first one's photo and the first one's row then points at somebody else's face.
    "file_overwrite": False,
    # Shares the bucket with the database backups under "backups/", so the prefix is a security
    # boundary, not tidiness — see core.storage.MEDIA_PREFIX. MediaS3Storage defaults it; named here
    # so the grep for "backups" finds this comment.
    "location": "media",
    "object_parameters": {"CacheControl": "private, max-age=604800"},
    # How much of a file opened for reading is held in memory before the rest goes to a temporary
    # file. django-storages defaults it to 0, which Python's SpooledTemporaryFile reads as "never
    # roll over" — so every `.open()` downloaded the WHOLE object into RAM: a video before its
    # encode, an album ZIP before its import. A ZIP of several hundred MB had the import worker at
    # 800 MB when the kernel's OOM killer took it.
    "max_memory_size": 10 * 1024 * 1024,
}

# Photo-album originals/derivatives (photo_album.storage.PhotoAlbumS3Storage): same bucket and
# credentials, but its OWN top-level key — "photo-album/…", never "media/photo-album/…". Unlike the
# options above, nothing here is served through Django: .url() returns a presigned bucket URL
# straight from S3, so "location" stays empty rather than "media" — see photo_album/storage.py.
PHOTO_ALBUM_S3_OPTIONS = {**_MEDIA_S3_OPTIONS, "location": ""}

# WhiteNoise hashed/compressed static in prod; plain storage in dev so {% static %} needs no manifest.
STORAGES = {
    "default": {"BACKEND": "core.storage.MediaS3Storage", "OPTIONS": _MEDIA_S3_OPTIONS},
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if DEBUG
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        )
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# Secrets (WiFi/calendar/SMTP) come from the environment (.env / vault), never source. (F-013)
LOGIN_URL = "login"
# A stale form (often a PWA's restored login page) explained instead of a bare 403 (residents.auth).
CSRF_FAILURE_VIEW = "residents.auth.csrf_failure"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"

# Email (core.mail, #397). Two backends, and the names are on purpose:
#   * the SETTING EMAIL_BACKEND is the outbox, always: every send_mail, ours or a third-party app's, is
#     stored as an OutgoingMail and sent from there. core.checks warns if anything replaces it.
#   * the ENV VAR EMAIL_BACKEND keeps meaning what it says to whoever sets it — where mail actually
#     goes — and becomes MAIL_DELIVERY_BACKEND, what the outbox sends through. Unset (dev), that is
#     the console backend, which prints each mail in the log of the process that sends it.
EMAIL_BACKEND = "core.mail.OutboxBackend"
MAIL_DELIVERY_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
# one.com refuses the account after ~25 mails in 5 minutes. Only bulk mail (core.mail.Kind.BULK:
# alumneregninger, ølkælder overviews) is held to this, counting every mail sent in the window; a
# password reset or a welcome mail goes out at once, in the room this leaves below one.com's limit.
MAIL_RATE_LIMIT = int(os.environ.get("MAIL_RATE_LIMIT", "10"))
MAIL_RATE_WINDOW = timedelta(minutes=5)
# Seconds before a send gives up on a mail server that does not answer. Django's default is to wait
# for ever, and a hung send holds the outbox's lock: every mail would wait for the job's time limit.
EMAIL_TIMEOUT = 30
EMAIL_HOST = os.environ.get("SMTP_HOST", "")
EMAIL_HOST_USER = os.environ.get("SMTP_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
EMAIL_PORT = int(os.environ.get("SMTP_PORT", "587"))
# Port 465 = implicit TLS/SMTPS (e.g. one.com's send.one.com); 587 = STARTTLS. Django forbids both.
EMAIL_USE_SSL = EMAIL_PORT == 465
EMAIL_USE_TLS = not EMAIL_USE_SSL
# Every mail goes out from MAIL_SENDER, a mailbox used for nothing but sending: SMTP_USER itself (one.com
# refuses any From that is not the account or an alias of it, "550 5.7.1 [M9]"). A mail shows whose it
# is by the name in front of the address (core.mail.sender) and sends replies to that group's own
# address (Reply-To); a mail without one gets DEFAULT_REPLY_TO (core.mail.queue).
# Check after changing the account:  manage.py check_mail_server you@example.com
MAIL_SENDER = os.environ.get("MAIL_SENDER", "besked@gahk.dk")
DEFAULT_FROM_EMAIL = f"GAHK Intern <{MAIL_SENDER}>"
DEFAULT_REPLY_TO = os.environ.get("DEFAULT_REPLY_TO", "noreply@gahk.dk")
# The groups' own addresses, where replies to their mails go. The alumneregning PDF also gives
# REGNSKAB_EMAIL as the address for questions.
INDSTILLING_EMAIL = os.environ.get("INDSTILLING_EMAIL", "indstillingen@gahk.dk")
OELKAELDER_EMAIL = os.environ.get("OELKAELDER_EMAIL", "bierkeller@gahk.dk")
REGNSKAB_EMAIL = os.environ.get("REGNSKAB_EMAIL", "regnskab@gahk.dk")
# Ølkælder bank account shown on the member's saldo page (where to transfer money to top up).
OELKAELDER_BANK_REG = os.environ.get("OELKAELDER_BANK_REG", "9070")
OELKAELDER_BANK_ACCOUNT = os.environ.get("OELKAELDER_BANK_ACCOUNT", "1642635456")

# e-conomic REST API (regnskab.economic) — account balances for alumneregninger.
ECONOMIC_APP_SECRET_TOKEN = os.environ.get("ECONOMIC_APP_SECRET_TOKEN", "demo" if DEBUG else "")
ECONOMIC_AGREEMENT_GRANT_TOKEN = os.environ.get("ECONOMIC_AGREEMENT_GRANT_TOKEN", "demo" if DEBUG else "")

# Alumneregning mails (regnskab.alumneregning); replies go to REGNSKAB_EMAIL above.
# Off, alumneregninger are written to the console instead of mailed, whatever EMAIL_BACKEND says: a
# local .env with real SMTP must not bill real (or seeded @gahk.dk) addresses from a dev machine.
ALUMNEREGNING_SEND_MAIL = os.environ.get("ALUMNEREGNING_SEND_MAIL", "0" if DEBUG else "1") == "1"
ALUMNEREGNING_BANK_REG = os.environ.get("ALUMNEREGNING_BANK_REG", "9070")
ALUMNEREGNING_BANK_ACCOUNT = os.environ.get("ALUMNEREGNING_BANK_ACCOUNT", "1642410853")

# Ølkælder till is an open kiosk on the GAHK LAN (F-003): purchases allowed without per-user login,
# but only from these source IPs (as seen by the server). In DEBUG the gate is open for testing.
OELKAELDER_KIOSK_IPS = [ip for ip in os.environ.get("OELKAELDER_KIOSK_IPS", "").split(",") if ip]

# GAHK Wiki — standalone MediaWiki on its own host (wiki-deploy/), with its own login. An absolute
# URL, so the sidebar treats it as an external link: a new tab, and outside the installed app's scope.
# Point WIKI_URL at a local wiki container (e.g. http://localhost:8899/) to try one.
WIKI_URL = os.environ.get("WIKI_URL", "https://wiki.gahk.dk/")

# Where residents report bugs / request features. Defaults to the project's GitHub issue chooser;
# override FEEDBACK_URL if the repo moves or a different tracker is used.
FEEDBACK_URL = os.environ.get("FEEDBACK_URL", "https://github.com/GAHK-org/gahk_intern/issues/new/choose")

# Room-inspection photo uploads (F-005): server-side hard cap. Images are also downscaled client-side
# before upload, so this is mainly a backstop against oversized/crafted uploads.
ROOM_PHOTO_MAX_MB = int(os.environ.get("ROOM_PHOTO_MAX_MB", "5"))

# Web Push for Den Hurtige (the PWA that replaces the Messenger group). The two keys are the RAW
# base64url VAPID pair, NOT the .pem files: VAPID_PUBLIC_KEY is handed to the browser as
# `applicationServerKey`, which must be the 65-byte uncompressed EC point. app/.env.example shows how
# to derive both from an existing PEM. Unset in dev → the subscribe button reports push unavailable.
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
# Must be a real, monitored address: push services contact it about delivery problems, and some
# reject pushes whose VAPID `sub` claim is not a usable mailto.
VAPID_ADMIN_EMAIL = os.environ.get("VAPID_ADMIN_EMAIL", "autosvar@gahk.dk")

# Optional image on a Den Hurtige post: server-side hard cap, same backstop as the room photos.
QUICK_POST_MAX_MB = int(os.environ.get("QUICK_POST_MAX_MB", "5"))

# Django's default logging config only wires up its own `django.*` loggers; anything our code logs
# reaches stderr only at WARNING+, via logging's last-resort handler. Den Hurtige delivers push on a
# background thread, where "nothing happened" and "every send failed" look identical without a log
# line — so its logger gets an explicit console handler.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"simple": {"format": "[{levelname}] {name}: {message}", "style": "{"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "simple"}},
    "loggers": {
        "den_hurtige": {
            "handlers": ["console"],
            "level": os.environ.get("DEN_HURTIGE_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
        # core.push logs the "delivered to n/m device(s)" line for every fan-out. Without an explicit
        # handler it would only surface at WARNING+, and that line is the only thing that tells "no
        # subscribers" apart from "every send failed" — which look identical from the outside and
        # both look exactly like push being broken.
        "core": {
            "handlers": ["console"],
            "level": os.environ.get("CORE_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
        # INFO, so the lines a photo-album job logs (an import's left-out files, a ZIP's size) reach
        # the job's stored log (core/worker_logs.py) even where the root logger is at WARNING. No
        # handler of its own: it propagates to the worker's, and in the web process nothing prints
        # below WARNING.
        "photo_album": {"level": os.environ.get("PHOTO_ALBUM_LOG_LEVEL", "INFO")},
        "gahkflix": {"level": os.environ.get("GAHKFLIX_LOG_LEVEL", "INFO")},
        # Why a login failed, and why a form was refused as stale (residents.auth). Django's own
        # CSRF warnings print only under DEBUG, so a 403 in production said nothing about why.
        "residents": {"handlers": ["console"], "level": os.environ.get("RESIDENTS_LOG_LEVEL", "INFO")},
    },
}

# Website image uploads (the Hjemmeside image library; cms.services.upload_image). Checked before
# the image is downscaled to 2400 px, so it caps what an editor may send, not what is stored.
CMS_IMAGE_MAX_MB = int(os.environ.get("CMS_IMAGE_MAX_MB", "5"))

# Opslagstavlen image uploads (inserted into a post's Markdown from the compose toolbar). Its own
# setting rather than sharing the CMS one: every feature here caps its own uploads, and an ops
# change for the CMS must not silently change what residents may post.
NOTICE_IMAGE_MAX_MB = int(os.environ.get("NOTICE_IMAGE_MAX_MB", "5"))

# One hero image per event. Its own setting for the same reason the two above are separate: each
# feature caps its own uploads, so an ops change for one cannot silently change what residents may
# post to another.
EVENT_IMAGE_MAX_MB = int(os.environ.get("EVENT_IMAGE_MAX_MB", "5"))

# Photos on a Reparationer ticket or note. Its own setting for the same reason as the ones above.
REPAIR_IMAGE_MAX_MB = int(os.environ.get("REPAIR_IMAGE_MAX_MB", "5"))

# The ceiling for an ANIMATED image, which cuts across the per-feature caps above rather than
# joining them, because what it answers is a question about the FORMAT.
#
# Every cap above is written for a file that has already been through the browser downscaler, where
# a phone photograph becomes a few hundred KB. An animation never goes through it: the canvas step
# cannot compress an animation, only flatten it to its first frame, so frontend/src/imageupload.ts
# passes one through at whatever size the resident picked (see `isAnimatedUpload` there). Measured
# against 5 MB — a ceiling that assumes the downscaler ran — an ordinary reaction GIF from Giphy or
# Tenor is refused, which is precisely the thing Den Hurtige, opslagstavlen and begivenheder wanted
# to allow.
#
# One knob for every feature, unlike the caps above, and deliberately: the reason for the higher
# number is the format, so splitting it per feature would be four settings that must all hold the
# same value to avoid a GIF being postable in one place and not the next.
ANIMATED_IMAGE_MAX_MB = int(os.environ.get("ANIMATED_IMAGE_MAX_MB", "5"))

# The ceiling for a HEIC/HEIF photo, and for the same kind of reason as the one above: the format
# cannot go through the browser downscaler. Only Safari can decode HEIC, so from any other browser a
# straight-from-the-camera iPhone photo arrives at full size. A 48-megapixel one is well past 5 MB.
# core.uploads converts it to a downscaled JPEG before it is stored, so this only bounds what one
# request may upload and decode, not what ends up in the bucket.
HEIF_IMAGE_MAX_MB = int(os.environ.get("HEIF_IMAGE_MAX_MB", "25"))

# Ølkælder product photos. They were not checked at all until HEIC support made the upload path
# worth looking at, and oel/ is a PUBLIC media prefix (core.media.PUBLIC_PREFIXES), so an
# unchecked SVG there would have been script served from our own origin to anyone.
PRODUCT_IMAGE_MAX_MB = int(os.environ.get("PRODUCT_IMAGE_MAX_MB", "5"))

# Profile pictures. Was a literal 5 in residents.forms.
PROFILE_PICTURE_MAX_MB = int(os.environ.get("PROFILE_PICTURE_MAX_MB", "5"))

# Photo album uploads. Two ceilings rather than one: the album deliberately keeps the ORIGINAL at
# full resolution (unlike every other feature here, which downscales in the browser first), so a
# modern phone photo legitimately arrives at 10-15 MB, and a clip from the same phone is an order of
# magnitude larger again. Its own settings for the same reason the *_MAX_MB above are separate —
# each feature caps its own uploads, so an ops change for one cannot silently change another.
# A camera RAW file is a third: a 45-megapixel sensor's data is 50-120 MB. The import script's
# videos have no ceiling at all (photo_album.uploads.size_limit).
PHOTO_ALBUM_IMAGE_MAX_MB = int(os.environ.get("PHOTO_ALBUM_IMAGE_MAX_MB", "50"))
PHOTO_ALBUM_RAW_MAX_MB = int(os.environ.get("PHOTO_ALBUM_RAW_MAX_MB", "200"))
PHOTO_ALBUM_VIDEO_MAX_MB = int(os.environ.get("PHOTO_ALBUM_VIDEO_MAX_MB", "3072"))

# A local copy of the album's thumbnails and HD images (photo_album.cache), so the grid does not
# bounce every tile off S3. Empty turns it off; production sets it to a volume so a redeploy starts
# warm. The two budgets are separate so one HD-heavy evening cannot push every thumbnail out.
PHOTO_ALBUM_CACHE_DIR = os.environ.get("PHOTO_ALBUM_CACHE_DIR", "")
PHOTO_ALBUM_CACHE_THUMBNAIL_MB = int(os.environ.get("PHOTO_ALBUM_CACHE_THUMBNAIL_MB", "2048"))
PHOTO_ALBUM_CACHE_HD_MB = int(os.environ.get("PHOTO_ALBUM_CACHE_HD_MB", "3072"))

# The same kind of local copy for Den Hurtige's and opslagstavlen's image attachments and for the
# profile thumbnails every avatar draws (core.media, core.disk_cache). It defaults to the photo
# album's directory, so the production volume and the dev setups already configured for that one
# work for this too; the copies go in a subdirectory of their own. Empty turns it off.
MEDIA_CACHE_DIR = os.environ.get("MEDIA_CACHE_DIR", PHOTO_ALBUM_CACHE_DIR)
MEDIA_CACHE_ATTACHMENTS_MB = int(os.environ.get("MEDIA_CACHE_ATTACHMENTS_MB", "2048"))
# Only images people are still looking at are copied; an ARCHIVED one is served by a redirect to
# the bucket, as before. Den Hurtige archives a message itself, when it expires. Opslagstavlen keeps
# every post forever and has no archive, so for caching purposes an opslag counts as archived this
# many days after it was posted.
NOTICE_IMAGE_CACHE_DAYS = int(os.environ.get("NOTICE_IMAGE_CACHE_DAYS", "30"))

# GAHKFlix (gahkflix/). The largest film a resident may upload; it goes straight to the bucket, never
# through the app server (gahkflix/uploads.py). A custom thumbnail or banner is an ordinary picture.
GAHKFLIX_MAX_UPLOAD_GB = float(os.environ.get("GAHKFLIX_MAX_UPLOAD_GB", "5"))
# Drive (spec/features/Drive.md): the largest file a resident may upload.
DRIVE_MAX_UPLOAD_GB = float(os.environ.get("DRIVE_MAX_UPLOAD_GB", "5"))
# Drive (drive.preview): images up to this size get a viewer copy and a thumbnail; bigger ones are
# only downloaded. Decoding one takes memory on the worker, as for the photo album's.
DRIVE_PREVIEW_IMAGE_MAX_MB = int(os.environ.get("DRIVE_PREVIEW_IMAGE_MAX_MB", "50"))
# Local copies of those previews, in MEDIA_CACHE_DIR/drive/ (drive.preview.cached).
DRIVE_CACHE_MB = int(os.environ.get("DRIVE_CACHE_MB", "1024"))
# Drive (drive.zips): the most several files or a folder may come to as one zip.
DRIVE_MAX_ZIP_GB = float(os.environ.get("DRIVE_MAX_ZIP_GB", "5"))
# Drive's live editing (drive/office.py): OnlyOffice Document Server. OFF while ONLYOFFICE_URL is
# empty, as it is until the server is upgraded (DEPLOY.md §4h); office files are then downloaded.
#   ONLYOFFICE_URL           where browsers load the editor from (https://office.intern.gahk.dk)
#   ONLYOFFICE_INTERNAL_URL  where this app reaches it, when not the same (http://onlyoffice)
#   ONLYOFFICE_APP_URL       where it reaches this app, when not SITE_URL (http://web:8000)
#   ONLYOFFICE_JWT_SECRET    shared with the Document Server's JWT_SECRET; required
# Under DEBUG they default to docker-compose.yml's `office` service, so `task office:up` and
# `task office:down` are the switch: while it is not running, the health check keeps live editing
# off. The app is reached at dev:local's address; the `web` service sets its own.
OFFICE_DEV_SECRET = "gahk-dev-office-secret-for-local-dev-only-0123456789"  # noqa: S105  # nosec B105 - DEBUG only
ONLYOFFICE_URL = os.environ.get("ONLYOFFICE_URL", "http://localhost:8090" if DEBUG else "").rstrip("/")
ONLYOFFICE_INTERNAL_URL = os.environ.get("ONLYOFFICE_INTERNAL_URL", ONLYOFFICE_URL).rstrip("/")
ONLYOFFICE_APP_URL = os.environ.get(
    "ONLYOFFICE_APP_URL", "http://host.docker.internal:8800" if DEBUG else SITE_URL
).rstrip("/")
ONLYOFFICE_JWT_SECRET = os.environ.get("ONLYOFFICE_JWT_SECRET", OFFICE_DEV_SECRET if DEBUG else "")
# The Document Server calls this app by ONLYOFFICE_APP_URL's host (`web` inside the stack).
if ONLYOFFICE_URL and (_office_host := urlsplit(ONLYOFFICE_APP_URL).hostname):
    ALLOWED_HOSTS = [*ALLOWED_HOSTS, _office_host]
GAHKFLIX_PICTURE_MAX_MB = int(os.environ.get("GAHKFLIX_PICTURE_MAX_MB", "15"))
# A subtitle file an editor uploads (SRT, WebVTT or TTML, gahkflix/subtitle_files.py). A whole film's
# SRT is some 100 kB; TTML, with its markup per line, can be ten times that and more.
GAHKFLIX_SUBTITLE_MAX_MB = int(os.environ.get("GAHKFLIX_SUBTITLE_MAX_MB", "10"))
# Local copies of its thumbnails, banners and frames, in MEDIA_CACHE_DIR/gahkflix/ (gahkflix/cache.py).
GAHKFLIX_CACHE_MB = int(os.environ.get("GAHKFLIX_CACHE_MB", "1024"))
