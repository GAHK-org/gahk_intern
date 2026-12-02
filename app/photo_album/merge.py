"""Merging one album into another in the same folder — an administrator's tool.

Everything in `source` — its media, its sub-albums, its tags — moves to `target`, and `source` goes;
`target` keeps its name, its place and its address. Any album of the folder can be merged into any
other, root or sub-album, but not into one of its own sub-albums: merged into its own root, a
sub-album is flattened into it. A sub-album of `source` moves under `target` whole, at whatever depth
that puts it (MAX_ALBUM_DEPTH permitting), unless `target` has one of the same name, which the two
are then merged into in the same way, all the way down.

An item `target` already holds is not kept twice. It is a duplicate only if the originals are the
same byte for byte — the hash finds the candidates, the bytes decide — and, when both copies have an
AppleDouble sidecar, the sidecars are too: two sidecars that differ are two records of the file, two
dates, and both copies stay. When only one has a sidecar, the copy that stays gets it. The copy that
stays is the one that shows — live over binned, approved over awaiting approval over rejected, then
the one in `target` — and it takes the other's tags, views and days on the dashboard.

Reading the files is the slow part, so it comes first and outside any transaction (`compare`). The
merge proper (`apply`) is one transaction that only changes rows. A worker runs it
(tasks.process_album_merge): two albums of one event imported twice is every original read twice.

The worker's merge records what it changes in the merge's `undo_record`, in the same transaction, so
that for UNDO_WINDOW an administrator can undo it (`undo`): the albums it deleted come back under
their own keys, and what moved goes back. The files of the copies not kept stay in the bucket until
then, for the copies to come back too (tasks.expire_album_merge_undos deletes them after).

Moved items keep their storage keys (models._media_key), so the album id in a key is the album the
file was first stored in, and nothing in the bucket is copied.
"""

import json
import logging
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, models, transaction
from django.db.models import CharField, F, Max, Value
from django.db.models.fields.files import FieldFile
from django.db.models.fields.json import KeyTransform
from django.db.models.functions import Concat, Substr
from django.utils import timezone

from residents.models import Resident

from .models import (
    MAX_ALBUM_DEPTH,
    MERGE_UNDO_WINDOW,
    Album,
    AlbumDownload,
    AlbumImport,
    AlbumMerge,
    AlbumMergeState,
    DerivativeState,
    FeaturedMedia,
    FileTimeSource,
    Media,
    MediaStatus,
    MediaView,
    Tag,
    locked_album_ids,
)
from .services import Progress, hash_original, no_progress, settle_dates
from .storage import get_photo_album_storage

logger = logging.getLogger(__name__)

_CHUNK = 1024 * 1024
UNDO_WINDOW = MERGE_UNDO_WINDOW
_STATUS_RANK: dict[str, int] = {MediaStatus.APPROVED: 2, MediaStatus.PENDING: 1, MediaStatus.REJECTED: 0}


@dataclass
class MergeResult:
    moved: int = 0  # items moved over
    duplicates: int = 0  # items `target` had already, kept once
    sidecars_kept: int = 0  # of those, the sidecars carried over to the copy that stayed
    albums_merged: int = 0  # sub-albums merged into one of the same name
    albums_moved: int = 0  # sub-albums moved over whole


@dataclass
class Comparison:
    """What `compare` read: the pairs of identical originals, and the sidecars of those items."""

    identical: set[tuple[int, int]] = field(default_factory=set)  # (source item, target item)
    sidecars: dict[str, bytes | None] = field(
        default_factory=dict
    )  # storage key -> bytes, None if unreadable


@dataclass
class MergePlan:
    """What merging `source` into `target` does to the albums, worked out before anything changes."""

    # (album kept, album merged into it and deleted): `target` and `source` first, then the
    # sub-albums of the same name below them, each before its own sub-albums.
    pairs: list[tuple[Album, Album]] = field(default_factory=list)
    # (sub-album of a merged album with no namesake, the kept album it moves under, whole).
    moves: list[tuple[Album, Album]] = field(default_factory=list)


def plan(target: Album, source: Album) -> MergePlan:
    """How `source` would be merged into `target`. Raises ValidationError if it cannot be."""
    if target.pk == source.pk:
        raise ValidationError("Et album kan ikke flettes ind i sig selv.")
    if target.folder != source.folder:
        raise ValidationError("Kun albummer i samme mappe kan flettes.")
    if source.pk in target.ancestor_ids:
        raise ValidationError(f"{source.name} kan ikke flettes ind i et af sine egne underalbummer.")
    if target.is_locked() or source.is_locked():
        raise ValidationError("Begge albummer skal være låst op, før de kan flettes.")
    result = MergePlan()
    _plan(target, source, source, result)
    for pair in result.pairs[1:]:
        for album in pair:
            if album.is_locked():
                raise ValidationError(
                    f"Underalbummet {album.name} er låst. Lås det op, før albummerne flettes."
                )
    for child, under in result.moves:
        deepest = child.subtree().aggregate(deepest=Max("depth"))["deepest"]
        if deepest + under.depth + 1 - child.depth > MAX_ALBUM_DEPTH:
            raise ValidationError(
                f"Underalbummet {child.name} ville komme til at ligge for dybt: "
                f"albummer kan højst ligge {MAX_ALBUM_DEPTH + 1} niveauer dybt."
            )
    return result


