# Feature: Webmail — the groups' mailboxes, opened from intern

The groups' mailboxes (indstillingen@gahk.dk, regnskab@gahk.dk, …) stay at the mail provider
(one.com). Residents open them in Roundcube at **webmail.gahk.dk** from **Mail** on intern
(`/mail/`), and never know or share a password: access follows the group, and the password goes
from intern to webmail inside a sealed, single-use login token. There is no password form.

## /mail/ (every resident)

- **Mail** in the sidebar (Værktøjer) for every resident, also those who may open nothing.
- Lists the mailboxes the person may open, each with **Åbn webmail**, which opens webmail in a new
  tab, logged in. Under each address it says why they have access: *Adgang gennem din embedsgruppe
  Regnskab på månedens liste*, or *Tildelt adgang, udløber efter 31. januar 2027* (*uden slutdato*
  when there is no last day). Both lines show when both hold. With none, the page says *Du har ikke adgang til nogen postkasser* and that access
  comes from your embedsgruppe on the month's list or from an administrator.
- Webmail sends people back here with a reason (`?webmail=…`), shown as a message: the token could
  not be used (*fejl*), the provider refused the login (*login*), intern and webmail name different
  mail servers (*server*), the session ended (*udloebet*), or they logged out (*ud*).

## Who may open a mailbox

Decided in `mailboxes.access` and nowhere else.

- A mailbox is linked to **zero or more embedsgrupper**. Members of a linked group on the **active
  month's list** may open it, so access changes by itself when the month changes. Next month's
  list gives nothing until that month starts.
- An administrator can also **give a person a mailbox**, with a reason and optionally a last day.
  Some addresses belong to no group and are only given this way. Ending it takes effect at once.
- Addresses in `MAIL_EXCLUDED_ADDRESSES` (default `it@gahk.dk`) are never managed here: they cannot
  be added and never show on `/mail/`, whatever the rows say.
- Shaped to move onto the access stack (accounts, Django groups, dated grants): the assignment has
  `access.Grant`'s fields and queryset, and the two functions in `access.py` become "the list's
  embedsgrupper + grants".

## Opening webmail

- **Åbn webmail** is a POST with CSRF. intern checks access again and makes a token holding the
  address, the password, the identity's name and intern's IMAP server, valid for **60 seconds**,
  single-use, **sealed to webmail's public key**. The response page posts it to webmail at once (a
  small script, with a button if scripts are off). It is never in a URL; the page is `no-store`
  and `no-referrer`.
- With no pending password, the current one is used without testing it first: webmail's login says
  soon enough if it is wrong.
- With a **pending** password (below), intern logs in over IMAP with the current one, then the
  pending one. If only the pending one works, it becomes current at once (*Den nye adgangskode blev
  taget i brug ved åbning af webmail*), as if the administrator had clicked Bekræft. If neither
  works, the person is told so and no token is made.
- Every opening is in the audit trail: who, which mailbox, when.

## Webmail (webmail.gahk.dk)

- Roundcube's official image, pinned to a patch release, with our plugin `gahk_token` and
  configuration (`webmail/`). Its own Coolify app; DEPLOY.md §6a.
- **Login only with a token.** The plugin opens it, refuses it if it is expired (60 s, 30 s clock
  margin), already used (kept in its own SQLite table) or names another IMAP server, then logs in.
  A typed password is refused. The login page, logging out and every failure lead to intern's
  `/mail/`. After a refused token intern fetches webmail's key again, in case it changed.
- On login the mailbox's sender identity is named after the group ("Indstillingen – GAHK") if it
  has no name, or created if missing.
- **Danish defaults**: language, time zone Europe/Copenhagen, the widescreen layout, the Elastic
  skin, product name *GAHK Webmail*. Each person can still change their own.
- **Sessions end.** Roundcube keeps the mailbox password in the session (encrypted with its
  `des_key`) for the session's life, so:
  - idle timeout 60 minutes;
  - a **soft cap of 4 hours**: after it, the next request ends the session, **except inside the
    compose window**, which is never cut off. Saving a draft keeps it open; sending or leaving
    compose then ends the session;
  - drafts are saved to the mailbox's Drafts folder **every minute**, so at most about a minute of
    text is ever at risk, and only if the tab dies.
- Webmail never calls intern and stores no mailbox password beyond the session.

## Keys

- **Webmail's token key pair** (X25519) and its `des_key` are made on first start in webmail's
  volume if missing. The private key never leaves the volume.
