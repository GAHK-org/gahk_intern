"""Tying uploaded images to the post that embeds them.

The problem: the compose toolbar uploads an image and inserts `![alt](/media/opslag/…)` into a
textarea, so the *reference* lives inside Markdown text, not in a foreign key — and the post may not
exist yet when the upload happens. Left alone, that means nothing ever knows which files are still
in use, and deleting a post leaves its pictures readable at their /media/ URLs forever (media is
public by URL in every environment; see config/urls.py).

The fix is to turn the textual reference back into a real FK at save time, by parsing the body.
Everything good follows from that:

  * Deleting a post deletes its images, as a *database* property (CASCADE + the post_delete receiver
    on NoticeImage) — including under a *bulk* queryset delete, which never calls Model.delete().
  * Editing a post to remove an image releases that row, and the nightly sweep collects it after a
    day's grace (so removing and immediately re-adding an image cannot lose the file).
  * An upload nobody ever referenced is `notice_id IS NULL` — one exact, indexed query.

The alternative — scanning every post body for each image's URL, the way CmsImageAdmin.usage does —
was rejected: it is O(images × posts) with a `LIKE '%…%'` no index can serve, and it can never be
exact, because a URL inside a fenced code block looks like a reference. That leaves a choice between
leaking files forever and occasionally deleting a live image. `core.markdown.extract_image_names`
walks the token stream instead, so a code sample is correctly not a reference.

The one place a body search IS used is narrow: when an image is about to lose its owner (edited
out, its post deleted, or found unclaimed by the sweep), `hand_off` looks for another live opslag
that embeds it — O(released images), pre-filtered by LIKE and confirmed by the same token walk. One
FK per image cannot say "two posts show this", and without that check the image was deleted from
under the second post (NET-124).
"""

from collections.abc import Iterable

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils.encoding import filepath_to_uri

from core.markdown import extract_image_names

from .models import Notice, NoticeImage


@transaction.atomic
def sync_images(notice: Notice) -> None:
    """Claim the images `notice` references, and release the ones it no longer does.

    Call after every create and every edit.
    """
    names = extract_image_names(notice.body)

    # Claim. Two filters, both load-bearing:
    #   uploaded_by=author — you cannot claim (and so cannot later destroy) somebody else's upload
    #                        by pasting its URL into your own post.
    #   unclaimed OR already ours — referencing another post's image never steals it. The picture
    #                        still renders; it just stays owned by the post that uploaded it.
    if names:
        NoticeImage.objects.filter(file__in=names, uploaded_by_id=notice.author_id).filter(
            Q(notice__isnull=True) | Q(notice=notice)
        ).update(notice=notice)

    # Release anything this post used to reference and no longer does. Scoped to `notice.images`, so
    # editing post B can never touch post A's pictures. A released image that another opslag still
    # embeds is handed to that opslag rather than orphaned (NET-124); the rest wait for the sweep,
    # which deletes them a day later — what makes "removed it, then changed my mind" non-destructive.
    stale = notice.images.all()
    if names:
        stale = stale.exclude(file__in=names)
    hand_off(stale, leaving={notice.pk})
    stale.update(notice=None)  # whatever no other post took (the queryset re-evaluates)


def _body_needles(name: str) -> Q:
    """A cheap pre-filter for bodies that might embed `name`: as stored, and as the URL the toolbar
    inserts (percent-encoded — see core.markdown.extract_image_names). Confirmed by the token walk."""
    needles = {name, filepath_to_uri(name)}
    q = Q()
    for needle in needles:
        q |= Q(body__contains=needle)
    return q


def referencing_notice(image: NoticeImage, *, exclude: Iterable[int] = ()) -> Notice | None:
    """A live opslag, other than those in `exclude`, whose body embeds `image` — preferring one by the
    resident who uploaded it, then the oldest. None if nothing else shows it."""
    name = image.file.name
    if not name:
        return None
    candidates = (
        Notice.objects.filter(_body_needles(name))
        .exclude(pk__in=list(exclude))
        .order_by("created_at", "pk")
        .only("pk", "author_id", "body")
    )
    found = [n for n in candidates if name in extract_image_names(n.body)]
    for n in found:
        if n.author_id == image.uploaded_by_id:
            return n
    return found[0] if found else None


def hand_off(images: QuerySet[NoticeImage], *, leaving: Iterable[int]) -> None:
    """Give each of `images` to another live opslag that still embeds it, if there is one; leave the
    rest exactly as they are for the caller (released by an edit, cascaded by a delete, swept).
    `leaving` are the posts that no longer show them — edited out, or about to be deleted.

    An image is not one post's private property once a second post embeds it: the picture renders
    wherever its URL appears, and only the FK decides whether the file survives. So before letting
    go, look for another live opslag that still shows it and give it to that one — otherwise the
    sweep (or the CASCADE, on delete) removes a picture another post is displaying (NET-124). Only
    the images actually being released are scanned, so the body search stays small.
    """
    leaving = set(leaving)
    for image in images.select_related(None).only("pk", "file", "uploaded_by_id"):
        target = referencing_notice(image, exclude=leaving)
        if target is not None:
            NoticeImage.objects.filter(pk=image.pk).update(notice=target)