def _plan(target: Album, source: Album, top: Album, result: MergePlan) -> None:
    result.pairs.append((target, source))
    # Lower-cased as the database's unique constraint on sibling names is (models.Album.Meta). Never
    # `top`, the album being merged: merged into the album above it, it is one of its sub-albums.
    by_name = {child.name.lower(): child for child in target.children.exclude(pk=top.pk)}
    for child in source.children.order_by("pk"):
        if (match := by_name.get(child.name.lower())) is not None:
            _plan(match, child, top, result)
        else:
            result.moves.append((child, target))


def label(album: Album) -> str:
    """An album by its names from the folder down — "Sommerfest › Lørdag" — which tells it from the
    album it is merged into even when the two share a name."""
    return " › ".join(album.display_path())


@dataclass
class Candidate:
    album: Album
    path: list[str]  # its names from the folder down: ["Sommerfest", "Lørdag"]
    locked: bool


def merge_targets(album: Album) -> list[Candidate]:
    """The albums `album` could be merged into: the others in its folder, but not its own sub-albums.

    Two queries whatever the folder holds: its albums, and their lock states all at once.
    """
    albums = list(Album.objects.filter(folder=album.folder))
    excluded = {other.pk for other in albums if other.path.startswith(album.path)}
    if all(other.pk in excluded for other in albums):
        return []
    names = {other.pk: other.name for other in albums}
    locked = locked_album_ids(albums)
    candidates = [
        Candidate(other, [names[pk] for pk in [*other.ancestor_ids, other.pk]], other.pk in locked)
        for other in albums
        if other.pk not in excluded
    ]
    return sorted(candidates, key=lambda candidate: [name.lower() for name in candidate.path])


def request_merge(target: Album, source: Album, *, by: Resident) -> AlbumMerge:
    """Queue the merge of `source` into `target`, once the transaction commits. Raises
    ValidationError for albums that cannot be merged, or while another merge in the folder runs."""
    plan(target, source)
    if AlbumMerge.objects.filter(state__in=AlbumMerge.ACTIVE_STATES, target__folder=target.folder).exists():
        raise ValidationError(
            f"Der er allerede en fletning i gang i mappen {target.folder}. Vent, til den er færdig."
        )
    job = AlbumMerge.objects.create(
        target=target, target_pk=target.pk, source=source, source_path=label(source), requested_by=by
    )
    from .tasks import process_album_merge

    def enqueue() -> None:
        result = process_album_merge.delay(job.pk)
        AlbumMerge.objects.filter(pk=job.pk).update(task_id=result.id)

    transaction.on_commit(enqueue)
    return job


def merge_albums(
    target: Album, source: Album, progress: Progress = no_progress, *, job: AlbumMerge | None = None
) -> MergeResult:
    """Merge `source` into `target`. Raises ValidationError for albums that cannot be merged.

    With `job`, the merge is recorded on it as done, in its own transaction, and can be undone."""
    return apply(target, source, compare(plan(target, source).pairs, progress), job=job)


# --- Reading the files ------------------------------------------------------------------------


def compare(pairs: list[tuple[Album, Album]], progress: Progress = no_progress) -> Comparison:
    """Find which items of each source album are identical to items of its target album.

    An original that was never hashed is hashed now (and keeps it); one that cannot be read is no
    one's duplicate, so it is simply moved.
    """
    comparison = Comparison()
    work = [(list(target.media.all()), list(source.media.order_by("pk"))) for target, source in pairs]
    total, done = sum(len(source_items) for _, source_items in work), 0
    for target_items, source_items in work:
        for item in [*target_items, *source_items]:
            if not item.sha256 and item.original:
                try:
                    hash_original(item)
                except OSError:
                    pass
        by_hash: dict[str, list[Media]] = defaultdict(list)
        for item in target_items:
            if item.sha256:
                by_hash[item.sha256].append(item)
        for item in source_items:
            for candidate in by_hash.get(item.sha256, []) if item.sha256 else []:
                if _same_stored_bytes(item.original, candidate.original):
                    comparison.identical.add((item.pk, candidate.pk))
                    for each in (item, candidate):
                        if (name := each.sidecar.name) and name not in comparison.sidecars:
                            comparison.sidecars[name] = _read(each.sidecar)
            done += 1
            progress("Sammenligner filer", done, total)
    return comparison


def _same_stored_bytes(first: FieldFile, second: FieldFile) -> bool:
    try:
        with first.open("rb") as one, second.open("rb") as other:
            while True:
                chunk = _read_up_to(one, _CHUNK)
                if chunk != _read_up_to(other, _CHUNK):
                    return False
                if not chunk:
                    return True
    except OSError:
        logger.warning("Could not compare %s with %s", first.name, second.name, exc_info=True)
        return False


def _read_up_to(stored: FieldFile, size: int) -> bytes:
    """`size` bytes, or what is left: a read may return fewer before the end."""
    data = stored.read(size)
    while data and len(data) < size and (more := stored.read(size - len(data))):
        data += more
    return data


def _read(stored: FieldFile) -> bytes | None:
    try:
        with stored.open("rb") as opened:
            return bytes(opened.read())
    except OSError:
        logger.warning("Could not read %s", stored.name, exc_info=True)
        return None


