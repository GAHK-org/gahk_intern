# Feature: Notifikationer — in-app and push notifications

## What it is, and what it replaces

Notifications are sent for many reasons: a reply to your chat message, a new post on the board, an
event you said ja to being moved, a repair handed to your group, a message from the administrators.
Before this feature every part of the app had its own push subscription (`…/abonner`, with a
`wants_<feature>` column per topic) and its own idea of what to send; nothing was kept, so a push
that was swiped away was gone.

Now there is one `notifications` app that owns all of it:

- **In-app notifications** — a row per recipient, listed in a dropdown in the top bar and on a
  notifications page, with seen/unseen and done state.
- **Push notifications** — one subscription per device, used for every category.
- **Personal settings** — per category: in-app, push and vibration.

Some notifications are both in-app and push; some are **push only** (see Categories).

Features decide **who** is told and **with what wording**; they call
`notifications.services.notify(...)` or `notify_grouped(...)` and never deal with delivery. What is
no longer true is taken back with `withdraw(url=…, category_in=…)`, which also refreshes the open
bells it was in; a withdrawn row is gone from the dropdown and both tabs, whether it was unread,
read or done. `group_key=""` narrows it to ungrouped rows, so it never deletes a collected row that
still names other things; one item comes out of those with `withdraw_collected` (see Grouping), which
refreshes the bells too. A push already shown cannot be taken back. Features never delete rows
themselves.
`core.push` is the transport only (VAPID/pywebpush, device bookkeeping, daily delivery counters).

## Categories

| Group | Key | Default importance | In-app |
|---|---|---|---|
| Den Hurtige | `chat.room.<slug>` — one per room: Den Hurtige, TV-Rezz, G. A. Sportsmann, GAHKroom, M.H.G.A | Normal | **no — push only** |
| Den Hurtige | `chat.replies` — replies to your message | Normal | yes |
| Den Hurtige | `chat.likes` — reactions to your message | Lav | yes |
| Opslagstavlen | `posts.new` | Normal | yes |
| Opslagstavlen | `posts.replies` — comments on your post, replies to your comment | Normal | yes |
| Opslagstavlen | `posts.likes` — reactions to your post or comment | Lav | yes |
| Begivenheder | `events.new` | Normal | yes |
| Begivenheder | `events.changes` — moved or cancelled, for events you said ja to | Høj | yes |
| Begivenheder | `events.personal` — RSVP deadline reminders, moved up from the venteliste | Høj | yes |
| Begivenheder | `events.comments` — comments on events you host, replies to your comment | Normal | yes |
| Begivenheder | `events.likes` — reactions to your comment | Lav | yes |
| Reparationer | `repairs` — new and handed-over tasks for your group | Normal | yes |
| Køkkenvagter | `kitchen` — shifts for sale and unmanned shifts (see kitchen-duty.md) | Normal | yes |
| GAHKFlix | `gahkflix.new` — a video is published | Normal | yes |
| GAHKFlix | `gahkflix.cast` — you are credited in a published video | Normal | yes |
| GAHKFlix | `gahkflix.uploads` — your upload is processed or failed; your request was decided; your unpublished drafts | Normal | yes |
| GAHKFlix | `gahkflix.approvals` — a late edit or a deletion awaits an administrator | Høj | yes |
| GAHKFlix | `gahkflix.drafts` — for administrators: unpublished drafts, weekly and the day before one is deleted | Normal | yes |
| Fotoalbum | `photo_album.approvals` — for Fotogruppen: uploads and new albums awaiting approval, and a daily reminder of those still waiting | Normal | yes |
| System | `system` — about the site itself: downtime, new features | Normal | **always** |
| Generelt | `general` — **the catch-all**: everything without a category of its own, from a notice about your own application to an announcement to the whole kollegium | Normal | **always** |

Groups are shown in this order everywhere (settings page, the by-category view). System and Generelt
come last: they are rare, and the toggles people come to the settings page for are the feature ones.

The room categories are generated from the Den Hurtige channel registry, so adding a channel adds
its toggle. A new message in a room is **push only**: putting every chat message in the in-app list
would bury the notifications that are about *you*. Replies and reactions to your own messages are
in-app *and* push.

