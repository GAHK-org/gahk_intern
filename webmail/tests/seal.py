"""Seal a login token the way intern does, for CI's HTTP test of the webmail image.

    python webmail/tests/seal.py <webmail base URL> <address> <imap host>

Prints the token. Uses intern's own app/mailboxes/token.py, so this is intern's code on one side and
the plugin on the other (.github/workflows/ci-webmail.yml).
"""

import json
import sys
import time
import uuid
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "app"))

from mailboxes import token  # noqa: E402


def main(base: str, address: str, imap_host: str) -> None:
    with urllib.request.urlopen(base.rstrip("/") + "/.well-known/gahk-webmail-key", timeout=10) as response:  # noqa: S310 - CI's own container
        published = json.load(response)
    assert published["alg"] == token.ALGORITHM, published
    public_key = token.b64url_decode(published["key"])
    assert published["fingerprint"] == token.fingerprint(public_key), published
    now = int(time.time())
    claims = {
        "v": token.VERSION,
        "jti": uuid.uuid4().hex,
        "iat": now,
        "exp": now + 60,
        "address": address,
        "password": "not-the-password",
        "name": "CI – GAHK",
        "imap_host": imap_host,
    }
    print(token.seal(claims, public_key))


if __name__ == "__main__":
    main(*sys.argv[1:4])
