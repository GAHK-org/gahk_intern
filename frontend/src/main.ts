import "./styles.css";
import "htmx.org";
import "idiomorph/htmx"; // registers hx-ext="morph" (Den Hurtige's feed; see ./feed)
import Alpine from "alpinejs";
import "./htmx-csrf"; // X-CSRFToken on every htmx request (site-wide; must precede any hx-post)
import "./send-once"; // one press, one send: no message or post saved twice (site-wide)
import "./back-navigation"; // a page brought back by Back reloads if something changed since (site-wide)
import "./charts"; // interactive charts on /statistik/ (no-op elsewhere)
import "./imageupload"; // downscale room-inspection photo uploads client-side (no-op elsewhere)
import "./push"; // this device's push subscription widget, notifications/_device.html (no-op without one)
import "./live"; // the page's WebSocket to its live topic, if it declares one (no-op elsewhere)
import "./feed"; // Den Hurtige live-feed poll guard (no-op elsewhere)
import "./live-region"; // elements that re-draw themselves on a live signal (no-op elsewhere)
import "./bell"; // the top bar's notification bell, live (no-op without one)
import "./opslagstavle-live"; // opslagstavlen's board: live cards and the "nye opslag" banner
import "./opslagstavle"; // opslagstavlen Markdown toolbar + image upload (no-op elsewhere)
import "./comments"; // "Svar" under a comment on opslagstavlen and begivenheder (no-op elsewhere)
import "./highlight"; // marks a board search's words in the cards (no-op without a search)
import "./events"; // begivenheder guest-list picker (no-op elsewhere)
import "./date-picker"; // every date box: a Danish calendar instead of the browser's (no-op without one)
import "./date-and-time"; // the 24-hour time boxes: tidying, the list of times, end follows start
import "./findable-select"; // the alumneliste editor's selects, findable with Ctrl+F (no-op elsewhere)
import "./reparationer"; // reparationer kanban drag-and-drop (no-op elsewhere)
import "./mention"; // @-mention picker on every [data-mentionable] field (no-op without one)
import "./imageviewer"; // full-screen picture viewer: opslagstavlen, Den Hurtige
import "./photo-album"; // photo album gallery viewer (no-op outside album pages)
import "./photo-album-approval"; // the photo album's approval page (no-op elsewhere)
import "./gahkflix"; // GAHKFlix: rows, uploader, editors and player (no-op outside body.flix)
import "./search"; // the top bar's site-wide search: suggestions as you type, arrow keys, "/" (no-op logged out)
import "./topbar"; // hide the sticky top bar on scroll-down (phones only)
import "./sidebar"; // the menu scrolls with the page until its end is in view (desktop only)
import "./cms-loader"; // Hjemmeside, the gahk.dk editor: fetches its own code on its pages only
import "./cms.css"; // its styles (small; in app.css so the lazy chunks carry no CSS)
import "./copy"; // copy buttons ([data-copy]): the calendar subscription's address
import "./install"; // the phone install banner, and /install's steps and install prompt
import "./kitchen"; // køkkenvagter: confirm before taking a shift (no-op elsewhere)
import "./kitchen-forecast"; // køkkenvagter: the balance forecast on Min køkkenkonto (no-op elsewhere)

// Alpine for small client-only interactions; HTMX (imported above) auto-wires hx-* attributes.
// NB: the ølkælder till (kiosk) is deliberately NOT an Alpine island — it runs on an iOS 10.3 iPad
// that cannot parse this bundle, so it ships self-contained ES5 in app/templates/oelkaelder/shop.html.
(window as unknown as { Alpine: typeof Alpine }).Alpine = Alpine;

Alpine.start();
