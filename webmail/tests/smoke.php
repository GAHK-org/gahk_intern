<?php
/*
 * Smoke test for the gahk_token plugin's crypto, run inside the built image by CI
 * (.github/workflows/ci-webmail.yml):
 *
 *     php /opt/gahk-tests/smoke.php
 *
 * It opens vector.json's token, which intern's Python made with fixed keys (and which
 * app/tests/test_mailboxes_token.py checks Python still makes byte for byte), checks the claims
 * rules (expired, wrong server), and that the used-token store refuses a second use. The HTTP test
 * in the same workflow covers a token sealed fresh by Python against the image's own key.
 */

require getenv('GAHK_TOKEN_CRYPTO') ?: '/usr/src/roundcubemail/plugins/gahk_token/gahk_token_crypto.php';

$failures = 0;
function expect(bool $ok, string $what): void
{
    global $failures;
    echo ($ok ? 'ok   ' : 'FAIL ') . $what . "\n";
    if (!$ok) {
        $failures++;
    }
}

$vector = json_decode((string) file_get_contents(__DIR__ . '/vector.json'), true);
$secret = gahk_token_crypto::b64url_decode($vector['secret_key']);

// Our public key is the one Python sealed to.
expect(
    gahk_token_crypto::b64url_encode(sodium_crypto_scalarmult_base($secret)) === $vector['public_key'],
    'the secret key gives the vector\'s public key'
);

$claims = gahk_token_crypto::open($vector['token'], $secret);
expect($claims == $vector['claims'] && $claims['name'] === 'Indstillingen – GAHK', 'a token sealed by intern opens, with its claims intact');

$iat = $vector['claims']['iat'];
$exp = $vector['claims']['exp'];
expect(gahk_token_crypto::check($claims, $iat + 10, 'imap.one.com') === '', 'a fresh token is good');
expect(gahk_token_crypto::check($claims, $exp + 20, 'IMAP.one.com') === '', 'within the clock margin, and the host in any case');
expect(gahk_token_crypto::check($claims, $exp + 31, 'imap.one.com') === 'expired', 'an expired token is refused');
expect(gahk_token_crypto::check($claims, $iat - 31, 'imap.one.com') === 'expired', 'a token from the future is refused');
expect(gahk_token_crypto::check($claims, $iat + 10, 'imap.example.com') === 'host', 'a token for another IMAP server is refused');
$long = $claims;
$long['exp'] = $iat + 3600;
expect(gahk_token_crypto::check($long, $iat + 10, 'imap.one.com') === 'expired', 'a token claiming a long life is refused');

$refused = static function (callable $open): bool {
    try {
        $open();
    } catch (gahk_token_error $e) {
        return true;
    }

    return false;
};
expect($refused(static fn () => gahk_token_crypto::open($vector['token'], sodium_crypto_box_secretkey(sodium_crypto_box_keypair()))), 'another key cannot open it');
$raw = gahk_token_crypto::b64url_decode($vector['token']);
$raw[strlen($raw) - 1] = chr(ord($raw[strlen($raw) - 1]) ^ 1);
expect($refused(static fn () => gahk_token_crypto::open(gahk_token_crypto::b64url_encode($raw), $secret)), 'a changed token does not open');
expect($refused(static fn () => gahk_token_crypto::open('not a token!', $secret)), 'rubbish does not open');

$db = tempnam(sys_get_temp_dir(), 'gahk-tokens');
$store = new gahk_token_store($db);
expect($store->claim('a', $exp, $iat), 'a token is accepted the first time');
expect(!$store->claim('a', $exp, $iat + 5), 'and refused the second');
expect(!(new gahk_token_store($db))->claim('a', $exp, $iat + 5), 'also after a restart');
expect($store->claim('b', $exp, $iat), 'another token is accepted');
unlink($db);

echo $failures === 0 ? "all good\n" : "{$failures} failed\n";
exit($failures === 0 ? 0 : 1);
