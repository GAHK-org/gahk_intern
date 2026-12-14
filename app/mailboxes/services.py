"""What can be done to a mailbox: its password's life cycle, the connection check, and opening it.

Passwords: "Generér ny adgangskode" makes a pending one, shown once. The current one stays in use
until "Bekræft" proves the pending one works at the provider (an IMAP login); then the pending one
becomes current and the old one is gone. "Åbn webmail" while one is pending tries the current
password, then the pending one, and promotes the pending one if only it works: the administrator set
it at the provider and has not clicked "Bekræft" yet.

Every write runs inside an audit event; the password fields are redacted there (mailboxes.auditing),
so the trail says a password changed and never what it is.
"""

import datetime
import secrets as random
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from audit import trail
from core.clock import current_date, current_datetime
from core.models import Workgroup
from residents.models import Resident

from . import access, imap, secrets, token, webmail_key
from .imap import CheckResult
from .models import Mailbox, MailboxAssignment

# one.com publishes no rules beyond "at least 12 characters". 24 characters from upper and lower
# case, digits and four symbols that need no escaping anywhere, without look-alikes (0/O, 1/l/I).
PASSWORD_LENGTH = 24
UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
LOWER = "abcdefghijkmnopqrstuvwxyz"
DIGITS = "23456789"
SYMBOLS = "-_.!"
TOKEN_LIFETIME = datetime.timedelta(seconds=60)


class MailboxError(Exception):
    """Something the person should be told, in Danish, as it is."""


@sensitive_variables("chars")
def generate_password() -> str:
    pools = (UPPER, LOWER, DIGITS, SYMBOLS)
    alphabet = "".join(pools)
    while True:
        chars = [random.choice(alphabet) for _ in range(PASSWORD_LENGTH)]
        if all(any(c in pool for c in chars) for pool in pools) and chars[0] not in SYMBOLS:
            return "".join(chars)


# --- reading a stored password ----------------------------------------------------------------------


@sensitive_variables("opened")
def _read(mailbox: Mailbox, field: str) -> str:
    """The plaintext of `field`, re-encrypted under the current secret key if an old one opened it."""
    stored = getattr(mailbox, field)
    if not stored:
        return ""
    try:
        opened = secrets.decrypt(stored)
    except secrets.Undecryptable as exc:
        raise MailboxError(
            "Adgangskoden kan ikke læses: DJANGO_SECRET_KEY er skiftet, og den gamle nøgle står ikke i "
            "DJANGO_SECRET_KEY_FALLBACKS. Generér en ny adgangskode."
        ) from exc
    if opened.stale:
        with trail.event("mailboxes.password.reencrypted", subject=mailbox, actor=None):
            setattr(mailbox, field, secrets.encrypt(opened.plaintext))
            mailbox.save(update_fields=[field])
    return opened.plaintext


def current_password(mailbox: Mailbox) -> str:
    return _read(mailbox, "password_encrypted")


def pending_password(mailbox: Mailbox) -> str:
    return _read(mailbox, "pending_password_encrypted")


# --- administrators ----------------------------------------------------------------------------------


def create(address: str, name: str, workgroups: Iterable[Workgroup] = ()) -> Mailbox:
    if access.is_excluded(address):
        raise MailboxError(f"{address} må ikke styres herfra (MAIL_EXCLUDED_ADDRESSES).")
    mailbox = Mailbox(address=address, name=name)
    with trail.event("mailboxes.mailbox.created", subject=mailbox):
        mailbox.save()
        mailbox.workgroups.set(workgroups)
    return mailbox


@sensitive_variables("password")
def generate_pending(mailbox: Mailbox, by: Resident) -> str:
    """A new pending password, returned ONCE for the page that shows it. Stored only encrypted."""
    password = generate_password()
    with trail.event("mailboxes.password.generated", subject=mailbox):
        mailbox.pending_password_encrypted = secrets.encrypt(password)
        mailbox.pending_since = current_datetime()
        mailbox.pending_by = by
        mailbox.save()
    return password


def _record_check(mailbox: Mailbox, result: CheckResult) -> None:
    mailbox.last_check_at = current_datetime()
    mailbox.last_check_ok = result.ok
    mailbox.last_check_error = result.error


@sensitive_variables("pending")
def confirm_pending(mailbox: Mailbox) -> CheckResult:
    """Bekræft: the pending password becomes current if the provider accepts it; else nothing changes."""
    pending = pending_password(mailbox)
    if not pending:
        return CheckResult(False, "Der er ingen ventende adgangskode.")
    result = imap.check_login(mailbox.address, pending)
    if not result.ok:
        trail.record("mailboxes.password.confirm_failed", subject=mailbox, details={"error": result.error})
        return result
    with trail.event("mailboxes.password.confirmed", subject=mailbox):
        _promote(mailbox)
        _record_check(mailbox, result)
        mailbox.save()
    return result


