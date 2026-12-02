"""Drafts a form keeps while it is being written, so a reload or a closed tab loses nothing.

The draft itself never reaches the server. frontend/src/drafts.ts keeps it in the author's own
browser (localStorage), under a key made of the signed-in user and the form's SCOPE: which form, and
for an edit which record ("events:new", "opslagstavle:edit:12"). Nothing is published, nothing is
stored for anyone else to read, and no table or migration is needed.

What the browser cannot tell on its own is whether a send WORKED. A rejected form comes back as the
same page and must keep its draft; a redirect to the login page (an expired session) must too. So
the server says so: a view that saved the form calls `submitted()`, and the next page it renders
carries the scope in `<meta name="gahk-drafts-done">` (base.html), which tells drafts.ts to drop
that draft. A failed send never calls it, so its draft stays.
"""

from django.db.models import Model
from django.http import HttpRequest

SESSION_KEY = "drafts_done"


def scope(kind: str, instance: Model | None = None) -> str:
    """The form's scope: `kind:new` for a new one, `kind:edit:<pk>` for an edit of `instance`.

    The one place the shape is written, used by the form's template (through the view's context)
    and by the view that clears it, so the two cannot drift apart.
    """
    if instance is None or instance.pk is None:
        return f"{kind}:new"
    return f"{kind}:edit:{instance.pk}"


def submitted(request: HttpRequest, draft_scope: str) -> None:
    """The form with this scope was saved: its draft is done with. Called just before the redirect."""
    done = list(request.session.get(SESSION_KEY, []))
    if draft_scope not in done:
        done.append(draft_scope)
    request.session[SESSION_KEY] = done


def done(request: HttpRequest) -> dict[str, list[str]]:
    """Context processor: the scopes saved since the last full page, for base.html's meta.

    Taken out of the session once per request and kept on it, so a second template rendered in the
    same request (an include, a fragment) still sees them rather than an empty list.
    """
    cached = getattr(request, "_drafts_done", None)
    if cached is None:
        session = getattr(request, "session", None)
        cached = list(session.pop(SESSION_KEY, [])) if session is not None and SESSION_KEY in session else []
        request._drafts_done = cached  # type: ignore[attr-defined]
    return {"drafts_done": cached}
