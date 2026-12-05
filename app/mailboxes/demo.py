"""Demo group mailboxes for `manage.py seed_demo`, so /mail/ and /admin/postkasser have something to
show on a fresh checkout:

  * indstillingen@, regnskab@ and bierkeller@, each linked to its embedsgruppe, so whoever is in one
    of those groups this month finds it on /mail/;
  * pr@, linked to no group and given to beboer@ by admin@ until the end of next month, so beboer@
    always has one to open and the mailbox page shows a person given it one by one;
  * regnskab@ with a new password waiting for "Bekræft", and a failed connection check;
  * it@ is not seeded: MAIL_EXCLUDED_ADDRESSES keeps it out.

The passwords are DEMO_PASSWORD, which a local test mail server (GreenMail, see DEPLOY.md §6a)
accepts. Nothing here is a real password.
"""

import random
from datetime import datetime, timedelta

from core.models import Workgroup
from residents.models import Resident

from . import secrets
from .models import Mailbox, MailboxAssignment

DEMO_PASSWORD = "demo-adgangskode"  # noqa: S105  # nosec B105 — demo data for a local test server

# address: (sender name, embedsgruppe or None)
MAILBOXES = {
    "indstillingen@gahk.dk": ("Indstillingen – GAHK", "Indstillingen"),
    "regnskab@gahk.dk": ("Regnskabsgruppen – GAHK", "Regnskabsgruppen"),
    "bierkeller@gahk.dk": ("Ølkælderen – GAHK", "Ølkælderen"),
    "pr@gahk.dk": ("PR – GAHK", None),
}


def seed(residents: list[Resident], now: datetime, rng: random.Random) -> int:
    """Create the mailboxes. Returns how many were made. No rng, so later draws stay as they were."""
    by_email = {r.email: r for r in residents}
    made = 0
    for address, (name, group) in MAILBOXES.items():
        mailbox = Mailbox.objects.create(
            address=address,
            name=name,
            password_encrypted=secrets.encrypt(DEMO_PASSWORD),
            last_check_at=now - timedelta(days=2),
            last_check_ok=True,
        )
        if group:
            mailbox.workgroups.set(Workgroup.objects.filter(name=group))
        made += 1
    regnskab = Mailbox.objects.get(address="regnskab@gahk.dk")
    regnskab.pending_password_encrypted = secrets.encrypt(DEMO_PASSWORD + "-ny")
    regnskab.pending_since = now - timedelta(hours=3)
    regnskab.pending_by = by_email.get("admin@gahk.dk")
    regnskab.last_check_ok = False
    regnskab.last_check_error = "[AUTHENTICATIONFAILED] Authentication failed."
    regnskab.save()
    if "beboer@gahk.dk" in by_email:
        today = now.date()
        next_month_end = (today.replace(day=1) + timedelta(days=62)).replace(day=1) - timedelta(days=1)
        MailboxAssignment.objects.create(
            mailbox=Mailbox.objects.get(address="pr@gahk.dk"),
            account=by_email["beboer@gahk.dk"],
            reason="Hjælper PR-gruppen med forårsfesten",
            starts_on=today - timedelta(days=10),
            ends_on=next_month_end,
            granted_by=by_email.get("admin@gahk.dk"),
        )
    return made