# --- Merging ----------------------------------------------------------------------------------


def apply(
    target: Album, source: Album, comparison: Comparison, *, job: AlbumMerge | None = None
) -> MergeResult:
    """Merge `source` into `target` in one transaction, with what `compare` found out.

    The albums are planned again, locked: anything may have changed while the files were read. An
    item or a sub-album that arrived meanwhile was not compared, so it is moved as it is.

    With `job`, what changes is recorded on it (`undo_record`), in the same transaction, and the
    files of the copies not kept stay until the merge can no longer be undone. Without, there is
    nothing to undo it from, and they are deleted once the transaction has committed.
    """
    result = MergeResult()
    record = Record() if job is not None else None
    unused: list[str] = []
    with transaction.atomic():
        albums = {
            album.pk: album
            for album in Album.objects.select_for_update().filter(pk__in=[target.pk, source.pk])
        }
        if len(albums) < 2:
            raise ValidationError("Et af albummerne findes ikke længere.")
        target, source = albums[target.pk], albums[source.pk]
        merge_plan = plan(target, source)
        if record is not None:
            record.note_plan(merge_plan)
        # Out of the way of the sub-albums moving in beside them until they are deleted below — the
        # one merged into its own parent above all — under a name no album can have ("/").
        for _, merged in merge_plan.pairs:
            Album.objects.filter(pk=merged.pk).update(name=f"/fletning/{merged.pk}")
        for kept, merged in merge_plan.pairs:
            _merge_media(kept, merged, comparison, result, unused, record)
        for album, under in merge_plan.moves:
            _move(album, under=under)
        for kept, merged in merge_plan.pairs:
            if record is not None:
                record.note_album_links(kept, merged)
            kept.tags.add(*merged.tags.all())
            AlbumDownload.objects.filter(album=merged).update(album=kept)
            # An import's albums are what its status page lists, and what tells the import script
            # which albums it made: it made this one too, now.
            for album_import in AlbumImport.objects.filter(album_ids__contains=[merged.pk]):
                album_import.album_ids = list(
                    dict.fromkeys(kept.pk if pk == merged.pk else pk for pk in album_import.album_ids)
                )
                album_import.save(update_fields=["album_ids"])
        for _, merged in reversed(merge_plan.pairs):  # each after its own sub-albums
            merged.delete()
        result.albums_merged, result.albums_moved = len(merge_plan.pairs) - 1, len(merge_plan.moves)
        settle_dates(target)
        if job is not None and record is not None:
            record.held_files = unused
            AlbumMerge.objects.filter(pk=job.pk).update(
                state=AlbumMergeState.READY,
                result=asdict(result),
                undo_record=record.to_json(),
                target_pk=target.pk,
                error="",
                completed_at=timezone.now(),
            )
        else:
            transaction.on_commit(lambda: _delete_stored(unused))
    return result


def _move(album: Album, *, under: Album) -> None:
    """Move `album` and its subtree under `under`: their paths and depths, nothing else."""
    old, new, deeper = album.path, f"{under.path}{album.pk}/", under.depth + 1 - album.depth
    Album.objects.filter(pk=album.pk).update(parent=under)
    Album.objects.filter(path__startswith=old).update(
        path=Concat(Value(new), Substr("path", len(old) + 1), output_field=CharField()),
        depth=F("depth") + deeper,
    )


def _merge_media(
    target: Album,
    source: Album,
    comparison: Comparison,
    result: MergeResult,
    unused: list[str],
    record: "Record | None" = None,
) -> None:
    # Each of target's items, by its id, mapped to the copy of it kept so far: itself, or a better
    # copy from source that took its place.
    kept: dict[int, Media] = {}
    by_hash: dict[str, list[int]] = defaultdict(list)
    for item in target.media.all():
        kept[item.pk] = item
        if item.sha256:
            by_hash[item.sha256].append(item.pk)
    moved: list[int] = []
    for item in source.media.order_by("pk"):
        match = next(
            (
                pk
                for pk in (by_hash.get(item.sha256, []) if item.sha256 else [])
                if (item.pk, pk) in comparison.identical and _sidecars_agree(item, kept[pk], comparison)
            ),
            None,
        )
        if match is None:
            moved.append(item.pk)
        else:
            kept[match] = _keep_one(kept[match], item, target, result, unused, record)
    if record is not None:
        record.media.extend([pk, source.pk] for pk in moved)
    result.moved += Media.objects.filter(pk__in=moved).update(album=target)


def _sidecars_agree(item: Media, other: Media, comparison: Comparison) -> bool:
    if not item.sidecar or not other.sidecar:
        return True
    mine = comparison.sidecars.get(item.sidecar.name or "")
    theirs = comparison.sidecars.get(other.sidecar.name or "")
    return mine is not None and mine == theirs


def _rank(media: Media) -> tuple[bool, int, bool]:
    return (
        media.deleted_at is None,
        _STATUS_RANK.get(media.status, 0),
        media.derivative_state == DerivativeState.READY,
    )


