<?php

/*
 * GAHK webmail's configuration. The image's entrypoint includes every /var/roundcube/config/*.php
 * after its own settings, so what is set here wins.
 *
 * The provider's servers come from the same four variables intern reads (app/config/settings.py),
 * with the same defaults, so changing provider is an environment change in both apps. intern puts
 * its MAIL_IMAP_HOST in every login token, and the gahk_token plugin refuses a token that names
 * another server: a half-done change fails loudly instead of sending passwords to the wrong place.
 */

$gahk_env = static function (string $name, string $default): string {
    $value = getenv($name);

    return $value === false || $value === '' ? $default : $value;
};

$gahk_imap_host = $gahk_env('MAIL_IMAP_HOST', 'imap.one.com');

// Implicit TLS on both (993 and 465), certificates checked (PHP's default).
$config['imap_host'] = 'ssl://' . $gahk_imap_host . ':' . $gahk_env('MAIL_IMAP_PORT', '993');
$config['smtp_host'] = 'ssl://' . $gahk_env('MAIL_SMTP_HOST', 'send.one.com') . ':' . $gahk_env('MAIL_SMTP_PORT', '465');
// Send as the mailbox that is logged in.
$config['smtp_user'] = '%u';
$config['smtp_pass'] = '%p';

// Our volume (/var/roundcube/db): Roundcube's SQLite database, and beside it the token key pair,
// des_key and the used-token store, all made on first start by setup/10-gahk-secrets.sh.
$config['des_key'] = trim((string) file_get_contents('/var/roundcube/db/des_key'));
$config['gahk_key_dir'] = '/var/roundcube/db';

// The gahk_token plugin: login only with a token from intern.
$config['plugins'] = array_values(array_unique(array_merge($config['plugins'] ?? [], ['gahk_token'])));
$config['gahk_intern_url'] = $gahk_env('INTERN_URL', 'https://intern.gahk.dk');
$config['gahk_imap_host'] = $gahk_imap_host;
// The soft cap on a session, in seconds: see the plugin.
$config['gahk_session_cap'] = (int) $gahk_env('WEBMAIL_SESSION_CAP', '14400');

// Sessions: the mailbox password lives in the session (encrypted with des_key) for its lifetime.
// Idle timeout in minutes; an open tab keeps it alive, which is why the plugin also has its cap.
$config['session_lifetime'] = 60;
$config['session_samesite'] = 'Lax';
$config['use_https'] = true;
// Drafts are saved to the mailbox's Drafts folder every minute while writing.
$config['draft_autosave'] = 60;

// Danish defaults, so a fresh database looks right. Each user can still change their own.
$config['product_name'] = 'GAHK Webmail';
$config['language'] = 'da_DK';
$config['timezone'] = 'Europe/Copenhagen';
$config['skin'] = 'elastic';
$config['layout'] = 'widescreen';
$config['date_format'] = 'd-m-Y';
$config['time_format'] = 'H:i';

// No password form, so nothing to remember on it; no installer, ever.
$config['login_autocomplete'] = 0;
$config['enable_installer'] = false;
// Behind Coolify's Traefik: trust its X-Forwarded-* for the client's address in the logs.
$config['proxy_whitelist'] = ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'];
