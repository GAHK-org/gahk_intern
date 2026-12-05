// Drafts: a form being written survives a reload, a closed tab and a crashed phone browser.
// No-op on every page without a form[data-draft].
//
//   WHERE        In this browser only (localStorage), never on the server: a draft is not published,
//                not sent, and nobody else can see it. The key is the signed-in user plus the form's
//                scope ("events:new", "opslagstavle:edit:12", core/drafts.py), so two people on one
//                computer, or two posts being edited, never meet each other's drafts. Logging out
//                forgets the user's drafts, which matters on a shared computer.
//
//   SAVED        A moment after each change, and when the page is hidden or left. A form that is
//                back to how the page gave it has nothing to keep, and its draft goes.
//
//   RECOVERED    Opening the form again puts the draft back, with a note saying so and a "Kassér
//                kladde" that returns the form to how the page gave it. If the record has changed
//                since the draft was begun (an edit saved from another tab, or "Del på opslagstavlen"
//                giving a new post a body), the draft is offered rather than put back, so nothing
//                newer is overwritten unseen.
//
//   CLEARED      When the server says the form was saved (<meta name="gahk-drafts-done">, which a
//                view asks for with core.drafts.submitted), or on "Kassér kladde" / "Annullér". Never
//                on a send that failed: a rejected form comes back as the same page and keeps it,
//                and so does a send that ends at the login page.
//
//   NOT KEPT     A chosen file (the event's picture): a browser cannot put a file back into a file
//                field. The note says so. A picture in a post's text is already uploaded, and is
//                only a link in the text, so it comes back with the rest.

export {}; // a module, not a script: its names stay its own

const PREFIX = "gahk:draft:v1:";
const MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000;
const SAVE_DELAY_MS = 400;

type Values = Record<string, string[]>;
type Draft = { values: Values; base: Values; savedAt: number; files: string[] };
type Field = HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;

// Set as the user logs out: the forms on the page must not save their drafts again as it goes.
let loggingOut = false;

const SKIPPED_TYPES = new Set(["hidden", "file", "submit", "button", "reset", "image", "password"]);

function keyFor(user: string, scope: string): string {
  return `${PREFIX}${user}:${scope}`;
}

// ---- storage (any failure — private mode, a full quota — means "no draft", never an error) ----

function read(key: string): Draft | null {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return null;
    const draft = JSON.parse(raw) as Draft;
    if (!draft || typeof draft.values !== "object" || typeof draft.savedAt !== "number") return null;
    return draft;
  } catch {
    return null;
  }
}

function write(key: string, draft: Draft): boolean {
  try {
    window.localStorage.setItem(key, JSON.stringify(draft));
    return true;
  } catch {
    return false;
  }
}

function forget(key: string): void {
  try {
    window.localStorage.removeItem(key);
  } catch {
    /* nothing to forget */
  }
}

function storedKeys(): string[] {
  try {
    const keys: string[] = [];
    for (let i = 0; i < window.localStorage.length; i++) {
      const key = window.localStorage.key(i);
      if (key?.startsWith(PREFIX)) keys.push(key);
    }
    return keys;
  } catch {
    return [];
  }
}

// ---- reading and writing a form ----

function fieldsOf(form: HTMLFormElement): Field[] {
  return [...form.elements].filter(
    (el): el is Field =>
      (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement) &&
      !!el.name &&
      !el.hasAttribute("data-draft-skip") &&
      !(el instanceof HTMLInputElement && SKIPPED_TYPES.has(el.type)),
  );
}

/** What the form holds now, or (`defaults`) what the page gave it — the server's values, whatever a
 *  browser's own form restoration has put in the fields since. */
function collect(form: HTMLFormElement, defaults = false): Values {
  const values: Values = {};
  for (const el of fieldsOf(form)) {
    const list = (values[el.name] ??= []);
    if (el instanceof HTMLInputElement && (el.type === "checkbox" || el.type === "radio")) {
      if (defaults ? el.defaultChecked : el.checked) list.push(el.value);
    } else if (el instanceof HTMLSelectElement) {
      for (const option of el.options) if (defaults ? option.defaultSelected : option.selected) list.push(option.value);
    } else {
      list.push(defaults ? el.defaultValue : el.value);
    }
  }
  return values;
}

function same(a: Values, b: Values): boolean {
  const names = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const name of names) {
    const x = [...(a[name] ?? [])].sort();
    const y = [...(b[name] ?? [])].sort();
    if (x.length !== y.length || x.some((v, i) => v !== y[i])) return false;
  }
  return true;
}

