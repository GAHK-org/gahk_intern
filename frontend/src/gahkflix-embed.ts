// A GAHKFlix film in a post on opslagstavlen (templates/opslagstavle/_gahkflix_widget.html): with a
// mouse over it, its picture follows the cursor. This only says where the cursor is: --flix-pan-x and
// --flix-pan-y on the picture, from -0.5 to 0.5 either side of the middle. gahkflix.css does the rest
// and decides where it applies at all (a fine pointer, no reduced motion): it animates those numbers
// itself, so the picture glides after the cursor, and back to the middle when the mouse leaves. One
// listener on the document, so widgets the live board or the composer's preview add later follow the
// cursor too, with no setup of their own.

const fine = window.matchMedia("(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)");

let widget: HTMLElement | null = null;
let picture: HTMLElement | null = null;
let pending: { x: number; y: number } | null = null;
let frame = 0;

// An upcoming premiere the reader may not open does not lean in (gahkflix.css), so nor does it pan.
function follows(candidate: HTMLElement): boolean {
  return !candidate.classList.contains("is-premiere") || candidate.querySelector("a.flix-embed-title") !== null;
}

function release(): void {
  picture?.style.removeProperty("--flix-pan-x");
  picture?.style.removeProperty("--flix-pan-y");
  widget = picture = pending = null;
}

function draw(): void {
  frame = 0;
  if (!widget || !picture || !pending) return;
  const box = widget.getBoundingClientRect();
  if (box.width === 0 || box.height === 0) return;
  const x = Math.min(Math.max((pending.x - box.left) / box.width, 0), 1) - 0.5;
  const y = Math.min(Math.max((pending.y - box.top) / box.height, 0), 1) - 0.5;
  picture.style.setProperty("--flix-pan-x", x.toFixed(3));
  picture.style.setProperty("--flix-pan-y", y.toFixed(3));
}

document.addEventListener(
  "pointermove",
  (event) => {
    if (event.pointerType !== "mouse" || !fine.matches) return;
    const over = event.target instanceof Element ? event.target.closest<HTMLElement>(".flix-embed") : null;
    if (over !== widget) {
      release();
      const image = over?.querySelector<HTMLElement>(".flix-embed-img");
      if (over && image && follows(over)) [widget, picture] = [over, image];
    }
    if (!widget) return;
    pending = { x: event.clientX, y: event.clientY };
    if (!frame) frame = requestAnimationFrame(draw); // at most once a frame, however fast the mouse
  },
  { passive: true },
);

// Out of the widget: the numbers go back to the middle, and CSS glides the picture there.
document.addEventListener("pointerout", (event) => {
  if (!widget || (event.relatedTarget instanceof Node && widget.contains(event.relatedTarget))) return;
  release();
});