def _keep_one(
    current: Media,
    item: Media,
    target: Album,
    result: MergeResult,
    unused: list[str],
    record: "Record | None" = None,
) -> Media:
    """Of two identical copies — the one kept so far for an item of `target`, and `item` from the
    source album — keep the better, with what the other had that it did not."""
    keep, drop = (item, current) if _rank(item) > _rank(current) else (current, item)
    if record is not None:
        record.note_duplicate(keep, drop)
    if not keep.sidecar and drop.sidecar:
        keep.sidecar.name = drop.sidecar.name
        if (
            drop.file_time_source == FileTimeSource.SIDECAR
            and keep.file_time_source != FileTimeSource.SIDECAR
        ):
            keep.file_modified_at, keep.file_time_source = drop.file_modified_at, drop.file_time_source
        drop.sidecar.name = ""  # it is the kept copy's now, not one of the files to delete
        result.sidecars_kept += 1
    keep.album = target
    keep.save(update_fields=["album", "sidecar", "file_modified_at", "file_time_source"])
    keep.tags.add(*drop.tags.all())
    _merge_views(keep, drop)
    taken = FeaturedMedia.objects.filter(media=keep).values("date")
    FeaturedMedia.objects.filter(media=drop).exclude(date__in=taken).update(media=keep)
    unused.extend(
        name
        for stored in (drop.original, drop.high_definition, drop.thumbnail, drop.sidecar)
        if (name := stored.name)
    )
    drop.delete()
    result.duplicates += 1
    return keep


def _merge_views(keep: Media, drop: Media) -> None:
    """One resident's views of either copy are their views of the one kept."""
    views = {view.resident_id: view for view in MediaView.objects.filter(media=keep)}
    for view in MediaView.objects.filter(media=drop):
        mine = views.get(view.resident_id)
        if mine is None:
            view.media = keep
            view.save(update_fields=["media"])
            continue
        mine.count += view.count
        mine.first_viewed_at = min(mine.first_viewed_at, view.first_viewed_at)
        mine.last_viewed_at = max(mine.last_viewed_at, view.last_viewed_at)
        mine.save(update_fields=["count", "first_viewed_at", "last_viewed_at"])


def _delete_stored(keys: list[str]) -> None:
    storage = get_photo_album_storage()
    for key in keys:
        try:
            storage.delete(key)
        except Exception:
            logger.warning("Could not delete %s, a duplicate's file, after a merge", key, exc_info=True)


# --- Recording a merge, to undo it ------------------------------------------------------------
#
# Rows are recorded whole, every column as JSON (`_row`), and put back whole (`_insert`), so a column
# added to Media or Album later is recorded and restored with no change here.


class _Encoder(DjangoJSONEncoder):
    """Times to the microsecond: DjangoJSONEncoder keeps milliseconds, and a row put back must be the
    row that was."""

    def default(self, o: Any) -> Any:  # noqa: ANN401
        if isinstance(o, datetime):
            return o.isoformat()
        return super().default(o)


def _row(instance: models.Model) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for column in instance._meta.concrete_fields:
        value = getattr(instance, column.attname)
        values[column.attname] = value.name or "" if isinstance(value, FieldFile) else value
    return json.loads(json.dumps(values, cls=_Encoder))


def _values(model: type[models.Model], row: dict[str, Any]) -> dict[str, Any]:
    columns = {column.attname: column for column in model._meta.concrete_fields}
    return {name: columns[name].to_python(value) for name, value in row.items() if name in columns}


def _insert[M: models.Model](model: type[M], row: dict[str, Any], **changes: Any) -> M:  # noqa: ANN401
    """Put a recorded row back as it was, under its own key: by a plain INSERT, as `save` would
    work out an album's path anew, and `auto_now_add` would date the row today."""
    values = {**_values(model, row), **changes}
    for column in model._meta.concrete_fields:
        # Whoever uploaded, approved or binned it may be gone since; the row keeps no one, then.
        if (
            column.is_relation
            and column.null
            and values.get(column.attname) is not None
            and column.related_model is not None
            and not column.related_model._default_manager.filter(pk=values[column.attname]).exists()
        ):
            values[column.attname] = None
    instance = model(**values)
    model._default_manager.bulk_create([instance])
    stamped = {
        column.attname: values[column.attname]
        for column in model._meta.concrete_fields
        if getattr(column, "auto_now_add", False) or getattr(column, "auto_now", False)
    }
    if stamped:
        model._default_manager.filter(pk=instance.pk).update(**stamped)
    return instance


def _view(view: MediaView) -> dict[str, Any]:
    return {
        "pk": view.pk,
        "resident_id": view.resident_id,
        "count": view.count,
        "first_viewed_at": view.first_viewed_at.isoformat(),
        "last_viewed_at": view.last_viewed_at.isoformat(),
    }


def _moment(value: str) -> datetime:
    return datetime.fromisoformat(value)


