"""GAHKFlix (gahkflix/): uploads and encoding, the time windows and the two-person rule, watching,
browsing and the pages. The encode tests run the real ffmpeg on a one-second clip."""

import hashlib
import json
import os
import re
import secrets
import subprocess
import zipfile
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from urllib.parse import quote

import imageio_ffmpeg
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from gahkflix import access, dating, encoding, notify, services, tasks
from gahkflix.dating import DatePrecision, DateSource, PartialDate
from gahkflix.models import (
    MAX_DRAFTS,
    UPLOADED_SUBTITLE_PREFIX,
    CastMember,
    ChangeRequest,
    FileState,
    PremiereBlur,
    Series,
    Video,
    VideoEvent,
    VideoFile,
    VideoFrame,
    VideoSubtitle,
    ViewEvent,
    key_of,
    original_key,
)
from gahkflix.storage import get_video_storage
from notifications import categories
from notifications.categories import Importance
from notifications.models import Notification
from residents.models import Resident, Role

from .media_samples import broken_audio_mpg_bytes, jpeg_bytes, mp4_bytes, subtitled_mkv_bytes

if TYPE_CHECKING:
    from PIL import Image

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media(settings: Any, tmp_path: Path) -> None:  # noqa: ANN401
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.MEDIA_CACHE_DIR = ""


@pytest.fixture
def admin(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="admin@gahk.dk", roles=(Role.ADMINISTRATOR,), first_name="Ada")


@pytest.fixture
def admin2(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="admin2@gahk.dk", roles=(Role.ADMINISTRATOR,), first_name="Bo")


@pytest.fixture
def admin3(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="admin3@gahk.dk", roles=(Role.FOTO,), first_name="Cille")


@pytest.fixture
def member(make_resident: Callable[..., Resident]) -> Resident:
    """Fotogruppen: an "administrator" in GAHKFlix's sense."""
    return make_resident(email="foto@gahk.dk", roles=(Role.FOTO,), first_name="Dorte")


@pytest.fixture
def plain(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="beboer@gahk.dk", first_name="Erik", last_name="Hansen")


@pytest.fixture
def open_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the rollout gate open. Redundant against the shipped value now the trial is over, and kept
    so these tests go on asserting the same thing if somebody re-gates GAHKFlix."""
    monkeypatch.setattr(access, "ACCESS_ROLES", None)


@pytest.fixture
def gate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the rollout gate back on, as it was during the trial (administrators and Fotogruppen)."""
    monkeypatch.setattr(access, "ACCESS_ROLES", (Role.ADMINISTRATOR, Role.FOTO))


def client_for(resident: Resident) -> Client:
    client = Client()
    client.force_login(resident)
    return client


def make_video(
    owner: Resident,
    *,
    title: str = "Revy 2026",
    published: bool = True,
    days_old: int = 0,
    duration: float = 600.0,
    **fields: Any,  # noqa: ANN401
) -> Video:
    """A processed video with stand-in files, without running ffmpeg. Its release date is a year,
    as every video's must be (at least) once it is saved through the form."""
    fields.setdefault("released_on", date(2020, 1, 1))
    fields.setdefault("release_precision", DatePrecision.YEAR)
    video = Video.objects.create(title=title, uploaded_by=owner, **fields)
    video_file = VideoFile(
        video=video,
        uploaded_by=owner,
        original_name="revy.mp4",
        size=3,
        fingerprint=secrets.token_hex(32),
        sha256=secrets.token_hex(32),
        state=FileState.READY,
        duration=duration,
        width=1280,
        height=720,
    )
    video_file.original.name = get_video_storage().save(
        original_key(video.uuid, video_file.uuid, "revy.mp4"), ContentFile(b"mp4")
    )
    video_file.hd.save("revy-hd.mp4", ContentFile(b"hd"), save=False)
    video_file.save()
    video.file = video_file
    video.thumbnail.save("thumbnail.jpg", ContentFile(jpeg_bytes()), save=False)
    video.banner.save("banner.jpg", ContentFile(jpeg_bytes()), save=False)
    if published:
        video.published_at = timezone.now() - timedelta(days=days_old)
    video.save()
    if days_old:
        # Calendar days in Copenhagen, as a draft's deletion date counts them: localtime() keeps the
        # wall-clock time across a DST change. From UTC, 89 days before 23:30 in winter is 00:30 in
        # summer, a day later, so the draft tests failed every evening between 23:00 and midnight.
        created_at = timezone.localtime() - timedelta(days=days_old)
        Video.objects.filter(pk=video.pk).update(created_at=created_at)
        video.refresh_from_db()
    return video


def other_clip() -> bytes:
    """A second real clip, different bytes from mp4_bytes()."""
    with TemporaryDirectory() as directory:
        target = Path(directory) / "other.mp4"
        subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-f", "lavfi", "-i", "testsrc2=duration=1:size=320x240:rate=10",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(target),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )  # fmt: skip
        return target.read_bytes()


def upload(
    client: Client,
    content: bytes,
    *,
    name: str = "revy.mp4",
    video: Video | None = None,
    fingerprint: str | None = None,
    declared_size: int | None = None,
) -> Any:  # noqa: ANN401 — the commit response
    begin = client.post(
        reverse("gahkflix:upload_begin"),
        {
            "name": name,
            "size": declared_size or len(content),
            "type": "video/mp4",
            "fingerprint": fingerprint or hashlib.sha256(content).hexdigest(),
            "lastModified": "1600000000000",
            "video": video.pk if video else None,
        },
        content_type="application/json",
    )
    if begin.status_code != 200:
        return begin
    token = begin.json()["token"]
    assert begin.json()["upload"]["mode"] == "direct"
    sent = client.post(
        reverse("gahkflix:upload_direct"),
        {"token": token, "file": SimpleUploadedFile(name, content, "video/mp4")},
    )
    assert sent.status_code == 200
    return client.post(reverse("gahkflix:upload_commit"), {"token": token}, content_type="application/json")


def notified(resident: Resident, category: str) -> list[Notification]:
    return list(Notification.objects.filter(recipient=resident, category=category))


def details(video: Video, **changes: Any) -> dict[str, str]:  # noqa: ANN401
    """The edit form's POST for `video`, with `changes` on top (released_on as "2015-03-12",
    "2015-03" or "2015"; premiere_at as a datetime, or its ISO form)."""
    current = services.snapshot(video)
    current.update(changes)
    premiere = current["premiere_at"]
    if isinstance(premiere, str):
        premiere = dating.parse_premiere(premiere)
    year, month, day = [*(current["released_on"] or "").split("-"), "", "", ""][:3]
    if premiere is not None:
        local = timezone.localtime(premiere)
        year, month, day = str(local.year), str(local.month), str(local.day)
    return {
        "title": current["title"],
        "description": current["description"],
        "released_year": year,
        "released_month": month.lstrip("0"),
        "released_day": day.lstrip("0"),
        **(
            {"premiere": "on", "premiere_time": timezone.localtime(premiere).strftime("%H:%M")}
            if premiere
            else {}
        ),
        "premiere_blur": current["premiere_blur"],
        # A checkbox: sent only when ticked, as a browser does.
        **({"cast_preview": "on"} if current.get("cast_preview", True) else {}),
        "series": str(current["series"] or ""),
        "season": str(current["season"] or ""),
        "episode": "" if current["episode"] is None else str(current["episode"]),  # 0 is a trailer
        "part": "" if current.get("part") is None else str(current["part"]),
        "cast": json.dumps(current["cast"]),
        "tags": json.dumps(current["tags"]),
    }


# --- The gate -----------------------------------------------------------------------------------


def test_gate_admits_administrators_and_fotogruppen_only(
    gate_limited: None, admin: Resident, member: Resident, plain: Resident
) -> None:
    assert client_for(admin).get(reverse("gahkflix:home")).status_code == 200
    assert client_for(member).get(reverse("gahkflix:home")).status_code == 200
    assert client_for(plain).get(reverse("gahkflix:home")).status_code == 403


def test_sidebar_entry_follows_the_gate(gate_limited: None, admin: Resident, plain: Resident) -> None:
    def urls(resident: Resident) -> list[str]:
        nav = client_for(resident).get("/").context["nav_intern"]
        return [url for _section, items in nav for url, _label, _icon in items]

    assert "/gahkflix/" in urls(admin)
    assert "/gahkflix/" not in urls(plain)


def test_every_resident_is_let_in_as_shipped(plain: Resident) -> None:
    """The trial is over: no fixture here, so this asserts the shipped ACCESS_ROLES."""
    client = client_for(plain)
    page = client.get(reverse("gahkflix:home"))
    assert page.status_code == 200
    assert "Under test" not in page.content.decode()
    assert "/gahkflix/" in [url for _s, items in client.get("/").context["nav_intern"] for url, *_ in items]
    # Inside, a resident is still a resident: none of the administrators' pages.
    assert client.get(reverse("gahkflix:drafts")).status_code == 403
    assert plain in access.audience(Resident.objects.all())


def test_sidebar_entry_wears_the_gahkflix_brand(plain: Resident) -> None:
    """The left menu's GAHKFlix entry shows GAHKFlix's own icon and red wordmark, not the generic film
    icon, and is still an ordinary link named "GAHKFlix" — on a phone's drawer too, which is the same
    menu."""
    html = client_for(plain).get("/").content.decode()
    sidebar = html[html.index('<nav class="sidebar"') :]
    sidebar = sidebar[: sidebar.index("</nav>")]
    entry = re.search(r'<a class="nav-item[^"]*"[^>]*href="/gahkflix/"[^>]*>(.*?)</a>', sidebar, re.DOTALL)
    assert entry is not None
    assert "nav-item-flix" in entry.group(0)
    inner = entry.group(1)
    # The brand's icon, decorative: the link's name comes from its text.
    assert '<svg class="ni" aria-hidden="true"><use href="#i-gahkflix"></use></svg>' in inner
    assert "#i-film" not in inner
    assert re.sub(r"<[^>]+>", "", inner).strip() == "GAHKFlix"
    assert '<span class="nav-flix-wordmark">GAHKFlix</span>' in inner
    # No new tab, no aria-label to drift from the text: the link behaves as the others do.
    assert "target=" not in entry.group(0) and "aria-label" not in entry.group(0)


# --- Uploading and processing -------------------------------------------------------------------


def test_upload_is_encoded_and_offers_frames(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        response = upload(client, mp4_bytes())
    assert response.status_code == 201
    video = Video.objects.get()
    assert response.json()["editUrl"] == reverse("gahkflix:edit", args=[video.pk])
    assert video.is_draft
    video_file = video.files.get()
    assert video_file.state == FileState.READY, video_file.error
    assert video_file.sha256 == hashlib.sha256(mp4_bytes()).hexdigest()
    assert video.file == video_file
    assert video_file.hd and not video_file.full_hd  # a 320x240 source is never upscaled
    assert video_file.duration == pytest.approx(1.0, abs=0.2)
    # The container says 2021-06-05; the browser's lastModified (2020) is only the fallback. It is
    # only offered: the release date stays empty until it is filled in.
    assert video_file.guessed_date == dating.PartialDate(date(2021, 6, 5), DatePrecision.DAY)
    assert video_file.date_guess_source == DateSource.METADATA
    assert video.release is None and video.release_source == ""
    assert 1 <= video.frames.count() <= 10
    assert notified(admin, categories.GAHKFLIX_UPLOADS)


def test_the_edit_page_offers_the_files_date_and_the_original(admin: Resident) -> None:
    """The date the file suggests fills nothing in by itself: a button puts it in the fields."""
    video = make_video(admin, published=False, released_on=None)
    client = client_for(admin)
    edit = reverse("gahkflix:edit", args=[video.pk])
    page = client.get(edit).content.decode()
    assert "data-flix-date-guess" not in page
    assert "uploaddato" not in page
    assert reverse("gahkflix:download", args=[video.pk, "original"]) in page and "Hent originalen" in page

    assert video.file is not None
    VideoFile.objects.filter(pk=video.file.pk).update(date_guess="2015-03", date_guess_source=DateSource.NAME)
    page = client.get(edit).content.decode()
    assert 'data-flix-date-guess="2015-03"' in page and "marts 2015, fra filnavnet." in page
    # Nothing in the fields until it is used.
    assert 'name="released_year" value=' not in page

    # A draft is saved without one; publishing needs at least the year, and says so at the field.
    assert client.post(edit, details(video, title="Revyen")).status_code == 302
    video.refresh_from_db()
    assert video.title == "Revyen" and video.released_on is None
    response = client.post(reverse("gahkflix:publish", args=[video.pk]), details(video))
    assert (
        response.status_code == 200 and "Udfyld udgivelsesdatoen – mindst året." in response.content.decode()
    )
    assert response.context["form"].errors["released_year"]
    video.refresh_from_db()
    assert video.is_draft


def test_a_release_date_once_given_stays_and_an_older_video_without_one_can_still_be_edited(
    admin: Resident,
) -> None:
    """From before the date was filled in by hand: a typo is fixed without making up a year."""
    old = make_video(admin, title="Revyn", released_on=None, days_old=3)
    client = client_for(admin)
    assert (
        client.post(reverse("gahkflix:edit", args=[old.pk]), details(old, title="Revyen")).status_code == 302
    )
    old.refresh_from_db()
    assert old.title == "Revyen" and old.released_on is None

    dated = make_video(admin, title="Festen")
    response = client.post(reverse("gahkflix:edit", args=[dated.pk]), details(dated, released_on=None))
    assert (
        response.status_code == 200 and "Udfyld udgivelsesdatoen – mindst året." in response.content.decode()
    )
    dated.refresh_from_db()
    assert dated.released_on == date(2020, 1, 1)


def test_a_draft_is_published_once_it_has_pictures(
    admin: Resident, admin2: Resident, plain: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, mp4_bytes())
    video = Video.objects.get()
    edit = client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    assert "Udfyld udgivelsesdatoen – mindst året." in edit and "Vælg en miniature." in edit
    response = client.post(reverse("gahkflix:publish", args=[video.pk]))
    video.refresh_from_db()
    assert video.is_draft  # no release date, thumbnail or banner yet
    frame = video.frames.first()
    assert frame is not None
    for kind in ("thumbnail", "banner"):
        response = client.post(
            reverse("gahkflix:choose_picture", args=[video.pk]), {"kind": kind, "frame": frame.pk}
        )
        assert response.status_code == 302
    video.refresh_from_db()
    assert video.thumbnail_frame == frame and video.banner_frame == frame
    # The release date is typed in the form "Udgiv" sends, so the button does not wait for it.
    assert (
        "disabled"
        not in client.get(reverse("gahkflix:edit", args=[video.pk]))
        .content.decode()
        .split('formaction="' + reverse("gahkflix:publish", args=[video.pk]) + '"')[1]
        .split(">")[0]
    )
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("gahkflix:publish", args=[video.pk]), details(video, released_on="2021"))
    video.refresh_from_db()
    assert video.is_published
    # Everyone who can open GAHKFlix hears of it; the gate keeps it from a plain resident for now.
    assert notified(admin2, categories.GAHKFLIX_NEW)
    assert not notified(plain, categories.GAHKFLIX_NEW)
    assert not notified(admin, categories.GAHKFLIX_NEW)


@pytest.mark.parametrize(
    ("kind", "size"),
    [
        ("thumbnail", (640, 360)),
        # Never enlarged: the banner is as wide as the picture allows, up to Full HD.
        ("banner", (800, 450)),
    ],
)
def test_a_custom_thumbnail_or_banner_becomes_16_by_9(
    admin: Resident, kind: str, size: tuple[int, int]
) -> None:
    video = make_video(admin, published=False)
    response = client_for(admin).post(
        reverse("gahkflix:choose_picture", args=[video.pk]),
        {
            "kind": kind,
            "picture": SimpleUploadedFile("mig.jpg", jpeg_bytes(size=(800, 600)), "image/jpeg"),
        },
    )
    assert response.status_code == 302
    video.refresh_from_db()
    from PIL import Image

    with getattr(video, kind).open("rb") as stored, Image.open(stored) as image:
        assert image.size == size  # 4:3, so cropped
    assert getattr(video, f"{kind}_frame") is None


def test_the_upload_page_shows_your_unpublished_videos(admin: Resident, member: Resident) -> None:
    make_video(admin, title="Min halvfærdige revy", published=False)
    make_video(admin, title="Allerede ude", days_old=30)
    make_video(member, title="Andens kladde", published=False)
    page = client_for(admin).get(reverse("gahkflix:upload")).content.decode()
    assert "Dine seneste videoer" in page
    assert "Min halvfærdige revy" in page
    assert "Allerede ude" not in page and "Andens kladde" not in page


def test_the_upload_page_lists_your_recent_videos(admin: Resident) -> None:
    recent = make_video(admin, title="Revy, lige udgivet", days_old=2)
    processing = make_video(admin, title="Sketch, behandles", published=False)
    VideoFile.objects.filter(video=processing).update(state=FileState.PROCESSING, progress=40)
    make_video(admin, title="Revy fra sidste måned", days_old=30)
    page = client_for(admin).get(reverse("gahkflix:upload")).content.decode()
    assert "Revy, lige udgivet" in page and reverse("gahkflix:detail", args=[recent.pk]) in page
    assert "Sketch, behandles" in page and "Behandles · 40 %" in page
    assert "Revy fra sidste måned" not in page
    assert "ny version" not in page.lower()


def test_the_new_version_section_says_it_is_for_corrections(admin: Resident) -> None:
    recent = make_video(admin, days_old=2)
    edit = client_for(admin).get(reverse("gahkflix:edit", args=[recent.pk])).content.decode()
    assert 'id="ny-version"' in edit and "Upload den rettede fil her" in edit


def test_after_seven_days_the_edit_page_says_why_there_is_no_new_version(admin: Resident) -> None:
    old = make_video(admin, days_old=10)
    edit = client_for(admin).get(reverse("gahkflix:edit", args=[old.pk])).content.decode()
    assert "kan kun skiftes de første 7 dage" in edit
    assert "data-flix-upload" not in edit


def test_pick_a_moment_yourself(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, mp4_bytes())
    video = Video.objects.get()
    response = client.post(
        reverse("gahkflix:choose_picture", args=[video.pk]), {"kind": "banner", "at": "0.5"}
    )
    assert response.status_code == 302
    video.refresh_from_db()
    assert video.banner and video.banner_frame is None
    before = video.thumbnail.name
    client.post(reverse("gahkflix:choose_picture", args=[video.pk]), {"kind": "thumbnail", "at": "99"})
    video.refresh_from_db()
    assert video.thumbnail.name == before  # outside the video: refused, nothing changed
    _dirs, pictures = get_video_storage().listdir(f"gahkflix/{video.uuid}/pictures")
    assert len(pictures) == 1  # the banner; nothing stored for the refused one


def test_ffmpeg_reads_stored_files_over_the_loopback() -> None:
    """The static ffmpeg cannot resolve host names, so it gets the file from this process, in ranges."""
    import urllib.error
    import urllib.request

    from gahkflix.storage import loopback_url

    key = get_video_storage().save("gahkflix/loopback/test.bin", ContentFile(bytes(range(256)) * 4))
    with loopback_url(key) as url:
        assert url.startswith("http://127.0.0.1:")
        request = urllib.request.Request(url, headers={"Range": "bytes=10-19"})
        with urllib.request.urlopen(request) as response:
            assert response.status == 206 and response.headers["Content-Range"] == "bytes 10-19/1024"
            assert response.read() == bytes(range(10, 20))
        with urllib.request.urlopen(
            urllib.request.Request(url, headers={"Range": "bytes=1020-"})
        ) as response:
            assert response.read() == bytes(range(252, 256))
        with urllib.request.urlopen(url) as response:
            assert response.status == 200 and len(response.read()) == 1024
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=5000-"}))
        assert refused.value.code == 416


