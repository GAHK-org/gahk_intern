"""Mailbox passwords at rest: Fernet, with a key derived from DJANGO_SECRET_KEY for this purpose only.

The key is HMAC-SHA256(SECRET_KEY, label) through Django's salted_hmac, so it is tied to the secret
key without being it, and no other use of the secret key can produce it. Rotating DJANGO_SECRET_KEY
keeps every password readable as long as the old key is in DJANGO_SECRET_KEY_FALLBACKS: `decrypt`
tries the current key, then each fallback, and says when it needed one so the caller re-encrypts.
"""

import base64
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

PURPOSE = "gahk.mailboxes.password"


class Undecryptable(Exception):
    """No key we have opens this password: the secret key changed and the old one is not a fallback."""


@dataclass(frozen=True)
class Decrypted:
    plaintext: str
    # True when an old key (SECRET_KEY_FALLBACKS) opened it: encrypt it again under the current key.
    stale: bool


def _fernet(secret: str) -> Fernet:
    digest = salted_hmac(PURPOSE, b"", secret=secret, algorithm="sha256").digest()
    return Fernet(base64.urlsafe_b64encode(digest))


@sensitive_variables("plaintext")
def encrypt(plaintext: str) -> str:
    return _fernet(settings.SECRET_KEY).encrypt(plaintext.encode()).decode("ascii")


@sensitive_variables("plaintext")
def decrypt(token: str) -> Decrypted:
    for index, secret in enumerate([settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]):
        try:
            plaintext = _fernet(secret).decrypt(token.encode("ascii")).decode()
        except InvalidToken:
            continue
        return Decrypted(plaintext, stale=index > 0)
    raise Undecryptable("no current or fallback secret key opens this password")