@dataclass
class Record:
    """What one merge changed, enough to put it all back (`undo`). Stored as JSON on the merge."""

    # Every album the merge deleted, whole, with its tags: the album merged first, then its
    # sub-albums merged into one of the same name, each before its own.
    albums: list[dict[str, Any]] = field(default_factory=list)
    # (kept album, album merged into it): as `MergePlan.pairs`, by key.
    pairs: list[list[int]] = field(default_factory=list)
    # (sub-album moved whole, the merged album it was under).
    moves: list[list[int]] = field(default_factory=list)
    # (item moved, the album it was in), for the items that were not duplicates.
    media: list[list[int]] = field(default_factory=list)
    # Each duplicate dropped, in the order they were: the row, its tags, views and dashboard days,
    # and what the copy kept had before it took them over.
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    # Kept album -> the tags it got from the album merged into it (it did not have them before).
    album_tags: dict[str, list[int]] = field(default_factory=dict)
    # Download -> the album it was of; import -> the albums it listed before.
    downloads: dict[str, int] = field(default_factory=dict)
    imports: dict[str, list[int]] = field(default_factory=dict)
    # Every album the merge touched, and the parent of the album merged: a later merge of any of
    # them has to be undone before this one can be.
    involved: list[int] = field(default_factory=list)
    # The files of the duplicates dropped, kept in the bucket while the merge can be undone.
    held_files: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"version": 1, **asdict(self)}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Record":
        return cls(**{name: data[name] for name in cls.__dataclass_fields__ if name in data})

    def note_plan(self, merge_plan: MergePlan) -> None:
        involved: set[int] = set()
        for kept, merged in merge_plan.pairs:
            self.pairs.append([kept.pk, merged.pk])
            self.albums.append({"row": _row(merged), "tags": list(merged.tags.values_list("pk", flat=True))})
            involved |= {kept.pk, merged.pk}
        for album, _under in merge_plan.moves:
            self.moves.append([album.pk, album.parent_id or 0])  # always under a merged album
            involved.add(album.pk)
        top = merge_plan.pairs[0][1]
        if top.parent_id is not None:
            involved.add(top.parent_id)
        self.involved = sorted(involved)

    def note_album_links(self, kept: Album, merged: Album) -> None:
        had = set(kept.tags.values_list("pk", flat=True))
        if added := [pk for pk in merged.tags.values_list("pk", flat=True) if pk not in had]:
            self.album_tags[str(kept.pk)] = added
        for pk in AlbumDownload.objects.filter(album=merged).values_list("pk", flat=True):
            self.downloads[str(pk)] = merged.pk
        for album_import in AlbumImport.objects.filter(album_ids__contains=[merged.pk]):
            self.imports.setdefault(str(album_import.pk), list(album_import.album_ids))

    def note_duplicate(self, keep: Media, drop: Media) -> None:
        """Before `_keep_one` changes anything: the copy dropped, and the one kept as it was."""
        kept_tags = set(keep.tags.values_list("pk", flat=True))
        kept_views = {view.resident_id: view for view in MediaView.objects.filter(media=keep)}
        taken = set(FeaturedMedia.objects.filter(media=keep).values_list("date", flat=True))
        self.duplicates.append(
            {
                "row": _row(drop),
                "tags": list(drop.tags.values_list("pk", flat=True)),
                "views": [
                    {
                        **_view(view),
                        # The view of the copy kept it was added to, as it was; or none, and then
                        # this row itself moved over.
                        "into": _view(kept_views[view.resident_id])
                        if view.resident_id in kept_views
                        else None,
                    }
                    for view in MediaView.objects.filter(media=drop)
                ],
                "featured": [
                    {"pk": pk, "date": day.isoformat(), "position": position, "moved": day not in taken}
                    for pk, day, position in FeaturedMedia.objects.filter(media=drop).values_list(
                        "pk", "date", "position"
                    )
                ],
                "kept": {
                    "pk": keep.pk,
                    "album_id": keep.album_id,
                    "sidecar": keep.sidecar.name or "",
                    "file_modified_at": keep.file_modified_at.isoformat() if keep.file_modified_at else None,
                    "file_time_source": keep.file_time_source,
                    "tags_added": [
                        pk for pk in drop.tags.values_list("pk", flat=True) if pk not in kept_tags
                    ],
                },
            }
        )


# --- Telling about it -------------------------------------------------------------------------


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def contents(album: Album) -> str:
    """'12 medier og 2 underalbummer', counting everything below it; the bin's items too, as they
    move as well."""
    media = Media.objects.filter(album__path__startswith=album.path).count()
    albums = Album.objects.filter(path__startswith=album.path).count() - 1
    if not media and not albums:
        return "Tomt"
    parts = [_count(media, "medie", "medier")] if media else []
    if albums:
        parts.append(_count(albums, "underalbum", "underalbummer"))
    return " og ".join(parts)


def describe(result: dict[str, int]) -> str:
    """'12 medier flyttet hertil, 3 dubletter gemt én gang, 1 sidecar-fil bevaret, …'"""
    parts = [f"{_count(result.get('moved', 0), 'medie', 'medier')} flyttet hertil"]
    if duplicates := result.get("duplicates", 0):
        parts.append(f"{_count(duplicates, 'dublet', 'dubletter')} gemt én gang")
    if sidecars := result.get("sidecars_kept", 0):
        parts.append(f"{_count(sidecars, 'sidecar-fil', 'sidecar-filer')} bevaret")
    if merged := result.get("albums_merged", 0):
        parts.append(f"{_count(merged, 'underalbum', 'underalbummer')} flettet med et af samme navn")
    if moved := result.get("albums_moved", 0):
        parts.append(f"{_count(moved, 'underalbum', 'underalbummer')} flyttet hertil")
    return ", ".join(parts)