def test_season_and_episode_fields(admin: Resident, member: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    make_video(admin, title="Pilot", series=series, season=1, episode=1)
    make_video(member, title="Hemmelig", series=series, season=1, episode=2, published=False)
    video = make_video(admin, title="Nyt afsnit", published=False)
    response = client_for(admin).get(reverse("gahkflix:edit", args=[video.pk]))
    page = response.content.decode()
    assert 'inputmode="numeric"' in page and 'data-flix-number="episode"' in page
    numbers = response.context["episode_numbers"][str(series.pk)]
    # An administrator sees every title, drafts included; the video being edited is left out.
    assert sorted((n["episode"], n["title"]) for n in numbers) == [(1, "Pilot"), (2, "Hemmelig")]


def test_season_and_episode_titles_of_drafts_you_cannot_see(
    open_gate: None, admin: Resident, plain: Resident
) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    make_video(admin, title="Hemmelig", series=series, season=1, episode=2, published=False)
    own = make_video(plain, title="Mit afsnit", published=False)
    numbers = client_for(plain).get(reverse("gahkflix:edit", args=[own.pk])).context["episode_numbers"]
    assert numbers[str(series.pk)] == [{"season": 1, "episode": 2, "part": None, "title": "Kladde"}]
    response = client_for(plain).post(
        reverse("gahkflix:edit", args=[own.pk]), details(own, series=series.pk, season="1", episode="x")
    )
    assert response.status_code == 200 and not Video.objects.get(pk=own.pk).series


def test_up_to_ten_drafts_even_while_one_is_processing(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    processing = make_video(admin, title="Behandles stadig", published=False)
    VideoFile.objects.filter(video=processing).update(state=FileState.PROCESSING)
    for number in range(MAX_DRAFTS - 2):
        make_video(admin, title=f"Kladde {number}", published=False)
    make_video(admin, title="Udgivet")  # a published one is no draft
    make_video(admin2, title="En andens kladde", published=False)  # nor is anybody else's
    client = client_for(admin)
    upload_page = client.get(reverse("gahkflix:upload")).content.decode()
    assert "plads til 1 kladde mere" in upload_page
    assert (
        json.loads(re.search(r'id="flix-upload-config"[^>]*>(.*?)</script>', upload_page)[1])["maxFiles"] == 1
    )
    with django_capture_on_commit_callbacks(execute=True):
        assert upload(client, mp4_bytes()).status_code == 201  # the tenth, beside one processing

    refused = upload(client, other_clip())
    assert refused.status_code == 409
    assert f"allerede {MAX_DRAFTS} videoer, der ikke er udgivet" in refused.json()["error"]
    # Made a draft again, a published video may take them past the limit; they still cannot upload.
    out = make_video(admin, title="Lige udgivet")
    services.unpublish(out, admin)
    assert services.draft_count(admin) == MAX_DRAFTS + 1
    assert "Du har 11 videoer, der ikke er udgivet" in client.get(reverse("gahkflix:upload")).content.decode()
    assert "allerede 11 videoer" in upload(client, other_clip()).json()["error"]
    full = client.get(reverse("gahkflix:upload")).content.decode()
    assert "data-flix-upload" not in full
    # Upload stays in the header; the upload page says why it is full.
    assert "+ Upload" in client.get(reverse("gahkflix:home")).content.decode()
    # A new version is no new draft, but waits for the version before it.
    revision = upload(client, other_clip(), video=processing)
    assert revision.status_code == 409 and "behandles allerede" in revision.json()["error"]
    assert "Kladder" in client.get(reverse("gahkflix:mine")).content.decode()


def test_the_lists_of_uploads_follow_the_processing(admin: Resident) -> None:
    """The upload page and Mine videoer fetch their lists again while anything in them is processed,
    and the upload page as each file arrives (gahkflix.ts, initLiveLists)."""
    busy = make_video(admin, title="Behandles", published=False)
    VideoFile.objects.filter(video=busy).update(state=FileState.PROCESSING, progress=42)
    make_video(admin, title="Klar", published=False)
    client = client_for(admin)
    upload_page = client.get(reverse("gahkflix:upload")).content.decode()
    assert f'data-flix-live="{reverse("gahkflix:upload")}?partial=recent"' in upload_page
    for url in (reverse("gahkflix:upload") + "?partial=recent", reverse("gahkflix:mine") + "?partial=drafts"):
        listed = client.get(url).content.decode()
        assert "<html" not in listed and "Behandles · 42 %" in listed and "Klar" in listed
        assert listed.count("data-flix-pending") == 1
    VideoFile.objects.filter(video=busy).update(state=FileState.READY)
    assert (
        "data-flix-pending" not in client.get(reverse("gahkflix:upload") + "?partial=recent").content.decode()
    )
    # With nothing to list, the section is there to be filled, but hidden.
    Video.objects.all().delete()
    assert "data-flix-live" in client.get(reverse("gahkflix:upload")).content.decode()


def test_an_upload_waiting_its_turn_says_so(admin: Resident, admin2: Resident) -> None:
    encoding_now = make_video(admin2, title="Andens revy", published=False)
    VideoFile.objects.filter(video=encoding_now).update(state=FileState.PROCESSING, progress=40)
    waiting = make_video(admin, title="Min revy", published=False)
    VideoFile.objects.filter(video=waiting).update(state=FileState.QUEUED, progress=0)
    Video.objects.filter(pk=waiting.pk).update(file=None)  # a first upload: nothing plays yet
    client = client_for(admin)
    status = reverse("gahkflix:status", args=[waiting.pk])
    assert client.get(status).json()["ahead"] == 1

    edit = client.get(reverse("gahkflix:edit", args=[waiting.pk])).content.decode()
    assert "Videoen venter i kø" in edit and "I kø · 1 video foran" in edit
    upload_page = client.get(reverse("gahkflix:upload")).content.decode()
    assert "I kø · 1 foran" in upload_page and "0 %" not in upload_page

    VideoFile.objects.filter(video=encoding_now).update(state=FileState.READY)
    assert client.get(status).json()["ahead"] == 0
    assert "I kø · den næste" in client.get(reverse("gahkflix:mine")).content.decode()


def test_the_same_file_is_refused_before_it_is_sent(admin: Resident, member: Resident) -> None:
    existing = make_video(admin, title="Julerevy")
    existing_file = existing.file
    assert existing_file is not None
    response = upload(client_for(member), b"x" * existing_file.size, fingerprint=existing_file.fingerprint)
    assert response.status_code == 409
    assert "Julerevy" in response.json()["error"]


def test_a_duplicate_the_fingerprint_missed_is_caught_by_the_worker(
    admin: Resident, member: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        upload(client_for(admin), mp4_bytes())
    with django_capture_on_commit_callbacks(execute=True):
        upload(client_for(member), mp4_bytes(), name="kopi.mp4", fingerprint="f" * 64)
    copy = VideoFile.objects.get(original_name="kopi.mp4")
    assert copy.state == FileState.FAILED
    assert "findes allerede" in copy.error
    assert not get_video_storage().exists(copy.original.name)


@pytest.mark.parametrize(
    ("name", "size", "message"),
    [("revy.pdf", 10, "Filtypen"), ("revy.mp4", 0, "tom"), ("revy.mp4", 10 * 1024**3, "for stor")],
)
def test_begin_checks_the_file(admin: Resident, name: str, size: int, message: str) -> None:
    response = client_for(admin).post(
        reverse("gahkflix:upload_begin"),
        {"name": name, "size": size, "type": "", "fingerprint": "a" * 64},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert message in response.json()["error"]


def test_commit_refuses_a_file_that_did_not_arrive_whole(admin: Resident) -> None:
    response = upload(client_for(admin), b"short", declared_size=1000)
    assert response.status_code == 409
    assert not Video.objects.exists()
    assert not list((Path(get_video_storage().location) / "gahkflix").rglob("*.mp4"))  # type: ignore[attr-defined]


def test_commit_refuses_somebody_elses_token(admin: Resident, member: Resident) -> None:
    begin = client_for(admin).post(
        reverse("gahkflix:upload_begin"),
        {"name": "revy.mp4", "size": 5, "type": "video/mp4", "fingerprint": "b" * 64},
        content_type="application/json",
    )
    response = client_for(member).post(
        reverse("gahkflix:upload_commit"), {"token": begin.json()["token"]}, content_type="application/json"
    )
    assert response.status_code == 409


def test_a_file_without_video_fails_and_says_so(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        upload(client_for(admin), b"not a video at all" * 100)
    video_file = VideoFile.objects.get()
    assert video_file.state == FileState.FAILED
    assert video_file.video.file is None
    assert notified(admin, categories.GAHKFLIX_UPLOADS)


def test_a_new_version_replaces_the_file_and_keeps_the_rest(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, mp4_bytes())
    video = Video.objects.get()
    video.published_at = timezone.now()
    video.save()
    first = video.file
    assert first is not None
    old_keys = [first.original.name, first.hd.name]
    with django_capture_on_commit_callbacks(execute=True):
        response = upload(client, other_clip(), name="revy-v2.mp4", video=video)
    assert response.status_code == 201
    video.refresh_from_db()
    assert video.file is not None and video.file.original_name == "revy-v2.mp4"
    assert video.is_published
    assert not VideoFile.objects.filter(pk=first.pk).exists()
    assert not any(get_video_storage().exists(key) for key in old_keys)
    assert Video.objects.count() == 1


def test_no_new_version_after_seven_days(admin: Resident) -> None:
    video = make_video(admin, days_old=8)
    response = client_for(admin).post(
        reverse("gahkflix:upload_begin"),
        {"name": "v2.mp4", "size": 5, "type": "video/mp4", "fingerprint": "c" * 64, "video": video.pk},
        content_type="application/json",
    )
    assert response.status_code == 403


# --- Who sees what ------------------------------------------------------------------------------


def test_a_draft_is_seen_only_by_its_uploader_and_administrators(
    open_gate: None, plain: Resident, admin: Resident, make_resident: Callable[..., Resident]
) -> None:
    draft = make_video(plain, published=False)
    other = make_resident(email="anden@gahk.dk")
    assert client_for(plain).get(reverse("gahkflix:detail", args=[draft.pk])).status_code == 200
    assert client_for(admin).get(reverse("gahkflix:detail", args=[draft.pk])).status_code == 200
    assert client_for(other).get(reverse("gahkflix:detail", args=[draft.pk])).status_code == 404
    assert client_for(other).get(reverse("gahkflix:picture", args=[draft.pk, "thumbnail"])).status_code == 404


def test_files_are_served_after_the_access_check(admin: Resident) -> None:
    video = make_video(admin)
    client = client_for(admin)
    stream = client.get(reverse("gahkflix:stream", args=[video.pk, "hd"]))
    assert stream.status_code == 200 and stream["Content-Type"] == "video/mp4"
    assert client.get(reverse("gahkflix:stream", args=[video.pk, "fullhd"])).status_code == 404
    assert client.get(reverse("gahkflix:picture", args=[video.pk, "banner"])).status_code == 200


def test_download_in_hd_full_hd_or_the_original(admin: Resident) -> None:
    video = make_video(admin, title='Revy: "Den store"')
    client = client_for(admin)

    def download(variant: str) -> Any:  # noqa: ANN401
        return client.get(reverse("gahkflix:download", args=[video.pk, variant]))

    original = download("original")
    assert original.status_code == 200 and 'filename="revy.mp4"' in original["Content-Disposition"]
    hd = download("hd")
    assert hd.status_code == 200 and hd["Content-Type"] == "video/mp4"
    assert 'filename="Revy Den store (HD).mp4"' in hd["Content-Disposition"]
    assert download("fullhd").status_code == 404  # this one has no Full HD rendition
    VideoFile.objects.filter(pk=video.file_id).update(full_hd=video.file.hd.name)  # type: ignore[union-attr]
    assert "(Full HD).mp4" in download("fullhd")["Content-Disposition"]
    assert download("4k").status_code == 404
    # Encoded before the sizes were recorded: the page asks the storage once, and keeps the answer.
    VideoFile.objects.filter(pk=video.file_id).update(hd_size=None, full_hd_size=None)
    page = client.get(reverse("gahkflix:detail", args=[video.pk])).content.decode()
    for variant in ("hd", "fullhd", "original"):
        assert reverse("gahkflix:download", args=[video.pk, variant]) in page
    video.file.refresh_from_db()  # type: ignore[union-attr]
    assert (video.file.hd_size, video.file.full_hd_size) == (2, 2)  # type: ignore[union-attr]
    assert page.count("2\xa0bytes") == 2 and "3\xa0bytes" in page  # HD, Full HD, and the original


def test_the_player_config_for_the_overlay(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    first = make_video(admin, title="En", series=series, season=1, episode=1)
    second = make_video(admin, title="To", series=series, season=1, episode=2)
    services.save_position(first, admin, 120.0)
    client = client_for(admin)

    config = client.get(reverse("gahkflix:play", args=[first.pk]), {"format": "json"}).json()

    assert config["title"] == "Gangen · S1:A1" and config["subtitle"] == "En"
    assert config["streams"] == {"hd": reverse("gahkflix:stream", args=[first.pk, "hd"])}
    assert config["startAt"] == 120.0
    assert {key: config["next"][key] for key in ("url", "title", "kind", "label")} == {
        "url": reverse("gahkflix:play", args=[second.pk]),
        "title": "To",
        "kind": "episode",
        "label": "Gangen · S1:A2",
    }
    assert config["next"]["image"].startswith(reverse("gahkflix:picture", args=[second.pk, "banner"]))
    # After the last episode, a film.
    film = make_video(admin, title="Revy", description="ord " * 100)
    last = client.get(reverse("gahkflix:play", args=[second.pk]), {"format": "json"}).json()["next"]
    assert (last["url"], last["kind"], last["label"]) == (
        reverse("gahkflix:play", args=[film.pk]),
        "film",
        "",
    )
    assert len(last["description"]) <= 202 and last["description"].endswith(" …")
    assert (
        client.get(reverse("gahkflix:play", args=[first.pk]), {"format": "json", "t": "0"}).json()["startAt"]
        == 0
    )
    draft = make_video(admin, published=False)
    VideoFile.objects.filter(video=draft).delete()
    assert client.get(reverse("gahkflix:play", args=[draft.pk]), {"format": "json"}).status_code == 409


# --- Editing ------------------------------------------------------------------------------------


def test_subtitle_labels_name_the_language_and_what_else_the_file_says() -> None:
    from gahkflix.views import _subtitle_label

    def label(**fields: Any) -> str:  # noqa: ANN401
        return _subtitle_label(VideoSubtitle(position=0, **fields), 3)

    assert label(language="dan") == "Dansk"
    assert label(language="ENG", title="English") == "Engelsk (English)"
    assert label(language="eng", title="Engelsk") == "Engelsk"
    assert label(language="dan", title="Kommentarer") == "Dansk (Kommentarer)"
    assert label(language="dan", is_forced=True) == "Dansk – kun tvungne"
    assert label(language="xho") == "xho"  # a language not in the list: its code
    assert label() == "Spor 3"


def test_edits_within_30_days_apply_directly(
    admin: Resident, member: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin, days_old=10)
    cast = [
        {"resident": member.pk, "name": "", "role": "Hamlet"},
        {"resident": None, "name": "Hans Gæst", "role": ""},
    ]
    with django_capture_on_commit_callbacks(execute=True):
        response = client_for(admin).post(
            reverse("gahkflix:edit", args=[video.pk]),
            details(
                video,
                title="Revy 2026 – director's cut",
                cast=cast,
                tags=["revy", "Jul"],
                released_on="2026-03-01",
            ),
        )
    assert response.status_code == 302
    video.refresh_from_db()
    assert video.title == "Revy 2026 – director's cut"
    assert video.released_on == date(2026, 3, 1) and video.release_source == DateSource.MANUAL
    assert [(m.resident, m.name, m.role) for m in video.cast.all()] == [
        (member, member.full_name, "Hamlet"),
        (None, "Hans Gæst", ""),
    ]
    assert sorted(video.tags.values_list("name", flat=True)) == ["Jul", "revy"]
    assert notified(member, categories.GAHKFLIX_CAST)
    assert not ChangeRequest.objects.exists()


def test_after_30_days_an_edit_needs_another_administrator(
    admin: Resident,
    admin2: Resident,
    member: Resident,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    video = make_video(member, days_old=31)
    with django_capture_on_commit_callbacks(execute=True):
        client_for(member).post(reverse("gahkflix:edit", args=[video.pk]), details(video, title="Ny titel"))
    video.refresh_from_db()
    assert video.title == "Revy 2026"
    change = ChangeRequest.objects.get()
    assert change.kind == ChangeRequest.Kind.EDIT and change.changes == {"title": "Ny titel"}
    assert notified(admin, categories.GAHKFLIX_APPROVALS)
    assert not notified(member, categories.GAHKFLIX_APPROVALS)

    # The one who asked cannot approve it; somebody else's proposal must wait.
    assert (
        client_for(member)
        .post(reverse("gahkflix:request_vote", args=[change.pk]), {"decision": "approve"})
        .status_code
        == 403
    )
    client_for(admin2).post(reverse("gahkflix:edit", args=[video.pk]), details(video, title="Anden titel"))
    assert ChangeRequest.objects.count() == 1

    with django_capture_on_commit_callbacks(execute=True):
        client_for(admin).post(reverse("gahkflix:request_vote", args=[change.pk]), {"decision": "approve"})
    change.refresh_from_db()
    video.refresh_from_db()
    assert change.state == ChangeRequest.State.APPROVED
    assert video.title == "Ny titel"
    assert notified(member, categories.GAHKFLIX_UPLOADS)


def test_a_rejected_picture_proposal_is_thrown_away(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin, days_old=40)
    frame = VideoFrame(video=video, at_seconds=1.0)
    frame.image.save("frame.jpg", ContentFile(jpeg_bytes(size=(320, 180))), save=False)
    frame.save()
    old_thumbnail = video.thumbnail.name
    client_for(admin).post(
        reverse("gahkflix:choose_picture", args=[video.pk]), {"kind": "thumbnail", "frame": frame.pk}
    )
    change = ChangeRequest.objects.get()
    proposed = change.changes["thumbnail"]["key"]
    assert get_video_storage().exists(proposed)
    video.refresh_from_db()
    assert video.thumbnail.name == old_thumbnail
    assert (
        client_for(admin2).get(reverse("gahkflix:request_picture", args=[change.pk, "thumbnail"])).status_code
        == 200
    )

    with django_capture_on_commit_callbacks(execute=True):
        client_for(admin2).post(
            reverse("gahkflix:request_vote", args=[change.pk]), {"decision": "reject", "comment": "Sløret"}
        )
    change.refresh_from_db()
    assert change.state == ChangeRequest.State.REJECTED and change.note == "Sløret"
    assert not get_video_storage().exists(proposed)


def test_episode_numbers_are_unique_within_a_series(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    make_video(admin, title="Pilot", series=series, season=1, episode=1)
    second = make_video(admin, title="Afsnit to", series=series)
    response = client_for(admin).post(
        reverse("gahkflix:edit", args=[second.pk]), details(second, series=series.pk, season=1, episode=1)
    )
    assert response.status_code == 200
    assert "findes allerede" in response.content.decode()


def test_publishing_saves_what_was_typed_first(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    """The publish button belongs to the details form: a draft is never published under the title
    it had before, while the one typed is lost."""
    video = make_video(admin, title="revy_final_v3", published=False)
    client = client_for(admin)
    edit = client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    assert f'data-flix-details="{video.pk}"' in edit and 'form="flix-details"' in edit
    publish = reverse("gahkflix:publish", args=[video.pk])

    refused = client.post(publish, details(video, title="Revyen", season="2"))  # a season, but no series
    assert refused.status_code == 200 and "data-flix-bound" in refused.content.decode()
    video.refresh_from_db()
    assert video.is_draft and video.title == "revy_final_v3"

    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(publish, details(video, title="Revyen")).status_code == 302
    video.refresh_from_db()
    assert video.is_published and video.title == "Revyen"
    [announced] = notified(admin2, categories.GAHKFLIX_NEW)
    assert announced.title == "Ny på GAHKFlix: Revyen"
    kinds = list(video.events.order_by("pk").values_list("kind", flat=True))
    assert kinds == [VideoEvent.Kind.EDITED, VideoEvent.Kind.PUBLISHED]


def test_new_frames_are_drawn_without_leaving_the_page(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, mp4_bytes())
    video = Video.objects.get()
    response = client.post(reverse("gahkflix:new_frames", args=[video.pk]) + "?format=json")
    assert response.json() == {"batch": 1}  # the batch to wait past
    # Drawn already: Celery runs its jobs at once in the tests. The page polls for this.
    assert client.get(reverse("gahkflix:status", args=[video.pk])).json()["batch"] == 2
    assert services.frame_batch(video) == 2 and len(services.current_frames(video)) >= 1


def test_a_series_made_from_the_edit_page_is_picked(admin: Resident) -> None:
    video = make_video(admin, published=False)
    client = client_for(admin)
    assert "data-flix-series-dialog" in client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    # The dialog: created, and handed back to be picked.
    create = reverse("gahkflix:series_create") + "?format=json"
    created = client.post(create, {"title": "Gangen", "description": ""})
    assert created.status_code == 201
    assert created.json() == {"id": Series.objects.get(title="Gangen").pk, "title": "Gangen"}
    clash = client.post(create, {"title": "gangen", "description": ""})
    assert clash.status_code == 400 and "findes allerede" in clash.json()["error"]
    # Without the dialog: a page of its own, then back to the edit page with the series picked.
    edit = reverse("gahkflix:edit", args=[video.pk])
    back = client.post(
        reverse("gahkflix:series_create"), {"title": "Sketches", "description": "", "next": edit}
    )
    sketches = Series.objects.get(title="Sketches")
    assert back["Location"] == f"{edit}?serie={sketches.pk}"
    assert client.get(back["Location"]).context["form"]["series"].value() == sketches.pk


# --- The release date ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("released_on", "label"),
    [("2015", "2015"), ("2015-03", "marts 2015"), ("2015-03-12", "12. marts 2015")],
)
def test_a_release_date_needs_only_its_year(admin: Resident, released_on: str, label: str) -> None:
    video = make_video(admin, published=False)
    client = client_for(admin)
    response = client.post(reverse("gahkflix:edit", args=[video.pk]), details(video, released_on=released_on))
    assert response.status_code == 302
    video.refresh_from_db()
    assert services.snapshot(video)["released_on"] == released_on
    assert video.release_source == DateSource.MANUAL
    assert label in client.get(reverse("gahkflix:detail", args=[video.pk])).content.decode()
    # The edit page shows what is known, and leaves the rest empty.
    form = client.get(reverse("gahkflix:edit", args=[video.pk])).context["form"]
    assert [form[name].value() for name in ("released_year", "released_month", "released_day")] == [
        int(part) if part else None for part in [*released_on.split("-"), None, None][:3]
    ]


@pytest.mark.parametrize(
    ("posted", "field", "message"),
    [
        ({"released_year": "2015", "released_day": "12"}, "released_day", "Vælg også måneden"),
        ({}, "released_year", "Udfyld udgivelsesdatoen – mindst året."),
        ({"released_month": "3"}, "released_year", "mindst året"),
        (
            {"released_year": "2015", "released_month": "2", "released_day": "30"},
            "released_day",
            "Der er ingen 30. februar i 2015.",
        ),
        ({"released_year": str(date.today().year + 2)}, "released_year", "fremtiden"),
    ],
)
def test_a_release_date_that_cannot_be(
    admin: Resident, posted: dict[str, str], field: str, message: str
) -> None:
    from gahkflix.forms import VideoDetailsForm

    video = make_video(admin, published=False)
    blank = {"released_year": "", "released_month": "", "released_day": ""}
    form = VideoDetailsForm({**details(video), **blank, **posted}, video=video)
    assert not form.is_valid()
    assert message in " ".join(form.errors[field])


def test_a_cleared_release_date_falls_back_to_the_upload(admin: Resident) -> None:
    video = make_video(admin, published=False)
    services.apply_changes(video, {"released_on": "2015-03"}, admin)
    services.apply_changes(video, {"released_on": None}, admin)
    video.refresh_from_db()
    assert (video.released_on, video.release_source) == (None, "")
    assert video.date_label == date_format(timezone.localdate(video.created_at), "j. F Y")


def test_the_timeline_files_a_film_known_only_by_its_year_after_the_months(admin: Resident) -> None:
    for title, released_on in (("Forårsfest", "2015-03-12"), ("Revyen", "2015"), ("Nytår", "2015-01")):
        services.apply_changes(make_video(admin, title=title), {"released_on": released_on}, admin)
    [(year, months)] = services.timeline()
    assert year == 2015
    assert [(month, [video.title for video in videos]) for month, videos in months] == [
        (3, ["Forårsfest"]),
        (1, ["Nytår"]),
        (None, ["Revyen"]),
    ]
    page = client_for(admin).get(reverse("gahkflix:timeline")).content.decode()
    assert page.index("Marts") < page.index("Januar") < page.index("Uden måned")


def test_a_proposed_release_date_reads_as_a_date(admin: Resident, admin2: Resident) -> None:
    video = make_video(admin, days_old=40)
    change = services.propose(video, {"released_on": "2015-03"}, admin)
    page = client_for(admin2).get(reverse("gahkflix:request", args=[change.pk])).content.decode()
    assert "Udgivelsesdato" in page and "marts 2015" in page


def test_a_date_set_by_hand_is_not_guessed_over_by_a_new_version(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, mp4_bytes())
    video = Video.objects.get()
    client.post(reverse("gahkflix:edit", args=[video.pk]), details(video, released_on="1999"))
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, other_clip(), name="Revy 2009.mp4", video=video)
    video.refresh_from_db()
    assert video.file is not None and video.file.original_name == "Revy 2009.mp4"
    assert services.snapshot(video)["released_on"] == "1999"


_MAY_2009 = datetime(2009, 5, 12, 20, 0, tzinfo=UTC)
_EXPORTED = datetime(2021, 6, 5, 14, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("name", "recorded_at", "tags", "expected"),
    [
        # A whole date in the name: phones, Dropbox's camera uploads, the Danish way.
        ("VID_20150312_183045.mp4", None, {}, ("2015-03-12", DateSource.NAME)),
        ("2015-03-12 18.30.45.mov", _EXPORTED, {}, ("2015-03-12", DateSource.NAME)),
        ("Revy 12.03.2015.mp4", None, {}, ("2015-03-12", DateSource.NAME)),
        # A year in the name, and the camera's clock in that year: the clock's day.
        ("Revy 2009.mp4", _MAY_2009, {}, ("2009-05-12", DateSource.METADATA)),
        # The clock in another year is the day it was exported: the name's year.
        ("Revy 2009.mp4", _EXPORTED, {}, ("2009", DateSource.NAME)),
        ("Julefrokost (2014) final.mkv", None, {}, ("2014", DateSource.NAME)),
        # A camera's file counter is not a year.
        ("IMG_1999.MOV", None, {}, ("2020-09-13", DateSource.MODIFIED)),
        ("1920x1080 eksport.mp4", None, {}, ("2020-09-13", DateSource.MODIFIED)),
        # The tags: an AVI's ICRD, an MP4's ©day, written all sorts of ways.
        ("film.avi", None, {"date": "2008-11-20"}, ("2008-11-20", DateSource.METADATA)),
        ("film.avi", None, {"date": "2009:05:12 14:30:00"}, ("2009-05-12", DateSource.METADATA)),
        ("film.mp4", None, {"date": "2015-03"}, ("2015-03", DateSource.METADATA)),
        ("film.mp4", None, {"date": "Tue May 12 14:30:00 2009"}, ("2009", DateSource.METADATA)),
        ("film.mp4", _MAY_2009, {"date": "2009"}, ("2009-05-12", DateSource.METADATA)),
        ("film.mp4", _EXPORTED, {"year": "2012"}, ("2012", DateSource.METADATA)),
        (
            "film.mkv",
            None,
            {"date_released": "2016", "date_recorded": "2015-12-24"},
            ("2016", DateSource.METADATA),
        ),
        # The camera's clock alone.
        ("film.mp4", _EXPORTED, {}, ("2021-06-05", DateSource.METADATA)),
    ],
)
def test_the_release_date_is_guessed_from_the_file(
    name: str, recorded_at: datetime | None, tags: dict[str, str], expected: tuple[str, str]
) -> None:
    modified = datetime(2020, 9, 13, 12, 0, tzinfo=UTC)
    found = dating.guess(name=name, recorded_at=recorded_at, tags=tags, modified_at=modified)
    assert found is not None
    assert (found.date.iso(), found.source) == expected


def test_no_guess_without_anything_to_go_by() -> None:
    assert dating.guess(name="film.mp4", recorded_at=None, tags={"date": "0000"}, modified_at=None) is None
    assert PartialDate.parse("2015-02-30") is None and PartialDate.parse("15") is None
    assert PartialDate.parse("2015-03") == PartialDate(date(2015, 3, 1), DatePrecision.MONTH)


# --- Premieres ---------------------------------------------------------------------------------


def evening(days: int) -> datetime:
    """20:00 local time, `days` from today."""
    return (timezone.localtime() + timedelta(days=days)).replace(hour=20, minute=0, second=0, microsecond=0)


def stripes() -> bytes:
    """A sharp picture: black and white squares at random, which a blur turns grey (not regular
    bars, which a box-approximated blur can let through)."""
    import random
    from io import BytesIO

    from PIL import Image

    rng = random.Random(7)
    blocks = [[rng.choice((0, 255)) for _x in range(80)] for _y in range(45)]
    image = Image.new("L", (640, 360))
    image.putdata([blocks[y // 8][x // 8] for y in range(360) for x in range(640)])
    output = BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


def contrast(data: bytes) -> float:
    from io import BytesIO

    from PIL import Image, ImageStat

    with Image.open(BytesIO(data)) as image:
        return float(ImageStat.Stat(image.convert("L")).stddev[0])


def content_of(response: Any) -> bytes:  # noqa: ANN401
    return b"".join(response.streaming_content) if response.streaming else response.content


def test_a_future_release_date_needs_a_premiere_with_a_time(admin: Resident) -> None:
    from gahkflix.forms import VideoDetailsForm

    video = make_video(admin, published=False)
    tomorrow = timezone.localdate() + timedelta(days=1)
    form = VideoDetailsForm(details(video, released_on=tomorrow.isoformat()), video=video)
    assert not form.is_valid() and "Sæt flueben ved Premiere" in " ".join(form.errors["released_year"])
    # Ticked: the whole date and a time, no more than a year ahead.
    no_time = VideoDetailsForm({**details(video, premiere_at=evening(1)), "premiere_time": ""}, video=video)
    assert not no_time.is_valid() and "klokkeslættet" in " ".join(no_time.errors["premiere_time"])
    no_day = VideoDetailsForm({**details(video, premiere_at=evening(1)), "released_day": ""}, video=video)
    assert not no_day.is_valid() and "dag, måned og år" in " ".join(no_day.errors["premiere"])
    too_far = VideoDetailsForm(details(video, premiere_at=evening(400)), video=video)
    assert not too_far.is_valid() and "et år" in " ".join(too_far.errors["premiere"])

    client = client_for(admin)
    edit = reverse("gahkflix:edit", args=[video.pk])
    saved = client.post(edit, details(video, premiere_at=evening(3), premiere_blur=PremiereBlur.MEDIUM))
    assert saved.status_code == 302
    video.refresh_from_db()
    assert video.premiere_at == evening(3) and video.premiere_blur == PremiereBlur.MEDIUM
    assert video.release == PartialDate(evening(3).date(), DatePrecision.DAY)
    assert video.release_source == DateSource.MANUAL
    page = client.get(edit)
    form = page.context["form"]
    assert form["premiere"].value() is True and form["premiere_time"].value() == time(20, 0)
    assert "data-flix-premiere-preview" in page.content.decode()
    [event] = video.events.filter(kind=VideoEvent.Kind.EDITED)
    assert set(event.changes) >= {"premiere_at", "premiere_blur", "released_on"}
    history = client.get(reverse("gahkflix:history", args=[video.pk])).content.decode()
    assert video.premiere_label in history and "Middel sløret" in history


def test_a_premiere_already_past_is_released_at_once(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin, title="Revyen", published=False)
    with django_capture_on_commit_callbacks(execute=True):
        client_for(admin).post(
            reverse("gahkflix:publish", args=[video.pk]), details(video, premiere_at=evening(-2))
        )
    video.refresh_from_db()
    assert video.is_released and video.announced_at is not None and not video.comes_out_at_premiere
    # Shown long before it came to GAHKFlix: new here, not a premiere.
    [announced] = notified(admin2, categories.GAHKFLIX_NEW)
    assert announced.title == "Ny på GAHKFlix: Revyen"
    assert not video.events.filter(kind=VideoEvent.Kind.PREMIERED).exists()
    # Past its premiere, its page shows the day, not the time.
    page = client_for(admin2).get(reverse("gahkflix:detail", args=[video.pk])).content.decode()
    assert date_format(evening(-2), "j. F Y") in page and "kl. 20.00" not in page


def test_an_upcoming_premiere_is_listed_but_not_opened(
    open_gate: None,
    admin: Resident,
    admin2: Resident,
    plain: Resident,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    video = make_video(
        admin,
        title="Julerevyen",
        description="Hemmelig handling",
        published=False,
        series=series,
        season=1,
        episode=2,
    )
    services.apply_changes(
        video, {"tags": ["revy"], "cast": [{"resident": plain.pk, "name": "", "role": "Nisse"}]}, admin
    )
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        published = client.post(
            reverse("gahkflix:publish", args=[video.pk]),
            # Its cast (plain) is kept out too here; that they may otherwise watch it early is
            # test_the_cast_may_watch_an_upcoming_premiere_early.
            details(video, premiere_at=evening(2), premiere_blur=PremiereBlur.HEAVY, cast_preview=False),
        )
    assert published.status_code == 302
    video.refresh_from_db()
    assert video.is_upcoming and video.announced_at is None
    # Nobody is told yet: not about the film, not about being in it.
    assert not notified(admin2, categories.GAHKFLIX_NEW) and not notified(plain, categories.GAHKFLIX_CAST)
    label = video.premiere_label
    assert label.endswith("kl. 20.00")

    reader = client_for(plain)
    detail = reverse("gahkflix:detail", args=[video.pk])
    home = reader.get(reverse("gahkflix:home")).content.decode()
    assert "Kommer snart" in home and "Julerevyen" in home and label in home and "Gangen" in home
    assert f'href="{detail}"' not in home and "Hemmelig handling" not in home
    for url in (
        detail,
        reverse("gahkflix:play", args=[video.pk]),
        reverse("gahkflix:stream", args=[video.pk, "hd"]),
        reverse("gahkflix:download", args=[video.pk, "original"]),
        reverse("gahkflix:picture", args=[video.pk, "banner"]),
    ):
        assert reader.get(url).status_code == 404, url
    series_page = reader.get(reverse("gahkflix:series", args=[series.pk])).content.decode()
    assert "Julerevyen" in series_page and label in series_page and f'href="{detail}"' not in series_page
    assert "Afspil første afsnit" not in series_page
    assert label in reader.get(reverse("gahkflix:timeline")).content.decode()
    # What is not out yet is not found either: its description, tags and cast.
    assert not reader.get(reverse("gahkflix:search"), {"q": "Hemmelig"}).context["videos"]
    assert not reader.get(reverse("gahkflix:tag", args=["revy"])).context["videos"]
    assert not services.credits_of(plain)
    # Its uploader and the administrators may open it.
    own = client.get(detail).content.decode()
    assert f"Premiere {label}" in own and "Indtil da kan kun du og administratorerne" in own
    assert client_for(admin2).get(detail).status_code == 200
    assert "Kommende premierer" in client.get(reverse("gahkflix:mine")).content.decode()
    # For them, its card is a link.
    assert f'href="{detail}"' in client.get(reverse("gahkflix:home")).content.decode()
    assert (
        f'href="{detail}"'
        in client_for(admin2).get(reverse("gahkflix:series", args=[series.pk])).content.decode()
    )


def test_an_upcoming_premiere_shows_its_thumbnail_blurred(
    open_gate: None, admin: Resident, plain: Resident
) -> None:
    from gahkflix.templatetags.gahkflix import picture_url

    video = make_video(admin, premiere_at=evening(2), premiere_blur=PremiereBlur.HEAVY)
    video.thumbnail.save("stripes.jpg", ContentFile(stripes()))
    sharp = contrast(stripes())
    url = picture_url(video)
    assert url.endswith("&premiere=heavy")
    reader = client_for(plain)
    shown = reader.get(url)
    assert shown.status_code == 200 and shown["Cache-Control"] == "private, max-age=604800"
    assert contrast(shown.content) < sharp / 4
    # The plain address, or another blur, gets the same, and is not kept past the premiere.
    for other in (url.split("&")[0], url.replace("heavy", "none")):
        response = reader.get(other)
        assert contrast(content_of(response)) < sharp / 4 and response["Cache-Control"] == "no-store"
    # The uploader sees the picture itself, and any blur to compare.
    uploader = client_for(admin)
    assert contrast(content_of(uploader.get(url.split("&")[0]))) > sharp * 0.8
    light = contrast(content_of(uploader.get(url.replace("heavy", "light"))))
    assert contrast(shown.content) < light < sharp
    assert picture_url(video, as_premiere=False) == url.split("&")[0]
    # A cached copy swept before it is read: from storage instead.
    with patch("gahkflix.cache.cached_picture", return_value=Path("/nonexistent/swept.jpg")):
        assert contrast(content_of(reader.get(url))) < sharp / 4
    # Once it is out, the thumbnail is itself again, at an address of its own.
    Video.objects.filter(pk=video.pk).update(premiere_at=timezone.now() - timedelta(minutes=1))
    video.refresh_from_db()
    assert picture_url(video) == url.split("&")[0]
    assert contrast(content_of(reader.get(picture_url(video)))) > sharp * 0.8


def test_a_premiere_is_announced_when_it_comes(
    admin: Resident,
    admin2: Resident,
    member: Resident,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    video = make_video(admin, title="Julerevyen", published=False)
    services.apply_changes(video, {"cast": [{"resident": member.pk, "name": "", "role": ""}]}, admin)
    with django_capture_on_commit_callbacks(execute=True):
        client_for(admin).post(
            reverse("gahkflix:publish", args=[video.pk]), details(video, premiere_at=evening(1))
        )
        assert tasks.announce_released() == 0
    assert not notified(admin2, categories.GAHKFLIX_NEW)

    # A day on: published yesterday, its premiere has just come.
    Video.objects.filter(pk=video.pk).update(
        published_at=timezone.now() - timedelta(days=1), premiere_at=timezone.now() - timedelta(seconds=30)
    )
    with django_capture_on_commit_callbacks(execute=True):
        assert tasks.announce_released() == 1
        assert tasks.announce_released() == 0  # once
    [announced] = notified(admin2, categories.GAHKFLIX_NEW)
    assert announced.title == "Premiere på GAHKFlix: Julerevyen"
    assert notified(member, categories.GAHKFLIX_CAST)
    assert not notified(admin, categories.GAHKFLIX_NEW)
    assert video.events.filter(kind=VideoEvent.Kind.PREMIERED).count() == 1
    assert client_for(admin2).get(reverse("gahkflix:detail", args=[video.pk])).status_code == 200


@pytest.fixture
def lined_up(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """The minutes announcements were lined up for, instead of running them (eager in the tests)."""
    minutes: list[datetime] = []
    monkeypatch.setattr(
        tasks.announce_released, "apply_async", lambda **options: minutes.append(options["eta"])
    )
    return minutes


def test_a_premiere_is_announced_on_its_minute_without_a_job_every_minute(
    admin: Resident, lined_up: list[datetime], django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    later = make_video(admin, title="Om et døgn", published=False)
    publish_now(client, later, django_capture_on_commit_callbacks, premiere_at=evening(1))
    assert lined_up == []  # far off: no job waits days on the broker for it
    soon = make_video(admin, title="Om lidt", published=False)
    moment = (timezone.now() + timedelta(minutes=12)).replace(second=0, microsecond=0)
    publish_now(client, soon, django_capture_on_commit_callbacks, premiere_at=moment)
    assert lined_up == [moment]  # published at short notice: lined up at once

    # The quarter-hourly sweep lines up what comes within 20 minutes, and nothing further off.
    lined_up.clear()
    with django_capture_on_commit_callbacks(execute=True):
        assert services.announce_premieres() == (0, 1)
    assert lined_up == [moment]
    # And announces what came out unannounced, a lost job's premiere among them.
    with django_capture_on_commit_callbacks(execute=True):
        assert tasks.announce_premieres() == "0 announced, 1 lined up"
    Video.objects.filter(pk=soon.pk).update(premiere_at=timezone.now() - timedelta(minutes=1))
    with django_capture_on_commit_callbacks(execute=True):
        assert tasks.announce_premieres() == "1 announced, 0 lined up"


def test_a_premiere_taken_away_is_announced_at_once(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin, title="Revyen", published=False)
    client = client_for(admin)
    client.post(reverse("gahkflix:publish", args=[video.pk]), details(video, premiere_at=evening(5)))
    video.refresh_from_db()
    today = timezone.localdate().isoformat()
    with django_capture_on_commit_callbacks(execute=True):
        taken_away = client.post(
            reverse("gahkflix:edit", args=[video.pk]), details(video, premiere_at=None, released_on=today)
        )
    assert taken_away.status_code == 302
    video.refresh_from_db()
    assert video.premiere_at is None and video.is_released and video.announced_at is not None
    assert services.announce_released() == 0  # not left to the next round
    [announced] = notified(admin2, categories.GAHKFLIX_NEW)
    assert announced.title == "Ny på GAHKFlix: Revyen"
    assert not video.events.filter(kind=VideoEvent.Kind.PREMIERED).exists()


def test_a_video_out_for_more_than_a_day_cannot_premiere_later(admin: Resident) -> None:
    video = make_video(admin, days_old=2)
    response = client_for(admin).post(
        reverse("gahkflix:edit", args=[video.pk]), details(video, premiere_at=evening(2))
    )
    assert response.status_code == 200 and "mere end et døgn" in response.content.decode()
    video.refresh_from_db()
    assert video.premiere_at is None


def publish_now(client: Client, video: Video, capture: Callable[..., Any], **changes: Any) -> None:  # noqa: ANN401
    with capture(execute=True):
        assert (
            client.post(reverse("gahkflix:publish", args=[video.pk]), details(video, **changes)).status_code
            == 302
        )
    video.refresh_from_db()


def test_a_video_out_less_than_a_day_can_be_made_a_draft_again(
    admin: Resident,
    admin2: Resident,
    member: Resident,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    video = make_video(admin, title="Revyen", published=False, days_old=120)  # uploaded long ago
    services.apply_changes(video, {"cast": [{"resident": member.pk, "name": "", "role": ""}]}, admin)
    client = client_for(admin)
    publish_now(client, video, django_capture_on_commit_callbacks)
    assert notified(admin2, categories.GAHKFLIX_NEW) and notified(member, categories.GAHKFLIX_CAST)
    edit = client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    assert "Gør til kladde igen" in edit and "Træk udgivelsen tilbage" in edit

    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(reverse("gahkflix:unpublish", args=[video.pk])).status_code == 302
    video.refresh_from_db()
    assert video.is_draft and video.announced_at is None
    # What everybody was told is taken back, and it is a draft for 90 days from now, not from its upload.
    assert not notified(admin2, categories.GAHKFLIX_NEW) and not notified(member, categories.GAHKFLIX_CAST)
    assert video.draft_deleted_on == timezone.localdate() + timedelta(days=90)
    assert video not in services.expired_drafts() and video not in services.drafts_to_remind()
    assert video.events.filter(kind=VideoEvent.Kind.UNPUBLISHED, actor=admin).exists()
    assert (
        "gjorde videoen til en kladde igen"
        in client.get(reverse("gahkflix:history", args=[video.pk])).content.decode()
    )

    # Published again, it is announced again; a day after it came out, it stays out.
    publish_now(client, video, django_capture_on_commit_callbacks)
    assert notified(admin2, categories.GAHKFLIX_NEW)
    Video.objects.filter(pk=video.pk).update(published_at=timezone.now() - timedelta(hours=25))
    video.refresh_from_db()
    assert not video.can_be_taken_back
    assert "Gør til kladde igen" not in client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    client.post(reverse("gahkflix:unpublish", args=[video.pk]))
    video.refresh_from_db()
    assert video.is_published
    with pytest.raises(ValidationError):
        services.unpublish(video, admin)


def test_a_video_out_less_than_a_day_can_get_a_premiere_later(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    """Published by mistake, with a wrong year at that: within the day it can still be a premiere."""
    video = make_video(admin, title="Revyen", published=False)
    client = client_for(admin)
    publish_now(client, video, django_capture_on_commit_callbacks, released_on="2024")
    assert notified(admin2, categories.GAHKFLIX_NEW)
    Video.objects.filter(pk=video.pk).update(published_at=timezone.now() - timedelta(hours=20))
    video.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        moved = client.post(reverse("gahkflix:edit", args=[video.pk]), details(video, premiere_at=evening(2)))
    assert moved.status_code == 302
    video.refresh_from_db()
    assert video.is_upcoming and video.announced_at is None
    assert not notified(admin2, categories.GAHKFLIX_NEW)  # it is not out after all
    # At its premiere, everybody is told again.
    Video.objects.filter(pk=video.pk).update(premiere_at=timezone.now() - timedelta(seconds=30))
    with django_capture_on_commit_callbacks(execute=True):
        assert services.announce_released() == 1
    [announced] = notified(admin2, categories.GAHKFLIX_NEW)
    assert announced.title == "Premiere på GAHKFlix: Revyen"
    video.refresh_from_db()
    assert video.release == dating.PartialDate(timezone.localdate(evening(2)), DatePrecision.DAY)


def test_a_published_video_cannot_be_given_a_premiere_already_past_after_it_came_out(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    """It would seem to have come out then: its time windows would open again, and it would be first
    under the newest, as often as anybody liked."""
    video = make_video(admin, title="Revyen", days_old=25)
    Video.objects.filter(pk=video.pk).update(published_at=timezone.now() - timedelta(days=25))
    video.refresh_from_db()
    newest = make_video(admin, title="Nyeste", days_old=1)
    client = client_for(admin)
    edit = reverse("gahkflix:edit", args=[video.pk])
    response = client.post(edit, details(video, premiere_at=timezone.now() - timedelta(minutes=5)))
    assert response.status_code == 200 and "skal ligge i fremtiden" in response.content.decode()
    video.refresh_from_db()
    assert video.premiere_at is None and not video.can_be_taken_back
    assert Video.objects.released().order_by(*services.newest_first()).first() == newest

    # Before its publishing it only records when the film was first shown, and changes nothing else.
    shown = evening(-40)
    assert client.post(edit, details(video, premiere_at=shown)).status_code == 302
    video.refresh_from_db()
    assert video.premiere_at == shown and not video.comes_out_at_premiere
    assert not video.can_be_taken_back and not video.windows_from_premiere
    # Saved again with the moment it already has, it is kept.
    assert client.post(edit, details(video, title="Revyen 2026")).status_code == 302

    # An upcoming premiere moved to a moment already past is refused alike: taken away, it is out now.
    later = make_video(admin, title="Julerevyen", premiere_at=evening(3))
    Video.objects.filter(pk=later.pk).update(published_at=timezone.now() - timedelta(hours=2))
    later.refresh_from_db()
    response = client.post(
        reverse("gahkflix:edit", args=[later.pk]),
        details(later, premiere_at=timezone.now() - timedelta(minutes=1)),
    )
    assert response.status_code == 200 and "Fjern fluebenet ved Premiere" in response.content.decode()


def test_an_upcoming_premiere_can_be_made_a_draft_again_at_any_time(admin: Resident) -> None:
    video = make_video(admin, days_old=10, premiere_at=evening(3))
    assert video.is_upcoming and video.can_be_taken_back
    assert client_for(admin).post(reverse("gahkflix:unpublish", args=[video.pk])).status_code == 302
    video.refresh_from_db()
    assert video.is_draft and video.premiere_at == evening(3)  # still to premiere, once published


def test_uploaders_are_warned_daily_about_unpublished_premieres(
    admin: Resident, admin2: Resident, member: Resident
) -> None:
    soon = make_video(
        admin, title="Julerevyen", published=False, premiere_at=timezone.now() + timedelta(hours=5)
    )
    make_video(admin, title="Nytårsrevyen", published=False, premiere_at=evening(30))
    make_video(admin2, title="Sommerrevyen", published=False, premiere_at=evening(10))
    make_video(
        member, title="Gammel premiere", published=False, premiere_at=evening(-3)
    )  # past: no premiere to miss
    make_video(member, title="Udgivet", premiere_at=evening(3))  # published: nothing to warn about
    make_video(member, title="Uden premiere", published=False)
    assert tasks.warn_unpublished_premieres() == 2
    [both] = notified(admin, categories.GAHKFLIX_UPLOADS)
    assert both.title == "2 videoer med premiere er ikke udgivet"
    assert soon.premiere_label in both.body and "Julerevyen" in both.body
    assert both.importance == Importance.HOEJ  # the first is within a day
    assert both.url == reverse("gahkflix:mine")
    [one] = notified(admin2, categories.GAHKFLIX_UPLOADS)
    assert one.title == "Sommerrevyen er ikke udgivet" and one.importance != Importance.HOEJ
    assert not notified(member, categories.GAHKFLIX_UPLOADS)
    assert one.expires_at <= timezone.now() + timedelta(days=1)


def test_a_premiere_is_open_as_a_draft_until_it_comes_and_its_windows_run_from_it(admin: Resident) -> None:
    """Uploaded 40 days ago for a premiere still to come: nobody has seen it, so a new version, binning
    and free edits are open; once it is out, the 7 and 30 days run from the premiere."""
    video = make_video(admin, days_old=40, premiere_at=evening(5))
    client = client_for(admin)

    def can_send_a_new_version() -> bool:
        begin = client.post(
            reverse("gahkflix:upload_begin"),
            {
                "name": "ny.mp4",
                "size": 10,
                "type": "video/mp4",
                "fingerprint": secrets.token_hex(32),
                "video": video.pk,
            },
            content_type="application/json",
        )
        return begin.status_code == 200

    assert video.is_upcoming and video.windows_from_premiere
    assert not access.edit_needs_approval(video) and can_send_a_new_version()
    assert "Ny version af filen" in client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()

    Video.objects.filter(pk=video.pk).update(premiere_at=timezone.now() - timedelta(days=8))
    video.refresh_from_db()
    assert not access.edit_needs_approval(video)  # 8 days after the premiere: still within 30
    assert not can_send_a_new_version()
    edit = client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    assert "de første 7 dage efter premieren" in edit and "Premieren var for over 7 dage siden" in edit

    Video.objects.filter(pk=video.pk).update(premiere_at=timezone.now() - timedelta(days=31))
    video.refresh_from_db()
    assert access.edit_needs_approval(video)
    assert (
        "Videoen havde premiere for mere end 30 dage siden"
        in client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    )

    # A premiere before the upload (an old film's) changes nothing: the windows run from the upload.
    old = make_video(admin, days_old=40, premiere_at=timezone.now() - timedelta(days=4000))
    assert not old.windows_from_premiere and access.edit_needs_approval(old)


def test_an_upcoming_premiere_may_be_binned_directly(admin: Resident) -> None:
    video = make_video(admin, days_old=40, premiere_at=evening(5))
    client_for(admin).post(reverse("gahkflix:delete", args=[video.pk]))
    video.refresh_from_db()
    assert video.is_binned


def test_the_blur_levels() -> None:
    sharp = stripes()
    assert encoding.premiere_jpeg(sharp, PremiereBlur.NONE) == sharp
    levels = [contrast(encoding.premiere_jpeg(sharp, level)) for level in ("light", "medium", "heavy")]
    assert contrast(sharp) > levels[0] > levels[1] > levels[2]


# --- History ------------------------------------------------------------------------------------


def test_the_history_says_who_did_what_and_when(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, mp4_bytes())
    video = Video.objects.get()
    client.post(
        reverse("gahkflix:edit", args=[video.pk]),
        details(video, title="Revyen", released_on="2015", tags=["revy"]),
    )
    frame = video.frames.first()
    assert frame is not None
    for kind in ("thumbnail", "banner"):
        client.post(reverse("gahkflix:choose_picture", args=[video.pk]), {"kind": kind, "frame": frame.pk})
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("gahkflix:publish", args=[video.pk]))
    services.bin_video(video, admin2)
    client_for(admin2).post(reverse("gahkflix:restore", args=[video.pk]))

    assert list(video.events.order_by("created_at", "pk").values_list("kind", "actor")) == [
        (VideoEvent.Kind.UPLOADED, admin.pk),
        (VideoEvent.Kind.PROCESSED, None),
        (VideoEvent.Kind.EDITED, admin.pk),
        (VideoEvent.Kind.EDITED, admin.pk),
        (VideoEvent.Kind.EDITED, admin.pk),
        (VideoEvent.Kind.PUBLISHED, admin.pk),
        (VideoEvent.Kind.BINNED, admin2.pk),
        (VideoEvent.Kind.RESTORED, admin2.pk),
    ]
    # The worker only guessed a date from the file; the uploader filled it in.
    assert "released_on" not in video.events.get(kind=VideoEvent.Kind.PROCESSED).changes
    details_edit = video.events.filter(kind=VideoEvent.Kind.EDITED).order_by("pk").first()
    assert details_edit is not None
    assert details_edit.changes == {
        "title": {"before": "revy", "after": "Revyen"},
        "released_on": {"before": None, "after": "2015"},
        "tags": {"before": [], "after": ["revy"]},
    }
    page = client.get(reverse("gahkflix:history", args=[video.pk])).content.decode()
    assert f"<b>{admin.full_name}</b> uploadede videoen: revy.mp4" in page
    assert "2015" in page
    assert f"<b>{admin2.full_name}</b> lagde videoen i papirkurven" in page
    assert "før GAHKFlix begyndte at gemme historik" not in page


def test_an_approved_proposal_is_in_the_history_as_the_proposers(
    admin: Resident, admin2: Resident, member: Resident
) -> None:
    video = make_video(member, days_old=40)
    change = services.propose(video, {"title": "Ny titel"}, member)
    services.vote(change, admin, approve=True)
    edit = video.events.get(kind=VideoEvent.Kind.EDITED)
    assert (edit.actor, edit.request, edit.changes) == (
        member,
        change,
        {"title": {"before": "Revy 2026", "after": "Ny titel"}},
    )
    page = client_for(member).get(reverse("gahkflix:history", args=[video.pk])).content.decode()
    assert "som en anden administrator godkendte" in page
    assert "før GAHKFlix begyndte at gemme historik" in page  # made by make_video, not uploaded


def test_only_the_uploader_and_administrators_see_the_history(
    open_gate: None, plain: Resident, admin: Resident, make_resident: Callable[..., Resident]
) -> None:
    video = make_video(plain)
    url = reverse("gahkflix:history", args=[video.pk])
    assert client_for(plain).get(url).status_code == 200
    assert client_for(admin).get(url).status_code == 200
    assert client_for(make_resident(email="anden@gahk.dk")).get(url).status_code == 404


def test_an_earlier_picture_is_kept_and_can_be_brought_back(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin, published=False)
    first = video.thumbnail.name
    client = client_for(admin)
    choose = reverse("gahkflix:choose_picture", args=[video.pk])
    own = SimpleUploadedFile("mig.jpg", jpeg_bytes(size=(800, 450)), "image/jpeg")
    with django_capture_on_commit_callbacks(execute=True):
        client.post(choose, {"kind": "thumbnail", "picture": own})
    video.refresh_from_db()
    second = video.thumbnail.name
    storage = get_video_storage()
    # Kept, not deleted: the history names it, so the sweep leaves it be.
    assert second != first and storage.exists(first) and first in services.referenced_keys()
    [earlier] = services.past_pictures(video, "thumbnail")
    assert earlier.key == first
    assert earlier.ref in client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    shown = client.get(
        reverse("gahkflix:history_picture", args=[video.pk, earlier.event.pk, "thumbnail", earlier.side])
    )
    assert shown.status_code == 200

    with django_capture_on_commit_callbacks(execute=True):
        assert client.post(choose, {"kind": "thumbnail", "previous": earlier.ref}).status_code == 302
    video.refresh_from_db()
    # A copy under a key of its own, the same picture in it.
    assert video.thumbnail.name not in (first, second)
    with video.thumbnail.open("rb") as now, storage.open(first, "rb") as before:
        assert now.read() == before.read()
    # The copy stands for the picture it was brought back from, which is not offered again.
    assert [picture.key for picture in services.past_pictures(video, "thumbnail")] == [second]
    history = client.get(reverse("gahkflix:history", args=[video.pk])).content.decode()
    offered = re.findall(r'name="previous" value="([^"]+)"', history)
    assert offered and {services.past_picture(video, "thumbnail", ref).key for ref in offered} == {second}
    client.post(choose, {"kind": "thumbnail", "previous": "999-before"})
    video.refresh_from_db()
    assert storage.exists(video.thumbnail.name)

    keys = [first, second, video.thumbnail.name]
    with django_capture_on_commit_callbacks(execute=True):
        services.delete_permanently(video)
    assert not any(storage.exists(key) for key in keys)


def test_bringing_an_old_picture_back_after_30_days_is_a_proposal(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin, days_old=40)
    first = video.thumbnail.name
    replacement = services.store_picture(video, "thumbnail", jpeg_bytes(size=(640, 360)))
    services.set_picture(video, "thumbnail", replacement, None, admin, needs_approval=False)
    [earlier] = services.past_pictures(video, "thumbnail")
    client_for(admin).post(
        reverse("gahkflix:choose_picture", args=[video.pk]), {"kind": "thumbnail", "previous": earlier.ref}
    )
    change = ChangeRequest.objects.get()
    proposed = change.changes["thumbnail"]
    assert proposed["from"] == first and proposed["key"] not in (first, replacement)
    with django_capture_on_commit_callbacks(execute=True):
        services.vote(change, admin2, approve=False)
    storage = get_video_storage()
    assert storage.exists(first) and not storage.exists(proposed["key"])


# --- Deleting -----------------------------------------------------------------------------------


def test_the_uploader_bins_a_video_within_seven_days(
    open_gate: None, plain: Resident, admin: Resident
) -> None:
    video = make_video(plain, days_old=3)
    assert client_for(plain).post(reverse("gahkflix:delete", args=[video.pk])).status_code == 302
    video.refresh_from_db()
    assert video.is_binned and video.deleted_by == plain
    assert client_for(plain).get(reverse("gahkflix:detail", args=[video.pk])).status_code == 404
    client_for(admin).post(reverse("gahkflix:restore", args=[video.pk]))
    video.refresh_from_db()
    assert not video.is_binned


def test_after_seven_days_only_administrators_may_ask(open_gate: None, plain: Resident) -> None:
    video = make_video(plain, days_old=8)
    assert client_for(plain).post(reverse("gahkflix:delete", args=[video.pk])).status_code == 403
    assert client_for(plain).get(reverse("gahkflix:request_deletion", args=[video.pk])).status_code == 403


def test_deleting_an_old_video_takes_two_other_administrators(
    admin: Resident,
    admin2: Resident,
    admin3: Resident,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    video = make_video(admin2, days_old=60)
    assert client_for(admin).post(reverse("gahkflix:delete", args=[video.pk])).status_code == 403
    with django_capture_on_commit_callbacks(execute=True):
        client_for(admin).post(reverse("gahkflix:request_deletion", args=[video.pk]), {"reason": "Krænkende"})
    change = ChangeRequest.objects.get(kind=ChangeRequest.Kind.DELETE)
    assert notified(admin2, categories.GAHKFLIX_APPROVALS) and notified(admin3, categories.GAHKFLIX_APPROVALS)

    client_for(admin2).post(reverse("gahkflix:request_vote", args=[change.pk]), {"decision": "approve"})
    video.refresh_from_db()
    assert not video.is_binned  # one of two
    with django_capture_on_commit_callbacks(execute=True):
        client_for(admin3).post(reverse("gahkflix:request_vote", args=[change.pk]), {"decision": "approve"})
    video.refresh_from_db()
    change.refresh_from_db()
    assert video.is_binned and video.deleted_by == admin
    assert change.state == ChangeRequest.State.APPROVED
    assert notified(admin, categories.GAHKFLIX_UPLOADS)


def test_one_rejection_closes_a_deletion_request(admin: Resident, admin2: Resident) -> None:
    video = make_video(admin2, days_old=60)
    change = services.request_deletion(video, admin, "Dublet")
    services.vote(change, admin2, approve=False)
    change.refresh_from_db()
    video.refresh_from_db()
    assert change.state == ChangeRequest.State.REJECTED and not video.is_binned


def test_a_draft_is_deleted_outright(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin, published=False, days_old=20)
    keys = [video.thumbnail.name, video.file.original.name]  # type: ignore[union-attr]
    with django_capture_on_commit_callbacks(execute=True):
        client_for(admin).post(reverse("gahkflix:delete", args=[video.pk]))
    assert not Video.objects.exists()
    assert not any(get_video_storage().exists(key) for key in keys)


def test_the_nightly_sweep(
    admin: Resident, admin2: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    binned = make_video(admin, title="Gammel")
    services.bin_video(binned, admin)
    Video.objects.filter(pk=binned.pk).update(deleted_at=timezone.now() - timedelta(days=31))
    recently_binned = make_video(admin, title="Ny")
    services.bin_video(recently_binned, admin)
    abandoned = make_video(admin, title="Glemt kladde", published=False, days_old=91)
    fresh_draft = make_video(admin, title="Kladde", published=False, days_old=40)
    old = make_video(admin2, days_old=90)
    change = services.request_deletion(old, admin, "Dårlig lyd")
    ChangeRequest.objects.filter(pk=change.pk).update(created_at=timezone.now() - timedelta(days=31))
    with django_capture_on_commit_callbacks(execute=True):
        tasks.housekeeping()
    assert set(Video.objects.values_list("title", flat=True)) == {"Ny", "Kladde", old.title}
    assert not Video.objects.filter(pk__in=[binned.pk, abandoned.pk]).exists()
    assert Video.objects.filter(pk=fresh_draft.pk).exists()
    change.refresh_from_db()
    assert change.state == ChangeRequest.State.EXPIRED
    assert notified(admin, categories.GAHKFLIX_UPLOADS)


def test_a_draft_is_deleted_90_calendar_days_after_its_upload(admin: Resident) -> None:
    video = make_video(admin, published=False)
    today = timezone.localdate()
    uploaded = timezone.make_aware(datetime.combine(today - timedelta(days=89), time(23, 59)))
    Video.objects.filter(pk=video.pk).update(created_at=uploaded)
    video.refresh_from_db()
    assert video.draft_deleted_on == today + timedelta(days=1)
    assert not services.expired_drafts(today).exists()
    assert services.expired_drafts(today + timedelta(days=1)).get() == video
    Video.objects.filter(pk=video.pk).update(created_at=uploaded - timedelta(days=1))  # 90 days ago
    assert services.purge() == (0, 1)


def test_weekly_reminders_about_unpublished_drafts(
    admin: Resident, admin2: Resident, member: Resident, open_gate: None, plain: Resident
) -> None:
    make_video(plain, title="Første", published=False, days_old=20)
    make_video(plain, title="Anden", published=False, days_old=10)
    make_video(member, title="Eneste", published=False, days_old=8)
    make_video(admin, title="Ny kladde", published=False, days_old=3)  # too fresh to nag about
    make_video(admin, title="Udgivet", days_old=30)

    assert services.send_weekly_draft_reminders() == 3

    [own] = notified(plain, categories.GAHKFLIX_UPLOADS)
    assert own.title == "Du har 2 videoer, der ikke er udgivet"
    assert "Første" in own.body and own.url == reverse("gahkflix:mine")
    [single] = notified(member, categories.GAHKFLIX_UPLOADS)
    assert single.title == "Eneste er ikke udgivet endnu"
    assert not notified(admin, categories.GAHKFLIX_UPLOADS)
    for administrator in (admin, admin2, member):
        [overview] = notified(administrator, categories.GAHKFLIX_DRAFTS)
        assert overview.title == "3 videoer på GAHKFlix er ikke udgivet"
        assert overview.url == reverse("gahkflix:drafts")
    assert not notified(plain, categories.GAHKFLIX_DRAFTS)


def test_a_last_warning_the_day_before_a_draft_is_deleted(
    admin: Resident, admin2: Resident, member: Resident
) -> None:
    expiring = make_video(member, title="Sidste chance", published=False, days_old=89)
    make_video(member, title="Masser af tid", published=False, days_old=60)

    assert services.warn_expiring_drafts() == 1
    assert services.warn_expiring_drafts() == 0  # once, however often the job runs

    [mine] = notified(member, categories.GAHKFLIX_UPLOADS)
    assert mine.title == "Sidste chance slettes i nat"
    assert mine.url == reverse("gahkflix:edit", args=[expiring.pk])
    for administrator in (admin, admin2):
        [warning] = notified(administrator, categories.GAHKFLIX_DRAFTS)
        assert warning.title == "Kladden Sidste chance slettes i nat"
    assert not notified(member, categories.GAHKFLIX_DRAFTS)  # the uploader is told once, as uploader


def test_the_drafts_page_is_for_administrators(admin: Resident, open_gate: None, plain: Resident) -> None:
    make_video(plain, title="Halvfærdig", published=False, days_old=12)
    page = client_for(admin).get(reverse("gahkflix:drafts"))
    assert page.status_code == 200 and "Halvfærdig" in page.content.decode()
    assert client_for(plain).get(reverse("gahkflix:drafts")).status_code == 403


# --- Files nothing refers to --------------------------------------------------------------------


def _store_aged(key: str, days: float) -> str:
    storage = get_video_storage()
    name = storage.save(key, ContentFile(b"x"))
    moment = (timezone.now() - timedelta(days=days)).timestamp()
    os.utime(storage.path(name), (moment, moment))
    return name


def test_files_nothing_refers_to_are_swept_after_two_days(admin: Resident, admin2: Resident) -> None:
    video = make_video(admin, days_old=40)
    abandoned = _store_aged("gahkflix/0b7d/0c1e/original/aflyst.mp4", days=3)
    in_flight = _store_aged("gahkflix/0b7d/0c1f/original/undervejs.mp4", days=1)
    frame = VideoFrame(video=video, at_seconds=1.0)
    frame.image.save("frame.jpg", ContentFile(jpeg_bytes()), save=False)
    frame.save()
    proposed = services.store_picture(video, "banner", jpeg_bytes())
    services.propose(video, {"banner": {"key": proposed, "frame": None}}, admin2)
    keep = [video.thumbnail.name, video.banner.name, video.file.original.name, frame.image.name, proposed]  # type: ignore[union-attr]
    storage = get_video_storage()
    for name in keep:
        os.utime(storage.path(name), (0, 0))  # old, but referenced

    result = services.sweep_orphans()

    assert result.deleted == [abandoned]
    assert not storage.exists(abandoned)
    assert storage.exists(in_flight)
    assert all(storage.exists(name) for name in keep)


def test_the_sweep_refuses_when_the_database_does_not_match_the_bucket(admin: Resident) -> None:
    make_video(admin)
    stray = [_store_aged(f"gahkflix/{index:04x}/original/fremmed.mp4", days=10) for index in range(25)]
    result = services.sweep_orphans()
    assert result.refused and result.deleted == []
    assert all(get_video_storage().exists(name) for name in stray)


def test_a_refused_picture_proposal_does_not_leave_its_file_behind(admin: Resident, admin2: Resident) -> None:
    video = make_video(admin, days_old=40)
    services.propose(video, {"title": "Andet navn"}, admin2)
    key = services.store_picture(video, "thumbnail", jpeg_bytes())
    with pytest.raises(ValidationError):
        services.set_picture(video, "thumbnail", key, None, admin, needs_approval=True)
    assert not get_video_storage().exists(key)


# --- Watching -----------------------------------------------------------------------------------


def test_views_count_once_per_ten_minutes(admin: Resident) -> None:
    video = make_video(admin)
    now = timezone.now()
    assert services.record_view(video, admin, now)
    assert not services.record_view(video, admin, now + timedelta(minutes=5))
    assert services.record_view(video, admin, now + timedelta(minutes=16))
    assert services.view_counts([video])[video.pk] == (2, 1)
    stats = services.view_stats(video)
    assert stats.views == 2 and stats.viewers == 1 and stats.peak >= 1


def test_a_draft_is_not_counted(admin: Resident) -> None:
    video = make_video(admin, published=False)
    response = client_for(admin).post(reverse("gahkflix:record_view", args=[video.pk]))
    assert response.json() == {"counted": False}


def test_trending_ranks_by_unique_viewers_this_week(
    admin: Resident, admin2: Resident, member: Resident
) -> None:
    popular = make_video(admin, title="Populær")
    quiet = make_video(admin, title="Stille")
    for resident in (admin, admin2, member):
        services.record_view(popular, resident)
    services.record_view(quiet, admin)
    old = make_video(admin, title="Sidste år")
    for resident in (admin, admin2, member):
        services.record_view(old, resident, timezone.now() - timedelta(days=8))
    assert [video.title for video in services.trending()] == ["Populær", "Stille"]


def test_resume_where_you_stopped(admin: Resident) -> None:
    video = make_video(admin, duration=600)
    client = client_for(admin)
    client.post(
        reverse("gahkflix:position", args=[video.pk]), {"position": 120.5}, content_type="application/json"
    )
    assert services.resume_position(video, admin) == 120.5
    assert services.continue_watching(admin) == [video]
    page = client.get(reverse("gahkflix:play", args=[video.pk]))
    assert page.context["player"]["startAt"] == 120.5
    client.post(
        reverse("gahkflix:position", args=[video.pk]), {"position": 598}, content_type="application/json"
    )
    assert services.resume_position(video, admin) == 0
    assert services.continue_watching(admin) == []
    bad = client.post(
        reverse("gahkflix:position", args=[video.pk]), {"position": "nan"}, content_type="application/json"
    )
    assert bad.status_code == 400


def test_a_viewing_from_opening_the_player_to_the_end(admin: Resident) -> None:
    video = make_video(admin, duration=600)
    client = client_for(admin)

    def report(name: str, data: dict[str, Any]) -> Any:  # noqa: ANN401 — the response
        return client.post(
            reverse(f"gahkflix:{name}", args=[video.pk]), data, content_type="application/json"
        )

    viewing = client.get(reverse("gahkflix:play", args=[video.pk]), {"format": "json"}).json()["viewing"]
    assert ViewEvent.objects.get(pk=viewing).viewed_at is None  # opened, not a view yet
    assert report("record_view", {"viewing": viewing}).json() == {"counted": True}
    assert report("record_view", {"viewing": viewing}).json() == {"counted": False}  # one view, once
    report("position", {"position": 120, "viewing": viewing, "watched": 115})
    report("position", {"position": 598, "viewing": viewing, "watched": 300})
    row = ViewEvent.objects.get(pk=viewing)
    assert (row.watched, row.finished) == (415, True)

    # Watched to the end, so opened again it is a new viewing — not a new view within 10 minutes.
    again = client.get(reverse("gahkflix:play", args=[video.pk]), {"format": "json"}).json()["viewing"]
    assert again != viewing
    assert report("record_view", {"viewing": again}).json() == {"counted": False}
    report("position", {"position": 30, "viewing": again, "watched": 30})

    stats = services.view_stats(video)
    assert (stats.opened, stats.views, stats.measured, stats.finished) == (2, 1, 1, 1)
    assert (stats.average_watched, stats.average_share, stats.finished_share) == (415, 69, 100)
    page = client.get(reverse("gahkflix:detail", args=[video.pk])).content.decode()
    assert "Åbnet i afspilleren" in page and "Gennemsnitlig set tid" in page and "69 % af videoen" in page


def test_opening_the_player_again_soon_goes_on_with_the_same_viewing(admin: Resident) -> None:
    video = make_video(admin, duration=600)
    now = timezone.now()
    first = services.open_viewing(video, admin, now)
    services.save_position(video, admin, 100, now + timedelta(minutes=2), viewing=first, watched=100)
    assert services.open_viewing(video, admin, now + timedelta(minutes=11)) == first
    assert services.open_viewing(video, admin, now + timedelta(minutes=30)) != first


def test_the_player_reports_only_on_its_own_viewing(admin: Resident, admin2: Resident) -> None:
    video = make_video(admin, duration=600)
    someone_elses = services.open_viewing(video, admin2)
    own = services.open_viewing(video, admin)
    client = client_for(admin)
    url = reverse("gahkflix:position", args=[video.pk])
    client.post(
        url, {"position": 10, "viewing": someone_elses.pk, "watched": 50}, content_type="application/json"
    )
    client.post(url, {"position": 10, "viewing": own.pk, "watched": 99999}, content_type="application/json")
    someone_elses.refresh_from_db()
    own.refresh_from_db()
    assert (someone_elses.watched, own.watched) == (0, 600)  # and no report adds more than the film
    bad = client.post(url, {"position": 10, "watched": -5}, content_type="application/json")
    assert bad.status_code == 400
    # A draft's uploader trying it out is not a viewing.
    draft = make_video(admin, published=False)
    assert client.get(reverse("gahkflix:play", args=[draft.pk]), {"format": "json"}).json()["viewing"] is None


def test_views_from_before_their_time_was_measured(admin: Resident) -> None:
    video = make_video(admin, duration=600)
    services.record_view(video, admin)  # as every view before the player reported its viewings
    viewing = services.open_viewing(video, admin, timezone.now() + timedelta(hours=1))
    stats = services.view_stats(video)
    assert (stats.opened, stats.views, stats.measured, stats.average_watched) == (2, 1, 0, None)
    assert stats.finished_share is None and stats.average_share is None
    assert viewing.viewed_at is None


# --- Browsing -----------------------------------------------------------------------------------


def test_search_finds_titles_tags_credits_and_series(admin: Resident, plain: Resident) -> None:
    series = Series.objects.create(title="Kollegiekanalen", created_by=admin)
    video = make_video(admin, title="Sommerfest", series=series, episode=1)
    services.apply_changes(
        video,
        {
            "tags": ["fest"],
            "cast": [
                {"resident": None, "name": "Gitte Gæst", "role": "Vært"},
                {"resident": plain.pk, "name": "", "role": ""},
            ],
        },
        admin,
    )
    make_video(admin, title="Noget helt andet")
    for query in ("sommer", "fest", "gitte", "kollegiekanalen", "hansen", "vært"):
        assert list(services.search(query)) == [video], query
    assert not services.search("sommerfest julefrokost").exists()
    response = client_for(admin).get(reverse("gahkflix:search"), {"q": "gitte", "partial": "1"})
    assert "Sommerfest" in response.content.decode()


def test_cast_pages_and_the_profile_strip(
    admin: Resident, plain: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = make_video(admin, title="Revy")
    CastMember.objects.create(video=video, resident=plain, name=plain.full_name, role="Hamlet")
    CastMember.objects.create(video=video, name="Ole Udefra")
    client = client_for(admin)
    assert "Revy" in client.get(reverse("gahkflix:cast", args=[plain.pk])).content.decode()
    assert "Revy" in client.get(reverse("gahkflix:cast_name"), {"navn": "ole udefra"}).content.decode()
    assert client.get(reverse("gahkflix:cast_name"), {"navn": "ingen"}).status_code == 404
    assert "Medvirker i" in client.get(reverse("resident_profile", args=[plain.pk])).content.decode()
    assert (
        "Medvirker i" in client_for(plain).get(reverse("resident_profile", args=[plain.pk])).content.decode()
    )
    # Behind the gate the strip is not drawn for a reader who cannot open GAHKFlix.
    monkeypatch.setattr(access, "ACCESS_ROLES", (Role.ADMINISTRATOR, Role.FOTO))
    assert (
        "Medvirker i"
        not in client_for(plain).get(reverse("resident_profile", args=[plain.pk])).content.decode()
    )


def test_series_episodes_and_next_episode(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    second = make_video(admin, title="To", series=series, season=1, episode=2)
    first = make_video(admin, title="En", series=series, season=1, episode=1)
    later = make_video(admin, title="Tre", series=series, season=2, episode=1)
    make_video(admin, title="Kladde", series=series, season=2, episode=2, published=False)
    assert [(season, [v.title for v in videos]) for season, videos in services.episodes(series)] == [
        (1, ["En", "To"]),
        (2, ["Tre"]),
    ]
    assert services.next_episode(first) == second
    assert services.next_episode(second) == later
    assert services.next_episode(later) is None
    assert services.series_cover(series) == first


def test_up_next_is_the_next_episode_else_a_film_not_yet_watched(admin: Resident, admin2: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    first = make_video(admin, title="En", series=series, season=1, episode=1, days_old=9)
    second = make_video(admin, title="To", series=series, season=1, episode=2, days_old=9)
    revy = make_video(admin, title="Revy", days_old=5)
    revy2 = make_video(admin, title="Revy 2", days_old=4)
    sketch = make_video(
        admin, title="Sketch", series=Series.objects.create(title="Sketches", created_by=admin)
    )
    old = make_video(admin, title="Gammel", days_old=20)
    jul = make_video(admin, title="Jul")
    for video in (second, revy, revy2, sketch):
        services.apply_changes(video, {"tags": ["revy"]}, admin)

    assert services.up_next(first, admin) == second
    assert services.up_next(second, admin) in (revy, revy2)  # similar, outside the series
    assert services.up_next(revy, admin) == revy2  # the other series' episode is passed over
    services.save_position(revy2, admin, 600.0)
    assert services.up_next(revy, admin) == jul  # nothing similar left, nothing trending: the newest
    services.record_view(old, admin2)
    assert services.up_next(revy, admin) == old  # trending before newest
    assert services.up_next(revy, admin2) == revy2  # someone else's watching doesn't count
    now = timezone.now()
    for hours, video in [(3, revy2), (2, revy), (1, old), (0, jul)]:
        services.save_position(video, admin, 600.0, now=now - timedelta(hours=hours))
    # All seen: the film watched longest ago, never the one just played.
    assert services.up_next(revy, admin) == revy2
    assert services.up_next(revy2, admin) == revy
    assert services.up_next(second, admin) == revy2


# --- Trailers and parts -------------------------------------------------------------------------
#
# Episode 0 is a trailer; an episode, a trailer too, can be in parts I–X ("1.II", "0.I").


@pytest.mark.parametrize(
    ("season", "episode", "part", "label"),
    [
        (2, 3, None, "S2:A3"),  # unsuffixed, as before
        (None, 3, None, "Afsnit 3"),
        (2, None, None, "Sæson 2"),
        (None, None, None, ""),
        (1, 0, None, "S1:Trailer"),
        (None, 0, None, "Trailer"),
        (1, 0, 1, "S1:Trailer 0.I"),
        (1, 0, 2, "S1:Trailer 0.II"),
        (None, 0, 2, "Trailer 0.II"),
        (1, 1, 1, "S1:A1.I"),
        (1, 1, 2, "S1:A1.II"),
        (None, 1, 4, "Afsnit 1.IV"),
        (3, 12, 9, "S3:A12.IX"),
        (3, 12, 10, "S3:A12.X"),
    ],
)
def test_episode_labels_with_trailers_and_parts(
    season: int | None, episode: int | None, part: int | None, label: str
) -> None:
    video = Video(title="Revy", season=season, episode=episode, part=part)
    assert video.episode_label == label
    assert video.is_trailer == (episode == 0)


def test_episode_zero_is_accepted_as_a_trailer(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    video = make_video(admin, title="Teaser", series=series, season=1, episode=1)
    response = client_for(admin).post(
        reverse("gahkflix:edit", args=[video.pk]), details(video, series=series.pk, season=1, episode=0)
    )
    assert response.status_code == 302, response.content.decode()
    video.refresh_from_db()
    assert (video.episode, video.part, video.episode_label) == (0, None, "S1:Trailer")
    # A trailer still needs a series, like any episode number.
    film = make_video(admin, title="Film")
    refused = client_for(admin).post(reverse("gahkflix:edit", args=[film.pk]), details(film, episode=0))
    assert refused.status_code == 200 and "Vælg en serie" in refused.content.decode()


@pytest.mark.parametrize(("part", "accepted"), [("0", False), ("1", True), ("10", True), ("11", False)])
def test_a_part_is_one_to_ten(admin: Resident, part: str, accepted: bool) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    video = make_video(admin, series=series, season=1, episode=1)
    response = client_for(admin).post(
        reverse("gahkflix:edit", args=[video.pk]), details(video, series=series.pk, part=part)
    )
    video.refresh_from_db()
    if accepted:
        assert response.status_code == 302
        assert video.part == int(part)
    else:
        assert response.status_code == 200
        assert video.part is None


def test_a_part_needs_an_episode_and_the_database_keeps_it_in_range(admin: Resident) -> None:
    from django.db import IntegrityError, transaction

    series = Series.objects.create(title="Gangen", created_by=admin)
    video = make_video(admin, series=series, season=1)
    response = client_for(admin).post(
        reverse("gahkflix:edit", args=[video.pk]), details(video, series=series.pk, part="2")
    )
    assert response.status_code == 200 and "Vælg et afsnit" in response.content.decode()
    for bad in ({"episode": 1, "part": 11}, {"episode": 1, "part": 0}, {"episode": None, "part": 1}):
        with pytest.raises(IntegrityError), transaction.atomic():
            Video.objects.filter(pk=video.pk).update(**bad)
    with pytest.raises(ValidationError):
        Video(title="Revy", uploaded_by=admin, episode=1, part=11).full_clean()


def test_the_edit_page_offers_parts_one_to_ten_in_roman_numerals(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    video = make_video(admin, series=series, season=1, episode=1, part=2)
    page = client_for(admin).get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    assert 'name="part"' in page
    assert '<option value="2" selected>II</option>' in page
    assert '<option value="10">X</option>' in page
    other = make_video(admin, title="Trailer", series=series, season=1, episode=0, part=1)
    response = client_for(admin).get(reverse("gahkflix:edit", args=[video.pk]))
    assert {"season": 1, "episode": 0, "part": 1, "title": "Trailer"} in response.context["episode_numbers"][
        str(series.pk)
    ]
    assert other.pk


def test_episode_numbers_are_unique_counting_the_part(admin: Resident) -> None:
    """Within a season, an episode number is used once without a part, or only in parts."""
    series = Series.objects.create(title="Gangen", created_by=admin)
    make_video(admin, title="Trailer en", series=series, season=1, episode=0, part=1)
    make_video(admin, title="Pilot", series=series, season=1, episode=1)
    make_video(admin, title="Finale del et", series=series, season=1, episode=2, part=1)
    video = make_video(admin, title="Ny", series=series)
    client = client_for(admin)
    url = reverse("gahkflix:edit", args=[video.pk])

    def refused(**numbers: Any) -> str:  # noqa: ANN401
        response = client.post(url, details(video, series=series.pk, season=1, **numbers))
        assert response.status_code == 200, numbers
        return response.content.decode()

    assert "Sæson 1, afsnit 0.I findes allerede" in refused(episode=0, part=1)
    assert "findes allerede" in refused(episode=0)  # a trailer without a part beside 0.I
    assert "findes allerede" in refused(episode=1, part=1)  # 1.I beside an unsuffixed 1
    assert "findes allerede" in refused(episode=2)  # an unsuffixed 2 beside 2.I
    assert "findes allerede" in refused(episode=2, part=1)

    assert client.post(url, details(video, series=series.pk, season=1, episode=0, part=2)).status_code == 302
    video.refresh_from_db()
    assert video.episode_label == "S1:Trailer 0.II"
    # The same numbers in another season are free.
    assert client.post(url, details(video, series=series.pk, season=2, episode=1, part=1)).status_code == 302


def test_trailers_and_parts_are_in_numeric_order_and_autoplay_follows_it(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    two = make_video(admin, title="2", series=series, season=1, episode=2)
    one_b = make_video(admin, title="1.II", series=series, season=1, episode=1, part=2)
    trailer_b = make_video(admin, title="0.II", series=series, season=1, episode=0, part=2)
    ten = make_video(admin, title="10", series=series, season=1, episode=10)
    one_a = make_video(admin, title="1.I", series=series, season=1, episode=1, part=1)
    trailer_a = make_video(admin, title="0.I", series=series, season=1, episode=0, part=1)
    s2_trailer = make_video(admin, title="S2 trailer", series=series, season=2, episode=0)
    s2_one = make_video(admin, title="S2 1", series=series, season=2, episode=1)
    assert [(season, [v.title for v in videos]) for season, videos in services.episodes(series)] == [
        (1, ["0.I", "0.II", "1.I", "1.II", "2", "10"]),
        (2, ["S2 trailer", "S2 1"]),
    ]
    chain = [trailer_a, trailer_b, one_a, one_b, two, ten, s2_trailer, s2_one]
    for video, following in pairwise(chain):
        assert services.next_episode(video) == following
        assert services.up_next(video, admin) == following
    config = client_for(admin).get(reverse("gahkflix:play", args=[one_a.pk]))
    assert config.status_code == 200


def test_series_and_video_pages_show_trailers_and_parts(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    trailer = make_video(admin, title="Første trailer", series=series, season=1, episode=0, part=1)
    make_video(admin, title="Anden trailer", series=series, season=1, episode=0, part=2)
    part = make_video(admin, title="Pilot, del to", series=series, season=1, episode=1, part=2)
    make_video(admin, title="Afsnit to", series=series, season=1, episode=2)
    client = client_for(admin)
    page = client.get(reverse("gahkflix:series", args=[series.pk])).content.decode()
    assert re.search(r'class="flix-episode-no[^"]*">0\.<wbr>I<', page)
    assert re.search(r'class="flix-episode-no[^"]*">0\.<wbr>II<', page)
    assert re.search(r'class="flix-episode-no[^"]*">1\.<wbr>II<', page)
    assert re.search(r'class="flix-episode-no[^"]*">2<', page)
    assert ">Trailer<" in page
    assert "S1:Trailer 0.I" in client.get(reverse("gahkflix:detail", args=[trailer.pk])).content.decode()
    assert "S1:A1.II" in client.get(reverse("gahkflix:detail", args=[part.pk])).content.decode()


def test_the_part_select_is_hidden_until_it_is_needed(admin: Resident) -> None:
    """Most episodes are in one piece: "Del" starts hidden, unless the video already has a part (the
    page's script also shows it once the episode number is taken in the season)."""
    series = Series.objects.create(title="Gangen", created_by=admin)
    whole = make_video(admin, title="Pilot", series=series, season=1, episode=1)
    in_parts = make_video(admin, title="Finale, del 2", series=series, season=1, episode=2, part=2)
    client = client_for(admin)
    page = client.get(reverse("gahkflix:edit", args=[whole.pk])).content.decode()
    assert re.search(r"<div data-flix-part hidden>", page)
    assert re.search(r"<span data-flix-part-help hidden>", page)
    assert "data-flix-part-reveal" in page  # the way to split an episode in one piece up
    page = client.get(reverse("gahkflix:edit", args=[in_parts.pk])).content.decode()
    assert re.search(r"<div data-flix-part>", page)
    assert re.search(r"<span data-flix-part-help>", page)


def test_a_late_change_of_part_is_proposed_and_applied_with_it(
    admin: Resident, admin2: Resident, member: Resident
) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    video = make_video(member, title="Pilot", series=series, season=1, episode=1, days_old=40)
    response = client_for(member).post(
        reverse("gahkflix:edit", args=[video.pk]), details(video, series=series.pk, episode=0, part=2)
    )
    assert response.status_code == 302
    video.refresh_from_db()
    assert (video.episode, video.part) == (1, None)
    change = ChangeRequest.objects.get()
    assert change.changes == {"episode": 0, "part": 2}
    page = client_for(admin).get(reverse("gahkflix:request", args=[change.pk])).content.decode()
    assert "Del" in page and ">II<" in page
    services.vote(change, admin, approve=True)
    video.refresh_from_db()
    assert (video.episode, video.part, video.episode_label) == (0, 2, "S1:Trailer 0.II")
    edit = video.events.get(kind=VideoEvent.Kind.EDITED)
    assert edit.changes["part"] == {"before": None, "after": 2}
    history = client_for(admin).get(reverse("gahkflix:history", args=[video.pk])).content.decode()
    assert ">II<" in history


def test_a_number_taken_while_a_proposal_waits_is_not_applied(
    admin: Resident, admin2: Resident, member: Resident
) -> None:
    """The form checks the number when the change is proposed; approving it later checks again, so
    it never makes 1 beside 1.I."""
    series = Series.objects.create(title="Gangen", created_by=admin)
    video = make_video(member, title="Pilot", series=series, season=1, episode=3, days_old=40)
    client_for(member).post(
        reverse("gahkflix:edit", args=[video.pk]),
        details(video, series=series.pk, episode=1, part=1, title="Pilot, del et"),
    )
    change = ChangeRequest.objects.get()
    make_video(admin, title="Hele piloten", series=series, season=1, episode=1)  # taken meanwhile
    services.vote(change, admin, approve=True)
    video.refresh_from_db()
    change.refresh_from_db()
    assert (video.title, video.episode, video.part) == ("Pilot, del et", 3, None)
    assert change.state == ChangeRequest.State.APPROVED
    assert "S1:A1.I findes allerede i Gangen (Hele piloten)" in change.note


def test_a_series_starts_with_its_first_episode_not_its_trailer(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    make_video(admin, title="Trailer", series=series, season=1, episode=0)
    first = make_video(admin, title="Pilot", series=series, season=1, episode=1)
    assert services.series_cover(series) == first
    page = client_for(admin).get(reverse("gahkflix:series", args=[series.pk])).content.decode()
    assert reverse("gahkflix:play", args=[first.pk]) in page.split("Afspil første afsnit")[0]
    only_trailer = Series.objects.create(title="Snart", created_by=admin)
    trailer = make_video(admin, title="Trailer", series=only_trailer, season=1, episode=0)
    assert services.series_cover(only_trailer) == trailer


def test_a_series_card_counts_episodes_not_trailers_or_parts(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    for episode, part in [(0, 1), (0, 2), (1, 1), (1, 2), (1, 3), (2, None)]:
        make_video(admin, title=f"{episode}.{part}", series=series, season=1, episode=episode, part=part)
    make_video(admin, title="Uden nummer", series=series)
    assert services.episode_counts([series]) == {series.pk: 3}
    page = client_for(admin).get(reverse("gahkflix:series_list")).content.decode()
    assert ">3 afsnit<" in page


def test_an_upcoming_trailer_is_marked_as_one(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    make_video(admin, title="Trailer", series=series, season=1, episode=0, premiere_at=evening(2))
    page = client_for(admin).get(reverse("gahkflix:series", args=[series.pk])).content.decode()
    assert ">Trailer · Premiere<" in page


def test_a_long_episode_number_may_break_after_its_dot(admin: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    make_video(admin, title="Lang", series=series, season=1, episode=999, part=8)
    page = client_for(admin).get(reverse("gahkflix:series", args=[series.pk])).content.decode()
    assert re.search(r'class="flix-episode-no has-part">999\.<wbr>VIII<', page)


@pytest.mark.django_db(transaction=True)
def test_the_part_migration_keeps_existing_episodes_unsuffixed(admin: Resident) -> None:
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    before, after = [("gahkflix", "0010_file_date_guess")], [("gahkflix", "0011_episode_part")]
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        old_series = old.get_model("gahkflix", "Series").objects.create(
            title="Gangen", created_by_id=admin.pk
        )
        old_video = old.get_model("gahkflix", "Video")
        pilot = old_video.objects.create(
            title="Pilot", uploaded_by_id=admin.pk, series=old_series, season=2, episode=3
        )
        film = old_video.objects.create(title="Film", uploaded_by_id=admin.pk)

        executor = MigrationExecutor(connection)
        executor.migrate(after)
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
    migrated = Video.objects.get(pk=pilot.pk)
    assert (migrated.season, migrated.episode, migrated.part, migrated.episode_label) == (2, 3, None, "S2:A3")
    assert Video.objects.get(pk=film.pk).part is None


def test_series_rules(open_gate: None, plain: Resident, make_resident: Callable[..., Resident]) -> None:
    client = client_for(plain)
    client.post(reverse("gahkflix:series_create"), {"title": "Sketches", "description": ""})
    series = Series.objects.get()
    assert series.created_by == plain
    other = make_resident(email="anden@gahk.dk")
    assert client_for(other).get(reverse("gahkflix:series_edit", args=[series.pk])).status_code == 403
    make_video(plain, series=series)
    client.post(reverse("gahkflix:series_delete", args=[series.pk]))
    assert Series.objects.exists()
    Series.objects.filter(pk=series.pk).update(created_at=timezone.now() - timedelta(days=31))
    client.post(reverse("gahkflix:series_edit", args=[series.pk]), {"title": "Sketchshow", "description": ""})
    series.refresh_from_db()
    assert series.title == "Sketches"
    assert ChangeRequest.objects.get().series == series


def test_pages_render(admin: Resident, admin2: Resident) -> None:
    series = Series.objects.create(title="Gangen", created_by=admin)
    video = make_video(admin, series=series, season=1, episode=1)
    services.apply_changes(video, {"tags": ["revy"]}, admin)
    services.record_view(video, admin2)
    draft = make_video(admin, title="Kladde", published=False)
    binned = make_video(admin, title="Slettet")
    services.bin_video(binned, admin)
    change = services.request_deletion(make_video(admin2, title="Gammel", days_old=50), admin, "Fordi")
    client = client_for(admin)
    for url in [
        reverse("gahkflix:home"),
        reverse("gahkflix:series_list"),
        reverse("gahkflix:series", args=[series.pk]),
        reverse("gahkflix:series_create"),
        reverse("gahkflix:series_edit", args=[series.pk]),
        reverse("gahkflix:timeline"),
        reverse("gahkflix:search") + "?q=revy",
        reverse("gahkflix:tag", args=["revy"]),
        reverse("gahkflix:mine"),
        reverse("gahkflix:upload"),
        reverse("gahkflix:detail", args=[video.pk]),
        reverse("gahkflix:play", args=[video.pk]),
        reverse("gahkflix:edit", args=[video.pk]),
        reverse("gahkflix:edit", args=[draft.pk]),
        reverse("gahkflix:approvals"),
        reverse("gahkflix:request", args=[change.pk]),
        reverse("gahkflix:bin"),
        reverse("gahkflix:status", args=[draft.pk]),
        reverse("gahkflix:residents_lookup") + "?q=bo",
        reverse("gahkflix:tags_lookup") + "?q=re",
    ]:
        assert client.get(url).status_code == 200, url
    assert (
        client_for(admin2)
        .get(reverse("gahkflix:request_deletion", args=[make_video(admin, days_old=9).pk]))
        .status_code
        == 200
    )


# --- The worker ---------------------------------------------------------------------------------


@pytest.fixture
def dispatched(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    sent: list[int] = []
    monkeypatch.setattr(tasks.process_video_file, "delay", sent.append)
    yield sent


def test_a_stalled_encode_is_sent_again_then_given_up(admin: Resident, dispatched: list[int]) -> None:
    video = make_video(admin, published=False)
    stalled = video.files.get()
    old = timezone.now() - timedelta(minutes=20)
    VideoFile.objects.filter(pk=stalled.pk).update(state=FileState.PROCESSING, heartbeat_at=old, attempts=1)
    tasks.recover_stalled()
    stalled.refresh_from_db()
    assert stalled.state == FileState.QUEUED and dispatched == [stalled.pk]

    VideoFile.objects.filter(pk=stalled.pk).update(state=FileState.PROCESSING, heartbeat_at=old, attempts=3)
    tasks.recover_stalled()
    stalled.refresh_from_db()
    assert stalled.state == FileState.FAILED


def test_a_claimed_file_is_not_processed_twice(admin: Resident) -> None:
    video = make_video(admin, published=False)
    VideoFile.objects.filter(video=video).update(state=FileState.PROCESSING)
    assert tasks.process_video_file(video.files.get().pk) is False


def test_a_job_sent_again_after_its_worker_died_is_a_failed_job(admin: Resident) -> None:
    """Celery sends a killed worker's job again; it finds the file claimed under its own id."""
    video_file = make_video(admin, published=False).files.get()
    VideoFile.objects.filter(pk=video_file.pk).update(
        state=FileState.PROCESSING, task_id="dead-run", attempts=1
    )
    with pytest.raises(tasks.WorkerLost, match="was lost"):
        tasks.process_video_file.apply(args=[video_file.pk], task_id="dead-run", throw=True)
    # Any other job finds the file busy, as before: nothing for it to do.
    assert tasks.process_video_file.apply(args=[video_file.pk], task_id="other", throw=True).get() is False
    video_file.refresh_from_db()
    # Left for recover_stalled, the dead run's attempt counted.
    assert (video_file.state, video_file.attempts) == (FileState.PROCESSING, 1)


def test_a_file_ffmpeg_refuses_is_a_failed_job(admin: Resident, monkeypatch: pytest.MonkeyPatch) -> None:
    upload(client_for(admin), mp4_bytes())  # committed; outside on_commit, its job is not sent
    video_file = VideoFile.objects.get()

    def refuse(*args: object, **kwargs: object) -> None:
        raise encoding.EncodeError("Invalid data found when processing input")

    monkeypatch.setattr(encoding, "encode", refuse)
    with pytest.raises(services.NotProcessed, match="could not be encoded: Invalid data"):
        tasks.process_video_file.apply(args=[video_file.pk], throw=True)
    video_file.refresh_from_db()
    assert video_file.state == FileState.FAILED
    assert len(notified(admin, categories.GAHKFLIX_UPLOADS)) == 1


def test_ffmpeg_stopped_by_a_signal_is_tried_again_not_blamed_on_the_file(
    admin: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload(client_for(admin), mp4_bytes())
    video_file = VideoFile.objects.get()

    def killed(*args: object, **kwargs: object) -> None:
        raise encoding.EncodeError.from_exit(-9, "")

    monkeypatch.setattr(encoding, "encode", killed)
    with pytest.raises(encoding.EncodeError, match="out-of-memory killer"):
        tasks.process_video_file.apply(args=[video_file.pk], throw=True)
    video_file.refresh_from_db()
    assert (video_file.state, video_file.attempts) == (FileState.QUEUED, 1)
    assert not notified(admin, categories.GAHKFLIX_UPLOADS)


def test_an_encode_past_its_time_limit_is_a_failed_job(
    admin: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload(client_for(admin), mp4_bytes())
    video_file = VideoFile.objects.get()

    def slow(*args: object, **kwargs: object) -> None:
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(services, "process_file", slow)
    with pytest.raises(services.NotProcessed, match="time limit"):
        tasks.process_video_file.apply(args=[video_file.pk], throw=True)
    video_file.refresh_from_db()
    assert video_file.state == FileState.FAILED


def test_the_sound_is_the_track_with_most_channels_not_a_broken_first_one(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    """An old camera's MPEG: an AC3 track ffmpeg makes out as "0 channels" before its real sound.
    Taking the first track failed the whole encode."""
    with django_capture_on_commit_callbacks(execute=True):
        upload(client_for(admin), broken_audio_mpg_bytes(), name="gammel.mpg")
    video_file = VideoFile.objects.get()
    assert video_file.state == FileState.READY, video_file.error
    assert encoding.probe(Path(video_file.hd.path)).has_audio


def test_text_subtitles_are_kept_as_webvtt_and_offered(
    admin: Resident, plain: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        upload(client_for(admin), subtitled_mkv_bytes(), name="film.mkv")
    video = Video.objects.get()
    video_file = video.files.get()
    assert video_file.state == FileState.READY, video_file.error
    danish, english = video_file.subtitles.all()
    assert (danish.language, danish.is_default, english.language, english.is_default) == (
        "dan",
        True,
        "eng",
        False,
    )
    with danish.track.open("rb") as track:
        content = track.read().decode()
    assert content.startswith("WEBVTT") and "Hej med dig" in content
    assert danish.track.name.startswith(f"gahkflix/{video.uuid}/{video_file.uuid}/subtitles/")
    assert {danish.track.name, english.track.name} <= services.referenced_keys()

    # The player offers them, by language, from the page's own origin.
    client = client_for(admin)
    config = client.get(reverse("gahkflix:play", args=[video.pk]), {"format": "json"}).json()
    assert [(t["label"], t["language"], t["default"], t["forced"]) for t in config["subtitles"]] == [
        ("Dansk", "dan", True, False),
        ("Engelsk", "eng", False, False),
    ]
    served = client.get(config["subtitles"][0]["url"])
    assert served.status_code == 200 and served["Content-Type"].startswith("text/vtt")
    assert "Hej med dig" in served.content.decode()
    # Only for the video it belongs to, and only to whoever may see that video.
    other = make_video(admin, title="Anden")
    assert client.get(reverse("gahkflix:subtitles", args=[other.pk, danish.pk])).status_code == 404
    assert client_for(plain).get(config["subtitles"][0]["url"]).status_code in (403, 404)

    with django_capture_on_commit_callbacks(execute=True):
        services.delete_permanently(video)
    assert not get_video_storage().exists(danish.track.name)


def test_the_player_keeps_to_what_a_premiere_or_a_draft_may_show(
    open_gate: None, admin: Resident, plain: Resident
) -> None:
    """Before its premiere, and as a draft, a video plays only for its uploader and the
    administrators: its streams and subtitles too, no viewing is counted, and it is never the next
    episode or a film the player goes on to."""
    series = Series.objects.create(title="Gangen", created_by=admin)
    first = make_video(admin, title="Afsnit 1", series=series, episode=1)
    upcoming = make_video(admin, title="Afsnit 2", series=series, episode=2, premiere_at=evening(3))
    draft = make_video(admin, title="Kladden", published=False)
    for video in (upcoming, draft):
        assert video.file is not None
        track = VideoSubtitle(file=video.file, position=0, language="dan", is_default=True)
        track.track.save(
            "dan.vtt", ContentFile(b"WEBVTT\n\n00:01.000 --> 00:02.000\nHemmeligt\n"), save=False
        )
        track.save()

    reader = client_for(plain)
    for video in (upcoming, draft):
        track = video.file.subtitles.get()  # type: ignore[union-attr]
        for url in (
            reverse("gahkflix:play", args=[video.pk]),
            reverse("gahkflix:stream", args=[video.pk, "hd"]),
            reverse("gahkflix:subtitles", args=[video.pk, track.pk]),
        ):
            assert reader.get(url).status_code in (403, 404), url
        for url in (
            reverse("gahkflix:record_view", args=[video.pk]),
            reverse("gahkflix:position", args=[video.pk]),
        ):
            assert reader.post(url, {"position": 30}, content_type="application/json").status_code in (
                403,
                404,
            )

        # Its uploader may try it out, subtitles and all, but that is no viewing.
        uploader = client_for(admin)
        config = uploader.get(reverse("gahkflix:play", args=[video.pk]), {"format": "json"}).json()
        assert config["viewing"] is None
        assert "Hemmeligt" in uploader.get(config["subtitles"][0]["url"]).content.decode()
        counted = uploader.post(config["viewUrl"], {"viewing": None}, content_type="application/json")
        assert counted.json() == {"counted": False}
    assert not ViewEvent.objects.exists()

    # The player never goes on to it: not as the next episode, nor as a film.
    config = client_for(plain).get(reverse("gahkflix:play", args=[first.pk]), {"format": "json"}).json()
    assert config["next"] is None or config["next"]["title"] not in ("Afsnit 2", "Kladden")


def test_the_jobs_page_names_what_a_gahkflix_job_works_on(admin: Resident) -> None:
    from residents.views_admin import Job, _add_task_context

    video = make_video(admin, title="Julefrokost")
    video_file = video.files.get()
    VideoFile.objects.filter(pk=video_file.pk).update(size=3 * 1024 * 1024)
    jobs = [
        Job(id="a", task="gahkflix.tasks.process_video_file", arguments=f"({video_file.pk},)"),
        Job(id="b", task="gahkflix.tasks.redraw_frames", arguments=f"({video.pk},)"),
    ]

    _add_task_context(jobs)

    assert jobs[0].task_context == "Video: revy.mp4, 3,0\xa0MB (Julefrokost)"
    assert jobs[1].task_context == "Video: Julefrokost"


# --- ffmpeg helpers -----------------------------------------------------------------------------


def test_probe_reads_rotation_duration_and_date() -> None:
    output = """
  Duration: 00:01:02.50, start: 0.000000, bitrate: 15000 kb/s
  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(tv, bt709), 1920x1080, 30 fps
      Side data:
        displaymatrix: rotation of -90.00 degrees
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo
    Metadata:
      com.apple.quicktime.creationdate: 2025-12-24T19:30:00+0100
"""
    probe = encoding.parse_probe(output)
    assert (probe.width, probe.height) == (1080, 1920)
    assert probe.duration == 62.5
    assert probe.has_audio and probe.has_video
    assert probe.recorded_at is not None and probe.recorded_at.date() == date(2025, 12, 24)


def test_probe_reads_the_date_tags() -> None:
    with TemporaryDirectory() as directory:
        target = Path(directory) / "gammel.mp4"
        subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=5",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-metadata", "date=2009", str(target),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )  # fmt: skip
        assert encoding.probe(target).date_tags == {"date": "2009"}
    avi = """
Input #0, avi, from 'gammel.avi':
  Metadata:
    DATE            : 2009-05-12
    encoder         : Lavf58.29.100
  Duration: 00:00:03.00, start: 0.000000, bitrate: 1500 kb/s
"""
    assert encoding.parse_probe(avi).date_tags == {"date": "2009-05-12"}


def test_probe_lists_the_sound_and_subtitle_tracks() -> None:
    output = """
  Stream #0:0[0x1e0]: Video: mpeg1video, yuv420p(tv, progressive), 320x240 [SAR 1:1 DAR 4:3], 25 fps
  Stream #0:1[0x80]: Audio: ac3, 0 channels, fltp
  Stream #0:2[0x1c0]: Audio: mp2, 44100 Hz, mono, s16p, 384 kb/s
  Stream #0:3[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 48000 Hz, 5.1(side), fltp, 384 kb/s
  Stream #0:4[0x3](und): Audio: aac (LC) (mp4a / 0x6134706D), 48000 Hz, stereo, fltp, 128 kb/s (default)
  Stream #0:5(dan): Subtitle: subrip (srt) (default)
      Metadata:
        title           : Danske undertekster
  Stream #0:6[0x5](eng): Subtitle: mov_text (tx3g / 0x67337874), 0 kb/s (forced)
      Metadata:
        handler_name    : SubtitleHandler
  Stream #0:7(und): Subtitle: hdmv_pgs_subtitle (pgssub), 1920x1080
"""
    probe = encoding.parse_probe(output)
    assert [(stream.index, stream.channels) for stream in probe.audio] == [(1, 0), (2, 1), (3, 6), (4, 2)]
    assert probe.audio_stream == 3  # the most channels; never the broken track
    danish, english, pictures = probe.subtitles
    assert danish == encoding.SubtitleStream(5, "subrip", "dan", "Danske undertekster", default=True)
    assert (english.language, english.title, english.forced, english.is_text) == ("eng", "", True, True)
    assert (pictures.language, pictures.is_text) == ("", False)
    # Only a broken track: the video is kept without sound rather than refused.
    assert encoding.parse_probe("  Stream #0:1: Audio: ac3, 0 channels, fltp\n").audio_stream is None


def test_ffmpeg_says_why_it_failed() -> None:
    refused = encoding.EncodeError.from_exit(1, "Input #0, mpeg\n\nmp2: invalid frame\nConversion failed!\n")
    assert not refused.killed
    assert str(refused) == "Input #0, mpeg / mp2: invalid frame / Conversion failed!"
    killed = encoding.EncodeError.from_exit(-9, "")
    assert (
        killed.killed
        and str(killed) == "ffmpeg was stopped by signal 9 — most likely the out-of-memory killer"
    )


def test_renditions_are_never_upscaled() -> None:
    assert [r.name for r in encoding.plan_renditions(1920, 1080)] == ["fullhd", "hd"]
    assert [r.box for r in encoding.plan_renditions(1080, 1920)] == [(1080, 1920), (720, 1280)]
    assert [r.name for r in encoding.plan_renditions(1280, 720)] == ["hd"]
    assert [r.name for r in encoding.plan_renditions(640, 480)] == ["hd"]


def _picture(size: tuple[int, int]) -> "Image.Image":
    """Grey, with a red band across the top tenth: what a crop to 16:9 would cut off a portrait."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", size, (128, 128, 128))
    ImageDraw.Draw(image).rectangle((0, 0, size[0], size[1] // 10), fill=(255, 0, 0))
    return image


def test_a_shape_close_to_16_by_9_is_cropped() -> None:
    for size, expected in (
        ((1800, 1080), (1800, 1012)),
        ((1440, 1080), (1440, 810)),
        ((2560, 1080), (1920, 1080)),
    ):
        picture = encoding.sixteen_nine(_picture(size), encoding.BANNER_MAX_WIDTH)
        assert picture.size == expected, size


def test_a_portrait_or_square_picture_is_kept_whole_on_a_blur() -> None:
    banner = encoding.sixteen_nine(_picture((1080, 1920)), encoding.BANNER_MAX_WIDTH)
    assert banner.size == (1920, 1080)
    # The picture, scaled to the banner's height, sits in the middle with its red top intact ...
    red, green, blue = banner.getpixel((960, 20))  # type: ignore[misc]
    assert red > 200 and green < 60 and blue < 60
    # ... beside a darkened blur of itself, not black bars.
    left = banner.getpixel((40, 540))
    assert left != (0, 0, 0) and left[0] < 128  # type: ignore[index]

    small_square = encoding.sixteen_nine(_picture((300, 300)), encoding.THUMBNAIL_SIZE[0])
    assert small_square.size == (533, 300)  # never enlarged: as tall as the picture itself


def test_frame_times_are_spread_across_the_film() -> None:
    import random

    times = encoding.frame_times(100.0, 10, random.Random(3))
    assert len(times) == 10
    assert all(5 <= t <= 95 for t in times)
    assert times == sorted(times)
    assert all(int((t - 5) // 9) == index for index, t in enumerate(times))


# --- Cast watching a premiere early ---------------------------------------------------------------


@pytest.fixture
def neighbour(make_resident: Callable[..., Resident]) -> Resident:
    """A resident with access to GAHKFlix who is not in the film."""
    return make_resident(email="nabo@gahk.dk", first_name="Frida", last_name="Nielsen")


@pytest.fixture
def uploader(make_resident: Callable[..., Resident]) -> Resident:
    """An uploader who is no administrator, so their rights are their own."""
    return make_resident(email="filmer@gahk.dk", first_name="Gorm", last_name="Jensen")


def premiere_with_cast(owner: Resident, *cast: Resident, **fields: Any) -> Video:  # noqa: ANN401
    """An upcoming premiere two days ahead, with a subtitle track, crediting `cast` (and somebody
    from outside, known only by name)."""
    fields.setdefault("premiere_at", evening(2))
    fields.setdefault("cast_preview", True)  # turned on, as the tests below are about it
    video = make_video(owner, title="Julerevyen", **fields)
    assert video.file is not None
    track = VideoSubtitle(file=video.file, position=0, language="dan", is_default=True)
    track.track.save("dan.vtt", ContentFile(b"WEBVTT\n\n00:01.000 --> 00:02.000\nHemmeligt\n"), save=False)
    track.save()
    # The stand-in renditions count as carrying it, as they would once the remux had run.
    VideoFile.objects.filter(pk=video.file.pk).update(
        embedded_subtitles=services.subtitle_fingerprint(video.file)
    )
    credits = [{"resident": r.pk, "name": "", "role": "Nisse"} for r in cast]
    services.apply_changes(
        video, {"cast": [*credits, {"resident": None, "name": "Ekstern Gæst", "role": ""}]}, owner
    )
    video.refresh_from_db()
    return video


def watch_urls(video: Video) -> list[str]:
    """Everything it takes to watch a video: its page, the player as a page and as JSON, a stream,
    its subtitles and its banner."""
    assert video.file is not None
    track = video.file.subtitles.get()
    return [
        reverse("gahkflix:detail", args=[video.pk]),
        reverse("gahkflix:play", args=[video.pk]),
        reverse("gahkflix:play", args=[video.pk]) + "?format=json",
        reverse("gahkflix:stream", args=[video.pk, "hd"]),
        reverse("gahkflix:subtitles", args=[video.pk, track.pk]),
        reverse("gahkflix:picture", args=[video.pk, "banner"]),
    ]


def report_urls(video: Video) -> list[str]:
    """What the player reports to while it plays."""
    return [reverse("gahkflix:position", args=[video.pk]), reverse("gahkflix:record_view", args=[video.pk])]


def download_urls(video: Video) -> list[str]:
    return [
        *(reverse("gahkflix:download", args=[video.pk, variant]) for variant in ("hd", "original")),
        reverse("gahkflix:subtitle_zip", args=[video.pk]),  # it has a track
    ]


def can_watch(resident: Resident, video: Video) -> bool:
    """Whether every part of watching opens for `resident`; asserts it is all or nothing."""
    client = client_for(resident)
    opened = [client.get(url).status_code in (200, 302) for url in watch_urls(video)]
    opened += [
        client.post(url, {"position": 30}, content_type="application/json").status_code == 200
        for url in report_urls(video)
    ]
    assert len(set(opened)) == 1, opened
    return opened[0]


def can_download(resident: Resident, video: Video) -> bool:
    client = client_for(resident)
    got = [client.get(url).status_code in (200, 302) for url in download_urls(video)]
    assert len(set(got)) == 1, got
    return got[0]


def test_cast_preview_is_off_by_default(admin: Resident) -> None:
    from gahkflix.forms import VideoDetailsForm

    assert Video._meta.get_field("cast_preview").default is False
    video = make_video(admin, premiere_at=evening(2))
    assert video.cast_preview is False
    assert services.snapshot(video)["cast_preview"] is False
    # The edit page offers it unticked, under the premiere.
    page = client_for(admin).get(reverse("gahkflix:edit", args=[video.pk]))
    assert page.context["form"]["cast_preview"].value() is False
    assert 'name="cast_preview"' in page.content.decode()
    assert "Medvirkende må se den før premieren" in page.content.decode()
    # A form that never saw it keeps it off.
    assert VideoDetailsForm(video=video).fields["cast_preview"].initial is False


def test_the_cast_may_watch_an_upcoming_premiere_early(
    open_gate: None, uploader: Resident, plain: Resident, neighbour: Resident
) -> None:
    video = premiere_with_cast(uploader, plain)
    assert video.is_upcoming and video.cast_preview
    assert can_watch(plain, video)
    assert not can_watch(neighbour, video)
    # Trying it out early is no viewing: nothing counts in the statistics.
    reader = client_for(plain)
    config = reader.get(reverse("gahkflix:play", args=[video.pk]), {"format": "json"}).json()
    assert config["viewing"] is None
    assert "Hemmeligt" in reader.get(config["subtitles"][0]["url"]).content.decode()
    assert reader.post(config["viewUrl"], {}, content_type="application/json").json() == {"counted": False}
    assert not ViewEvent.objects.exists()
    # Its page says why, and is a link from the premiere card for them, not for the neighbour.
    page = reader.get(reverse("gahkflix:detail", args=[video.pk]))
    assert "Du medvirker" in page.content.decode()
    detail = reverse("gahkflix:detail", args=[video.pk])
    assert f'href="{detail}"' in reader.get(reverse("gahkflix:home")).content.decode()
    assert f'href="{detail}"' not in client_for(neighbour).get(reverse("gahkflix:home")).content.decode()


def test_the_cast_gets_nothing_more_than_watching(
    open_gate: None, uploader: Resident, plain: Resident
) -> None:
    """No "Hent" — they are shown it, not handed it — no editing, no history, no statistics."""
    video = premiere_with_cast(uploader, plain)
    reader = client_for(plain)
    assert not can_download(plain, video)
    page = reader.get(reverse("gahkflix:detail", args=[video.pk]))
    assert page.context["stats"] is None and not page.context["can_edit"]
    assert not page.context["can_view_history"]
    content = page.content.decode()
    assert reverse("gahkflix:download", args=[video.pk, "hd"]) not in content
    assert reverse("gahkflix:edit", args=[video.pk]) not in content
    assert reader.get(reverse("gahkflix:edit", args=[video.pk])).status_code in (403, 404)
    assert reader.post(
        reverse("gahkflix:edit", args=[video.pk]), details(video, cast_preview=False)
    ).status_code in (
        403,
        404,
    )
    assert reader.get(reverse("gahkflix:history", args=[video.pk])).status_code in (403, 404)
    assert reader.post(reverse("gahkflix:unpublish", args=[video.pk])).status_code in (403, 404)
    assert reader.post(reverse("gahkflix:delete", args=[video.pk])).status_code in (403, 404)
    video.refresh_from_db()
    assert video.cast_preview and video.is_upcoming and not video.is_binned


def test_the_cast_may_not_watch_early_when_it_is_turned_off(
    open_gate: None, uploader: Resident, plain: Resident, neighbour: Resident
) -> None:
    video = premiere_with_cast(uploader, plain, cast_preview=False)
    for resident in (plain, neighbour):
        assert not can_watch(resident, video)
        assert not can_download(resident, video)
    # Its card is no link for them.
    detail = reverse("gahkflix:detail", args=[video.pk])
    assert f'href="{detail}"' not in client_for(plain).get(reverse("gahkflix:home")).content.decode()


def test_a_credit_by_name_only_opens_nothing(open_gate: None, uploader: Resident, plain: Resident) -> None:
    """Somebody credited by name, not as a resident, is nobody's account — even if the name is theirs."""
    video = premiere_with_cast(uploader)
    CastMember.objects.create(video=video, resident=None, name=plain.full_name, role="Nisse")
    assert not can_watch(plain, video)


def test_the_cast_of_a_draft_or_a_binned_premiere_gets_nothing(
    open_gate: None, uploader: Resident, admin: Resident, plain: Resident
) -> None:
    draft = premiere_with_cast(uploader, plain)
    Video.objects.filter(pk=draft.pk).update(published_at=None)
    draft.refresh_from_db()
    assert draft.is_draft and draft.premiere_to_come and draft.cast_preview
    assert not can_watch(plain, draft)
    assert can_watch(uploader, draft) and can_watch(admin, draft)

    binned = premiere_with_cast(uploader, plain)
    Video.objects.filter(pk=binned.pk).update(deleted_at=timezone.now())
    binned.refresh_from_db()
    assert binned.is_binned and binned.cast_preview
    assert not can_watch(plain, binned)
    assert not can_watch(uploader, binned)
    assert can_watch(admin, binned)


def test_the_uploader_and_the_administrators_watch_a_premiere_either_way(
    open_gate: None, uploader: Resident, admin: Resident, member: Resident, plain: Resident
) -> None:
    for on in (True, False):
        video = premiere_with_cast(uploader, plain, cast_preview=on)
        for resident in (uploader, admin, member):
            assert can_watch(resident, video), (resident, on)
            assert can_download(resident, video), (resident, on)


def test_at_its_premiere_everybody_watches_whatever_the_setting(
    open_gate: None, uploader: Resident, plain: Resident, neighbour: Resident
) -> None:
    for on in (True, False):
        moment = evening(2)
        video = premiere_with_cast(uploader, plain, premiere_at=moment, cast_preview=on)
        just_before = moment - timedelta(seconds=1)
        with patch("django.utils.timezone.now", return_value=just_before):
            assert video.is_upcoming
            assert can_watch(plain, video) is on
            assert not can_watch(neighbour, video)
            assert not can_download(plain, video) and not can_download(neighbour, video)
        for now in (moment, moment + timedelta(days=1)):
            with patch("django.utils.timezone.now", return_value=now):
                assert video.is_released
                for resident in (plain, neighbour):
                    assert can_watch(resident, video), (resident, on, now)
                    assert can_download(resident, video), (resident, on, now)


def test_the_uploader_turns_cast_preview_off_and_on_in_the_form(
    open_gate: None, uploader: Resident, plain: Resident
) -> None:
    video = premiere_with_cast(uploader, plain)
    client = client_for(uploader)
    edit = reverse("gahkflix:edit", args=[video.pk])
    assert client.post(edit, details(video, cast_preview=False)).status_code == 302
    video.refresh_from_db()
    assert video.cast_preview is False and not can_watch(plain, video)
    event = video.events.filter(kind=VideoEvent.Kind.EDITED).latest("pk")
    assert "cast_preview" in event.changes
    history = client.get(reverse("gahkflix:history", args=[video.pk])).content.decode()
    assert "Medvirkende må se den før premieren" in history

    assert client.post(edit, details(video, cast_preview=True)).status_code == 302
    video.refresh_from_db()
    assert video.cast_preview is True and can_watch(plain, video)


def test_an_administrator_may_turn_cast_preview_off(
    open_gate: None, uploader: Resident, admin: Resident, plain: Resident
) -> None:
    video = premiere_with_cast(uploader, plain)
    edit = reverse("gahkflix:edit", args=[video.pk])
    assert client_for(admin).post(edit, details(video, cast_preview=False)).status_code == 302
    video.refresh_from_db()
    assert video.cast_preview is False


def test_cast_preview_left_alone_without_a_premiere(open_gate: None, uploader: Resident) -> None:
    """The box shows only with a premiere: a video saved without one keeps the setting it has, so
    giving it a premiere later starts from it."""
    video = make_video(uploader, released_on=date(2020, 1, 1), cast_preview=True)
    edit = reverse("gahkflix:edit", args=[video.pk])
    posted = details(video)
    posted.pop("cast_preview", None)
    assert client_for(uploader).post(edit, posted).status_code == 302
    video.refresh_from_db()
    assert video.cast_preview is True


def test_a_late_proposal_carries_cast_preview(open_gate: None, admin: Resident) -> None:
    from gahkflix.views import describe

    video = make_video(admin, premiere_at=evening(2), cast_preview=True)
    change = ChangeRequest(kind=ChangeRequest.Kind.EDIT, video=video, changes={"cast_preview": False})
    [row] = describe(change)
    assert row == {"label": "Medvirkende må se den før premieren", "before": "Ja", "after": "Nej"}


def test_what_the_cast_fetches_early_is_never_cached(
    open_gate: None, uploader: Resident, plain: Resident
) -> None:
    """Turning the preview off, or taking somebody out of the cast, holds from their next request:
    their browser keeps no banner, stream redirect or subtitles from before. The uploader's may."""
    video = premiere_with_cast(uploader, plain)
    assert video.file is not None
    urls = [
        reverse("gahkflix:picture", args=[video.pk, "banner"]),
        reverse("gahkflix:picture", args=[video.pk, "thumbnail"]) + "?premiere=none",
        reverse("gahkflix:stream", args=[video.pk, "hd"]),
        reverse("gahkflix:subtitles", args=[video.pk, video.file.subtitles.get().pk]),
    ]
    for url in urls:
        cast_response = client_for(plain).get(url)
        assert cast_response.status_code in (200, 302), url
        assert cast_response.headers["Cache-Control"] == "no-store", url
        assert client_for(uploader).get(url).headers.get("Cache-Control") != "no-store", url


def test_premiere_cards_ask_about_the_cast_once_per_page(
    open_gate: None, uploader: Resident, plain: Resident
) -> None:
    from django.db import connection
    from django.test import RequestFactory
    from django.test.utils import CaptureQueriesContext

    from gahkflix import access

    premieres = [premiere_with_cast(uploader, plain) for _ in range(3)]
    request = RequestFactory().get("/")
    request.user = plain
    request.session = {}  # type: ignore[assignment]
    with CaptureQueriesContext(connection) as queries:
        assert all(access.can_see(request, video) for video in premieres)
        assert all(access.can_see(request, video) for video in premieres)
    assert len([q for q in queries.captured_queries if "gahkflix_castmember" in q["sql"]]) == 1


def test_the_pages_promise_the_cast_only_when_a_resident_is_in_it(
    open_gate: None, uploader: Resident, plain: Resident
) -> None:
    named_only = premiere_with_cast(uploader)  # a credit by name only lets nobody in
    with_resident = premiere_with_cast(uploader, plain)
    client = client_for(uploader)
    for video, promised in ((named_only, False), (with_resident, True)):
        for name in ("gahkflix:detail", "gahkflix:edit"):
            page = client.get(reverse(name, args=[video.pk])).content.decode()
            assert ("administratorerne og de medvirkende" in page) is promised, (name, promised)


def test_cast_preview_survives_a_form_drawn_again_without_a_premiere(
    open_gate: None, uploader: Resident
) -> None:
    """The box is hidden without a premiere, so it is not sent: the form drawn again after an error
    shows what is stored, and ticking Premiere then does not turn it off."""
    from gahkflix.forms import VideoDetailsForm

    video = make_video(uploader, released_on=date(2020, 1, 1), cast_preview=True)
    posted = details(video, title="")  # an error: a title is required
    posted.pop("cast_preview", None)
    response = client_for(uploader).post(reverse("gahkflix:edit", args=[video.pk]), posted)
    assert response.status_code == 200
    assert response.context["form"]["cast_preview"].value() is True
    assert VideoDetailsForm(posted, video=video)["cast_preview"].value() is True


# --- Subtitle files an editor uploads ------------------------------------------------------------

SRT = (
    b"1\r\n00:00:01,000 --> 00:00:02,500\r\nHej <i>med</i> dig\r\n\r\n"
    b"2\r\n00:00:03,000 --> 00:00:04,000\r\nTo linjer\r\nher\r\n"
)


def _post_subtitles(
    client: Client, video: Video, content: bytes | None, name: str = "film.da.srt", **fields: str
) -> Any:  # noqa: ANN401
    data: dict[str, Any] = {"title": "", **fields}
    if content is not None:
        data["file"] = SimpleUploadedFile(name, content, content_type="application/octet-stream")
    return client.post(reverse("gahkflix:subtitle_upload", args=[video.pk]), data, follow=True)


def _post_language(client: Client, video: Video, **fields: str) -> Any:  # noqa: ANN401
    return client.post(reverse("gahkflix:subtitle_language", args=[video.pk]), fields, follow=True)


def _errors(response: Any) -> list[str]:  # noqa: ANN401
    return [str(m) for m in response.context["messages"] if m.level_tag == "error"]


def test_subtitle_files_are_read_as_webvtt() -> None:
    from gahkflix import subtitle_files

    vtt = subtitle_files.webvtt(subtitle_files.parse(SRT, "film.srt"))
    assert vtt == (
        "WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nHej <i>med</i> dig\n\n"
        "00:00:03.000 --> 00:00:04.000\nTo linjer\nher\n"
    )
    # WebVTT: hours left out, a header, a note and cue settings, and a name before a cue.
    cues = subtitle_files.parse(
        b"\xef\xbb\xbfWEBVTT - tekst\n\nNOTE ignored\n\nintro\n01:02.5 --> 01:03.000 align:start line:90%\nHej\n",
        "film.vtt",
    )
    assert [(c.start, c.end, c.text, c.settings) for c in cues] == [
        (62.5, 63.0, "Hej", "align:start line:90%")
    ]
    # Windows-1252, as Danish SRT files often are.
    assert (
        subtitle_files.parse("1\n00:00:01,000 --> 00:00:02,000\nÆblegrød\n".encode("cp1252"), "a.srt")[0].text
        == "Æblegrød"
    )


@pytest.mark.parametrize(
    ("content", "name", "message"),
    [
        (SRT, "film.ass", "Kun SRT-, WebVTT- og TTML-filer"),
        (b"\x00\x01binary", "film.srt", "ikke en tekstfil"),
        (b"just some text\n", "film.srt", "mangler en tidslinje"),
        (b"", "film.srt", "ingen undertekster"),
        (b"1\n00:00:05,000 --> 00:00:01,000\nBagvendt\n", "film.srt", "slutter, før den begynder"),
        (b"1\n00:00:aa --> 00:00:01,000\nx\n", "film.srt", "ikke kan læses"),
        (SRT, "film.vtt", "skal begynde med linjen"),
    ],
)
def test_subtitle_files_that_are_not_are_refused(content: bytes, name: str, message: str) -> None:
    from gahkflix import subtitle_files

    with pytest.raises(ValidationError) as caught:
        subtitle_files.parse(content, name)
    assert message in caught.value.messages[0]


def test_an_editor_adds_subtitles_and_viewers_play_them(
    admin: Resident, plain: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin)
    response = _post_subtitles(client_for(admin), video, SRT, title="Kommentarer")
    assert _errors(response) == []
    track = VideoSubtitle.objects.get()
    assert track.is_uploaded and track.language == "dan" and track.title == "Kommentarer"
    assert track.track.name.startswith(f"gahkflix/{video.uuid}/")
    assert track.track.name in services.referenced_keys()
    event = video.events.get(kind=VideoEvent.Kind.EDITED)
    assert event.actor_id == admin.pk
    assert event.changes == {"subtitles": {"before": "", "after": "Dansk (Kommentarer)"}}

    # Anyone who may see the video gets it in the player and can load it.
    viewer = client_for(plain)
    config = viewer.get(reverse("gahkflix:play", args=[video.pk]), {"format": "json"}).json()
    assert [(t["label"], t["language"]) for t in config["subtitles"]] == [("Dansk (Kommentarer)", "dan")]
    served = viewer.get(config["subtitles"][0]["url"])
    assert served.status_code == 200 and served["Content-Type"].startswith("text/vtt")
    assert served.content.decode().startswith("WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nHej <i>med</i> dig")

    # The edit page lists it, and it can be deleted again.
    page = client_for(admin).get(reverse("gahkflix:edit", args=[video.pk]))
    assert "Dansk (Kommentarer)" in page.content.decode() and "uploadet" in page.content.decode()
    with django_capture_on_commit_callbacks(execute=True):
        client_for(admin).post(reverse("gahkflix:subtitle_delete", args=[video.pk, track.pk]))
    assert not VideoSubtitle.objects.exists()
    assert not get_video_storage().exists(track.track.name)


def test_only_editors_add_or_delete_subtitles(admin: Resident, plain: Resident, member: Resident) -> None:
    video = make_video(admin)
    assert _post_subtitles(client_for(plain), video, SRT).status_code == 403
    assert not VideoSubtitle.objects.exists()
    # An administrator who did not upload it may (Fotogruppen counts as one in GAHKFlix).
    assert _errors(_post_subtitles(client_for(member), video, SRT)) == []
    track = VideoSubtitle.objects.get()
    response = client_for(plain).post(reverse("gahkflix:subtitle_delete", args=[video.pk, track.pk]))
    assert response.status_code == 403
    assert VideoSubtitle.objects.exists()
    # A draft is not even visible to others; nor to their uploads.
    draft = make_video(admin, title="Kladde", published=False)
    assert _post_subtitles(client_for(plain), draft, SRT).status_code in (403, 404)
    # GET does nothing.
    assert client_for(admin).get(reverse("gahkflix:subtitle_upload", args=[video.pk])).status_code == 405


def test_bad_subtitle_uploads_say_why_in_danish(admin: Resident, settings: Any) -> None:  # noqa: ANN401
    video = make_video(admin)
    client = client_for(admin)
    assert _errors(_post_subtitles(client, video, None)) == ["Vælg en undertekstfil."]
    assert (
        "Kun SRT-, WebVTT- og TTML-filer" in _errors(_post_subtitles(client, video, SRT, name="film.txt"))[0]
    )
    settings.GAHKFLIX_SUBTITLE_MAX_MB = 1
    big = b"1\n00:00:01,000 --> 00:00:02,000\n" + b"x" * (1024 * 1024) + b"\n"
    assert _errors(_post_subtitles(client, video, big)) == ["Undertekstfilen må højst fylde 1 MB."]
    # A language asked for: only one offered, and only for a file that waits for one.
    assert _errors(_post_language(client, video, language="dan")) == [
        "Undertekstfilen er ikke gemt længere. Upload den igen."
    ]
    _post_subtitles(client, video, SRT, name="film.srt")
    assert _errors(_post_language(client, video, language="xxx"))  # not a language offered
    assert _errors(_post_language(client, video)) == ["Vælg underteksternes sprog."]
    assert not VideoSubtitle.objects.exists()
    assert not video.events.filter(kind=VideoEvent.Kind.EDITED).exists()


def test_the_files_own_subtitles_cannot_be_deleted_and_the_count_is_capped(admin: Resident) -> None:
    video = make_video(admin)
    assert video.file is not None
    own = VideoSubtitle(file=video.file, position=0, language="eng")
    own.track.save("1-eng.vtt", ContentFile(b"WEBVTT\n\n00:01.000 --> 00:02.000\nHi\n"), save=False)
    own.save()
    client = client_for(admin)
    response = client.post(reverse("gahkflix:subtitle_delete", args=[video.pk, own.pk]), follow=True)
    assert _errors(response) == ["Underteksterne fra selve videofilen kan ikke slettes."]
    assert VideoSubtitle.objects.filter(pk=own.pk).exists()
    for _ in range(services.MAX_UPLOADED_SUBTITLES):
        assert _errors(_post_subtitles(client, video, SRT)) == []
    assert "allerede 10 uploadede" in _errors(_post_subtitles(client, video, SRT))[0]
    # After the file's own track, in the order added.
    assert [t.position for t in video.file.subtitles.all()] == list(range(11))


def test_uploaded_subtitles_go_on_with_a_new_version(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, mp4_bytes())
    video = Video.objects.get()
    assert _errors(_post_subtitles(client, video, SRT)) == []
    track = VideoSubtitle.objects.get()
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, other_clip(), name="revy-v2.mp4", video=video)
    video.refresh_from_db()
    assert video.file is not None and video.file.original_name == "revy-v2.mp4"
    track.refresh_from_db()
    assert track.file_id == video.file.pk
    assert get_video_storage().exists(track.track.name)


TTML = b"""<?xml version="1.0" encoding="utf-8"?>
<tt xmlns="http://www.w3.org/ns/ttml" xmlns:tts="http://www.w3.org/ns/ttml#styling"
    xmlns:ttp="http://www.w3.org/ns/ttml#parameter" xml:lang="da" ttp:frameRate="25" ttp:tickRate="10000000">
  <head><styling><style xml:id="s1" tts:color="white"/></styling></head>
  <body><div begin="00:00:10.000">
    <p begin="00:00:01.000" end="00:00:02.500">Hej <span tts:fontStyle="italic">med</span> dig<br/>&amp; 1 &lt; 2</p>
    <p begin="3s" dur="500ms">Kort</p>
    <p begin="00:00:05:05" end="60000000t">Billeder og tik</p>
  </div></body>
</tt>"""


def test_ttml_files_are_read_as_webvtt() -> None:
    from gahkflix import subtitle_files

    parsed = subtitle_files.read(TTML, "film.ttml")
    assert parsed.language == "da"
    assert [(c.start, c.end, c.text) for c in parsed.cues] == [
        (11.0, 12.5, "Hej <i>med</i> dig\n&amp; 1 &lt; 2"),
        (13.0, 13.5, "Kort"),
        (15.2, 16.0, "Billeder og tik"),  # 5 frames at 25 a second; 6 s in 10 MHz ticks
    ]
    # .dfxp is the same, and the old TTAF namespace is read too.
    old = TTML.replace(b"http://www.w3.org/ns/ttml", b"http://www.w3.org/2006/10/ttaf1")
    assert len(subtitle_files.parse(old, "film.dfxp")) == 3


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (
            b'<!DOCTYPE tt [<!ENTITY a "aaaa">]><tt><body><p begin="1s" end="2s">&a;</p></body></tt>',
            "DOCTYPE",
        ),
        (b"<tt><body><p>", "kan ikke læses som XML (linje 1)"),
        (b"<html><body/></html>", "<tt> som yderste element"),
        (b'<tt><body><p end="2s">x</p></body></tt>', "mangler et begyndelsestidspunkt"),
        (b'<tt><body><p begin="1s">x</p></body></tt>', "mangler et sluttidspunkt"),
        (b'<tt><body><p begin="soon" end="2s">x</p></body></tt>', "ikke kan læses: »soon«"),
        (b'<tt><body><p begin="3s" end="2s">x</p></body></tt>', "slutter, før den begynder"),
        (b"<tt><body/></tt>", "ingen undertekster"),
        (b'<tt xmlns:ttp="p" ttp:frameRate="0"><body/></tt>', "billed- eller tick-rate"),
    ],
)
def test_ttml_files_that_are_not_are_refused(content: bytes, message: str) -> None:
    from gahkflix import subtitle_files

    with pytest.raises(ValidationError) as caught:
        subtitle_files.parse(content, "film.ttml")
    assert message in caught.value.messages[0]


DANISH = (
    "Hvad laver du? Jeg ved ikke. Det er meget mærkeligt, synes jeg. Måske skal vi bare gå. Tak for i dag."
)
ENGLISH = (
    "What are you doing? I don't know. It's just very strange, you know. Maybe we can go. Yes, thank you."
)


def _srt(text: str, times: int = 3) -> bytes:
    return "".join(
        f"{n}\n00:00:0{n},000 --> 00:00:0{n},900\n{text}\n\n" for n in range(1, times + 1)
    ).encode()


def test_the_language_is_found_in_the_file_then_its_name_and_never_guessed() -> None:
    from gahkflix import subtitle_files

    def detect(content: bytes, name: str) -> tuple[str, str] | None:
        return subtitle_files.detect_language(subtitle_files.read(content, name), name)

    assert detect(TTML, "film.en.ttml") == ("dan", "file")
    vtt = b"WEBVTT\nKind: captions\nLanguage: en-US\n\n00:01.000 --> 00:02.000\nHej\n"
    assert detect(vtt, "film.vtt") == ("eng", "file")
    # A header with no blank line before the first cue.
    assert detect(b"WEBVTT\n00:01.000 --> 00:02.000\nHej\n", "film.vtt") is None
    assert detect(SRT, "Revy 2024.sv.srt") == ("swe", "filename")
    assert detect(SRT, "film.dan.srt") == ("dan", "filename")
    # Plainly Danish words are not a language: only the file or its name says one.
    assert detect(_srt(DANISH), "Revy 2024.srt") is None
    assert detect(_srt(ENGLISH), "film.srt") is None
    # An unknown code, and a name that only looks like it has one.
    assert detect(SRT, "film.srt") is None
    assert detect(SRT, "film.xx.srt") is None
    assert detect(SRT, "revy.final.srt") is None


def test_the_language_comes_from_the_file_and_the_editor_is_asked_only_when_it_does_not(
    admin: Resident, plain: Resident, member: Resident
) -> None:
    video = make_video(admin)
    client = client_for(admin)
    edit = reverse("gahkflix:edit", args=[video.pk])
    # The upload form has no language to pick.
    page = client.get(edit).content.decode()
    assert 'name="language"' not in page and "Find sproget i filen" not in page
    response = _post_subtitles(client, video, TTML, name="film.ttml")
    assert _errors(response) == []
    assert "»Dansk« er tilføjet. Sproget står i filen." in response.content.decode()
    track = VideoSubtitle.objects.get()
    assert track.language == "dan"
    assert (
        get_video_storage()
        .open(track.track.name)
        .read()
        .decode()
        .startswith("WEBVTT\n\n00:00:11.000 --> 00:00:12.500\nHej <i>med</i> dig\n&amp; 1 &lt; 2")
    )
    response = _post_subtitles(client, video, _srt(ENGLISH), name="film.en.srt")
    assert "»Engelsk« er tilføjet. Sproget står i filnavnet." in response.content.decode()

    # A file that does not say its language, however English its words, is not added yet: the page
    # asks for the language of that file, and the upload form waits.
    response = _post_subtitles(client, video, _srt(ENGLISH), name="english.srt", title="Kommentarer")
    page = response.content.decode()
    assert _errors(response) == [] and VideoSubtitle.objects.count() == 2
    assert "Sproget står hverken i »english.srt« eller i filnavnet." in page
    assert 'name="language"' in page and 'name="file"' not in page
    # It waits in this editor's session: another editor is not asked, and a viewer cannot answer.
    assert "english.srt" not in client_for(member).get(edit).content.decode()
    assert _post_language(client_for(plain), video, language="eng").status_code == 403
    # The answer adds it, with no new upload.
    response = _post_language(client, video, language="eng")
    assert _errors(response) == []
    assert "»Engelsk (Kommentarer)« er tilføjet." in response.content.decode()
    added = VideoSubtitle.objects.order_by("position").last()
    assert added is not None and (added.language, added.title) == ("eng", "Kommentarer")
    assert get_video_storage().open(added.track.name).read().decode().startswith("WEBVTT\n\n00:00:01.000")
    assert 'name="file"' in client.get(edit).content.decode()

    # Annullér drops the waiting file; so does uploading another.
    _post_subtitles(client, video, SRT, name="film.srt")
    response = _post_language(client, video, cancel="1")
    assert _errors(response) == [] and 'name="file"' in response.content.decode()
    _post_subtitles(client, video, SRT, name="a.srt")
    _post_subtitles(client, video, SRT, name="b.srt")
    assert "»b.srt«" in client.get(edit).content.decode()
    _post_language(client, video, language="swe")
    assert [t.language for t in VideoSubtitle.objects.order_by("position")] == ["dan", "eng", "eng", "swe"]


# --- New videos within a day of one another: one notification ----------------------------------


def come_out(owner: Resident, title: str, at: datetime, capture: Callable[..., Any], **fields: Any) -> Video:  # noqa: ANN401
    """A video out at `at` (published then, or at its premiere then), announced as the sweep would."""
    video = make_video(owner, title=title, **fields)
    Video.objects.filter(pk=video.pk).update(published_at=fields.get("published_at", at))
    with capture(execute=True):
        assert services.announce_released() == 1
    video.refresh_from_db()
    assert video.out_at == at
    return video


@pytest.fixture
def window_start() -> datetime:
    return (timezone.now() - timedelta(days=3)).replace(microsecond=0)


def test_videos_out_within_a_day_of_the_first_are_one_notification(
    admin: Resident,
    admin2: Resident,
    window_start: datetime,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    first = come_out(
        admin, "Revyen", window_start, django_capture_on_commit_callbacks, description="Årets revy"
    )
    [row] = notified(admin2, categories.GAHKFLIX_NEW)
    assert (row.title, row.body) == ("Ny på GAHKFlix: Revyen", "Årets revy")
    assert row.url == reverse("gahkflix:detail", args=[first.pk])
    Notification.objects.filter(pk=row.pk).update(seen_at=timezone.now())

    # A second short of a day after the first: still the same notification, unseen again.
    come_out(
        admin,
        "Julefrokosten",
        window_start + timedelta(hours=24, seconds=-1),
        django_capture_on_commit_callbacks,
    )
    [row] = notified(admin2, categories.GAHKFLIX_NEW)
    assert row.title == "Ny på GAHKFlix: Julefrokosten og Revyen"
    assert row.body == "Julefrokosten og Revyen"
    assert row.url == reverse("gahkflix:home")
    assert row.seen_at is None

    # Exactly a day after the first: a new window, and a notification of its own.
    come_out(admin, "Sommerfesten", window_start + timedelta(hours=24), django_capture_on_commit_callbacks)
    rows = notified(admin2, categories.GAHKFLIX_NEW)
    assert sorted(r.title for r in rows) == [
        "Ny på GAHKFlix: Julefrokosten og Revyen",
        "Ny på GAHKFlix: Sommerfesten",
    ]
    # Unrelated notifications are not grouped: none for the uploader, the cast's stay per video.
    assert not notified(admin, categories.GAHKFLIX_NEW)


def test_three_or_more_new_videos_name_the_newest_and_count_the_rest(
    admin: Resident,
    admin2: Resident,
    window_start: datetime,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    for hours, title in enumerate(("A", "B", "C", "D")):
        come_out(admin, title, window_start + timedelta(hours=hours), django_capture_on_commit_callbacks)
    [row] = notified(admin2, categories.GAHKFLIX_NEW)
    assert row.title == "Ny på GAHKFlix: D og 3 andre"
    assert row.body == "D, C, B og A"
    assert [item["name"] for item in row.actors] == ["D", "C", "B", "A"]


def test_a_premiere_joins_the_window_it_comes_out_in(
    admin: Resident,
    admin2: Resident,
    window_start: datetime,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    """The premiere counts, not the publishing: published before the window opened, out inside it."""
    come_out(admin, "Revyen", window_start, django_capture_on_commit_callbacks)
    early = window_start - timedelta(days=2)
    come_out(
        admin, "Julerevyen", window_start + timedelta(hours=23), django_capture_on_commit_callbacks,
        published_at=early, premiere_at=window_start + timedelta(hours=23),
    )  # fmt: skip
    [row] = notified(admin2, categories.GAHKFLIX_NEW)
    assert row.title == "Ny på GAHKFlix: Julerevyen og Revyen"

    # A premiere a day after the window opened is out in a new one, announced as a premiere.
    come_out(
        admin, "Nytårsrevyen", window_start + timedelta(hours=24), django_capture_on_commit_callbacks,
        published_at=early, premiere_at=window_start + timedelta(hours=24),
    )  # fmt: skip
    titles = sorted(r.title for r in notified(admin2, categories.GAHKFLIX_NEW))
    assert titles == ["Ny på GAHKFlix: Julerevyen og Revyen", "Premiere på GAHKFlix: Nytårsrevyen"]


def test_announcing_a_video_again_does_not_add_it_twice(
    admin: Resident,
    admin2: Resident,
    window_start: datetime,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    first = come_out(admin, "Revyen", window_start, django_capture_on_commit_callbacks)
    come_out(admin, "Julefrokosten", window_start + timedelta(hours=1), django_capture_on_commit_callbacks)
    [before] = notified(admin2, categories.GAHKFLIX_NEW)
    with django_capture_on_commit_callbacks(execute=True):
        assert services.announce_released() == 0
    notify.published(first)  # a retried job
    [after] = notified(admin2, categories.GAHKFLIX_NEW)
    assert after.title == before.title == "Ny på GAHKFlix: Julefrokosten og Revyen"
    assert [item["name"] for item in after.actors] == ["Julefrokosten", "Revyen"]
    assert after.updated_at == before.updated_at


def test_the_uploader_is_told_only_about_the_others_in_the_window(
    admin: Resident,
    admin2: Resident,
    window_start: datetime,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    come_out(admin, "Revyen", window_start, django_capture_on_commit_callbacks)
    come_out(admin2, "Julefrokosten", window_start + timedelta(hours=2), django_capture_on_commit_callbacks)
    [mine] = notified(admin, categories.GAHKFLIX_NEW)
    assert mine.title == "Ny på GAHKFlix: Julefrokosten"
    [theirs] = notified(admin2, categories.GAHKFLIX_NEW)
    assert theirs.title == "Ny på GAHKFlix: Revyen"


def test_a_video_made_a_draft_again_leaves_the_others_in_the_notification(
    admin: Resident,
    admin2: Resident,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    start = (timezone.now() - timedelta(hours=5)).replace(microsecond=0)
    first = come_out(admin, "Revyen", start, django_capture_on_commit_callbacks, description="Årets revy")
    second = come_out(admin, "Julefrokosten", start + timedelta(hours=1), django_capture_on_commit_callbacks)
    [row] = notified(admin2, categories.GAHKFLIX_NEW)
    Notification.objects.filter(pk=row.pk).update(seen_at=timezone.now())

    with django_capture_on_commit_callbacks(execute=True):
        services.unpublish(second, admin)
    [row] = notified(admin2, categories.GAHKFLIX_NEW)
    assert (row.title, row.body) == ("Ny på GAHKFlix: Revyen", "Årets revy")
    assert row.url == reverse("gahkflix:detail", args=[first.pk])
    assert row.seen_at is not None  # taking one back is not news

    with django_capture_on_commit_callbacks(execute=True):
        services.unpublish(first, admin)
    assert not notified(admin2, categories.GAHKFLIX_NEW)


# --- Downloading subtitles, and subtitles inside the downloads ------------------------------------

# Windows-1252 and CRLF, as Danish SRT files often are: the download must give back these very bytes.
SRT_CP1252 = "1\r\n00:00:00,200 --> 00:00:00,800\r\nÆblegrød\r\n".encode("cp1252")


def _ffmpeg_info(path: Path) -> str:
    return subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(path)],
        check=False,
        capture_output=True,
        text=True,
    ).stderr


def _packet_hashes(path: Path) -> str:
    """The SHA-256 of every video and audio packet, stream by stream: equal only if nothing was re-encoded."""
    return subprocess.run(
        [
            imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-i", str(path),
            "-map", "0:v", "-map", "0:a?", "-c", "copy", "-f", "streamhash", "-hash", "sha256", "-",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout  # fmt: skip


def _stored_copy(key: str, directory: Path, name: str) -> Path:
    target = directory / name
    with get_video_storage().open(key, "rb") as handle:
        target.write_bytes(handle.read())
    return target


def _subtitle_streams(info: str) -> list[tuple[str, str, str]]:
    """(language, flags, handler name) of each subtitle stream ffmpeg lists."""
    streams = []
    for match in re.finditer(
        r"Stream #0:\d+\[\w+\]\((?P<language>\w+)\): Subtitle: mov_text[^\n]*?(?P<flags>(?: \(\w+\))*)\n"
        r"(?P<metadata>(?:\s{6,}.*\n)*)",
        info,
    ):
        handler = re.search(r"handler_name\s*:\s*(.+)", match["metadata"])
        streams.append((match["language"], match["flags"].strip(), handler[1].strip() if handler else ""))
    return streams


def test_a_rendition_gets_its_tracks_by_remux_with_its_packets_and_metadata_unchanged(tmp_path: Path) -> None:
    """encoding.embed_subtitles: the picture and sound are the very same packets, the tracks go in with
    their languages, names and flags, and the original's recording time comes along."""
    original = tmp_path / "original.mp4"
    original.write_bytes(mp4_bytes())  # says it was recorded 2021-06-05 14:30
    rendition = tmp_path / "hd.mp4"
    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-i", str(original), "-map_metadata", "-1",
         "-c:v", "libx264", "-preset", "veryfast", "-metadata", "comment=fra encoden", str(rendition)],
        check=True,
    )  # fmt: skip
    assert "2021-06-05" not in _ffmpeg_info(rendition)  # what an encode left before
    danish, english = tmp_path / "da.vtt", tmp_path / "en.vtt"
    danish.write_text("WEBVTT\n\n00:00:00.100 --> 00:00:00.600\nHej <i>med</i> dig\n")
    english.write_text("WEBVTT\n\n00:00:00.300 --> 00:00:00.900\nHello\n")
    tracks = [
        encoding.EmbeddedTrack(danish, "dan", "Dansk", default=True),
        encoding.EmbeddedTrack(english, "eng", "Engelsk (Kommentarer)", forced=True),
    ]
    target = tmp_path / "with.mp4"
    encoding.embed_subtitles(rendition, original, tracks, target)
    info = _ffmpeg_info(target)
    assert _subtitle_streams(info) == [
        ("dan", "(default)", "Dansk"),
        ("eng", "(forced)", "Engelsk (Kommentarer)"),
    ]
    assert _packet_hashes(target) == _packet_hashes(rendition)
    assert "creation_time   : 2021-06-05T14:30:00" in info  # from the original
    assert "comment         : fra encoden" in info  # the rendition's own stays
    # Again with one track fewer: the old ones are replaced, not added to; and with none, none.
    again = tmp_path / "again.mp4"
    encoding.embed_subtitles(target, original, tracks[1:], again)
    # MP4 has the first track "enabled" when none is the default, which ffmpeg reads as default.
    assert _subtitle_streams(_ffmpeg_info(again)) == [("eng", "(default) (forced)", "Engelsk (Kommentarer)")]
    none = tmp_path / "none.mp4"
    encoding.embed_subtitles(again, None, [], none)
    assert "Subtitle" not in _ffmpeg_info(none)
    assert _packet_hashes(none) == _packet_hashes(rendition)
    with pytest.raises(encoding.EncodeError):
        encoding.embed_subtitles(tmp_path / "missing.mp4", None, tracks, tmp_path / "x.mp4")


def test_hd_downloads_carry_every_track_and_follow_the_changes(
    admin: Resident, tmp_path: Path, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    """Adding, replacing and removing tracks each remux the renditions (a new key each time, the old
    one deleted), never re-encode them; a set already in them is not done again."""
    client = client_for(admin)
    with django_capture_on_commit_callbacks(execute=True):
        upload(client, mp4_bytes())
    video = Video.objects.get()
    video_file = video.files.get()
    assert video_file.embedded_subtitles == "" and not services.needs_embedding(
        video_file
    )  # nothing to put in
    encoded_key = key_of(video_file.hd)
    encoded = _packet_hashes(_stored_copy(encoded_key, tmp_path, "encoded.mp4"))

    with django_capture_on_commit_callbacks(execute=True):
        _post_subtitles(client, video, SRT_CP1252, name="revy.da.srt")
    with django_capture_on_commit_callbacks(execute=True):
        _post_subtitles(client, video, SRT, name="revy.en.srt", title="Kommentarer")
    video_file.refresh_from_db()
    assert not services.needs_embedding(video_file)
    assert video_file.embedded_subtitles == services.subtitle_fingerprint(video_file)
    assert key_of(video_file.hd) != encoded_key and not get_video_storage().exists(encoded_key)
    hd = _stored_copy(key_of(video_file.hd), tmp_path, "two.mp4")
    assert video_file.hd_size == hd.stat().st_size
    info = _ffmpeg_info(hd)
    assert _subtitle_streams(info) == [("dan", "(default)", "Dansk"), ("eng", "", "Engelsk (Kommentarer)")]
    assert _packet_hashes(hd) == encoded  # not re-encoded
    assert "creation_time   : 2021-06-05T14:30:00" in info  # the original's recording time

    # The download is that file.
    response = client.get(reverse("gahkflix:download", args=[video.pk, "hd"]))
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == hd.read_bytes()  # type: ignore[attr-defined]

    # Nothing changed: nothing done.
    assert services.embed_subtitles(video_file) is False

    # Replaced (removed and uploaded again, corrected), then removed: each download follows.
    danish = video_file.subtitles.get(language="dan")
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("gahkflix:subtitle_delete", args=[video.pk, danish.pk]))
    with django_capture_on_commit_callbacks(execute=True):
        _post_subtitles(client, video, SRT_CP1252.replace(b"Ab", b"AB"), name="revy.sv.srt")
    video_file.refresh_from_db()
    streams = _subtitle_streams(_ffmpeg_info(_stored_copy(key_of(video_file.hd), tmp_path, "swap.mp4")))
    assert streams == [("eng", "(default)", "Engelsk (Kommentarer)"), ("swe", "", "Svensk")]
    for track in list(video_file.subtitles.all()):
        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("gahkflix:subtitle_delete", args=[video.pk, track.pk]))
    video_file.refresh_from_db()
    assert video_file.embedded_subtitles == ""
    last = _stored_copy(key_of(video_file.hd), tmp_path, "none.mp4")
    assert "Subtitle" not in _ffmpeg_info(last) and _packet_hashes(last) == encoded
    assert key_of(video_file.hd) in services.referenced_keys()


def test_a_file_with_its_own_subtitles_has_them_inside_its_renditions(
    admin: Resident, tmp_path: Path, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        upload(client_for(admin), subtitled_mkv_bytes(), name="film.mkv")
    video_file = Video.objects.get().files.get()
    assert video_file.state == FileState.READY and not services.needs_embedding(video_file)
    hd = _stored_copy(key_of(video_file.hd), tmp_path, "hd.mp4")
    assert _subtitle_streams(_ffmpeg_info(hd)) == [("dan", "(default)", "Dansk"), ("eng", "", "Engelsk")]


def test_a_download_waits_while_the_tracks_are_put_in(admin: Resident) -> None:
    """Never a file missing a track, nor one with a track that is gone: a page that says so, asks again
    by itself, and sends the job once more in case the first was lost."""
    video = make_video(admin)
    assert video.file is not None
    client = client_for(admin)
    hd_url = reverse("gahkflix:download", args=[video.pk, "hd"])
    assert client.get(hd_url).status_code == 200  # no subtitles: as before
    with patch("gahkflix.tasks.embed_subtitles.delay") as sent:
        _post_subtitles(client, video, SRT)
        waiting = client.get(hd_url)
        client.get(hd_url)
    assert waiting.status_code == 503 and waiting["Refresh"] and waiting["Cache-Control"] == "no-store"
    assert "Undertekster lægges ind i videoen – prøv igen om lidt" in waiting.content.decode()
    assert sent.call_count == 1  # not once per refresh
    # The original never waits: it is the stored file, as uploaded.
    original = client.get(reverse("gahkflix:download", args=[video.pk, "original"]))
    assert original.status_code == 200
    with get_video_storage().open(key_of(video.file.original), "rb") as stored:
        expected = hashlib.sha256(stored.read()).hexdigest()
    assert hashlib.sha256(b"".join(original.streaming_content)).hexdigest() == expected  # type: ignore[attr-defined]
    assert original["Content-Type"] != "application/zip"
    # Once the tracks are in, it is the file.
    VideoFile.objects.filter(pk=video.file.pk).update(
        embedded_subtitles=services.subtitle_fingerprint(video.file)
    )
    assert client.get(hd_url).status_code == 200


def test_the_nightly_housekeeping_sends_files_whose_tracks_are_not_in_yet(admin: Resident) -> None:
    with_track = make_video(admin, title="Med")
    assert with_track.file is not None
    track = VideoSubtitle(file=with_track.file, position=0, language="dan")
    track.track.save("1-dan.vtt", ContentFile(b"WEBVTT\n\n00:01.000 --> 00:02.000\nHej\n"), save=False)
    track.save()
    make_video(admin, title="Uden")  # no tracks: nothing to do
    done = make_video(admin, title="Klar")
    assert done.file is not None
    VideoSubtitle.objects.create(file=done.file, position=0, language="eng", track="x/1-eng.vtt")
    VideoFile.objects.filter(pk=done.file.pk).update(
        embedded_subtitles=services.subtitle_fingerprint(done.file)
    )
    with patch("gahkflix.tasks.embed_subtitles.delay") as sent:
        assert "1 subtitle embeds" in tasks.housekeeping()
    sent.assert_called_once_with(with_track.file.pk)
    with patch("gahkflix.tasks.embed_subtitles.delay") as sent:
        assert services.queue_missing_embeds(limit=0) == 0
    sent.assert_not_called()


def test_a_replaced_rendition_is_deleted_only_once_nothing_refers_to_it(admin: Resident) -> None:
    video = make_video(admin)
    assert video.file is not None
    live = key_of(video.file.hd)
    old = get_video_storage().save(f"gahkflix/{video.uuid}/old-hd.mp4", ContentFile(b"old"))
    assert services.delete_unused_renditions([live, old]) == 1
    assert get_video_storage().exists(live) and not get_video_storage().exists(old)


def test_editors_download_each_subtitle_file_as_it_was_uploaded(
    admin: Resident, plain: Resident, member: Resident
) -> None:
    video = make_video(admin, title="Revy 2026")
    assert video.file is not None
    client = client_for(admin)
    assert _errors(_post_subtitles(client, video, SRT_CP1252, name="Revy 2026.da.srt")) == []
    assert _errors(_post_subtitles(client, video, TTML, name="revy/../tekster.ttml")) == []
    # One that says no language: it waits for the editor, and the original waits with it.
    assert _errors(_post_subtitles(client, video, SRT, name="uden sprog.srt")) == []
    assert _errors(_post_language(client, video, language="eng")) == []
    srt, ttml, asked = video.file.subtitles.all()
    assert (srt.source_name, ttml.source_name, asked.source_name) == (
        "Revy 2026.da.srt", "tekster.ttml", "uden sprog.srt",
    )  # fmt: skip
    assert {srt.source.name, ttml.source.name} <= services.referenced_keys()

    def get(track: VideoSubtitle, as_client: Client = client) -> Any:  # noqa: ANN401
        return as_client.get(reverse("gahkflix:subtitle_file", args=[video.pk, track.pk]))

    for track, content, name, kind in (
        (srt, SRT_CP1252, "Revy 2026.da.srt", "application/x-subrip"),
        (ttml, TTML, "tekster.ttml", "application/ttml+xml"),
        (asked, SRT, "uden sprog.srt", "application/x-subrip"),
    ):
        response = get(track)
        assert response.status_code == 200 and response.content == content  # byte for byte
        assert response["Content-Type"] == kind
        assert (
            response["Content-Disposition"].startswith("attachment;")
            and quote(name) in response["Content-Disposition"]
        )

    # Uploaded before the original was kept, and the file's own: their WebVTT, and the page says so.
    legacy = VideoSubtitle(file=video.file, position=3, language="dan", title="Gammel")
    legacy.track.save(
        f"{UPLOADED_SUBTITLE_PREFIX}dan-old.vtt",
        ContentFile(b"WEBVTT\n\n00:01.000 --> 00:02.000\nGammel\n"),
        save=False,
    )
    legacy.save()
    own = VideoSubtitle(file=video.file, position=4, language="eng")
    own.track.save("5-eng.vtt", ContentFile(b"WEBVTT\n\n00:01.000 --> 00:02.000\nOwn\n"), save=False)
    own.save()
    response = get(legacy)
    assert response.content.startswith(b"WEBVTT") and response["Content-Type"] == "text/vtt"
    assert quote("Revy 2026 – Dansk (Gammel) (konverteret).vtt") in response["Content-Disposition"]
    assert quote("Revy 2026 – Engelsk.vtt") in get(own)["Content-Disposition"]
    page = client.get(reverse("gahkflix:edit", args=[video.pk])).content.decode()
    assert "Hent (konverteret WebVTT – originalfilen blev ikke gemt)" in page
    assert "Hent (WebVTT, fra videofilen)" in page
    assert page.count(">Hent</a>") == 3  # the three originals

    # Editors only: another administrator may, a resident who only watches may not.
    assert get(srt, client_for(member)).status_code == 200
    assert get(srt, client_for(plain)).status_code == 403
    other = make_video(admin, title="Anden")
    assert client.get(reverse("gahkflix:subtitle_file", args=[other.pk, srt.pk])).status_code == 404
    draft = make_video(admin, title="Kladde", published=False)
    assert get(srt, client_for(plain)).status_code == 403
    assert client_for(plain).get(reverse("gahkflix:subtitle_file", args=[draft.pk, 1])).status_code == 404


def test_the_subtitle_zip_sits_beside_the_original(admin: Resident, plain: Resident) -> None:
    video = make_video(admin, title='Revy: "Den store"')
    assert video.file is not None
    client = client_for(admin)
    zip_url = reverse("gahkflix:subtitle_zip", args=[video.pk])
    # No tracks: no ZIP, and no menu entry for one.
    assert client.get(zip_url).status_code == 404
    page = client.get(reverse("gahkflix:detail", args=[video.pk])).content.decode()
    assert "Kun undertekster (ZIP)" not in page and zip_url not in page

    for content, name in ((SRT_CP1252, "film.da.srt"), (SRT, "film.da.srt"), (TTML, "film.ttml")):
        assert _errors(_post_subtitles(client, video, content, name=name)) == []
    own = VideoSubtitle(file=video.file, position=9, language="eng")
    own.track.save("9-eng.vtt", ContentFile(b"WEBVTT\n\n00:01.000 --> 00:02.000\nOwn\n"), save=False)
    own.save()
    page = client.get(reverse("gahkflix:detail", args=[video.pk])).content.decode()
    assert "Kun undertekster (ZIP)" in page and zip_url in page
    response = client.get(zip_url)
    assert response.status_code == 200 and response["Content-Type"] == "application/zip"
    assert quote("Revy Den store (undertekster).zip") in response["Content-Disposition"]
    with zipfile.ZipFile(BytesIO(response.content)) as archive:
        files = {info.filename: archive.read(info) for info in archive.infolist()}
    assert files == {
        "film.da.srt": SRT_CP1252,
        "film.da (2).srt": SRT,
        "film.ttml": TTML,
        "Revy Den store – Engelsk.vtt": b"WEBVTT\n\n00:01.000 --> 00:02.000\nOwn\n",
    }
    # Whoever may download the video may download its subtitles; nobody else learns it exists.
    assert client_for(plain).get(zip_url).status_code == 200
    draft = make_video(admin, title="Kladde", published=False)
    VideoSubtitle.objects.create(file=draft.file, position=0, language="dan", track=own.track.name)
    assert client_for(plain).get(reverse("gahkflix:subtitle_zip", args=[draft.pk])).status_code == 404
    assert client.get(reverse("gahkflix:subtitle_zip", args=[draft.pk])).status_code == 200


def test_removing_an_uploaded_track_deletes_its_original_too(
    admin: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    video = make_video(admin)
    client = client_for(admin)
    with patch("gahkflix.tasks.embed_subtitles.delay"):
        _post_subtitles(client, video, SRT)
        track = VideoSubtitle.objects.get()
        keys = [track.track.name, track.source.name]
        assert all(keys) and all(get_video_storage().exists(key) for key in keys)
        with django_capture_on_commit_callbacks(execute=True):
            client.post(reverse("gahkflix:subtitle_delete", args=[video.pk, track.pk]))
    assert not any(get_video_storage().exists(key) for key in keys)


def test_subtitle_filenames_are_safe_and_unique() -> None:
    from gahkflix import subtitle_files

    assert subtitle_files.safe_filename('..\\a/b:c*?"<>|.srt') == "bc.srt"
    assert subtitle_files.safe_filename(" . ") == "undertekster"
    assert len(subtitle_files.safe_filename("x" * 300 + ".srt")) == 150
    assert subtitle_files.safe_filename("x" * 300 + ".srt").endswith(".srt")
    assert subtitle_files.unique_names(["a.srt", "A.srt", "a.srt", "b"]) == [
        "a.srt",
        "A (2).srt",
        "a (3).srt",
        "b",
    ]
