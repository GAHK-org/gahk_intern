# Design guidelines

How to style pages in gahk_intern. Written for anyone (people or coding agents) adding or changing
templates and CSS. The goal is that a new page looks like the rest of the site without inventing
anything new.

The styles live in `frontend/src/styles.css` (Tailwind v4). Templates are in `app/templates/` and
are scanned by Tailwind for class names (`@source` at the top of `styles.css`). Build with
`npm run build` in `frontend/`.

## 1. Work with Tailwind, not against it

The stylesheet follows Tailwind's own layering. Put each rule in the layer it belongs to:

| Layer | What goes there | Examples |
|-------|-----------------|----------|
| `@theme inline` | The design tokens as Tailwind colours | `text-ink`, `border-line`, `bg-gahk-green-050` |
| `:root` | The tokens themselves (CSS variables) | `--green`, `--border`, `--radius` |
| `@layer base` | Real element defaults: what a *bare* element should look like everywhere | body font, `h1`, `label`, form fields, `a:not([class])`, table cells |
| `@layer components` | Named classes for things that repeat across pages | `.btn`, `.card`, `.chip`, `.page-head` |
| utilities (in templates) | One-off layout and spacing | `flex gap-2 mt-4` |

Rules of thumb:

- **Tailwind's reset (Preflight) strips elements on purpose.** Don't put a look back on an element
  that is used for many different things. In particular, **a bare `<button>` stays unstyled**:
  toolbars, menus, close crosses, tags and icon buttons all build on that. An action button carries
  a class (see §3). The same goes for `<ul>`, `<img>` and similar.
- **Repeated look → a component class or a template partial.** This is Tailwind's "Reusing styles"
  advice. A small thing like a button or chip gets a class in `@layer components`. A larger block
  with markup (a card with a header, a notice, a form field) gets a partial in `app/templates/`
  (named `_something.html`, used with `{% include %}`), e.g. `cms/_field.html`,
  `opslagstavle/_notice_card.html`.
- **One-off layout → utilities in the template.** `flex`, `gap-*`, `mt-*`, `grid`, `w-full` and so
  on. Don't add a component class for something used once.
