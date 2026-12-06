// Interactive charts for /statistik/ and the Ølkælder's /oelkaelder/statistik (Chart.js, tree-shaken).
// Data comes from a `json_script` block rendered by the view; nothing runs on pages without it.
import {
  ArcElement,
  BarController,
  BarElement,
  CategoryScale,
  Chart,
  Filler,
  Legend,
  LinearScale,
  LineController,
  LineElement,
  PieController,
  PointElement,
  Tooltip,
} from "chart.js";

Chart.register(
  PieController, ArcElement, LineController, LineElement, PointElement,
  LinearScale, CategoryScale, Tooltip, Legend, Filler, BarController, BarElement,
);

// Validated categorical palette (dataviz reference, light surface), fixed order — never cycled.
const CATEGORICAL = ["#2a78d6", "#1baf7a", "#eda100", "#008300", "#4a3aa7", "#e34948", "#e87ba4", "#eb6834"];
const INK = "#0b0b0b";
const MUTED = "#898781";
const GRID = "#e1e0d9";
const SURFACE = "#ffffff";
const ACCENT = "#2a78d6";

Chart.defaults.font.family =
  'system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif';
Chart.defaults.color = MUTED;

type Series = { labels: string[]; data: number[] };

function pie(id: string, spec: Series | undefined) {
  const el = document.getElementById(id) as HTMLCanvasElement | null;
  if (!el || !spec || !spec.data.length) return;
  new Chart(el, {
    type: "pie",
    data: {
      labels: spec.labels,
      datasets: [{ data: spec.data, backgroundColor: CATEGORICAL, borderColor: SURFACE, borderWidth: 2 }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { position: "right", labels: { color: INK, boxWidth: 12, padding: 10 } },
        tooltip: {
          callbacks: {
            label: (ctx) => {
              const total = (ctx.dataset.data as number[]).reduce((a, b) => a + b, 0) || 1;
              const v = ctx.parsed as number;
              return ` ${ctx.label}: ${v} (${Math.round((v / total) * 100)}%)`;
            },
          },
        },
      },
    },
  });
}

