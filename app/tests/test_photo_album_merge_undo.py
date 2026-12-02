"""Undoing a merge of two albums, for 30 days after it (photo_album.merge.undo)."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from photo_album import dashboard, merge
from photo_album.models import (
    Album,
    AlbumDownload,
    AlbumImport,
    AlbumImportState,
    AlbumMerge,
    AlbumMergeState,
    FeaturedMedia,
    FileTimeSource,
    Media,
    MediaView,
    Tag,
)
from photo_album.services import settle_dates, store_upload
from photo_album.storage import get_photo_album_storage
from photo_album.tasks import expire_album_merge_undos, process_album_merge
from residents.models import Resident, Role

from .media_samples import jpeg_bytes

SIDECAR_TIME = datetime(2014, 6, 21, 18, 30, tzinfo=UTC)


@pytest.fixture
def uploader(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="foto@gahk.dk")


@pytest.fixture
def administrator(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="admin@gahk.dk", roles=(Role.ADMINISTRATOR,))


def _item(
    album: Album, name: str, content: bytes, by: Resident, *, sidecar: bytes = b"", **fields: object
) -> Media:
    media = store_upload(
        album=album,
        uploaded_file=SimpleUploadedFile(name, content),
        resident=by,
        approved=True,
        sidecar=sidecar,
    ).media
    assert media is not None
    if fields:
        Media.objects.filter(pk=media.pk).update(**fields)
        media.refresh_from_db()
    return media


def _merge(target: Album, source: Album, by: Resident) -> AlbumMerge:
    """As the worker does it: recorded on its job, so that it can be undone."""
    job = AlbumMerge.objects.create(
        target=target,
        target_pk=target.pk,
        source=source,
        source_path=merge.label(source),
        requested_by=by,
        state=AlbumMergeState.BUILDING,
    )
    merge.merge_albums(target, source, job=job)
    job.refresh_from_db()
    assert job.state == AlbumMergeState.READY
    return job


def _state() -> dict[str, Any]:
    """Everything a merge changes and its undo puts back, to compare before and after."""
    return {
        "albums": sorted(
            (
                album.pk,
                album.name,
                album.folder,
                album.parent_id,
                album.path,
                album.depth,
                album.created_at,
                album.manually_locked_at,
                tuple(sorted(album.tags.values_list("name", flat=True))),
            )
            for album in Album.objects.all()
        ),
        "media": sorted(
            (
                item.pk,
                item.uuid,
                item.album_id,
                item.title,
                item.original.name,
                item.sidecar.name,
                item.file_modified_at,
                item.file_time_source,
                item.status,
                item.deleted_at,
                item.added_at,
                item.sort_at,
                tuple(sorted(item.tags.values_list("name", flat=True))),
            )
            for item in Media.objects.all()
        ),
        "views": sorted(
            MediaView.objects.values_list(
                "media_id", "resident_id", "count", "first_viewed_at", "last_viewed_at"
            )
        ),
        "featured": sorted(FeaturedMedia.objects.values_list("date", "position", "media_id")),
        "downloads": sorted(AlbumDownload.objects.values_list("pk", "album_id")),
        "imports": sorted((pk, tuple(ids)) for pk, ids in AlbumImport.objects.values_list("pk", "album_ids")),
    }


def _freeze(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


# --- Restoring ------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_undoing_a_merge_puts_everything_back_as_it_was(
    uploader: Resident,
    administrator: Resident,
    make_resident: Callable[..., Resident],
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    evening_here = Album.objects.create(folder="2014", name="Aften", parent=target)
    evening_there = Album.objects.create(folder="2014", name="aften", parent=source)
    night = Album.objects.create(folder="2014", name="Nat", parent=source)
    late = Album.objects.create(folder="2014", name="Sent", parent=night)
    target.tags.add(Tag.objects.create(name="gf"))
    source.tags.add(Tag.objects.create(name="fest"), Tag.objects.get(name="gf"))
    same, also_same = jpeg_bytes(), jpeg_bytes()
    there = _item(target, "a.jpg", same, uploader)
    copy = _item(
        source,
        "a kopi.jpg",
        same,
        uploader,
        sidecar=b"the old server's record",
        file_modified_at=SIDECAR_TIME,
        file_time_source=FileTimeSource.SIDECAR,
    )
    binned = _item(source, "b.jpg", jpeg_bytes(), uploader, deleted_at=timezone.now())
    _item(evening_there, "c.jpg", jpeg_bytes(), uploader)
    _item(late, "d.jpg", jpeg_bytes(), uploader)
    # A copy in the merged sub-album that the one kept wins over: the copy in `target`'s is dropped.
    waiting = _item(evening_here, "e.jpg", also_same, uploader, status="pending")
    _item(evening_there, "e.jpg", also_same, uploader)
    there.tags.add(Tag.objects.create(name="kage"))
    copy.tags.add(Tag.objects.create(name="dans"), Tag.objects.get(name="kage"))
    both, only_copy = make_resident(email="both@gahk.dk"), make_resident(email="copy@gahk.dk")
    MediaView.objects.create(media=there, resident=both, count=2)
    MediaView.objects.create(media=copy, resident=both, count=3)
    MediaView.objects.create(media=copy, resident=only_copy, count=1)
    FeaturedMedia.objects.create(date=date(2026, 1, 1), position=0, media=copy)
    FeaturedMedia.objects.create(date=date(2026, 1, 2), position=0, media=copy)
    FeaturedMedia.objects.create(date=date(2026, 1, 2), position=1, media=there)
    AlbumDownload.objects.create(album=source, requested_by=uploader, name="Sommerfest 2")
    AlbumImport.objects.create(
        requested_by=uploader,
        folder="2014",
        archive_name="x.zip",
        state=AlbumImportState.READY,
        album_ids=[target.pk, source.pk],
    )
    settle_dates(target)  # as the uploads are, by and by; the merge and its undo do it too
    settle_dates(source)
    before = _state()

    with django_capture_on_commit_callbacks(execute=True):
        job = _merge(target, source, administrator)

    assert not Album.objects.filter(pk__in=[source.pk, evening_there.pk]).exists()
    assert not Media.objects.filter(pk__in=[copy.pk, waiting.pk]).exists()
    held = job.undo_record["held_files"]
    assert copy.original.name in held and waiting.original.name in held
    # The dropped copies' files stay, for the undo to bring them back.
    assert all(get_photo_album_storage().exists(key) for key in held)

    with django_capture_on_commit_callbacks(execute=True):
        result = merge.undo(job, by=administrator)

    after = _state()
    for key in before:
        assert after[key] == before[key], key
    assert all(get_photo_album_storage().exists(key) for key in held)
    job.refresh_from_db()
    assert (job.state, job.undone_by, job.source_id, job.undo_record) == (
        AlbumMergeState.UNDONE,
        administrator,
        source.pk,
        {},
    )
    assert job.undone_at is not None
    assert (
        result.albums_restored,
        result.moved_back,
        result.duplicates_restored,
        result.albums_moved_back,
        result.media_gone,
    ) == (2, 2, 2, 1, 0)
    assert binned.pk in Media.objects.filter(album=source).values_list("pk", flat=True)


@pytest.mark.django_db
def test_the_worker_records_the_merge_so_it_can_be_undone(
    uploader: Resident, administrator: Resident
) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    _item(source, "a.jpg", jpeg_bytes(), uploader)
    job = AlbumMerge.objects.create(
        target=target, target_pk=target.pk, source=source, source_path=source.name, requested_by=administrator
    )

    assert process_album_merge.delay(job.pk).get() is True

    job.refresh_from_db()
    assert job.state == AlbumMergeState.READY
    assert job.result["moved"] == 1
    assert job.undo_record["pairs"] == [[target.pk, source.pk]]
    assert merge.undo(job, by=administrator).moved_back == 1
    assert Album.objects.get(pk=source.pk).media.count() == 1


# --- Expiry ---------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_merge_can_be_undone_for_30_days_and_no_longer(
    uploader: Resident, administrator: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    job = _merge(target, source, administrator)
    assert job.completed_at is not None
    deadline = job.completed_at + timedelta(days=30)

    _freeze(monkeypatch, deadline + timedelta(seconds=1))
    with pytest.raises(ValidationError, match="kan kun fortrydes i 30 dage"):
        merge.undo(job, by=administrator)
    assert not Album.objects.filter(pk=source.pk).exists()

    _freeze(monkeypatch, deadline)
    merge.undo(job, by=administrator)
    assert Album.objects.filter(pk=source.pk).exists()


@pytest.mark.django_db
def test_the_files_of_dropped_copies_are_deleted_only_once_the_30_days_are_up(
    uploader: Resident,
    administrator: Resident,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Callable[..., Any],
) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    same = jpeg_bytes()
    kept = _item(target, "a.jpg", same, uploader)
    copy = _item(source, "a.jpg", same, uploader)
    job = _merge(target, source, administrator)
    assert job.completed_at is not None
    storage = get_photo_album_storage()

    _freeze(monkeypatch, job.completed_at + timedelta(days=29))
    with django_capture_on_commit_callbacks(execute=True):
        assert expire_album_merge_undos() == 0
    assert storage.exists(copy.original.name)

    _freeze(monkeypatch, job.completed_at + timedelta(days=31))
    with django_capture_on_commit_callbacks(execute=True):
        assert expire_album_merge_undos() >= 1

    assert not storage.exists(copy.original.name)
    assert storage.exists(kept.original.name)
    job.refresh_from_db()
    assert (job.state, job.undo_record) == (AlbumMergeState.READY, {})
    with pytest.raises(ValidationError):
        merge.undo(job, by=administrator)


@pytest.mark.django_db
def test_files_held_for_an_undo_are_not_counted_as_orphans(
    uploader: Resident, administrator: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    same = jpeg_bytes()
    _item(target, "a.jpg", same, uploader)
    _item(source, "a.jpg", same, uploader)
    _merge(target, source, administrator)
    monkeypatch.setattr(dashboard, "ORPHAN_AFTER", timedelta(seconds=-60))  # every file counts

    report = dashboard.measure_storage()

    assert report.orphans["objects"] == 0
    assert set(report.by_album) == {str(target.pk)}


# --- Who may --------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_only_an_administrator_is_offered_the_undo_and_may_make_it(
    client: Client, uploader: Resident, administrator: Resident, make_resident: Callable[..., Resident]
) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    _item(source, "a.jpg", jpeg_bytes(), uploader)
    job = _merge(target, source, administrator)
    url = reverse("photo_album:undo_merge", args=[job.pk])
    page_url = reverse("photo_album:detail", args=[target.pk])

    client.force_login(make_resident(email="foto2@gahk.dk", roles=(Role.FOTO,)))
    assert "Fortryd fletning" not in client.get(page_url).content.decode()
    assert client.get(url).status_code == 403
    assert client.post(url).status_code == 403
    assert not Album.objects.filter(pk=source.pk).exists()

    client.force_login(administrator)
    page = client.get(page_url).content.decode()
    assert f'href="{url}">Fortryd fletning</a>' in page
    assert "Flettet ind her: <strong>Sommerfest 2</strong>" in page
    confirm = client.get(url).content.decode()
    assert "<h1>Fortryd fletningen af Sommerfest 2 ind i Sommerfest</h1>" in confirm
    assert "Sommerfest 2 genskabes med sit navn, sine tags og sin adresse." in confirm
    assert "1 medie flyttes tilbage, også dem i papirkurven." in confirm
    assert Album.objects.filter(pk=source.pk).exists() is False  # nothing yet

    response = client.post(url, follow=True)

    assert response.redirect_chain == [(reverse("photo_album:detail", args=[source.pk]), 302)]
    assert (
        "Fletningen af Sommerfest 2 er fortrudt: 1 album genskabt, 1 medie flyttet tilbage."
        in response.content.decode()
    )
    assert "Fortryd fletning" not in client.get(page_url).content.decode()


# --- Twice ----------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_merge_is_undone_once(client: Client, uploader: Resident, administrator: Resident) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    _item(source, "a.jpg", jpeg_bytes(), uploader)
    job = _merge(target, source, administrator)
    merge.undo(job, by=administrator)

    with pytest.raises(ValidationError, match="allerede fortrudt"):
        merge.undo(job, by=administrator)  # the row in memory still says READY: it is read again, locked

    client.force_login(administrator)
    response = client.post(reverse("photo_album:undo_merge", args=[job.pk]), follow=True)
    assert "Fletningen er allerede fortrudt." in response.content.decode()
    assert Album.objects.filter(name="Sommerfest 2").count() == 1
    assert Media.objects.count() == 1


# --- What happened since --------------------------------------------------------------------------


@pytest.mark.django_db
def test_changes_since_the_merge_are_kept(
    uploader: Resident, administrator: Resident, django_capture_on_commit_callbacks: Callable[..., Any]
) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    night = Album.objects.create(folder="2014", name="Nat", parent=source)
    gone_album = Album.objects.create(folder="2014", name="Morgen", parent=source)
    same = jpeg_bytes()
    there = _item(target, "a.jpg", same, uploader)
    _item(source, "a.jpg", same, uploader)
    edited = _item(source, "b.jpg", jpeg_bytes(), uploader)
    binned_since = _item(source, "c.jpg", jpeg_bytes(), uploader)
    deleted_since = _item(source, "d.jpg", jpeg_bytes(), uploader)
    job = _merge(target, source, administrator)

    added_since = _item(target, "e.jpg", jpeg_bytes(), uploader)
    under_night = Album.objects.create(folder="2014", name="Efterfest", parent=night)
    Media.objects.filter(pk=edited.pk).update(title="Ny titel")
    edited.tags.add(Tag.objects.create(name="ny"))
    Media.objects.filter(pk=binned_since.pk).update(deleted_at=timezone.now())
    deleted_since.delete()
    gone_album.delete()
    there.tags.add(Tag.objects.create(name="senere"))

    result = merge.undo(job, by=administrator)

    assert (result.moved_back, result.media_gone, result.albums_moved_back, result.albums_gone) == (
        2,
        1,
        1,
        1,
    )
    assert set(Media.objects.filter(album=source).values_list("pk", flat=True)) == {
        edited.pk,
        binned_since.pk,
        Media.objects.get(album=source, filename="a.jpg").pk,
    }
    assert set(target.media.values_list("pk", flat=True)) == {there.pk, added_since.pk}
    edited.refresh_from_db()
    assert edited.title == "Ny titel" and {tag.name for tag in edited.tags.all()} == {"ny"}
    assert Media.objects.get(pk=binned_since.pk).deleted_at is not None
    assert {tag.name for tag in there.tags.all()} == {"senere"}
    night.refresh_from_db()
    under_night.refresh_from_db()
    assert (night.parent_id, night.path) == (source.pk, f"/{source.pk}/{night.pk}/")
    assert (under_night.path, under_night.depth) == (f"/{source.pk}/{night.pk}/{under_night.pk}/", 2)
    assert merge.describe_undo(job.__class__.objects.get(pk=job.pk).result["undo"]) == (
        "1 album genskabt, 2 medier flyttet tilbage, 1 dublet genskabt, 1 underalbum flyttet tilbage, "
        "1 medie var slettet siden, 1 underalbum var slettet siden"
    )


@pytest.mark.django_db
def test_an_album_since_given_the_merged_albums_name_must_be_renamed_first(administrator: Resident) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    job = _merge(target, source, administrator)
    clash = Album.objects.create(folder="2014", name="sommerfest 2")

    with pytest.raises(ValidationError, match="Omdøb det først, så Sommerfest 2 kan genskabes"):
        merge.undo(job, by=administrator)

    clash.name = "Sommerfest 3"
    clash.save()
    merge.undo(job, by=administrator)
    assert Album.objects.get(pk=source.pk).name == "Sommerfest 2"


@pytest.mark.django_db
def test_a_locked_album_is_not_changed_by_an_undo(administrator: Resident) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    job = _merge(target, source, administrator)
    target.manually_locked_at = timezone.now()
    target.save(update_fields=["manually_locked_at"])

    with pytest.raises(ValidationError, match=r"Sommerfest er låst\. Lås det op, før fletningen fortrydes\."):
        merge.undo(job, by=administrator)


@pytest.mark.django_db
def test_a_later_merge_of_the_same_albums_is_undone_first(
    uploader: Resident, administrator: Resident
) -> None:
    first = Album.objects.create(folder="2014", name="A")
    second = Album.objects.create(folder="2014", name="B")
    third = Album.objects.create(folder="2014", name="C")
    elsewhere, beside = (
        Album.objects.create(folder="2014", name="D"),
        Album.objects.create(folder="2014", name="E"),
    )
    in_first = _item(first, "a.jpg", jpeg_bytes(), uploader)
    in_second = _item(second, "b.jpg", jpeg_bytes(), uploader)
    a_into_b = _merge(second, first, administrator)
    b_into_c = _merge(third, second, administrator)  # deletes B, which A was merged into
    _merge(beside, elsewhere, administrator)  # other albums: no matter

    a_into_b.refresh_from_db()
    assert (a_into_b.target_id, a_into_b.target_pk) == (None, second.pk)  # its record survived
    with pytest.raises(ValidationError, match="Fortryd først den senere fletning af B ind i C"):
        merge.undo(a_into_b, by=administrator)

    merge.undo(b_into_c, by=administrator)
    a_into_b.refresh_from_db()
    assert a_into_b.target_id == second.pk  # B is back, under its own key
    merge.undo(a_into_b, by=administrator)

    assert Media.objects.get(pk=in_first.pk).album_id == first.pk
    assert Media.objects.get(pk=in_second.pk).album_id == second.pk
    assert not third.media.exists()


@pytest.mark.django_db
def test_an_undo_that_fails_halfway_changes_nothing(
    uploader: Resident, administrator: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    source = Album.objects.create(folder="2014", name="Sommerfest 2")
    same = jpeg_bytes()
    _item(target, "a.jpg", same, uploader)
    _item(source, "a.jpg", same, uploader)
    _item(source, "b.jpg", jpeg_bytes(), uploader)
    job = _merge(target, source, administrator)
    after_merge = _state()

    def fail(entry: dict[str, Any]) -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(merge, "_restore_duplicate", fail)  # after the albums are back
    with pytest.raises(RuntimeError):
        merge.undo(job, by=administrator)

    assert _state() == after_merge
    job.refresh_from_db()
    assert job.state == AlbumMergeState.READY and job.undo_record


@pytest.mark.django_db
def test_a_merge_made_before_undo_existed_cannot_be_undone(administrator: Resident) -> None:
    target = Album.objects.create(folder="2014", name="Sommerfest")
    job = AlbumMerge.objects.create(
        target=target,
        target_pk=target.pk,
        source_path="Sommerfest 2",
        requested_by=administrator,
        state=AlbumMergeState.READY,
        completed_at=timezone.now(),
    )

    with pytest.raises(ValidationError, match="blev lavet, før fletninger kunne fortrydes"):
        merge.undo(job, by=administrator)
    assert list(merge.undoable_merges(target)) == []
