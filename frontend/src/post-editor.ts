// The visual editor for a post on opslagstavlen and an event's description (Tiptap), loaded only
// where a `textarea[data-post-editor]` is (post-editor-loader.ts).
//
// THE BODY IS STILL MARKDOWN. The editor reads the textarea's Markdown and writes Markdown back into
// it (@tiptap/markdown); the server stores and renders it exactly as before (core.markdown), and the
// textarea stays the form field, so without JavaScript nothing changes. "Markdown" in the toolbar
// shows the textarea itself, with the board's own Markdown toolbar (opslagstavle.ts), and the choice
// is remembered on the device.
//
// FEW FORMATTING OPTIONS ON PURPOSE: bold, italic, link, lists and quote, plus the composer's picture,
// album and GAHKFlix. No headings, tables or code blocks; those can still be written in Markdown.
//
// NOTHING STORED CHANGES BY ITSELF. The textarea is written only when the editor changes something,
// so opening a post and saving it untouched sends back exactly what was stored. And a body the editor
// cannot write back exactly as it reads it (a heading, a table, `*` for a bullet) opens as Markdown,
// saying why, instead of being rewritten on the first keystroke (roundTrips).
//
// WIDGETS ARE DRAWN IN THE TEXT. An embed (`![Sommerfest](album:12)`, core.embeds) is one block you
// can select, move and delete, drawn by the server as the post will draw it (views.embedded); a
// mention (`@[Anders Hansen](42)`, core.mentions) is one chip. Both are written back as they were.
//
// This is a lazily loaded chunk: it imports nothing from the main bundle (see cms-loader.ts), and
// talks to the composer's own code (opslagstavle.ts) through events on the textarea:
//
//   post-editor:insert   {markdown}               a picture or an embed, as a block at the cursor
//   post-editor:replace  {reference, replacement} "Vælg billeder" saved: album:12 → album:12/88,91
//
// Each is cancelled when the visual editor handled it; otherwise the composer edits the textarea.
import { Editor, Node, mergeAttributes, type JSONContent } from "@tiptap/core";
import Image from "@tiptap/extension-image";
import Link from "@tiptap/extension-link";
import Paragraph from "@tiptap/extension-paragraph";
import { Markdown } from "@tiptap/markdown";
import StarterKit from "@tiptap/starter-kit";
import type { Node as PMNode } from "@tiptap/pm/model";

export interface PostEditorOptions {
  csrfToken: () => string;
}

const MODE_KEY = "gahk:post-editor-mode";

// --------------------------------------------------------------------------------- embeds

// core.embeds: `kind:key`, optionally `/88,91` for the pictures an album's widget leads with.
const EMBED_SOURCE = /^(album|gahkflix):[1-9][0-9]{0,17}(?:\/.*)?$/s;
const EMBED_ICONS: Record<string, string> = { album: "📷", gahkflix: "🎬" };

/** The name as core.embeds.markdown writes it: `\`, `[` and `]` backslashed. */
export function escapeEmbedName(name: string): string {
  return name.replace(/([\\[\]])/g, "\\$1");
}

function unescapeEmbedName(name: string): string {
  return name.replace(/\\([\\[\]])/g, "$1");
}

type Draw = (reference: string, name: string) => Promise<string>;

/** An album or a film in the text, drawn by the server as its widget. Inline, so it stays inside the
 * paragraph it was written in (the server splits the paragraph around it), and shown as a block. */
