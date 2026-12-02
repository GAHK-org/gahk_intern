<?php
# /.well-known/gahk-webmail-key: webmail's public token key, for intern (app/mailboxes/webmail_key.py).
#
# Public on purpose: it is a public key. intern fetches it over HTTPS with the certificate checked,
# seals each login token to it, and alarms the administrators when it changes. The secret half stays
# in the volume beside it (setup/10-gahk-secrets.sh) and is never read here.

require '/var/www/gahk/gahk_token_crypto.php';

header('Cache-Control: no-store');
header('Content-Type: application/json');

$encoded = trim((string) @file_get_contents('/var/roundcube/db/gahk-token.pub'));
try {
    $raw = gahk_token_crypto::b64url_decode($encoded);
} catch (gahk_token_error $e) {
    $raw = '';
}
if (strlen($raw) !== SODIUM_CRYPTO_BOX_PUBLICKEYBYTES) {
    error_log('gahk-key: /var/roundcube/db/gahk-token.pub is missing or damaged');
    http_response_code(503);
    echo json_encode(['error' => 'no key']);
    return;
}

echo json_encode([
    'alg' => gahk_token_crypto::ALGORITHM,
    'key' => gahk_token_crypto::b64url_encode($raw),
    'fingerprint' => gahk_token_crypto::fingerprint($raw),
]);