# --- Undoing a merge --------------------------------------------------------------------------


@dataclass
class UndoResult:
    albums_restored: int = 0  # albums the merge had deleted, back under their own keys
    moved_back: int = 0  # items moved back to the album they came from
    duplicates_restored: int = 0  # copies the merge had dropped, back
    albums_moved_back: int = 0  # sub-albums moved back under the album they came from
    media_gone: int = 0  # items the merge moved, deleted for good since
    albums_gone: int = 0  # sub-albums the merge moved, deleted since


def undo_deadline(job: AlbumMerge) -> datetime | None:
    """The last moment the merge can be undone."""
    return job.completed_at + UNDO_WINDOW if job.completed_at is not None else None


def can_undo_q() -> models.Q:
    """Merges done and recorded, and not undone or expired yet — given they are recent enough."""
    return models.Q(state=AlbumMergeState.READY) & ~models.Q(undo_record={})


def undoable_merges(album: Album) -> "models.QuerySet[AlbumMerge]":
    """The merges into `album` that can still be undone, newest first — the order they must be."""
    return AlbumMerge.objects.filter(
        can_undo_q(), target=album, completed_at__gte=timezone.now() - UNDO_WINDOW
    ).order_by("-completed_at", "-pk")


def _day(moment: datetime) -> str:
    return f"{timezone.localtime(moment):%d.%m.%Y}"


def _check_can_undo(job: AlbumMerge, now: datetime) -> None:
    if job.state == AlbumMergeState.UNDONE:
        raise ValidationError("Fletningen er allerede fortrudt.")
    if job.state != AlbumMergeState.READY:
        raise ValidationError("Kun en gennemført fletning kan fortrydes.")
    deadline = undo_deadline(job)
    if deadline is None or now > deadline:
        raise ValidationError(
            f"En fletning kan kun fortrydes i {UNDO_WINDOW.days} dage. "
            f"Fristen for denne udløb {_day(deadline) if deadline else 'for længe siden'}."
        )
    if not job.undo_record:
        raise ValidationError(
            "Fletningen kan ikke fortrydes: den blev lavet, før fletninger kunne fortrydes."
        )


def _involved(job: AlbumMerge, recorded: list[int] | None) -> set[int]:
    return {pk for pk in [*(recorded or []), job.target_pk, job.source_id] if pk is not None}


def _check_later_merges(job: AlbumMerge, record: Record) -> None:
    """Newest first: a later merge that touched any of the same albums is undone before this one."""
    mine = set(record.involved) | {job.target_pk}
    later = (
        AlbumMerge.objects.filter(pk__gt=job.pk)
        .exclude(state__in=[AlbumMergeState.FAILED, AlbumMergeState.UNDONE])
        .select_related("target")
        .defer("undo_record")  # only the albums it touched, not all it did
        .annotate(involved=KeyTransform("involved", "undo_record"))
        .order_by("-pk")
    )
    for other in later:
        if not mine & _involved(other, other.involved):
            continue
        if other.is_active:
            raise ValidationError(
                f"{other.source_path} er ved at blive flettet ind i et af albummerne. "
                "Vent, til den fletning er færdig."
            )
        into = label(other.target) if other.target is not None else "et album, der ikke findes længere"
        raise ValidationError(
            f"Fortryd først den senere fletning af {other.source_path} ind i {into}"
            f"{f' (d. {_day(other.completed_at)})' if other.completed_at else ''}: "
            "fletninger fortrydes i omvendt rækkefølge."
        )


def check_undo(job: AlbumMerge) -> Album:
    """Raise ValidationError, saying why in Danish, if `job` cannot be undone now. Returns the album
    it was merged into."""
    _check_can_undo(job, timezone.now())
    record = Record.from_json(job.undo_record)
    _check_later_merges(job, record)  # first: a later merge may be what deleted the album kept
    target = Album.objects.filter(pk=job.target_pk).first() if job.target_pk else None
    if target is None:
        raise ValidationError("Albummet, der blev flettet ind i, findes ikke længere.")
    if AlbumMerge.objects.filter(state__in=AlbumMerge.ACTIVE_STATES, target__folder=target.folder).exists():
        raise ValidationError(f"Der er en fletning i gang i mappen {target.folder}. Vent, til den er færdig.")
    for album in Album.objects.filter(pk__in={kept for kept, _ in record.pairs}).order_by("pk"):
        if album.is_locked():
            raise ValidationError(f"{label(album)} er låst. Lås det op, før fletningen fortrydes.")
    return target


