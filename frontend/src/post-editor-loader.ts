// The visual editor for a post on opslagstavlen and an event's description (post-editor.ts): its code
// (Tiptap, the bulk of it) is fetched only on a page with a `textarea[data-post-editor]`. The import
// lives here, in the main bundle, for the reason cms-loader.ts gives: the chunk imports nothing back.
import { csrfToken } from "./htmx-csrf";

const fields = document.querySelectorAll<HTMLTextAreaElement>("textarea[data-post-editor]");
if (fields.length) {
  void import("./post-editor").then((editor) => {
    fields.forEach((field) => editor.mountPostEditor(field, { csrfToken }));
  });
}
