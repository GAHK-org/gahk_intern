#!/bin/sh
# Webmail's secrets, made on first start in its volume (/var/roundcube/db) if they are missing:
#
#   gahk-token.key   X25519 secret key that opens intern's login tokens. Never leaves the volume.
#   gahk-token.pub   its public half, published at /.well-known/gahk-webmail-key (public/key.php).
#   des_key          Roundcube's key for the mailbox password in the session (config/gahk.inc.php).
#
# Run by the image's entrypoint as a pre-setup task (/entrypoint-tasks/pre-setup/), before it writes
# Roundcube's config. Nothing is ever overwritten: a new key pair only comes with a new volume, and
# intern then alarms the administrators once (DEPLOY.md §6a).
set -eu

DIR=/var/roundcube/db
mkdir -p "$DIR"
chown www-data:www-data "$DIR"

umask 077

if [ ! -s "$DIR/gahk-token.key" ]; then
    echo "gahk: making webmail's token key pair in $DIR" >&2
    php -r '
        $pair = sodium_crypto_box_keypair();
        $b64 = static fn (string $raw): string => rtrim(strtr(base64_encode($raw), "+/", "-_"), "=");
        file_put_contents($argv[1] . "/gahk-token.key.new", $b64(sodium_crypto_box_secretkey($pair)) . "\n");
        file_put_contents($argv[1] . "/gahk-token.pub.new", $b64(sodium_crypto_box_publickey($pair)) . "\n");
    ' "$DIR"
    mv "$DIR/gahk-token.pub.new" "$DIR/gahk-token.pub"
    mv "$DIR/gahk-token.key.new" "$DIR/gahk-token.key"
fi

if [ ! -s "$DIR/des_key" ]; then
    echo "gahk: making Roundcube's des_key in $DIR" >&2
    # 24 characters, as Roundcube's DES-EDE3-CBC wants.
    head -c 18 /dev/urandom | base64 | tr -d '\n' > "$DIR/des_key.new"
    mv "$DIR/des_key.new" "$DIR/des_key"
fi

chown www-data:www-data "$DIR/gahk-token.key" "$DIR/gahk-token.pub" "$DIR/des_key"
chmod 0600 "$DIR/gahk-token.key" "$DIR/des_key"
chmod 0644 "$DIR/gahk-token.pub"