const PostEmbed = Node.create<{ draw: Draw | null }>({
  name: "postEmbed",
  group: "inline",
  inline: true,
  atom: true,
  selectable: true,
  draggable: true,

  addOptions() {
    return { draw: null };
  },

  addAttributes() {
    return {
      name: { default: "" },
      reference: { default: "" },
    };
  },

  parseHTML() {
    return [
      {
        tag: "span[data-post-embed]",
        getAttrs: (element) => ({
          name: element.getAttribute("data-name") ?? "",
          reference: element.getAttribute("data-post-embed") ?? "",
        }),
      },
    ];
  },

  renderHTML({ node, HTMLAttributes }) {
    return [
      "span",
      mergeAttributes(HTMLAttributes, {
        "data-post-embed": node.attrs.reference,
        "data-name": node.attrs.name,
      }),
      `${EMBED_ICONS[String(node.attrs.reference).split(":")[0]] ?? ""} ${node.attrs.name}`,
    ];
  },

  // Read by PostImage: Markdown has one image token, and Tiptap asks only one node to read it inline.
  renderMarkdown(node) {
    return `![${escapeEmbedName(String(node.attrs?.name ?? ""))}](${node.attrs?.reference ?? ""})`;
  },

  addNodeView() {
    const draw = this.options.draw;
    return ({ node, getPos, editor }) => {
      const dom = document.createElement("span");
      dom.className = "post-embed";
      dom.contentEditable = "false";
      dom.dataset.postEmbed = node.attrs.reference;
      let current = node;

      const fallback = (): void => {
        const chip = document.createElement("span");
        chip.className = "post-embed-chip";
        chip.textContent = `${EMBED_ICONS[String(current.attrs.reference).split(":")[0]] ?? ""} ${current.attrs.name}`;
        dom.replaceChildren(chip);
      };

      const render = (): void => {
        fallback();
        if (!draw) return;
        const wanted = current.attrs.reference;
        draw(wanted, current.attrs.name)
          .then((html) => {
            if (!html || current.attrs.reference !== wanted) return;
            dom.innerHTML = html;
            // The editor's own remove, rather than the composer's (which edits the textarea).
            dom.querySelectorAll<HTMLElement>("[data-embed-remove]").forEach((button) => {
              button.removeAttribute("data-embed-remove");
              button.dataset.postEmbedRemove = "";
              button.setAttribute("aria-label", `Fjern ${current.attrs.name}`);
            });
          })
          .catch(() => undefined);
      };

      dom.addEventListener("click", (event) => {
        const target = event.target as Element;
        if (target.closest("[data-post-embed-remove]")) {
          event.preventDefault();
          const pos = typeof getPos === "function" ? getPos() : undefined;
          if (typeof pos === "number") {
            editor.chain().focus().deleteRange({ from: pos, to: pos + current.nodeSize }).run();
          }
          return;
        }
        // A widget's links lead to the album or the film: not while writing, which would lose the
        // post. A click selects the widget instead (ProseMirror), so it can be moved or deleted.
        if (target.closest("a")) event.preventDefault();
      });

      render();
      return {
        dom,
        update: (updated: PMNode) => {
          if (updated.type !== current.type) return false;
          const redraw = updated.attrs.reference !== current.attrs.reference || updated.attrs.name !== current.attrs.name;
          current = updated;
          dom.dataset.postEmbed = updated.attrs.reference;
          if (redraw) render();
          return true;
        },
        // Clicks on the widget's own buttons ("Vælg billeder", "Fjern") are theirs, not the editor's.
        stopEvent: (event: Event) =>
          event.type === "click" && !!(event.target as Element | null)?.closest?.("button"),
        ignoreMutation: () => true,
      };
    };
  },
});

/** A picture, or the widget an embed's source names (`album:12`). */
const PostImage = Image.extend({
  parseMarkdown(token, helpers) {
    const source = String(token.href ?? "");
    if (EMBED_SOURCE.test(source)) {
      return helpers.createNode("postEmbed", { name: unescapeEmbedName(String(token.text ?? "")), reference: source });
    }
    return helpers.createNode("image", { src: source, alt: token.text ?? "", title: token.title ?? null });
  },
}).configure({ inline: true, allowBase64: false });

// -------------------------------------------------------------------------------- mentions

// core.mentions.MENTION_RE: `@[Anders Hansen](42)`, or `@[Inspektionen](g55)` for an embedsgruppe.
const MENTION = /^@\[([^[\]\n]{1,100})\]\((g?\d{1,10})\)/;

const PostMention = Node.create({
  name: "postMention",
  group: "inline",
  inline: true,
  atom: true,
  selectable: true,

  addAttributes() {
    return { name: { default: "" }, reference: { default: "" } };
  },

  parseHTML() {
    return [
      {
        tag: "span[data-post-mention]",
        getAttrs: (element) => ({
          name: element.getAttribute("data-name") ?? "",
          reference: element.getAttribute("data-post-mention") ?? "",
        }),
      },
    ];
  },

  renderHTML({ node, HTMLAttributes }) {
    return [
      "span",
      mergeAttributes(HTMLAttributes, {
        class: "post-mention",
        "data-post-mention": node.attrs.reference,
        "data-name": node.attrs.name,
      }),
      `@${node.attrs.name}`,
    ];
  },

  markdownTokenName: "postMention",

  markdownTokenizer: {
    name: "postMention",
    level: "inline",
    start: (src: string) => src.indexOf("@["),
    tokenize: (src: string) => {
      const match = MENTION.exec(src);
      if (!match) return undefined;
      return { type: "postMention", raw: match[0], name: match[1], reference: match[2] };
    },
  },

  parseMarkdown(token, helpers) {
    return helpers.createNode("postMention", { name: token.name, reference: token.reference });
  },

  renderMarkdown(node) {
    return `@[${node.attrs?.name ?? ""}](${node.attrs?.reference ?? ""})`;
  },
});