### System and Generelt are catch-alls — don't add a category lightly

The settings page is a table every resident scrolls, and each category is another row of toggles. A
feature gets its own category only when its notifications are **recurring and plentiful enough that
somebody would want them off on their own** (new posts, reactions, chat rooms). Everything else uses
an existing one:

- **Generelt** — anything without its own category: one-off messages about the resident's own
  affairs (e.g. "din ansøgning er slettet") and announcements to everyone. Raise `importance` at the
  call site when it matters more than Normal.
- **System** — about the site itself (downtime, new features), not about a resident's own case.

A feature does not get a group just for being a feature: a deleted room application is `general`,
not a new "Søg værelse" group.

System and Generelt can **not** be turned off in-app (`Category.in_app_optional = False`): the list
is where somebody who has push off still sees what the house itself says. Push and vibration for
them can be turned off like any other category.

GAHKFlix's `gahkflix.uploads`, `gahkflix.approvals` and `gahkflix.drafts`, and the photo album's
`photo_album.approvals`, can **not** be turned off in-app either (`in_app_optional = False`), like System and Generelt: they are about something the
resident has to act on. Their push and vibration can be turned off. `gahkflix.new` and
`gahkflix.cast` can be turned off like any other category.

## Importance

Four levels: **Lav**, **Normal**, **Høj**, **Kritisk**. Each category has a default; a call may raise
it. "Someone reacted to your message" is the typical Lav.

- In the dropdown and on the page, the unseen come first, then the most important. Høj and Kritisk
  get a coloured left border and a level label, Kritisk also a tinted background.
- A read Kritisk notification stays in the dropdown until it is marked done.
- **Kritisk overrides every preference** — in-app (where the category has an in-app row), push and
  vibration — so a resident gets it even with the category turned off. The push uses `requireInteraction`, so it stays on screen until
  dismissed.
- No feature sends Kritisk on its own; administrators can, via the broadcast form on the admin page.

## Who is told what

The base audience, `services.everyone()`, is residents with a residency or role assignment in the
active period, plus anyone who owns a push device, plus superusers. Each feature narrows it by its
own access gate (rollout gate, channel roles, invite list), so nobody is notified about something
they would get a 403 on opening. Acting on your own content never notifies you.

- **Den Hurtige**
  - A new message → the room's category, to everyone who may read the room, except the author.
  - A reply → grouped `chat.replies` to the message's author. If the replier ticks "underret alle",
    the room is notified too (except the replier and the author, who already got the reply).
  - A reaction → grouped `chat.likes` to the message's author only, and **only when a reaction is
    created** — changing or removing an emoji never notifies.
- **Opslagstavlen**
  - A new post → `posts.new` to everyone who can open the board, except the author. The body is
    the post as plain text, not Markdown.
  - Comments and reactions → grouped to the post's author only. There is no "underret alle": a
    noticeboard has no single shared audience the way a chat room does.
  - A reply to a comment → also grouped `posts.replies` to that comment's author (per thread); a
    reaction to a comment → grouped `posts.likes` to that comment's author (per comment).
- **Begivenheder**
  - New → `events.new` to the event's audience (the invite list for invite-only events), except the
    organiser.
  - Moved or renamed → `events.changes` to those who said ja, except the organiser. Cancelled → the
    same, titled "Aflyst: …".
  - Comments → grouped `events.comments` to each host (organiser and co-organisers). A reply also
    tells the comment's author (`events.comments`, per thread), if they can still see the event.
  - A reaction to a comment → grouped `events.likes` to the comment's author.
  - RSVP deadline reminders and promotion from the venteliste → `events.personal`.
- **Reparationer** → `repairs` to current holders of the responsible role (Viceværterne for a new
  report or one sent back, Reppergruppen for one handed over), plus administrators and superusers.
  The reporter is not told about their own new report.
- **Køkkenvagter** → `kitchen`. A shift put for sale within 7 days → this month's residents except
  the seller, gone when the shift starts. Unmanned shifts → this month's residents (within 24 hours)
  or those with a negative balance (72 hours; under -10 weekly, 7 days), gone when the last starts.
