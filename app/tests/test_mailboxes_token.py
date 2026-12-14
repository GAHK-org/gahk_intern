"""The login token (mailboxes.token) and the stored-password encryption (mailboxes.secrets)."""

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from django.test import override_settings

from mailboxes import secrets, token

VECTOR = json.loads((Path(__file__).resolve().parents[2] / "webmail" / "tests" / "vector.json").read_text())


def test_python_still_makes_the_vector_php_opens() -> None:
    """webmail/tests/smoke.php opens this exact token in PHP. If this fails, the format changed: make a
    new vector (and expect every token in flight to stop working at the deploy)."""
    sealed = token.seal(
        VECTOR["claims"],
        token.b64url_decode(VECTOR["public_key"]),
        _ephemeral=X25519PrivateKey.from_private_bytes(token.b64url_decode(VECTOR["ephemeral_secret_key"])),
        _nonce=token.b64url_decode(VECTOR["nonce"]),
    )
    assert sealed == VECTOR["token"]
    assert token.open_sealed(sealed, token.b64url_decode(VECTOR["secret_key"])) == VECTOR["claims"]


def test_a_sealed_token_opens_only_with_its_key() -> None:
    private = X25519PrivateKey.generate()
    public = token._raw(private.public_key())
    sealed = token.seal({"password": "hemmelig"}, public)
    assert "hemmelig" not in sealed
    assert token.open_sealed(sealed, private.private_bytes_raw()) == {"password": "hemmelig"}
    with pytest.raises(token.TokenError):
        token.open_sealed(sealed, X25519PrivateKey.generate().private_bytes_raw())


def test_two_seals_of_the_same_claims_differ() -> None:
    public = token._raw(X25519PrivateKey.generate().public_key())
    assert token.seal({"a": 1}, public) != token.seal({"a": 1}, public)


def test_a_damaged_token_does_not_open() -> None:
    private = X25519PrivateKey.generate()
    sealed = token.seal({"a": 1}, token._raw(private.public_key()))
    damaged = sealed[:-2] + ("A" if sealed[-2] != "A" else "B") + sealed[-1]
    with pytest.raises(token.TokenError):
        token.open_sealed(damaged, private.private_bytes_raw())


@override_settings(SECRET_KEY="the-current-key", SECRET_KEY_FALLBACKS=[])
def test_a_password_round_trips() -> None:
    stored = secrets.encrypt("Kq7-xR2_mP9")
    assert "Kq7" not in stored
    assert secrets.decrypt(stored) == secrets.Decrypted("Kq7-xR2_mP9", stale=False)


def test_an_old_secret_key_in_the_fallbacks_still_opens_it() -> None:
    with override_settings(SECRET_KEY="the-old-key"):
        stored = secrets.encrypt("Kq7-xR2_mP9")
    with override_settings(SECRET_KEY="the-new-key", SECRET_KEY_FALLBACKS=["the-old-key"]):
        assert secrets.decrypt(stored) == secrets.Decrypted("Kq7-xR2_mP9", stale=True)
    with (
        override_settings(SECRET_KEY="the-new-key", SECRET_KEY_FALLBACKS=[]),
        pytest.raises(secrets.Undecryptable),
    ):
        secrets.decrypt(stored)


def test_the_key_is_not_the_secret_key_itself() -> None:
    """Its own purpose label: a Fernet key made straight from SECRET_KEY must not open it."""
    import base64
    import hashlib

    from cryptography.fernet import Fernet, InvalidToken

    with override_settings(SECRET_KEY="k" * 50):
        stored = secrets.encrypt("x")
        naive = Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"k" * 50).digest()))
        with pytest.raises(InvalidToken):
            naive.decrypt(stored.encode())
