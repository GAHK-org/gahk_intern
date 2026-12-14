"""The site-wide search: the top bar's suggestions as you type, and the results page behind Enter.

Both ask every source in search.sources and draw what comes back; neither knows a feature's rules.
"""

from dataclasses import replace
from urllib.parse import urlsplit

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from access.api import may_open
from opslagstavle.search import highlight_terms

from .sources import SOURCES, Query, Section

# Shorter queries match nearly everything and say nothing.
MIN_LENGTH = 2
MAX_LENGTH = 200

SUGGESTIONS_PER_SECTION = 4
RESULTS_PER_SECTION = 10


def _query(request: HttpRequest) -> Query | None:
    text = " ".join((request.GET.get("q") or "").split())[:MAX_LENGTH]
    if len(text) < MIN_LENGTH:
        return None
    return Query(text=text, marks=highlight_terms(text))


def _openable(request: HttpRequest, section: Section) -> Section:
    """`section` with only what this reader may open: every hit asks the gate of the page it links to
    (access.api.may_open), as the sources' own checks should already have. A hit past the gate would
    be a title the reader was never meant to see, which no click is needed to leak. A link off the
    intranet (the wiki) comes from the sidebar, which asked for it already."""

    def opens(url: str) -> bool:
        return may_open(request.user, urlsplit(url).path)

    hits = [hit for hit in section.hits if hit.external or opens(hit.url)]
    more_url = section.more_url if section.more_url and opens(section.more_url) else ""
    return replace(section, hits=hits, more_url=more_url)


def _sections(request: HttpRequest, query: Query, limit: int) -> list[Section]:
    found = [section for section in (source(request, query, limit) for source in SOURCES) if section]
    found = [_openable(request, section) for section in found]
    return [section for section in found if section.hits]


@login_required
def results(request: HttpRequest) -> HttpResponse:
    query = _query(request)
    sections = _sections(request, query, RESULTS_PER_SECTION) if query else []
    return render(
        request,
        "search/results.html",
        {
            "q": (request.GET.get("q") or "").strip()[:MAX_LENGTH],
            "query": query,
            "sections": sections,
            "too_short": query is None and bool((request.GET.get("q") or "").strip()),
            "min_length": MIN_LENGTH,
        },
    )


@login_required
def suggestions(request: HttpRequest) -> HttpResponse:
    """The top bar's dropdown (an htmx fragment). Empty for a query too short to search."""
    query = _query(request)
    sections = _sections(request, query, SUGGESTIONS_PER_SECTION) if query else []
    return render(request, "search/_suggestions.html", {"query": query, "sections": sections})