/** Puts `values` into the form, and tells the page's own scripts (the guest-list count, the
 *  post's embeds, the picker that opens for "Kun inviterede") as if it had been typed. */
function apply(form: HTMLFormElement, values: Values): void {
  const changed: Field[] = [];
  for (const el of fieldsOf(form)) {
    const wanted = values[el.name];
    if (!wanted) continue; // a field the draft does not know (added since): leave it as given
    if (el instanceof HTMLInputElement && (el.type === "checkbox" || el.type === "radio")) {
      const on = wanted.includes(el.value);
      if (el.checked !== on) {
        el.checked = on;
        changed.push(el);
      }
    } else if (el instanceof HTMLSelectElement) {
      let any = false;
      for (const option of el.options) {
        const on = wanted.includes(option.value);
        if (option.selected !== on) {
          option.selected = on;
          any = true;
        }
      }
      if (any) changed.push(el);
    } else {
      const value = wanted[0] ?? "";
      if (el.value !== value) {
        el.value = value;
        changed.push(el);
      }
    }
  }
  for (const el of changed) {
    // The caret at the start, so the @-mention picker does not read the text's end as a mention
    // being typed (mention.ts looks behind the caret).
    if (el instanceof HTMLTextAreaElement) el.setSelectionRange(0, 0);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }
}

/** The labels of the file fields with a file chosen: what a recovered draft cannot bring back. */
function chosenFiles(form: HTMLFormElement): string[] {
  const labels: string[] = [];
  for (const input of form.querySelectorAll<HTMLInputElement>('input[type="file"]')) {
    if (!input.name || !input.files?.length || input.hasAttribute("data-draft-skip")) continue;
    const label = input.id ? form.querySelector(`label[for="${CSS.escape(input.id)}"]`) : null;
    labels.push((label?.textContent ?? input.name).trim());
  }
  return labels;
}

// ---- words ----

function when(savedAt: number): string {
  const saved = new Date(savedAt);
  const time = saved.toLocaleTimeString("da-DK", { hour: "2-digit", minute: "2-digit" });
  const today = new Date();
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
  if (saved.toDateString() === today.toDateString()) return `i dag kl. ${time}`;
  if (saved.toDateString() === yesterday.toDateString()) return `i går kl. ${time}`;
  return `${saved.toLocaleDateString("da-DK", { day: "numeric", month: "long" })} kl. ${time}`;
}

function filesNote(files: string[]): string {
  if (!files.length) return "";
  const names = files.map((f) => `«${f}»`).join(" og ");
  return ` En valgt fil kan ikke gemmes i en kladde: vælg ${names} igen.`;
}

// ---- the form ----