- The public key is at `https://webmail.gahk.dk/.well-known/gahk-webmail-key`. intern fetches it over
  HTTPS (certificate checked), caches it for five minutes, and shows its fingerprint on
  `/admin/postkasser`.
- **A different key** is written to the audit trail with the old and new fingerprints, and every
  administrator gets a **Kritisk** notification. It is expected only when webmail's volume was lost
  or replaced. The first key ever seen is only recorded.
- **The token**: an ephemeral X25519 key, HKDF-SHA256 with its own label, ChaCha20-Poly1305; opened in
  PHP with the built-in sodium extension. CI checks both sides agree (`ci-webmail.yml`).

## Passwords (administrators, /admin/postkasser)

- **Generér ny adgangskode** makes 24 random characters (upper and lower case, digits and `-_.!`,
  no look-alikes), saved encrypted as *pending*, and shows it **once**, on that response. It is never
  shown again. A second click does not replace a pending password unless *Erstat* is ticked, so a
  reloaded page cannot swap the password being typed in at the provider.
- The current password stays in use until **Bekræft**: intern logs in over IMAP with the pending
  one. If it works, it becomes current and the old one is deleted; if not, nothing changes and the
  provider's answer is shown. **Kassér** drops a pending password.
- **Tjek forbindelse** (per address, on the list and the mailbox's page) logs in over IMAP now with
  the current password and shows and keeps the result.
- **At rest** the passwords are Fernet-encrypted with a key derived from `DJANGO_SECRET_KEY` and the
  label `gahk.mailboxes.password`. After rotating the secret key, keep the old one in
  `DJANGO_SECRET_KEY_FALLBACKS`: a password opened with an old key is encrypted again with the new
  one.
- **Never shown**: passwords do not appear in logs, the audit trail (the fields are redacted), the
  Django admin (the fields are excluded, and it is read-only) or any page after generation.

## The administrator's pages

- **/admin/postkasser**: every address with its embedsgrupper, the people given it, whether login
  works and whether a new password waits; **Ny postkasse**; webmail's key fingerprint, since when,
  and **Hent nøglen nu**. Linked from the site-admin front page.
- **A mailbox's page**, top to bottom: who can open it now, from the embedsgrupper and given one
  by one, with **Afslut**, and **Giv adgang** (person, reason, last day); its password and the
  actions above; its name and embedsgrupper. The address cannot be changed: another address is another mailbox.
- Only for the `administrator` role, like the rest of /admin/.

## Audit trail

- Recorded: a mailbox created or changed, a password generated, confirmed, failing confirmation,
  promoted on opening, discarded or re-encrypted, a connection check and its result, a person given
  or losing a mailbox, every opening, and webmail's key first seen or changed.
- The password fields are redacted: the trail says a password changed, never what it is.

## Settings

| Setting | Default | |
|---|---|---|
| `WEBMAIL_URL` | `https://webmail.gahk.dk` | intern |
| `MAIL_IMAP_HOST`, `MAIL_IMAP_PORT` | `imap.one.com`, `993` | both apps; must agree |
| `MAIL_SMTP_HOST`, `MAIL_SMTP_PORT` | `send.one.com`, `465` | both apps; intern only documents them |
| `MAIL_EXCLUDED_ADDRESSES` | `it@gahk.dk` | intern |
| `DJANGO_SECRET_KEY_FALLBACKS` | empty | intern |
| `INTERN_URL` | `https://intern.gahk.dk` | webmail: where it sends people back |
| `WEBMAIL_SESSION_CAP` | `14400` (4 h) | webmail |

## CardDAV

one.com runs a sabre/dav server at `caldav.one.com`, and `/addressbooks/` asks for Basic auth, so
it is most likely CardDAV (`https://caldav.one.com/addressbooks/users/<address>/contacts`). Not
documented by one.com and not tried with a login. Not built: Roundcube's `carddav` plugin could use
it with the session's login.

## Decisions

- **Roundcube, not our own mail client**: the provider keeps the mail; webmail only shows it.
- **A token sealed to webmail's key, not a shared secret**: nothing needs setting up on either side,
  the private key never leaves webmail, and intern notices a different key. No new Python package:
  `cryptography` was already installed.
- **intern holds the passwords** so that residents never do. It holds none for the excluded addresses.
- **The soft cap lives in the plugin**: Roundcube's own lifetime is idle-only, and an open tab keeps
  a session alive for ever.
- **CI's webmail job runs only when webmail, the mailboxes app, the lock file or the job changes**,
  in a workflow of its own that `ci.yml` calls.