def discard_pending(mailbox: Mailbox) -> None:
    with trail.event("mailboxes.password.discarded", subject=mailbox):
        _clear_pending(mailbox)
        mailbox.save()


def _promote(mailbox: Mailbox) -> None:
    mailbox.password_encrypted = mailbox.pending_password_encrypted
    _clear_pending(mailbox)


def _clear_pending(mailbox: Mailbox) -> None:
    mailbox.pending_password_encrypted = ""  # nosec B105 — clearing the field, not a password
    mailbox.pending_since = None
    mailbox.pending_by = None


@sensitive_variables("password")
def check_connection(mailbox: Mailbox) -> CheckResult:
    """Tjek forbindelse: an IMAP login with the current password, now. The result is kept."""
    password = current_password(mailbox)
    result = (
        imap.check_login(mailbox.address, password)
        if password
        else CheckResult(False, "Der er ingen adgangskode.")
    )
    with trail.event(
        "mailboxes.connection.checked", subject=mailbox, details={"ok": result.ok, "error": result.error}
    ):
        _record_check(mailbox, result)
        mailbox.save(update_fields=["last_check_at", "last_check_ok", "last_check_error"])
    return result


def assign(
    mailbox: Mailbox, account: Resident, *, reason: str, ends_on: datetime.date | None, by: Resident
) -> MailboxAssignment:
    row = MailboxAssignment(
        mailbox=mailbox,
        account=account,
        reason=reason,
        starts_on=current_date(),
        ends_on=ends_on,
        granted_by=by,
    )
    with trail.event("mailboxes.assignment.created", subject=row, involve=[(mailbox, "mailbox")]):
        row.save()
    return row


def end_assignment(row: MailboxAssignment) -> None:
    """The person loses the mailbox at the end of yesterday; a row that never started goes away."""
    today = current_date()
    with trail.event("mailboxes.assignment.ended", subject=row, involve=[(row.mailbox, "mailbox")]):
        if row.starts_on >= today:
            row.delete()
        else:
            row.ends_on = today - datetime.timedelta(days=1)
            row.save()


# --- opening webmail ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Handoff:
    """What the auto-submitting page posts to webmail."""

    url: str
    token: str


@sensitive_variables("password", "current", "pending", "payload")
def _password_for_opening(mailbox: Mailbox) -> str:
    """The password to hand to webmail. With a pending one: whichever of the two the provider takes."""
    current = current_password(mailbox)
    if not mailbox.has_pending_password:
        if not current:
            raise MailboxError("Postkassen har ingen adgangskode endnu. Bed en administrator om at sætte en.")
        # No IMAP round trip first: webmail's own login says soon enough if it is wrong.
        return current
    if current and imap.check_login(mailbox.address, current).ok:
        return current
    pending = pending_password(mailbox)
    result = imap.check_login(mailbox.address, pending)
    if not result.ok:
        raise MailboxError(
            "Hverken den nuværende eller den nye adgangskode virker hos mailudbyderen. "
            "Bed en administrator om at se på postkassen."
        )
    with trail.event("mailboxes.password.promoted", subject=mailbox, actor=None):
        _promote(mailbox)
        _record_check(mailbox, result)
        mailbox.save()
    return pending


@sensitive_variables("password", "payload")
def open_webmail(mailbox: Mailbox, account: Resident) -> Handoff:
    """A single-use login token for `mailbox`, sealed to webmail's key, and where to post it."""
    if not access.may_open(account, mailbox):
        raise MailboxError("Du har ikke adgang til den postkasse.")
    try:
        key = webmail_key.current()
    except webmail_key.KeyUnavailable as exc:
        raise MailboxError("Webmail svarer ikke lige nu. Prøv igen om lidt.") from exc
    password = _password_for_opening(mailbox)
    now = current_datetime()
    payload = {
        "v": token.VERSION,
        "jti": uuid.uuid4().hex,
        "iat": int(now.timestamp()),
        "exp": int((now + TOKEN_LIFETIME).timestamp()),
        "address": mailbox.address,
        "password": password,
        "name": mailbox.name,
        "imap_host": settings.MAIL_IMAP_HOST,
    }
    sealed = token.seal(payload, key.raw)
    trail.record("mailboxes.webmail.opened", subject=mailbox, actor=account)
    return Handoff(url=settings.WEBMAIL_URL + "/?_task=login&_action=plugin.gahk_token", token=sealed)
