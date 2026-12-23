"""Sidebar navigation + role/preview state, available to every template."""

from collections.abc import Collection

from django.conf import settings
from django.http import HttpRequest
from django.urls import reverse

from core.middleware import kitchen_home
from den_hurtige.access import roles_allowed as den_hurtige_allowed
from events.access import roles_allowed as events_allowed
from gahkflix.access import roles_allowed as gahkflix_allowed
from opslagstavle.access import roles_allowed as opslagstavle_allowed
from photo_album.access import roles_allowed as photo_album_allowed
from residents.permissions import CMS_EDITOR_ROLES, KITCHEN, can_preview, effective_roles

NavItem = tuple[str, str, str]  # (url, label, icon-key from the base.html sprite)
NavSection = tuple[str, list[NavItem]]


def nav_sections(roles: Collection[str], user_pk: int) -> list[NavSection]:
    """Internal menu grouped into sidebar sections, built from the *effective* role set: base items for
    every resident plus each embedsgruppe's admin tools. Each item is (url, label, icon); empty sections
    are dropped. Honors the preview override (roles come from effective_roles)."""
    if KITCHEN in roles:  # the kitchen account sees only what core.middleware.KitchenAccountGate lets through
        return [
            (
                "Køkkenet",
                [
                    (kitchen_home(), "Den Hurtige", "flash"),
                    (reverse("opslagstavle:board"), "Mine opslag", "board"),
                    (reverse("reparationer:board"), "Reparationer", "wrench"),
                ],
            )
        ]
    oversigt: list[NavItem] = [
        (reverse("dashboard"), "Dashboard", "dashboard"),
        (reverse("resident_profile", args=[user_pk]), "Min profil", "users"),
    ]
    # No "Notifikationer" here: the bell in the topbar is the one place for them, and their settings
    # are in the avatar menu beside it (base.html). The sidebar is for features.
    # EVERY ONE OF THESE GATES IS NOW OPEN — each feature has shipped its staged rollout and its
    # ACCESS_ROLES is None, so every call below answers True for every logged-in resident.
    #
    # THE GUARDS STAY ANYWAY, and that is the point of asking rather than a leftover. Each feature's
    # access module promises that re-gating it is one edit ("TO RE-GATE IT: set ACCESS_ROLES to a
    # tuple of roles") which narrows the views AND the sidebar entry together. Inlining these
    # because they happen to be True today would quietly break the second half of that promise: the
    # sidebar would go on advertising a page that answers 403, and the next person to close a gate
    # would have no reason to look in this file. The call is a dict lookup against a role set.
    if den_hurtige_allowed(roles):
        oversigt.append((reverse("den_hurtige:feed"), "Den Hurtige", "flash"))
    if opslagstavle_allowed(roles):
        oversigt.append((reverse("opslagstavle:board"), "Opslagstavle", "board"))
    if events_allowed(roles):
        oversigt.append((reverse("events:index"), "Begivenheder", "calendar"))
    # Alumneliste stays here; Stamtræ and Statistik moved to Ressourcer (see below).
    oversigt.append((reverse("directory"), "Alumneliste", "list"))
    if photo_album_allowed(roles):
        oversigt.append((reverse("photo_album:index"), "Fotoalbum", "photo"))
    # Open too, and kept conditional for the reason given above. "gahkflix" is GAHKFlix's own sprite
    # symbol (its favicon), and base.html also writes this entry's name as GAHKFlix's red wordmark.
    if gahkflix_allowed(roles):
        oversigt.append((reverse("gahkflix:home"), "GAHKFlix", "gahkflix"))
    vaerelser: list[NavItem] = [
        (reverse("soegvaerelse:soeg"), "Søg værelse", "house"),
        (reverse("vaerelsestjek:overview"), "Værelsestjek", "inspect"),  # open to every resident
    ]
    if "indstilling" in roles:
        vaerelser.append((reverse("soegvaerelse:admin"), "Værelsesudbud", "offer"))
    grupper: list[NavItem] = [
        (reverse("ak:index"), "AK-krydser", "check"),
        (reverse("kitchen:market"), "Køkkenvagter", "clock"),
        (reverse("oelkaelder:my"), "Ølkælder", "beer"),
    ]
    if "ak" in roles:
        grupper.append((reverse("ak:overview"), "AK-oversigt", "check"))
    # Inspektionen sees the overview and the forecasts, nothing else of the kitchen administration
    # (kitchen.views.VIEW_ROLES). Køkkengruppen reaches the administration from the overview's
    # "Administration" button, so it has no item of its own.
    if "kokkengruppe" in roles or "inspektion" in roles:
        grupper.append((reverse("kitchen:dashboard"), "Køkkenoversigt", "chart"))
    if "oelkaelder" in roles:
        # Salgsoverblik / Personoversigt are sub-pages reached from Ølkælder-admin, not separate nav items.
        grupper.append((reverse("oelkaelder:admin"), "Ølkælder-admin", "beer"))
    if "regnskab" in roles:
        grupper.append((reverse("regnskab:overview"), "Regnskab", "receipt"))
    # Open to every resident, same as Opslagstavlen: reporting a repair needs no role. Reppergruppen
    # manages the board once inside — see reparationer.views.MANAGE_ROLES.
    vaerktoejer: list[NavItem] = [
        (reverse("reparationer:board"), "Reparationer", "wrench"),
    ]
    administration: list[NavItem] = []
    if "indstilling" in roles:
        administration.append((reverse("admissions:list"), "Ansøgninger", "inbox"))
    if not set(roles).isdisjoint(CMS_EDITOR_ROLES):  # administrator/indstilling/inspektion/pr
        administration.append((reverse("cms:overview"), "Hjemmeside", "globe"))
    if "administrator" in roles:
        administration.append((reverse("siteadmin:home"), "Site-admin", "gear"))
        administration.append((reverse("siteadmin:roles"), "Roller", "users"))
    # Stamtræ and Statistik sit here rather than under Oversigt, which they used to. Oversigt is
    # what is happening NOW — the dashboard, your own profile, the three feeds, who lives here — and
    # you open those to see whether anything has changed. These are reference: nothing in them
    # changes between visits, and you go to them to look something up. That is what Ressourcer is,
    # and it is why the wiki belongs in it too.
    #
    # Internal pages FIRST, the external links last. Keeping the outbound links together at the
    # bottom stops the sidebar mixing "leaves the site" with "does not" halfway down a list. Note
    # _active_nav_url skips anything with a scheme, so only the internal entries here can light up.
    #
    ressourcer: list[NavItem] = [
        (reverse("stamtree"), "Stamtræ", "tree"),
        (reverse("stats:index"), "Statistik", "chart"),
        (settings.WIKI_URL, "Wiki", "book"),
        (settings.FEEDBACK_URL, "Fejl & ønsker", "bug"),
    ]
    sections: list[NavSection] = [
        ("Oversigt", oversigt),
        ("Værelser", vaerelser),
        ("Grupper & konti", grupper),
        ("Værktøjer", vaerktoejer),
        ("Administration", administration),
        ("Ressourcer", ressourcer),
    ]
    return [s for s in sections if s[1]]


