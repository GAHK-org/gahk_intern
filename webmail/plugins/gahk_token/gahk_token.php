<?php

require_once __DIR__ . '/gahk_token_crypto.php';

/**
 * GAHK webmail: login only with a token from intern, and sessions that end.
 *
 *  - intern's /mail/ posts a sealed, single-use token to ?_task=login&_action=plugin.gahk_token.
 *    It holds a group mailbox's address and password; we open it, refuse it if it is expired, used,
 *    or names another IMAP server, and log in with it. Webmail never calls intern.
 *  - There is no password form: every other login is refused, and the login page, logging out and
 *    every failure lead back to intern's /mail/ (with ?webmail=<code> saying why).
 *  - The mailbox's identity gets the group's name ("Indstillingen – GAHK") if it has none.
 *  - A soft cap on the session: after gahk_session_cap seconds the next request ends it, except
 *    inside the compose window, which is never cut off. Sending or leaving compose then ends it.
 *    Roundcube's own session_lifetime is idle-only, and an open tab pings it every minute.
 *
 * Settings (config/gahk.inc.php): gahk_intern_url, gahk_imap_host, gahk_key_dir, gahk_session_cap.
 */
class gahk_token extends rcube_plugin
{
    private const SESSION_LOGIN_AT = 'gahk_login_at';
    // Actions of the compose window itself; their requests never end a capped session.
    private const COMPOSE_ACTIONS = [
        'compose', 'send', 'upload', 'remove-attachment', 'rename-attachment', 'display-attachment',
        'autocomplete', 'search-contacts', 'list-contacts', 'group-expand',
    ];

    private rcmail $rc;
    private ?array $claims = null;
    // Why the person is being sent back to intern, when the login page is reached: ?webmail=<code>.
    private string $reason = '';

    #[\Override]
    public function init()
    {
        $this->rc = rcmail::get_instance();
        $this->add_hook('startup', [$this, 'startup']);
        $this->add_hook('authenticate', [$this, 'authenticate']);
        $this->add_hook('login_after', [$this, 'login_after']);
        $this->add_hook('login_failed', [$this, 'login_failed']);
        $this->add_hook('logout_after', [$this, 'logout_after']);
        $this->add_hook('unauthenticated', [$this, 'unauthenticated']);
    }

    public function startup($args)
    {
        if ($args['task'] === 'login' && $args['action'] === 'plugin.gahk_token') {
            $this->receive_token();
            // Roundcube's own login runs from here, with the credentials from `authenticate`.
            $args['action'] = 'login';

            return $args;
        }
        if (!empty($_SESSION['user_id'])) {
            $this->enforce_cap($args['task'], (string) $args['action']);
        }

        return $args;
    }

    public function authenticate($args)
    {
        if ($this->claims === null) {
            // Not from a token: nobody logs in with a typed password here.
            $args['abort'] = true;
            $args['valid'] = false;

            return $args;
        }
        $args['user'] = $this->claims['address'];
        $args['pass'] = $this->claims['password'];
        $args['valid'] = true;
        $args['cookiecheck'] = false;
        $args['abort'] = false;

        return $args;
    }

    public function login_after($args)
    {
        $_SESSION[self::SESSION_LOGIN_AT] = time();
        if ($this->claims !== null) {
            $this->ensure_identity(strtolower($this->claims['address']), $this->claims['name']);
        }

        return $args;
    }

    public function login_failed($args)
    {
        // The provider refused the password intern sent.
        $this->back($this->claims !== null ? 'login' : '');
    }

    public function logout_after($args)
    {
        $this->reason = 'ud';

        return $args;
    }

    public function unauthenticated($args)
    {
        $reason = $this->reason;
        if ($reason === '' && (!empty($args['error']) || (($_GET['_err'] ?? '') === 'session'))) {
            $reason = 'udloebet';
        }
        $this->back($reason);
    }

    // --- the token --------------------------------------------------------------------------------

    private function receive_token(): void
    {
        $token = rcube_utils::get_input_string('_gahk_token', rcube_utils::INPUT_POST);
        if ($token === '' || $_SERVER['REQUEST_METHOD'] !== 'POST') {
            $this->back('fejl');
        }
        $dir = $this->rc->config->get('gahk_key_dir', '/var/roundcube/db');
        try {
            $secret = gahk_token_crypto::b64url_decode(trim((string) @file_get_contents($dir . '/gahk-token.key')));
            $claims = gahk_token_crypto::open($token, $secret);
        } catch (gahk_token_error $e) {
            rcube::write_log('errors', 'gahk_token: token refused: ' . $e->getMessage());
            $this->back('fejl');
        }
        $problem = gahk_token_crypto::check($claims, time(), (string) $this->rc->config->get('gahk_imap_host'));
        if ($problem !== '') {
            rcube::write_log('errors', "gahk_token: token refused: {$problem}");
            $this->back($problem === 'host' ? 'server' : 'fejl');
        }
        $store = new gahk_token_store($dir . '/gahk-tokens.db');
        if (!$store->claim($claims['jti'], $claims['exp'], time())) {
            rcube::write_log('errors', 'gahk_token: token refused: already used');
            $this->back('fejl');
        }
        $this->claims = $claims;
    }

    private function ensure_identity(string $address, string $name): void
    {
        $user = $this->rc->user;
        foreach ($user->list_identities() as $identity) {
            if (strtolower((string) $identity['email']) === $address) {
                if (trim((string) $identity['name']) === '' && $name !== '') {
                    $user->update_identity($identity['identity_id'], ['name' => $name]);
                }

                return;
            }
        }
        $user->insert_identity(['email' => $address, 'name' => $name, 'standard' => 1]);
    }

    // --- the session cap -------------------------------------------------------------------------

    private function enforce_cap(string $task, string $action): void
    {
        $at = $_SESSION[self::SESSION_LOGIN_AT] ?? null;
        if (!is_int($at)) {
            $_SESSION[self::SESSION_LOGIN_AT] = time();

            return;
        }
        if (time() - $at < (int) $this->rc->config->get('gahk_session_cap', 4 * 3600) || self::in_compose($task, $action)) {
            return;
        }
        $this->reason = 'udloebet';
        // Roundcube then answers as for any ended session: an ajax call gets its session_error, a
        // page the login page, which `unauthenticated` turns into the way back to intern.
        $this->rc->kill_session();
    }

    /**
     * Whether this request belongs to an open compose window: one of its own actions, or a
     * background call (keep-alive, refresh, spell check) made by a page that is the compose window.
     * A page load from compose to anywhere else is leaving it.
     */
    public static function in_compose(string $task, string $action): bool
    {
        if ($task === 'mail' && in_array($action, self::COMPOSE_ACTIONS, true)) {
            return true;
        }
        if (empty($_REQUEST['_remote'])) {
            return false;
        }
        parse_str((string) parse_url($_SERVER['HTTP_REFERER'] ?? '', PHP_URL_QUERY), $query);

        return ($query['_action'] ?? '') === 'compose';
    }

    // --- back to intern --------------------------------------------------------------------------

    /**
     * Ends the request with a redirect to intern's /mail/, saying why.
     */
    private function back(string $reason): never
    {
        $url = rtrim((string) $this->rc->config->get('gahk_intern_url', 'https://intern.gahk.dk'), '/') . '/mail/';
        if ($reason !== '') {
            $url .= '?webmail=' . rawurlencode($reason);
        }
        header('Cache-Control: no-store');
        header('Location: ' . $url, true, 303);
        exit;
    }
}
