<?php

// A wiki session lasts only as long as the intranet still lets the resident in, and Netværksgruppen
// are the wiki's administrators only as long as they are Netværksgruppen. Nothing in the intranet
// tells the wiki when either changes, so every request looks at the resident's standing — which
// Standing asks of the intranet's database at most every five minutes, and remembers for outages.
//
// Each request, for the account behind the session (onSessionCheckInfo):
//   - not tied to a resident (a session from before this shipped)  -> dropped; logging in links it.
//   - resident deactivated, deleted, or the kitchen account         -> dropped, and every other
//     session and "remember me" cookie of the account with it.
//   - its name or real name no longer matches the intranet          -> dropped; logging in again
//     renames and updates the account (WikiAccount). The name is the e-mail address; the account
//     itself carries no e-mail address to compare.
// When the intranet's database cannot answer, the last known standing stands in, admin rights
// included: an outage there should not sign everyone out of the wiki. Someone the wiki knows nothing
// about yet keeps their session without admin rights. Nobody can log in meanwhile.
//
// Admin rights come from the intranet and nowhere else. They are *implicit* groups
// (onUserEffectiveGroups), never written to user_groups, so they cannot outlive the role; the flip
// side is that Special:ListUsers does not show them. Admin groups stored in the wiki (ADMIN_GROUPS,
// granted by hand or left over from the old wiki) are ignored, for every account; the
// GahkAuthLogin:StripAdminGroups maintenance script removes them once, so the wiki's own lists agree.
// Other groups (bot, ...) are left alone.

namespace Gahk;

use MediaWiki\Deferred\DeferredUpdates;
use MediaWiki\MediaWikiServices;
use MediaWiki\Session\SessionManager;
use MediaWiki\User\User;

class GahkSession
{
    /** Groups that only the intranet hands out. Stored memberships of these are ignored. */
    const ADMIN_GROUPS = ['sysop', 'bureaucrat', 'interface-admin', 'suppress'];

    /** @var array<int, bool> per wiki user id: are they an admin, for this request */
    private static $admin = [];

    public static function onSessionCheckInfo(&$reason, $info, $request, $metadata, $data)
    {
        $userInfo = $info->getUserInfo();
        if ($userInfo === null || $userInfo->isAnon() || !self::enforced()) {
            return true;
        }
        $uid = $userInfo->getId();
        $account = WikiAccount::load($uid);
        if ($account === null) {
            return true; // No such account: MediaWiki rejects the session itself.
        }
        if ($account['resident'] === null) {
            $reason = 'GahkSession: account not tied to a resident; log in again';
            return false;
        }

        try {
            $standing = Standing::of($account['resident']);
        } catch (ResidentDirectoryUnavailable $e) {
            self::$admin[$uid] = false;
            return true;
        }

        if ($standing === null || !$standing['allowed']) {
            $reason = "GahkSession: resident {$account['resident']} may no longer use the wiki";
            // After the request: invalidating saves the account, which is no job for a session check.
            DeferredUpdates::addCallableUpdate(static function () use ($uid) {
                SessionManager::singleton()->invalidateSessionsForUser(User::newFromId($uid));
            });
            return false;
        }

        if ($account['name'] !== WikiAccount::nameFor($standing['email'])
            || $account['real_name'] !== WikiAccount::realNameFor($standing)
        ) {
            $reason = 'GahkSession: account out of date with the intranet; log in again';
            return false;
        }

        self::$admin[$uid] = $standing['admin'];
        return true;
    }

    public static function onUserEffectiveGroups($user, &$groups)
    {
        if (!self::enforced()) {
            return;
        }
        $groups = array_values(array_diff($groups, self::ADMIN_GROUPS));
        if (!$user->isRegistered()) {
            return;
        }
        $uid = $user->getId();
        if (!array_key_exists($uid, self::$admin)) {
            // Someone other than the session's user (or a request without a session check).
            self::$admin[$uid] = self::isAdmin($uid);
        }
        if (self::$admin[$uid]) {
            // sysop: the sidebar and other MediaWiki: pages, protection, deletion, blocks.
            // interface-admin: site-wide CSS and JavaScript.
            $groups[] = 'sysop';
            $groups[] = 'interface-admin';
        }
    }

    /**
     * @param int $uid
     * @return bool
     */
    private static function isAdmin($uid)
    {
        $account = WikiAccount::load($uid);
        if ($account === null || $account['resident'] === null) {
            return false;
        }
        try {
            $standing = Standing::of($account['resident']);
        } catch (ResidentDirectoryUnavailable $e) {
            return false;
        }
        return $standing !== null && $standing['allowed'] && $standing['admin'];
    }

    /**
     * Only while residents log in through GahkAuthLogin. The emergency procedure in LocalSettings.php
     * swaps that provider for local passwords, to let in an administrator made from the server shell;
     * that account is tied to no resident and holds its rights as stored groups, so checking it would
     * sign it straight out again and strip its rights.
     *
     * @return bool
     */
    private static function enforced()
    {
        $auth = MediaWikiServices::getInstance()->getMainConfig()->get('AuthManagerAutoConfig');
        return isset($auth['primaryauth']['gahk']);
    }
}