- **GAHKFlix** → `gahkflix.new` to everyone who can open GAHKFlix, except the uploader;
  `gahkflix.cast` to residents newly credited in a published video; `gahkflix.uploads` to the
  uploader and to whoever asked for a change; `gahkflix.approvals` to the administrators and
  Fotogruppen, except the one asking. Unpublished drafts more than a week old: every Monday each
  uploader gets one `gahkflix.uploads` about theirs and the administrators one `gahkflix.drafts`
  overview; the day before a draft is deleted, its uploader (Høj) and the administrators (Høj) are
  warned once. If GAHKFlix is put behind its rollout gate again, its group is hidden
  on the settings page for residents outside it, and none of them are notified.
- **Fotoalbum** → `photo_album.approvals` to this month's Fotogruppen (the administrators when it has
  nobody) when a resident's request for approval starts — a new album or sub-album, or the first upload
  of a request — grouped into one row per member (`Anders og Bente har uploadet til fotoalbummet`); and a
  daily reminder at 10:20 of the requests that have waited a day, Høj when the oldest goes within
  three days. The uploader hears how their request was decided under `general`. See
  [Photo-album.md](Photo-album.md).
- **@mentions** (`mentions`, Høj) → a resident named with `@` in a post, comment, Den Hurtige message
  or reply, event description or comment, repair or repair note, if they are on this month's alumneliste and can open the thing.
  Naming an embedsgruppe tells everyone in it this month. A resident named directly is told that and
  not that their group was named, and a mention replaces the new-post, new-event, reply or room
  notification they would otherwise also have got. Editing a notice or an event only notifies
  residents the edit newly reaches. See
  [mentions.md](mentions.md).

## In-app notifications

### The dropdown

A button with an unseen-count badge in the top bar opens a dropdown (loaded with htmx on click) with
the **10** first active in-app notifications still to deal with — unseen first, then most important,
then most recent. Its heading and a "Se alle" link both lead to the page; "Se alle" stays at the
bottom of the panel while the list scrolls.

- A read notification leaves the dropdown, unless it is Kritisk.
- A done notification leaves the dropdown, Kritisk too.

### The notifications page — `/notifikationer/`

Lists all active in-app notifications, in two tabs:

- **Aktuelle** (default) — everything not marked done, read or not;
- **Færdige** (`?tab=done`) — what was marked done, most recently done first.

Either tab has two views:

- `?visning=kronologisk` (default) — one list;
- `?visning=kategori` — one section per group, in the group order above. A row whose category has
  since been retired is listed under Generelt rather than erroring.

A read notification that has not changed for **3 days** (`views.OLDER_AFTER`) moves from Aktuelle's
main list to an **Ældre** section below it, newest first, in either view. Unread and Kritisk ones
stay in the main list however old they are. If only old read ones are left, the main list says
"Intet nyt".

Aktuelle is ordered **unseen first, then importance, then most recently updated**. `updated_at`, not
`created_at`: a grouped notification that gains another like is news again, so it moves back up and
becomes unseen.

### Seen / unseen, done

A notification is marked seen (read) when it is clicked — in the app or as a push — or with its
read button.

- Unseen items have a dot and a highlighted background.
- Clicking an item goes through `/notifikationer/<pk>/`, which marks it seen and redirects
  to its target.
- A push names its fan-out (`batch`), not a row, because one payload is shared by every recipient.
  Tapping it goes through `/notifikationer/aabn/<batch>/`, which finds the tapping resident's
  own row in that batch, marks it seen and redirects — this works for push-only rows too.
- A push's links (target, open-link, icon) are absolute, on the intranet's own host
  (intern.gahk.dk). A service worker resolves a relative link against its own origin, and workers
  installed while the intranet lived at gahk.dk/intern/ still hold subscriptions.
- Rows stored before that move pointed at `/intern/…`; a migration dropped the prefix, which
  intern.gahk.dk does not serve (an `/intern/…` path there is a 404).
- Each notification, in the dropdown and on the page, has its own small buttons: **Markér som
  læst** (only while unseen) and **Markér som færdig**. On the Færdige tab it has **Flyt tilbage
  til aktuelle** instead. There is no "mark all".
