"""One IMAP login against the provider, to learn whether a password works. Nothing is read.

TLS with the certificate checked (MAIL_IMAP_PORT is implicit TLS, 993), a 10-second limit, login and
logout. The error text is the server's or the network's, and never contains the password: imaplib
does not echo it, and `_clean` removes it anyway in case a server ever does.
"""

import imaplib
import logging
import ssl
from dataclasses import dataclass

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    error: str = ""


def _clean(text: str, password: str) -> str:
    if password:
        text = text.replace(password, "•••")
    return text[:300]


@sensitive_variables("password")
def check_login(address: str, password: str) -> CheckResult:
    if not password:
        return CheckResult(False, "Der er ingen adgangskode.")
    context = ssl.create_default_context()
    try:
        with imaplib.IMAP4_SSL(
            settings.MAIL_IMAP_HOST, settings.MAIL_IMAP_PORT, ssl_context=context, timeout=TIMEOUT_SECONDS
        ) as conn:
            conn.login(address, password)
            conn.logout()
    except imaplib.IMAP4.error as exc:
        error = _clean(_text(exc), password) or "Mailserveren afviste login."
        logger.info("IMAP login for %s refused: %s", address, error)
        return CheckResult(False, error)
    except (TimeoutError, OSError, ssl.SSLError) as exc:
        error = _clean(f"Kunne ikke forbinde til {settings.MAIL_IMAP_HOST}: {exc}", password)
        logger.warning("IMAP connection for %s failed: %s", address, error)
        return CheckResult(False, error)
    return CheckResult(True)


def _text(exc: BaseException) -> str:
    arg = exc.args[0] if exc.args else ""
    if isinstance(arg, bytes):
        return arg.decode("utf-8", "replace")
    return str(arg)
