# Notes for coding agents

Start with `README.md`: how to run the app (`task dev`, `task seed`), the tests (`task test:pg`,
`task lint`, `task typecheck`) and the branch rules (feature branches from `dev`, PRs into `dev`).

## Styling and design

Before you change templates (`app/templates/`) or CSS (`frontend/src/*.css`), read
[`docs/design.md`](docs/design.md). In short:

- Work with Tailwind: element defaults in `@layer base`, repeated looks as classes in
  `@layer components` or as template partials, one-off layout as utilities.
- A bare `<button>` is unstyled on purpose. Action buttons use `.btn`, `.btn-secondary` or
  `.btn-danger`.
- Use the colour tokens (`text-ink`, `border-line`, `text-neg`, `bg-gahk-green-050`, …), never
  Tailwind's palette (`red-600`, `gray-200`, …), and no inline `style="…"`.
- Reuse the existing components (`.card`, `.page-head`, `.chip`, `.kv`, `.zebra`, …) before
  adding new ones.
- All user-facing text, including `aria-label`s, is in Danish.
