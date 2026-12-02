<?php

/**
 * Opening intern's login token, and the store of tokens already used.
 *
 * The format is intern's (app/mailboxes/token.py) and the two must agree on every byte:
 *
 *     token = base64url( 0x01 || ephemeral public key (32) || nonce (12) || ChaCha20-Poly1305 ciphertext )
 *     key   = HKDF-SHA256(ikm = X25519(our secret key, ephemeral public key),
 *                         salt = ephemeral public key || our public key,
 *                         info = "gahk-webmail-token v1")
 *
 * with "gahk-webmail-token v1" also the associated data. libsodium's ChaCha20-Poly1305 "IETF" is the
 * same construction as Python's ChaCha20Poly1305 (96-bit nonce). CI's webmail job seals a token in
 * Python and opens it here (.github/workflows/ci-webmail.yml, webmail/tests/smoke.php).
 *
 * No Roundcube in this file: the smoke test loads it alone.
 */

final class gahk_token_error extends Exception
{
}

final class gahk_token_crypto
{
    public const VERSION = 1;
    public const LABEL = 'gahk-webmail-token v1';
    public const ALGORITHM = 'x25519-hkdf-sha256-chacha20poly1305';
    // How far intern's clock and ours may disagree, in seconds.
    public const CLOCK_SKEW = 30;
    // A token claiming a longer life than this is refused, whatever its exp says.
    public const MAX_LIFETIME = 120;

    public static function b64url_encode(string $data): string
    {
        return rtrim(strtr(base64_encode($data), '+/', '-_'), '=');
    }

    public static function b64url_decode(string $text): string
    {
        $raw = base64_decode(strtr($text, '-_', '+/'), true);
        if ($raw === false) {
            throw new gahk_token_error('not base64url');
        }

        return $raw;
    }

    public static function fingerprint(string $public_key): string
    {
        return hash('sha256', $public_key);
    }

    /**
     * The claims inside `$token`, or gahk_token_error if it does not open with `$secret_key`.
     */
    public static function open(string $token, string $secret_key): array
    {
        if (strlen($secret_key) !== SODIUM_CRYPTO_BOX_SECRETKEYBYTES) {
            throw new gahk_token_error('bad secret key');
        }
        $raw = self::b64url_decode($token);
        $head = 1 + SODIUM_CRYPTO_BOX_PUBLICKEYBYTES + SODIUM_CRYPTO_AEAD_CHACHA20POLY1305_IETF_NPUBBYTES;
        if (strlen($raw) < $head + SODIUM_CRYPTO_AEAD_CHACHA20POLY1305_IETF_ABYTES || ord($raw[0]) !== self::VERSION) {
            throw new gahk_token_error('unknown token format');
        }
        $ephemeral = substr($raw, 1, SODIUM_CRYPTO_BOX_PUBLICKEYBYTES);
        $nonce = substr($raw, 1 + SODIUM_CRYPTO_BOX_PUBLICKEYBYTES, SODIUM_CRYPTO_AEAD_CHACHA20POLY1305_IETF_NPUBBYTES);
        $ciphertext = substr($raw, $head);
        $public = sodium_crypto_scalarmult_base($secret_key);
        try {
            $shared = sodium_crypto_scalarmult($secret_key, $ephemeral);
        } catch (SodiumException $e) {
            throw new gahk_token_error('bad ephemeral key');
        }
        $key = hash_hkdf('sha256', $shared, 32, self::LABEL, $ephemeral . $public);
        $plaintext = sodium_crypto_aead_chacha20poly1305_ietf_decrypt($ciphertext, self::LABEL, $nonce, $key);
        if ($plaintext === false) {
            throw new gahk_token_error('the token does not open with this key');
        }
        $claims = json_decode($plaintext, true);
        if (!is_array($claims)) {
            throw new gahk_token_error('not JSON');
        }

        return $claims;
    }

    /**
     * '' when the claims are good for a login now, else why not: 'format', 'expired' or 'host'.
     */
    public static function check(array $claims, int $now, string $imap_host): string
    {
        foreach (['jti', 'address', 'password', 'name', 'imap_host'] as $field) {
            if (!isset($claims[$field]) || !is_string($claims[$field])) {
                return 'format';
            }
        }
        foreach (['v', 'iat', 'exp'] as $field) {
            if (!isset($claims[$field]) || !is_int($claims[$field])) {
                return 'format';
            }
        }
        if ($claims['v'] !== self::VERSION || $claims['jti'] === '' || $claims['address'] === '') {
            return 'format';
        }
        if ($claims['exp'] - $claims['iat'] > self::MAX_LIFETIME
            || $claims['iat'] > $now + self::CLOCK_SKEW
            || $claims['exp'] < $now - self::CLOCK_SKEW
        ) {
            return 'expired';
        }
        if (strcasecmp($claims['imap_host'], $imap_host) !== 0) {
            return 'host';
        }

        return '';
    }
}

/**
 * The tokens already used, by jti, kept until well past their expiry. In its own SQLite file in the
 * volume, beside Roundcube's database: a token is single-use across restarts too.
 */
final class gahk_token_store
{
    private PDO $db;

    public function __construct(string $path)
    {
        $this->db = new PDO('sqlite:' . $path);
        $this->db->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
        $this->db->exec('PRAGMA busy_timeout = 5000');
        $this->db->exec('CREATE TABLE IF NOT EXISTS used_tokens (jti TEXT PRIMARY KEY, expires INTEGER NOT NULL)');
    }

    /**
     * True the first time a jti is seen, false every time after.
     */
    public function claim(string $jti, int $expires, int $now): bool
    {
        $prune = $this->db->prepare('DELETE FROM used_tokens WHERE expires < ?');
        $prune->execute([$now - 10 * gahk_token_crypto::CLOCK_SKEW]);
        $insert = $this->db->prepare('INSERT OR IGNORE INTO used_tokens (jti, expires) VALUES (?, ?)');
        $insert->execute([$jti, $expires]);

        return $insert->rowCount() === 1;
    }
}