// ------------------------------------------------------------------------- the rest of it

// A bare address is how people write a link, and the server turns it into one (linkify) and shortens
// it; `[https://…](https://…)` would show the whole address instead. So a link whose text is its
// address is written as the address.
const PostLink = Link.extend({
  renderMarkdown(node, helpers, context) {
    const href = String(node.attrs?.href ?? "");
    const text = helpers.renderChildren(node);
    // Tiptap writes a link's opening and closing around its text separately; it says which text.
    const shown = String(context?.meta?.markText ?? "");
    if (shown && (shown === href || `mailto:${shown}` === href) && /^(https?:\/\/|mailto:)/.test(href)) return text;
    return `[${text}](${href})`;
  },
}).configure({
  openOnClick: false,
  autolink: true,
  defaultProtocol: "https",
  HTMLAttributes: { target: null, rel: null },
});

// A paragraph starting with what Markdown reads as a heading, quote or list marker ("# 1", "- ja",
// "1. maj") is escaped, so what was typed as text stays text.
const BLOCK_MARKER = /(^|  \n)(?:(#{1,6}|>|[-+*])(?=[ \t]|$)|(\d{1,9})([.)])(?=[ \t]|$))/g;

/** The text a paragraph's Markdown starts lines with, escaped where it would read as a block. */
export function escapeBlockMarkers(markdown: string): string {
  return markdown.replace(BLOCK_MARKER, (_all, lead: string, marker?: string, digits?: string, dot?: string) =>
    marker ? `${lead}\\${marker}` : `${lead}${digits}\\${dot}`,
  );
}

// Also: no "&nbsp;" for an empty line (Tiptap's way of keeping blank lines), which the post would show
// as a blank paragraph; blank lines between paragraphs mean nothing in Markdown.
//
// A paragraph holding only a picture or a widget stays a paragraph: Tiptap would lift the picture out
// as a block, which an inline picture cannot be.
const PostParagraph = Paragraph.extend({
  parseMarkdown(token, helpers) {
    return helpers.createNode("paragraph", undefined, helpers.parseInline(token.tokens ?? []));
  },
  renderMarkdown(node, helpers) {
    const content = Array.isArray(node.content) ? node.content : [];
    return content.length ? escapeBlockMarkers(helpers.renderChildren(content)) : "";
  },
});

function extensions(draw: Draw | null) {
  return [
    StarterKit.configure({
      heading: false,
      codeBlock: false,
      underline: false,
      link: false,
      paragraph: false,
    }),
    PostParagraph,
    PostLink,
    PostImage,
    PostEmbed.configure({ draw }),
    PostMention,
    Markdown.configure({ markedOptions: { gfm: true, breaks: false } }),
  ];
}

/** The editor's Markdown: what the form sends. */
function serialize(editor: Editor): string {
  if (editor.isEmpty) return "";
  return (
    editor
      .getMarkdown()
      .replace(/\n{3,}/g, "\n\n")
      // An underscore inside a word (purge_notices) is never emphasis, nor is a star or an underscore
      // with a space on either side (2 * 3), so neither needs a backslash.
      .replace(/(?<=[\p{L}\p{N}])\\_(?=[\p{L}\p{N}])/gu, "_")
      .replace(/(?<= )\\([*_])(?= )/g, "$1")
      // The server reads no HTML (core.markdown), so "<", ">" and "&" are only ever text: written as
      // typed, not as entities. An "&" that would read as an entity (&amp;) keeps its escape.
      .replace(/&lt;/g, "<")
      .replace(/&gt;/g, ">")
      .replace(/&amp;(?!#?[a-zA-Z0-9]+;)/g, "&")
      .trim()
  );
}

/** For comparing: line endings as the editor writes them, and blank lines (which say nothing in
 * Markdown beyond the first) as one. */
function normalized(markdown: string): string {
  return markdown
    .replace(/\r\n?/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

/** Show `markdown` in the editor, as what it starts from: not a change, and not a step Ctrl+Z could
 * undo (which would empty the post). */
function load(editor: Editor, markdown: string): void {
  editor
    .chain()
    .command(({ tr }) => {
      tr.setMeta("addToHistory", false);
      return true;
    })
    .setContent(markdown, { emitUpdate: false, contentType: "markdown" })
    .run();
}

/** Whether the editor reads `markdown` and writes back the very same text. Only then is it shown in
 * the visual editor without asking: anything else would change on the first keystroke. */
export function roundTrips(editor: Editor, markdown: string): boolean {
  return rewritten(editor, markdown) === normalized(markdown);
}

/** `markdown` read into the editor and written out again; null where the editor cannot read it. */
export function rewritten(editor: Editor, markdown: string): string | null {
  try {
    load(editor, markdown);
    return serialize(editor);
  } catch {
    return null;
  }
}

/** What the visual editor has no room for, in words, for the note above a body that opens as
 * Markdown. Empty when it is only a matter of how the Markdown is written (`*` for a bullet). */
export function unsupportedParts(markdown: string): string[] {
  const found: string[] = [];
  const outsideCode = markdown.replace(/^(```|~~~)[\s\S]*?^\1/gm, "");
  if (/^ {0,3}#{1,6}[ \t]/m.test(outsideCode)) found.push("overskrifter");
  if (/^ {0,3}\|.*\|\s*$/m.test(markdown)) found.push("tabeller");
  if (/^ {0,3}(```|~~~)/m.test(markdown) || /^( {4}|\t)\S/m.test(outsideCode.replace(/^([-*+]|\d+[.)]) .*(\n {2,}.*)*/gm, "")))
    found.push("kodeblokke");
  if (/<\/?[a-z][^>]*>/i.test(outsideCode)) found.push("HTML");
  return found;
}

// ----------------------------------------------------------------------------- the toolbar

interface Tool {
  label: string;
  title: string;
  html?: string;
  run: (editor: Editor) => void;
  active?: (editor: Editor) => boolean;
}

const TOOLS: Tool[] = [
  { label: "B", html: "<strong>B</strong>", title: "Fed (Ctrl+B)", run: (e) => e.chain().focus().toggleBold().run(), active: (e) => e.isActive("bold") },
  { label: "I", html: "<em>I</em>", title: "Kursiv (Ctrl+I)", run: (e) => e.chain().focus().toggleItalic().run(), active: (e) => e.isActive("italic") },
  { label: "🔗", title: "Link", run: editLink, active: (e) => e.isActive("link") },
  {
    label: "•",
    title: "Punktliste",
    run: (e) => e.chain().focus().toggleBulletList().run(),
    active: (e) => e.isActive("bulletList"),
  },
  {
    label: "1.",
    title: "Nummereret liste",
    run: (e) => e.chain().focus().toggleOrderedList().run(),
    active: (e) => e.isActive("orderedList"),
  },
  { label: "❝", title: "Citat", run: (e) => e.chain().focus().toggleBlockquote().run(), active: (e) => e.isActive("blockquote") },
];

function editLink(editor: Editor): void {
  const current = (editor.getAttributes("link").href as string | undefined) ?? "";
  const answer = window.prompt("Link (fx https://…). Tomt fjerner linket.", current);
  if (answer === null) return;
  const href = answer.trim();
  const chain = editor.chain().focus().extendMarkRange("link");
  if (!href) {
    chain.unsetLink().run();
    return;
  }
  if (editor.state.selection.empty && !editor.isActive("link")) {
    chain.insertContent({ type: "text", text: href, marks: [{ type: "link", attrs: { href } }] }).run();
    return;
  }
  chain.setLink({ href }).run();
}

// ------------------------------------------------------------------------- mention picker

type MentionOption = { reference: string; name: string; avatar: string; detail: string };

// The word (or two) between an "@" and the caret, as mention.ts reads it in a textarea.
const MENTION_TRIGGER = /(?:^|\s)@([^\s@[\]()]{0,30}(?: [^\s@[\]()]{0,30})?)$/;

/** "@an" in the visual editor offers residents and embedsgrupper, as mention.ts does in a textarea,
 * and picking one puts a mention chip in the text. */
function mentionPicker(editor: Editor, lookupUrl: string) {
  const list = document.createElement("ul");
  list.className = "mention-picker";
  list.id = `post-mention-picker-${Math.random().toString(36).slice(2, 8)}`;
  list.setAttribute("role", "listbox");
  list.hidden = true;
  document.body.append(list);

  let options: MentionOption[] = [];
  let active = 0;
  let from = -1;
  let query = "";
  let timer = 0;
  let request = 0;

  const close = (): void => {
    options = [];
    from = -1;
    list.hidden = true;
    list.replaceChildren();
    editor.view.dom.removeAttribute("aria-activedescendant");
  };

  const pick = (option: MentionOption): void => {
    if (from < 0) return;
    const to = editor.state.selection.from;
    editor
      .chain()
      .focus()
      .insertContentAt({ from, to }, [
        { type: "postMention", attrs: { name: option.name.replace(/[[\]\n]/g, ""), reference: option.reference } },
        { type: "text", text: " " },
      ])
      .run();
    close();
  };

  const render = (): void => {
    list.replaceChildren();
    options.forEach((option, index) => {
      const item = document.createElement("li");
      item.id = `${list.id}-${index}`;
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", String(index === active));
      if (option.avatar) {
        const img = document.createElement("img");
        img.src = option.avatar;
        img.alt = "";
        item.append(img);
      }
      item.append(option.name);
      if (option.detail) {
        const small = document.createElement("small");
        small.textContent = option.detail;
        item.append(small);
      }
      item.addEventListener("mousedown", (event) => {
        event.preventDefault();
        pick(option);
      });
      list.append(item);
    });
    if (!options.length) {
      if (!query) return close();
      const empty = document.createElement("li");
      empty.className = "mention-empty";
      empty.setAttribute("aria-disabled", "true");
      empty.textContent = `Ingen beboere eller embedsgrupper matcher "${query}"`;
      list.append(empty);
    }
    list.hidden = false;
    const caret = editor.view.coordsAtPos(Math.max(from, 0));
    const width = Math.min(320, window.innerWidth - 16);
    list.style.width = `${width}px`;
    list.style.left = `${Math.max(8, Math.min(caret.left, window.innerWidth - width - 8)) + window.scrollX}px`;
    list.style.top = `${caret.bottom + 4 + window.scrollY}px`;
    if (options.length) editor.view.dom.setAttribute("aria-activedescendant", `${list.id}-${active}`);
  };

  const search = async (q: string): Promise<void> => {
    const mine = ++request;
    const response = await fetch(`${lookupUrl}?q=${encodeURIComponent(q)}`, { headers: { Accept: "application/json" } });
    if (!response.ok || mine !== request || from < 0) return;
    const data = (await response.json()) as {
      residents: { id: number; name: string; avatar: string }[];
      groups: { id: number; name: string; members: number }[];
    };
    options = [
      ...data.residents.map((r) => ({ reference: String(r.id), name: r.name, avatar: r.avatar, detail: "" })),
      ...data.groups.map((g) => ({ reference: `g${g.id}`, name: g.name, avatar: "", detail: `Embedsgruppe · ${g.members}` })),
    ];
    query = q;
    active = 0;
    render();
  };

  editor.view.dom.setAttribute("aria-controls", list.id);
  editor.on("update", () => {
    const { selection } = editor.state;
    if (!selection.empty || !editor.isFocused) return close();
    const $from = selection.$from;
    const before = $from.parent.textBetween(0, $from.parentOffset, "\n", "￼");
    const match = MENTION_TRIGGER.exec(before);
    if (!match) return close();
    from = selection.from - match[1].length - 1;
    window.clearTimeout(timer);
    timer = window.setTimeout(() => void search(match[1]), 150);
  });
  editor.on("blur", () => window.setTimeout(close, 150));

  return {
    /** Arrows, Enter, Tab and Escape while the list is open. */
    keydown(event: KeyboardEvent): boolean {
      if (list.hidden || from < 0) return false;
      if (event.key === "Escape") {
        close();
        return true;
      }
      if (!options.length) return false;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        active = (active + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length;
        render();
        return true;
      }
      if (event.key === "Enter" || event.key === "Tab") {
        pick(options[active]);
        return true;
      }
      return false;
    },
    destroy: () => list.remove(),
  };
}

// ---------------------------------------------------------------------------- mounting

export function mountPostEditor(textarea: HTMLTextAreaElement, options: PostEditorOptions): Editor {
  const form = textarea.form;
  const scope: HTMLElement = (form ?? textarea.parentElement ?? document.body) as HTMLElement;
  const sourceToolbar = scope.querySelector<HTMLElement>(".md-toolbar");
  const fileInput = scope.querySelector<HTMLInputElement>("[data-md-image]");
  const embeddedUrl = form?.dataset.embeddedUrl ?? "";
  const lookupUrl = document.body.dataset.mentionLookup ?? "";

  // ------------------------------------------------------------------------------ elements
  const wrapper = document.createElement("div");
  wrapper.className = "post-editor";
  const bar = document.createElement("div");
  bar.className = "post-editor-bar";
  const toolbar = document.createElement("div");
  toolbar.className = "post-editor-tools";
  toolbar.setAttribute("role", "toolbar");
  toolbar.setAttribute("aria-label", "Formatering");
  const modeButton = document.createElement("button");
  modeButton.type = "button";
  modeButton.className = "post-editor-mode";
  bar.append(toolbar, modeButton);
  const note = document.createElement("p");
  note.className = "post-editor-note";
  note.hidden = true;
  const surface = document.createElement("div");
  surface.className = "post-editor-surface";
  wrapper.append(bar, note, surface);
  (sourceToolbar ?? textarea).before(wrapper);
  // The composer's Markdown toolbar is for the textarea, and shown with it.
  if (sourceToolbar) sourceToolbar.dataset.postEditorSource = "";

  const label = textarea.id ? document.querySelector(`label[for="${textarea.id}"]`)?.textContent?.trim() : "";
  const required = textarea.required;

  // The server's drawing of each widget, once per reference.
  const drawn = new Map<string, Promise<string>>();
  const draw: Draw | null = embeddedUrl
    ? (reference, name) => {
        let html = drawn.get(reference);
        if (!html) {
          const data = new FormData();
          data.append("body", `![${escapeEmbedName(name)}](${reference})`);
          html = fetch(embeddedUrl, {
            method: "POST",
            headers: { "X-CSRFToken": options.csrfToken() },
            credentials: "same-origin",
            body: data,
          })
            .then((response) => (response.ok ? response.text() : ""))
            .then((text) => {
              const box = document.createElement("div");
              box.innerHTML = text;
              return box.querySelector(".board-embed")?.innerHTML ?? "";
            });
          drawn.set(reference, html);
          html.then((text) => text || drawn.delete(reference)).catch(() => drawn.delete(reference));
        }
        return html;
      }
    : null;

  let changed = false;
  let picker: ReturnType<typeof mentionPicker> | null = null;

  const editor = new Editor({
    element: surface,
    extensions: extensions(draw),
    editorProps: {
      attributes: {
        class: "prose-gahk post-editor-content",
        "aria-label": label || "Tekst",
        "aria-multiline": "true",
        role: "textbox",
      },
      handleKeyDown: (_view, event) => picker?.keydown(event) ?? false,
    },
    onUpdate: ({ editor: current }) => {
      changed = true;
      textarea.value = serialize(current);
    },
  });
  if (lookupUrl) picker = mentionPicker(editor, lookupUrl);

  // -------------------------------------------------------------------------------- tools
  const buttons: [HTMLButtonElement, Tool][] = [];
  const addButton = (tool: Tool): void => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "post-editor-tool";
    if (tool.html) button.innerHTML = tool.html;
    else button.textContent = tool.label;
    button.title = tool.title;
    button.setAttribute("aria-label", tool.title);
    button.addEventListener("mousedown", (event) => event.preventDefault());
    button.addEventListener("click", () => tool.run(editor));
    toolbar.append(button);
    buttons.push([button, tool]);
  };
  TOOLS.forEach(addButton);
  if (fileInput) {
    addButton({ label: "🖼", title: "Indsæt billede", run: () => fileInput.click() });
  }

  const updateButtons = (): void => {
    for (const [button, tool] of buttons) {
      if (tool.active) button.setAttribute("aria-pressed", String(tool.active(editor)));
    }
  };
  editor.on("selectionUpdate", updateButtons);
  editor.on("transaction", updateButtons);

  // -------------------------------------------------------------------------------- modes
  let visual = true;
  const setVisual = (on: boolean, remember: boolean): void => {
    visual = on;
    scope.classList.toggle("post-editor-visual", on);
    wrapper.classList.toggle("is-source", !on);
    modeButton.textContent = on ? "Markdown" : "Visuel editor";
    modeButton.title = on ? "Skriv teksten som Markdown" : "Skriv teksten i den visuelle editor";
    surface.hidden = !on;
    toolbar.hidden = !on;
    textarea.hidden = on;
    // A hidden required field the browser cannot point at would stop the form without a word; the
    // server says "skriv noget" instead.
    textarea.required = required && !on;
    if (remember) {
      try {
        localStorage.setItem(MODE_KEY, on ? "visual" : "markdown");
      } catch {
        // private mode: not remembered, nothing else changes
      }
    }
    if (on) updateButtons();
  };

  const showNote = (text: string): void => {
    note.textContent = text;
    note.hidden = !text;
  };

  const toVisual = (): boolean => {
    const markdown = textarea.value;
    if (!roundTrips(editor, markdown)) {
      const parts = unsupportedParts(markdown);
      const what = parts.length ? `bruger ${parts.join(", ")}, som den visuelle editor ikke kan vise` : "er skrevet med Markdown, som den visuelle editor skriver lidt anderledes";
      if (
        !window.confirm(
          `Teksten ${what}. Skifter du, kan formateringen ændre sig, når du retter i teksten. Skift alligevel?`,
        )
      ) {
        return false;
      }
      load(editor, markdown);
    }
    showNote("");
    setVisual(true, true);
    return true;
  };

  modeButton.addEventListener("click", () => {
    if (visual) {
      // What the editor shows is what the form sends: written already if anything changed.
      if (changed) textarea.value = serialize(editor);
      showNote("");
      setVisual(false, true);
      textarea.focus();
      // The widgets under the textarea follow it (views.embedded).
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
      return;
    }
    if (toVisual()) {
      changed = false;
      editor.commands.focus("end");
    }
  });

  // ------------------------------------------------------------ the composer's insertions
  textarea.addEventListener("post-editor:insert", (event) => {
    if (!visual) return;
    const markdown = String((event as CustomEvent<{ markdown: string }>).detail?.markdown ?? "").trim();
    if (!markdown) return;
    event.preventDefault();
    const parsed = editor.markdown?.parse(markdown) as JSONContent | undefined;
    const blocks = parsed?.content ?? [];
    const { $from } = editor.state.selection;
    const chain = editor.chain().focus();
    if ($from.parent.isTextblock && $from.parent.content.size === 0) {
      // An empty line: the widget takes its place.
      chain.insertContentAt({ from: $from.before(), to: $from.after() }, blocks);
    } else {
      const after = $from.depth > 0 ? $from.after(1) : editor.state.doc.content.size;
      chain.insertContentAt(after, blocks);
    }
    chain.run();
  });

  textarea.addEventListener("post-editor:replace", (event) => {
    if (!visual) return;
    const { reference, replacement } = (event as CustomEvent<{ reference: string; replacement: string }>).detail ?? {};
    if (!reference) return;
    event.preventDefault();
    const { tr } = editor.state;
    editor.state.doc.descendants((node, pos) => {
      if (node.type.name === "postEmbed" && node.attrs.reference === reference) {
        tr.setNodeMarkup(pos, undefined, { ...node.attrs, reference: replacement });
      }
    });
    if (tr.docChanged) editor.view.dispatch(tr);
  });

  // --------------------------------------------------------------------------- start
  let remembered = "visual";
  try {
    remembered = localStorage.getItem(MODE_KEY) ?? "visual";
  } catch {
    // as above
  }
  if (remembered === "markdown") {
    setVisual(false, false);
  } else if (roundTrips(editor, textarea.value)) {
    setVisual(true, false);
  } else {
    const parts = unsupportedParts(textarea.value);
    showNote(
      parts.length
        ? `Teksten bruger ${parts.join(", ")}, som den visuelle editor ikke kan vise, så den vises som Markdown. Tryk «Visuel editor» for at skifte alligevel.`
        : "Teksten er skrevet med Markdown, som den visuelle editor ville skrive lidt anderledes, så den vises som Markdown. Tryk «Visuel editor» for at skifte alligevel.",
    );
    setVisual(false, false);
  }
  return editor;
}
