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

  // Køkkengruppen may put someone else on a free spot instead (views.admin_add): the dialog shows its
  // resident picker only for a form that says where to send that (data-duty-assign).
  const assignSection = dialog.querySelector<HTMLElement>("[data-duty-assign-section]");
  const assignSelect = dialog.querySelector<HTMLSelectElement>("[data-duty-assign-resident]");
  const assignUrl = form.dataset.dutyAssign;
  if (assignSection) assignSection.hidden = !assignUrl;
  if (assignSelect) assignSelect.value = "";

  // After a shift nobody can take it themselves; Køkkengruppen may still put someone on
  // (data-duty-assign-only), so the dialog keeps only that. A shift taken within the hour before it
  // starts, or while it runs, has no regret window (data-duty-no-regret).
  const assignOnly = assignUrl !== undefined && form.dataset.dutyAssignOnly !== undefined;
  const noRegret = form.dataset.dutyNoRegret !== undefined;
  for (const el of dialog.querySelectorAll<HTMLElement>("[data-duty-take]")) el.hidden = assignOnly;
  const regret = dialog.querySelector<HTMLElement>("[data-duty-regret]");
  const noRegretText = dialog.querySelector<HTMLElement>("[data-duty-no-regret-text]");
  if (regret && !assignOnly) regret.hidden = noRegret;
  if (noRegretText) noRegretText.hidden = assignOnly || !noRegret;
  swapText(dialog.querySelector<HTMLElement>("[data-duty-dialog-title]"), "assignTitle", assignOnly);
  swapText(dialog.querySelector<HTMLElement>("[data-duty-assign-label]"), "assignOnlyLabel", assignOnly);

  dialog.returnValue = "";
  dialog.showModal();
  if (assignOnly) assignSelect?.focus();
  dialog.addEventListener(
    "close",
    () => {
      if (dialog.returnValue === "confirm") form.submit();
      else if (dialog.returnValue === "assign" && assignUrl && assignSelect?.value) {
        submitAssign(form, assignUrl, assignSelect.value);
      }
    },
    { once: true },
  );
});

// "Skriv på" without a resident chosen keeps the dialog open on the picker.
document.addEventListener("submit", (event) => {
  const dialogForm = event.target;
  if (!(dialogForm instanceof HTMLFormElement) || dialogForm.method !== "dialog") return;
  const submitter = (event as SubmitEvent).submitter as HTMLButtonElement | null;
  const select = dialogForm.querySelector<HTMLSelectElement>("[data-duty-assign-resident]");
  if (submitter?.value === "assign" && select && !select.value) {
    event.preventDefault();
    select.focus();
  }
});

// Shows the element's data-<key> text when `on`, its own first text otherwise (kept in data-default).
function swapText(el: HTMLElement | null, key: string, on: boolean): void {
  if (!el) return;
  el.dataset.default ??= el.textContent ?? "";
  el.textContent = on ? (el.dataset[key] ?? el.dataset.default) : el.dataset.default;
}

function submitAssign(source: HTMLFormElement, action: string, residentId: string): void {
  const post = document.createElement("form");
  post.method = "post";
  post.action = action;
  const fields: Record<string, string> = {
    csrfmiddlewaretoken: source.querySelector<HTMLInputElement>("input[name=csrfmiddlewaretoken]")?.value ?? "",
    resident: residentId,
    spots: "1",
    next: "market",
  };
  for (const [name, value] of Object.entries(fields)) {
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    post.append(input);
  }
  document.body.append(post);
  post.submit();
}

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
