<?php

// Removes every stored membership of the admin groups (GahkSession::ADMIN_GROUPS: sysop, bureaucrat,
// interface-admin, suppress) from every account, with no exceptions. Run once when this version is
// deployed, and again after an emergency administrator (LocalSettings.php) is no longer needed:
//
//     docker exec -u www-data <wiki container> php maintenance/run.php GahkAuthLogin:stripAdminGroups
//
// The wiki already ignores these groups while residents log in through the intranet; the intranet
// alone makes administrators (GahkSession). This makes the wiki's own lists (Special:ListUsers,
// Special:UserRights, preferences) agree. Each removal is in the user rights log, by "Intranettet".
// --dry-run lists what would be removed and changes nothing. Running it twice is harmless.

namespace MediaWiki\Extension\GahkAuthLogin\Maintenance;

use Gahk\GahkSession;
use Gahk\WikiAccount;
use ManualLogEntry;
use Maintenance;
use MediaWiki\User\User;

class StripAdminGroups extends Maintenance
{
    public function __construct()
    {
        parent::__construct();
        $this->addDescription('Remove the stored admin groups (' . implode(', ', GahkSession::ADMIN_GROUPS)
            . ') from every account. The intranet decides who is a wiki administrator.');
        $this->addOption('dry-run', 'List what would be removed, and change nothing');
        $this->requireExtension('GahkAuthLogin');
    }

    public function execute()
    {
        $dryRun = $this->hasOption('dry-run');
        $services = $this->getServiceContainer();
        $groupManager = $services->getUserGroupManager();

        $uids = $this->getPrimaryDB()->newSelectQueryBuilder()
            ->select('ug_user')
            ->distinct()
            ->from('user_groups')
            ->where(['ug_group' => GahkSession::ADMIN_GROUPS])
            ->orderBy('ug_user')
            ->caller(__METHOD__)
            ->fetchFieldValues();
        if (!$uids) {
            $this->output("No account holds a stored admin group.\n");
            return true;
        }

        $performer = $dryRun ? null : User::newSystemUser(WikiAccount::RENAMER, ['steal' => false]);
        if (!$dryRun && $performer === null) {
            $this->fatalError('The name "' . WikiAccount::RENAMER . '" belongs to a person; nothing was changed.');
        }

        $changed = 0;
        foreach ($uids as $uid) {
            $user = User::newFromId((int)$uid);
            // Expired memberships too: they are rows in user_groups all the same.
            $memberships = $groupManager->getUserGroupMemberships($user, User::READ_LATEST);
            $remove = array_values(array_intersect(array_keys($memberships), GahkSession::ADMIN_GROUPS));
            $this->output(($dryRun ? 'Would remove' : 'Removing') . ' ' . implode(', ', $remove)
                . " from \"{$user->getName()}\" (id $uid)\n");
            if ($dryRun || !$remove) {
                continue;
            }
            foreach ($remove as $group) {
                $groupManager->removeUserFromGroup($user, $group);
            }
            $this->logRemoval($performer, $user, $memberships, $remove);
            $changed++;
        }

        $this->output($dryRun
            ? count($uids) . " account(s) would change. Nothing was changed.\n"
            : "$changed account(s) changed.\n");
        return true;
    }

    /**
     * A user rights log entry, as Special:UserRights writes one.
     *
     * @param User $performer
     * @param User $user
     * @param array<string, \MediaWiki\User\UserGroupMembership> $before memberships before
     * @param string[] $removed
     */
    private function logRemoval(User $performer, User $user, array $before, array $removed)
    {
        $oldGroups = array_keys($before);
        $newGroups = array_values(array_diff($oldGroups, $removed));
        $meta = static function (array $groups) use ($before) {
            return array_map(static function ($group) use ($before) {
                return ['expiry' => $before[$group]->getExpiry()];
            }, $groups);
        };

        $entry = new ManualLogEntry('rights', 'rights');
        $entry->setPerformer($performer);
        $entry->setTarget($user->getUserPage());
        $entry->setComment('Kun intranettet gør folk til administratorer af wikien');
        $entry->setParameters([
            '4::oldgroups' => $oldGroups,
            '5::newgroups' => $newGroups,
            'oldmetadata' => $meta($oldGroups),
            'newmetadata' => $meta($newGroups),
        ]);
        $entry->insert();
    }
}

return StripAdminGroups::class;