def _active_nav_url(sections: list[NavSection], path: str) -> str:
    """Which sidebar item to highlight for `path` — the longest one that is a prefix of it.

    base.html used to compare `request.path == url`, which broke as soon as a nav destination grew
    sub-pages: /den-hurtige/i-byen/ is a real page under the "Den Hurtige" item but is not that
    item's URL, so nothing lit up. Longest-prefix keeps the more specific item winning where two
    nest (/ak/ vs /ak/admin) — the behaviour exact matching already had. The Dashboard, at "/", is
    a prefix of everything and so only wins where nothing more specific does.

    External links (the wiki, the feedback form) are skipped: they are never the current page, and
    an https:// prefix could not match a path anyway.
    """
    best = ""
    for _section, items in sections:
        for url, _label, _icon in items:
            if "://" in url:
                continue
            if path.startswith(url) and len(url) > len(best):
                best = url
    # The resident pages under /beboer/ are not under any entry's URL, so the Dashboard used to light
    # up on them. Your own profile's edit page belongs to "Min profil"; anyone else's profile is
    # reached from the Alumneliste, so that entry is the one to show.
    if best == reverse("dashboard") and path.startswith("/beboer/"):
        urls = [url for _section, items in sections for url, _label, _icon in items]
        own = [url for url in urls if url.startswith("/beboer/")]
        if path.startswith(reverse("edit_profile")) and own:
            return own[0]
        if reverse("directory") in urls:
            return reverse("directory")
    return best


def navigation(request: HttpRequest) -> dict[str, object]:
    authed = request.user.is_authenticated
    roles = effective_roles(request) if authed else set()
    previewer = can_preview(request.user) if authed else False
    nav_intern = nav_sections(roles, request.user.pk or 0) if authed else []
    ctx: dict[str, object] = {
        "public_site_url": settings.PUBLIC_SITE_URL,
        "nav_intern": nav_intern,
        "active_nav_url": _active_nav_url(nav_intern, request.path),
        "effective_roles": sorted(roles),
        "preview_active": bool(previewer and "preview_roles" in request.session),
        "can_preview": previewer,
        "wiki_url": settings.WIKI_URL,
    }
    # DEV-ONLY simulated clock bar (F-004 local testing). Only when DEBUG and logged in; inert in prod.
    if settings.DEBUG and authed:
        from core.clock import current_date

        ctx["dev_clock_debug"] = True
        ctx["dev_clock_date"] = current_date()
    return ctx
