"""Searching Den Hurtige: messages and replies, live and archived, in the channels a reader may open.

Used by the site-wide search (search.sources.den_hurtige) and by the archive page's own search box
(views.archive). Both hand in the channels to look in, already narrowed to what the reader may open
(channels.visible, which is also what keeps the kitchen account to its own channel); nothing in here
decides access, so neither caller can be widened by accident.

Every word of the query must match, either in the text or as the author's name, the way the board's
search reads (opslagstavle.search) minus its Danish stemming: these are one-line chat messages, and a
substring already finds "cykel" in "cykellygte". Migration 0011 puts a trigram index under both texts
on Postgres, so the substring match stays fast on a table that only ever grows.

A hit jumps to its message: the channel's feed with the thread panel open on it (`?traad=`), the same
link a reply notification uses, so it works whether the message is still live or long archived.
Tombstones (deleted messages) are never hits; replies under them still are, since they were kept.
"""

from dataclasses import dataclass
from datetime import datetime

from django.db.models import Q, QuerySet
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from residents.models import Resident
from search.sources import Hit, Query
from search.text import excerpt

from . import channels
from .channels import Channel
from .models import QuickComment, QuickPost

# Like the board's search: shorter words match nearly everything and cannot use the trigram index.
MIN_TERM = 2
MAX_TERMS = 6


def terms(text: str) -> list[str]:
    return [word for word in text.split() if len(word) >= MIN_TERM][:MAX_TERMS]


@dataclass(frozen=True)
class Match:
    post: QuickPost
    comment: QuickComment | None  # the reply that matched, or None when the message itself did

    @property
    def created_at(self) -> datetime:
        return (self.comment or self.post).created_at


def _authors(word: str) -> list[int]:
    # A list rather than a join, as in opslagstavle.search: an OR across a join stops Postgres
    # combining the trigram index with the author index.
    return list(
        Resident.objects.filter(Q(first_name__icontains=word) | Q(last_name__icontains=word)).values_list(
            "pk", flat=True
        )[:200]
    )


def _matching(qs: QuerySet, words: list[str]) -> QuerySet:
    for word in words:
        match = Q(content__icontains=word)
        if authors := _authors(word):
            match |= Q(author_id__in=authors)
        qs = qs.filter(match)
    return qs


def search(text: str, within: list[Channel], limit: int) -> tuple[list[Match], bool]:
    """Up to `limit` matches in the channels `within`, newest first, and whether there are more."""
    words = terms(text)
    slugs = [channel.slug for channel in within]
    if not words or not slugs:
        return [], False
    posts = _matching(
        QuickPost.objects.filter(channel__in=slugs, deleted_at__isnull=True).select_related("author"), words
    ).order_by("-created_at", "-pk")[: limit + 1]
    replies = _matching(
        QuickComment.objects.filter(post__channel__in=slugs).select_related("author", "post"), words
    ).order_by("-created_at", "-pk")[: limit + 1]
    found = [Match(post, None) for post in posts] + [Match(reply.post, reply) for reply in replies]
    found.sort(key=lambda match: match.created_at, reverse=True)
    return found[:limit], len(found) > limit


def thread_url(post: QuickPost) -> str:
    """The message in its channel, with its thread open. Falls back to the standalone thread page for
    a post whose channel has left the registry (it then 404s there, as everywhere else)."""
    channel = channels.lookup(post.channel)
    if channel is None:
        return reverse("den_hurtige:thread", args=[post.pk])
    return f"{channel.url}?traad={post.pk}"


def hits(request_roles: frozenset[str] | set[str], query: Query, limit: int) -> tuple[list[Hit], bool]:
    """Search results for a reader with `request_roles`, in every channel they may open."""
    return as_hits(*search(query.text, channels.visible(request_roles), limit), query)


def as_hits(found: list[Match], more: bool, query: Query) -> tuple[list[Hit], bool]:
    result = []
    for match in found:
        said = match.comment or match.post
        channel = channels.lookup(match.post.channel)
        detail = [channel.name if channel else match.post.channel]
        detail.append(date_format(timezone.localtime(said.created_at), "j. M Y H:i"))
        if match.comment is not None:
            detail.append("svar i tråd")
        if match.post.is_archived:
            detail.append("arkiveret")
        author = said.author
        result.append(
            Hit(
                title=author.full_name,
                url=thread_url(match.post),
                detail=" · ".join(detail),
                snippet=excerpt(said.content, query.marks, words=24) if said.content else "📷 Billede",
                avatar=author.avatar_url,
                initials=f"{author.first_name[:1]}{author.last_name[:1]}",
            )
        )
    return result, more