def undo(job: AlbumMerge, *, by: Resident) -> UndoResult:
    """Undo `job`: put back the albums it deleted, under their own keys, and move back what it
    moved, in one transaction. Raises ValidationError, changing nothing, when it cannot be undone.

    What happened since is kept: items added to the kept album stay there, items moved keep their
    edits (titles, tags, approval, the bin) and only change album, and tags added to a copy kept
    stay. Items and sub-albums deleted since are skipped, and counted in the result.
    """
    with transaction.atomic():
        job = AlbumMerge.objects.select_for_update().get(pk=job.pk)  # one undo at a time
        record = Record.from_json(job.undo_record)
        # Locked before they are checked, so nothing changes them in between.
        list(
            Album.objects.select_for_update()
            .filter(pk__in=[job.target_pk, *(kept for kept, _ in record.pairs)])
            .order_by("pk")
        )
        target = check_undo(job)
        result = UndoResult()
        try:
            with transaction.atomic():
                top = _restore(record, result)
        except IntegrityError as exc:
            logger.warning("Could not undo merge %s", job.pk, exc_info=True)
            raise ValidationError(
                "Fletningen kunne ikke fortrydes, fordi et album eller medie er ændret siden, så det "
                "ikke længere passer (fx et underalbum, der har fået samme navn som et andet). "
                "Intet er ændret."
            ) from exc
        settle_dates(target)
        settle_dates(top)
        AlbumMerge.objects.filter(pk=job.pk).update(
            state=AlbumMergeState.UNDONE,
            source=top,
            undone_at=timezone.now(),
            undone_by=by,
            result={**job.result, "undo": asdict(result)},
            undo_record={},  # the files it held are the restored copies' again
        )
    return result


def _restore(record: Record, result: UndoResult) -> Album:
    """Put back what `record` says the merge changed. Returns the album that was merged."""
    recreated = _restore_albums(record, result)
    for child_pk, parent_pk in record.moves:
        child = Album.objects.filter(pk=child_pk).first()
        if child is None:
            result.albums_gone += 1
            continue
        _move(child, under=recreated[parent_pk])
        result.albums_moved_back += 1
    # Backwards, each copy as it was just before: one copy may have been kept over two others.
    for entry in reversed(record.duplicates):
        _restore_duplicate(entry)
        result.duplicates_restored += 1
    by_album: dict[int, list[int]] = defaultdict(list)
    for pk, album_pk in record.media:
        by_album[album_pk].append(pk)
    for album_pk, pks in by_album.items():
        moved = Media.objects.filter(pk__in=pks).update(album_id=album_pk)
        result.moved_back += moved
        result.media_gone += len(pks) - moved
    for kept_pk, tags in record.album_tags.items():
        Album.tags.through.objects.filter(album_id=int(kept_pk), tag_id__in=tags).delete()
    for download_pk, album_pk in record.downloads.items():
        AlbumDownload.objects.filter(pk=int(download_pk)).update(album_id=album_pk)
    for import_pk, album_ids in record.imports.items():
        AlbumImport.objects.filter(pk=int(import_pk)).update(album_ids=album_ids)
    # A merge whose kept album was one of these, deleted by this merge, names it again.
    AlbumMerge.objects.filter(target__isnull=True, target_pk__in=recreated).update(target_id=F("target_pk"))
    return recreated[record.pairs[0][1]]


def _restore_albums(record: Record, result: UndoResult) -> dict[int, Album]:
    """The albums the merge deleted, each under its parent as it is now (a later merge may have
    moved that), parents first."""
    recreated: dict[int, Album] = {}
    for entry in record.albums:
        row = entry["row"]
        parent_id, name = row["parent_id"], row["name"]
        parent = recreated.get(parent_id) if parent_id in recreated else None
        if parent_id is not None and parent is None:
            parent = Album.objects.filter(pk=parent_id).first()
            if parent is None:
                raise ValidationError(f"{name} kan ikke genskabes: albummet, det lå i, findes ikke længere.")
        if parent_id not in recreated:
            siblings = (
                Album.objects.filter(parent_id=parent_id)
                if parent_id is not None
                else Album.objects.filter(folder=row["folder"], parent__isnull=True)
            )
            if clash := siblings.filter(name__iexact=name).first():
                where = f"i {label(parent)}" if parent is not None else f"i mappen {clash.folder}"
                raise ValidationError(
                    f"Der findes nu et andet album ved navn {clash.name} {where}. "
                    f"Omdøb det først, så {name} kan genskabes."
                )
        album = _insert(
            Album,
            row,
            path=f"{parent.path if parent else '/'}{row['id']}/",
            depth=parent.depth + 1 if parent else 0,
            folder=parent.folder if parent else row["folder"],
        )
        album.tags.set(Tag.objects.filter(pk__in=entry["tags"]))
        recreated[album.pk] = album
        result.albums_restored += 1
    return recreated


def _restore_duplicate(entry: dict[str, Any]) -> None:
    row, before = entry["row"], entry["kept"]
    drop = _insert(Media, row)
    drop.tags.set(Tag.objects.filter(pk__in=entry["tags"]))
    keep = Media.objects.filter(pk=before["pk"]).first()
    for view in entry["views"]:
        _restore_view(view, drop, keep)
    for day in entry["featured"]:
        if (
            day["moved"]
            and keep is not None
            and FeaturedMedia.objects.filter(pk=day["pk"], media=keep).update(media=drop)
        ):
            continue
        if not FeaturedMedia.objects.filter(date=day["date"], position=day["position"]).exists():
            FeaturedMedia.objects.create(date=day["date"], position=day["position"], media=drop)
    if keep is None:  # deleted for good since: nothing of it to put back
        return
    keep.tags.remove(*before["tags_added"])
    keep.album_id = before["album_id"]
    keep.sidecar.name = before["sidecar"]
    keep.file_modified_at = _moment(before["file_modified_at"]) if before["file_modified_at"] else None
    keep.file_time_source = before["file_time_source"]
    keep.save(update_fields=["album", "sidecar", "file_modified_at", "file_time_source"])