- Done implies seen: marking an unread notification done marks it read too. Moving it back
  leaves it read, so only a Kritisk one returns to the dropdown.
- A grouped notification that gains another actor is news again: unseen, and out of Færdige.
- The buttons work in place (htmx): the dropdown or the page's list is re-read, and the reader
  keeps their place.
- Redirect targets must be paths on this site (`services.is_site_path`, Django's
  `url_has_allowed_host_and_scheme`), so a stored or broadcast link can never become an open
  redirect.

## Grouping

Some notifications are grouped: you only see the latest state. If Anders likes your message and then
Bente does too, the first notification is replaced by "Anders og Bente reagerede på din besked"; from
three people on it reads "3 personer reagerede på din besked".

- One row per (recipient, `group_key`), e.g. `chat.likes:<post pk>`, rewritten in place, marked
  unseen again and moved to the top.
- The newest actor is named first; the same person acting twice counts once. The 50 most recent
  actors are kept, so the count stops at 50.
- The push carries `tag = group_key`, so the phone replaces the earlier push instead of stacking a
  new one.

Grouped: replies and reactions on Den Hurtige and Opslagstavlen, and comments on events.

New GAHKFlix videos are grouped the other way round — by the videos, not by who acted
(`notify_collected`): each resident has one `gahkflix.new` row per 24-hour window, "Ny på GAHKFlix:
Revyen", then "Ny på GAHKFlix: Julefrokosten og Revyen", from three on "Ny på GAHKFlix: Sommerfesten
og 2 andre". A window opens when a video comes out (its publishing, or its premiere for a scheduled
one) with no window open, and holds every video out before it is 24 hours old: 23:59:59 after the first
joins it, exactly 24 hours after opens the next. A row holds only what that resident was told (an
uploader is not told about their own video), a video already in it is not added or pushed again, and a
video taken back (`withdraw_collected`) leaves the others in it, quietly. Its cast's notifications,
and any ungrouped `gahkflix.new` row for it from before videos were collected, are taken back with
`withdraw(…, group_key="")`; both refresh the open bells. A single video keeps its own
title ("Premiere på GAHKFlix: …" for a premiere) and link; two or more link to GAHKFlix's front page.

## Settings page — `/notifikationer/indstillinger`

Personal settings for each resident. **They apply to the resident, not the device**: what you get
told is chosen once, and every device you have subscribed follows it.

- A card per group, each with a table: category, **I appen**, **Push**, **Vibration**. Push-only
  rooms show "—" for in-app; System and Generelt show their in-app box ticked and disabled.
- **By default, everything is enabled.** Preferences are stored as exceptions: a category set back
  to all-on has its row deleted.
- **A toggle per chat room.** Each room shows an indicator in its header — 🔔 "Lyd til" when the
  room's push is on, 🔕 "Lyd fra" when it is off — that links to `…/indstillinger#rum-<slug>`, where that room's row is
  highlighted.
- **Vibration**
  - on/off in general;
  - per category;
  - by importance: "vibrate only for importance X and above".

  Vibration is implemented as a **silent push** (`silent: true` in the service worker): browsers do
  not let a page choose "sound but no vibration", so "no vibration" means no sound either. The
  notification is still shown.
- The page also shows this device's push subscription (see below).

## Push subscription

**One subscription per device**, not one per part of the app. A `PushSubscription` (one browser on
one device) receives every category the resident has push on for.

The resident is prompted to subscribe in three places:

- the **dashboard** and **Den Hurtige** — a prompt shown only while this device is not subscribed;
- the **settings page** — always shown, with the current state and an unsubscribe button.

The widget asks the server for the device's state, because the browser can only say that *some*
subscription exists: *subscribed for you*, *subscribed for another resident* (a shared browser —
subscribing takes it over), or *not subscribed*. Endpoint: `POST /notifikationer/enhed`
(subscribe / unsubscribe / status). Unsubscribing is scoped to the resident, so one person cannot
remove another's phone by replaying its endpoint.

A device that the push service reports as gone (404/410) is deleted; other failures are counted
(`failure_count`), and a success resets the count and stamps `last_success_at`.

## TTL and retention