function timeseries(id: string, spec: Series | undefined) {
  const el = document.getElementById(id) as HTMLCanvasElement | null;
  if (!el || !spec || !spec.data.length) return;
  new Chart(el, {
    type: "line",
    data: {
      labels: spec.labels,
      datasets: [
        {
          label: "Besøg",
          data: spec.data,
          borderColor: ACCENT,
          backgroundColor: "rgba(42,120,214,0.12)",
          borderWidth: 2,
          pointRadius: 2,
          pointHoverRadius: 5,
          fill: true,
          tension: 0.25,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      plugins: { legend: { display: false }, tooltip: { mode: "index", intersect: false } },
      scales: {
        x: { grid: { display: false }, ticks: { color: MUTED, maxTicksLimit: 8, autoSkip: true } },
        y: { beginAtZero: true, grid: { color: GRID }, ticks: { color: MUTED, precision: 0 } },
      },
    },
  });
}

type SalesStack = { product_id: number | null; name: string; color: string; values: number[] };
type SalesProduct = { name: string; color: string; value: number; amount: number; quantity: number };
type SalesSeries = {
  labels: string[];
  periods: string[];
  amounts: number[];
  quantities: number[];
  sales: number[];
  metric: "beloeb" | "antal";
  stacks: SalesStack[];
  products: SalesProduct[];
};

const kr = (v: number) =>
  `${v.toLocaleString("da-DK", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} kr`;

// Ølkælder sales per day/week/month, stacked by product: the period's nine best sellers in their own
// colours and the rest as "Andre" (gray), so each bar's height is the bucket's total. Colours come
// from the server, so a product has the same one here, in the pie and in the table. Thin bars, 2px
// surface gap between bars and between segments, rounded top only on the top segment; the tooltip
// gives the full period, every segment and the bucket's three totals.
function salesBars(id: string, spec: SalesSeries) {
  const el = document.getElementById(id) as HTMLCanvasElement | null;
  if (!el || !spec.labels.length) return;
  const byAmount = spec.metric !== "antal";
  const fmt = (v: number) => (byAmount ? kr(v) : `${v} stk`);
  const last = spec.stacks.length - 1;
  new Chart(el, {
    type: "bar",
    data: {
      labels: spec.labels,
      datasets: spec.stacks.map((s, i) => ({
        label: s.name,
        data: s.values,
        backgroundColor: s.color,
        borderColor: SURFACE,
        borderWidth: { left: 1, right: 1, top: i === last ? 0 : 1 },
        borderRadius: i === last ? { topLeft: 4, topRight: 4 } : 0,
        borderSkipped: "bottom" as const,
        maxBarThickness: 28,
        categoryPercentage: 1,
        barPercentage: 0.9,
      })),
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: {
          display: spec.stacks.length > 1,
          position: "bottom",
          labels: { color: INK, boxWidth: 12, padding: 10 },
        },
        tooltip: {
          itemSort: (a, b) => b.datasetIndex - a.datasetIndex, // same order as the stack, top first
          filter: (item) => (item.parsed.y ?? 0) !== 0,
          callbacks: {
            title: (items) => spec.periods[items[0].dataIndex] ?? "",
            label: (ctx) => ` ${ctx.dataset.label}: ${fmt(ctx.parsed.y ?? 0)}`,
            footer: (items) => {
              const i = items[0]?.dataIndex ?? 0;
              return `I alt ${kr(spec.amounts[i])} · ${spec.quantities[i]} stk · ${spec.sales[i]} handler`;
            },
          },
        },
      },
      scales: {
        x: {
          stacked: true,
          grid: { display: false },
          ticks: { color: MUTED, maxTicksLimit: 10, autoSkip: true, maxRotation: 0 },
        },
        y: {
          stacked: true,
          beginAtZero: true,
          grid: { color: GRID },
          border: { display: false },
          ticks: {
            color: MUTED,
            precision: 0,
            callback: (v) => (byAmount ? `${Number(v).toLocaleString("da-DK")} kr` : `${v}`),
          },
        },
      },
    },
  });
}

// Every product's share of the whole period: no "Andre" slice. The products the bars fold into
// Andre are grays here; the table beside the pie is its legend (a legend of 40 names would bury it).
function salesPie(id: string, spec: SalesSeries) {
  const el = document.getElementById(id) as HTMLCanvasElement | null;
  if (!el || !spec.products.length) return;
  const byAmount = spec.metric !== "antal";
  const whole = spec.products.reduce((a, p) => a + p.value, 0) || 1;
  new Chart(el, {
    type: "pie",
    data: {
      labels: spec.products.map((p) => p.name),
      datasets: [
        {
          data: spec.products.map((p) => p.value),
          backgroundColor: spec.products.map((p) => p.color),
          borderColor: SURFACE,
          borderWidth: 2,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            label: (ctx) => {
              const p = spec.products[ctx.dataIndex];
              const share = ((p.value / whole) * 100).toLocaleString("da-DK", { maximumFractionDigits: 1 });
              return ` ${p.name}: ${byAmount ? kr(p.amount) : `${p.quantity} stk`} (${share} %)`;
            },
          },
        },
      },
    },
  });
}

// The filters apply as soon as they change; the "Vis" button stays only for no-JS. A date input
// fires `change` while its year is still being typed (0002, 0020, ...), so dates wait a moment and
// only a complete, plausible date submits.
function autoSubmit(form: HTMLFormElement) {
  form.querySelector<HTMLElement>("[data-oel-stats-submit]")?.setAttribute("hidden", "");
  let timer: number | undefined;
  form.addEventListener("change", (e) => {
    const t = e.target as HTMLInputElement;
    window.clearTimeout(timer);
    if (t.type === "date") {
      if (t.value && Number(t.value.slice(0, 4)) < 2000) return;
      timer = window.setTimeout(() => form.requestSubmit(), 700);
    } else {
      form.requestSubmit();
    }
  });
}

const oel = document.getElementById("oel-stats-data");
if (oel) {
  const spec = JSON.parse(oel.textContent || "{}") as SalesSeries;
  salesBars("chart-oel-sales", spec);
  salesPie("chart-oel-products", spec);
}
const oelFilters = document.querySelector<HTMLFormElement>("form[data-oel-stats-filters]");
if (oelFilters) autoSubmit(oelFilters);

const node = document.getElementById("stats-data");
if (node) {
  const d = JSON.parse(node.textContent || "{}");
  pie("chart-applications", d.applications);
  pie("chart-heard", d.heard);
  timeseries("chart-visits", d.visits);
}
