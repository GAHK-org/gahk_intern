"""What the audit trail keeps of the group mailboxes. Never a password: those fields are redacted, so
the trail says a password changed and not what it is."""

from audit import trail

from .models import Mailbox, MailboxAssignment, WebmailKey

trail.register(
    Mailbox,
    "mailboxes.mailbox",
    name=lambda m: m.address,
    label="Postkasse",
    redact={"password_encrypted", "pending_password_encrypted"},
    labels={
        "address": "Adresse",
        "name": "Afsendernavn",
        "workgroups": "Embedsgrupper",
        "password_encrypted": "Adgangskode",  # nosec B105 — a field label, not a secret
        "pending_password_encrypted": "Ventende adgangskode",  # nosec B105
        "pending_since": "Ventende siden",
        "pending_by": "Ventende lavet af",
        "last_check_at": "Sidst tjekket",
        "last_check_ok": "Login virkede",
        "last_check_error": "Fejl ved tjek",
        "created_at": "Oprettet",
    },
)

trail.register(
    MailboxAssignment,
    "mailboxes.assignment",
    name=lambda a: f"{a.mailbox.address}: {a.account.full_name or a.account.email}",
    label="Postkasse-adgang",
    labels={
        "mailbox": "Postkasse",
        "account": "Person",
        "reason": "Begrundelse",
        "starts_on": "Første dag",
        "ends_on": "Sidste dag",
        "granted_by": "Givet af",
        "created_at": "Oprettet",
    },
)

trail.register(
    WebmailKey,
    "mailboxes.webmail_key",
    name=lambda k: k.fingerprint[:16],
    label="Webmail-nøgle",
    ignore={"last_seen_at"},
    labels={
        "public_key": "Offentlig nøgle",
        "fingerprint": "Fingeraftryk",
        "first_seen_at": "Først set",
        "last_seen_at": "Sidst set",
    },
)

trail.actions(
    {
        "mailboxes.mailbox.created": "Oprettede en postkasse",
        "mailboxes.mailbox.updated": "Rettede en postkasse",
        "mailboxes.password.generated": "Lavede en ny adgangskode til en postkasse",
        "mailboxes.password.confirmed": "Bekræftede en postkasses nye adgangskode",
        "mailboxes.password.confirm_failed": "Den nye adgangskode virkede ikke ved bekræftelse",
        "mailboxes.password.promoted": "Den nye adgangskode blev taget i brug ved åbning af webmail",
        "mailboxes.password.discarded": "Kasserede en ventende adgangskode",
        "mailboxes.password.reencrypted": "Adgangskoden blev krypteret med den nye nøgle",
        "mailboxes.connection.checked": "Tjekkede forbindelsen til en postkasse",
        "mailboxes.assignment.created": "Gav en person adgang til en postkasse",
        "mailboxes.assignment.ended": "Afsluttede en persons adgang til en postkasse",
        "mailboxes.webmail.opened": "Åbnede en postkasse i webmail",
        "mailboxes.webmail_key.first_seen": "Webmails nøgle blev set første gang",
        "mailboxes.webmail_key.changed": "Webmails nøgle er skiftet",
    }
)