function setUp(form: HTMLFormElement): void {
  const user = form.dataset.draftUser ?? "";
  const scope = form.dataset.draft ?? "";
  if (!user || !scope) return;
  const key = keyFor(user, scope);
  const noun = form.dataset.draftNoun ?? "formularen";
  // A form the server sent back (a rejected send) holds what was sent, not the record: it keeps its
  // draft, and a draft is only ever offered on it (one written after the failed send, say, which a
  // reload that sends the form again would otherwise hide).
  const bound = form.hasAttribute("data-draft-bound");
  const given = collect(form, true);
  const status = form.querySelector<HTMLElement>("[data-draft-status]");
  const submitLabel = (
    form.querySelector<HTMLElement>('button[type="submit"], button:not([type])')?.textContent ?? "Gem"
  ).trim();

  let held = false; // a draft is on offer and not yet answered: do not overwrite it
  let leaving = false; // discarded on the way out: do not save it again as the page goes
  let timer = 0;
  let banner: HTMLElement | null = null;

  const say = (text: string): void => {
    if (status) status.textContent = text;
  };

  const save = (): void => {
    window.clearTimeout(timer);
    if (held || leaving || loggingOut) return;
    const values = collect(form);
    const files = chosenFiles(form);
    if (!bound && same(values, given) && !files.length) {
      forget(key);
      say("");
      return;
    }
    const earlier = read(key);
    const draft: Draft = { values, base: earlier?.base ?? given, savedAt: Date.now(), files };
    if (write(key, draft)) {
      say(`Kladde gemt i denne browser ${when(draft.savedAt)}.`);
    }
  };

  const later = (): void => {
    if (held || leaving) return;
    window.clearTimeout(timer);
    timer = window.setTimeout(save, SAVE_DELAY_MS);
  };

  const closeBanner = (): void => {
    banner?.remove();
    banner = null;
  };

  const discard = (): void => {
    held = false;
    forget(key);
    apply(form, given);
    closeBanner();
    say("Kladden er kasseret.");
  };

  const showBanner = (text: string, buttons: [string, () => void][]): void => {
    closeBanner();
    banner = document.createElement("div");
    banner.className = "draft-banner";
    banner.setAttribute("role", "status");
    const p = document.createElement("p");
    p.textContent = text;
    banner.append(p);
    const row = document.createElement("div");
    row.className = "draft-banner-actions";
    buttons.forEach(([label, act], i) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = i === 0 ? "btn" : "btn btn-secondary";
      button.textContent = label;
      button.addEventListener("click", act);
      row.append(button);
    });
    banner.append(row);
    form.prepend(banner);
  };

  // ---- recover ----

  /** Show a draft without putting it in: the form holds something it would replace. */
  const offer = (draft: Draft, text: string): void => {
    held = true;
    showBanner(`${text}${filesNote(draft.files ?? [])}`, [
      [
        "Gendan kladde",
        () => {
          held = false;
          apply(form, draft.values);
          closeBanner();
          save();
        },
      ],
      ["Kassér kladde", discard],
    ]);
    say("Ændringer gemmes ikke som kladde, før du har valgt Gendan eller Kassér.");
  };

  const draft = read(key);
  if (draft && bound) {
    if (same(draft.values, collect(form))) say(`Kladde gemt i denne browser ${when(draft.savedAt)}.`);
    else offer(draft, `Du har en nyere kladde fra ${when(draft.savedAt)} end det, der blev sendt. Vil du gendanne den?`);
  } else if (draft) {
    if (same(draft.values, given)) {
      forget(key); // nothing in it the page does not already show
    } else if (same(draft.base ?? given, given)) {
      apply(form, draft.values);
      showBanner(
        `Din kladde fra ${when(draft.savedAt)} er gendannet. Den ligger kun i denne browser, ` +
          `og ingen andre kan se den, før du trykker «${submitLabel}».${filesNote(draft.files ?? [])}`,
        [["Kassér kladde", discard]],
      );
      say(`Kladde gemt i denne browser ${when(draft.savedAt)}.`);
    } else {
      offer(
        draft,
        `Du har en kladde fra ${when(draft.savedAt)}, men ${noun} er ændret siden. ` +
          "Vil du gendanne kladden? Den erstatter det, der står nu.",
      );
    }
  }

  // ---- save ----
  form.addEventListener("input", later);
  form.addEventListener("change", later);
  form.addEventListener("click", later); // buttons that tick boxes without a change event ("Vælg alle")
  window.addEventListener("pagehide", save);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") save();
  });
  window.addEventListener("pageshow", (event: PageTransitionEvent) => {
    if (event.persisted) leaving = false;
  });

  // ---- "Annullér" ----
  for (const link of form.querySelectorAll<HTMLAnchorElement>("[data-draft-discard]")) {
    link.addEventListener("click", (event: MouseEvent) => {
      save();
      if (!read(key)) return; // nothing kept: just go
      if (!window.confirm("Vil du kassere din kladde? Det, du har skrevet, bliver slettet.")) {
        event.preventDefault();
        return;
      }
      leaving = true;
      forget(key);
    });
  }
}

// ---- every page ----

function forgetDone(): void {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="gahk-drafts-done"]');
  const user = meta?.dataset.user;
  if (!meta || !user) return;
  for (const scope of meta.content.split(/\s+/).filter(Boolean)) forget(keyFor(user, scope));
}

function forgetOld(): void {
  const now = Date.now();
  for (const key of storedKeys()) {
    const draft = read(key);
    if (!draft || now - draft.savedAt > MAX_AGE_MS) forget(key);
  }
}

// Logging out forgets the user's drafts: the next person at a shared computer must not find them.
document.addEventListener("submit", (event: SubmitEvent) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || event.defaultPrevented) return;
  const user = form.dataset.draftsForget;
  if (!user) return;
  loggingOut = true;
  for (const key of storedKeys()) if (key.startsWith(keyFor(user, ""))) forget(key);
});

forgetDone();
forgetOld();

// After htmx has wired the page (it does so on DOMContentLoaded), so a recovered post's text also
// re-draws its embeds, which htmx fetches on the textarea's `input`.
function start(): void {
  window.setTimeout(() => {
    for (const form of document.querySelectorAll<HTMLFormElement>("form[data-draft]")) setUp(form);
  }, 0);
}
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
else start();
