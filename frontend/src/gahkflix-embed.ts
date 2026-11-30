// A GAHKFlix film in a post on opslagstavlen (templates/opslagstavle/_gahkflix_widget.html): with a
// mouse over it, its picture follows the cursor. This sets --flix-pan-x and --flix-pan-y on the
// widget, the cursor's place from -0.5 to 0.5 either side of the middle; gahkflix.css's .flix-embed
// rules zoom the picture in and move it by them, and decide where that applies at all (a fine
// pointer, no reduced motion). One listener on the document, so widgets the live board or the
// composer's preview add later follow the cursor too, with no setup of their own.

const fine = window.matchMedia("(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)");

let current: HTMLElement | null = null;
let pending: { x: number; y: number } | null = null;
let frame = 0;

// An upcoming premiere the reader may not open does not lean in (gahkflix.css), so nor does it pan.
function follows(widget: HTMLElement): boolean {
  return !widget.classList.contains("is-premiere") || widget.querySelector("a.flix-embed-title") !== null;
}

function release(widget: HTMLElement): void {
  widget.style.removeProperty("--flix-pan-x");
  widget.style.removeProperty("--flix-pan-y");
}

function draw(): void {
  frame = 0;
  if (!current || !pending) return;
  const box = current.getBoundingClientRect();
  if (box.width === 0 || box.height === 0) return;
  const x = Math.min(Math.max((pending.x - box.left) / box.width, 0), 1) - 0.5;
  const y = Math.min(Math.max((pending.y - box.top) / box.height, 0), 1) - 0.5;
  current.style.setProperty("--flix-pan-x", x.toFixed(3));
  current.style.setProperty("--flix-pan-y", y.toFixed(3));
}

document.addEventListener(
  "pointermove",
  (event) => {
    if (event.pointerType !== "mouse" || !fine.matches) return;
    const widget = event.target instanceof Element ? event.target.closest<HTMLElement>(".flix-embed") : null;
    if (widget !== current) {
      if (current) release(current);
      current = widget && follows(widget) ? widget : null;
    }
    if (!current) return;
    pending = { x: event.clientX, y: event.clientY };
    if (!frame) frame = requestAnimationFrame(draw); // at most once a frame, however fast the mouse
  },
  { passive: true },
);

// Out of the widget: back to the middle, where the zoom (and its transition) let it go.
document.addEventListener("pointerout", (event) => {
  if (!current || (event.relatedTarget instanceof Node && current.contains(event.relatedTarget))) return;
  release(current);
  current = null;
  pending = null;
});