def _restore_view(view: dict[str, Any], drop: Media, keep: Media | None) -> None:
    """Give a resident's views of the copy dropped back to it, and take them off the copy kept —
    but not the views of the kept copy since the merge."""
    if not Resident.objects.filter(pk=view["resident_id"]).exists():
        return
    into = view["into"]
    current = MediaView.objects.filter(media=keep, resident_id=view["resident_id"]).first() if keep else None
    if current is not None:
        if into is None and current.count <= view["count"]:
            # The row that moved over, not viewed since: it simply goes back.
            current.media = drop
            current.save(update_fields=["media"])
            return
        current.count = max(current.count - view["count"], into["count"] if into else 1)
        if into is not None:
            current.first_viewed_at = _moment(into["first_viewed_at"])
            if current.last_viewed_at <= max(
                _moment(into["last_viewed_at"]), _moment(view["last_viewed_at"])
            ):
                current.last_viewed_at = _moment(into["last_viewed_at"])
        current.save(update_fields=["count", "first_viewed_at", "last_viewed_at"])
    _insert(
        MediaView,
        {
            "media_id": drop.pk,
            "resident_id": view["resident_id"],
            "count": view["count"],
            "first_viewed_at": view["first_viewed_at"],
            "last_viewed_at": view["last_viewed_at"],
        },
    )


def expire_undo(job_pk: int) -> int:
    """Once a merge can no longer be undone, delete the files of the copies it dropped and its
    record. Returns how many files are deleted."""
    with transaction.atomic():
        job = AlbumMerge.objects.select_for_update().filter(pk=job_pk).first()
        deadline = undo_deadline(job) if job is not None else None
        if job is None or job.state != AlbumMergeState.READY or not job.undo_record:
            return 0
        if deadline is None or deadline >= timezone.now():
            return 0
        held = list(job.undo_record.get("held_files", []))
        # Never a file a row points at: a copy put back by hand, say.
        columns = ("original", "high_definition", "thumbnail", "sidecar")
        used = {
            name
            for names in Media.objects.filter(
                models.Q(original__in=held)
                | models.Q(high_definition__in=held)
                | models.Q(thumbnail__in=held)
                | models.Q(sidecar__in=held)
            ).values_list(*columns)
            for name in names
        }
        unused = [key for key in held if key not in used]
        AlbumMerge.objects.filter(pk=job.pk).update(undo_record={})
        transaction.on_commit(lambda: _delete_stored(unused))
    return len(unused)


def held_files() -> dict[str, int | None]:
    """The files kept for merges that can still be undone, and the album (its key) they are
    counted in: the one merged into."""
    held: dict[str, int | None] = {}
    rows = AlbumMerge.objects.filter(state=AlbumMergeState.READY).exclude(undo_record={})
    for target_pk, keys in rows.values_list("target_pk", KeyTransform("held_files", "undo_record")):
        for key in keys or []:
            held[key] = target_pk
    return held


def describe_undo(result: dict[str, int]) -> str:
    """'1 album genskabt, 12 medier flyttet tilbage, 3 dubletter genskabt, 2 medier var slettet siden'"""
    parts = [_count(result.get("albums_restored", 0), "album", "albummer") + " genskabt"]
    parts.append(f"{_count(result.get('moved_back', 0), 'medie', 'medier')} flyttet tilbage")
    if duplicates := result.get("duplicates_restored", 0):
        parts.append(f"{_count(duplicates, 'dublet', 'dubletter')} genskabt")
    if moved := result.get("albums_moved_back", 0):
        parts.append(f"{_count(moved, 'underalbum', 'underalbummer')} flyttet tilbage")
    if gone := result.get("media_gone", 0):
        parts.append(f"{_count(gone, 'medie', 'medier')} var slettet siden")
    if gone_albums := result.get("albums_gone", 0):
        parts.append(f"{_count(gone_albums, 'underalbum', 'underalbummer')} var slettet siden")
    return ", ".join(parts)


def undo_preview(job: AlbumMerge) -> list[str]:
    """What undoing `job` will do, line by line, for the page that asks to confirm it."""
    record = Record.from_json(job.undo_record)
    lines = [
        f"{job.source_path} genskabes med sit navn, sine tags og sin adresse"
        + (
            f", sammen med {_count(len(record.albums) - 1, 'underalbum', 'underalbummer')}, "
            "der var flettet med et af samme navn"
            if len(record.albums) > 1
            else ""
        )
        + "."
    ]
    if record.media:
        lines.append(
            f"{_count(len(record.media), 'medie', 'medier')} flyttes tilbage, også dem i papirkurven."
        )
    if record.duplicates:
        lines.append(
            f"{_count(len(record.duplicates), 'dublet', 'dubletter')}, der blev gemt én gang, genskabes."
        )
    if record.moves:
        lines.append(f"{_count(len(record.moves), 'underalbum', 'underalbummer')} flyttes tilbage.")
    lines.append(
        "Medier og underalbummer, der er kommet til siden fletningen, bliver, hvor de er. Ændringer af "
        "de flyttede medier (titler, tags, godkendelse, papirkurv) beholdes."
    )
    return lines