Every notification has a TTL, used both as the push's TTL and as the in-app row's `expires_at`. It
should last as long as what it is about. A feature may pass its own expiry; otherwise the
**category's lifetime** applies (`Category.lifetime` in `notifications/categories.py`):

| What | Lifetime |
|---|---|
| A mention (`mentions`) | **2 days** |
| A call for action (`gahkflix.approvals`, `photo_album.approvals`) | **30 days**, the longest a request can stay open, so it never expires before it is decided |
| A new event, a change or cancellation, a waiting-list promotion | **until the event is over** (its end, or its start when it has no end) |
| An RSVP deadline reminder | the deadline |
| A Den Hurtige message, and replies, reactions and mentions in it | the **message's own expiry** |
| Everything else | **7 days** |

A notification about an event that is already over is not sent at all.

Expiry is a comparison, not a sweep, so a row leaves the lists the moment its TTL runs out. The rows
themselves are deleted **30 days after expiry** by a nightly Celery beat task (03:30), so the admin
statistics still have a month to count them.

## Admin page — `/admin/notifikationer`

Administrators only.

- **Devices** — active push subscriptions grouped per resident (device, created, last delivered,
  failures in a row), with **Annullér** to cancel (delete) a subscription.
- **Statistics** for the last 7 and 30 days: notifications sent, seen and pushed — by category and by
  importance — plus push deliveries per day (delivered, failed, devices removed).
- **Broadcast** — send a System or Generelt notification, at any importance, with a title, body and
  on-site link, to everyone.

## Routes

`/notifikationer/` (page), `seneste` (dropdown), `indstillinger` (settings), `enhed` (device
subscription, POST), `<pk>/` (open an item), `<pk>/seen`, `<pk>/done` and `<pk>/not-done` (an
item's buttons, POST), `aabn/<uuid>/` (open a push). Namespaced `notifications:`. Admin: `siteadmin:notifications` and
`siteadmin:notification_device_cancel`. The sidebar has a **Notifikationer** entry.

## Data model

- `Notification` — recipient, category, importance, title, body, url, `batch` (uuid shared by one
  fan-out), `group_key`, `actors` (JSON, for grouped titles), `in_app`, `pushed`, `created_at`,
  `updated_at`, `expires_at`, `seen_at`, `done_at`. A row is written for a recipient who gets it in-app or by
  push; one who would get neither gets no row.
- `NotificationPreference` — resident × category: `in_app`, `push`, `vibrate`. Exists only when
  different from all-on.
- `NotificationSettings` — per resident: `vibrate` and `vibrate_min_importance`.
- `core.PushSubscription` — user, endpoint, keys, user agent, `created_at`, `last_success_at`,
  `failure_count`. No topic columns.
- `core.PushDeliveryDay` — per day: delivered, failed, removed.

One fan-out is at most two push deliveries — the residents whose push vibrates and those whose push
is silent — sent from a single background thread, however many recipients there are.

## Migration from per-feature subscriptions

- The per-feature topic columns (`wants_den_hurtige`, `wants_opslagstavle`, `wants_begivenheder`,
  `wants_reparationer`) were dropped. Existing devices now get every category, per the all-on
  default.
- Den Hurtige's per-room mute (`ChannelMute`) was copied into room preferences with push off, then
  the table was dropped.
- The per-feature `…/abonner` endpoints and Den Hurtige's `lyd/<slug>` mute endpoint are gone; their
  slugs stay reserved in the channel registry.

## Decisions

- **Events and posts are several categories, not one each.** A resident should be able to keep
  cancellations while dropping new-event announcements, or keep comments on their own post while
  dropping every new post.
- **Reparationer is its own category.** It was not in the original list, but it sends pushes too,
  and they matter only to the role holders.
- **Room messages are push only.** See Categories.
- **Reactions notify on create only.** Changing your emoji, or removing it, is not news to anyone.
- **Silent instead of "no vibration".** The web platform has no vibration-only switch.
- **System and Generelt are always in-app.** See Categories.
- **Read leaves the dropdown, done leaves it for good.** The dropdown is for what is still to deal
  with. Kritisk stays after reading, so it cannot slip away by a misclick; done is the explicit
  "dealt with" that removes even that, and it keeps the notification findable on its own tab.