- **No inline `style="…"`** for new code. Use a utility or a class. (Older templates have some;
  don't copy them.)
- **No `!important`, no long selector chains to win a fight.** If something needs to override,
  that usually means it belongs in a later layer, or the element should have its own class.
- **Don't add a CSS framework or component library** (daisyUI, Bootstrap, …). Everything is plain
  Tailwind plus the classes below.

## 2. Colours and tokens

The site has its own palette ("Refined GAHK Green": heritage green, warm neutrals, a little brass).
**Never use Tailwind's built-in colours** (`red-600`, `gray-200`, `emerald-700`, `blue-500`, …).
They are a different green and cool greys that clash with the warm neutrals. Use the token names:

| Purpose | Utility (template) | Variable (CSS) |
|---------|--------------------|----------------|
| Main text | `text-ink` | `--ink` |
| Secondary text | `text-muted` | `--muted` |
| Timestamps, small labels | `text-faint` | `--faint` |
| Page background | `bg-paper` | `--paper` |
| Card / panel | `bg-surface`, `bg-surface-2` | `--surface`, `--surface-2` |
| Inset area | `bg-sunken` | `--sunken` |
| Borders | `border-line`, `border-line-strong` | `--border`, `--border-strong` |
| Brand / primary | `text-gahk-green`, `text-gahk-green-700`, `bg-gahk-green-050`, `bg-gahk-green-100` | `--green`, `--green-700`, `--green-050`, `--green-100` |
| Accent (sparingly) | `text-brass`, `text-brass-ink` | `--brass`, `--brass-ink` |
| Positive / negative amounts | `text-pos`, `text-neg` | `--pos`, `--neg` |
| Error / danger box | `bg-neg-bg border-neg-line text-neg` | `--neg-bg`, `--neg-line` |
| Warning box | `bg-warn-bg border-warn-line text-brass-ink` | `--warn-bg`, `--warn-line` |

Also: `--radius` / `--radius-sm` for corners and `--shadow` / `--shadow-sm` for elevation.

If you need a colour that isn't there, add a token to `:root` and `@theme inline` rather than
hard-coding a hex value in a component. Keep text at 4.5:1 contrast or better against its
background (the comments in `:root` show the checks done so far).

GAHKFlix has its own dark look in `gahkflix.css`, built on the `--flix-*` tokens; keep its colours
on its own pages.

## 3. Use the existing components

Check `styles.css` before writing a new class; most things already exist.

**Buttons** (`<button>` or `<a>`):

- `.btn`: the main action (green). One per area, usually.
- `.btn .btn-secondary`: other actions (white with border).
- `.btn .btn-danger`: delete and other destructive actions.
- `.btn-link`, `.btn-link-danger`: small text-only actions inside lists and comments.
- `.pop-item`, `.pop-item-danger`: entries in a `.pop` menu.
- A component with its own buttons (toolbar, close cross, tag ×) gives them its own class, e.g.
  `.md-toolbar button` or `.imgviewer-close`. These start from Preflight's blank button.

A `<button>` with no class shows as plain text. That is almost always a forgotten `.btn`.

**Page structure:**

- `.page-head` with an `.eyebrow` (small brass label or breadcrumb), an `h1`, and `.head-actions`
  for the page's buttons.
- `.card` for a padded panel. `.card-flat` + `.card-head` + `.card-pad` for a panel with a title
  bar.
- `.grid2` for a main column plus a side column (stacks on phones).
- `.kv` rows for label/value pairs; `.zebra` for data tables; `.pager` for page links.

**Small pieces:** `.chip` (`.chip-brass`, `.chip-neg`, `.chip-neutral`) for status labels;
`.muted`; `.num` for numbers in columns (tabular figures); `.amount-pos` / `.amount-neg`;
`.code`; `.spinner` for a slow action; `.prose-gahk` for rendered Markdown and CMS content.

**Elements that already look right bare** (thanks to `@layer base`): headings, `label`, text inputs,
`textarea`, `select`, file inputs, checkboxes/radios (house green), links in running text, table
cells. Don't restyle these per page.

**Icons:** the SVG sprite in `base.html` (`<svg class="ni"><use href="#i-name"></use></svg>`).
Give the icon a size from its container, and `aria-hidden="true"` when there is a text label.

## 4. Page-specific CSS

A feature with its own look gets a prefixed block in `@layer components`, with a comment header,
e.g. `.cal-*`, `.album-*`, `.jobs-*`, `.notif-*`. Keep the prefix on every class so nothing leaks
to other pages. Use tokens for colours inside these blocks too.

Write a short comment that says *why* a rule is there when it isn't obvious. That is the style of
the existing file.

## 5. Behaviour and accessibility

- Everything clickable is a `<button>` or `<a>`, not a `<div>` with a click handler. Links go
  somewhere; buttons do something.
- Keep the focus ring (`:focus-visible` is set globally). Don't remove outlines.
- Icon-only buttons need an `aria-label` (in Danish).
- Respect `prefers-reduced-motion` for animations (see `.spinner`).
- Check the page on a phone width. The layout switches at `max-width: 960px` (shell) and
  `720px` (some pages); tap targets should be at least about 36px.
- The UI language is **Danish**: all visible text, labels, `aria-label`s and messages.

## 6. Before you open a PR

- `npm run build` in `frontend/` succeeds (Tailwind only emits classes it finds in templates, so
  a class built from strings in Python or JS must also appear literally somewhere it scans).
- Look at the page in the browser (`task dev`, demo logins in the README), on desktop and phone
  width, and attach a screenshot for visual changes.
- No Tailwind palette colours, no inline styles, no new bare-element rules in `@layer base` unless
  the element really should look that way everywhere.
