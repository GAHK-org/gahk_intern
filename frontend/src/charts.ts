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

type SalesSeries = {
  labels: string[];
  periods: string[];
  amounts: number[];
  quantities: number[];
  sales: number[];
  metric: "beloeb" | "antal";
};

const kr = (v: number) =>
  `${v.toLocaleString("da-DK", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} kr`;

// Ølkælder sales per day/week/month: one series, so one colour and no legend (the card's title names
// it). Thin bars with a rounded data end and the 2px surface gap between them; the tooltip gives the
// full period and all three numbers whichever one the bars show.
function salesBars(id: string, spec: SalesSeries | undefined) {
  const el = document.getElementById(id) as HTMLCanvasElement | null;
  if (!el || !spec || !spec.labels.length) return;
  const byAmount = spec.metric !== "antal";
  new Chart(el, {
    type: "bar",
    data: {
      labels: spec.labels,
      datasets: [
        {
          label: byAmount ? "Salg (kr)" : "Antal",
          data: byAmount ? spec.amounts : spec.quantities,
          backgroundColor: ACCENT,
          hoverBackgroundColor: "#1f5fae",
          borderColor: SURFACE,
          borderWidth: { left: 1, right: 1 },
          borderRadius: { topLeft: 4, topRight: 4 },
          borderSkipped: "bottom",
          maxBarThickness: 28,
          categoryPercentage: 1,
          barPercentage: 0.9,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            title: (items) => spec.periods[items[0].dataIndex] ?? "",
            label: (ctx) => {
              const i = ctx.dataIndex;
              return [` ${kr(spec.amounts[i])}`, ` ${spec.quantities[i]} stk · ${spec.sales[i]} handler`];
            },
          },
        },
      },
      scales: {
        x: { grid: { display: false }, ticks: { color: MUTED, maxTicksLimit: 10, autoSkip: true, maxRotation: 0 } },
        y: {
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

const oel = document.getElementById("oel-stats-data");
if (oel) salesBars("chart-oel-sales", JSON.parse(oel.textContent || "{}"));

const node = document.getElementById("stats-data");
if (node) {
  const d = JSON.parse(node.textContent || "{}");
  pie("chart-applications", d.applications);
  pie("chart-heard", d.heard);
  timeseries("chart-visits", d.visits);
}
