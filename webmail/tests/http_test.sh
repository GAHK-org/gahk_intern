#!/usr/bin/env bash
# End-to-end test of the webmail image, as CI runs it (.github/workflows/ci-webmail.yml):
#
#     webmail/tests/http_test.sh <image>
#
# Starts the image beside a throwaway GreenMail server, then: a token sealed by intern's Python
# (seal.py) logs in and creates the identity; the same token again, a token for another IMAP server,
# and a typed password are all refused; the key survives a restart. Needs docker, curl and $PYTHON
# (default `uv run python`) able to import cryptography. Cleans up after itself.
set -euo pipefail

IMAGE=${1:?usage: http_test.sh <image>}
PYTHON=${PYTHON:-uv run python}
HERE=$(cd "$(dirname "$0")" && pwd)
NAME=gahk-webmail-test-$$
NET=$NAME-net
VOLUME=$NAME-db
PORT=${PORT:-18080}
BASE=http://127.0.0.1:$PORT
INTERN=https://intern.example
JAR=$(mktemp)

cleanup() {
    docker rm -f "$NAME" "$NAME-mail" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    docker volume rm "$VOLUME" >/dev/null 2>&1 || true
    rm -f "$JAR"
}
trap cleanup EXIT

fail() { echo "FAIL $*" >&2; docker logs "$NAME" 2>&1 | tail -30 >&2; exit 1; }
ok() { echo "ok   $*"; }

start_webmail() {
    docker run -d --name "$NAME" --network "$NET" -p "127.0.0.1:$PORT:80" \
        -v "$VOLUME:/var/roundcube/db" \
        -v "$HERE/insecure-tls.inc.php:/var/roundcube/config/zz-insecure-tls.inc.php:ro" \
        -e MAIL_IMAP_HOST="$NAME-mail" -e MAIL_IMAP_PORT=3993 \
        -e MAIL_SMTP_HOST="$NAME-mail" -e MAIL_SMTP_PORT=3465 \
        -e INTERN_URL="$INTERN" \
        "$IMAGE" >/dev/null
    for _ in $(seq 1 60); do
        curl -fsS "$BASE/healthz" >/dev/null 2>&1 && return 0
        sleep 2
    done
    fail "webmail did not answer /healthz"
}

# POST a token; prints where webmail sends the browser.
post_token() {
    curl -sS -c "$JAR" -b "$JAR" -o /dev/null -w '%{redirect_url}' \
        --data-urlencode "_gahk_token=$1" "$BASE/?_task=login&_action=plugin.gahk_token"
}

seal() { $PYTHON "$HERE/seal.py" "$BASE" "$1" "$2"; }

docker network create "$NET" >/dev/null
docker run -d --name "$NAME-mail" --network "$NET" \
    -e GREENMAIL_OPTS='-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.auth.disabled' \
    greenmail/standalone:2.1.5 >/dev/null
start_webmail

[ "$(curl -fsS "$BASE/healthz")" = ok ] && ok "/healthz answers"
KEY=$(curl -fsS "$BASE/.well-known/gahk-webmail-key")
grep -q '"alg":"x25519-hkdf-sha256-chacha20poly1305"' <<<"$KEY" || fail "no key published: $KEY"
ok "the public key is published"

[ "$(curl -sS -o /dev/null -w '%{redirect_url}' "$BASE/")" = "$INTERN/mail/" ] || fail "the login page does not lead to intern"
ok "the login page leads to intern"

# GreenMail takes a few seconds more than webmail to listen.
for _ in $(seq 1 30); do
    docker exec "$NAME" php -r 'exit(@fsockopen(getenv("MAIL_IMAP_HOST"), 3993, $errno, $error, 2) ? 0 : 1);' && break
    sleep 2
done

TOKEN=$(seal box@gahk.dk "$NAME-mail")
WHERE=$(post_token "$TOKEN")
[[ "$WHERE" == "$BASE/?_task=mail"* ]] || fail "a good token did not log in: $WHERE"
TITLE=$(curl -sS -c "$JAR" -b "$JAR" "$BASE/?_task=mail&_mbox=INBOX" | grep -o '<title>[^<]*' || true)
[ "$TITLE" = "<title>GAHK Webmail :: Indbakke" ] || fail "not in the Danish inbox: $TITLE"
ok "a token sealed by intern logs in, in Danish"

IDENTITY=$(docker exec "$NAME" php -r '$d = new PDO("sqlite:/var/roundcube/db/sqlite.db"); echo $d->query("SELECT name FROM identities WHERE email = '"'"'box@gahk.dk'"'"'")->fetchColumn();')
[ "$IDENTITY" = "CI – GAHK" ] || fail "identity not named after the group: $IDENTITY"
ok "the identity is named after the group"

rm -f "$JAR"
[ "$(post_token "$TOKEN")" = "$INTERN/mail/?webmail=fejl" ] || fail "a used token was accepted"
ok "a used token is refused"

[ "$(post_token "$(seal box@gahk.dk imap.elsewhere.example)")" = "$INTERN/mail/?webmail=server" ] || fail "a token for another server was accepted"
ok "a token for another IMAP server is refused"

[ "$(post_token "not-a-token")" = "$INTERN/mail/?webmail=fejl" ] || fail "rubbish was accepted"
ok "rubbish is refused"

WHERE=$(curl -sS -o /dev/null -w '%{redirect_url}' --data-urlencode _user=box@gahk.dk --data-urlencode _pass=x "$BASE/?_task=login&_action=login")
[ "$WHERE" = "$INTERN/mail/" ] || fail "a typed password was not refused: $WHERE"
ok "a typed password is refused"

docker rm -f "$NAME" >/dev/null
start_webmail
[ "$(curl -fsS "$BASE/.well-known/gahk-webmail-key")" = "$KEY" ] || fail "the key changed on restart"
ok "the key survives a restart"

echo "all good"
