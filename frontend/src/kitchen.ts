// Køkkenvagter: ask before taking a shift. Any form with data-duty-confirm opens the page's shared
// <dialog data-duty-dialog>; delegated on document so rows htmx loads later are covered too.

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || !form.dataset.dutyConfirm) return;
  const dialog = document.querySelector<HTMLDialogElement>("[data-duty-dialog]");
  if (!dialog || typeof dialog.showModal !== "function") return; // no dialog support: submit as-is

  event.preventDefault();
  const text = dialog.querySelector<HTMLElement>("[data-duty-dialog-text]");
  if (text) text.textContent = form.dataset.dutyConfirm;
  const spots = form.querySelector<HTMLInputElement>("input[name=spots]");
  const count = dialog.querySelector<HTMLElement>("[data-duty-dialog-spots]");
  if (count) {
    const n = Number(spots?.value ?? "1");
    count.textContent = n > 1 ? `Du tager ${n} pladser.` : "";
  }

  // Køkkengruppen: a spot in the plan also says where its shift's page is (data-duty-shift), as a
  // shift nobody has taken has no other link there.
  const admin = dialog.querySelector<HTMLElement>("[data-duty-admin]");
  const shiftLink = dialog.querySelector<HTMLAnchorElement>("[data-duty-shift-link]");
  const shiftUrl = form.dataset.dutyShift;
  if (admin) admin.hidden = !shiftUrl;
  if (shiftLink && shiftUrl) shiftLink.href = shiftUrl;

  // A shift taken within the hour before it starts, or while it runs, has no regret window
  // (data-duty-no-regret).
  const noRegret = form.dataset.dutyNoRegret !== undefined;
  const regret = dialog.querySelector<HTMLElement>("[data-duty-regret]");
  const noRegretText = dialog.querySelector<HTMLElement>("[data-duty-no-regret-text]");
  if (regret) regret.hidden = noRegret;
  if (noRegretText) noRegretText.hidden = !noRegret;

  dialog.returnValue = "";
  dialog.showModal();
  dialog.addEventListener(
    "close",
    () => {
      if (dialog.returnValue === "confirm") form.submit();
    },
    { once: true },
  );
});

// "Gem point" on a shift that has started or that someone is on (data-duty-points-confirm): asks first,
// as it changes what residents get, or already got. Saving the number it has asks nothing.
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || form.dataset.dutyPointsConfirm === undefined) return;
  const dialog = document.querySelector<HTMLDialogElement>("[data-duty-points-dialog]");
  const input = form.querySelector<HTMLInputElement>("input[name=points]");
  if (!dialog || !input || Number(input.value) === Number(input.defaultValue)) return;

  event.preventDefault();
  const points = dialog.querySelector<HTMLElement>("[data-duty-points-new]");
  if (points) points.textContent = String(Number(input.value));
  dialog.returnValue = "";
  dialog.showModal();
  dialog.addEventListener(
    "close",
    () => {
      if (dialog.returnValue === "confirm") form.submit();
    },
    { once: true },
  );
});

// "Udeblevet…" on the shift page: opens the fine form it controls (aria-controls) under the row.
document.addEventListener("click", (event) => {
  const button = (event.target as Element | null)?.closest<HTMLButtonElement>("button[data-duty-toggle]");
  const panel = button && document.getElementById(button.getAttribute("aria-controls") ?? "");
  if (!button || !panel) return;
  const open = panel.hidden;
  panel.hidden = !open;
  button.setAttribute("aria-expanded", String(open));
  if (open) panel.querySelector<HTMLInputElement>("input[name=fine]")?.focus();
});

// "Skema | Dage" above the plan on a phone (_duty_layout.html, which also sets the saved choice before
// the plan is drawn).
const layoutButtons = document.querySelectorAll<HTMLButtonElement>("button[data-duty-layout]");

function markLayout(): void {
  const current = document.documentElement.classList.contains("duty-days") ? "days" : "sheet";
  layoutButtons.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.dutyLayout === current)));
}

layoutButtons.forEach((button) =>
  button.addEventListener("click", () => {
    const layout = button.dataset.dutyLayout ?? "sheet";
    document.documentElement.classList.toggle("duty-days", layout === "days");
    try {
      localStorage.setItem("duty-layout", layout);
    } catch {
      // Storage blocked: the choice lasts until the page is left.
    }
    markLayout();
  }),
);
markLayout();
