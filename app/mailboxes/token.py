"""The login token intern hands to webmail: sealed to webmail's public key, opened only by webmail.

    token = base64url( 0x01 || ephemeral public key (32) || nonce (12) || ChaCha20-Poly1305 ciphertext )

The key is X25519 between a fresh ephemeral key and webmail's public key, run through HKDF-SHA256
with its own label and both public keys as salt. The plaintext is JSON. Webmail opens it in PHP with
libsodium and hash_hkdf (webmail/plugins/gahk_token/gahk_token_crypto.php); the two must agree on
every byte, which is why CI's `webmail` job (.github/workflows/ci-webmail.yml) seals a token here and
opens it there, and why `tests/test_mailboxes_token.py` pins the format to a fixed vector that the
PHP smoke test also opens.

No Django in this module on purpose: CI's webmail job runs it without a database or settings.
"""

import base64
import hashlib
import json
import os
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VERSION = 1
# The HKDF label and the AEAD's associated data. Changing it is a new token version.
LABEL = b"gahk-webmail-token v1"
KEY_BYTES = 32
NONCE_BYTES = 12
ALGORITHM = "x25519-hkdf-sha256-chacha20poly1305"


class TokenError(Exception):
    """A token that cannot be opened: wrong key, damaged, or not ours."""


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def fingerprint(public_key: bytes) -> str:
    """SHA-256 of the raw public key, in hex. What the admin page shows and the audit trail keeps."""
    return hashlib.sha256(public_key).hexdigest()


def _raw(public: X25519PublicKey) -> bytes:
    return public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _key(shared: bytes, ephemeral_public: bytes, recipient_public: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES,
        salt=ephemeral_public + recipient_public,
        info=LABEL,
    ).derive(shared)


def seal(
    payload: dict[str, Any],
    public_key: bytes,
    *,
    _ephemeral: X25519PrivateKey | None = None,
    _nonce: bytes | None = None,
) -> str:
    """Seal `payload` so only the holder of `public_key`'s private key can read it.

    `_ephemeral` and `_nonce` exist for the fixed test vector only; leave them out."""
    if len(public_key) != KEY_BYTES:
        raise ValueError("an X25519 public key is 32 bytes")
    ephemeral = _ephemeral or X25519PrivateKey.generate()
    ephemeral_public = _raw(ephemeral.public_key())
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(public_key))
    nonce = _nonce if _nonce is not None else os.urandom(NONCE_BYTES)
    plaintext = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    ciphertext = ChaCha20Poly1305(_key(shared, ephemeral_public, public_key)).encrypt(nonce, plaintext, LABEL)
    return b64url(bytes([VERSION]) + ephemeral_public + nonce + ciphertext)


def open_sealed(token: str, private_key: bytes) -> dict[str, Any]:
    """The other half, for tests and for anyone checking a token by hand. Webmail has its own in PHP."""
    try:
        raw = b64url_decode(token)
    except ValueError as exc:
        raise TokenError("not base64url") from exc
    if len(raw) < 1 + KEY_BYTES + NONCE_BYTES + 16 or raw[0] != VERSION:
        raise TokenError("unknown token format")
    ephemeral_public = raw[1 : 1 + KEY_BYTES]
    nonce = raw[1 + KEY_BYTES : 1 + KEY_BYTES + NONCE_BYTES]
    ciphertext = raw[1 + KEY_BYTES + NONCE_BYTES :]
    private = X25519PrivateKey.from_private_bytes(private_key)
    recipient_public = _raw(private.public_key())
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(ephemeral_public))
        plaintext = ChaCha20Poly1305(_key(shared, ephemeral_public, recipient_public)).decrypt(
            nonce, ciphertext, LABEL
        )
    except Exception as exc:  # InvalidTag, or an all-zero shared secret
        raise TokenError("the token does not open with this key") from exc
    return json.loads(plaintext)
