"""Webmail's public key: fetched from webmail over HTTPS, cached for a few minutes, and watched.

Webmail makes its key pair on first start, in its own volume, and publishes the public half at
WEBMAIL_URL/.well-known/gahk-webmail-key as {"alg", "key", "fingerprint"}. The private half never
leaves that volume, so a token sealed here can be opened only there. The HTTPS certificate is
checked (requests' default), which is what makes the key webmail's and nobody else's.

A key that differs from the one last seen is recorded (WebmailKey), written to the audit trail and
sent to the administrators as a KRITISK notification: it is expected only when webmail's volume was
lost or replaced, and otherwise means somebody else is answering at WEBMAIL_URL. The first key ever
seen is only recorded.
"""

import logging
from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse

from audit import trail
from core.clock import current_datetime

from . import token
from .models import WebmailKey

logger = logging.getLogger(__name__)

PATH = "/.well-known/gahk-webmail-key"
CACHE_KEY = "mailboxes:webmail-key"
CACHE_SECONDS = 5 * 60
TIMEOUT_SECONDS = 5


class KeyUnavailable(Exception):
    """Webmail did not answer with a usable key."""


@dataclass(frozen=True)
class PublicKey:
    raw: bytes
    fingerprint: str

    @property
    def encoded(self) -> str:
        return token.b64url(self.raw)


def key_url() -> str:
    return settings.WEBMAIL_URL + PATH


def _fetch() -> PublicKey:
    try:
        response = requests.get(key_url(), timeout=TIMEOUT_SECONDS, headers={"Accept": "application/json"})
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise KeyUnavailable(f"Kunne ikke hente webmails nøgle fra {key_url()}: {exc}") from exc
    if not isinstance(data, dict) or data.get("alg") != token.ALGORITHM:
        raise KeyUnavailable("Webmails nøgle har et ukendt format.")
    try:
        raw = token.b64url_decode(str(data.get("key", "")))
    except ValueError as exc:
        raise KeyUnavailable("Webmails nøgle kan ikke læses.") from exc
    if len(raw) != token.KEY_BYTES:
        raise KeyUnavailable("Webmails nøgle har en forkert længde.")
    fingerprint = token.fingerprint(raw)
    # Webmail sends its own fingerprint so a person can compare; we never trust it over our own sum.
    if data.get("fingerprint") not in (None, fingerprint):
        raise KeyUnavailable("Webmails nøgle passer ikke med fingeraftrykket.")
    return PublicKey(raw, fingerprint)


def current(*, refresh: bool = False) -> PublicKey:
    """Webmail's public key: from the cache, or fetched (`refresh` skips the cache)."""
    if not refresh:
        cached = cache.get(CACHE_KEY)
        if isinstance(cached, PublicKey):
            return cached
    key = _fetch()
    _observe(key)
    cache.set(CACHE_KEY, key, CACHE_SECONDS)
    return key


def forget() -> None:
    cache.delete(CACHE_KEY)


def last_seen() -> WebmailKey | None:
    return WebmailKey.objects.first()


def _observe(key: PublicKey) -> None:
    """Remember the key; alarm the administrators when it is not the one we knew."""
    now = current_datetime()
    with transaction.atomic():
        row = WebmailKey.objects.select_for_update().first()
        if row is None:
            with trail.event(
                "mailboxes.webmail_key.first_seen", actor=None, details={"fingerprint": key.fingerprint}
            ):
                WebmailKey.objects.create(
                    public_key=key.encoded, fingerprint=key.fingerprint, first_seen_at=now, last_seen_at=now
                )
            return
        if row.fingerprint == key.fingerprint:
            # Not a change anyone did: a timestamp, kept out of the trail by `ignore`.
            WebmailKey.objects.filter(pk=row.pk).update(last_seen_at=now)
            return
        old = row.fingerprint
        with trail.event(
            "mailboxes.webmail_key.changed",
            subject=row,
            actor=None,
            details={"old_fingerprint": old, "new_fingerprint": key.fingerprint},
        ):
            row.public_key = key.encoded
            row.fingerprint = key.fingerprint
            row.first_seen_at = now
            row.last_seen_at = now
            row.save()
        transaction.on_commit(lambda: _alarm(old, key.fingerprint))


def _alarm(old: str, new: str) -> None:
    from notifications import categories, services
    from notifications.categories import Importance

    logger.warning("webmail's public key changed from %s to %s", old, new)
    services.notify(
        _administrators(),
        category=categories.SYSTEM,
        importance=Importance.KRITISK,
        title="Webmails nøgle er skiftet",
        body=(
            f"Ny nøgle {format_fingerprint(new)} (før {format_fingerprint(old)}). "
            "Forventet kun hvis webmails volumen er gået tabt eller udskiftet."
        ),
        url=reverse("siteadmin:mailboxes"),
    )


def _administrators() -> list[int]:
    from residents.models import Resident, Role, RoleAssignment, active_period

    year, month = active_period()
    holders = RoleAssignment.objects.filter(role=Role.ADMINISTRATOR, year=year, month=month).values(
        "resident_id"
    )
    return list(
        Resident.objects.filter(is_active=True)
        .filter(pk__in=holders)
        .union(Resident.objects.filter(is_active=True, is_superuser=True))
        .values_list("pk", flat=True)
    )


def format_fingerprint(fingerprint: str) -> str:
    """The first 16 hex digits in groups of four: enough to compare by eye."""
    head = fingerprint[:16].upper()
    return " ".join(head[i : i + 4] for i in range(0, len(head), 4))
