# Feature: Opslagstavlen — the kollegium's noticeboard

**Unnumbered on purpose.** `F-001`–`F-015` are legacy-parity documents: each one carries a
"Source file(s)" header pointing at a PHP controller, and `99-index.md` states they cover every live
controller in the old app. Opslagstavlen is greenfield, so giving it an `F-016` would make every
existing `F-0NN` citation in the code ambiguous. Den Hurtige — the other greenfield feature — has no
spec file at all and documents itself through module docstrings; this file exists because the
*rejected alternatives* below are worth writing down somewhere, and a docstring is the wrong place
for "here is what we decided not to do".

## What it is, and what it replaces

The kollegium used a Facebook group for information relevant to the dorm: important events, the
results of værelsesrunden, birthdays, practical notices. This replaces it: Markdown posts with
images, comments and reactions, at `/opslagstavle/`, open to every resident.

**What it is not:** Den Hurtige. That feature is a chat whose messages are hard-deleted after 30
minutes to 24 hours, and whose model docstring promises exactly that ("deliberately ephemeral… a
thread that cannot accumulate off-topic history"). Content that should still be findable next month
belongs here; content relevant for the next few hours belongs there. The two share reactions, image
validation, the emoji grammar and the push transport — all extracted to `core` — and deliberately
share nothing else.

## Access

| Action | Who |
| --- | --- |
| Read, post, comment, reply to a comment, react (to a post or a comment) | every logged-in resident |
| Edit a post | **the author only** |
| Delete a post | the author, or `administrator` / `inspektion` |
| Delete a comment | the comment's author, or `administrator` / `inspektion` |
| Pin / unpin (max 5) | `administrator` / `inspektion` |

All checks read *effective* roles (`residents.permissions.request_has_role`), so an administrator
using the preview tool to view the site as a beboer correctly loses the moderation controls.

Moderators can delete but **not** edit someone else's post: the post keeps its author's name, so
silently rewriting words that may already have replies referring to them is worse than removing it —
deleting is visible, editing is not. Comment deletion deliberately excludes the *post's* author, for
the same kind of reason: letting people moderate replies to their own post invites exactly the
disputes Inspektionen exists to settle.

## Routes

`/opslagstavle/` (board), `<pk>` (permalink), `opret`, `<pk>/rediger`, `<pk>/slet`,
`<pk>/fastgoer`, `<pk>/kommentar`, `kommentar/<pk>/slet`, `kommentar/<pk>/reaktion`, `<pk>/reaktion`,
`forhaandsvisning`, `billede`, `abonner`, `indlejret`, `indlejr/album`, `indlejr/album/<pk>/billeder`,
`indlejr/gahkflix`, `indlejr/drive`. `opret?album=<pk>`, `opret?gahkflix=<pk>` and `opret?drive=<uuid>`
open the composer with that album, film, file or folder embedded. Namespaced `opslagstavle:`.

## Data model

`Notice` (author, title, category, Markdown body, `created_at`, `edited_at`, `pinned_at`,
`pinned_by`, `event`), `NoticeComment` (with an optional `parent`), `NoticeReaction`,
`NoticeCommentReaction`, `NoticeImage`. Category is a fixed
`TextChoices` set with ASCII values (they appear in `?kategori=`) and Danish labels.

**Pinning is a nullable timestamp, not a boolean.** One column answers three questions: is it
pinned, how do pins order among themselves (newest pin first — a boolean cannot express that, so
pinning a six-month-old post would drop it below a newer pin), and is it exempt from retention
(`pinned_at__isnull=True` *is* the purge filter). `pinned_by` is the audit trail, because "who
pinned this, and when" is the first thing Inspektionen will be asked.

**`event` links a post to a begivenhed** (`events.Event`, nullable) — "announce here, sign up
there", which both features' docstrings have said all along with no way to actually get from one to
the other. The card shows a chip; the event page lists the posts about it. Three things about it are
load-bearing:

- **A string reference, not an import.** `events` is the newer app and points back here in prose;
  `ForeignKey("events.Event")` keeps the dependency one-directional at import time for free.
- **`SET_NULL`, which is the whole retention story.** An event is deleted a week after it is held; a
  post lives about two years. `CASCADE` would mean Tuesday's fællesspisning quietly deleting the post
  that announced it — comments, reactions and all — on Wednesday. The chip simply disappears.
- **Only *åbne* events may be linked.** Opslagstavlen is read by the whole house, so a chip naming a
  private party would announce it to everyone who was not invited. The form's queryset is what
  validates the submitted id, and the template checks `visibility` again on the way out for an event
  that was open when it was linked and was made private afterwards.

**`edited_at` is set explicitly by the edit view, never `auto_now`.** `auto_now` fires on every
`save()`, so pinning would stamp a post "Redigeret" with the moderator's action — and readers see
that marker, so a false one is worse than none.

## Markdown

`markdown-it-py` with the `default` preset and `html=False`, then `nh3`. Two independent defences:
raw HTML is escaped to text by the parser and never becomes a node, *and* the generated HTML is
sanitised against a tight allowlist (no `style`/`class`/`id` — there is no `*` bucket at all, unlike
`cms/sanitize.py`, which is generous for trusted editors preserving migrated page formatting).
`nh3`'s `attribute_filter` additionally drops off-site `<img src>`: a remote image on an internal
page is a tracking pixel that hands a third party the IP and read-time of every resident who opens
the post.

**Rendered on read; only the Markdown source is stored.** See "rejected" below.

## Albums, films and Drive files in a post

A post can embed photo albums, GAHKFlix films and Drive files and folders in its text, each drawn as
its feature's own widget where it stands:

- **An album** as the photo album's mosaic tile: its newest seven pictures (sub-albums included, in
  the album page's order) or the ones the author picked, the folder and parent albums, the name in
  the album pages' serif, how many pictures and videos it holds, and `Se albummet →`. Fewer pictures
  get a layout that fills the tile.
- **A film** as a small GAHKFlix hero: the banner, the red wordmark, series, title, episode, release
  date, length, quality and description, `Afspil` (the player) and `Mere info` (the film's page), and
  the reader's red progress bar. On a phone the words go under the banner. With a mouse, the banner
  zooms in slightly on hover and eases back out, also with the system's reduced motion; not on
  touch screens, nor in the phone layout. An upcoming premiere is
  drawn as GAHKFlix's premiere card: its thumbnail blurred as its uploader chose (never the banner),
  series, title, episode and `Premiere <moment>`, with nothing to play; its title opens the film's
  page only for those who may watch it early (its uploader, the administrators and, when its
  uploader allows it, its cast); for everybody else it zooms all the same but opens
  nothing, and shows no hand cursor. From the premiere on it is an ordinary film.
- **A Drive file or folder** as a card like a row of Drive's list: the thumbnail or the type's icon,
  where it lives, a file's size and last change with `Hent`, or a folder's file count and its first
  five subfolders and files, and `Åbn i Drive →`.
- In the text an embed is `![Julefrokost 2026](album:12)`: a reference, not an address. A Drive file
  or folder is named by its random id, `![Budget.xlsx](drive:3f2c9a1e-…)`, as everywhere in Drive. A
  widget is drawn where its embed stands, between the text before it and the text after it, even on
  the next line or in the middle of a sentence. The feed shows the text and the first widget under
  it; the post's own page draws up to ten.
- In the composer, `Indsæt` → `Fotoalbum` / `Video fra GAHKFlix` / `Fil fra Drive` opens a picker of
  the newest albums, published films (upcoming premieres too, marked so), or the Drive files you can
  open that changed most recently, searched by name (and series) as you type; Drive's search finds
  files and folders. Picking one puts its embed at the cursor. The widgets show under the text as they
  will in the post, each with `Fjern`, and the preview tab draws them in place. `Del på opslagstavlen`
  on an album's page, a published film's page (an upcoming premiere's too), or a Drive file's or
  folder's page opens the composer with it embedded and the cursor above it.
- `Vælg billeder` on an album's widget in the composer picks its pictures: every picture the tile may
  show, newest first, a page at a time; picking one adds it, picking it again takes it out, and each
  wears its place. The first is the large one, and a phone shows the first three. `Gem` writes them
  into the embed, `![Julefrokost 2026](album:12/88,91,95)`; with none picked (`Ryd`) the album shows
  its newest again. A pick that is later binned, unapproved or gone is passed over, and with none
  left the tile shows the newest. So is whatever a hand-edited list gets wrong (a picture twice, more
  than seven, something that is no picture): the album is still drawn.
- Each widget follows its feature's rules for the reader. Albums for every resident, counting and
  showing only approved, unbinned items, so everyone sees the same tile. Films only for those
  GAHKFlix's rollout gate lets in, and only while they may see the film: a draft for its uploader and
  the administrators (`Kladde`), a binned one for the administrators (`I papirkurven`), an upcoming
  premiere for all of them as its card. The kitchen account gets none.
- A Drive file or folder is drawn for every reader, by Drive's access rules. One who may not open it
  (outside its group or Delt mappe, outside Drive's trial, moved out, the kitchen account) gets the
  widget with its name and `Du har ikke adgang til denne fil` (or `mappe`), and nothing of where it
  lives or what is in it.
- What not every resident may open (an embedsgruppe's folders, a Delt mappe in use, anything while
  Drive is on trial) carries a warning saying who can: in the picker, under the text before posting,
  and on the post for every reader, also those who may open it.
- Where no widget can be drawn (the reader may not see it, it is gone or in Drive's bin, or past the
  ten) the name it was embedded under stands in its place. A notification shows `📷 Julefrokost 2026`
  (`📎` for Drive).

## Retention

**There is none. Opslag are kept indefinitely.** Nothing removes a post but its author or a
moderator (`administrator` / `inspektion`).

`manage.py purge_notices`, nightly at 03:40 (DEPLOY.md §4b), still runs and still matters, but it
now has exactly one job: sweeping uploads that were never referenced by a saved post, after a day's
grace. The composer uploads an image *before* the post exists, so `notice_id IS NULL` is the
abandoned-draft set; without the sweep every opened-then-closed composer leaves a file in the bucket
forever, unreachable from any page. The command keeps its name deliberately — it is what §4b and the
Coolify task run, and renaming it would trade an imprecise name for a live cron that fails until
somebody edits a web UI.

Deleting a post still takes its comments, reactions and image rows by CASCADE, and the image *files*
via the `post_delete` receiver on `NoticeImage`. That property is load-bearing for any bulk removal
and has its own test, now that the retention purge no longer exercises it.

Photos are served from a local disk copy (`core.media.register_cacheable`, the same mechanism as Den
Hurtige's live messages) while they are being read: body images of a post younger than
`NOTICE_IMAGE_CACHE_DAYS` (default 30) or currently pinned, unclaimed composer uploads of the same
age, and comment photos by the comment's own age. Everything older goes back to a presigned redirect
to the bucket. There is no archive here, so that age is the stand-in for one.

### Why the window went, having twice been argued for

This reverses a decision this document previously recorded, so the reasoning belongs here rather
than in a commit message.

The window was five years, then **two after user testing**, on the grounds that "a board people
actually read does not need half a decade of history, and a shorter window is closer to the point of
leaving Facebook". That argument is about what a *reader* wants near the top of a board — and
pagination and the category filter already answer it. An opslag from 2029 costs a reader nothing if
they never page back to it.

What the window did cost was the archive: værelsesrunden results, practical notices, who announced
what, the record of dorm life the board exists to hold. That is the other half of leaving Facebook,
and a two-year window quietly threw it away — on a schedule nobody would notice, because a post
vanishing two years later has no reader present to miss it.

**The storage argument for this change is not the real one.** Media moved to object storage
(DEPLOY.md §4c), which removes a constraint that was never the reason for the window in the first
place; `Notice` rows are text, and the images were always the bulk. What actually changed is the
judgement about which half of the board matters.

### What is now unbounded, and what that costs

- **Rows.** At this kollegium's posting rate, a few hundred per two years. A decade is low thousands
  of rows of text. The `(category, -created_at)` composite index carries the list query and is the
  reason the board still paginates cheaply; it is now load-bearing rather than a nicety.
- **Pinning is now only about prominence.** `pinned_at` used to answer three questions, one of them
  "is it exempt from the purge" — `pinned_at__isnull=True` was literally the purge filter. That
  question is gone. `MAX_PINNED` still caps the pinned set, because an unbounded pin list fills the
  top of the board.
- **Personal data.** Opslag carry a resident's name and their embedsgruppe at the time of writing,
  and now carry them for as long as the board exists — including for people who moved out years ago.
  That is a deliberate choice for a house record, and it is the part most worth revisiting if anyone
  ever asks: F-001 expires applicant data after a year for exactly this reason, and a resident
  asking for their posts to be removed is now a moderator action rather than something that happens
  on its own. Worth deciding a policy for before somebody asks, rather than after.

## Notifications

Web Push, reusing `core.push`, with a **separate opt-in** from Den Hurtige: a browser has exactly one
push endpoint per service-worker registration, so consent is two boolean columns on
`core.PushSubscription`, and subscribing to one topic must never touch the other's.

New post → all board subscribers except the author. New comment → **the post's author only** (a
thread with twenty replies must not be twenty dorm-wide pushes, which is why there is no "underret
alle" checkbox here). A reply also tells **the comment it answers**. A reaction tells the author of
the post or comment it is on, and only when it is new. Comment notifications link to the comment.

## Comment threads

- A comment can be answered with "Svar". Replies are **one level deep**: a reply to a reply joins
  the same thread, under the top-level comment, and its box starts with an @-mention of the person
  answered (which is also what notifies them).
- Every comment and reply has its own reaction row, with the same one-emoji-per-person rule as posts.
- Deleting a comment deletes its replies; the confirmation says how many.
- A reply to a comment that was deleted meanwhile is kept as a top-level comment, with a notice.
- The same threads, rows and rules apply to comments on begivenheder.

## Decisions and rejected alternatives

Each of these is something a future contributor will reasonably want to "improve". They were
considered and rejected on purpose.

**Nested replies of any depth.** Rejected. On a phone each level of indent narrows the column, and
deep trees make "where did my answer go" a real question. One level plus an @-mention covers
answering a specific person, as Facebook does.

**Storing rendered HTML in a `body_html` column.** Rejected. The sanitiser allowlist is security
config and *will* change; render-on-read means a tightening applies to every existing post the
moment the deploy lands. Storing HTML makes a re-render management command mandatory, with
cron's failure mode — silence — and no lazy guard is even possible, because nothing on a page load
can detect HTML produced under an older allowlist without re-rendering it anyway. The cost is a few
milliseconds per page (pure-Python markdown-it plus Rust nh3, on a page that does not poll). If
profiling ever disagrees, the escape hatch is `cache.get_or_set` keyed on
`(pk, edited_at or created_at)` — no schema change.

**A generic-FK `core.Reaction` table shared with Den Hurtige.** Rejected. A `GenericForeignKey` has
no database-level foreign key, so the retention command's *bulk* delete would leave orphaned reaction
rows behind unless every model also carried a `GenericRelation`. A purge that silently leaks rows for
the lifetime of the board is precisely the failure mode this feature must not have. Each app keeps a
concrete table; the *semantics* are shared (`core.reactions`).

**An abstract base model for "authored content with images".** Rejected. It would save about six
lines (`author`, `created_at`, `body`) and cost `"%(class)s"`-templated `related_name`s — so reverse
accessors stop being greppable — plus a coupling that puts Den Hurtige's schema on this feature's
release cadence. The models genuinely diverge: `expires_at`/`minutes_left` against
`title`/`category`/`pinned_at`/`pinned_by`/`edited_at` and a reverse-FK image relation.

**A nightly sweep that scans post bodies for each image's URL** (the `cms.services.image_usage` pattern).
Rejected. It is O(images × posts) with a `LIKE '%…%'` no index can serve, and it can never be exact —
a URL inside a fenced code block looks like a reference — which leaves a choice between leaking files
forever and occasionally deleting a live image. Instead the reference is turned back into a real FK
at save time by parsing the Markdown token stream (`core.markdown.extract_image_names`), so "delete a
post, its pictures go" is a database property.

**A staged-rollout gate like `den_hurtige.access.ACCESS_ROLES`.** Rejected. The feature replaces a
group everyone was already in, so a board only Inspektionen can see has no content and cannot be
meaningfully trialled. Den Hurtige's gate exists because *notifications* were the risky part; here
they are per-topic and default off, so that blast radius is already contained.

**A 20-second poll, and the `no-zoom chat-page` body class.** Rejected, and there are tests asserting
their absence — they look like omissions and are decisions. Polling a paginated multi-year archive
would fight the pager, throw away the reader's place, and re-render every post's Markdown server-side
every 20 seconds per open tab. Pinch-zoom matters on a long post with a table. If "what is new since
I last looked" turns out to matter, the honest cheap version is a `last_seen` timestamp driving an
"N nye opslag" banner.

**A lazy purge on page load**, which Den Hurtige does and DEPLOY.md otherwise argues for. Rejected
here: its tolerance is minutes, so a missed cron is visibly wrong within the hour; this feature's
tolerance is months, and putting a potentially large DELETE on every board request to insure against
that is a bad trade.

**Markdown in comments.** Deferred, not refused. Keeping it to the post body confines the
embedded-image lifecycle to one model and the compose toolbar to one purpose. Allowing it later is a
template change and a test.

**A column on the post for each kind of widget.** Rejected for embeds in the body: a post can then
hold any number of them, of any kind, wherever they belong in the text, and a new kind of widget is
an entry in a registry (core.embeds, opslagstavle.embeds) rather than a migration.

**Links to the album's or the film's page as the embed.** Rejected for references (`album:12`): every
link in a widget is reversed when it is drawn, so posts keep pointing at the right pages however the
photo album or GAHKFlix change their addresses, which a stored address would not.

**Leaving a Drive file's name in place for a reader who may not open it**, as an album's or a film's
is. Rejected: a name leading nowhere does not say why, and the author cannot tell from it that most
readers will never get in. The closed widget says so, and the warning tells the author before
posting. It shows the item's name and its embedsgruppe, which are on the post already; never its
folders, size or contents.

**A `CheckConstraint` that `pinned_by` is set iff `pinned_at` is.** Rejected: `pinned_by` is
`SET_NULL`, so deleting the resident who pinned a post would violate it and make the delete fail.

**Client-side Markdown for the preview.** Rejected. It would be a second implementation with a
second allowlist, and the first time they disagreed the author would see one thing while the board
showed another — the classic "the preview kept my HTML, the saved post stripped it" bug. The preview
is an htmx POST through the same `core.markdown` call, so it is byte-identical by construction, and a
test asserts it.
