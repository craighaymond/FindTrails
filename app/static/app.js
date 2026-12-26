/* GPS Trail Manager Frontend */
const state = {
  trails: [],
  libraryLoaded: false, // first /api/trails response landed (vs still loading)
  libraryLoading: false,
  libraryTotal: 0,
  libraryLoadError: null,
  locations: [],
  sources: [],
  prefetchResults: [],
  sourceSummary: [],
  webResults: null,
  webLinksOpen: false,
  activeSourceChip: "all",
  expandedGroups: new Set(),
  selectedIds: new Set(),
  currentBasemap: "topo",
  isGlobe: true,
  isTerrain3D: false,
  isBoxZoom: false,
  isWeatherOn: false,
  isPublicLandsOn: false,
  isCampWaterOn: false,
  map: null,
  mapLoaded: false,
  selectedTrailId: null,
  libChip: "all",
  discoverChip: "all",
  discoverMapOpen: false,
  lastImportedCount: 0,
  lastWatcherEventTs: null,
  currentSettings: null,
  sortCol: "name",
  sortAsc: true,
};

function toast(msg, type = "ok") {
  const container = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast ${type === "warn" ? "warn" : type === "err" ? "err" : ""}`;
  el.setAttribute("role", type === "err" ? "alert" : "status");
  el.textContent = msg;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

function toastWithUndo(msg, undoFn) {
  const container = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = "toast";
  el.setAttribute("role", "status");
  const span = document.createElement("span");
  span.textContent = msg + " ";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "btn btn-sm";
  btn.textContent = "Undo";
  btn.addEventListener("click", () => { el.remove(); undoFn(); });
  el.append(span, btn);
  container.appendChild(el);
  setTimeout(() => el.remove(), 10000);
}

function escapeHtml(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

/* ---- Immediate loading states (perceived perf) ----
   Every slow open/save/send shows something on the click itself: the
   trigger disables with a spinner (double-clicks cannot stack) and
   containers get aria-busy + a skeleton shell. Same pattern the
   preview modal and Strava list already used, generalized. */
function _setBtnBusy(btn, busy, label) {
  if (!btn) return false;
  if (busy) {
    if (btn.dataset.busy) return false; // already in flight
    btn.dataset.busy = "1";
    btn.dataset.busyHtml = btn.innerHTML;
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    btn.innerHTML =
      `<span class="btn-spinner" aria-hidden="true"></span>${escapeHtml(label || "Working…")}`;
    return true;
  }
  if (!btn.dataset.busy) return false;
  delete btn.dataset.busy;
  btn.removeAttribute("aria-busy");
  if (btn.dataset.busyHtml != null) {
    btn.innerHTML = btn.dataset.busyHtml;
    delete btn.dataset.busyHtml;
  }
  btn.disabled = false; // callers with state-managed disabled re-apply after
  return true;
}

function _loadingShellHtml(label, skeletonClass = "skeleton-row", count = 3) {
  const bars = Array.from({ length: count }, () =>
    `<div class="skeleton ${skeletonClass}" aria-hidden="true"></div>`).join("");
  return `<div class="loading-shell" role="status">` +
    `<span class="btn-spinner" aria-hidden="true"></span>${escapeHtml(label)}</div>${bars}`;
}

function _setAriaBusy(el, busy) {
  if (!el) return;
  if (busy) el.setAttribute("aria-busy", "true");
  else el.removeAttribute("aria-busy");
}

/* Only http(s) URLs from trail/source/search data may become links.
   javascript:, data:text/html, etc. collapse to "#". Thumbnails may also
   be data:image. Callers still escapeHtml() the result for the attribute. */
function safeUrl(url, opts = {}) {
  const raw = String(url ?? "").trim();
  if (!raw) return "#";
  if (opts.image && /^data:image\/(png|jpe?g|gif|webp);base64,/i.test(raw)) return raw;
  try {
    const parsed = new URL(raw, window.location.href);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") return parsed.href;
  } catch {}
  return "#";
}


/* ---- Pure UI helpers (unit-tested via Node extraction) ---- */

/* Turn any API error detail shape into a human-readable message.
   FastAPI 422s carry detail as an array of {loc, msg, type}; the old
   the old code rendered those as "[object Object]". */
function formatApiError(detail, status) {
  const prefix = status ? `Request failed (${status})` : "Request failed";
  if (detail == null || detail === "") return prefix;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const parts = detail.map((item) => {
      if (typeof item === "string") return item;
      if (item && typeof item === "object") {
        const loc = Array.isArray(item.loc)
          ? item.loc.filter((x) => x !== "body").join(".")
          : "";
        const msg = item.msg || item.message || "";
        if (loc && msg) return `${loc}: ${msg}`;
        if (msg) return msg;
      }
      return "";
    }).filter(Boolean);
    return parts.length ? parts.join("; ") : prefix;
  }
  if (typeof detail === "object") {
    if (detail.msg || detail.message) return String(detail.msg || detail.message);
    try {
      const text = JSON.stringify(detail);
      return text && text !== "{}" ? `${prefix}: ${text}` : prefix;
    } catch { return prefix; }
  }
  return String(detail);
}

/* Server-health state machine: a single failed poll is "reconnecting"
   (non-blocking), only `missThreshold` consecutive failures is "offline".
   Any success resets to online. Pure so it can be unit-tested. */
function createServerHealthTracker(missThreshold = 3) {
  let misses = 0;
  let status = "online";
  return {
    record(ok) {
      if (ok) { misses = 0; status = "online"; }
      else {
        misses += 1;
        status = misses >= missThreshold ? "offline" : "reconnecting";
      }
      return status;
    },
    forceOffline() { misses = missThreshold; status = "offline"; return status; },
    get status() { return status; },
    get misses() { return misses; },
  };
}

/* Latest-request guard: begin() returns a token; only the newest token
   is current, so a slow earlier response can't overwrite a newer one. */
function createLatestRequestGuard() {
  let seq = 0;
  return {
    begin() { return ++seq; },
    isCurrent(token) { return token === seq; },
    invalidate() { seq += 1; },
  };
}

/* WCAG contrast ratio between two #rrggbb colors. */
function contrastRatio(hexA, hexB) {
  const lum = (hex) => {
    const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
      .map((v) => (v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4)));
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  };
  const [hi, lo] = [lum(hexA), lum(hexB)].sort((a, b) => b - a);
  return (hi + 0.05) / (lo + 0.05);
}

/* Best readable text color (black/white) on a palette background.
   Every EXPLORE_PALETTE color passes 4.5:1 with black (min 4.96:1);
   white managed only 1.98-4.23:1. */
function pillTextColor(bgHex) {
  return contrastRatio(bgHex, "#000000") >= contrastRatio(bgHex, "#ffffff")
    ? "#000000" : "#ffffff";
}

/* Local-timezone YYYY-MM-DD for a Date (device files showed UTC dates,
   off by one in the evening US time). */
function formatLocalDate(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function prefersReducedMotion() {
  return typeof window !== "undefined" && !!window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}
function motionDuration(ms) { return prefersReducedMotion() ? 0 : ms; }

// Coalesce rapid input events into one call per pause. Filter inputs
// over uncapped lists used to re-render the full list per keystroke.
function debounce120(fn) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), 120);
  };
}

/* ---- API access token bootstrap ----
   The launcher opens /#ft_token=... once; exchange it for an HttpOnly
   cookie, then strip it from the address bar/history. Reloads and later
   visits authenticate via the cookie. */
const authReady = (async () => {
  const match = window.location.hash.match(/ft_token=([^&]+)/);
  if (!match) return;
  const token = decodeURIComponent(match[1]);
  history.replaceState(null, "", window.location.pathname + window.location.search);
  try {
    await fetch("/api/auth/bootstrap", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    });
  } catch {}
})();

/* ---- Delegated actions ----
   Rendered HTML carries data-action + data-* params instead of inline
   inline-handler string interpolation, so quotes/apostrophes in
   trail names, keys, and URLs can never break out into script. */
document.addEventListener("click", (event) => {
  const el = event.target.closest("[data-action]");
  if (!el) return;
  const action = el.dataset.action;
  const id = Number(el.dataset.id);
  const key = el.dataset.key || "";
  const stop = () => event.stopPropagation();
  switch (action) {
    case "stop": stop(); break;
    case "cancel-bg": stop(); window.cancelBgTask(key); break;
    case "rate-trail": stop(); window.rateTrail(id, Number(el.dataset.rating)); break;
    case "zoom-trail": window.zoomToTrail(id); break;
    case "open-send": stop(); window.openSendModal(id); break;
    case "open-editor": stop(); window.openGpxEditor(id); break;
    case "reveal": stop(); window.revealTrail(id); break;
    case "open-share": stop(); window.openTrailShareMenu(el, id); break;
    case "delete-trail": window.deleteTrail(id); break;
    case "open-delete": stop(); window.openDeleteTrailModal(id); break;
    case "preview-search": stop(); window.previewSearchResult(key); break;
    case "explore-search": stop(); window.exploreSearchResult(key); break;
    case "download-single": stop(); window.downloadSingleResult(key); break;
    case "import-web-url": window.importDirectWebUrl(el.dataset.url || ""); break;
    case "focus-explore": window.focusExploreTrail(key); break;
    case "toggle-explore-check": stop(); window.toggleExploreCheck(key); break;
    case "preview-explore": stop(); window.previewExploreTrail(key); break;
    case "download-explore": stop(); window.downloadExploreSingle(key, el); break;
    case "find-gpx-idea": window.findGpxForIdea(el.dataset.name || ""); break;
    case "attention-map": window.showAttentionOnMap(id); break;
    case "attention-autofix": window.autofixGpxHealth(id); break;
    case "attention-edit": window.editGpxFromAttention(id); break;
    case "attention-dismiss": window.dismissGpxHealth(id); break;
    case "attention-delete": window.deleteFromAttention(id); break;
    case "show-all-trails": _libListShowAll = true; renderTrailList(); break;
    case "retry-library": refreshLibrary({ coalesce: true }); break;
  }
});


/* ==================== MODAL DIALOGS (focus trap / Escape / restore) ====================
   Existing code opens/closes modals by toggling .hidden in many places.
   A MutationObserver centralizes dialog behavior without rewriting every
   call site: on show, remember the opener and move focus in; while open,
   Tab is trapped and Escape clicks the modal's own close button (so its
   cleanup runs); on hide, focus returns to the opener. */
const _modalOpeners = new Map();
const _FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function _visibleModals() {
  return [...document.querySelectorAll(".modal-backdrop:not(.hidden)")];
}
function _modalFocusable(backdrop) {
  return [...backdrop.querySelectorAll(_FOCUSABLE)]
    .filter((el) => el.offsetParent !== null || el === document.activeElement);
}
function _closeModalViaButton(backdrop) {
  const btn = backdrop.querySelector('[id^="btn-close-"], #btn-cancel-delete-trail');
  if (btn) btn.click();
  else backdrop.classList.add("hidden");
}
function initModalDialogs() {
  document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
    new MutationObserver(() => {
      const open = !backdrop.classList.contains("hidden");
      if (open) {
        if (!_modalOpeners.has(backdrop)) {
          _modalOpeners.set(backdrop, document.activeElement);
        }
        const card = backdrop.querySelector(".modal-card");
        const first = _modalFocusable(backdrop)[0];
        // Prefer first real control; fall back to the card itself.
        const target = first && !first.id.startsWith("btn-close-") ? first : (card || first);
        if (target) setTimeout(() => target.focus(), 0);
      } else {
        const opener = _modalOpeners.get(backdrop);
        _modalOpeners.delete(backdrop);
        if (opener && document.contains(opener) && typeof opener.focus === "function") {
          opener.focus();
        }
      }
    }).observe(backdrop, { attributes: true, attributeFilter: ["class"] });
  });
  document.addEventListener("keydown", (event) => {
    const modals = _visibleModals();
    if (!modals.length) return;
    const top = modals[modals.length - 1];
    if (event.key === "Escape") {
      event.preventDefault();
      _closeModalViaButton(top);
    } else if (event.key === "Tab") {
      const items = _modalFocusable(top);
      if (!items.length) { event.preventDefault(); return; }
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && (document.activeElement === first || !top.contains(document.activeElement))) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || !top.contains(document.activeElement))) {
        event.preventDefault(); first.focus();
      }
    }
  });
}

/* Keyboard-operable rows: Enter/Space activates a focused row (click),
   ArrowUp/Down moves between sibling rows. Delegated so re-renders keep
   working; inner buttons/inputs keep their native behavior. */
const _ROW_SELECTOR = ".trail-item, .explore-trail-row, .device-trail-row, .group-header-row";
document.addEventListener("keydown", (event) => {
  const row = event.target.closest ? event.target.closest(_ROW_SELECTOR) : null;
  if (!row || event.target !== row) return;
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    row.click();
  } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    const rows = [...row.parentElement.querySelectorAll(_ROW_SELECTOR)]
      .filter((r) => r.offsetParent !== null);
    const idx = rows.indexOf(row);
    const next = rows[idx + (event.key === "ArrowDown" ? 1 : -1)];
    if (next) { event.preventDefault(); next.focus(); }
  }
});

/* Sortable table headers: Enter/Space sorts (click handler does the work). */
document.addEventListener("keydown", (event) => {
  const th = event.target.closest ? event.target.closest("th.sortable") : null;
  if (th && event.target === th && (event.key === "Enter" || event.key === " ")) {
    event.preventDefault();
    th.click();
  }
});

/* Keep aria-pressed in sync with .active on chips / map toggle buttons,
   including dynamically rendered ones. */
function syncPressedStates(root = document) {
  root.querySelectorAll(".filter-chip, .map-btn, .source-chip, .device-folder-chip, .strava-kind-chip")
    .forEach((el) => el.setAttribute("aria-pressed", el.classList.contains("active") ? "true" : "false"));
}
document.addEventListener("click", () => setTimeout(() => syncPressedStates(), 0));

/* Icon-only buttons get an accessible name from their title. */
function labelIconOnlyButtons(root = document) {
  root.querySelectorAll("button, a.btn").forEach((el) => {
    if (el.getAttribute("aria-label")) return;
    const text = (el.textContent || "").trim();
    const title = el.getAttribute("title");
    if (title && (text.length <= 2 || !/[A-Za-z]{3,}/.test(text))) {
      el.setAttribute("aria-label", title);
    }
  });
}

/* Capture which row/control has focus inside a container so a re-render
   can restore it instead of dropping keyboard focus to <body>. */
function _captureFocusKey(container) {
  const el = document.activeElement;
  if (!el || !container || !container.contains(el)) return null;
  const row = el.closest("[data-key],[data-id],[data-fpath],[data-skey],[data-glabel]");
  if (!row) return null;
  const attr = ["data-key", "data-id", "data-fpath", "data-skey", "data-glabel"]
    .find((a) => row.hasAttribute(a));
  return attr ? { attr, value: row.getAttribute(attr), wasCheckbox: el.type === "checkbox" } : null;
}
function _restoreFocusKey(container, saved) {
  if (!saved || !container) return;
  const row = container.querySelector(`[${saved.attr}="${CSS.escape(saved.value)}"]`);
  if (!row) return;
  const target = saved.wasCheckbox ? row.querySelector('input[type="checkbox"]') : row;
  if (target) target.focus();
}

/* ==================== MOVABLE BACKGROUND ACTIVITY WINDOW ==================== */
const bgTasks = new Map();
const STOP_SIGN_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="7.86 2 16.14 2 22 7.86 22 16.14 16.14 22 7.86 22 2 16.14 2 7.86 7.86 2" fill="rgba(239,68,68,0.22)"/><rect x="9" y="9" width="6" height="6" rx="0.8" fill="currentColor" stroke="none"/></svg>`;

function _renderBgActivityWindow() {
  const win = document.getElementById("bg-activity-window");
  const list = document.getElementById("bg-activity-list");
  const heading = document.getElementById("bg-activity-heading");
  if (!win || !list) return;
  if (bgTasks.size === 0) {
    win.classList.add("hidden");
    return;
  }
  if (heading) {
    heading.textContent =
      bgTasks.size === 1 ? "Working in Background" : `Working in Background (${bgTasks.size})`;
  }
  list.innerHTML = [...bgTasks.entries()]
    .map(([id, entry]) => {
      const safeId = escapeHtml(id);
      const stopBtn = typeof entry.onCancel === "function"
        ? `<button type="button" class="bg-stop-btn" title="Stop this background task" aria-label="Stop: ${escapeHtml(entry.label)}" data-action="cancel-bg" data-key="${safeId}">${STOP_SIGN_SVG}</button>`
        : "";
      return `<div class="bg-activity-item"><span class="bg-activity-dot"></span><span class="bg-activity-item-label">${escapeHtml(entry.label)}</span>${stopBtn}</div>`;
    })
    .join("");
  win.classList.remove("hidden");
}

function bgTaskStart(id, label, onCancel = null) {
  const existing = bgTasks.get(id);
  bgTasks.set(id, {
    label,
    onCancel: onCancel || (existing && existing.onCancel) || null,
    refs: (existing ? existing.refs || 1 : 0) + 1,
  });
  _renderBgActivityWindow();
}

function bgTaskUpdate(id, label) {
  const existing = bgTasks.get(id);
  if (!existing) return;
  bgTasks.set(id, { label, onCancel: existing.onCancel, refs: existing.refs || 1 });
  _renderBgActivityWindow();
}

function bgTaskEnd(id) {
  const existing = bgTasks.get(id);
  if (!existing) return;
  if ((existing.refs || 1) > 1) {
    existing.refs -= 1;
    return;
  }
  bgTasks.delete(id);
  _renderBgActivityWindow();
}

window.cancelBgTask = (id) => {
  const entry = bgTasks.get(id);
  bgTasks.delete(id);
  _renderBgActivityWindow();
  if (entry && typeof entry.onCancel === "function") {
    try {
      entry.onCancel();
    } catch {}
  }
};

function initDraggableBgWindow() {
  const win = document.getElementById("bg-activity-window");
  const header = document.getElementById("bg-activity-header");
  if (!win || !header) return;
  let dragging = false;
  let offsetX = 0;
  let offsetY = 0;

  const startDrag = (clientX, clientY) => {
    const rect = win.getBoundingClientRect();
    dragging = true;
    offsetX = clientX - rect.left;
    offsetY = clientY - rect.top;
    win.style.left = `${rect.left}px`;
    win.style.top = `${rect.top}px`;
    win.style.right = "auto";
    win.style.bottom = "auto";
  };

  const moveDrag = (clientX, clientY) => {
    if (!dragging) return;
    const maxL = Math.max(8, window.innerWidth - win.offsetWidth - 8);
    const maxT = Math.max(8, window.innerHeight - win.offsetHeight - 8);
    const left = Math.max(8, Math.min(maxL, clientX - offsetX));
    const top = Math.max(8, Math.min(maxT, clientY - offsetY));
    win.style.left = `${left}px`;
    win.style.top = `${top}px`;
  };

  const endDrag = () => {
    dragging = false;
  };

  header.addEventListener("mousedown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    startDrag(e.clientX, e.clientY);
  });
  window.addEventListener("mousemove", (e) => moveDrag(e.clientX, e.clientY));
  window.addEventListener("mouseup", endDrag);

  header.addEventListener(
    "touchstart",
    (e) => {
      if (e.touches && e.touches.length === 1) {
        e.preventDefault();
        startDrag(e.touches[0].clientX, e.touches[0].clientY);
      }
    },
    { passive: false }
  );
  window.addEventListener(
    "touchmove",
    (e) => {
      if (dragging && e.touches && e.touches.length === 1) {
        moveDrag(e.touches[0].clientX, e.touches[0].clientY);
      }
    },
    { passive: true }
  );
  window.addEventListener("touchend", endDrag);
}

const PUBLIC_LANDS_TILE_URL =
  "/api/tiles/blm/{z}/{x}/{y}.png";

const IS_MAC = /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || "");

function applyPlatformLabels() {
  if (!IS_MAC) return;
  const r1 = document.getElementById("kbd-rotate-primary");
  const r2 = document.getElementById("kbd-rotate-alt");
  const zm = document.getElementById("kbd-zoom");
  const relaunch = document.getElementById("offline-relaunch-hint");
  if (r1) r1.textContent = "Two-finger / Right-drag";
  if (r2) r2.textContent = "⌃ Control + Drag";
  if (zm) zm.textContent = "Pinch / Scroll";
  if (relaunch) relaunch.innerHTML = "<code>FindTrails.app</code> or <code>python3 run.py</code>";
}

function tuneMapScrollZoom(m) {
  if (!m || !m.scrollZoom) return;
  try {
    m.scrollZoom.setWheelZoomRate(1 / 200);
    m.scrollZoom.setZoomRate(1 / 65);
  } catch {}
}

function syncPublicLandsOverlay(targetMap, loaded, enabled, legendId, beforeLayerId, sourceId, layerId, fromUserClick = false) {
  const legend = document.getElementById(legendId);
  if (legend) legend.classList.toggle("hidden", !enabled);
  if (!targetMap || !loaded) {
    if (enabled && fromUserClick) toast("Public Lands: map is still loading — try again in a second.", "warn");
    return;
  }
  if (!enabled) {
    if (targetMap.getLayer(layerId)) targetMap.setLayoutProperty(layerId, "visibility", "none");
    return;
  }
  try {
    if (!targetMap.getSource(sourceId)) {
      targetMap.addSource(sourceId, {
        type: "raster",
        tiles: [PUBLIC_LANDS_TILE_URL],
        tileSize: 256,
        maxzoom: 13,
        attribution: "Public Lands © BLM SMA",
      });
      const beforeId = beforeLayerId && targetMap.getLayer(beforeLayerId) ? beforeLayerId : undefined;
      targetMap.addLayer(
        {
          id: layerId,
          type: "raster",
          source: sourceId,
          paint: { "raster-opacity": 0.42 },
        },
        beforeId
      );
    } else {
      targetMap.setLayoutProperty(layerId, "visibility", "visible");
    }
    if (fromUserClick) {
      const z = targetMap.getZoom();
      if (z < 5) {
        toast("Public Lands active — zoom into the U.S. to see BLM, USFS, NPS & State boundaries.", "ok");
      } else {
        toast("Public Lands active — shaded for BLM, USFS, NPS & State land (private/city land is unshaded).", "ok");
      }
    }
    if (legend && !legend.dataset.dateLoaded) {
      legend.dataset.dateLoaded = "1";
      api("/api/layer-date?layer=public_lands")
        .then((d) => {
          if (d?.date) {
            const span = document.createElement("span");
            span.className = "muted";
            span.style.marginLeft = "4px";
            span.textContent = `• BLM ${d.date}`;
            legend.appendChild(span);
          }
        })
        .catch(() => {});
    }
  } catch (err) {
    toast(`Public Lands overlay error: ${err.message}`, "err");
  }
}

const _overlayGuards = new Map();
function _overlayGuard(key) {
  if (!_overlayGuards.has(key)) _overlayGuards.set(key, createLatestRequestGuard());
  return _overlayGuards.get(key);
}

async function syncCampWaterOverlay(targetMap, loaded, enabled, sourceId, circleLayerId, labelLayerId, btnId = null, fromUserClick = false) {
  const btn = btnId ? document.getElementById(btnId) : null;
  if (!targetMap || !loaded) {
    if (enabled && fromUserClick) toast("Camp & Water: map is still loading — try again in a second.", "warn");
    return;
  }
  if (!enabled) {
    _overlayGuard(sourceId).invalidate();
    if (targetMap.getLayer(circleLayerId)) targetMap.setLayoutProperty(circleLayerId, "visibility", "none");
    if (targetMap.getLayer(labelLayerId)) targetMap.setLayoutProperty(labelLayerId, "visibility", "none");
    return;
  }
  const _campToken = _overlayGuard(sourceId).begin();

  if (!targetMap.getSource(sourceId)) {
    targetMap.addSource(sourceId, {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    targetMap.addLayer({
      id: circleLayerId,
      type: "circle",
      source: sourceId,
      paint: {
        "circle-color": ["match", ["get", "kind"], "camp", "#14b8a6", "#0ea5e9"],
        "circle-radius": 9.5,
        "circle-stroke-width": 2,
        "circle-stroke-color": "#ffffff",
      },
    });
    targetMap.addLayer({
      id: labelLayerId,
      type: "symbol",
      source: sourceId,
      layout: {
        "text-field": ["get", "icon"],
        "text-font": ["Noto Sans Regular"],
        "text-size": 11,
      },
    });
    targetMap.on("mouseenter", circleLayerId, () => (targetMap.getCanvas().style.cursor = "pointer"));
    targetMap.on("mouseleave", circleLayerId, () => (targetMap.getCanvas().style.cursor = ""));
    targetMap.on("click", circleLayerId, (e) => {
      const f = e.features?.[0];
      if (!f) return;
      const p = f.properties;
      new maplibregl.Popup({ maxWidth: "300px" })
        .setLngLat(e.lngLat)
        .setHTML(
          `
          <div class="popup-title">${p.icon} ${escapeHtml(p.name)}</div>
          <div class="popup-loc">${escapeHtml(p.subtype)} • ${escapeHtml(p.source)}</div>
          ${p.notes ? `<div class="popup-stats">${escapeHtml(p.notes)}</div>` : ""}
          <div class="popup-stats muted">Coords: ${p.lat}, ${p.lon}</div>
          <div class="popup-actions">
            <a class="btn btn-sm btn-primary" href="${drivingDirectionsUrl(p.lat, p.lon)}" target="_blank" rel="noopener" style="text-decoration:none;">${STEERING_WHEEL_SVG} Drive Here</a>
          </div>
        `
        )
        .addTo(targetMap);
    });
  } else {
    targetMap.setLayoutProperty(circleLayerId, "visibility", "visible");
    targetMap.setLayoutProperty(labelLayerId, "visibility", "visible");
  }

  const b = targetMap.getBounds();
  const s = b.getSouth(), n = b.getNorth(), w = b.getWest(), e = b.getEast();
  if (Math.abs(n - s) > 0.25 || Math.abs(e - w) > 0.25) {
    toast("Camp & Water: zoom in closer (~15 km window) to load campsites & water sources.", "warn");
    return;
  }
  const origLabel = btn ? btn.textContent : null;
  if (btn) btn.textContent = "⏳ Camp & Water";
  bgTaskStart(`camp-water-${sourceId}`, "Loading campsites & water sources...");
  try {
    const res = await api(
      `/api/pois/bbox?south=${s.toFixed(5)}&north=${n.toFixed(5)}&west=${w.toFixed(5)}&east=${e.toFixed(5)}`
    );
    if (!_overlayGuard(sourceId).isCurrent(_campToken)) return; // toggled off / superseded
    if (res.too_wide) {
      toast("Camp & Water: zoom in closer (~15 km window) to load campsites & water sources.", "warn");
    } else if (targetMap.getSource(sourceId)) {
      targetMap.getSource(sourceId).setData(res.geojson);
      if (fromUserClick) {
        if ((res.count || 0) === 0) {
          toast("Camp & Water: no public campsites or water sources mapped in this view.", "warn");
        } else {
          toast(`Camp & Water: ${res.camp_count || 0} campsite(s) & ${res.water_count || 0} water source(s) in view.`, "ok");
        }
      }
    }
  } catch (err) {
    if (_overlayGuard(sourceId).isCurrent(_campToken)) {
      toast(`Camp & Water unavailable: ${err.message || "network error"}`, "err");
    }
  } finally {
    bgTaskEnd(`camp-water-${sourceId}`);
    if (btn && origLabel) btn.textContent = origLabel;
  }
}

async function syncWeatherOverlay(targetMap, loaded, enabled, cardId, beforeLayerId, sourceId, layerId) {
  const card = document.getElementById(cardId);
  if (!targetMap || !loaded) {
    if (enabled && card) {
      card.innerHTML = `<div class="muted small">⏳ Map is still loading — weather will appear in a moment...</div>`;
      card.classList.remove("hidden");
    }
    return;
  }

  if (!enabled) {
    _overlayGuard(cardId).invalidate();
    if (card) card.classList.add("hidden");
    if (targetMap.getLayer(layerId)) targetMap.setLayoutProperty(layerId, "visibility", "none");
    return;
  }
  const _wxToken = _overlayGuard(cardId).begin();

  if (card && card.classList.contains("hidden")) {
    card.innerHTML = `<div class="muted small">⏳ Loading live radar &amp; forecast...</div>`;
    card.classList.remove("hidden");
  }

  const c = targetMap.getCenter();
  bgTaskStart(`weather-${cardId}`, "Loading live storm radar & forecast...");
  try {
    const data = await api(`/api/weather?lat=${c.lat.toFixed(4)}&lon=${c.lng.toFixed(4)}`);
    if (!_overlayGuard(cardId).isCurrent(_wxToken)) return; // toggled off / superseded

    // Update or add RainViewer radar tile layer below trail lines
    let radarActive = false;
    if (data.radar?.tile_url) {
      try {
        if (!targetMap.getSource(sourceId)) {
          targetMap.addSource(sourceId, {
            type: "raster",
            tiles: [data.radar.tile_url],
            tileSize: 256,
            maxzoom: 7,
            attribution: "Radar © RainViewer",
          });
          const beforeId = beforeLayerId && targetMap.getLayer(beforeLayerId) ? beforeLayerId : undefined;
          targetMap.addLayer(
            {
              id: layerId,
              type: "raster",
              source: sourceId,
              paint: { "raster-opacity": 0.62 },
            },
            beforeId
          );
        } else {
          const src = targetMap.getSource(sourceId);
          if (src && typeof src.setTiles === "function") src.setTiles([data.radar.tile_url]);
          targetMap.setLayoutProperty(layerId, "visibility", "visible");
        }
        radarActive = true;
      } catch (radarErr) {
        console.warn("Weather radar layer error:", radarErr);
      }
    }

    if (card && data.current) {
      const cur = data.current;
      const daysHtml = (data.daily || [])
        .map((d, idx) => {
          const dayLbl = idx === 0 ? "Today" : d.date.slice(5);
          const maxF = d.max_f != null ? `${d.max_f}°F` : "—";
          const minF = d.min_f != null ? `${d.min_f}°F` : "—";
          const maxCVal = d.max_c != null ? d.max_c : (d.max_f != null ? Math.round(((d.max_f - 32) * 5) / 9) : null);
          const minCVal = d.min_c != null ? d.min_c : (d.min_f != null ? Math.round(((d.min_f - 32) * 5) / 9) : null);
          const maxC = maxCVal != null ? `${maxCVal}°C` : "—";
          const minC = minCVal != null ? `${minCVal}°C` : "—";
          return `
            <div class="weather-day">
              <span class="muted">${escapeHtml(dayLbl)}</span>
              <span>${d.icon} ${maxF}/${minF}</span>
              <span class="muted" style="font-size:10px;">${maxC}/${minC}</span>
              <span class="muted">💧${d.precip_pct}%</span>
            </div>
          `;
        })
        .join("");

      const localRadarTime = data.radar?.timestamp
        ? new Date(data.radar.timestamp * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })
        : (data.radar?.time_utc || "");
      const radarAgeMin = data.radar?.timestamp
        ? Math.max(0, Math.round((Date.now() / 1000 - data.radar.timestamp) / 60))
        : null;
      const radarNote = radarActive && localRadarTime
        ? `Radar • ${escapeHtml(localRadarTime)} local${radarAgeMin > 20 ? ` (${radarAgeMin} min old)` : ""} (clear skies show no echo)`
        : `Forecast loaded • live radar feed unavailable`;

      card.innerHTML = `
        <div class="weather-now">
          <span>${cur.icon} ${cur.temp_f}°F / ${cur.temp_c}°C • ${escapeHtml(cur.label)}</span>
          <span class="muted small">💨 ${cur.wind_mph} mph</span>
        </div>
        <div class="weather-days">${daysHtml}</div>
        <div class="muted" style="font-size:10px;margin-top:4px;">${radarNote}</div>
      `;
      card.classList.remove("hidden");
    } else if (card) {
      card.innerHTML = `<div class="muted small">⚠ No weather data returned for this area.</div>`;
      card.classList.remove("hidden");
    }
  } catch (err) {
    if (card && _overlayGuard(cardId).isCurrent(_wxToken)) {
      card.innerHTML = `<div class="muted small">⚠ Weather unavailable (${escapeHtml(err.message || "network error")}).</div>`;
      card.classList.remove("hidden");
    }
  } finally {
    bgTaskEnd(`weather-${cardId}`);
  }
}

function updateSatelliteDateBadge(targetMap, badgeId, activeLayerOrBool) {
  const badge = document.getElementById(badgeId);
  if (!badge) return;
  if (!activeLayerOrBool || !targetMap) {
    badge.classList.add("hidden");
    return;
  }
  const layer = activeLayerOrBool === true ? "satellite" : String(activeLayerOrBool);
  const zoom = targetMap.getZoom();
  const c = targetMap.getCenter();

  if (layer === "satellite") {
    if (zoom < 7) {
      badge.textContent = "🛰 Satellite: zoom in for imagery date";
      badge.classList.remove("hidden");
      return;
    }
    badge.classList.remove("hidden");
    api(`/api/satellite-date?lat=${c.lat.toFixed(4)}&lon=${c.lng.toFixed(4)}&zoom=${zoom.toFixed(1)}`)
      .then((d) => {
        if (d && d.date) {
          const extra = [d.resolution_m ? `${d.resolution_m}m` : "", d.source || ""].filter(Boolean).join(" • ");
          badge.textContent = `🛰 Imagery: ${d.date}${extra ? ` (${extra})` : ""}`;
        } else {
          badge.textContent = "🛰 Imagery date unavailable here";
        }
      })
      .catch(() => {});
    return;
  }

  if (layer === "topo" || layer === "osm") {
    const label = layer === "topo" ? "Topo" : "Streets";
    badge.classList.remove("hidden");
    api(`/api/layer-date?layer=${layer}&lat=${c.lat.toFixed(4)}&lon=${c.lng.toFixed(4)}&zoom=${zoom.toFixed(1)}`)
      .then((d) => {
        if (d && d.date) {
          badge.textContent = `🗺 ${label} tile: ${d.date} • ${d.source}`;
        } else {
          badge.textContent = `🗺 ${label}: Live ${d?.source || "OpenStreetMap"}`;
        }
      })
      .catch(() => {});
  }
}

const TRAIL_TYPE_SVGS = {
  // Simple hiker silhouette with trekking pole
  hiking: `<svg class="trail-svg-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="13" cy="4" r="2"/><path d="M13 7l-2 6 3 3 1 5"/><path d="M11 13l-3 4-2 4"/><path d="M13 8l4 3"/><path d="M18 9v12"/></svg>`,
  // Minimal 2-wheel bicycle outline
  bike: `<svg class="trail-svg-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="5.5" cy="17.5" r="3.5"/><circle cx="18.5" cy="17.5" r="3.5"/><path d="M15 6h3l2 4.5"/><path d="M5.5 17.5L10 9h5l3.5 8.5"/><path d="M10 9l2 8.5"/></svg>`,
  // Classic arched-neck horse / knight profile outline
  horse: `<svg class="trail-svg-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 20h12l-2.5-5.5c1-1.5 2-2 3.5-1.5l2-1.5-2.5-4.5-4.5-2.5L11 2l-1.5 3C6.5 7.5 5 12 5 20z"/><circle cx="13" cy="8" r="0.8" fill="currentColor"/></svg>`,
  // Simple boxy 4WD/Jeep outline
  ohv: `<svg class="trail-svg-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 15V9l2-3h9l2 3h5v6h-2"/><path d="M9 15h6"/><circle cx="6.5" cy="16.5" r="2.5"/><circle cx="17.5" cy="16.5" r="2.5"/></svg>`,
  // Crossed skis outline
  ski: `<svg class="trail-svg-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 3l14 18"/><path d="M19 3L5 21"/><path d="M3 5c1-1.5 2-2 3-2"/><path d="M21 5c-1-1.5-2-2-3-2"/></svg>`,
  // Simple dog paw outline
  dogs: `<svg class="trail-svg-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="7" cy="9" r="1.5"/><circle cx="11" cy="6.5" r="1.5"/><circle cx="15" cy="7.5" r="1.5"/><circle cx="18" cy="11" r="1.5"/><path d="M8.5 17.5c0-2.5 2-4.5 4.5-4.5s4.5 2 4.5 4.5c0 1.2-1 2-2.2 2H10.7c-1.2 0-2.2-.8-2.2-2z"/></svg>`,
};

function hydrateTrailTypeChipIcons() {
  document.querySelectorAll(".chip-ico[data-ico]").forEach((el) => {
    const svg = TRAIL_TYPE_SVGS[el.dataset.ico];
    if (svg) el.innerHTML = svg;
  });
}

function activityIconsHtml(activities, fallbackText = "") {
  let list = [];
  if (Array.isArray(activities)) {
    list = activities.map((a) => String(a || "").toLowerCase());
  } else if (typeof activities === "string" && activities.trim()) {
    try {
      const parsed = JSON.parse(activities);
      if (Array.isArray(parsed)) list = parsed.map((a) => String(a || "").toLowerCase());
      else list = [activities.toLowerCase()];
    } catch {
      list = [activities.toLowerCase()];
    }
  }
  const blob = (list.join(" ") + " " + String(fallbackText || "")).toLowerCase();
  const icons = [];
  const add = (key, title) => {
    if (!icons.some((x) => x.key === key)) icons.push({ key, title });
  };
  if (/hik|foot|pedestrian|walk/.test(blob)) add("hiking", "Hiking");
  if (/bike|mtb|cycl|ebike|bicycl/.test(blob)) add("bike", "Bike / MTB");
  if (/horse|saddle|equest|bridle|stock|livestock/.test(blob)) add("horse", "Horse / Equestrian");
  if (/4wd|4x4|jeep|ohv|atv|motor|dirt\s*bike/.test(blob)) add("ohv", "4WD / Jeep / OHV");
  if (/ski|snow|nordic|winter/.test(blob)) add("ski", "Ski / Snow");
  if (/dog|pet/.test(blob)) add("dogs", "Dogs OK");
  if (!icons.length) add("hiking", "Hiking / Multi-Use");
  return `<span class="trail-type-icons">${icons.map((i) => `<span title="${i.title}">${TRAIL_TYPE_SVGS[i.key]}</span>`).join("")}</span>`;
}

function fmtDist(km) {
  if (km == null || Number.isNaN(Number(km))) return "—";
  const mi = km * 0.621371;
  return `${Number(km).toFixed(1)} km / ${mi.toFixed(1)} mi`;
}

function fmtElev(m) {
  if (m == null || Number.isNaN(Number(m))) return "—";
  const ft = m * 3.28084;
  return `${Math.round(m)} m / ${Math.round(ft)} ft`;
}

function fmtRawDuration(mins) {
  if (!mins || mins <= 0) return "";
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h > 0 ? `${h} hr ${m} min` : `${m} min`;
}

function fmtDuration(mins, activity = "hike") {
  const base = fmtRawDuration(mins);
  if (!base) return "";
  const labels = {
    hike: "hike",
    bike: "ride",
    horse: "horse",
    ohv: "4WD",
    ski: "ski",
  };
  const noun = labels[activity] || "hike";
  return `~${base} ${noun}`;
}

/* Estimate basis tooltip: which pace produced a time estimate. */
function _estBasisTitle(prof) {
  if (!prof || prof.est_flat_mph == null) return "Estimated moving time from your pace settings";
  const climb = prof.est_climb_ft_per_hr
    ? ` + ${Number(prof.est_climb_ft_per_hr).toLocaleString()} ft/hr climb` : "";
  const basis = prof.est_basis === "standard"
    ? "standard pace (Naismith's Rule for hiking)" : "your pace settings";
  return `Estimated moving time: ${prof.est_flat_mph} mph flat${climb} (${basis}). Adjust in Settings → Estimated Trail Time Paces.`;
}
function _estSpanHtml(prof) {
  return `<span style="color:#7dd3fc;font-weight:600;" title="${escapeHtml(_estBasisTitle(prof))}">⏱ ${escapeHtml(fmtDuration(prof.est_hike_min, prof.est_activity))}</span>`;
}

/* Opt-in conditional-request cache for big idempotent GET payloads
   (library list/geojson): repeat fetches send If-None-Match and a 304
   reuses the last parsed copy instead of re-transferring/re-parsing
   megabytes. Bounded; entries are the same objects the app already
   holds in state, so this adds references, not copies. */
const _etagCache = new Map(); // url -> {etag, data}
const _ETAG_CACHE_MAX = 12;

async function api(url, opts = {}) {
  await authReady;
  const { timeoutMs = 120000, signal: callerSignal, etagCache = false, ...fetchOpts } = opts;
  const cachedEntry = etagCache ? _etagCache.get(url) : null;
  if (cachedEntry) {
    fetchOpts.headers = { ...(fetchOpts.headers || {}), "If-None-Match": cachedEntry.etag };
  }
  const ctrl = new AbortController();
  let timedOut = false;
  const timer = timeoutMs > 0
    ? setTimeout(() => { timedOut = true; ctrl.abort(); }, timeoutMs)
    : null;
  const onCallerAbort = () => ctrl.abort();
  if (callerSignal) {
    if (callerSignal.aborted) ctrl.abort();
    else callerSignal.addEventListener("abort", onCallerAbort, { once: true });
  }
  let res;
  try {
    res = await fetch(url, { ...fetchOpts, signal: ctrl.signal });
  } catch (err) {
    if (timedOut) {
      const e = new Error(
        `Request timed out after ${Math.round(timeoutMs / 1000)}s — the local server may be busy. Try again.`
      );
      e.name = "TimeoutError";
      throw e;
    }
    throw err;
  } finally {
    if (timer) clearTimeout(timer);
    if (callerSignal) callerSignal.removeEventListener("abort", onCallerAbort);
  }
  if (res.status === 304 && cachedEntry) return cachedEntry.data;
  if (!res.ok) {
    let detail = null;
    try {
      const body = await res.json();
      detail = body.detail ?? body;
    } catch {}
    throw new Error(formatApiError(detail || res.statusText, res.status));
  }
  const text = await res.text();
  if (!text) return {};
  let data;
  try { data = JSON.parse(text); } catch { return {}; }
  if (etagCache) {
    const etag = res.headers.get("etag");
    if (etag) {
      _etagCache.delete(url);
      _etagCache.set(url, { etag, data });
      while (_etagCache.size > _ETAG_CACHE_MAX) {
        _etagCache.delete(_etagCache.keys().next().value);
      }
    }
  }
  return data;
}

/* ==================== TABS ==================== */
document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.querySelectorAll(".tab-btn").forEach((b) =>
      b.setAttribute("aria-selected", b === btn ? "true" : "false"));
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "map" && state.map) {
      setTimeout(() => state.map.resize(), 50);
    }
    if (btn.dataset.tab === "explore") {
      ensureExploreMap();
      setTimeout(() => exploreMap && exploreMap.resize(), 50);
    }
    scheduleSaveUiState();
  });
});

document.querySelector(".tabs")?.addEventListener("keydown", (event) => {
  if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
  const tabs = [...document.querySelectorAll(".tab-btn")];
  const idx = tabs.indexOf(document.activeElement);
  if (idx < 0) return;
  const next = tabs[(idx + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
  event.preventDefault();
  next.focus();
  next.click();
});

/* ==================== MAP (MAPLIBRE 3D GLOBE + TOPO/SATELLITE) ==================== */
/* MapLibre loads from a CDN; if it's unreachable (offline first run),
   the library list/search/detail must still work — only maps degrade. */
const MAPLIBRE_AVAILABLE = typeof maplibregl !== "undefined";
function showMapUnavailable(containerId) {
  const el = document.getElementById(containerId);
  if (!el || el.querySelector(".map-unavailable")) return;
  const div = document.createElement("div");
  div.className = "map-unavailable";
  div.setAttribute("role", "status");
  div.innerHTML = "<strong>Map unavailable</strong><span>The map library couldn't load (it comes from a CDN — check your internet connection and reload). Your trail library, search, and downloads still work.</span>";
  el.appendChild(div);
}

function initMap() {
  if (!MAPLIBRE_AVAILABLE) {
    showMapUnavailable("map");
    return;
  }
  const style = {
    version: 8,
    glyphs: "/static/vendor/fonts/{fontstack}/{range}.pbf",
    projection: { type: "globe" },
    sources: {
      topo: {
        type: "raster",
        tiles: ["/api/tiles/opentopo/{z}/{x}/{y}.png"],
        tileSize: 256,
        maxzoom: 17,
        attribution: "© OpenTopoMap (CC-BY-SA) • © OpenStreetMap contributors",
      },
      satellite: {
        type: "raster",
        tiles: [
          "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        ],
        tileSize: 256,
        maxzoom: 18,
        attribution: "Tiles © Esri — World Imagery",
      },
      osm: {
        type: "raster",
        tiles: ["/api/tiles/osm/{z}/{x}/{y}.png"],
        tileSize: 256,
        maxzoom: 19,
        attribution: "© OpenStreetMap contributors",
      },
    },
    layers: [
      { id: "layer-topo", type: "raster", source: "topo", layout: { visibility: "visible" }, paint: { "raster-fade-duration": 0 } },
      { id: "layer-satellite", type: "raster", source: "satellite", layout: { visibility: "none" }, paint: { "raster-fade-duration": 0 } },
      { id: "layer-osm", type: "raster", source: "osm", layout: { visibility: "none" }, paint: { "raster-fade-duration": 0 } },
    ],
  };

  const map = new maplibregl.Map({
    container: "map",
    style,
    center: [-98.5, 39.5],
    zoom: 2.4,
    attributionControl: true,
  });

  map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), "top-right");
  tuneMapScrollZoom(map);

  map.on("load", () => {
    state.mapLoaded = true;
    try {
      map.setProjection({ type: "globe" });
    } catch {}

    // Clustered points source (for globe & zoomed-out view)
    map.addSource("trail-points", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
      cluster: true,
      clusterMaxZoom: 9,
      clusterRadius: 42,
    });

    // Actual GPX route lines (appear as you zoom in!)
    map.addSource("trail-lines", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });

    // Free open AWS Terrarium DEM source for 3D Terrain
    map.addSource("terrain-dem", {
      type: "raster-dem",
      tiles: ["/api/tiles/terrarium/{z}/{x}/{y}.png"],
      tileSize: 256,
      maxzoom: 15,
      encoding: "terrarium",
    });

    // Start (S) / End (E) pins for selected trail + live elevation hover dot
    map.addSource("selected-endpoints", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    map.addSource("elev-hover-dot", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });

    map.addLayer({
      id: "trail-lines-casing",
      type: "line",
      source: "trail-lines",
      minzoom: 6,
      layout: { "line-join": "round", "line-cap": "round" },
      paint: {
        "line-color": "#0b1116",
        "line-width": ["interpolate", ["linear"], ["zoom"], 6, 2.8, 13, 4.8],
        "line-opacity": 0.75,
      },
    });

    map.addLayer({
      id: "trail-lines-layer",
      type: "line",
      source: "trail-lines",
      minzoom: 6,
      layout: { "line-join": "round", "line-cap": "round" },
      paint: {
        "line-color": [
          "case",
          ["==", ["get", "device"], 1],
          "#a855f7",
          "#ff6b2b",
        ],
        "line-width": ["interpolate", ["linear"], ["zoom"], 6, 1.6, 13, 2.8],
        "line-opacity": 0.95,
      },
    });

    map.addLayer({
      id: "trail-lines-labels",
      type: "symbol",
      source: "trail-lines",
      minzoom: 9.5,
      layout: {
        "symbol-placement": "line-center",
        "text-field": ["get", "name"],
        "text-font": ["Noto Sans Regular"],
        "text-size": 11.5,
        "text-max-width": 16,
        "text-padding": 6,
        "text-offset": [0, -0.8],
      },
      paint: {
        "text-color": "#f8fafc",
        "text-halo-color": "#0b1116",
        "text-halo-width": 2.2,
        "text-halo-blur": 0.4,
      },
    });

    map.addLayer({
      id: "clusters",
      type: "circle",
      source: "trail-points",
      filter: ["has", "point_count"],
      paint: {
        "circle-color": [
          "step",
          ["get", "point_count"],
          "#22c55e",
          10,
          "#38bdf8",
          50,
          "#f59e0b",
        ],
        "circle-radius": ["step", ["get", "point_count"], 16, 10, 21, 50, 27],
        "circle-stroke-width": 2,
        "circle-stroke-color": "#0f1419",
      },
    });

    map.addLayer({
      id: "cluster-count",
      type: "symbol",
      source: "trail-points",
      filter: ["has", "point_count"],
      layout: {
        "text-field": "{point_count_abbreviated}",
        "text-font": ["Noto Sans Regular"],
        "text-size": 12,
      },
      paint: { "text-color": "#06120b" },
    });

    map.addLayer({
      id: "unclustered-point",
      type: "circle",
      source: "trail-points",
      filter: ["!", ["has", "point_count"]],
      paint: {
        "circle-color": [
          "case",
          ["==", ["get", "device"], 1],
          "#a855f7",
          "#22c55e",
        ],
        "circle-radius": 6.5,
        "circle-stroke-width": 2,
        "circle-stroke-color": "#0f1419",
      },
    });

    map.addLayer({
      id: "selected-endpoints-circle",
      type: "circle",
      source: "selected-endpoints",
      paint: {
        "circle-color": ["match", ["get", "kind"], "S", "#22c55e", "S/E", "#22c55e", "#ef4444"],
        "circle-radius": ["match", ["get", "kind"], "S/E", 12, 10],
        "circle-stroke-width": 2.5,
        "circle-stroke-color": "#ffffff",
      },
    });

    map.addLayer({
      id: "selected-endpoints-label",
      type: "symbol",
      source: "selected-endpoints",
      layout: {
        "text-field": ["get", "kind"],
        "text-font": ["Noto Sans Regular"],
        "text-size": 11,
      },
      paint: { "text-color": "#000000" },
    });

    map.addLayer({
      id: "elev-hover-dot-layer",
      type: "circle",
      source: "elev-hover-dot",
      paint: {
        "circle-color": "#38bdf8",
        "circle-radius": 8,
        "circle-stroke-width": 3,
        "circle-stroke-color": "#ffffff",
      },
    });

    // Click cluster to zoom in (generous 16px hit box so the entire circle & number are easy to click on 3D globe)
    map.on("click", async (e) => {
      if (state.isBoxZoom) return;
      const pad = 16;
      const box = [
        [e.point.x - pad, e.point.y - pad],
        [e.point.x + pad, e.point.y + pad],
      ];
      const features = map.queryRenderedFeatures(box, { layers: ["clusters", "cluster-count"] });
      if (!features.length) return;
      const f = features[0];
      const clusterId = f.properties.cluster_id;
      if (clusterId == null) return;
      try {
        const zoom = await map.getSource("trail-points").getClusterExpansionZoom(clusterId);
        map.easeTo({ center: f.geometry.coordinates, zoom: Math.min(zoom + 1, 14) });
      } catch {
        map.easeTo({ center: f.geometry.coordinates, zoom: Math.min(map.getZoom() + 2.5, 14) });
      }
    });

    const hoverPopup = new maplibregl.Popup({
      closeButton: false,
      closeOnClick: false,
      offset: 12,
      maxWidth: "300px",
    });

    const showHoverTooltip = (e) => {
      const f = e.features?.[0];
      if (!f) return;
      // Geo props are slim (id/name/device); stats resolve from the
      // list payload, a superset of the rendered (filtered) ids.
      const p = _libraryTrailById(f.properties?.id) || f.properties;
      const rt = p.route_type || "One-Way";
      const elev =
        Number(p.elevation_gain_m) > 0
          ? `↗ ${fmtElev(p.elevation_gain_m)}`
          : "↗ —";
      hoverPopup
        .setLngLat(e.lngLat)
        .setHTML(
          `
          <div class="popup-title" style="font-size:13px;margin-bottom:2px;">${escapeHtml(p.name)}</div>
          <div class="popup-loc" style="margin-bottom:4px;">${escapeHtml(p.country)} / ${escapeHtml(p.state)} • ${escapeHtml(rt)}${p.gpx_date ? ` • 📅 ${escapeHtml(p.gpx_date)}` : ""}</div>
          <div class="popup-stats" style="margin-bottom:2px;">
            <b>${fmtDistWithType(p.distance_km, rt)}</b><br/>
            Elev Gain: <b>${elev}</b>
          </div>
          <div class="muted" style="font-size:11px;">Click for GPX, Send to Device &amp; Directions</div>
        `
        )
        .addTo(map);
    };

    const openPopupForFeature = (e) => {
      hoverPopup.remove();
      const f = e.features?.[0];
      if (!f) return;
      if (f.properties?.id != null) {
        const clickedId = Number(f.properties.id);
        state.selectedTrailId = clickedId;
        clearSelectedTrailCallout();
        renderTrailList();
        updateSelectedTrailStyle();
        const cardEl = document.querySelector(`#trail-list .trail-item[data-id="${clickedId}"]`);
        if (cardEl) cardEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
        const trailObj = _libraryTrailById(clickedId) || {
          id: clickedId,
          name: f.properties.name || "Trail",
          elevation_gain_m: 0,
        };
        openMainElevationDrawer(trailObj);
      }
      showTrailPopup(f.properties, e.lngLat);
    };
    map.on("click", "unclustered-point", openPopupForFeature);
    map.on("click", "trail-lines-layer", openPopupForFeature);
    map.on("click", "trail-lines-labels", openPopupForFeature);

    map.on("mousemove", "unclustered-point", showHoverTooltip);
    map.on("mousemove", "trail-lines-layer", (e) => {
      showHoverTooltip(e);
      syncMapHoverToChart(e.lngLat, activeMainProfile, activeMainChartCtrl, state.map, state.mapLoaded, "elev-hover-dot");
    });
    map.on("mouseleave", "unclustered-point", () => hoverPopup.remove());
    map.on("mouseleave", "trail-lines-layer", () => {
      hoverPopup.remove();
      if (activeMainChartCtrl) activeMainChartCtrl.clear();
      setMapHoverDot(state.map, state.mapLoaded, "elev-hover-dot", null);
    });

    ["clusters", "cluster-count", "unclustered-point", "trail-lines-layer"].forEach((layer) => {
      map.on("mouseenter", layer, () => (map.getCanvas().style.cursor = "pointer"));
      map.on("mouseleave", layer, () => (map.getCanvas().style.cursor = ""));
    });

    map.on("moveend", () => {
      if (_libraryGeoCache && _libraryGeoNeedsFetch(_libraryGeoCache.fingerprint)) {
        refreshLibrary({ coalesce: true });
      }
      updateSatelliteDateBadge(map, "sat-date-badge", state.currentBasemap);
      if (state.isWeatherOn) {
        syncWeatherOverlay(map, state.mapLoaded, true, "weather-card", "trail-lines-casing", "weather-radar", "weather-radar-layer");
      }
      if (state.isCampWaterOn) {
        syncCampWaterOverlay(map, state.mapLoaded, true, "pois-source", "pois-circle", "pois-label");
      }
    });

    refreshLibrary({ coalesce: true });
    syncMainBasemapLayers();
  });

  attachBoxZoomHandlers(map);
  attachMapContextMenu(map, "map");
  state.map = map;
}

function fmtDistWithType(km, routeType) {
  if (km == null || Number.isNaN(Number(km))) return "—";
  const val = Number(km);
  const mi = val * 0.621371;
  const rt = routeType || "One-Way";
  if (rt === "One-Way") {
    const rtKm = val * 2;
    const rtMi = mi * 2;
    return `${val.toFixed(1)} km / ${mi.toFixed(1)} mi one-way (~${rtKm.toFixed(1)} km / ${rtMi.toFixed(1)} mi RT)`;
  }
  return `${val.toFixed(1)} km / ${mi.toFixed(1)} mi ${rt.toLowerCase()}`;
}

function renderStarsHtml(trailId, rating) {
  const r = Number(rating || 0);
  return `<span class="star-bar" role="group" aria-label="Your rating${r ? `, ${r} of 5 stars` : ", not rated"}" title="Your rating (click to set)">${[1, 2, 3, 4, 5]
    .map(
      (n) =>
        `<button type="button" class="star-btn ${n <= r ? "lit" : ""}" data-action="rate-trail" data-id="${Number(trailId)}" data-rating="${n === r ? 0 : n}" aria-pressed="${n <= r}" aria-label="Rate ${n} star${n === 1 ? "" : "s"}${n === r ? " (click to clear rating)" : ""}">★</button>`
    )
    .join("")}</span>`;
}

/* Globe button: plain Google search for a trail, new tab. Query is
   "<name>" <state/region> [<type>] trail (name+state disambiguates
   same-named trails); without a region it falls back to "<name>" trail.
   The type word (ski / mountain bike / equestrian / ohv) is added only
   when the trail has exactly one non-hiking activity -- multi-use and
   default-hiking trails stay generic so results aren't biased -- and
   only when the name doesn't already say it. */
function _globeTypeWord(name, activities) {
  let list = [];
  if (Array.isArray(activities)) list = activities;
  else if (typeof activities === "string" && activities.trim()) {
    try {
      const parsed = JSON.parse(activities);
      list = Array.isArray(parsed) ? parsed : [activities];
    } catch { list = activities.split(/[,;/|]+/); }
  }
  const kinds = new Set();
  for (const a of list) {
    const v = String(a || "").toLowerCase();
    if (/ski|snow|nordic/.test(v)) kinds.add("ski");
    else if (/bike|mtb|cycl/.test(v)) kinds.add("mountain bike");
    else if (/horse|saddle|equest|bridle|pack/.test(v)) kinds.add("equestrian");
    else if (/4wd|4x4|jeep|ohv|atv|motor/.test(v)) kinds.add("ohv");
    else if (/hik|foot|pedestrian|walk/.test(v)) kinds.add("hiking");
    /* dogs etc. don't define the trail type */
  }
  if (kinds.size !== 1) return "";
  const [kind] = kinds;
  if (kind === "hiking") return ""; /* "trail" already implies it */
  const nameLc = String(name || "").toLowerCase();
  const inName = {
    ski: /\bski|snowshoe|nordic\b/,
    "mountain bike": /\bbike|mtb|cycl/,
    equestrian: /\bhorse|equestrian|bridle\b/,
    ohv: /\bohv|atv|jeep|4wd|4x4\b/,
  }[kind];
  return inName && inName.test(nameLc) ? "" : kind;
}

function googleSearchUrlFor(name, regionVal, activities) {
  const cleanName = String(name || "").trim().replace(/"/g, "");
  const region = String(regionVal || "").trim();
  const type = _globeTypeWord(cleanName, activities);
  const query = [`"${cleanName}"`, region, type, "trail"].filter(Boolean).join(" ");
  return `https://www.google.com/search?q=${encodeURIComponent(query)}`;
}

function globeButtonHtml(name, regionVal, activities, extraClass = "") {
  const label = `Search Google for ${String(name || "this trail")}`;
  return `<a class="btn btn-sm btn-ghost icon-btn globe-btn ${extraClass}" href="${escapeHtml(googleSearchUrlFor(name, regionVal, activities))}" target="_blank" rel="noopener" title="Search Google for this trail" aria-label="${escapeHtml(label)}" style="text-decoration:none;" data-action="stop">🌐</a>`;
}

/* For static placeholders beside modal/drawer titles. */
function setGlobeLink(el, name, regionVal, activities) {
  if (!el) return;
  if (!String(name || "").trim()) {
    el.classList.add("hidden");
    el.removeAttribute("href");
    return;
  }
  el.href = googleSearchUrlFor(name, regionVal, activities);
  el.title = "Search Google for this trail";
  el.setAttribute("aria-label", `Search Google for ${String(name)}`);
  el.classList.remove("hidden");
}

/* Route-type label for elevation chart titles: Loop / Out-and-back /
   Partial out-and-back / One-way, classified from geometry already loaded
   (no extra fetch). Thresholds: closed = end gap <= max(50 m, 1% of
   length, capped 200 m); retrace = share of arc-length samples in the
   latter 55% lying within 40 m of a much earlier sample. >=65% retrace
   on a closed route is a full out-and-back, >=25% a partial (lollipop);
   >=35% retrace on an open route is also partial. Under 150 m total the
   shape is too small to call, so no label. */
function _normalizeRouteType(stored) {
  const s = String(stored || "").trim().toLowerCase();
  if (s === "loop") return "Loop";
  if (s === "out & back" || s === "out-and-back" || s === "out and back") return "Out-and-back";
  if (s === "one-way" || s === "one way" || s === "point-to-point") return "One-way";
  return "";
}

function _segmentsFromGeometry(geom) {
  if (!geom) return [];
  if (geom.type === "LineString") return [geom.coordinates || []];
  if (geom.type === "MultiLineString") return geom.coordinates || [];
  if (geom.type === "Feature") return _segmentsFromGeometry(geom.geometry);
  return [];
}

function _segmentsFromProfile(prof) {
  const pts = (prof && prof.profile) || [];
  const seg = pts
    .filter((p) => p && p.lat != null && p.lon != null)
    .map((p) => [p.lon, p.lat]);
  return seg.length >= 2 ? [seg] : [];
}

function _routeTypeLabel(segments) {
  const segs = (segments || [])
    .map((seg) => (seg || []).filter((c) => Array.isArray(c) && c.length >= 2
      && Number.isFinite(c[0]) && Number.isFinite(c[1])))
    .filter((seg) => seg.length >= 2);
  if (!segs.length) return "";
  // Local equirectangular projection in metres, longitudes unwrapped
  // relative to the first point so antimeridian routes measure sanely.
  const lat0 = segs[0][0][1];
  const lon0 = segs[0][0][0];
  const kx = 111320 * Math.cos((lat0 * Math.PI) / 180);
  const proj = (c) => {
    let dLon = c[0] - lon0;
    dLon = ((dLon + 540) % 360) - 180;
    return [dLon * kx, (c[1] - lat0) * 110540];
  };
  const dist = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
  const flat = [];
  let disconnected = 1;
  let prevEnd = null;
  for (const seg of segs) {
    const pts = seg.map(proj);
    if (prevEnd && dist(prevEnd, pts[0]) > 100) disconnected += 1;
    for (const p of pts) {
      if (!flat.length || dist(flat[flat.length - 1], p) >= 1) flat.push(p);
    }
    prevEnd = pts[pts.length - 1];
  }
  if (flat.length < 4) return disconnected > 1 ? "Multi-segment" : "";
  const cum = [0];
  for (let i = 1; i < flat.length; i++) cum.push(cum[i - 1] + dist(flat[i - 1], flat[i]));
  const lengthM = cum[cum.length - 1];
  const segSuffix = disconnected > 1 ? ` · ${disconnected} segments` : "";
  if (lengthM < 150) return disconnected > 1 ? "Multi-segment" : "";
  // Arc-length resample to a fixed count: bounds the retrace scan at
  // 240^2 regardless of input size (50k-point tracks stay cheap).
  const N = 240;
  const samples = [];
  let j = 0;
  for (let i = 0; i < N; i++) {
    const target = (lengthM * i) / (N - 1);
    while (j < cum.length - 2 && cum[j + 1] < target) j++;
    const span = cum[j + 1] - cum[j] || 1;
    const t = Math.min(1, Math.max(0, (target - cum[j]) / span));
    samples.push([
      flat[j][0] + (flat[j + 1][0] - flat[j][0]) * t,
      flat[j][1] + (flat[j + 1][1] - flat[j][1]) * t,
    ]);
  }
  const closed = dist(flat[0], flat[flat.length - 1])
    <= Math.min(200, Math.max(50, lengthM * 0.01));
  let checked = 0;
  let retraced = 0;
  for (let i = Math.floor(N * 0.45); i < N; i++) {
    checked++;
    // Earlier samples only, excluding the opening stretch so a loop's
    // closing approach to its own start doesn't count as retracing.
    const jMax = i - Math.floor(N * 0.08);
    for (let k = Math.floor(N * 0.03); k <= jMax; k++) {
      if (dist(samples[i], samples[k]) <= 40) { retraced++; break; }
    }
  }
  const retrace = checked ? retraced / checked : 0;
  let base;
  if (closed && retrace >= 0.65) base = "Out-and-back";
  else if (closed && retrace >= 0.25) base = "Partial out-and-back";
  else if (closed) base = "Loop";
  else if (retrace >= 0.35) base = "Partial out-and-back";
  else base = "One-way";
  return base + segSuffix;
}

function _elevTitleHtml(name, label, extraHtml = "") {
  const typeHtml = label
    ? ` <span class="route-type-label">(${escapeHtml(label)})</span>`
    : "";
  return `${escapeHtml(name)}${typeHtml}${extraHtml ? ` ${extraHtml}` : ""}`;
}

const STEERING_WHEEL_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="2.2"/><path d="M12 14.2V21"/><path d="M9.9 11.2L3.5 9.2"/><path d="M14.1 11.2L20.5 9.2"/></svg>`;

const DOWNLOAD_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>`;

function drivingDirectionsUrl(lat, lon) {
  return `https://www.google.com/maps/dir/?api=1&destination=${encodeURIComponent(`${lat},${lon}`)}`;
}

function preferredExportFmt() {
  return (state.currentSettings?.preferred_export_format || "gpx").toLowerCase();
}

function saveStickyPreference(patch) {
  if (!state.currentSettings) return;
  const next = { ...state.currentSettings, ...patch };
  state.currentSettings = next;
  api("/api/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(next),
  }).catch(() => {});
}

function _libraryTrailById(id) {
  return (state.trails || []).find((x) => Number(x.id) === Number(id)) || null;
}

function showTrailPopup(featureProps, lngLat) {
  // Slim geo props carry id/name/device only; merge the full list row
  // (country/state/distance/difficulty/activities/start/...) over them.
  const props = { ...featureProps, ...(_libraryTrailById(featureProps?.id) || {}) };
  const rt = props.route_type || "One-Way";
  const dirLat = props.start_lat ?? lngLat.lat;
  const dirLon = props.start_lon ?? lngLat.lng;
  const fmt = preferredExportFmt();
  const html = `
    <div class="popup-title">${escapeHtml(props.name)}</div>
    <div class="popup-loc">${escapeHtml(props.country)} / ${escapeHtml(props.state)} • <b>${escapeHtml(rt)}</b></div>
    <div class="popup-stats">
      Distance: <b>${fmtDistWithType(props.distance_km, rt)}</b><br/>
      Elev Gain: <b>${props.elevation_gain_m > 0 ? "↗ " + fmtElev(props.elevation_gain_m) : "—"}</b><br/>
      ${props.difficulty ? `Difficulty: ${difficultyBadgeHtml(props.difficulty)}<br/>` : ""}
      Source: ${escapeHtml(props.source)}${props.gpx_date ? ` • 📅 ${escapeHtml(props.gpx_date)}` : ""}
    </div>
    <div class="popup-actions">
      <button class="btn btn-sm btn-primary" data-action="zoom-trail" data-id="${Number(props.id)}">Zoom Route</button>
      <a class="btn btn-sm" href="/api/trails/${Number(props.id)}/download?fmt=${encodeURIComponent(fmt)}" style="text-decoration:none;">↓ ${fmt.toUpperCase()}</a>
      <button class="btn btn-sm" data-action="open-send" data-id="${Number(props.id)}">Send to Device</button>
      <button class="btn btn-sm" type="button" data-action="open-share" data-id="${Number(props.id)}" aria-haspopup="menu" aria-expanded="false" title="Share, copy, reveal, or download this trail file">Share…</button>
      <button class="btn btn-sm" data-action="open-editor" data-id="${Number(props.id)}">✏ Edit GPX</button>
      <a class="btn btn-sm" href="${drivingDirectionsUrl(dirLat, dirLon)}" target="_blank" rel="noopener" title="Driving directions to trailhead in Google Maps" style="text-decoration:none;">${STEERING_WHEEL_SVG} Drive</a>
      ${globeButtonHtml(props.name, props.state, props.activities)}
      <button class="btn btn-sm" data-action="reveal" data-id="${Number(props.id)}">Folder</button>
      <button class="btn btn-sm btn-danger" data-action="delete-trail" data-id="${Number(props.id)}">Delete</button>
    </div>
  `;
  new maplibregl.Popup({ maxWidth: "360px" }).setLngLat(lngLat).setHTML(html).addTo(state.map);
}

function refreshTerrainAfterBasemapSwitch(map, terrainSourceId, chosenSourceId, isTerrainActive) {
  if (!map || !isTerrainActive()) return;
  const nudge = () => {
    if (!map || !isTerrainActive()) return;
    try {
      const activeSrc = map._activeDemSourceId || terrainSourceId;
      // Force MapLibre's 3D terrain Render-To-Texture drape cache to re-bake with the newly visible raster tiles
      map.setTerrain(null);
      map._terrainExaggeration = 1.2;
      map.setTerrain({ source: activeSrc, exaggeration: 1.2 });
    } catch {}
    map.triggerRepaint();
  };
  let nudged = false;
  const onRasterReady = (ev) => {
    if (ev.sourceId === chosenSourceId && ev.isSourceLoaded) {
      map.off("sourcedata", onRasterReady);
      if (!nudged) {
        nudged = true;
        requestAnimationFrame(nudge);
      }
    }
  };
  map.on("sourcedata", onRasterReady);
  // Immediate repaint + safety fallback if tiles were already cached or slow
  map.triggerRepaint();
  setTimeout(() => {
    map.off("sourcedata", onRasterReady);
    if (!nudged) {
      nudged = true;
      nudge();
    }
  }, 450);
}

function syncMainBasemapLayers() {
  if (!state.map || !state.mapLoaded) return;
  const chosen = state.currentBasemap || "topo";
  ["topo", "satellite", "osm"].forEach((name) => {
    const lid = `layer-${name}`;
    if (state.map.getLayer(lid)) {
      state.map.setLayoutProperty(lid, "visibility", name === chosen ? "visible" : "none");
    }
  });
  refreshTerrainAfterBasemapSwitch(state.map, "terrain-dem", chosen, () => state.isTerrain3D);
  updateSatelliteDateBadge(state.map, "sat-date-badge", chosen);
}

// Basemap switcher
document.querySelectorAll("#basemap-switcher .map-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#basemap-switcher .map-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const chosen = btn.dataset.layer;
    state.currentBasemap = chosen;
    syncMainBasemapLayers();
    saveStickyPreference({ default_basemap: chosen });
  });
});

// 3D Globe / Flat toggle
document.getElementById("btn-projection").addEventListener("click", (e) => {
  state.isGlobe = !state.isGlobe;
  e.target.textContent = state.isGlobe ? "3D Globe" : "Flat Map";
  if (state.map && state.mapLoaded) {
    try {
      state.map.setProjection({ type: state.isGlobe ? "globe" : "mercator" });
    } catch {}
  }
});

// Box Zoom mode (drag a rectangle to zoom in)
const boxZoomBtn = document.getElementById("btn-box-zoom");
let boxStart = null;
let boxEl = null;

function setBoxZoomMode(enabled) {
  state.isBoxZoom = enabled;
  boxZoomBtn.classList.toggle("active", enabled);
  if (!state.map) return;
  const canvas = state.map.getCanvas();
  canvas.style.cursor = enabled ? "crosshair" : "";
  if (enabled) state.map.dragPan.disable();
  else state.map.dragPan.enable();
}

boxZoomBtn.addEventListener("click", () => {
  setBoxZoomMode(!state.isBoxZoom);
  if (state.isBoxZoom) {
    toast("Drag a rectangle over any region on the globe/map to zoom in.");
  }
});

function attachBoxZoomHandlers(map) {
  const container = map.getContainer();

  container.addEventListener("mousedown", (e) => {
    if (!state.isBoxZoom || e.button !== 0) return;
    e.preventDefault();
    const rect = container.getBoundingClientRect();
    boxStart = { x: e.clientX - rect.left, y: e.clientY - rect.top };
    if (boxEl) boxEl.remove();
    boxEl = document.createElement("div");
    boxEl.className = "box-zoom-rect";
    boxEl.style.left = `${boxStart.x}px`;
    boxEl.style.top = `${boxStart.y}px`;
    boxEl.style.width = "0px";
    boxEl.style.height = "0px";
    container.appendChild(boxEl);
  });

  window.addEventListener("mousemove", (e) => {
    if (!boxStart || !boxEl) return;
    const rect = container.getBoundingClientRect();
    const curX = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
    const curY = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
    const left = Math.min(boxStart.x, curX);
    const top = Math.min(boxStart.y, curY);
    const width = Math.abs(curX - boxStart.x);
    const height = Math.abs(curY - boxStart.y);
    boxEl.style.left = `${left}px`;
    boxEl.style.top = `${top}px`;
    boxEl.style.width = `${width}px`;
    boxEl.style.height = `${height}px`;
  });

  window.addEventListener("mouseup", (e) => {
    if (!boxStart || !boxEl) return;
    const rect = container.getBoundingClientRect();
    const endX = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
    const endY = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
    const dx = Math.abs(endX - boxStart.x);
    const dy = Math.abs(endY - boxStart.y);

    const p1 = [Math.min(boxStart.x, endX), Math.min(boxStart.y, endY)];
    const p2 = [Math.max(boxStart.x, endX), Math.max(boxStart.y, endY)];

    boxEl.remove();
    boxEl = null;
    boxStart = null;

    if (dx > 12 && dy > 12) {
      const nw = map.unproject(p1);
      const se = map.unproject(p2);
      if (nw && se) {
        map.fitBounds(
          [
            [Math.min(nw.lng, se.lng), Math.min(nw.lat, se.lat)],
            [Math.max(nw.lng, se.lng), Math.max(nw.lat, se.lat)],
          ],
          { padding: 24, duration: motionDuration(700) }
        );
      }
    }
    setBoxZoomMode(false);
  });
}
function syncTerrainHelpPosition() {
  const card = document.getElementById("terrain-help-card");
  const drawer = document.getElementById("elev-drawer");
  if (!card || !drawer) return;
  card.classList.toggle("drawer-closed", drawer.classList.contains("hidden"));
}

/* ---- 3D camera floor guard ----
   In pitched terrain mode the camera can end up below the draped terrain
   (zooming into a slope, tilting at high zoom), which renders as clipping
   through the ground. After movement settles we compare the camera altitude
   against the terrain elevation under the camera and, if it is below ground
   plus a clearance margin, ease pitch down (then zoom out if pitch alone is
   not enough) until it clears. Checks run on moveend/idle only — never
   per-frame and never mid-gesture, so it cannot fight a drag. */

const CAMERA_FLOOR_MIN_PITCH = 15; // don't flatten past this; zoom out instead
const CAMERA_FLOOR_MAX_ZOOM_OUT = 2.5; // per correction; rechecked after

// Public-API camera estimate (fallback): MapLibre's default fov makes the
// camera-to-center distance 1.5x the canvas height in pixels.
function _cameraEstimate(centerLng, centerLat, zoom, pitchDeg, bearingDeg, heightPx, targetElevM) {
  const worldPx = 512 * Math.pow(2, zoom);
  const metersPerPx = (Math.cos((centerLat * Math.PI) / 180) * 40075016.686) / worldPx;
  const camDistPx = 1.5 * heightPx;
  const pitch = (pitchDeg * Math.PI) / 180;
  const altitude = (targetElevM || 0) + camDistPx * Math.cos(pitch) * metersPerPx;
  const offsetM = camDistPx * Math.sin(pitch) * metersPerPx;
  const bearing = (bearingDeg * Math.PI) / 180;
  // Camera sits opposite the bearing direction from the center.
  const dLat = (-Math.cos(bearing) * offsetM) / 111319.49;
  const dLng = (-Math.sin(bearing) * offsetM) /
    (111319.49 * Math.max(0.01, Math.cos((centerLat * Math.PI) / 180)));
  return { lng: centerLng + dLng, lat: centerLat + dLat, altitude };
}

// Pure clearance math. Returns null when clear, else the minimal
// {pitch, zoom} correction. Margin covers near-plane clipping, which starts
// before the camera is mathematically below ground.
function _cameraFloorPlan({ altitudeM, groundM, exaggeration, pitchDeg, zoom, targetElevM }) {
  if (!Number.isFinite(altitudeM) || !Number.isFinite(groundM)) return null;
  const marginM = Math.max(30, altitudeM * 0.03);
  const requiredAltM = groundM * (exaggeration || 1) + marginM;
  const deficitM = requiredAltM - altitudeM;
  if (deficitM <= 5) return null; // hysteresis: ignore borderline grazes
  const target = targetElevM || 0;
  const aboveM = Math.max(1, altitudeM - target);
  const requiredAboveM = Math.max(aboveM, requiredAltM - target);
  const ratio = requiredAboveM / aboveM;
  const pitchRad = (pitchDeg * Math.PI) / 180;
  const cosNew = Math.cos(pitchRad) * ratio;
  let pitch = pitchDeg;
  let newZoom = zoom;
  if (cosNew <= Math.cos((CAMERA_FLOOR_MIN_PITCH * Math.PI) / 180)) {
    pitch = (Math.acos(Math.min(1, cosNew)) * 180) / Math.PI;
  } else {
    pitch = Math.min(pitchDeg, CAMERA_FLOOR_MIN_PITCH);
    const pitchGain = Math.cos((pitch * Math.PI) / 180) / Math.cos(pitchRad);
    const zoomOut = Math.min(CAMERA_FLOOR_MAX_ZOOM_OUT, Math.log2(ratio / pitchGain));
    newZoom = Math.max(0, zoom - Math.max(0, zoomOut));
  }
  return { pitch, zoom: newZoom, deficitM, marginM, requiredAltM };
}

function attachCameraFloorGuard(map, isTerrainActive) {
  if (!map) return;
  map._cameraFloorIsActive = isTerrainActive;
  if (map._cameraFloorGuardAttached) return;
  map._cameraFloorGuardAttached = true;
  let scheduled = null;
  let correcting = false;
  let corrections = 0;

  const check = () => {
    scheduled = null;
    try {
      if (!map._cameraFloorIsActive || !map._cameraFloorIsActive()) return;
      if (map.getPitch() <= 1 || !map.getTerrain()) return;
      if (typeof map.queryTerrainElevation !== "function") return;
      let cam = null;
      const t = map.transform;
      if (t && typeof t.getCameraAltitude === "function" &&
          typeof t.getCameraLngLat === "function") {
        // Internal but exact in vendored MapLibre 5.24.2 (verified headless);
        // the estimate below is the fallback if a future bump removes it.
        const ll = t.getCameraLngLat();
        cam = { lng: ll.lng, lat: ll.lat, altitude: t.getCameraAltitude() };
      } else {
        const c = map.getCenter();
        const h = (map.getCanvas() && map.getCanvas().clientHeight) || 600;
        cam = _cameraEstimate(c.lng, c.lat, map.getZoom(), map.getPitch(),
          map.getBearing(), h,
          typeof map.getCameraTargetElevation === "function"
            ? map.getCameraTargetElevation() : 0);
      }
      const groundM = map.queryTerrainElevation([cam.lng, cam.lat]);
      if (groundM == null) return; // DEM not loaded there yet: no action
      const plan = _cameraFloorPlan({
        altitudeM: cam.altitude,
        groundM,
        exaggeration: map._terrainExaggeration ?? 1.2,
        pitchDeg: map.getPitch(),
        zoom: map.getZoom(),
        targetElevM: typeof map.getCameraTargetElevation === "function"
          ? map.getCameraTargetElevation() : 0,
      });
      if (!plan || corrections >= 3) return;
      corrections += 1;
      correcting = true;
      map.once("moveend", () => { correcting = false; schedule(80); });
      map.easeTo({
        pitch: plan.pitch,
        zoom: plan.zoom,
        duration: motionDuration(450),
        essential: false,
      });
    } catch {}
  };
  const schedule = (ms) => {
    if (scheduled) clearTimeout(scheduled);
    scheduled = setTimeout(check, ms);
  };
  map.on("movestart", (e) => {
    if (e && e.originalEvent) corrections = 0; // user gesture: fresh budget
  });
  map.on("moveend", () => { if (!correcting) schedule(120); });
  // DEM tiles may arrive after the move settles; idle catches that case.
  map.on("idle", () => { if (!correcting) schedule(120); });
}

let _terrainDemSeq = 0;

function setTerrainButtonLoading(btn, loading) {
  if (!btn) return;
  btn.classList.toggle("terrain-loading", loading);
  if (loading) btn.setAttribute("aria-busy", "true");
  else btn.removeAttribute("aria-busy");
}

function enable3DTerrainSafely(map, demSourceId, isTerrainActive, opts = {}) {
  if (!map || !isTerrainActive()) return;
  const exaggeration = opts.exaggeration ?? 1.2;
  const suppressScan = opts.onBeforeMove || (() => {});
  map._terrainExaggeration = exaggeration;
  attachCameraFloorGuard(map, isTerrainActive);

  // Proven MapLibre GL JS v5 fix for high-elevation 3D terrain blackouts:
  // 1) Wait for mercator projection to settle (idle),
  // 2) Tilt to 55° FIRST (while still flat 2D) and wait for moveend,
  // 3) Attach setTerrain() with a fresh raster-dem source ID so MapLibre's
  //    terrain TileManager is created cleanly for the final tilted frustum
  //    (never stuck at 0 renderable tiles from globe or mid-animation).
  const attachFreshTerrain = () => {
    if (!map || !isTerrainActive()) return;
    const prevId = map._activeDemSourceId || demSourceId;
    const freshId = `${demSourceId}-${++_terrainDemSeq}`;
    try {
      map.setTerrain(null);
      if (prevId && map.getSource(prevId)) {
        try { map.removeSource(prevId); } catch {}
      }
      map.addSource(freshId, {
        type: "raster-dem",
        tiles: ["/api/tiles/terrarium/{z}/{x}/{y}.png"],
        tileSize: 256,
        maxzoom: 15,
        encoding: "terrarium",
      });
      map._activeDemSourceId = freshId;
      map.setTerrain({ source: freshId, exaggeration });
      map.triggerRepaint();
      if (opts.onReady) {
        // Clear the button spinner once DEM tiles settle (idle),
        // with a hard fallback so it can never spin forever.
        let cleared = false;
        const clear = () => { if (!cleared) { cleared = true; opts.onReady(); } };
        map.once("idle", clear);
        setTimeout(clear, 2500);
      }
    } catch {
      if (opts.onReady) opts.onReady();
    }
  };

  const runTiltThenTerrain = () => {
    if (!map || !isTerrainActive()) return;
    const curZoom = map.getZoom();
    if (curZoom >= 8 && map.getPitch() < 50) {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        attachFreshTerrain();
      };
      suppressScan();
      map.once("moveend", finish);
      map.easeTo({ pitch: 55, duration: motionDuration(500) });
      setTimeout(finish, 700);
    } else {
      attachFreshTerrain();
      if (curZoom < 8 && opts.lowZoomToast) toast(opts.lowZoomToast);
    }
  };

  if (opts.hadGlobe) {
    let settled = false;
    const onSettled = () => {
      if (settled) return;
      settled = true;
      runTiltThenTerrain();
    };
    map.once("idle", onSettled);
    setTimeout(onSettled, 350);
  } else {
    runTiltThenTerrain();
  }
}

// 3D Terrain toggle
document.getElementById("btn-terrain").addEventListener("click", (e) => {
  state.isTerrain3D = !state.isTerrain3D;
  e.target.classList.toggle("active", state.isTerrain3D);
  const hint = document.getElementById("map-hint");
  const helpCard = document.getElementById("terrain-help-card");
  if (state.map && state.mapLoaded) {
    try {
      if (state.isTerrain3D) {
        const hadGlobe = state.isGlobe;
        if (state.isGlobe) {
          state.isGlobe = false;
          const projBtn = document.getElementById("btn-projection");
          if (projBtn) projBtn.textContent = "Flat Map";
          try { state.map.setProjection({ type: "mercator" }); } catch {}
        }
        setTerrainButtonLoading(e.target, true);
        const attachMainTerrain = () => {
          enable3DTerrainSafely(state.map, "terrain-dem", () => state.isTerrain3D, {
            hadGlobe,
            lowZoomToast: "3D Terrain enabled! Zoom into a trail, then right-click + drag to rotate & tilt.",
            onReady: () => setTerrainButtonLoading(
              document.getElementById("btn-terrain"), false),
          });
        };
        if (hint) {
          hint.textContent = IS_MAC
            ? "3D Terrain ON — Two-finger drag or ⌃ Control + drag to rotate 360° & tilt."
            : "3D Terrain ON — Right-click + drag (or Ctrl + drag) to rotate 360° & tilt.";
        }
        if (helpCard) {
          helpCard.classList.remove("hidden");
          syncTerrainHelpPosition();
        }
        if (hadGlobe) {
          requestAnimationFrame(() => requestAnimationFrame(attachMainTerrain));
        } else {
          attachMainTerrain();
        }
      } else {
        setTerrainButtonLoading(e.target, false);
        state.map.setTerrain(null);
        state.map.easeTo({ pitch: 0, bearing: 0, duration: motionDuration(500) });
        if (helpCard) helpCard.classList.add("hidden");
        if (hint) hint.textContent = "Spin & zoom the globe (Shift+Drag or Box Zoom to zoom a region) — routes appear as you zoom in.";
      }
    } catch (err) {
      toast(`3D Terrain error: ${err.message}`, "warn");
    }
  }
});

document.getElementById("btn-close-terrain-help").addEventListener("click", () => {
  document.getElementById("terrain-help-card").classList.add("hidden");
});

document.getElementById("btn-weather").addEventListener("click", (e) => {
  state.isWeatherOn = !state.isWeatherOn;
  e.target.classList.toggle("active", state.isWeatherOn);
  syncWeatherOverlay(
    state.map,
    state.mapLoaded,
    state.isWeatherOn,
    "weather-card",
    "trail-lines-casing",
    "weather-radar",
    "weather-radar-layer"
  );
});

document.getElementById("btn-public-lands").addEventListener("click", (e) => {
  state.isPublicLandsOn = !state.isPublicLandsOn;
  e.target.classList.toggle("active", state.isPublicLandsOn);
  syncPublicLandsOverlay(
    state.map,
    state.mapLoaded,
    state.isPublicLandsOn,
    "public-lands-legend",
    "trail-lines-casing",
    "public-lands-src",
    "public-lands-layer",
    true
  );
});

document.getElementById("btn-camp-water").addEventListener("click", (e) => {
  state.isCampWaterOn = !state.isCampWaterOn;
  e.target.classList.toggle("active", state.isCampWaterOn);
  syncCampWaterOverlay(state.map, state.mapLoaded, state.isCampWaterOn, "pois-source", "pois-circle", "pois-label", "btn-camp-water", true);
});

/* ==================== LIBRARY & FILTERS ==================== */
function getLibraryParams() {
  const params = new URLSearchParams();
  const q = document.getElementById("lib-search").value.trim();
  const country = document.getElementById("filter-country").value;
  const stateVal = document.getElementById("filter-state").value;
  if (q) params.set("q", q);
  if (country) params.set("country", country);
  if (stateVal) params.set("state", stateVal);
  return params;
}

let _libraryGeoCache = null; // {fingerprint, bucket, bbox, points, lines, meta}
let _libraryGeoZoomBucket = null;

// Library geometry scoping: below z12 the whole library at simplified
// geometry is the overview; at z12+ only the (padded) viewport is fetched
// so street zoom never pulls whole-library full geometry. Buckets step by
// 2 so small zoom changes reuse cached geometry.
const LIBRARY_GEO_VIEWPORT_MIN_ZOOM = 12;
function _libraryGeoBucket(zoom) {
  return Math.min(14, Math.max(4, Math.floor(zoom / 2) * 2));
}
function _libraryViewportBbox(padFraction) {
  if (!state.map) return null;
  const b = state.map.getBounds();
  const south = b.getSouth(), north = b.getNorth();
  const west = b.getWest(), east = b.getEast();
  const latPad = (north - south) * padFraction;
  const lonPad = (east - west) * padFraction;
  return {
    south: Math.max(-90, south - latPad), north: Math.min(90, north + latPad),
    west: west - lonPad, east: east + lonPad,
  };
}
function _bboxContains(outer, inner) {
  if (!outer || !inner) return false;
  // Antimeridian-crossing viewports (west > east) never reuse; refetch.
  if (outer.west > outer.east || inner.west > inner.east) return false;
  return inner.south >= outer.south && inner.north <= outer.north
    && inner.west >= outer.west && inner.east <= outer.east;
}
function _libraryGeoNeedsFetch(fingerprint) {
  if (!_libraryGeoCache || _libraryGeoCache.fingerprint !== fingerprint) return true;
  const zoom = state.map ? state.map.getZoom() : 8;
  if (_libraryGeoBucket(zoom) !== _libraryGeoCache.bucket) return true;
  if (zoom >= LIBRARY_GEO_VIEWPORT_MIN_ZOOM) {
    // Pan within the padded bbox reuses geometry; leaving it refetches.
    return !_bboxContains(_libraryGeoCache.bbox, _libraryViewportBbox(0));
  }
  return _libraryGeoCache.bbox != null; // zoomed back out to overview
}

function _applyLibraryGeometry(listTrails) {
  if (!_libraryGeoCache || !state.map || !state.mapLoaded) return;
  const ids = new Set((listTrails || []).map((t) => Number(t.id)));
  const filterFc = (fc) => ({
    type: "FeatureCollection",
    features: (fc?.features || []).filter((f) => ids.has(Number(f.properties?.id))),
  });
  state.map.getSource("trail-points").setData(filterFc(_libraryGeoCache.points));
  state.map.getSource("trail-lines").setData(filterFc(_libraryGeoCache.lines));
  updateSelectedTrailStyle();
}

/* Refresh coalescing + latest-wins sequence guard.
   Duplicate triggers (boot + map load, moveend, search/filter repeats)
   pass {coalesce:true} and join an identical in-flight refresh instead
   of re-fetching summary/list/geojson. Post-mutation callers (import,
   delete, editor save, reconnect) use the default: always a fresh
   fetch, because an in-flight refresh may predate their mutation.
   Either way only the latest sequence applies results, so a slow
   stale response can never overwrite a newer search/filter state. */
let _refreshSeq = 0;
let _refreshInFlight = null; // {key, paramsKey, listOnly, promise}

function refreshLibrary(opts = {}) {
  const params = getLibraryParams();
  const paramsKey = params.toString();
  const listOnly = !!opts.listOnly;
  const zoom = state.map ? state.map.getZoom() : 8;
  const zoomBucket = _libraryGeoBucket(zoom);
  const bbox = !listOnly && zoom >= LIBRARY_GEO_VIEWPORT_MIN_ZOOM
    ? _libraryViewportBbox(0.5) : null;
  const geoKey = listOnly
    ? "list"
    : `geo:${zoomBucket}:${bbox
        ? [bbox.south, bbox.north, bbox.west, bbox.east].map((v) => v.toFixed(5)).join(",")
        : "overview"}`;
  const key = `${paramsKey}|${geoKey}`;
  if (opts.coalesce && _refreshInFlight) {
    // Identical refresh already running, or a full refresh that is a
    // superset of this list-only one: join it.
    if (_refreshInFlight.key === key) return _refreshInFlight.promise;
    if (listOnly && !_refreshInFlight.listOnly
        && _refreshInFlight.paramsKey === paramsKey) {
      return _refreshInFlight.promise;
    }
  }
  const seq = ++_refreshSeq;
  const promise = _refreshLibraryInner({ seq, params, listOnly, zoomBucket, bbox });
  _refreshInFlight = { key, paramsKey, listOnly, promise };
  const clear = () => {
    if (_refreshInFlight && _refreshInFlight.promise === promise) {
      _refreshInFlight = null;
    }
  };
  promise.then(clear, clear);
  return promise;
}

async function _refreshLibraryInner({ seq, params, listOnly, zoomBucket, bbox }) {
  const isLatest = () => seq === _refreshSeq;
  const firstLoad = !state.libraryLoaded;
  if (firstLoad) state.libraryLoadError = null;
  state.libraryLoading = true;
  if (firstLoad) renderTrailList(); // skeleton shell, not "No trails yet"
  // Geometry fetch decision: when the zoom bucket/viewport already
  // proves a refetch is needed (or there is no cache yet, e.g. boot),
  // start it immediately in parallel with summary+list instead of
  // waiting out the waterfall. Only the fingerprint-changed case must
  // wait for the summary.
  let geoUrl = null;
  let geoPromise = null;
  if (!listOnly) {
    const geoParams = new URLSearchParams({ zoom: String(zoomBucket) });
    if (bbox) {
      geoParams.set("south", bbox.south.toFixed(5));
      geoParams.set("north", bbox.north.toFixed(5));
      geoParams.set("west", bbox.west.toFixed(5));
      geoParams.set("east", bbox.east.toFixed(5));
    }
    geoUrl = `/api/trails/geojson?${geoParams.toString()}`;
    if (_libraryGeoNeedsFetch(_libraryGeoCache?.fingerprint)) {
      geoPromise = api(geoUrl, { etagCache: true });
      geoPromise.catch(() => {}); // awaited below; avoid unhandled if summary/list fail first
    }
  }
  try {
    const [summary, listRes] = await Promise.all([
      api("/api/summary"),
      api(`/api/trails?${params.toString()}`, { etagCache: true }),
    ]);
    if (!isLatest()) return;
    const totalMi = (Number(summary.total_distance_km || 0) * 0.621371).toFixed(1);
    const tN = Number(summary.total_trails || 0);
    const cN = Number(summary.total_countries || 0);
    const sN = Number(summary.total_states || 0);
    document.getElementById("header-stats").textContent =
      `${tN} ${tN === 1 ? "trail" : "trails"} • ${cN} ${cN === 1 ? "country" : "countries"} • ${sN} ${sN === 1 ? "state" : "states"} • ${summary.total_distance_km} km / ${totalMi} mi`;
    const cacheEl = document.getElementById("cache-count");
    if (cacheEl) cacheEl.textContent = summary.cached_discovered ?? 0;

    updateWatcherUI(summary.watcher);
    populateLocationFilters(summary.locations);

    state.trails = listRes.trails;
    state.libraryTotal = tN;
    state.libraryLoadError = null;
    state.libraryLoaded = true;
    renderTrailList();

    // Map geometry: fetch zoom-simplified lines only when the library
    // fingerprint or zoom bucket changes. Search typing / country / state
    // filtering reuses the cached geometry and filters it client-side by
    // the (server-filtered) list IDs, instead of refetching megabytes.
    const fingerprint = summary.library_fingerprint || String(tN);
    if (!listOnly && (geoPromise || _libraryGeoNeedsFetch(fingerprint))) {
      const geoRes = await (geoPromise || api(geoUrl, { etagCache: true }));
      if (!isLatest()) return;
      _libraryGeoCache = {
        fingerprint, bucket: zoomBucket, bbox,
        points: geoRes.points, lines: geoRes.lines, meta: geoRes.meta || null,
      };
      _libraryGeoZoomBucket = zoomBucket;
      if (geoRes.meta?.truncated) {
        toast(`Showing nearest ${geoRes.meta.shown} of ${geoRes.meta.total} trails in view — zoom in for the rest`, "warn");
      }
      state.trailCoordsById = new Map();
      for (const f of geoRes.lines?.features || []) {
        const fid = Number(f.properties?.id);
        if (!fid || !f.geometry) continue;
        const pts = [];
        if (f.geometry.type === "LineString") {
          for (const c of f.geometry.coordinates) pts.push(c);
        } else if (f.geometry.type === "MultiLineString") {
          for (const seg of f.geometry.coordinates) {
            for (const c of seg) pts.push(c);
          }
        }
        if (pts.length) state.trailCoordsById.set(fid, pts);
      }
    }
    _applyLibraryGeometry(getFilteredLibraryTrails());
  } catch (err) {
    if (!isLatest()) return;
    state.libraryLoadError = err.message;
    const hs = document.getElementById("header-stats");
    if (hs && !state.trails.length) hs.textContent = "Library failed to load";
    toast(`Failed to load library: ${err.message}`, "err");
  } finally {
    state.libraryLoading = false;
    // Re-render only the empty/loading/error states; a populated list
    // was already rendered above and rebuilding 300 rows is the cost
    // this batch exists to avoid.
    if (!state.trails.length) renderTrailList();
    else _setAriaBusy(document.getElementById("trail-list"), false);
  }
}

/* Progressive My Trails updates during bulk imports: trails appear as
   they land instead of all at once at the end. List-only refresh
   (header + rows, no geometry refetch -- the map lines catch up on the
   final full refresh), coalesced to at most one per 800 ms with a
   trailing run so the last batch always shows. */
let _progressiveRefreshTimer = null;
let _progressiveRefreshLast = 0;
function refreshLibraryProgressive() {
  const now = Date.now();
  const wait = 800 - (now - _progressiveRefreshLast);
  if (wait <= 0) {
    _progressiveRefreshLast = now;
    refreshLibrary({ listOnly: true, coalesce: true });
    return;
  }
  if (_progressiveRefreshTimer) return;
  _progressiveRefreshTimer = setTimeout(() => {
    _progressiveRefreshTimer = null;
    _progressiveRefreshLast = Date.now();
    refreshLibrary({ listOnly: true, coalesce: true });
  }, wait);
}

function populateLocationFilters(locations) {
  state.locations = locations;
  const countrySel = document.getElementById("filter-country");
  const stateSel = document.getElementById("filter-state");
  const prevCountry = countrySel.value;
  const prevState = stateSel.value;

  const countries = [...new Set(locations.map((l) => l.country))];
  countrySel.innerHTML =
    `<option value="">All Countries</option>` +
    countries.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
  if (countries.includes(prevCountry)) countrySel.value = prevCountry;

  const states = locations
    .filter((l) => !countrySel.value || l.country === countrySel.value)
    .map((l) => l.state);
  const uniqueStates = [...new Set(states)];
  stateSel.innerHTML =
    `<option value="">All States / Regions</option>` +
    uniqueStates.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
  if (uniqueStates.includes(prevState)) stateSel.value = prevState;
}

function _matchesTrailTypeBlob(chip, blob) {
  if (chip === "hiking") return /hik|foot|pedestrian|walk|trail/.test(blob) && !/\b(only|exclusive)\b.*(ohv|4wd|ski)/.test(blob);
  if (chip === "bike") return /bike|mtb|cycl|ebike|bicycl|ridewithgps/.test(blob);
  if (chip === "horse") return /horse|saddle|equest|bridle|stock|livestock|pack/.test(blob);
  if (chip === "ohv") return /4wd|4x4|jeep|ohv|atv|motor|dirt\s*bike/.test(blob);
  if (chip === "ski") return /ski|snow|nordic|winter/.test(blob);
  if (chip === "dogs") return /dog|pet/.test(blob);
  return true;
}

const TRI_STATE_ACTIVITY_CHIPS = new Set(["hiking", "bike", "horse", "ohv", "ski", "dogs"]);

function _createChipFilterState() {
  return {
    include: new Set(),
    exclude: new Set(),
    mode: "all",
    diffTiers: new Set(), // subset of green/blue/black/double; empty = any tagged tier
    diffUnknown: true, // untagged trails stay visible unless explicitly turned off
  };
}

/* ---- Difficulty tiers -------------------------------------------------
   Source labels normalized to 4 tiers: green / blue / black / double.
   Federal NPS/USFS "Class 1-5" is development level, NOT difficulty, so
   it maps to "unknown" (label still displayed, neutral badge). */
const DIFFICULTY_TIERS = ["green", "blue", "black", "double"];

function difficultyTier(diff) {
  const d = String(diff || "").trim().toLowerCase();
  if (!d) return "unknown";
  if (/^(class|tc)\s*[1-5]\b/.test(d)) return "unknown"; // federal development class
  if (/primitive|minimally developed|moderately developed|fully developed/.test(d)) return "unknown";
  if (/double black|expert|freeride|extreme|very hard|difficult alpine|\bs[456]\b|s4\+/.test(d)) return "double";
  if (/blue[-\s]black|\bs2\b/.test(d)) return "blue"; // MTB S2 before generic "black"
  if (/black|hard|demanding|alpine|advanced|difficult|\bs3\b/.test(d)) return "black";
  if (/blue|intermediate|moderate|mountain|\bs1\b/.test(d)) return "blue";
  if (/green|easy|novice|beginner|\bs0\b|hiking/.test(d)) return "green";
  return "unknown";
}

/* Semantics: no tier selected = all tagged tiers pass; untagged pass iff
   diffUnknown is on. So tiers+Unknown = tiers plus untagged, tiers only =
   tagged matching, Unknown off + no tiers = tagged of any tier. */
function _matchesDifficulty(filterState, diff) {
  const tier = difficultyTier(diff);
  if (tier === "unknown") return filterState.diffUnknown !== false;
  const tiers = filterState.diffTiers;
  return !tiers || tiers.size === 0 || tiers.has(tier);
}

function _difficultyCounts(difficulties) {
  const counts = { green: 0, blue: 0, black: 0, double: 0, unknown: 0 };
  for (const diff of difficulties) counts[difficultyTier(diff)] += 1;
  return counts;
}

function _updateDifficultyCounts(containerSelector, difficulties) {
  const counts = _difficultyCounts(difficulties);
  document.querySelectorAll(`${containerSelector} [data-diff-count]`).forEach((el) => {
    el.textContent = `(${counts[el.dataset.diffCount] || 0})`;
  });
  return counts;
}

function _wireDifficultyChipBar(containerSelector, filterState, onChange) {
  const buttons = document.querySelectorAll(`${containerSelector} .filter-chip`);
  const syncVisuals = () => {
    buttons.forEach((b) => {
      const tier = b.dataset.diffTier;
      const on = tier === "unknown" ? filterState.diffUnknown !== false : filterState.diffTiers.has(tier);
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  };
  buttons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const tier = btn.dataset.diffTier;
      if (tier === "unknown") {
        filterState.diffUnknown = filterState.diffUnknown === false;
      } else if (filterState.diffTiers.has(tier)) {
        filterState.diffTiers.delete(tier);
      } else {
        filterState.diffTiers.add(tier);
      }
      syncVisuals();
      if (typeof filterState._syncVisuals === "function") filterState._syncVisuals();
      onChange();
      scheduleSaveUiState();
    });
  });
  filterState._syncDiffVisuals = syncVisuals;
  syncVisuals();
}

function _wireTriStateChipBar(containerSelector, filterState, onChange) {
  const buttons = document.querySelectorAll(`${containerSelector} .filter-chip`);
  const syncVisuals = () => {
    const anyFilter =
      filterState.include.size > 0 ||
      filterState.exclude.size > 0 ||
      filterState.mode !== "all" ||
      (filterState.diffTiers && filterState.diffTiers.size > 0) ||
      filterState.diffUnknown === false;
    buttons.forEach((b) => {
      const c = b.dataset.chip;
      b.classList.remove("active", "excluded");
      if (c === "all") {
        if (!anyFilter) b.classList.add("active");
      } else if (TRI_STATE_ACTIVITY_CHIPS.has(c)) {
        if (filterState.include.has(c)) b.classList.add("active");
        else if (filterState.exclude.has(c)) b.classList.add("excluded");
      } else if (filterState.mode === c) {
        b.classList.add("active");
      }
      b.setAttribute("aria-pressed", b.classList.contains("active") ? "true" : "false");
      if (b.classList.contains("excluded")) {
        b.setAttribute("aria-label", `${b.textContent.trim()} (excluded — click to clear)`);
      } else {
        b.removeAttribute("aria-label");
      }
    });
  };
  buttons.forEach((btn) => {
    const c = btn.dataset.chip;
    if (TRI_STATE_ACTIVITY_CHIPS.has(c)) {
      btn.title = "Click to include • Click again to exclude (hide) • Click a 3rd time to clear";
    }
    btn.addEventListener("click", () => {
      if (c === "all") {
        filterState.include.clear();
        filterState.exclude.clear();
        filterState.mode = "all";
        if (filterState.diffTiers) filterState.diffTiers.clear();
        filterState.diffUnknown = true;
        if (typeof filterState._syncDiffVisuals === "function") filterState._syncDiffVisuals();
      } else if (TRI_STATE_ACTIVITY_CHIPS.has(c)) {
        if (filterState.include.has(c)) {
          filterState.include.delete(c);
          filterState.exclude.add(c);
        } else if (filterState.exclude.has(c)) {
          filterState.exclude.delete(c);
        } else {
          filterState.include.add(c);
        }
      } else {
        filterState.mode = filterState.mode === c ? "all" : c;
      }
      syncVisuals();
      onChange();
      scheduleSaveUiState();
    });
  });
  filterState._syncVisuals = syncVisuals;
  syncVisuals();
}

function _trailHasActivity(kind, actsLower) {
  if (kind === "hiking") return actsLower.some((a) => a.includes("hik") || a.includes("ped"));
  if (kind === "bike") return actsLower.some((a) => a.includes("bike") || a.includes("mtb") || a.includes("cycl"));
  if (kind === "horse") return actsLower.some((a) => a.includes("horse") || a.includes("pack") || a.includes("saddle"));
  if (kind === "ohv") return actsLower.some((a) => /4wd|ohv|atv|motor|jeep/.test(a));
  if (kind === "ski") return actsLower.some((a) => /ski|snow|nordic/.test(a));
  if (kind === "dogs") return actsLower.some((a) => a.includes("dog") || a.includes("pet"));
  return false;
}

const libFilterState = _createChipFilterState();
const discoverFilterState = _createChipFilterState();
const exploreFilterState = _createChipFilterState();

function getFilteredLibraryTrails() {
  const mode = libFilterState.mode;
  return state.trails.filter((t) => {
    const mi = Number(t.distance_km || 0) * 0.621371;
    const rt = (t.route_type || "One-Way").toLowerCase();
    const isDev = String(t.source || "").startsWith("device");
    const blob = `${t.name || ""} ${t.source || ""} ${t.notes || ""}`.toLowerCase();
    const hasKind = (k) =>
      k === "hiking"
        ? !/4wd|4x4|jeep|ohv|atv|ski|snow/.test(blob) || /hik|walk|foot/.test(blob)
        : _matchesTrailTypeBlob(k, blob);

    for (const inc of libFilterState.include) {
      if (!hasKind(inc)) return false;
    }
    for (const exc of libFilterState.exclude) {
      if (hasKind(exc)) return false;
    }
    if (mode === "device" && !isDev) return false;
    if (mode === "loop" && rt !== "loop") return false;
    if (mode === "oneway" && rt !== "one-way") return false;
    if (mode === "short" && mi >= 5) return false;
    if (mode === "long" && mi < 5) return false;
    if (mode === "rated" && !(Number(t.user_rating || 0) > 0)) return false;
    if (!_matchesDifficulty(libFilterState, t.difficulty)) return false;
    return true;
  });
}

let _libListShowAll = false;
const LIB_LIST_CAP = 300;

let _libFocusKey = null;
function renderTrailList() {
  _updateDifficultyCounts("#library-diff-chips", (state.trails || []).map((t) => t.difficulty));
  _libFocusKey = _captureFocusKey(document.getElementById("trail-list"));
  const visibleAll = getFilteredLibraryTrails();
  const visible = _libListShowAll ? visibleAll : visibleAll.slice(0, LIB_LIST_CAP);
  const el = document.getElementById("trail-list");
  const initialLoading = !state.libraryLoaded && !state.libraryLoadError;
  _setAriaBusy(el, initialLoading || (state.libraryLoading && !state.trails.length));
  document.getElementById("lib-count").textContent = initialLoading
    ? "Loading trails…"
    : `${visibleAll.length} trail${visibleAll.length === 1 ? "" : "s"}`;

  if (!visible.length) {
    if (initialLoading) {
      el.innerHTML = _loadingShellHtml("Loading your trails…", "skeleton-row", 5);
    } else if (state.libraryLoadError && !state.trails.length) {
      el.innerHTML = `<div class="empty-state">Couldn't load your library: ${escapeHtml(state.libraryLoadError)}<br><button type="button" class="btn btn-sm" data-action="retry-library" style="margin-top:8px;">Retry</button></div>`;
    } else if (!state.libraryTotal) {
      el.innerHTML = `<div class="empty-state">No trails yet. Drop a <b>.gpx</b> file above or use <b>Trail Search</b> to find some!</div>`;
    } else {
      el.innerHTML = `<div class="empty-state">No trails match the current filter (${state.libraryTotal} in your library). Clear the search/chips to see them all.</div>`;
    }
    return;
  }

  el.innerHTML = visible
    .map((t) => {
      const rt = t.route_type || "One-Way";
      const rtCls = rt === "Loop" ? "loop" : rt === "Out & Back" ? "act" : "";
      const km = Number(t.distance_km || 0);
      const mi = km * 0.621371;
      const distLabel =
        rt === "One-Way"
          ? `${km.toFixed(1)} km / ${mi.toFixed(1)} mi 1-way (${(km * 2).toFixed(1)} km / ${(mi * 2).toFixed(1)} mi RT)`
          : `${km.toFixed(1)} km / ${mi.toFixed(1)} mi`;
      const elevLabel =
        t.elevation_gain_m > 0
          ? `↗ ${Math.round(t.elevation_gain_m)} m / ${Math.round(t.elevation_gain_m * 3.28084)} ft`
          : "↗ —";
      const isDevice = String(t.source || "").startsWith("device");
      const btnCls = isDevice ? "btn-purple" : "btn-primary";
      const fmt = preferredExportFmt();
      return `
      <div class="trail-item ${isDevice ? "device-trail" : ""} ${state.selectedTrailId === t.id ? "selected" : ""}" data-id="${t.id}" tabindex="0" role="button" aria-label="${escapeHtml(t.name)} — show on map" aria-pressed="${state.selectedTrailId === t.id}">
        <div class="trail-item-title">${escapeHtml(t.name)}</div>
        <div class="trail-item-meta">
          <span>${escapeHtml(t.country)} / ${escapeHtml(t.state)}</span>
          ${renderStarsHtml(t.id, t.user_rating)}
        </div>
        <div class="trail-item-stats">
          ${isDevice ? `<span class="mini-tag device">⌚ Device</span>` : ""}
          <span class="mini-tag ${rtCls}">${escapeHtml(rt)}</span>
          ${difficultyBadgeHtml(t.difficulty)}
          ${(tripsState.memberships[String(t.id)] || []).length ? `<span class="mini-tag trip-badge" title="In trip: ${escapeHtml((tripsState.memberships[String(t.id)] || []).join(", "))}">🧳 ${escapeHtml((tripsState.memberships[String(t.id)] || []).join(", "))}</span>` : ""}
          <span>${distLabel}</span>
          <span class="muted">${elevLabel}</span>
          ${t.gpx_date ? `<span class="muted" title="Original GPX date">📅 ${escapeHtml(t.gpx_date)}</span>` : ""}
        </div>
        <div class="trail-item-actions">
          <a class="btn btn-sm ${isDevice ? "btn-purple" : ""}" href="/api/trails/${Number(t.id)}/download?fmt=${encodeURIComponent(fmt)}" style="text-decoration:none;" data-action="stop">↓ ${fmt.toUpperCase()}</a>
          <button class="btn btn-sm ${btnCls}" type="button" data-action="open-send" data-id="${Number(t.id)}">Send</button>
          <button class="btn btn-sm" type="button" data-action="open-share" data-id="${Number(t.id)}" aria-haspopup="menu" aria-expanded="false" title="Share, copy, reveal, or download this trail file">Share…</button>
          <button class="btn btn-sm ${isDevice ? "btn-purple" : ""}" type="button" title="Edit GPX copy (2D/3D Topo & Satellite)" data-action="open-editor" data-id="${Number(t.id)}">✏ Edit</button>
          <a class="btn btn-sm btn-ghost" href="${drivingDirectionsUrl(t.start_lat, t.start_lon)}" target="_blank" rel="noopener" title="Driving directions to trailhead in Google Maps" style="text-decoration:none;" data-action="stop">${STEERING_WHEEL_SVG}</a>
          ${globeButtonHtml(t.name, t.state, t.activities)}
          <button class="btn btn-sm btn-ghost btn-danger-ghost" type="button" title="Delete trail from library" data-action="open-delete" data-id="${Number(t.id)}">🗑 Delete</button>
        </div>
      </div>
    `;
    })
    .join("");

  if (!_libListShowAll && visibleAll.length > visible.length) {
    el.innerHTML += `<div class="empty-state small">Showing ${visible.length} of ${visibleAll.length} trails. <button type="button" class="btn btn-sm" data-action="show-all-trails">Show all</button></div>`;
  }

  _restoreFocusKey(el, _libFocusKey);
}

// Delegated library-row events, registered once: click-to-zoom plus
// hover/focus profile prefetch. (Per-row listeners used to be attached
// to up to 300 rows on every render.)
{
  const listEl = document.getElementById("trail-list");
  if (listEl) {
    listEl.addEventListener("click", (event) => {
      const node = event.target.closest?.(".trail-item");
      if (!node || event.target.closest("button, a, input, select")) return;
      window.zoomToTrail(Number(node.dataset.id));
    });
    listEl.addEventListener("mouseover", (event) => {
      const node = event.target.closest?.(".trail-item");
      if (node) scheduleProfilePrefetch(Number(node.dataset.id));
    });
    listEl.addEventListener("focusin", (event) => {
      const node = event.target.closest?.(".trail-item");
      if (node) scheduleProfilePrefetch(Number(node.dataset.id));
    });
  }
}

function updateSelectedTrailStyle() {
  if (!state.map || !state.mapLoaded) return;
  if (!state.map.getLayer("trail-lines-layer") || !state.map.getLayer("trail-lines-casing")) return;
  const sid = state.selectedTrailId;

  if (sid == null) {
    // Overview mode (no trail selected): all trails normal visibility
    state.map.setLayoutProperty("trail-lines-casing", "line-sort-key", 0);
    state.map.setLayoutProperty("trail-lines-layer", "line-sort-key", 0);
    state.map.setPaintProperty("trail-lines-casing", "line-width", ["interpolate", ["linear"], ["zoom"], 6, 2.8, 13, 4.8]);
    state.map.setPaintProperty("trail-lines-casing", "line-opacity", 0.75);
    state.map.setPaintProperty("trail-lines-layer", "line-color", [
      "case",
      ["==", ["get", "device"], 1],
      "#a855f7",
      "#ff6b2b",
    ]);
    state.map.setPaintProperty("trail-lines-layer", "line-width", ["interpolate", ["linear"], ["zoom"], 6, 1.6, 13, 2.8]);
    state.map.setPaintProperty("trail-lines-layer", "line-opacity", 0.95);
    if (state.map.getLayer("trail-lines-labels")) {
      state.map.setPaintProperty("trail-lines-labels", "text-color", "#f8fafc");
    }
    return;
  }

  // A specific trail is selected: keep it crisp orange on top; show nearby trails in crisp cyan-blue
  const isSel = ["==", ["get", "id"], sid];
  const isDev = ["==", ["get", "device"], 1];
  state.map.setLayoutProperty("trail-lines-casing", "line-sort-key", ["case", isSel, 10, 0]);
  state.map.setLayoutProperty("trail-lines-layer", "line-sort-key", ["case", isSel, 10, 0]);
  state.map.setPaintProperty("trail-lines-casing", "line-width", [
    "interpolate", ["linear"], ["zoom"],
    6, ["case", isSel, 3.2, 2.4],
    13, ["case", isSel, 5.2, 3.8],
  ]);
  state.map.setPaintProperty("trail-lines-casing", "line-opacity", ["case", isSel, 0.85, 0.60]);
  state.map.setPaintProperty("trail-lines-layer", "line-color", [
    "case",
    isSel, ["case", isDev, "#f038a8", "#ff6b2b"],
    isDev, "#8b5cf6",
    "#38bdf8",
  ]);
  state.map.setPaintProperty("trail-lines-layer", "line-width", [
    "interpolate", ["linear"], ["zoom"],
    6, ["case", isSel, 2.0, 1.4],
    13, ["case", isSel, 3.2, 2.2],
  ]);
  state.map.setPaintProperty("trail-lines-layer", "line-opacity", ["case", isSel, 1.0, 0.78]);
  if (state.map.getLayer("trail-lines-labels")) {
    state.map.setPaintProperty("trail-lines-labels", "text-color", [
      "case",
      isSel, "#fef08a",
      "#bae6fd",
    ]);
  }
}

let selectedTrailCallout = null;

function clearSelectedTrailCallout() {
  if (selectedTrailCallout) {
    selectedTrailCallout.remove();
    selectedTrailCallout = null;
  }
}

function _pickNonOverlappingCalloutAnchor(trail) {
  const pts = state.trailCoordsById?.get(trail.id);
  if (!pts || !pts.length) {
    // Fallback to northernmost edge of bounding box with upward anchor
    const lon = trail.start_lon ?? ((trail.min_lon + trail.max_lon) / 2);
    const lat = trail.max_lat ?? trail.start_lat;
    return { lngLat: [lon, lat], anchor: "bottom" };
  }

  // Find extreme points of the actual route geometry
  let north = pts[0], east = pts[0], west = pts[0];
  for (const p of pts) {
    if (p[1] > north[1]) north = p;
    if (p[0] > east[0]) east = p;
    if (p[0] < west[0]) west = p;
  }

  // Placing the popup ABOVE the northernmost point (anchor: "bottom") is mathematically
  // guaranteed not to overlap any trail segment below it. If too close to the top toolbar,
  // place it to the right of the easternmost point (anchor: "left") or left of westernmost.
  const canvas = state.map.getCanvas();
  const cW = canvas ? canvas.clientWidth : 1000;
  const nPx = state.map.project([north[0], north[1]]);
  if (nPx.y >= 115 && nPx.x >= 120 && nPx.x <= cW - 120) {
    return { lngLat: [north[0], north[1]], anchor: "bottom" };
  }
  const ePx = state.map.project([east[0], east[1]]);
  if (ePx.x <= cW - 220) {
    return { lngLat: [east[0], east[1]], anchor: "left" };
  }
  return { lngLat: [west[0], west[1]], anchor: "right" };
}

function showSelectedTrailCallout(trail) {
  clearSelectedTrailCallout();
  if (!trail || !state.map || !state.mapLoaded) return;
  const placement = _pickNonOverlappingCalloutAnchor(trail);
  if (!placement || placement.lngLat[0] == null || placement.lngLat[1] == null) return;
  const distTxt = trail.distance_km ? fmtDist(trail.distance_km) : "";
  const elevTxt = trail.elevation_gain_m > 0 ? ` • ↗ ${fmtElev(trail.elevation_gain_m)}` : "";
  selectedTrailCallout = new maplibregl.Popup({
    closeButton: true,
    closeOnClick: false,
    className: "trail-name-callout",
    anchor: placement.anchor,
    offset: 14,
    maxWidth: "300px",
  })
    .setLngLat(placement.lngLat)
    .setHTML(
      `<div class="trail-name-callout-title">${escapeHtml(trail.name)}</div>` +
      (distTxt ? `<div class="trail-name-callout-sub">${escapeHtml(distTxt)}${escapeHtml(elevTxt)}</div>` : "")
    )
    .addTo(state.map);
}

window.zoomToTrail = (id) => {
  const t = state.trails.find((x) => x.id === id);
  if (!t || !state.map) return;
  state.selectedTrailId = id;
  renderTrailList();
  updateSelectedTrailStyle();
  clearSelectedTrailCallout();
  const bounds = [
    [t.min_lon, t.min_lat],
    [t.max_lon, t.max_lat],
  ];
  state.map.fitBounds(bounds, {
    padding: { top: 108, left: 82, right: 82, bottom: 205 },
    maxZoom: 15.8,
    pitch: state.isTerrain3D ? 58 : 0,
    duration: motionDuration(450),
  });
  showSelectedTrailCallout(t);
  openMainElevationDrawer(t);
};

function _onLibraryChipsChanged() {
  renderTrailList();
  _applyLibraryGeometry(getFilteredLibraryTrails());
}
_wireTriStateChipBar("#lib-chips", libFilterState, _onLibraryChipsChanged);
_wireDifficultyChipBar("#library-diff-chips", libFilterState, _onLibraryChipsChanged);

/* ==================== INTERACTIVE ELEVATION PROFILE CHART ==================== */
function setMapEndpoints(targetMap, loaded, sourceName, start, end) {
  if (!targetMap || !loaded || !targetMap.getSource(sourceName)) return;
  const feats = [];
  if (start && end && Math.hypot(start.lat - end.lat, start.lon - end.lon) < 0.0004) {
    feats.push({
      type: "Feature",
      geometry: { type: "Point", coordinates: [start.lon, start.lat] },
      properties: { kind: "S/E" },
    });
  } else {
    if (start) {
      feats.push({
        type: "Feature",
        geometry: { type: "Point", coordinates: [start.lon, start.lat] },
        properties: { kind: "S" },
      });
    }
    if (end) {
      feats.push({
        type: "Feature",
        geometry: { type: "Point", coordinates: [end.lon, end.lat] },
        properties: { kind: "E" },
      });
    }
  }
  targetMap.getSource(sourceName).setData({ type: "FeatureCollection", features: feats });
}

function setMapHoverDot(targetMap, loaded, sourceName, pt) {
  if (!targetMap || !loaded || !targetMap.getSource(sourceName)) return;
  const feats = pt
    ? [{ type: "Feature", geometry: { type: "Point", coordinates: [pt.lon, pt.lat] }, properties: {} }]
    : [];
  targetMap.getSource(sourceName).setData({ type: "FeatureCollection", features: feats });
}

let activeMainProfile = null;
let activeMainChartCtrl = null;
let activePreviewProfile = null;
let activePreviewChartCtrl = null;

function syncMapHoverToChart(lngLat, profData, chartCtrl, targetMap, loaded, dotSource) {
  if (!profData || !chartCtrl || !lngLat) return;
  const pts = (profData.profile || []).filter((p) => p.ele_m != null);
  if (!pts.length) return;
  let best = null;
  let bestDist2 = Infinity;
  for (const p of pts) {
    const dLat = p.lat - lngLat.lat;
    const dLon = p.lon - lngLat.lng;
    const d2 = dLat * dLat + dLon * dLon;
    if (d2 < bestDist2) {
      bestDist2 = d2;
      best = p;
    }
  }
  if (best) {
    chartCtrl.highlightPoint(best);
    setMapHoverDot(targetMap, loaded, dotSource, best);
  }
}

function renderElevationChart(containerEl, profData, onHoverPoint) {
  const pts = (profData.profile || []).filter((p) => p.ele_m != null);
  if (!profData.has_elevation || pts.length < 2) {
    containerEl.innerHTML = `<div class="muted small" style="padding:36px 0;text-align:center;">No elevation data available for this trail.</div>`;
    return null;
  }

  const W = Math.max(480, Math.round(containerEl.clientWidth || 720));
  const H = 114;
  const padL = 52;
  const padR = 14;
  const padT = 14;
  const padB = 22;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const maxD = Math.max(0.01, pts[pts.length - 1].d_km);
  const minE = profData.min_ele_m;
  const maxE = profData.max_ele_m;
  const spanE = Math.max(10, maxE - minE);

  const xOf = (d) => padL + (d / maxD) * plotW;
  const yOf = (e) => padT + plotH - ((e - minE) / spanE) * plotH;

  const lineCoords = pts.map((p) => `${xOf(p.d_km).toFixed(1)},${yOf(p.ele_m).toFixed(1)}`).join(" ");
  const areaCoords = `${padL},${padT + plotH} ${lineCoords} ${xOf(maxD).toFixed(1)},${padT + plotH}`;
  const gradId = `elevGrad_${Math.random().toString(36).slice(2, 7)}`;

  // Find peak point for summit marker
  let peakPt = pts[0];
  for (const p of pts) {
    if (p.ele_m > peakPt.ele_m) peakPt = p;
  }
  const peakX = xOf(peakPt.d_km);
  const peakY = yOf(peakPt.ele_m);
  const peakFt = Math.round(peakPt.ele_m * 3.28084);
  const peakAnchor = peakX > W - 95 ? "end" : peakX < padL + 75 ? "start" : "middle";
  const peakLabelX = peakAnchor === "end" ? peakX - 6 : peakAnchor === "start" ? peakX + 6 : peakX;

  // Y-axis ticks (5 evenly spaced elevation hash marks + horizontal gridlines)
  const ySteps = 4;
  let yAxisSvg = "";
  for (let i = 0; i <= ySteps; i++) {
    const frac = i / ySteps;
    const eleM = minE + spanE * frac;
    const eleFt = Math.round(eleM * 3.28084);
    const y = yOf(eleM);
    const isTop = i === ySteps;
    const isBot = i === 0;
    const txtColor = isTop ? "#fbbf24" : isBot ? "#38bdf8" : "#94a3b8";
    const fontWeight = isTop || isBot ? "700" : "500";
    yAxisSvg += `
      <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="${isBot ? "#3b4b5c" : "#22303d"}" stroke-width="1" ${isBot ? "" : 'stroke-dasharray="3,3"'}/>
      <line x1="${padL - 5}" y1="${y.toFixed(1)}" x2="${padL}" y2="${y.toFixed(1)}" stroke="${txtColor}" stroke-width="1.3"/>
      <text x="${padL - 8}" y="${(y + 3.5).toFixed(1)}" fill="${txtColor}" font-size="9.5" font-weight="${fontWeight}" text-anchor="end">${eleFt.toLocaleString()}ft</text>
    `;
  }

  // X-axis ticks: 0, whole-number mile hash marks (1 mi, 2 mi, 3 mi...), and total km/mi
  const totalMi = maxD * 0.621371;
  let xAxisSvg = "";

  // Start (0) & End (total km / mi)
  const endX = xOf(maxD);
  xAxisSvg += `
    <line x1="${padL}" y1="${padT + plotH}" x2="${padL}" y2="${padT + plotH + 5}" stroke="#56687a" stroke-width="1.3"/>
    <text x="${padL}" y="${H - 4}" fill="#94a3b8" font-size="10" font-weight="500" text-anchor="start">0</text>
    <line x1="${endX.toFixed(1)}" y1="${padT + plotH}" x2="${endX.toFixed(1)}" y2="${padT + plotH + 5}" stroke="#7dd3fc" stroke-width="1.4"/>
    <text x="${endX.toFixed(1)}" y="${H - 4}" fill="#7dd3fc" font-size="10" font-weight="700" text-anchor="end">${maxD.toFixed(1)} km / ${totalMi.toFixed(1)} mi</text>
  `;

  if (totalMi >= 1.0) {
    const maxHalfSteps = Math.floor(totalMi * 2);
    const labelStep = totalMi <= 12 ? 1 : totalMi <= 25 ? 2 : totalMi <= 60 ? 5 : 10;
    const showHalfLabels = totalMi <= 6.5;
    for (let h = 1; h <= maxHalfSteps; h++) {
      const mi = h * 0.5;
      const isWhole = h % 2 === 0;
      if (!isWhole && totalMi > 20) continue;
      const dKm = mi / 0.621371;
      if (dKm >= maxD) break;
      const x = xOf(dKm);
      const clearOfEdges = x > padL + 20 && x < endX - 78;
      if (isWhole) {
        const isLabeled = mi % labelStep === 0 && clearOfEdges;
        if (totalMi <= 30 || isLabeled) {
          xAxisSvg += `
            <line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${padT + plotH}" stroke="#1d2935" stroke-width="1" stroke-dasharray="2,3"/>
            <line x1="${x.toFixed(1)}" y1="${padT + plotH}" x2="${x.toFixed(1)}" y2="${padT + plotH + (isLabeled ? 5.5 : 3.5)}" stroke="${isLabeled ? "#38bdf8" : "#475569"}" stroke-width="1.4"/>
          `;
        }
        if (isLabeled) {
          xAxisSvg += `<text x="${x.toFixed(1)}" y="${H - 4}" fill="#cbd5e1" font-size="10" font-weight="600" text-anchor="middle">${mi} mi</text>`;
        }
      } else {
        // Half-mile minor tick mark (with subtle label on trails <= 6.5 mi)
        xAxisSvg += `
          <line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${padT + plotH}" stroke="#16202a" stroke-width="1" stroke-dasharray="1,4"/>
          <line x1="${x.toFixed(1)}" y1="${padT + plotH}" x2="${x.toFixed(1)}" y2="${padT + plotH + 3.5}" stroke="#64748b" stroke-width="1.1"/>
        `;
        if (showHalfLabels && clearOfEdges) {
          xAxisSvg += `<text x="${x.toFixed(1)}" y="${H - 4}" fill="#64748b" font-size="8.5" font-weight="500" text-anchor="middle">${mi.toFixed(1)}</text>`;
        }
      }
    }
  } else {
    // Very short trails (< 1 mi): show clean quarter-mile ticks
    for (let frac = 0.25; frac < 1.0; frac += 0.25) {
      const dKm = maxD * frac;
      const x = xOf(dKm);
      if (x > padL + 22 && x < endX - 78) {
        xAxisSvg += `
          <line x1="${x.toFixed(1)}" y1="${padT}" x2="${x.toFixed(1)}" y2="${padT + plotH}" stroke="#1d2935" stroke-width="1" stroke-dasharray="2,3"/>
          <line x1="${x.toFixed(1)}" y1="${padT + plotH}" x2="${x.toFixed(1)}" y2="${padT + plotH + 5}" stroke="#38bdf8" stroke-width="1.3"/>
          <text x="${x.toFixed(1)}" y="${H - 4}" fill="#cbd5e1" font-size="10" font-weight="500" text-anchor="middle">${(totalMi * frac).toFixed(2)} mi</text>
        `;
      }
    }
  }

  containerEl.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" style="display:block;touch-action:none;">
      <defs>
        <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#ff6b2b" stop-opacity="0.48"/>
          <stop offset="100%" stop-color="#ff6b2b" stop-opacity="0.04"/>
        </linearGradient>
      </defs>
      <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" stroke="#3b4b5c" stroke-width="1"/>
      ${yAxisSvg}
      ${xAxisSvg}
      <polygon points="${areaCoords}" fill="url(#${gradId})"/>
      <polyline points="${lineCoords}" fill="none" stroke="#ff6b2b" stroke-width="2.2" stroke-linejoin="round"/>
      <circle cx="${peakX.toFixed(1)}" cy="${peakY.toFixed(1)}" r="3.2" fill="#fbbf24" stroke="#0f1419" stroke-width="1.2"/>
      <text x="${peakLabelX.toFixed(1)}" y="${Math.max(10, peakY - 5).toFixed(1)}" fill="#fbbf24" font-size="9.5" font-weight="700" text-anchor="${peakAnchor}">▲ ${peakFt.toLocaleString()} ft</text>
      <line class="elev-crosshair" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#38bdf8" stroke-width="1.5" visibility="hidden"/>
      <circle class="elev-dot" cx="0" cy="0" r="4.5" fill="#38bdf8" stroke="#fff" stroke-width="1.5" visibility="hidden"/>
    </svg>
    <div class="elev-tooltip hidden"></div>
  `;

  const svg = containerEl.querySelector("svg");
  const crosshair = svg.querySelector(".elev-crosshair");
  const dot = svg.querySelector(".elev-dot");
  const tip = containerEl.querySelector(".elev-tooltip");

  function highlightPoint(best) {
    if (!best || best.ele_m == null) return;
    const cx = xOf(best.d_km);
    const cy = yOf(best.ele_m);
    crosshair.setAttribute("x1", cx);
    crosshair.setAttribute("x2", cx);
    crosshair.setAttribute("visibility", "visible");
    dot.setAttribute("cx", cx);
    dot.setAttribute("cy", cy);
    dot.setAttribute("visibility", "visible");

    const mi = (best.d_km * 0.621371).toFixed(2);
    const ft = Math.round(best.ele_m * 3.28084);
    const g = Number(best.grade_pct || 0);
    const gSign = g > 0 ? "+" : "";
    const gColor = g >= 10 ? "#f87171" : g > 3 ? "#fbbf24" : g < -3 ? "#38bdf8" : "#4ade80";
    tip.innerHTML = `<span style="color:#7dd3fc;font-weight:600;">${best.d_km.toFixed(2)} km / ${mi} mi</span> • <span style="color:#fbbf24;font-weight:600;">${Math.round(best.ele_m)} m / ${ft.toLocaleString()} ft</span> • <span style="color:${gColor};font-weight:700;">Grade ${gSign}${g}%</span>`;
    tip.classList.remove("hidden");

    const rect = svg.getBoundingClientRect();
    const pxX = (cx / W) * rect.width;
    const tipX = Math.min(rect.width - tip.offsetWidth - 8, Math.max(8, pxX + 10));
    tip.style.left = `${tipX}px`;
  }

  function clear() {
    crosshair.setAttribute("visibility", "hidden");
    dot.setAttribute("visibility", "hidden");
    tip.classList.add("hidden");
  }

  function scrubAtClientX(clientX) {
    const rect = svg.getBoundingClientRect();
    const relX = ((clientX - rect.left) / rect.width) * W;
    const frac = Math.max(0, Math.min(1, (relX - padL) / plotW));
    const targetD = frac * maxD;

    let best = pts[0];
    let bestDiff = Infinity;
    for (const p of pts) {
      const diff = Math.abs(p.d_km - targetD);
      if (diff < bestDiff) {
        bestDiff = diff;
        best = p;
      }
    }

    highlightPoint(best);
    if (onHoverPoint) onHoverPoint(best);
  }

  svg.addEventListener("mousemove", (ev) => scrubAtClientX(ev.clientX));
  svg.addEventListener(
    "touchstart",
    (ev) => {
      if (ev.touches && ev.touches.length === 1) {
        ev.preventDefault();
        scrubAtClientX(ev.touches[0].clientX);
      }
    },
    { passive: false }
  );
  svg.addEventListener(
    "touchmove",
    (ev) => {
      if (ev.touches && ev.touches.length === 1) {
        ev.preventDefault();
        scrubAtClientX(ev.touches[0].clientX);
      }
    },
    { passive: false }
  );

  const endScrub = () => {
    clear();
    if (onHoverPoint) onHoverPoint(null);
  };
  svg.addEventListener("mouseleave", endScrub);
  svg.addEventListener("touchend", endScrub);
  svg.addEventListener("touchcancel", endScrub);

  return { highlightPoint, clear };
}

const autoEnrichAttemptedIds = new Set();

/* Drawer profile cache + intent prefetch: hovering/focusing a library
   row for a beat fetches its elevation profile (server caches the
   extraction too), so the drawer opens instantly instead of showing
   "Loading..." on every open. 5-minute TTL bounds staleness from
   edits/enrichment done elsewhere; settings save clears it (pace
   estimates are part of the payload). */
const _trailProfileCache = new Map(); // id -> {prof, ts}
const _trailProfileInFlight = new Map(); // id -> Promise
const _PROFILE_CACHE_TTL_MS = 5 * 60 * 1000;

function _peekTrailProfile(id) {
  const hit = _trailProfileCache.get(id);
  if (!hit) return null;
  if (Date.now() - hit.ts > _PROFILE_CACHE_TTL_MS) {
    _trailProfileCache.delete(id);
    return null;
  }
  return hit.prof;
}

function _storeTrailProfile(id, prof) {
  _trailProfileCache.set(id, { prof, ts: Date.now() });
  if (_trailProfileCache.size > 100) {
    _trailProfileCache.delete(_trailProfileCache.keys().next().value);
  }
}

function fetchTrailProfile(id) {
  const cached = _peekTrailProfile(id);
  if (cached) return Promise.resolve(cached);
  let pending = _trailProfileInFlight.get(id);
  if (!pending) {
    pending = api(`/api/trails/${id}/profile`)
      .then((prof) => {
        _storeTrailProfile(id, prof);
        return prof;
      })
      .finally(() => _trailProfileInFlight.delete(id));
    _trailProfileInFlight.set(id, pending);
  }
  return pending;
}

let _profilePrefetchTimer = null;
function scheduleProfilePrefetch(id) {
  if (!id || _peekTrailProfile(id) || _trailProfileInFlight.has(id)) return;
  clearTimeout(_profilePrefetchTimer);
  // Debounced intent: only fetch if the pointer/focus settles here.
  _profilePrefetchTimer = setTimeout(() => {
    fetchTrailProfile(id).catch(() => {});
  }, 150);
}

function _renderMainElevationContent(trail, prof) {
  document.getElementById("elev-trail-name").innerHTML = _elevTitleHtml(
    trail.name,
    _routeTypeLabel(_segmentsFromProfile(prof)) || _normalizeRouteType(trail.route_type),
    difficultyBadgeHtml(trail.difficulty));
  const parts = [];
  if (prof.est_hike_min) {
    const recHtml =
      prof.recorded_min && prof.recorded_min > 0
        ? ` <span class="muted" style="font-weight:400;">(recorded time: ${escapeHtml(fmtRawDuration(prof.recorded_min))})</span>`
        : "";
    parts.push(
      `${_estSpanHtml(prof)}${recHtml}`
    );
  }
  const gainHtml =
    trail.elevation_gain_m > 0
      ? `<span style="color:#fb923c;font-weight:600;">↗ ${escapeHtml(fmtElev(trail.elevation_gain_m))} gain</span>`
      : "";
  if (prof.min_ele_m != null && prof.max_ele_m != null) {
    parts.push(
      `Elev: <span style="color:#38bdf8;font-weight:600;">${escapeHtml(fmtElev(prof.min_ele_m))}</span> → <span style="color:#fbbf24;font-weight:600;">${escapeHtml(fmtElev(prof.max_ele_m))}</span>${gainHtml ? ` (${gainHtml})` : ""}`
    );
  } else if (gainHtml) {
    parts.push(gainHtml);
  }
  if (prof.avg_grade_pct != null) {
    const maxG = Number(prof.max_grade_pct || 0);
    const maxColor = maxG >= 15 ? "#f87171" : maxG >= 8 ? "#fbbf24" : "#4ade80";
    parts.push(
      `Grade: <span style="color:#cbd5e1;font-weight:600;">${prof.avg_grade_pct}% avg</span> / <span style="color:${maxColor};font-weight:700;">${prof.max_grade_pct}% max</span>`
    );
  }
  document.getElementById("elev-stats").innerHTML = parts.join(` <span class="muted">•</span> `);
  setMapEndpoints(state.map, state.mapLoaded, "selected-endpoints", prof.start, prof.end);
  activeMainProfile = prof;
  activeMainChartCtrl = renderElevationChart(document.getElementById("elev-chart-container"), prof, (pt) => {
    setMapHoverDot(state.map, state.mapLoaded, "elev-hover-dot", pt);
  });
}

async function openMainElevationDrawer(trail) {
  const drawer = document.getElementById("elev-drawer");
  document.getElementById("elev-trail-name").innerHTML = _elevTitleHtml(
    trail.name, _normalizeRouteType(trail.route_type), difficultyBadgeHtml(trail.difficulty));
  setGlobeLink(document.getElementById("elev-globe"), trail.name, trail.state, trail.activities);
  const cachedProf = _peekTrailProfile(trail.id);
  if (!cachedProf) {
    document.getElementById("elev-stats").textContent = "Loading elevation profile...";
    document.getElementById("elev-chart-container").innerHTML = "";
  }
  drawer.classList.remove("hidden");
  syncTerrainHelpPosition();

  try {
    const prof = cachedProf || (await fetchTrailProfile(trail.id));
    if (state.selectedTrailId !== trail.id) return;

    const elevPts = (prof.profile || []).filter((p) => p.ele_m != null);
    if ((!prof.has_elevation || elevPts.length < 2) && !autoEnrichAttemptedIds.has(trail.id)) {
      autoEnrichAttemptedIds.add(trail.id);
      setMapEndpoints(state.map, state.mapLoaded, "selected-endpoints", prof.start, prof.end);
      document.getElementById("elev-stats").innerHTML = `<span class="muted">⏳ Searching online for elevation data...</span>`;
      document.getElementById("elev-chart-container").innerHTML =
        `<div class="muted small" style="padding:36px 0;text-align:center;">This trail doesn't have elevation info — searching online to find it...</div>`;
      bgTaskStart("auto-elev", `Fetching elevation for "${trail.name}"...`);
      try {
        const res = await api(`/api/trails/${trail.id}/enrich-elevation`, { method: "POST" });
        if (res.elevation_gain_m != null) trail.elevation_gain_m = res.elevation_gain_m;
        if (res.elevation_loss_m != null) trail.elevation_loss_m = res.elevation_loss_m;
        if (res.route_type) trail.route_type = res.route_type;
        const stored = state.trails.find((x) => x.id === trail.id);
        if (stored) {
          stored.elevation_gain_m = trail.elevation_gain_m;
          stored.elevation_loss_m = trail.elevation_loss_m;
          stored.route_type = trail.route_type;
          renderTrailList();
        }
        if (state.selectedTrailId !== trail.id) return;
        const freshProf = res.profile || prof;
        if (res.profile) _storeTrailProfile(trail.id, res.profile);
        const freshPts = (freshProf.profile || []).filter((p) => p.ele_m != null);
        if (freshProf.has_elevation && freshPts.length >= 2) {
          _renderMainElevationContent(trail, freshProf);
        } else {
          document.getElementById("elev-stats").textContent = "";
          document.getElementById("elev-chart-container").innerHTML =
            `<div class="muted small" style="padding:36px 0;text-align:center;">No elevation data was found online for this trail.</div>`;
        }
      } catch {
        if (state.selectedTrailId !== trail.id) return;
        document.getElementById("elev-stats").textContent = "";
        document.getElementById("elev-chart-container").innerHTML =
          `<div class="muted small" style="padding:36px 0;text-align:center;">Could not fetch elevation data online right now.</div>`;
      } finally {
        bgTaskEnd("auto-elev");
      }
      return;
    }

    _renderMainElevationContent(trail, prof);
  } catch (err) {
    document.getElementById("elev-stats").textContent = `Could not load profile: ${err.message}`;
  }
}

document.getElementById("btn-close-elev").addEventListener("click", () => {
  document.getElementById("elev-drawer").classList.add("hidden");
  syncTerrainHelpPosition();
  activeMainProfile = null;
  activeMainChartCtrl = null;
  setMapEndpoints(state.map, state.mapLoaded, "selected-endpoints", null, null);
  setMapHoverDot(state.map, state.mapLoaded, "elev-hover-dot", null);
});

window.revealTrail = async (id) => {
  try {
    await api(`/api/trails/${id}/reveal`, { method: "POST" });
  } catch (err) {
    toast(err.message, "err");
  }
};

const _btnOpenLibraryFolder = document.getElementById("btn-open-library-folder");
if (_btnOpenLibraryFolder) {
  _btnOpenLibraryFolder.addEventListener("click", async () => {
    try {
      await api("/api/library/reveal", { method: "POST" });
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

window.deleteTrail = (id) => {
  // Same modal as the library Delete button: names the trail, offers
  // keep-file, and cleans selection/drawer/callout on confirm.
  document.querySelectorAll(".maplibregl-popup-close-button")
    .forEach((b) => b.click());
  window.openDeleteTrailModal(id);
};

const _ratingSeqByTrail = new Map();
function _paintStars(id, rating) {
  const r = Number(rating || 0);
  document.querySelectorAll(`.star-btn[data-action="rate-trail"][data-id="${Number(id)}"]`)
    .forEach((btn, i) => {
      const n = i + 1;
      btn.classList.toggle("lit", n <= r);
      btn.dataset.rating = n === r ? 0 : n;
      btn.setAttribute("aria-pressed", String(n <= r));
      btn.setAttribute("aria-label",
        `Rate ${n} star${n === 1 ? "" : "s"}${n === r ? " (click to clear rating)" : ""}`);
      const bar = btn.closest(".star-bar");
      if (bar) bar.setAttribute("aria-label",
        `Your rating${r ? `, ${r} of 5 stars` : ", not rated"}`);
    });
}

window.rateTrail = async (id, rating) => {
  const t = state.trails.find((x) => x.id === id);
  const prev = t ? t.user_rating : null;
  const seq = (_ratingSeqByTrail.get(id) || 0) + 1;
  _ratingSeqByTrail.set(id, seq);
  if (t) t.user_rating = rating || null;
  _paintStars(id, rating);
  if (libFilterState.mode === "rated") renderTrailList();
  try {
    await api(`/api/trails/${id}/meta`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user_rating: rating }),
    });
  } catch (err) {
    if (_ratingSeqByTrail.get(id) !== seq) return; // newer click owns it
    if (t) t.user_rating = prev;
    _paintStars(id, prev);
    if (libFilterState.mode === "rated") renderTrailList();
    toast(`Rating not saved: ${err.message}`, "err");
  }
};

document.getElementById("btn-fit-all").addEventListener("click", () => {
  if (!state.trails.length || !state.map) return;
  state.selectedTrailId = null;
  renderTrailList();
  updateSelectedTrailStyle();
  clearSelectedTrailCallout();
  let minLon = 180, maxLon = -180, minLat = 90, maxLat = -90;
  for (const t of state.trails) {
    minLon = Math.min(minLon, t.min_lon);
    maxLon = Math.max(maxLon, t.max_lon);
    minLat = Math.min(minLat, t.min_lat);
    maxLat = Math.max(maxLat, t.max_lat);
  }
  state.map.fitBounds([[minLon, minLat], [maxLon, maxLat]], { padding: 60, maxZoom: 13 });
});

let searchTimer = null;
document.getElementById("lib-search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => refreshLibrary({ coalesce: true }), 220);
});
document.getElementById("filter-country").addEventListener("change", () => {
  document.getElementById("filter-state").value = "";
  refreshLibrary({ coalesce: true });
});
document.getElementById("filter-state").addEventListener("change", () => refreshLibrary({ coalesce: true }));

/* ==================== DRAG & DROP GPX UPLOAD ==================== */
const dropzone = document.getElementById("dropzone");
const fileInput = document.getElementById("file-input");

document.getElementById("browse-btn").addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", (e) => {
  if (e.target.files?.length) uploadFiles(e.target.files);
  fileInput.value = "";
});

dropzone.addEventListener("dragover", (e) => {
  e.preventDefault();
  dropzone.classList.add("dragover");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  if (e.dataTransfer.files?.length) uploadFiles(e.dataTransfer.files);
});

async function uploadFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  let cancelled = false;
  const ctrl = new AbortController();
  bgTaskStart("file-import", `Importing files 1/${files.length}...`, () => {
    cancelled = true;
    ctrl.abort();
    toast("Stopped file import");
  });

  let imported = 0, dups = 0, errs = 0;
  try {
    for (let i = 0; i < files.length; i++) {
      if (cancelled) break;
      const f = files[i];
      bgTaskUpdate("file-import", `Importing ${i + 1}/${files.length}: ${f.name}`);
      const form = new FormData();
      form.append("files", f);
      const res = await api("/api/import", { method: "POST", body: form, signal: ctrl.signal });
      for (const r of res.results || []) {
        if (r.status === "imported") { imported++; refreshLibraryProgressive(); }
        else if (String(r.status).startsWith("duplicate")) dups++;
        else errs++;
      }
    }
    if (imported > 0) refreshLibrary();
    if (!cancelled) {
      toast(`Import complete: ${imported} imported, ${dups} duplicate(s), ${errs} error(s)`, errs ? "warn" : "ok");
    }
  } catch (err) {
    if (err?.name !== "AbortError") {
      toast(`Upload failed: ${err.message}`, "err");
    }
  } finally {
    bgTaskEnd("file-import");
  }
}

document.getElementById("btn-import-url").addEventListener("click", async () => {
  const input = document.getElementById("import-url-input");
  const url = input.value.trim();
  if (!url) return;
  const btn = document.getElementById("btn-import-url");
  const ctrl = new AbortController();
  btn.disabled = true;
  btn.textContent = "...";
  bgTaskStart("url-import", "Importing trail from URL...", () => {
    ctrl.abort();
    toast("Stopped URL import");
  });
  try {
    const res = await api("/api/import-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
      signal: ctrl.signal,
    });
    toast(res.message, res.status === "imported" ? "ok" : "warn");
    if (res.status === "imported") {
      input.value = "";
      refreshLibrary();
    }
  } catch (err) {
    if (err?.name !== "AbortError") {
      toast(`URL import failed: ${err.message}`, "err");
    }
  } finally {
    bgTaskEnd("url-import");
    btn.disabled = false;
    btn.textContent = "Import";
  }
});

/* ==================== DISCOVER / PRE-FETCHER ==================== */
function itemKey(item) {
  return `${item.source}::${item.source_id}`;
}

async function loadSources() {
  const res = await api("/api/sources");
  state.sources = res.sources;
  const sel = document.getElementById("discover-source");
  sel.innerHTML =
    `<option value="all" selected>Search All Sources (Recommended)</option>` +
    state.sources
      .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.label)}</option>`)
      .join("");
  updateSourceDescription();
}

function updateSourceDescription() {
  const id = document.getElementById("discover-source").value;
  if (id === "all") {
    document.getElementById("source-description").textContent =
      "Searches OpenStreetMap Park Trails, USGS National Digital Trails, U.S. Forest Service, National Park Service, BLM Public Lands, RideWithGPS, and Waymarked Trails simultaneously (plus Web Search API if configured in Settings).";
    return;
  }
  const src = state.sources.find((s) => s.id === id);
  document.getElementById("source-description").textContent = src ? src.description : "";
}

document.getElementById("discover-source").addEventListener("change", updateSourceDescription);

function getVisiblePrefetchResults() {
  const q = document.getElementById("results-filter").value.trim().toLowerCase();
  const hideDownloaded = document.getElementById("filter-hide-downloaded").checked;
  const mode = discoverFilterState.mode;
  const filtered = state.prefetchResults.filter((item) => {
    if (state.activeSourceChip !== "all" && item.source !== state.activeSourceChip) return false;
    if (hideDownloaded && item.already_downloaded) return false;

    const mi = item.distance_km != null ? Number(item.distance_km) * 0.621371 : null;
    const acts = (item.activities || []).map((a) => a.toLowerCase());
    const typeBlob = `${acts.join(" ")} ${item.source || ""} ${item.category || ""} ${item.name || ""}`.toLowerCase();
    const hasKind = (k) =>
      k === "hiking" ? (_matchesTrailTypeBlob("hiking", typeBlob) || acts.length === 0) : _matchesTrailTypeBlob(k, typeBlob);

    for (const inc of discoverFilterState.include) {
      if (!hasKind(inc)) return false;
    }
    for (const exc of discoverFilterState.exclude) {
      if (hasKind(exc)) return false;
    }
    if (mode === "loop" && (item.route_type || "").toLowerCase() !== "loop") return false;
    if (mode === "short" && (mi == null || mi >= 5)) return false;
    if (mode === "medium" && (mi == null || mi < 5 || mi > 10)) return false;
    if (mode === "long" && (mi == null || mi <= 10)) return false;
    if (!_matchesDifficulty(discoverFilterState, item.difficulty)) return false;

    if (!q) return true;
    const hay = [
      item.name,
      item.source_label,
      item.region,
      item.country,
      item.state,
      item.category,
      item.difficulty,
      item.route_type,
      item.surface,
      item.description,
      ...(item.activities || []),
      item.source_id,
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(q);
  });

  const col = state.sortCol;
  const dir = state.sortAsc ? 1 : -1;
  filtered.sort((a, b) => {
    if (col === "distance_km" || col === "elevation_gain_m") {
      const av = a[col] != null ? Number(a[col]) : -1;
      const bv = b[col] != null ? Number(b[col]) : -1;
      return (av - bv) * dir;
    }
    if (col === "location") {
      const la = `${a.state || ""} ${a.country || ""} ${a.region || ""}`.toLowerCase();
      const lb = `${b.state || ""} ${b.country || ""} ${b.region || ""}`.toLowerCase();
      return la.localeCompare(lb) * dir;
    }
    if (col === "tags") {
      const ta = `${a.route_type || ""} ${a.difficulty || ""} ${a.surface || ""} ${a.category || ""}`.toLowerCase();
      const tb = `${b.route_type || ""} ${b.difficulty || ""} ${b.surface || ""} ${b.category || ""}`.toLowerCase();
      return ta.localeCompare(tb) * dir;
    }
    return String(a.name || "").localeCompare(String(b.name || "")) * dir;
  });
  return filtered;
}

function renderResultRowHtml(item) {
  const key = itemKey(item);
  const checked = state.selectedIds.has(key);
  const statusHtml = item.already_downloaded
    ? `<span class="status-tag tag-saved">In Library</span>`
    : `<span class="status-tag tag-new">Available</span>`;

  const locPrimary = [item.state, item.country].filter(Boolean).join(", ");
  const locHtml = locPrimary
    ? `<div><b>${escapeHtml(locPrimary)}</b></div><div class="trail-desc">${escapeHtml(item.region || "")}</div>`
    : `<span class="muted">${escapeHtml(item.region || "—")}</span>`;

  const tags = [];
  if (item.route_type === "Loop") tags.push(`<span class="mini-tag loop">Loop</span>`);
  if (item.difficulty) tags.push(`<span class="mini-tag diff">${escapeHtml(item.difficulty)}</span>`);
  if (item.surface) tags.push(`<span class="mini-tag">${escapeHtml(item.surface)}</span>`);
  if (item.category) tags.push(`<span class="mini-tag">${escapeHtml(item.category)}</span>`);
  for (const act of item.activities || []) {
    tags.push(`<span class="mini-tag act">${escapeHtml(act)}</span>`);
  }

  return `
    <tr data-key="${escapeHtml(key)}" class="${checked ? "selected-row" : ""}" aria-selected="${checked}">
      <td class="col-check">
        <input type="checkbox" class="result-row-check" ${checked ? "checked" : ""} aria-label="Select ${escapeHtml(item.name)} for download" />
      </td>
      <td>
        <div class="status-cell-wrap">
          <button
            type="button"
            class="btn btn-sm icon-btn"
            title="Preview this route on Topo/Satellite map"
            data-action="preview-search" data-key="${escapeHtml(key)}"
          >🗺 Map</button>
          <button
            type="button"
            class="btn btn-sm icon-btn"
            title="Jump to this area in Explore to discover surrounding trails"
            data-action="explore-search" data-key="${escapeHtml(key)}"
          >🧭 Explore</button>
          ${
            item.lat != null && item.lon != null
              ? `<a class="btn btn-sm btn-ghost icon-btn" href="${drivingDirectionsUrl(item.lat, item.lon)}" target="_blank" rel="noopener" title="Driving directions to trailhead in Google Maps" style="text-decoration:none;" data-action="stop">${STEERING_WHEEL_SVG}</a>`
              : ""
          }
          ${globeButtonHtml(item.name, item.state || item.region, item.activities)}
          <button
            type="button"
            class="btn btn-sm btn-primary icon-btn"
            title="Download this GPX trail to your library"
            data-action="download-single" data-key="${escapeHtml(key)}"
          >${DOWNLOAD_SVG}</button>
          ${statusHtml}
        </div>
      </td>
      <td>
        <div>
          ${activityIconsHtml(item.activities || item.tags || [], `${item.source || ""} ${item.name || ""}`)} <b>${escapeHtml(item.name)}</b>
          ${
            item.url
              ? ` <a href="${escapeHtml(safeUrl(item.url))}" target="_blank" rel="noopener" class="muted small" title="View on source site" data-action="stop">↗</a>`
              : ""
          }
        </div>
        ${item.description ? `<div class="trail-desc">${escapeHtml(item.description)}</div>` : ""}
      </td>
      <td>${locHtml}</td>
      <td><div class="tag-row">${tags.join("") || '<span class="muted">—</span>'}</div></td>
      <td class="num">${fmtDist(item.distance_km)}</td>
      <td class="num">${fmtElev(item.elevation_gain_m)}</td>
    </tr>
  `;
}

function renderSourceChips() {
  const banner = document.getElementById("results-banner");
  if (!state.sourceSummary.length) {
    banner.classList.add("hidden");
    return;
  }
  const total = state.prefetchResults.length;
  const chips = [
    `<button type="button" class="source-chip ${state.activeSourceChip === "all" ? "active" : ""}" data-chip="all">All (${total})</button>`,
    ...state.sourceSummary.map((s) => {
      const active = state.activeSourceChip === s.source ? "active" : "";
      const empty = s.count === 0 ? "empty" : "";
      const title = s.error ? `Error: ${s.error}` : `${s.label}: ${s.count} trail(s)`;
      return `<button type="button" class="source-chip ${active} ${empty}" data-chip="${escapeHtml(s.source)}" title="${escapeHtml(title)}" aria-label="${escapeHtml(title)}">${s.error ? "⚠ " : ""}${escapeHtml(s.label.split(" — ")[0])} (${s.count})</button>`;
    }),
  ];
  banner.innerHTML = chips.join("");
  banner.classList.remove("hidden");

  banner.querySelectorAll(".source-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeSourceChip = btn.dataset.chip;
      renderPrefetchResults();
    });
  });
}

function renderWebLinksPanel() {
  const panel = document.getElementById("web-links-panel");
  const wr = state.webResults;
  if (!wr || !wr.configured) {
    panel.classList.add("hidden");
    return;
  }
  const items = wr.results || [];
  const label = wr.error
    ? `Web Trail Links (${wr.provider}) — Error: ${wr.error}`
    : `Web Trail Links via ${wr.provider} (${items.length})`;
  const chev = state.webLinksOpen ? "▾" : "▸";

  panel.classList.remove("hidden");
  panel.innerHTML = `
    <button type="button" class="web-links-header" id="web-links-toggle" aria-expanded="${state.webLinksOpen}" style="width:100%;background:none;border:none;color:inherit;font:inherit;text-align:left;cursor:pointer;">
      <span><span class="group-chevron">${chev}</span>${escapeHtml(label)}</span>
      <span class="muted small">Direct links — Auto-Import files any .gpx you export</span>
    </button>
    ${
      state.webLinksOpen && items.length
        ? `<div class="web-links-list">
            ${items
              .map(
                (it) => `
              <div class="web-link-row">
                <div>
                  <a href="${escapeHtml(safeUrl(it.url))}" target="_blank" rel="noopener">${escapeHtml(it.title)} ↗</a>
                  <span class="mini-tag" style="margin-left:6px;">${escapeHtml(it.domain)}</span>
                  ${it.snippet ? `<div class="trail-desc">${escapeHtml(it.snippet)}</div>` : ""}
                </div>
                ${
                  it.direct_importable
                    ? `<button type="button" class="btn btn-sm btn-primary" data-action="import-web-url" data-url="${escapeHtml(it.url)}">${DOWNLOAD_SVG} Import</button>`
                    : ""
                }
              </div>
            `
              )
              .join("")}
          </div>`
        : ""
    }
  `;

  document.getElementById("web-links-toggle").addEventListener("click", () => {
    state.webLinksOpen = !state.webLinksOpen;
    renderWebLinksPanel();
  });
}

window.importDirectWebUrl = async (url) => {
  if (safeUrl(url) === "#") {
    toast("That link is not a valid http(s) URL.", "err");
    return;
  }
  try {
    const res = await api("/api/import-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    toast(res.message, res.status === "imported" ? "ok" : "warn");
    if (res.status === "imported") refreshLibrary();
  } catch (err) {
    toast(`Import failed: ${err.message}`, "err");
  }
};

function updateSortIndicators() {
  document.querySelectorAll(".results-table th.sortable").forEach((th) => {
    const ind = th.querySelector(".sort-ind");
    if (th.dataset.sort === state.sortCol) {
      th.classList.add("sorted");
      th.setAttribute("aria-sort", state.sortAsc ? "ascending" : "descending");
      if (ind) ind.textContent = state.sortAsc ? "▲" : "▼";
    } else {
      th.classList.remove("sorted");
      th.setAttribute("aria-sort", "none");
      if (ind) ind.textContent = "";
    }
  });
}

function renderPrefetchResults({ fitMap = false } = {}) {
  _updateDifficultyCounts("#discover-diff-chips", state.prefetchResults.map((i) => i.difficulty));
  const _focusKey = _captureFocusKey(document.getElementById("results-tbody"));
  updateSortIndicators();
  renderSourceChips();
  renderWebLinksPanel();
  scheduleSaveUiState();
  const visible = getVisiblePrefetchResults();
  const tbody = document.getElementById("results-tbody");
  const total = state.prefetchResults.length;

  document.getElementById("results-counter").textContent =
    total ? `Showing ${visible.length} of ${total} • ${state.selectedIds.size} selected` : "No results";

  document.getElementById("results-filter").disabled = total === 0;
  document.getElementById("btn-select-all").disabled = visible.length === 0;
  document.getElementById("btn-unselect-all").disabled = state.selectedIds.size === 0;

  const dlBtn = document.getElementById("btn-download-selected");
  dlBtn.disabled = state.selectedIds.size === 0;
  dlBtn.textContent = `Download Selected (${state.selectedIds.size})`;

  if (!visible.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">${
      total ? "No pre-fetched trails match your current filter." : "No trails found for that search."
    }</td></tr>`;
    syncDiscoverMap(visible, null, fitMap);
    _restoreFocusKey(tbody, _focusKey);
    return;
  }

  const groupBy = document.getElementById("results-group-by").value;
  if (groupBy === "none") {
    _discoverGroupArrays = [];
    tbody.innerHTML = visible.map(renderResultRowHtml).join("");
  } else {
    const groups = new Map();
    for (const item of visible) {
      let gLabel;
      if (groupBy === "source") {
        gLabel = item.source_label || item.source;
      } else {
        const loc = [item.state, item.country].filter(Boolean).join(", ");
        gLabel = loc || item.region || "Unknown Location";
      }
      if (!groups.has(gLabel)) groups.set(gLabel, []);
      groups.get(gLabel).push(item);
    }

    const sortedEntries = [...groups.entries()].sort((a, b) => {
      if (a[0] === "Unknown Location") return 1;
      if (b[0] === "Unknown Location") return -1;
      return a[0].localeCompare(b[0]);
    });

    const htmlParts = [];
    let gIdx = 0;
    for (const [gLabel, items] of sortedEntries) {
      const keys = items.map(itemKey);
      const allSelected = keys.every((k) => state.selectedIds.has(k));
      const isOpen = state.expandedGroups.has(gLabel);
      htmlParts.push(`
        <tr class="group-header-row" data-glabel="${escapeHtml(gLabel)}" tabindex="0" role="button" aria-expanded="${isOpen}" aria-label="${escapeHtml(gLabel)} group, ${items.length} trails">
          <td colspan="7">
            <div class="group-header-inner">
              <span><span class="group-chevron">${isOpen ? "▾" : "▸"}</span>${escapeHtml(gLabel)} (${items.length})</span>
              <button type="button" class="btn btn-sm btn-ghost group-toggle-btn" data-gidx="${gIdx}">
                ${allSelected ? "Unselect group" : "Select group"}
              </button>
            </div>
          </td>
        </tr>
      `);
      if (isOpen) {
        for (const it of items) htmlParts.push(renderResultRowHtml(it));
      }
      gIdx++;
    }
    tbody.innerHTML = htmlParts.join("");
    // Group membership for the delegated toggle handler below.
    _discoverGroupArrays = sortedEntries.map(([, items]) => items);
  }

  syncDiscoverMap(visible, null, fitMap);
  _restoreFocusKey(tbody, _focusKey);
  syncPressedStates();
  labelIconOnlyButtons(tbody);
}

// Delegated Discover row events: registered once instead of attaching
// 3 listeners x up to 250 rows on every render.
let _discoverGroupArrays = [];
{
  const tbody = document.getElementById("results-tbody");
  if (tbody) {
    tbody.addEventListener("click", (event) => {
      const toggleBtn = event.target.closest(".group-toggle-btn");
      if (toggleBtn) {
        const items = _discoverGroupArrays[Number(toggleBtn.dataset.gidx)] || [];
        const keys = items.map(itemKey);
        const allSelected = keys.every((k) => state.selectedIds.has(k));
        for (const k of keys) {
          if (allSelected) state.selectedIds.delete(k);
          else state.selectedIds.add(k);
        }
        renderPrefetchResults();
        return;
      }
      const hdr = event.target.closest(".group-header-row");
      if (hdr) {
        if (event.target.closest("button")) return;
        const lbl = hdr.dataset.glabel;
        if (state.expandedGroups.has(lbl)) state.expandedGroups.delete(lbl);
        else state.expandedGroups.add(lbl);
        renderPrefetchResults();
        return;
      }
      const row = event.target.closest("tr[data-key]");
      if (!row || event.target.closest("button, a, input, select")) return;
      const k = row.dataset.key;
      if (state.selectedIds.has(k)) state.selectedIds.delete(k);
      else state.selectedIds.add(k);
      renderPrefetchResults();
    });
    tbody.addEventListener("keydown", (event) => {
      const hdr = event.target.closest?.(".group-header-row");
      if (hdr && (event.key === "Enter" || event.key === " ")) {
        event.preventDefault();
        hdr.click();
      }
    });
    tbody.addEventListener("change", (event) => {
      const check = event.target.closest?.(".result-row-check");
      if (!check) return;
      const k = check.closest("tr[data-key]")?.dataset.key;
      if (!k) return;
      if (check.checked) state.selectedIds.add(k);
      else state.selectedIds.delete(k);
      renderPrefetchResults();
    });
    tbody.addEventListener("mouseover", (event) => {
      const row = event.target.closest?.("tr[data-key]");
      if (row) highlightDiscoverPin(row.dataset.key);
    });
    tbody.addEventListener("mouseleave", () => highlightDiscoverPin(null));
  }
}

_wireTriStateChipBar("#discover-chips", discoverFilterState, renderPrefetchResults);
_wireDifficultyChipBar("#discover-diff-chips", discoverFilterState, renderPrefetchResults);

/* ==================== DISCOVER SPLIT-SCREEN RESULTS MAP ==================== */
let discoverMap = null;
let discoverMapLoaded = false;

function ensureDiscoverMap() {
  if (!MAPLIBRE_AVAILABLE) { showMapUnavailable("discover-map"); return; }
  if (discoverMap) return;
  discoverMap = new maplibregl.Map({
    container: "discover-map",
    style: {
      version: 8,
      sources: {
        topo: {
          type: "raster",
          tiles: ["/api/tiles/opentopo/{z}/{x}/{y}.png"],
          tileSize: 256,
          maxzoom: 17,
          attribution: "© OpenTopoMap • © OpenStreetMap",
        },
        satellite: {
          type: "raster",
          tiles: [
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          ],
          tileSize: 256,
          maxzoom: 18,
          attribution: "Tiles © Esri",
        },
      },
      layers: [
        { id: "d-topo", type: "raster", source: "topo", layout: { visibility: "visible" } },
        { id: "d-satellite", type: "raster", source: "satellite", layout: { visibility: "none" } },
      ],
    },
    center: [-111.48, 33.46],
    zoom: 9,
  });
  discoverMap.addControl(new maplibregl.NavigationControl(), "top-right");
  tuneMapScrollZoom(discoverMap);
  discoverMap.on("load", () => {
    discoverMapLoaded = true;
    discoverMap.addSource("discover-pins", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    discoverMap.addLayer({
      id: "discover-pins-layer",
      type: "circle",
      source: "discover-pins",
      paint: {
        "circle-color": ["case", ["get", "selected"], "#f59e0b", "#22c55e"],
        "circle-radius": ["case", ["get", "hovered"], 10, 6.5],
        "circle-stroke-width": ["case", ["get", "hovered"], 3, 2],
        "circle-stroke-color": "#0f1419",
      },
    });

    discoverMap.on("mouseenter", "discover-pins-layer", () => (discoverMap.getCanvas().style.cursor = "pointer"));
    discoverMap.on("mouseleave", "discover-pins-layer", () => (discoverMap.getCanvas().style.cursor = ""));
    discoverMap.on("click", "discover-pins-layer", (e) => {
      const f = e.features?.[0];
      if (!f) return;
      const p = f.properties;
      new maplibregl.Popup({ maxWidth: "280px" })
        .setLngLat(e.lngLat)
        .setHTML(
          `
          <div class="popup-title">${escapeHtml(p.name)}</div>
          <div class="popup-loc">${escapeHtml(p.source_label)}</div>
          <div class="popup-stats">${fmtDist(p.distance_km)}</div>
          <div class="popup-actions">
            <button class="btn btn-sm" data-action="preview-search" data-key="${escapeHtml(p.key)}">🗺 Preview Route</button>
            <button class="btn btn-sm btn-primary" data-action="download-single" data-key="${escapeHtml(p.key)}">↓ Download</button>
          </div>
        `
        )
        .addTo(discoverMap);
    });

    syncDiscoverMap(getVisiblePrefetchResults(), null, true);
  });
}

let currentDiscoverVisible = [];

function syncDiscoverMap(visible, hoveredKey = null, fitMap = false) {
  currentDiscoverVisible = visible;
  if (!state.discoverMapOpen || !discoverMap || !discoverMapLoaded) return;
  const pts = visible.filter((it) => it.lat != null && it.lon != null);
  const feats = pts.map((it) => {
    const k = itemKey(it);
    return {
      type: "Feature",
      geometry: { type: "Point", coordinates: [Number(it.lon), Number(it.lat)] },
      properties: {
        key: k,
        name: it.name,
        source_label: it.source_label || it.source,
        distance_km: it.distance_km,
        selected: state.selectedIds.has(k),
        hovered: hoveredKey === k,
      },
    };
  });
  discoverMap.getSource("discover-pins").setData({ type: "FeatureCollection", features: feats });

  if (fitMap && hoveredKey === null && pts.length) {
    let minLon = 180, maxLon = -180, minLat = 90, maxLat = -90;
    for (const p of pts) {
      minLon = Math.min(minLon, Number(p.lon));
      maxLon = Math.max(maxLon, Number(p.lon));
      minLat = Math.min(minLat, Number(p.lat));
      maxLat = Math.max(maxLat, Number(p.lat));
    }
    if (minLon === maxLon && minLat === maxLat) {
      discoverMap.easeTo({ center: [minLon, minLat], zoom: 12, duration: motionDuration(450) });
    } else {
      discoverMap.fitBounds([[minLon, minLat], [maxLon, maxLat]], { padding: 45, maxZoom: 13, duration: motionDuration(450) });
    }
  }
}

function highlightDiscoverPin(hoveredKey) {
  if (!state.discoverMapOpen || !discoverMap || !discoverMapLoaded) return;
  syncDiscoverMap(currentDiscoverVisible, hoveredKey);
}

document.getElementById("btn-toggle-discover-map").addEventListener("click", (e) => {
  state.discoverMapOpen = !state.discoverMapOpen;
  e.target.classList.toggle("btn-primary", state.discoverMapOpen);
  const pane = document.getElementById("discover-map-pane");
  pane.classList.toggle("hidden", !state.discoverMapOpen);
  if (state.discoverMapOpen) {
    ensureDiscoverMap();
    setTimeout(() => {
      discoverMap && discoverMap.resize();
      syncDiscoverMap(getVisiblePrefetchResults(), null, true);
    }, 60);
  }
});

document.querySelectorAll("#discover-basemap-switcher .map-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#discover-basemap-switcher .map-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const chosen = btn.dataset.layer;
    if (discoverMap && discoverMapLoaded) {
      discoverMap.setLayoutProperty("d-topo", "visibility", chosen === "topo" ? "visible" : "none");
      discoverMap.setLayoutProperty("d-satellite", "visibility", chosen === "satellite" ? "visible" : "none");
    }
  });
});

document.querySelectorAll(".results-table th.sortable").forEach((th) => {
  th.addEventListener("click", () => {
    const col = th.dataset.sort;
    if (state.sortCol === col) {
      state.sortAsc = !state.sortAsc;
    } else {
      state.sortCol = col;
      // Default to descending (long -> short / high -> low) for numeric columns, ascending for text
      state.sortAsc = !(col === "distance_km" || col === "elevation_gain_m");
    }
    renderPrefetchResults();
  });
});

async function runPrefetch() {
  const source = document.getElementById("discover-source").value;
  const query = document.getElementById("discover-query").value.trim();
  const maxResults = Number(document.getElementById("discover-max").value) || 250;
  if (!query) {
    toast("Enter a keyword or state name first", "warn");
    return;
  }

  const btn = document.getElementById("btn-prefetch");
  const ctrl = new AbortController();
  btn.disabled = true;
  btn.textContent = "Searching...";
  bgTaskStart("search", `Searching trail sources for "${query}"...`, () => {
    ctrl.abort();
    toast("Stopped trail search");
  });
  document.getElementById("results-tbody").innerHTML =
    `<tr><td colspan="7" class="empty-cell">Searching trail sources...</td></tr>`;

  try {
    const res = await api(
      `/api/discover/search?source=${encodeURIComponent(source)}&query=${encodeURIComponent(query)}&max_results=${maxResults}`,
      { signal: ctrl.signal }
    );
    state.prefetchResults = res.results;
    state.sourceSummary = res.source_summary || [];
    state.webResults = res.web_results || null;
    state.webLinksOpen = false;
    state.activeSourceChip = "all";
    state.expandedGroups.clear();
    state.selectedIds.clear();
    document.getElementById("results-filter").value = "";
    renderPrefetchResults({ fitMap: true });
    const failedSources = (res.source_summary || []).filter((x) => x.error);
    if (!res.count && failedSources.length && failedSources.length === (res.source_summary || []).length) {
      toast(`All trail sources failed (${failedSources[0].error}) — check your connection and try again.`, "err");
      document.getElementById("results-tbody").innerHTML =
        `<tr><td colspan="7" class="empty-cell">⚠ Every trail source failed to respond — this is a connection/source problem, not "no trails". Check your internet and search again.</td></tr>`;
    } else {
      toast(`Pre-fetched ${res.count} trail option(s)${failedSources.length ? ` (${failedSources.length} source(s) failed)` : ""}`,
        failedSources.length ? "warn" : "ok");
    }
  } catch (err) {
    if (err?.name === "AbortError") {
      document.getElementById("results-tbody").innerHTML =
        `<tr><td colspan="7" class="empty-cell">Search stopped.</td></tr>`;
    } else {
      toast(`Pre-fetch failed: ${err.message}`, "err");
      document.getElementById("results-tbody").innerHTML =
        `<tr><td colspan="7" class="empty-cell">Search failed: ${escapeHtml(err.message)}</td></tr>`;
    }
  } finally {
    bgTaskEnd("search");
    btn.disabled = false;
    btn.textContent = "Search Trails";
  }
}

document.getElementById("btn-prefetch").addEventListener("click", runPrefetch);
document.querySelectorAll(".quick-open-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const q = document.getElementById("discover-query").value.trim();
    const enc = encodeURIComponent(q);
    const urls = {
      alltrails: q ? `https://www.alltrails.com/search?q=${enc}` : "https://www.alltrails.com/explore",
      caltopo: "https://caltopo.com/map.html",
      peakbagger: q ? `https://www.peakbagger.com/search.aspx?tid=M&ss=${enc}` : "https://www.peakbagger.com/",
      wikiloc: q ? `https://www.wikiloc.com/wikiloc/map.do?q=${enc}` : "https://www.wikiloc.com/",
      mapycz: q ? `https://en.mapy.cz/turisticka?q=${enc}` : "https://en.mapy.cz/turisticka",
      hikearizona: q ? `https://hikearizona.com/dex2/search.php?q=${enc}` : "https://hikearizona.com/",
      trailfinder: q ? `https://www.trailfinder.info/trails?search=${enc}` : "https://www.trailfinder.info/trails",
      gpxstudio: "https://gpx.studio/app",
      webgpx: q ? `https://www.google.com/search?q=${encodeURIComponent(`"${q}" gpx trail download`)}` : "https://www.google.com/search?q=hiking+trail+gpx+download",
    };
    if (state.currentSettings && !state.currentSettings.watch_enabled) {
      toast("Tip: Click 'Auto-Import: Off' in the top-right to auto-organize GPX files you export!", "warn");
    }
    window.open(urls[btn.dataset.site] || urls.alltrails, "_blank", "noopener");
  });
});
document.getElementById("discover-query").addEventListener("keydown", (e) => {
  if (e.key === "Enter") runPrefetch();
});
document.getElementById("results-filter").addEventListener("input", debounce120(renderPrefetchResults));
document.getElementById("results-group-by").addEventListener("change", (e) => {
  state.expandedGroups.clear();
  saveStickyPreference({ default_group_by: e.target.value });
  renderPrefetchResults();
});
document.getElementById("filter-hide-downloaded").addEventListener("change", (e) => {
  saveStickyPreference({ hide_downloaded_default: e.target.checked });
  renderPrefetchResults();
});

document.getElementById("btn-select-all").addEventListener("click", () => {
  for (const item of getVisiblePrefetchResults()) {
    state.selectedIds.add(itemKey(item));
  }
  renderPrefetchResults();
});

document.getElementById("btn-unselect-all").addEventListener("click", () => {
  for (const item of getVisiblePrefetchResults()) {
    state.selectedIds.delete(itemKey(item));
  }
  renderPrefetchResults();
});

window.downloadSingleResult = async (key) => {
  const item = state.prefetchResults.find((r) => itemKey(r) === key);
  if (!item) return;
  try {
    const res = await api("/api/downloads/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: [
          {
            source: item.source,
            source_id: item.source_id,
            name: item.name,
            url: item.url,
          },
        ],
      }),
    });
    toast(`Queued '${item.name}' for download`);
    renderQueueStatus(res.status);
  } catch (err) {
    toast(`Failed to queue download: ${err.message}`, "err");
  }
};

document.getElementById("btn-download-selected").addEventListener("click", async () => {
  const chosen = state.prefetchResults.filter((r) => state.selectedIds.has(itemKey(r)));
  if (!chosen.length) return;
  try {
    const res = await api("/api/downloads/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: chosen.map((c) => ({
          source: c.source,
          source_id: c.source_id,
          name: c.name,
          url: c.url,
        })),
      }),
    });
    toast(`Queued ${res.added} trail(s) for download`);
    state.selectedIds.clear();
    renderPrefetchResults();
    renderQueueStatus(res.status);
  } catch (err) {
    toast(`Failed to queue downloads: ${err.message}`, "err");
  }
});

/* ==================== POLITE DOWNLOAD QUEUE POLLING ==================== */
let _lastQueueSignature = null;

function renderQueueStatus(q) {
  // 2.5s polling: skip DOM rebuild when nothing changed.
  const signature = JSON.stringify(q);
  if (signature === _lastQueueSignature) return;
  _lastQueueSignature = signature;
  const c = q.counts;
  const done = c.imported + c.duplicates + c.failed + c.cancelled;
  const pct = c.total ? Math.round((done / c.total) * 100) : 0;
  const bgActiveDl = (c.pending || 0) + (c.downloading || 0);
  if (bgActiveDl > 0 && !q.paused) {
    const dlLabel = `Downloading trails (${done}/${c.total} done)...`;
    if (bgTasks.has("downloads")) {
      bgTaskUpdate("downloads", dlLabel);
    } else {
      bgTaskStart("downloads", dlLabel, async () => {
        try {
          const res = await api("/api/downloads/cancel", { method: "POST" });
          renderQueueStatus(res);
          toast("Stopped trail downloads");
        } catch {}
      });
    }
  } else {
    bgTaskEnd("downloads");
  }

  const _qp = document.getElementById("queue-progress");
  _qp.style.width = `${pct}%`;
  _qp.setAttribute("aria-valuenow", String(Math.round(pct)));
  document.getElementById("queue-stats").innerHTML = `
    <span>Imported: <b>${c.imported}</b></span>
    <span>Duplicates: <b>${c.duplicates}</b></span>
    <span>Failed: <b>${c.failed}</b></span>
    <span>Pending: <b>${c.pending + c.downloading}</b></span>
  `;

  const badge = document.getElementById("queue-badge");
  const activeCount = c.pending + c.downloading;
  if (activeCount > 0) {
    badge.textContent = activeCount;
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  let statusText = "Idle";
  if (q.paused) statusText = "Paused";
  else if (q.waiting_seconds) statusText = `Waiting ${q.waiting_seconds}s before next trail...`;
  else if (q.current_name) statusText = `Downloading: ${q.current_name}`;
  else if (c.total > 0 && activeCount === 0) statusText = `Finished (${done}/${c.total})`;
  document.getElementById("queue-status-text").textContent = statusText;

  const pauseBtn = document.getElementById("btn-queue-pause");
  pauseBtn.disabled = !q.running && !q.paused;
  pauseBtn.textContent = q.paused ? "Resume" : "Pause";
  document.getElementById("btn-queue-cancel").disabled = activeCount === 0;

  const listEl = document.getElementById("queue-list");
  if (!q.items.length) {
    listEl.innerHTML = `<div class="empty-state small">Selected trails will appear here with automatic pauses between downloads.</div>`;
  } else {
    listEl.innerHTML = [...q.items]
      .reverse()
      .map((it) => {
        let cls = "tag-new";
        if (it.status === "imported") cls = "tag-saved";
        else if (it.status.startsWith("duplicate")) cls = "tag-dup";
        else if (it.status === "error" || it.status === "cancelled") cls = "tag-err";
        return `
          <div class="queue-item">
            <div class="queue-item-top">
              <span>${escapeHtml(it.name)}</span>
              <span class="status-tag ${cls}">${escapeHtml(it.status)}</span>
            </div>
            <div class="queue-item-msg">${escapeHtml(it.message || "Waiting in queue...")}</div>
          </div>
        `;
      })
      .join("");
  }

  // Refresh library + map + Explore automatically whenever trails finish importing (or match existing)
  const doneKeys = new Set(
    q.items
      .filter((i) => i.status === "imported" || i.status === "duplicate_exact" || i.status === "duplicate_spatial")
      .map((i) => `${i.source}::${i.source_id}`)
  );
  if (c.imported > state.lastImportedCount) {
    state.lastImportedCount = c.imported;
    refreshLibrary();
  }
  if (doneKeys.size > 0) {
    let changedPrefetch = false;
    for (const r of state.prefetchResults) {
      if (doneKeys.has(itemKey(r)) && !r.already_downloaded) {
        r.already_downloaded = true;
        changedPrefetch = true;
      }
    }
    if (changedPrefetch) renderPrefetchResults();

    let changedExplore = false;
    for (const f of exploreFeatures) {
      const k = f.properties?.cache_key;
      if (k && doneKeys.has(k) && !f.properties.already_downloaded) {
        f.properties.already_downloaded = true;
        exploreCheckedKeys.delete(k);
        changedExplore = true;
      }
    }
    if (changedExplore) {
      renderExploreLayer();
      // Also update any currently open Explore popup button/status tag
      for (const k of doneKeys) {
        document.querySelectorAll(`[data-save-key="${CSS.escape(k)}"]`).forEach((btn) => {
          btn.disabled = true;
          btn.classList.remove("btn-primary");
          btn.textContent = "✓ In My Trails";
          btn.title = "Already in My Trails";
          const popup = btn.closest(".maplibregl-popup-content");
          const tag = popup && popup.querySelector(".status-tag");
          if (tag) {
            tag.className = "status-tag tag-saved";
            tag.textContent = "Already in My Trails";
          }
        });
      }
    }
  }
}

document.getElementById("btn-queue-pause").addEventListener("click", async (e) => {
  const paused = e.target.textContent === "Resume";
  try {
    const res = await api(paused ? "/api/downloads/resume" : "/api/downloads/pause", { method: "POST" });
    renderQueueStatus(res);
  } catch (err) { toast(`Queue ${paused ? "resume" : "pause"} failed: ${err.message}`, "err"); }
});
document.getElementById("btn-queue-cancel").addEventListener("click", async () => {
  if (!confirm("Cancel all pending downloads in the queue?")) return;
  try {
    const res = await api("/api/downloads/cancel", { method: "POST" });
    renderQueueStatus(res);
  } catch (err) { toast(`Queue cancel failed: ${err.message}`, "err"); }
});
document.getElementById("btn-queue-clear").addEventListener("click", async () => {
  try {
    const res = await api("/api/downloads/clear", { method: "POST" });
    state.lastImportedCount = res.counts.imported;
    renderQueueStatus(res);
  } catch (err) { toast(`Queue clear failed: ${err.message}`, "err"); }
});

/* Server health: one failed poll = non-blocking "reconnecting" banner;
   only 3 consecutive failures (~6s+) raise the full-screen overlay.
   Heartbeat and queue poll share one tracker so neither can single-
   handedly declare the app closed, and any success recovers. */
const serverHealth = createServerHealthTracker(3);
let serverIsOnline = true;
let userInitiatedShutdown = false;

function _applyServerHealth(status, shuttingDown = false) {
  serverIsOnline = status !== "offline";
  const pill = document.getElementById("server-pill");
  const exitBtn = document.getElementById("btn-shutdown");
  const overlay = document.getElementById("offline-overlay");
  const banner = document.getElementById("reconnecting-banner");
  const titleEl = document.getElementById("offline-title");
  const subEl = document.getElementById("offline-subtitle");
  if (!pill) return;
  if (status === "online") {
    if (!shuttingDown) userInitiatedShutdown = false;
    pill.textContent = "● Server: Online";
    pill.classList.add("online");
    pill.classList.remove("offline");
    if (exitBtn) exitBtn.disabled = false;
    if (overlay) overlay.classList.add("hidden");
    if (banner) banner.classList.add("hidden");
  } else if (status === "reconnecting") {
    pill.textContent = "● Server: Reconnecting…";
    pill.classList.remove("online");
    pill.classList.add("offline");
    if (overlay) overlay.classList.add("hidden");
    if (banner) banner.classList.remove("hidden");
  } else {
    pill.textContent = "● Server: Offline";
    pill.classList.remove("online");
    pill.classList.add("offline");
    if (exitBtn) exitBtn.disabled = true;
    if (banner) banner.classList.add("hidden");
    if (titleEl && subEl) {
      if (shuttingDown || userInitiatedShutdown) {
        titleEl.textContent = "FindTrails App Is Closed";
        subEl.textContent = "The local FindTrails server has shut down. You can safely close this browser tab.";
      } else {
        titleEl.textContent = "Can't Reach FindTrails";
        subEl.textContent = "The local FindTrails server isn't responding. It may have closed or crashed.";
      }
    }
    if (overlay) {
      overlay.classList.remove("hidden");
      const retry = document.getElementById("btn-retry-server");
      if (retry) setTimeout(() => retry.focus(), 0);
    }
  }
}

function setServerStatus(online, shuttingDown = false) {
  if (online) _applyServerHealth(serverHealth.record(true), shuttingDown);
  else if (shuttingDown) _applyServerHealth(serverHealth.forceOffline(), true);
  else _applyServerHealth(serverHealth.record(false));
}

let heartbeatInFlight = false;

async function checkServerHeartbeat() {
  if (heartbeatInFlight || userInitiatedShutdown) return;
  heartbeatInFlight = true;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 4000);
  try {
    const res = await fetch("/api/health", { cache: "no-store", signal: ctrl.signal });
    const wasOffline = !serverIsOnline;
    _applyServerHealth(serverHealth.record(res.ok));
    if (res.ok && wasOffline) {
      refreshLibrary();
      loadSources();
    }
  } catch {
    _applyServerHealth(serverHealth.record(false));
  } finally {
    clearTimeout(timer);
    heartbeatInFlight = false;
  }
}

document.getElementById("btn-retry-server").addEventListener("click", async () => {
  try {
    await api("/api/health", { timeoutMs: 5000 });
    _applyServerHealth(serverHealth.record(true));
    refreshLibrary();
    toast("Reconnected to FindTrails server!");
  } catch {
    toast("Server is still offline — launch FindTrails to reconnect.", "warn");
  }
});

document.getElementById("btn-shutdown").addEventListener("click", async () => {
  if (!confirm("Exit FindTrails? The local server will stop and this tab will disconnect.")) return;
  userInitiatedShutdown = true;
  try {
    await saveUiStateNow(false);
  } catch {}
  try {
    await api("/api/shutdown", { method: "POST", timeoutMs: 5000 });
  } catch (err) {
    // Server may close the connection immediately as it exits
  }
  _applyServerHealth(serverHealth.forceOffline(), true);
  try {
    window.close();
  } catch {}
});

let _pollQueueInFlight = false;
let _queueActive = false;
let _pollsSinceSettings = 0;
async function pollQueue() {
  if (!serverIsOnline || _pollQueueInFlight || userInitiatedShutdown) return;
  _pollQueueInFlight = true;
  try {
    // One request: watcher status rides in the queue payload now.
    // Full settings refresh only every ~60s of polling (it used to
    // ride every 2.5s poll); the watcher toast path stays timely.
    const q = await api("/api/downloads/status", { timeoutMs: 10000 });
    _applyServerHealth(serverHealth.record(true));
    const watcher = q.watcher;
    delete q.watcher;
    renderQueueStatus(q);
    _queueActive = !q.paused
      && ((q.counts?.pending || 0) + (q.counts?.downloading || 0)) > 0;
    if (watcher) updateWatcherUI(watcher);
    _pollsSinceSettings += 1;
    if (!state.currentSettings || _pollsSinceSettings >= 24) {
      _pollsSinceSettings = 0;
      try {
        const settingsRes = await api("/api/settings", { timeoutMs: 10000 });
        state.currentSettings = settingsRes.settings;
      } catch { /* queue poll already proved the server is up */ }
    }

    const events = watcher?.recent_events || [];
    if (events.length) {
      const latest = events[0];
      if (state.lastWatcherEventTs && latest.timestamp !== state.lastWatcherEventTs) {
        toast(
          `Auto-Import: ${latest.filename} — ${latest.message}`,
          latest.status === "imported" ? "ok" : latest.status.startsWith("duplicate") ? "warn" : "err"
        );
        if (latest.status === "imported") {
          refreshLibrary();
        }
      }
      state.lastWatcherEventTs = latest.timestamp;
    }
  } catch {
    // One failed poll only starts the reconnecting grace period.
    _applyServerHealth(serverHealth.record(false));
  } finally {
    _pollQueueInFlight = false;
  }
}

/* ==================== SETTINGS & WATCHER ==================== */
document.getElementById("watcher-pill").addEventListener("click", async () => {
  if (!state.currentSettings) return;
  const next = { ...state.currentSettings, watch_enabled: !state.currentSettings.watch_enabled };
  try {
    const res = await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(next),
    });
    state.currentSettings = res.settings;
    document.getElementById("set-watch-enabled").checked = res.settings.watch_enabled;
    updateWatcherUI(res.watcher);
    toast(
      res.watcher.running
        ? `Downloads Auto-Import enabled (${res.watcher.watch_dir})`
        : "Downloads Auto-Import disabled"
    );
  } catch (err) {
    toast(`Failed to toggle watcher: ${err.message}`, "err");
  }
});
function updateWatcherUI(watcher) {
  const pill = document.getElementById("watcher-pill");
  if (watcher?.running) {
    pill.textContent = "Auto-Import: On";
    pill.classList.add("active");
    pill.title = `Auto-importing .gpx files from ${watcher.watch_dir}`;
  } else {
    pill.textContent = "Auto-Import: Off";
    pill.classList.remove("active");
    pill.title = "Click to automatically import .gpx files downloaded in your browser";
  }

  const log = document.getElementById("watcher-log");
  const events = watcher?.recent_events || [];
  if (!events.length) {
    log.innerHTML = `<div class="muted small">No auto-imported files yet.</div>`;
  } else {
    log.innerHTML = events
      .map(
        (ev) => `
        <div class="watcher-row">
          <span><b>${escapeHtml(ev.filename)}</b> — ${escapeHtml(ev.message)}</span>
          <span class="muted small">${escapeHtml(ev.status)}</span>
        </div>
      `
      )
      .join("");
  }
}


/* Secrets come back masked ("saved" sentinel). Leave the field as-is to
   keep the stored value, type a new value to replace it, clear it to
   remove it. The sentinel itself is never the real secret. */
function applySecretInputs(s) {
  const fields = [
    ["set-brave-key", "brave_api_key"],
    ["set-google-key", "google_api_key"],
    ["set-youtube-key", "youtube_api_key"],
    ["set-strava-client-secret", "strava_client_secret"],
  ];
  for (const [elId, field] of fields) {
    const el = document.getElementById(elId);
    if (!el) continue;
    el.value = s[field] || "";
    if (!el.dataset.emptyPlaceholder) el.dataset.emptyPlaceholder = el.placeholder;
    el.placeholder = s[`${field}_set`]
      ? "Saved — leave as-is to keep, type to replace, clear to remove"
      : el.dataset.emptyPlaceholder || el.placeholder;
  }
}

async function loadSettingsUI() {
  const res = await api("/api/settings");
  const s = res.settings;
  if (res.settings_warning && !window._settingsWarningShown) {
    window._settingsWarningShown = true;
    toast(res.settings_warning, "warn");
  }
  state.currentSettings = s;
  const events = res.watcher?.recent_events || [];
  if (events.length) state.lastWatcherEventTs = events[0].timestamp;
  document.getElementById("set-trails-dir").value = s.trails_dir;
  document.getElementById("set-watch-enabled").checked = s.watch_enabled;
  document.getElementById("set-watch-dir").value = s.watch_dir;
  document.getElementById("set-watch-action").value = s.watch_action;
  document.getElementById("set-export-fmt").value = s.preferred_export_format || "gpx";
  document.getElementById("set-min-delay").value = s.polite_min_delay;
  document.getElementById("set-max-delay").value = s.polite_max_delay;
  document.getElementById("set-max-prefetch").value = s.max_prefetch_results;
  document.getElementById("discover-max").value = s.max_prefetch_results;
  document.getElementById("set-dedup-dist").value = s.spatial_dedup_distance_m;
  document.getElementById("set-dedup-len").value = Math.round(s.spatial_dedup_length_pct * 100);
  document.getElementById("set-tile-cache-enabled").checked = s.tile_cache_enabled !== false;
  document.getElementById("set-gzip-enabled").checked = s.gzip_enabled === true;
  document.getElementById("set-tile-cache-max-mb").value = s.tile_cache_max_mb ?? 500;
  refreshTileCacheStats();
  if (document.getElementById("set-hike-mph")) {
    document.getElementById("set-hike-mph").value = s.hike_pace_mph ?? 3.0;
    document.getElementById("set-hike-climb").value = s.hike_climb_ft_per_hr ?? 2000;
    document.getElementById("set-bike-mph").value = s.bike_pace_mph ?? 8.0;
    document.getElementById("set-bike-climb").value = s.bike_climb_ft_per_hr ?? 3000;
    document.getElementById("set-horse-mph").value = s.horse_pace_mph ?? 4.0;
    document.getElementById("set-ohv-mph").value = s.ohv_pace_mph ?? 12.0;
    document.getElementById("set-ski-mph").value = s.ski_pace_mph ?? 4.5;
  }
  applySecretInputs(s);
  document.getElementById("set-google-cx").value = s.google_cx || "";
  if (document.getElementById("set-strava-client-id")) {
    document.getElementById("set-strava-client-id").value = s.strava_client_id || "";
    updateStravaStatusUI(s);
  }

  // Apply sticky preferences on startup
  if (s.default_group_by) {
    document.getElementById("results-group-by").value = s.default_group_by;
  }
  if (typeof s.hide_downloaded_default === "boolean") {
    document.getElementById("filter-hide-downloaded").checked = s.hide_downloaded_default;
  }
  if (s.default_basemap && s.default_basemap !== state.currentBasemap) {
    const bmBtn = document.querySelector(`#basemap-switcher .map-btn[data-layer="${s.default_basemap}"]`);
    if (bmBtn) bmBtn.click();
  }
  updateWatcherUI(res.watcher);
}

async function saveSettingsFromForm() {
  const payload = {
    trails_dir: document.getElementById("set-trails-dir").value.trim(),
    watch_enabled: document.getElementById("set-watch-enabled").checked,
    watch_dir: document.getElementById("set-watch-dir").value.trim(),
    watch_action: document.getElementById("set-watch-action").value,
    preferred_export_format: document.getElementById("set-export-fmt").value,
    default_basemap: state.currentBasemap || "topo",
    default_group_by: document.getElementById("results-group-by").value || "location",
    hide_downloaded_default: document.getElementById("filter-hide-downloaded").checked,
    polite_min_delay: Number(document.getElementById("set-min-delay").value),
    polite_max_delay: Number(document.getElementById("set-max-delay").value),
    max_prefetch_results: Number(document.getElementById("set-max-prefetch").value),
    spatial_dedup_distance_m: Number(document.getElementById("set-dedup-dist").value),
    spatial_dedup_length_pct: Number(document.getElementById("set-dedup-len").value) / 100.0,
    tile_cache_enabled: document.getElementById("set-tile-cache-enabled").checked,
    gzip_enabled: document.getElementById("set-gzip-enabled").checked,
    tile_cache_max_mb: Number(document.getElementById("set-tile-cache-max-mb").value || 500),
    hike_pace_mph: Number(document.getElementById("set-hike-mph")?.value || 3.0),
    hike_climb_ft_per_hr: Number(document.getElementById("set-hike-climb")?.value || 2000),
    bike_pace_mph: Number(document.getElementById("set-bike-mph")?.value || 8.0),
    bike_climb_ft_per_hr: Number(document.getElementById("set-bike-climb")?.value || 3000),
    horse_pace_mph: Number(document.getElementById("set-horse-mph")?.value || 4.0),
    ohv_pace_mph: Number(document.getElementById("set-ohv-mph")?.value || 12.0),
    ski_pace_mph: Number(document.getElementById("set-ski-mph")?.value || 4.5),
    brave_api_key: document.getElementById("set-brave-key").value.trim(),
    google_api_key: document.getElementById("set-google-key").value.trim(),
    google_cx: document.getElementById("set-google-cx").value.trim(),
    youtube_api_key: document.getElementById("set-youtube-key").value.trim(),
    strava_client_id: (document.getElementById("set-strava-client-id")?.value || "").trim(),
    strava_client_secret: (document.getElementById("set-strava-client-secret")?.value || "").trim(),
  };
  const saveBtn = document.getElementById("btn-save-settings");
  if (!_setBtnBusy(saveBtn, true, "Saving…")) return false;
  try {
    const res = await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    updateWatcherUI(res.watcher);
    state.currentSettings = res.settings;
    _trailProfileCache.clear(); // pace settings feed profile estimates
    try { exploreProfileCache.clear(); } catch {}
    // Live-update visible estimates with the new paces.
    if (typeof tripsState !== "undefined" && tripsState.current) {
      openTrip(tripsState.current.id, { preserveSelection: true, fitMap: false });
    }
    const _selTrail = state.trails?.find((x) => x.id === state.selectedTrailId);
    if (_selTrail && !document.getElementById("elev-drawer")?.classList.contains("hidden")) {
      openMainElevationDrawer(_selTrail);
    }
    applySecretInputs(res.settings);
    updateStravaStatusUI(res.settings);
    document.getElementById("discover-max").value = res.settings.max_prefetch_results;
    renderTrailList();
    toast("Settings saved");
    return true;
  } catch (err) {
    toast(`Save failed: ${err.message}`, "err");
    return false;
  } finally {
    _setBtnBusy(saveBtn, false);
  }
}
document.getElementById("btn-save-settings").addEventListener("click", () => saveSettingsFromForm());

document.getElementById("btn-rescan").addEventListener("click", async () => {
  try {
    const res = await api("/api/library/scan", { method: "POST" });
    const c = res.counts;
    toast(`Rescan complete: ${c.imported} newly indexed, ${c.duplicate_exact} already in DB`);
    refreshLibrary();
  } catch (err) {
    toast(`Rescan failed: ${err.message}`, "err");
  }
});

document.getElementById("btn-clear-cache").addEventListener("click", async () => {
  if (!confirm("Clear all cached Explore trails and cached map tiles? Your saved My Trails GPX files are not deleted, but Explore will re-download trail data and map tiles will re-download as you browse.")) return;
  try {
    const res = await api("/api/cache", { method: "DELETE" });
    toast(`Cleared ${res.cleared} cached trail(s) and ${res.tiles_cleared ?? 0} cached map tile(s)`);
    refreshTileCacheStats();
    exploreFeatures = [];
    exploreFocusedKey = null;
    exploreCheckedKeys.clear();
    renderExploreLayer();
    refreshLibrary();
  } catch (err) {
    toast(`Clear cache failed: ${err.message}`, "err");
  }
});

/* ==================== GLOBE EXPLORE TAB ==================== */
let exploreMap = null;
let exploreMapLoaded = false;
let exploreIsGlobe = true;
let exploreIsTerrain = false;
let exploreIsBoxZoom = false;
let exploreIsWeather = false;
let exploreIsPublicLands = false;
let exploreIsCampWater = false;
let exploreChip = "all";
let exploreFeatures = [];
const exploreCheckedKeys = new Set();

/* Scan bbox for Explore. In 3D (pitched) or rotated views getBounds()
   reaches toward the horizon, so the raw bounds cover many times the
   flat-view area: at z14 a pitched view planned 12 explore tiles vs 2
   flat, each missing tile a multi-source live scan -- that was the 3D
   satellite slowdown ("checking cached tiles" for ages). When pitched
   or rotated, scan the flat-equivalent area around the screen center
   instead (bearing-aware footprint, pitch ignored); horizon trails
   appear when panned to or flattened. Flat north-up keeps exact
   getBounds() behavior. */
function _exploreScanBbox(o) {
  const bearing = ((o.bearing % 360) + 360) % 360;
  if (o.pitch < 5 && (bearing < 1 || bearing > 359)) return o.bounds;
  const degPerPx = 360 / (512 * Math.pow(2, o.zoom));
  const b = (bearing * Math.PI) / 180;
  const effW = o.width * Math.abs(Math.cos(b)) + o.height * Math.abs(Math.sin(b));
  const effH = o.width * Math.abs(Math.sin(b)) + o.height * Math.abs(Math.cos(b));
  const lonSpan = effW * degPerPx * 1.1;
  const latSpan = effH * degPerPx * Math.cos((o.centerLat * Math.PI) / 180) * 1.1;
  return {
    south: Math.max(-85, o.centerLat - latSpan / 2),
    north: Math.min(85, o.centerLat + latSpan / 2),
    west: Math.max(-180, o.centerLng - lonSpan / 2),
    east: Math.min(180, o.centerLng + lonSpan / 2),
  };
}

function exploreBboxInfo() {
  if (!exploreMap) return null;
  const b = exploreMap.getBounds();
  const center = exploreMap.getCenter();
  const canvas = exploreMap.getCanvas();
  const zoom = exploreMap.getZoom();
  const box = _exploreScanBbox({
    centerLat: center.lat,
    centerLng: center.lng,
    zoom,
    width: canvas?.clientWidth || 1200,
    height: canvas?.clientHeight || 800,
    bearing: exploreMap.getBearing(),
    pitch: exploreMap.getPitch(),
    bounds: { south: b.getSouth(), north: b.getNorth(), west: b.getWest(), east: b.getEast() },
  });
  const { south, north, west, east } = box;
  const latSpan = Math.abs(north - south);
  const lonSpan = Math.abs(east - west);
  const ok = latSpan <= 0.65 && lonSpan <= 0.75 && zoom >= 9.5;
  return { south, north, west, east, latSpan, lonSpan, zoom, ok };
}

function updateExploreScanButton() {
  const info = exploreBboxInfo();
  const scanBtn = document.getElementById("btn-explore-scan");
  const refBtn = document.getElementById("btn-explore-refresh");
  const notice = document.getElementById("explore-zoom-notice");
  if (!info) return;
  if (info.ok) {
    scanBtn.disabled = false;
    refBtn.disabled = false;
    scanBtn.textContent = "🔍 Explore This Area";
    if (notice) notice.classList.add("hidden");
  } else {
    scanBtn.disabled = true;
    refBtn.disabled = true;
    scanBtn.textContent = "Zoom in closer to explore";
    if (notice) {
      notice.textContent = "🔍 Zoomed out too far to fetch trails";
      notice.classList.remove("hidden");
    }
  }
}

function getVisibleExploreFeatures() {
  const hideSaved = document.getElementById("explore-hide-saved").checked;
  const q = (document.getElementById("explore-list-filter")?.value || "").trim().toLowerCase();
  const mode = exploreFilterState.mode;
  return exploreFeatures.filter((f) => {
    const p = f.properties;
    if (mode === "library") {
      if (!p.already_downloaded) return false;
    } else if (hideSaved && p.already_downloaded) {
      return false;
    }
    if (q) {
      const nameHit = String(p.name || "").toLowerCase().includes(q);
      const numHit = `#${_getStableExploreNum(p.cache_key)}`.includes(q);
      if (!nameHit && !numHit) return false;
    }
    const mi = Number(p.distance_km || 0) * 0.621371;
    const acts = (Array.isArray(p.activities) ? p.activities : []).map((a) => String(a).toLowerCase());
    for (const inc of exploreFilterState.include) {
      if (!_trailHasActivity(inc, acts)) return false;
    }
    for (const exc of exploreFilterState.exclude) {
      if (_trailHasActivity(exc, acts)) return false;
    }
    if (mode === "loop" && String(p.route_type || "").toLowerCase() !== "loop") return false;
    if (mode === "short" && mi >= 5) return false;
    if (mode === "long" && mi < 5) return false;
    if (!_matchesDifficulty(exploreFilterState, p.difficulty)) return false;
    return true;
  });
}

const EXPLORE_PALETTE = [
  "#06b6d4", // cyan
  "#ec4899", // pink
  "#22c55e", // emerald
  "#a855f7", // purple
  "#3b82f6", // blue
  "#f43f5e", // rose
  "#14b8a6", // teal
  "#84cc16", // lime
  "#8b5cf6", // violet
  "#0ea5e9", // sky
  "#d946ef", // fuchsia
  "#10b981", // green
];

function _exploreFeatureMidpoint(geom) {
  if (!geom || !geom.coordinates) return null;
  if (geom.type === "LineString" && geom.coordinates.length) {
    return geom.coordinates[Math.floor(geom.coordinates.length / 2)];
  }
  if (geom.type === "MultiLineString" && geom.coordinates.length) {
    const first = geom.coordinates[0];
    if (first && first.length) return first[Math.floor(first.length / 2)];
  }
  return null;
}

let exploreFocusedKey = null;
let exploreFocusPopup = null;
let exploreSuppressNextAutoScan = false;
const exploreStableNumMap = new Map();
let exploreNextStableNum = 1;

function _getStableExploreNum(cacheKey) {
  let n = exploreStableNumMap.get(cacheKey);
  if (n == null) {
    n = exploreNextStableNum++;
    exploreStableNumMap.set(cacheKey, n);
    if (exploreStableNumMap.size > 5000) {
      // Evict oldest half; numbers may be reassigned for evicted trails.
      let drop = 2500;
      for (const k of exploreStableNumMap.keys()) {
        exploreStableNumMap.delete(k);
        if (--drop <= 0) break;
      }
    }
  }
  return n;
}

function _exploreFeatureBounds(geom) {
  let minLon = 180, maxLon = -180, minLat = 90, maxLat = -90;
  const visit = (c) => {
    if (!c || c.length < 2) return;
    minLon = Math.min(minLon, c[0]);
    maxLon = Math.max(maxLon, c[0]);
    minLat = Math.min(minLat, c[1]);
    maxLat = Math.max(maxLat, c[1]);
  };
  if (geom?.type === "LineString") {
    for (const c of geom.coordinates || []) visit(c);
  } else if (geom?.type === "MultiLineString") {
    for (const seg of geom.coordinates || []) {
      for (const c of seg || []) visit(c);
    }
  }
  return minLon <= maxLon && minLat <= maxLat ? [[minLon, minLat], [maxLon, maxLat]] : null;
}

let exploreHoveredKey = null;

function _applyExploreHighlightPaint() {
  if (!exploreMap || !exploreMapLoaded || !exploreMap.getLayer("explore-lines-main")) return;
  const activeKey = exploreHoveredKey || exploreFocusedKey || null;
  if (activeKey) {
    const isHit = ["==", ["get", "cache_key"], activeKey];
    exploreMap.setPaintProperty("explore-lines-casing", "line-color", ["case", isHit, "#ffffff", "#0b1116"]);
    exploreMap.setPaintProperty("explore-lines-casing", "line-width", ["case", isHit, 9.0, 2.4]);
    exploreMap.setPaintProperty("explore-lines-casing", "line-opacity", ["case", isHit, 0.95, 0.22]);

    exploreMap.setPaintProperty("explore-lines-main", "line-color", [
      "case",
      isHit,
      "#ff2e97",
      ["coalesce", ["get", "_color"], "#38bdf8"],
    ]);
    exploreMap.setPaintProperty("explore-lines-main", "line-width", ["case", isHit, 5.0, 1.8]);
    exploreMap.setPaintProperty("explore-lines-main", "line-opacity", ["case", isHit, 1.0, 0.25]);

    if (exploreMap.getLayer("explore-badges-circle")) {
      exploreMap.setPaintProperty("explore-badges-circle", "circle-radius", ["case", isHit, 14.0, 7.0]);
      exploreMap.setPaintProperty("explore-badges-circle", "circle-color", [
        "case",
        isHit,
        "#ff2e97",
        ["coalesce", ["get", "_color"], "#38bdf8"],
      ]);
      exploreMap.setPaintProperty("explore-badges-circle", "circle-opacity", ["case", isHit, 1.0, 0.3]);
      exploreMap.setPaintProperty("explore-badges-circle", "circle-stroke-width", ["case", isHit, 3, 2]);
      exploreMap.setPaintProperty("explore-badges-circle", "circle-stroke-color", ["case", isHit, "#ffffff", "#0b1116"]);
    }
  } else {
    exploreMap.setPaintProperty("explore-lines-casing", "line-color", "#0b1116");
    exploreMap.setPaintProperty("explore-lines-casing", "line-width", 4.2);
    exploreMap.setPaintProperty("explore-lines-casing", "line-opacity", 0.72);

    exploreMap.setPaintProperty("explore-lines-main", "line-color", ["coalesce", ["get", "_color"], "#38bdf8"]);
    exploreMap.setPaintProperty("explore-lines-main", "line-width", 2.4);
    exploreMap.setPaintProperty("explore-lines-main", "line-opacity", 0.95);

    if (exploreMap.getLayer("explore-badges-circle")) {
      exploreMap.setPaintProperty("explore-badges-circle", "circle-radius", 9.5);
      exploreMap.setPaintProperty("explore-badges-circle", "circle-color", ["coalesce", ["get", "_color"], "#38bdf8"]);
      exploreMap.setPaintProperty("explore-badges-circle", "circle-opacity", 1.0);
      exploreMap.setPaintProperty("explore-badges-circle", "circle-stroke-width", 2);
      exploreMap.setPaintProperty("explore-badges-circle", "circle-stroke-color", "#0b1116");
    }
  }
}

function setExploreHoverHighlight(key) {
  const next = key || null;
  if (next === exploreHoveredKey) return;
  exploreHoveredKey = next;
  _applyExploreHighlightPaint();
}

const _exploreTrailListEl = document.getElementById("explore-trail-list");
if (_exploreTrailListEl) {
  _exploreTrailListEl.addEventListener("mouseover", (e) => {
    const row = e.target.closest(".explore-trail-row");
    setExploreHoverHighlight(row ? row.dataset.exploreKey : null);
  });
  _exploreTrailListEl.addEventListener("mouseleave", () => {
    setExploreHoverHighlight(null);
  });
}

const _exploreListFilterEl = document.getElementById("explore-list-filter");
if (_exploreListFilterEl) {
  _exploreListFilterEl.addEventListener("input", () => {
    setExploreHoverHighlight(null);
    scheduleRenderExploreLayer();
  });
}

const _btnExpCheckAll = document.getElementById("btn-explore-check-all");
if (_btnExpCheckAll) {
  _btnExpCheckAll.addEventListener("click", () => {
    for (const f of getVisibleExploreFeatures()) {
      exploreCheckedKeys.add(f.properties.cache_key);
    }
    renderExploreLayer();
  });
}
const _btnExpCheckNone = document.getElementById("btn-explore-check-none");
if (_btnExpCheckNone) {
  _btnExpCheckNone.addEventListener("click", () => {
    exploreCheckedKeys.clear();
    renderExploreLayer();
  });
}
const _btnExpSaveChecked = document.getElementById("btn-explore-save-checked");
if (_btnExpSaveChecked) {
  _btnExpSaveChecked.addEventListener("click", async () => {
    const chosen = exploreFeatures
      .filter((f) => exploreCheckedKeys.has(f.properties.cache_key))
      .map((f) => ({
        source: f.properties.source,
        source_id: f.properties.source_id,
        name: f.properties.name,
        url: f.properties.url || "",
      }));
    if (!chosen.length || _btnExpSaveChecked.disabled) return;
    const chosenKeys = chosen.map((c) => `${c.source}:${c.source_id}`);
    _btnExpSaveChecked.disabled = true;
    _btnExpSaveChecked.textContent = "⏳ Adding...";
    try {
      const res = await api("/api/downloads/enqueue", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ items: chosen }),
      });
      toast(res.added
        ? `Adding ${res.added} trail(s) to My Trails in the background`
        : "Those trails are already in My Trails or queued");
      for (const f of exploreFeatures) {
        if (chosenKeys.includes(`${f.properties.source}:${f.properties.source_id}`)) {
          exploreCheckedKeys.delete(f.properties.cache_key);
        }
      }
      renderExploreLayer();
      renderQueueStatus(res.status);
    } catch (err) {
      toast(`Add failed: ${err.message}`, "err");
    } finally {
      updateExploreBulkBar(getVisibleExploreFeatures().length);
    }
  });
}

let _exploreRenderTimer = null;
let _exploreRenderCount = 0; // probe/diagnostic counter

function scheduleRenderExploreLayer() {
  if (_exploreRenderTimer) return;
  _exploreRenderTimer = setTimeout(() => {
    _exploreRenderTimer = null;
    requestAnimationFrame(() => renderExploreLayer());
  }, 180);
}

function renderExploreLayer() {
  _exploreRenderCount++;
  _updateDifficultyCounts("#explore-diff-chips", exploreFeatures.map((f) => f.properties.difficulty));
  if (!exploreMap || !exploreMapLoaded) return;
  const visible = getVisibleExploreFeatures();
  const hasFocus = !!exploreFocusedKey && visible.some((f) => f.properties.cache_key === exploreFocusedKey);
  if (!hasFocus) exploreFocusedKey = null;
  const badgeFeatures = [];
  const decorated = visible.map((f) => {
    const num = _getStableExploreNum(f.properties.cache_key);
    const isFoc = hasFocus && f.properties.cache_key === exploreFocusedKey;
    const baseColor = f.properties.already_downloaded
      ? "#ff6b2b"
      : EXPLORE_PALETTE[(num - 1) % EXPLORE_PALETTE.length];
    const props = {
      ...f.properties,
      _focused: isFoc,
      _dimmed: hasFocus && !isFoc,
      _num: num,
      _color: baseColor,
    };
    const mid = _exploreFeatureMidpoint(f.geometry);
    if (mid && mid.length >= 2) {
      badgeFeatures.push({
        type: "Feature",
        geometry: { type: "Point", coordinates: [mid[0], mid[1]] },
        properties: props,
      });
    }
    return { ...f, properties: props };
  });
  exploreMap.getSource("explore-lines").setData({ type: "FeatureCollection", features: decorated });
  if (exploreMap.getSource("explore-badges")) {
    exploreMap.getSource("explore-badges").setData({ type: "FeatureCollection", features: badgeFeatures });
  }
  _applyExploreHighlightPaint();
  renderExploreSidebarList(decorated);
}

function updateExploreBulkBar(visibleCount) {
  const allBtn = document.getElementById("btn-explore-check-all");
  const noneBtn = document.getElementById("btn-explore-check-none");
  const saveBtn = document.getElementById("btn-explore-save-checked");
  const n = exploreCheckedKeys.size;
  if (allBtn) allBtn.disabled = visibleCount === 0;
  if (noneBtn) noneBtn.disabled = n === 0;
  if (saveBtn) {
    saveBtn.disabled = n === 0;
    saveBtn.textContent = `Add to My Trails (${n})`;
  }
}

window.toggleExploreCheck = (key) => {
  if (exploreCheckedKeys.has(key)) exploreCheckedKeys.delete(key);
  else exploreCheckedKeys.add(key);
  updateExploreBulkBar(getVisibleExploreFeatures().length);
};

function difficultyBadgeHtml(diff) {
  const raw = String(diff || "").trim();
  if (!raw) return "";
  // Federal Class 1-5 (development level) and unrecognized labels render
  // neutral with no difficulty symbol; known tiers get symbol + color.
  const tier = difficultyTier(raw);
  let sym = "";
  let bg = "rgba(148,163,184,0.16)";
  let fg = "#cbd5e1";
  let bd = "rgba(148,163,184,0.35)";
  if (tier === "double") {
    sym = "◆◆ ";
    bg = "rgba(15,23,42,0.9)";
    fg = "#f8fafc";
    bd = "#94a3b8";
  } else if (tier === "black") {
    sym = "◆ ";
    bg = "rgba(15,23,42,0.85)";
    fg = "#e2e8f0";
    bd = "#64748b";
  } else if (tier === "blue") {
    sym = "■ ";
    bg = "rgba(59,130,246,0.18)";
    fg = "#60a5fa";
    bd = "rgba(59,130,246,0.5)";
  } else if (tier === "green") {
    sym = "● ";
    bg = "rgba(34,197,94,0.16)";
    fg = "#4ade80";
    bd = "rgba(34,197,94,0.45)";
  }
  return `<span style="display:inline-block;padding:0 5px;margin-left:4px;border-radius:4px;font-size:11.5px;font-weight:600;background:${bg};color:${fg};border:1px solid ${bd};vertical-align:middle;">${sym}${escapeHtml(raw)}</span>`;
}

function renderExploreSidebarList(decorated) {
  const listEl = document.getElementById("explore-trail-list");
  const cntEl = document.getElementById("explore-list-count");
  if (!listEl) return;
  if (cntEl) cntEl.textContent = `(${decorated.length})`;
  updateExploreBulkBar(decorated.length);
  if (!decorated.length) {
    listEl.innerHTML = exploreFeatures.length
      ? `<div class="empty-state small">No trails match the current filter (${exploreFeatures.length} discovered in view). Clear the filter/chips to see them.</div>`
      : `<div class="empty-state small">No trails in view yet. Zoom in closer to auto-discover trails.</div>`;
    return;
  }
  const EXPLORE_LIST_CAP = 300;
  const shown = decorated.slice(0, EXPLORE_LIST_CAP);
  listEl.innerHTML = shown
    .map((f) => {
      const p = f.properties;
      const isFoc = !!p._focused;
      const isChk = exploreCheckedKeys.has(p.cache_key);
      const col = p._color || "#38bdf8";
      const safeKey = escapeHtml(p.cache_key);
      const tag = p.already_downloaded ? " • ★" : "";
      const typeIcons = activityIconsHtml(p.activities, p.name);
      return `
        <div class="explore-trail-row ${isFoc ? "focused" : ""}" data-explore-key="${safeKey}" style="border-left-color:${col};" data-action="focus-explore" data-key="${safeKey}" tabindex="0" role="button" aria-label="${escapeHtml(p.name)} — focus on map" aria-pressed="${isFoc}">
          <div class="explore-row-top">
            <input type="checkbox" class="explore-row-check" ${isChk ? "checked" : ""} data-action="toggle-explore-check" data-key="${safeKey}" title="Check to save to My Trails" aria-label="Select ${escapeHtml(p.name)} to save to My Trails" />
            <span class="explore-num-pill" style="background:${col};color:${pillTextColor(col)};">#${p._num}</span>
            <span class="explore-row-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
            ${typeIcons}
          </div>
          <div class="explore-row-bottom">
            <span>${fmtDist(p.distance_km)} • ${escapeHtml(p.route_type || "")}${tag}${difficultyBadgeHtml(p.difficulty)}</span>
            <span class="explore-row-btns" data-action="stop">
              ${globeButtonHtml(p.name, p.state, p.activities)}
              <button class="btn btn-sm btn-ghost" type="button" title="Preview elevation" data-action="preview-explore" data-key="${safeKey}">🗺</button>
              ${
                p.already_downloaded
                  ? `<button class="btn btn-sm btn-ghost" type="button" disabled title="Already in My Trails" style="opacity:0.45;cursor:default;">✓</button>`
                  : `<button class="btn btn-sm btn-ghost" type="button" title="Add to My Trails" aria-label="Add to My Trails" data-action="download-explore" data-key="${safeKey}">+</button>`
              }
            </span>
          </div>
        </div>
      `;
    })
    .join("") +
    (decorated.length > shown.length
      ? `<div class="empty-state small">Showing ${shown.length} of ${decorated.length} trails — zoom in or filter to narrow the list.</div>`
      : "");
}

const exploreProfileCache = new Map();
let exploreElevAbortCtrl = null;
let exploreElevActiveKey = null;

function closeExploreElevationDrawer() {
  exploreElevActiveKey = null;
  if (exploreElevAbortCtrl) {
    try { exploreElevAbortCtrl.abort(); } catch {}
    exploreElevAbortCtrl = null;
  }
  const drawer = document.getElementById("explore-elev-drawer");
  if (drawer) drawer.classList.add("hidden");
  setMapHoverDot(exploreMap, exploreMapLoaded, "explore-elev-hover-dot", null);
}

function _renderExploreElevationStats(prof, gainM) {
  const parts = [];
  if (prof.est_hike_min) {
    const recHtml =
      prof.recorded_min && prof.recorded_min > 0
        ? ` <span class="muted" style="font-weight:400;">(recorded time: ${escapeHtml(fmtRawDuration(prof.recorded_min))})</span>`
        : "";
    parts.push(
      `${_estSpanHtml(prof)}${recHtml}`
    );
  }
  const gVal = Number(gainM ?? prof.elevation_gain_m ?? 0);
  const gainHtml =
    gVal > 0 ? `<span style="color:#fb923c;font-weight:600;">↗ ${escapeHtml(fmtElev(gVal))} gain</span>` : "";
  if (prof.min_ele_m != null && prof.max_ele_m != null) {
    parts.push(
      `Elev: <span style="color:#38bdf8;font-weight:600;">${escapeHtml(fmtElev(prof.min_ele_m))}</span> → <span style="color:#fbbf24;font-weight:600;">${escapeHtml(fmtElev(prof.max_ele_m))}</span>${gainHtml ? ` (${gainHtml})` : ""}`
    );
  } else if (gainHtml) {
    parts.push(gainHtml);
  }
  if (prof.avg_grade_pct != null) {
    const maxG = Number(prof.max_grade_pct || 0);
    const maxColor = maxG >= 15 ? "#f87171" : maxG >= 8 ? "#fbbf24" : "#4ade80";
    parts.push(
      `Grade: <span style="color:#cbd5e1;font-weight:600;">${prof.avg_grade_pct}% avg</span> / <span style="color:${maxColor};font-weight:700;">${prof.max_grade_pct}% max</span>`
    );
  }
  document.getElementById("explore-elev-stats").innerHTML = parts.join(` <span class="muted">•</span> `);
}

async function openExploreElevationDrawer(feature) {
  if (!feature || !feature.properties) return;
  const p = feature.properties;
  const key = p.cache_key;
  if (exploreElevAbortCtrl) {
    try { exploreElevAbortCtrl.abort(); } catch {}
  }
  const ctrl = new AbortController();
  exploreElevAbortCtrl = ctrl;
  exploreElevActiveKey = key;

  const drawer = document.getElementById("explore-elev-drawer");
  const nameEl = document.getElementById("explore-elev-trail-name");
  const statsEl = document.getElementById("explore-elev-stats");
  const chartEl = document.getElementById("explore-elev-chart-container");
  if (!drawer || !nameEl || !statsEl || !chartEl) return;

  nameEl.innerHTML = _elevTitleHtml(
    p.name || "Trail Elevation Profile",
    _routeTypeLabel(_segmentsFromGeometry(feature.geometry))
      || _normalizeRouteType(p.route_type));
  setGlobeLink(document.getElementById("explore-elev-globe"), p.name, p.state, p.activities);
  drawer.classList.remove("hidden");

  const cached = exploreProfileCache.get(key);
  if (cached) {
    _renderExploreElevationStats(cached, cached.elevation_gain_m);
    renderElevationChart(chartEl, cached, (pt) => {
      setMapHoverDot(exploreMap, exploreMapLoaded, "explore-elev-hover-dot", pt);
    });
    return;
  }

  statsEl.innerHTML = `<span class="muted">⏳ Loading elevation profile...</span>`;
  chartEl.innerHTML = `<div class="muted small" style="padding:36px 0;text-align:center;">Loading elevation profile...</div>`;

  try {
    let data;
    if (p.library_id) {
      data = await fetchTrailProfile(p.library_id);
      const libTrail = state.trails.find((x) => x.id === p.library_id);
      if (libTrail && data.elevation_gain_m == null) data.elevation_gain_m = libTrail.elevation_gain_m;
    } else {
      const rawActs = Array.isArray(p.activities)
        ? p.activities
        : (typeof p.activities === "string" && p.activities.trim().startsWith("[")
            ? (() => { try { return JSON.parse(p.activities); } catch { return [p.activities]; } })()
            : (p.activities ? [String(p.activities)] : []));
      const qs = new URLSearchParams({
        source: p.source || "",
        source_id: p.source_id || "",
        name: p.name || "",
        url: p.url || "",
        activities: rawActs.join(","),
      });
      data = await api(`/api/discover/preview?${qs.toString()}`, { signal: ctrl.signal });
    }
    if (exploreElevActiveKey !== key || ctrl.signal.aborted) return;
    exploreProfileCache.set(key, data);
    if (exploreProfileCache.size > 200) {
      const oldest = exploreProfileCache.keys().next().value;
      exploreProfileCache.delete(oldest);
    }
    _renderExploreElevationStats(data, data.elevation_gain_m);
    renderElevationChart(chartEl, data, (pt) => {
      setMapHoverDot(exploreMap, exploreMapLoaded, "explore-elev-hover-dot", pt);
    });
  } catch (err) {
    if (err?.name === "AbortError" || exploreElevActiveKey !== key) return;
    statsEl.textContent = "";
    chartEl.innerHTML = `<div class="muted small" style="padding:36px 0;text-align:center;">Elevation profile unavailable for this trail.</div>`;
  }
}

const _btnCloseExploreElev = document.getElementById("btn-close-explore-elev");
if (_btnCloseExploreElev) {
  _btnCloseExploreElev.addEventListener("click", closeExploreElevationDrawer);
}

window.focusExploreTrail = (key) => {
  if (exploreFocusPopup) {
    exploreFocusPopup.remove();
    exploreFocusPopup = null;
  }
  // Clicking the already-focused row toggles spotlight off
  if (exploreFocusedKey === key) {
    exploreFocusedKey = null;
    closeExploreElevationDrawer();
    renderExploreLayer();
    return;
  }
  const visible = getVisibleExploreFeatures();
  const idx = visible.findIndex((x) => x.properties.cache_key === key);
  const f = idx >= 0 ? visible[idx] : exploreFeatures.find((x) => x.properties.cache_key === key);
  if (!f || !exploreMap) return;

  exploreFocusedKey = key;
  renderExploreLayer();
  openExploreElevationDrawer(f);

  // Do NOT trigger a re-scan/renumber just because we zoomed to focus a trail from the list!
  exploreSuppressNextAutoScan = true;
  const bounds = _exploreFeatureBounds(f.geometry);
  if (bounds) {
    exploreMap.fitBounds(bounds, {
      padding: { top: 130, left: 70, right: 70, bottom: 90 },
      maxZoom: 15.2,
      duration: motionDuration(450),
    });
  } else {
    const mid = _exploreFeatureMidpoint(f.geometry);
    if (mid && mid.length >= 2) {
      exploreMap.easeTo({ center: [mid[0], mid[1]], zoom: Math.max(exploreMap.getZoom(), 13.8), duration: motionDuration(450) });
    }
  }

  const mid = _exploreFeatureMidpoint(f.geometry);
  if (mid && mid.length >= 2) {
    const p = f.properties;
    const num = _getStableExploreNum(key);
    const col = p.already_downloaded ? "#ff6b2b" : EXPLORE_PALETTE[(num - 1) % EXPLORE_PALETTE.length];
    const badgeHtml = num
      ? `<span style="display:inline-block;background:${col};color:${pillTextColor(col)};border-radius:10px;padding:0 6px;font-size:11px;font-weight:700;margin-right:5px;">#${num}</span>`
      : "";
    exploreFocusPopup = new maplibregl.Popup({ maxWidth: "330px", closeOnClick: false })
      .setLngLat([mid[0], mid[1]])
      .setHTML(
        `
        <div class="popup-title">${badgeHtml}${escapeHtml(p.name)} ${activityIconsHtml(p.activities, p.name)}</div>
        <div class="popup-loc">${escapeHtml(p.source_label)} • ${escapeHtml(p.state)}, ${escapeHtml(p.country)}</div>
        <div class="popup-stats">
          Distance: <b>${fmtDist(p.distance_km)}</b> (${escapeHtml(p.route_type)})${p.difficulty ? `<br/>Difficulty: ${difficultyBadgeHtml(p.difficulty)}` : ""}<br/>
          ${p.already_downloaded ? '<span class="status-tag tag-saved">Already in Library</span>' : '<span class="status-tag tag-new">Available</span>'}
        </div>
        <div class="popup-actions">
          ${
            p.already_downloaded
              ? `<button class="btn btn-sm" disabled title="Already in My Trails" data-save-key="${escapeHtml(key)}">✓ In My Trails</button>`
              : `<button class="btn btn-sm btn-primary" data-save-key="${escapeHtml(key)}" data-action="download-explore" data-key="${escapeHtml(key)}">+ Add to My Trails</button>`
          }
          <button class="btn btn-sm" data-action="preview-explore" data-key="${escapeHtml(key)}">🗺 Elev</button>
          <a class="btn btn-sm" href="${drivingDirectionsUrl(p.start_lat, p.start_lon)}" target="_blank" rel="noopener" style="text-decoration:none;">${STEERING_WHEEL_SVG} Drive</a>
        </div>
      `
      )
      .addTo(exploreMap);
    exploreFocusPopup.on("close", () => {
      if (exploreFocusedKey === key) {
        exploreFocusedKey = null;
        closeExploreElevationDrawer();
        renderExploreLayer();
      }
    });
  }
};

document.getElementById("btn-explore-sidebar-close").addEventListener("click", () => {
  document.getElementById("explore-sidebar").classList.add("hidden");
  document.getElementById("btn-explore-sidebar-open").classList.remove("hidden");
  if (exploreMap) setTimeout(() => exploreMap.resize(), 40);
});
document.getElementById("btn-explore-sidebar-open").addEventListener("click", () => {
  document.getElementById("explore-sidebar").classList.remove("hidden");
  document.getElementById("btn-explore-sidebar-open").classList.add("hidden");
  if (exploreMap) setTimeout(() => exploreMap.resize(), 40);
});

async function loadCachedInExploreView() {
  const info = exploreBboxInfo();
  if (!info || info.latSpan > 1.5 || info.lonSpan > 1.5) return;
  try {
    const res = await api(
      `/api/explore/cached?south=${info.south.toFixed(5)}&north=${info.north.toFixed(5)}&west=${info.west.toFixed(5)}&east=${info.east.toFixed(5)}&zoom=${info.zoom.toFixed(2)}`
    );
    if (res.count > 0) {
      exploreFeatures = res.geojson.features || [];
      renderExploreLayer();
      const truncNote = res.truncated
        ? `Showing ${res.count} of ${res.total} cached trail(s) — zoom in to see the rest`
        : `Showing ${res.count} cached trail(s)`;
      document.getElementById("explore-status-badge").textContent =
        `${truncNote} — click Refresh for live server scan`;
    }
  } catch {}
}

let exploreAutoScanTimer = null;
let exploreScanInFlight = false;
let exploreLastAutoBbox = "";
let exploreScanToken = 0;
let exploreAbortController = null;
const exploreActiveTiles = new Map();
let exploreScanAntsTimer = null;
let exploreScanAntsStep = 0;
const EXPLORE_ANTS_FRAMES = [
  [0, 0.5, 2.5, 2],
  [0, 1.5, 2.5, 1],
  [0.5, 2.5, 2, 0],
  [1.5, 2.5, 1, 0],
];

function _syncExploreScanAnts() {
  if (exploreActiveTiles.size > 0 && exploreMap && exploreMapLoaded) {
    if (!exploreScanAntsTimer) {
      exploreScanAntsTimer = setInterval(() => {
        if (!exploreMap || !exploreMapLoaded || exploreActiveTiles.size === 0) {
          clearInterval(exploreScanAntsTimer);
          exploreScanAntsTimer = null;
          return;
        }
        exploreScanAntsStep = (exploreScanAntsStep + 1) % EXPLORE_ANTS_FRAMES.length;
        try {
          exploreMap.setPaintProperty(
            "explore-scan-tiles-outline",
            "line-dasharray",
            EXPLORE_ANTS_FRAMES[exploreScanAntsStep]
          );
        } catch {}
      }, 110);
    }
  } else if (exploreScanAntsTimer) {
    clearInterval(exploreScanAntsTimer);
    exploreScanAntsTimer = null;
  }
}

function renderExploreActiveTiles() {
  if (!exploreMap || !exploreMapLoaded || !exploreMap.getSource("explore-scan-tiles")) return;
  const b = exploreMap.getBounds();
  const padLat = (b.getNorth() - b.getSouth()) * 0.012;
  const padLon = (b.getEast() - b.getWest()) * 0.012;
  const vS = b.getSouth() + padLat;
  const vN = b.getNorth() - padLat;
  const vW = b.getWest() + padLon;
  const vE = b.getEast() - padLon;

  const features = [];
  for (const ch of exploreActiveTiles.values()) {
    // Clamp to visible viewport so even when zoomed inside a single 0.08 deg tile,
    // its dotted scanning outline stays clearly visible on screen.
    const s = Math.max(ch.south, vS);
    const n = Math.min(ch.north, vN);
    const w = Math.max(ch.west, vW);
    const e = Math.min(ch.east, vE);
    if (n <= s || e <= w) continue;
    features.push({
      type: "Feature",
      properties: { tile_key: ch.tile_key, throttled: !!ch._throttled },
      geometry: {
        type: "Polygon",
        coordinates: [[
          [w, s],
          [e, s],
          [e, n],
          [w, n],
          [w, s],
        ]],
      },
    });
  }
  exploreMap.getSource("explore-scan-tiles").setData({
    type: "FeatureCollection",
    features,
  });
  _syncExploreScanAnts();
}

function _exploreBboxKey(info) {
  // Key on the 0.08-degree explore tile set actually planned (plus zoom
  // bucket for decimation), not raw bounds: rotate/pitch-only moveends
  // that don't change the tile set no longer retrigger a scan.
  const t = 0.08;
  return [
    Math.floor(info.south / t), Math.floor(info.west / t),
    Math.floor((info.north - 1e-9) / t), Math.floor((info.east - 1e-9) / t),
    Math.round(info.zoom),
  ].join(",");
}

function _setExploreChipsScanning(active) {
  const bar = document.getElementById("explore-chips");
  if (bar) bar.classList.toggle("scanning", !!active);
}

function cancelActiveExploreScan() {
  exploreScanToken++;
  if (exploreAbortController) {
    try {
      exploreAbortController.abort();
    } catch {}
    exploreAbortController = null;
  }
  if (exploreActiveTiles.size > 0) {
    exploreActiveTiles.clear();
    renderExploreActiveTiles();
  }
  if (exploreScanInFlight) {
    exploreScanInFlight = false;
    _setExploreChipsScanning(false);
    bgTaskEnd("explore");
    updateExploreScanButton();
  }
}

async function refreshExploreClusterPoints() {
  if (!exploreMap || !exploreMapLoaded || !exploreMap.getSource("explore-cluster-pts")) return;
  try {
    const b = exploreMap.getBounds();
    const padLon = (b.getEast() - b.getWest()) * 0.5;
    const padLat = (b.getNorth() - b.getSouth()) * 0.5;
    const qs = new URLSearchParams({
      south: String(b.getSouth() - padLat),
      north: String(b.getNorth() + padLat),
      west: String(b.getWest() - padLon),
      east: String(b.getEast() + padLon),
    });
    const res = await api(`/api/explore/clusters?${qs.toString()}`);
    if (res?.geojson && exploreMap.getSource("explore-cluster-pts")) {
      exploreMap.getSource("explore-cluster-pts").setData(res.geojson);
    }
  } catch {}
}

function scheduleExploreAutoScan() {
  if (exploreAutoScanTimer) {
    clearTimeout(exploreAutoScanTimer);
    exploreAutoScanTimer = null;
  }
  const info = exploreBboxInfo();
  const badge = document.getElementById("explore-status-badge");
  if (!info || !info.ok) {
    if (badge && info) {
      badge.textContent = `Zoom in closer to auto-scan trails (zoom ${info.zoom.toFixed(1)} / 9.5+)`;
    }
    return;
  }
  const key = _exploreBboxKey(info);
  if (key === exploreLastAutoBbox) return;
  if (badge) badge.textContent = "⏳ Auto-scanning visible area...";
  exploreAutoScanTimer = setTimeout(() => {
    exploreAutoScanTimer = null;
    const nowInfo = exploreBboxInfo();
    if (!nowInfo || !nowInfo.ok) return;
    exploreLastAutoBbox = _exploreBboxKey(nowInfo);
    runExploreScan(false);
  }, 850);
}

async function runExploreScan(refresh = false) {
  const info = exploreBboxInfo();
  if (!info || !info.ok) {
    toast("Zoom in closer before scanning this area.", "warn");
    return;
  }
  if (exploreAbortController) {
    try {
      exploreAbortController.abort();
    } catch {}
  }
  const abortCtrl = new AbortController();
  exploreAbortController = abortCtrl;
  const { signal } = abortCtrl;

  const myToken = ++exploreScanToken;
  exploreScanInFlight = true;
  _setExploreChipsScanning(true);
  exploreLastAutoBbox = _exploreBboxKey(info);
  const scanBtn = document.getElementById("btn-explore-scan");
  const refBtn = document.getElementById("btn-explore-refresh");
  const badge = document.getElementById("explore-status-badge");

  scanBtn.disabled = true;
  refBtn.disabled = true;
  scanBtn.textContent = "⏳ Checking cache...";
  badge.textContent = "⏳ Checking local tile cache...";
  // Singleton task: clear any superseded scan's entry so refs never leaks
  // when an earlier scan skips bgTaskEnd() because myToken !== exploreScanToken.
  bgTasks.delete("explore");
  bgTaskStart("explore", "Explore: checking cached tiles...", () => {
    cancelActiveExploreScan();
    if (badge) badge.textContent = "Scan stopped — pan/zoom or click Scan to search again";
    toast("Stopped Explore background scan");
  });

  const mergedByKey = new Map();
  let allFromCache = true;
  const aggSources = {};
  const throttledSet = new Set();
  let truncationNote = "";

  try {
    // Step 1 (parallel): tiles-only plan (fast) + cached geometry bundle
    // (decimated by zoom, response-cached server-side). Scanning missing
    // tiles starts as soon as the plan lands — it no longer waits for a
    // full-geometry rebuild of every cached trail in view.
    const bboxQs =
      `south=${info.south.toFixed(5)}&north=${info.north.toFixed(5)}` +
      `&west=${info.west.toFixed(5)}&east=${info.east.toFixed(5)}`;
    const cachedPromise = api(
      `/api/explore/cached?${bboxQs}&zoom=${info.zoom.toFixed(2)}`,
      { signal }
    )
      .then((res) => {
        if (myToken !== exploreScanToken) return;
        for (const f of res.geojson?.features || []) {
          const k = f.properties?.cache_key;
          if (k && !mergedByKey.has(k)) mergedByKey.set(k, f);
        }
        if (res.truncated) {
          truncationNote = ` • showing ${res.count} of ${res.total} cached — zoom in for the rest`;
        }
        exploreFeatures = [...mergedByKey.values()];
        renderExploreLayer();
      })
      .catch(() => {});
    const plan = await api(`/api/explore/plan?${bboxQs}&refresh=${refresh}`, { signal });
    if (myToken !== exploreScanToken) return;

    const missingTiles = (plan.tiles || []).filter((t) => !t.cached);
    if (missingTiles.length === 0) {
      bgTaskUpdate("explore", "Explore: loading cached trails...");
    }
    const totalTiles = (plan.tiles || []).length;
    const cachedTiles = plan.cached_tiles || 0;

    if (missingTiles.length > 0) {
      allFromCache = false;
      const concurrency = Math.min(3, missingTiles.length);
      let nextIdx = 0;
      let doneCount = 0;

      scanBtn.textContent =
        missingTiles.length > 1
          ? `⏳ Scanning ${missingTiles.length} tile${missingTiles.length === 1 ? "" : "s"}...`
          : "⏳ Scanning GIS sources...";
      badge.textContent =
        cachedTiles > 0
          ? `⏳ ${cachedTiles}/${totalTiles} tiles cached • scanning ${missingTiles.length} new tile(s) (${concurrency} parallel)...`
          : `⏳ Scanning ${missingTiles.length} tile(s) (${concurrency} parallel, center outward)...`;
      bgTaskUpdate(
        "explore",
        `Explore: 0/${missingTiles.length} new tiles (${mergedByKey.size} cached trails)`
      );

      const activeTileProgress = new Map(); // tile_key -> { done, total, lastSource, doneNames }

      const updateStreamProgressUI = () => {
        if (myToken !== exploreScanToken || signal.aborted) return;
        let srcDone = 0;
        let srcTotal = 0;
        const recentLabels = [];
        for (const p of activeTileProgress.values()) {
          srcDone += p.done || 0;
          srcTotal += p.total || 0;
          if (p.lastSource) recentLabels.push(p.lastSource);
        }
        const shortSrc = (s) => (s === "OpenStreetMap" ? "OSM" : s);
        const srcHint =
          srcTotal > 0
            ? ` • ${srcDone}/${srcTotal} sources${recentLabels.length ? ` (${shortSrc(recentLabels[recentLabels.length - 1])} ✓)` : ""}`
            : "";
        if (missingTiles.length === 1) {
          const only = [...activeTileProgress.values()][0];
          const doneList = only && only.doneNames.length
            ? ` (${only.doneNames.map(shortSrc).join(", ")} ✓)`
            : "";
          badge.textContent = `⏳ Tile 1/1${only && only.total ? ` • ${only.done}/${only.total} sources${doneList}` : ""} • ${mergedByKey.size} trail(s) found...`;
          bgTaskUpdate(
            "explore",
            `Explore: ${only && only.total ? `${only.done}/${only.total} sources` : "scanning"} (${mergedByKey.size} trails)`
          );
        } else {
          badge.textContent = `⏳ Tiles ${doneCount}/${missingTiles.length}${srcHint} • ${mergedByKey.size} trail(s) found...`;
          bgTaskUpdate(
            "explore",
            `Explore: ${doneCount}/${missingTiles.length} tiles${srcTotal > 0 ? ` (${srcDone}/${srcTotal} src)` : ""} • ${mergedByKey.size} trails`
          );
        }
      };

      const mergeChunkFeatures = (features) => {
        let addedAny = false;
        for (const f of features || []) {
          const k = f.properties?.cache_key;
          if (k && !mergedByKey.has(k)) addedAny = true;
          if (k) mergedByKey.set(k, f);
        }
        if (addedAny) {
          exploreFeatures = [...mergedByKey.values()];
          scheduleRenderExploreLayer();
        }
        return addedAny;
      };

      const worker = async () => {
        while (true) {
          if (myToken !== exploreScanToken || signal.aborted) return;
          const idx = nextIdx++;
          if (idx >= missingTiles.length) return;
          const ch = missingTiles[idx];
          exploreActiveTiles.set(ch.tile_key, ch);
          activeTileProgress.set(ch.tile_key, { done: 0, total: 0, lastSource: "", doneNames: [] });
          renderExploreActiveTiles();
          let wasThrottled = false;
          try {
            const url = `/api/explore/bbox/stream?south=${ch.south.toFixed(5)}&north=${ch.north.toFixed(5)}&west=${ch.west.toFixed(5)}&east=${ch.east.toFixed(5)}&tile_key=${encodeURIComponent(ch.tile_key)}&refresh=${refresh}&zoom=${info.zoom.toFixed(2)}`;
            await authReady;
            const resp = await fetch(url, { signal });
            if (!resp.ok) {
              throw new Error(`HTTP ${resp.status}`);
            }
            const reader = resp.body ? resp.body.getReader() : null;
            if (!reader) {
              throw new Error("Streaming not supported");
            }
            const decoder = new TextDecoder();
            let buf = "";
            while (true) {
              const { value, done } = await reader.read();
              if (done) break;
              if (myToken !== exploreScanToken || signal.aborted) {
                try { reader.cancel(); } catch {}
                return;
              }
              buf += decoder.decode(value, { stream: true });
              let nlIdx;
              while ((nlIdx = buf.indexOf("\n")) !== -1) {
                const line = buf.slice(0, nlIdx).trim();
                buf = buf.slice(nlIdx + 1);
                if (!line) continue;
                let evt;
                try { evt = JSON.parse(line); } catch { continue; }
                if (evt.event === "start") {
                  const p = activeTileProgress.get(ch.tile_key);
                  if (p) p.total = evt.total_sources || 0;
                  updateStreamProgressUI();
                } else if (evt.event === "source") {
                  const p = activeTileProgress.get(ch.tile_key);
                  if (p) {
                    p.done = evt.done_sources || (p.done + 1);
                    p.total = evt.total_sources || p.total;
                    p.lastSource = evt.source || "";
                    if (evt.source && !p.doneNames.includes(evt.source)) {
                      p.doneNames.push(evt.source);
                    }
                  }
                  if (evt.source) {
                    aggSources[evt.source] = (aggSources[evt.source] || 0) + (evt.count || 0);
                  }
                  if (evt.throttled) {
                    wasThrottled = true;
                    throttledSet.add(evt.throttled);
                  }
                  mergeChunkFeatures(evt.geojson?.features);
                  updateStreamProgressUI();
                } else if (evt.event === "done") {
                  if (evt.from_cache && evt.geojson?.features) {
                    mergeChunkFeatures(evt.geojson.features);
                  }
                  for (const ts of evt.throttled_sources || []) {
                    wasThrottled = true;
                    throttledSet.add(ts);
                  }
                } else if (evt.event === "error") {
                  throw new Error(evt.detail || "Explore stream error");
                }
              }
            }
          } finally {
            activeTileProgress.delete(ch.tile_key);
            if (wasThrottled && myToken === exploreScanToken && !signal.aborted) {
              exploreActiveTiles.set(ch.tile_key, { ...ch, _throttled: true });
              renderExploreActiveTiles();
              setTimeout(() => {
                const cur = exploreActiveTiles.get(ch.tile_key);
                if (cur && cur._throttled) {
                  exploreActiveTiles.delete(ch.tile_key);
                  renderExploreActiveTiles();
                }
              }, 1800);
            } else {
              exploreActiveTiles.delete(ch.tile_key);
              renderExploreActiveTiles();
            }
          }
          if (myToken !== exploreScanToken || signal.aborted) return;
          doneCount++;
          if (doneCount === missingTiles.length) {
            exploreFeatures = [...mergedByKey.values()];
            renderExploreLayer();
          }
          updateStreamProgressUI();
        }
      };

      await Promise.all(Array.from({ length: concurrency }, () => worker()));
    }
    await cachedPromise;

    if (myToken !== exploreScanToken) return;
    if (exploreFeatures.length === 0) {
      badge.textContent = allFromCache
        ? "No public trails in this cached area — pan/zoom or click ↻ Refresh"
        : "No public trails found in this view — pan/zoom or click ↻ Refresh";
    } else if (allFromCache) {
      badge.textContent = `Showing ${exploreFeatures.length} trail(s) from local cache${truncationNote} (click ↻ Refresh to re-scan)`;
    } else {
      const parts = Object.entries(aggSources)
        .filter(([, cnt]) => cnt > 0)
        .map(([k, cnt]) => `${k}: ${cnt}`);
      const cacheNote = cachedTiles > 0 ? ` • ${cachedTiles} tile(s) from cache` : "";
      const throttleNote =
        throttledSet.size > 0 ? ` • ⚠ Throttled: ${[...throttledSet].join(", ")}` : "";
      badge.textContent = `Found ${exploreFeatures.length} trail(s) (${parts.join(", ") || "cached"}${cacheNote})${throttleNote}${truncationNote}`;
      if (throttledSet.size > 0) {
        toast(`Rate-limited / blocked by: ${[...throttledSet].join(", ")} (auto-paused briefly)`, "warn");
      }
      refreshExploreClusterPoints();
      refreshCacheCountBadge();
    }
  } catch (err) {
    if (err?.name === "AbortError" || myToken !== exploreScanToken) return;
    toast(`Explore failed: ${err.message}`, "err");
    badge.textContent = `Scan failed: ${err.message}`;
  } finally {
    if (myToken === exploreScanToken) {
      exploreScanInFlight = false;
      _setExploreChipsScanning(false);
      if (exploreAbortController === abortCtrl) exploreAbortController = null;
      let removedNonThrottled = false;
      for (const [k, v] of exploreActiveTiles.entries()) {
        if (!v._throttled) {
          exploreActiveTiles.delete(k);
          removedNonThrottled = true;
        }
      }
      if (removedNonThrottled) renderExploreActiveTiles();
      bgTaskEnd("explore");
      updateExploreScanButton();
    }
  }
}

const _exploreSaveInFlight = new Set();
window.downloadExploreSingle = async (key, btnEl = null) => {
  if (_exploreSaveInFlight.has(key)) return;
  const f = exploreFeatures.find((x) => x.properties.cache_key === key);
  if (!f) return;
  const p = f.properties;
  if (p.already_downloaded || p.source === "library") {
    toast(`'${p.name}' is already in My Trails.`);
    return;
  }
  _exploreSaveInFlight.add(key);
  const origHtml = btnEl ? btnEl.innerHTML : null;
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = btnEl.textContent.trim() === "⬇" ? "⏳" : "⏳ Saving...";
  }
  try {
    const res = await api("/api/downloads/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: [{ source: p.source, source_id: p.source_id, name: p.name, url: p.url || "" }],
      }),
    });
    toast(res.added
      ? `Saving '${p.name}' to My Trails in the background...`
      : `'${p.name}' is already in My Trails or queued`);
    renderQueueStatus(res.status);
  } catch (err) {
    toast(err.message, "err");
  } finally {
    _exploreSaveInFlight.delete(key);
    if (btnEl && origHtml != null && document.contains(btnEl)) {
      btnEl.disabled = false;
      btnEl.innerHTML = origHtml;
    }
  }
};

window.previewExploreTrail = (key) => {
  const f = exploreFeatures.find((x) => x.properties.cache_key === key);
  if (!f) return;
  const p = f.properties;
  // Temporarily inject into prefetchResults if not already present so previewSearchResult can reuse it
  if (!state.prefetchResults.some((r) => itemKey(r) === key)) {
    state.prefetchResults.push({
      source: p.source,
      source_id: p.source_id,
      name: p.name,
      url: p.url || "",
    });
  }
  window.previewSearchResult(key);
};

function attachExploreBoxZoom(map) {
  const container = map.getContainer();
  let start = null;
  let rectEl = null;
  const btn = document.getElementById("btn-explore-box-zoom");

  const setMode = (on) => {
    exploreIsBoxZoom = on;
    btn.classList.toggle("active", on);
    map.getCanvas().style.cursor = on ? "crosshair" : "";
    if (on) map.dragPan.disable();
    else map.dragPan.enable();
  };

  btn.addEventListener("click", () => {
    setMode(!exploreIsBoxZoom);
    if (exploreIsBoxZoom) toast("Drag a box over any region on the globe to zoom in.");
  });

  container.addEventListener("mousedown", (e) => {
    if (!exploreIsBoxZoom || e.button !== 0) return;
    e.preventDefault();
    const r = container.getBoundingClientRect();
    start = { x: e.clientX - r.left, y: e.clientY - r.top };
    if (rectEl) rectEl.remove();
    rectEl = document.createElement("div");
    rectEl.className = "box-zoom-rect";
    container.appendChild(rectEl);
  });

  window.addEventListener("mousemove", (e) => {
    if (!start || !rectEl) return;
    const r = container.getBoundingClientRect();
    const cx = Math.max(0, Math.min(r.width, e.clientX - r.left));
    const cy = Math.max(0, Math.min(r.height, e.clientY - r.top));
    rectEl.style.left = `${Math.min(start.x, cx)}px`;
    rectEl.style.top = `${Math.min(start.y, cy)}px`;
    rectEl.style.width = `${Math.abs(cx - start.x)}px`;
    rectEl.style.height = `${Math.abs(cy - start.y)}px`;
  });

  window.addEventListener("mouseup", (e) => {
    if (!start || !rectEl) return;
    const r = container.getBoundingClientRect();
    const ex = Math.max(0, Math.min(r.width, e.clientX - r.left));
    const ey = Math.max(0, Math.min(r.height, e.clientY - r.top));
    const p1 = [Math.min(start.x, ex), Math.min(start.y, ey)];
    const p2 = [Math.max(start.x, ex), Math.max(start.y, ey)];
    const dx = Math.abs(ex - start.x);
    const dy = Math.abs(ey - start.y);
    rectEl.remove();
    rectEl = null;
    start = null;
    if (dx > 12 && dy > 12) {
      const nw = map.unproject(p1);
      const se = map.unproject(p2);
      if (nw && se) {
        map.fitBounds(
          [[Math.min(nw.lng, se.lng), Math.min(nw.lat, se.lat)], [Math.max(nw.lng, se.lng), Math.max(nw.lat, se.lat)]],
          { padding: 24, duration: motionDuration(700) }
        );
      }
    }
    setMode(false);
  });
}

function ensureExploreMap() {
  if (!MAPLIBRE_AVAILABLE) { showMapUnavailable("explore-map"); return; }
  if (exploreMap) return;
  let initCenter = [-111.48, 33.46];
  let initZoom = 4.6;
  let initPitch = 0;
  let initBearing = 0;
  let usedSavedView = false;
  if (pendingExploreJump) {
    initCenter = [pendingExploreJump.lon, pendingExploreJump.lat];
    initZoom = pendingExploreJump.zoom;
  } else if (
    restoredExploreView &&
    Array.isArray(restoredExploreView.center) &&
    restoredExploreView.center.length === 2 &&
    Number.isFinite(Number(restoredExploreView.center[0])) &&
    Number.isFinite(Number(restoredExploreView.center[1]))
  ) {
    initCenter = [Number(restoredExploreView.center[0]), Number(restoredExploreView.center[1])];
    initZoom = Number.isFinite(Number(restoredExploreView.zoom)) ? Number(restoredExploreView.zoom) : 11.5;
    initPitch = Number.isFinite(Number(restoredExploreView.pitch)) ? Number(restoredExploreView.pitch) : 0;
    initBearing = Number.isFinite(Number(restoredExploreView.bearing)) ? Number(restoredExploreView.bearing) : 0;
    usedSavedView = true;
  } else if (state.map && state.mapLoaded && state.map.getZoom() >= 5) {
    const c = state.map.getCenter();
    initCenter = [c.lng, c.lat];
    initZoom = Math.min(11.5, Math.max(6.5, state.map.getZoom() - 1.5));
  }
  const initProjection =
    usedSavedView && typeof restoredExploreView.isGlobe === "boolean"
      ? (restoredExploreView.isGlobe ? "globe" : "mercator")
      : (initZoom < 7 ? "globe" : "mercator");
  const initBasemap =
    usedSavedView && ["topo", "satellite", "osm"].includes(restoredExploreView.basemap)
      ? restoredExploreView.basemap
      : "topo";
  exploreMap = new maplibregl.Map({
    container: "explore-map",
    style: {
      version: 8,
      glyphs: "/static/vendor/fonts/{fontstack}/{range}.pbf",
      projection: { type: initProjection },
      sources: {
        topo: {
          type: "raster",
          tiles: ["/api/tiles/opentopo/{z}/{x}/{y}.png"],
          tileSize: 256,
          maxzoom: 17,
          attribution: "© OpenTopoMap • © OpenStreetMap",
        },
        satellite: {
          type: "raster",
          tiles: [
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          ],
          tileSize: 256,
          maxzoom: 18,
          attribution: "Tiles © Esri",
        },
        osm: {
          type: "raster",
          tiles: ["/api/tiles/osm/{z}/{x}/{y}.png"],
          tileSize: 256,
          maxzoom: 19,
          attribution: "© OpenStreetMap",
        },
      },
      layers: [
        { id: "e-topo", type: "raster", source: "topo", layout: { visibility: initBasemap === "topo" ? "visible" : "none" }, paint: { "raster-fade-duration": 0 } },
        { id: "e-satellite", type: "raster", source: "satellite", layout: { visibility: initBasemap === "satellite" ? "visible" : "none" }, paint: { "raster-fade-duration": 0 } },
        { id: "e-osm", type: "raster", source: "osm", layout: { visibility: initBasemap === "osm" ? "visible" : "none" }, paint: { "raster-fade-duration": 0 } },
      ],
    },
    center: initCenter,
    zoom: initZoom,
    pitch: initPitch,
    bearing: initBearing,
  });
  if (usedSavedView) {
    document.querySelectorAll("#explore-basemap-switcher .map-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.layer === initBasemap);
    });
  }

  exploreMap.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), "top-right");
  tuneMapScrollZoom(exploreMap);

  exploreMap.on("load", () => {
    exploreMapLoaded = true;
    // Use fast flat mercator when zoomed into a local region to prevent globe tessellation stalls
    exploreIsGlobe =
      usedSavedView && typeof restoredExploreView?.isGlobe === "boolean"
        ? restoredExploreView.isGlobe
        : exploreMap.getZoom() < 7;
    const projBtn = document.getElementById("btn-explore-projection");
    if (projBtn) projBtn.textContent = exploreIsGlobe ? "3D Globe" : "Flat Map";
    try {
      exploreMap.setProjection({ type: exploreIsGlobe ? "globe" : "mercator" });
    } catch {}

    exploreMap.addSource("explore-terrain-dem", {
      type: "raster-dem",
      tiles: ["/api/tiles/terrarium/{z}/{x}/{y}.png"],
      tileSize: 256,
      maxzoom: 15,
      encoding: "terrarium",
    });

    exploreMap.addSource("explore-lines", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });

    // Zoomed-out cluster circles showing total cached + My Library trails per region
    exploreMap.addSource("explore-cluster-pts", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
      cluster: true,
      clusterMaxZoom: 9,
      clusterRadius: 48,
    });

    exploreMap.addLayer({
      id: "explore-clusters",
      type: "circle",
      source: "explore-cluster-pts",
      maxzoom: 9.8,
      filter: ["has", "point_count"],
      paint: {
        "circle-color": [
          "step",
          ["get", "point_count"],
          "#22c55e",
          15,
          "#38bdf8",
          50,
          "#fb923c",
        ],
        "circle-radius": [
          "step",
          ["get", "point_count"],
          16,
          15,
          20,
          50,
          25,
        ],
        "circle-stroke-width": 2.5,
        "circle-stroke-color": "#ffffff",
        "circle-opacity": 0.92,
      },
    });

    exploreMap.addLayer({
      id: "explore-cluster-count",
      type: "symbol",
      source: "explore-cluster-pts",
      maxzoom: 9.8,
      filter: ["has", "point_count"],
      layout: {
        "text-field": "{point_count_abbreviated}",
        "text-font": ["Noto Sans Regular"],
        "text-size": 12,
        "text-allow-overlap": true,
      },
      paint: {
        "text-color": "#0b1116",
      },
    });

    exploreMap.addLayer({
      id: "explore-cluster-single",
      type: "circle",
      source: "explore-cluster-pts",
      maxzoom: 9.8,
      filter: ["!", ["has", "point_count"]],
      paint: {
        "circle-color": ["match", ["get", "kind"], "library", "#ff6b2b", "#22c55e"],
        "circle-radius": 6.5,
        "circle-stroke-width": 2,
        "circle-stroke-color": "#ffffff",
      },
    });

    // Generous 16px hit box so the entire cluster circle & number are easily clickable even in 3D Globe projection
    exploreMap.on("click", async (e) => {
      if (exploreIsBoxZoom) return;
      if (exploreMap.getZoom() >= 9.8) return;
      const pad = 16;
      const box = [
        [e.point.x - pad, e.point.y - pad],
        [e.point.x + pad, e.point.y + pad],
      ];
      const hits = exploreMap.queryRenderedFeatures(box, {
        layers: ["explore-clusters", "explore-cluster-count", "explore-cluster-single"],
      });
      if (!hits.length) return;
      const f = hits[0];
      const coords = f.geometry.coordinates;
      const cid = f.properties?.cluster_id;
      if (cid != null) {
        try {
          const expZoom = await exploreMap.getSource("explore-cluster-pts").getClusterExpansionZoom(cid);
          const targetZoom = Math.min(12.2, Math.max(expZoom + 1.0, exploreMap.getZoom() + 2.5));
          exploreMap.easeTo({ center: coords, zoom: targetZoom, duration: motionDuration(500) });
        } catch {
          exploreMap.easeTo({ center: coords, zoom: Math.min(12.2, exploreMap.getZoom() + 2.5), duration: motionDuration(500) });
        }
      } else {
        exploreMap.easeTo({ center: coords, zoom: 12.2, duration: motionDuration(500) });
      }
    });

    ["explore-clusters", "explore-cluster-count", "explore-cluster-single"].forEach((lid) => {
      exploreMap.on("mouseenter", lid, () => {
        exploreMap.getCanvas().style.cursor = "pointer";
      });
      exploreMap.on("mouseleave", lid, () => {
        exploreMap.getCanvas().style.cursor = exploreIsBoxZoom ? "crosshair" : "";
      });
    });

    refreshExploreClusterPoints();

    exploreMap.addLayer({
      id: "explore-lines-casing",
      type: "line",
      source: "explore-lines",
      layout: {
        "line-join": "round",
        "line-cap": "round",
        "line-sort-key": ["case", ["get", "_focused"], 20, 0],
      },
      paint: {
        "line-color": ["case", ["get", "_focused"], "#ffffff", "#0b1116"],
        "line-width": ["case", ["get", "_focused"], 9.0, ["get", "_dimmed"], 2.4, 4.2],
        "line-opacity": ["case", ["get", "_focused"], 0.95, ["get", "_dimmed"], 0.22, 0.72],
      },
    });

    exploreMap.addLayer({
      id: "explore-lines-main",
      type: "line",
      source: "explore-lines",
      layout: {
        "line-join": "round",
        "line-cap": "round",
        "line-sort-key": ["case", ["get", "_focused"], 20, 0],
      },
      paint: {
        "line-color": [
          "case",
          ["get", "_focused"],
          "#ff2e97",
          ["coalesce", ["get", "_color"], "#38bdf8"],
        ],
        "line-width": ["case", ["get", "_focused"], 5.0, ["get", "_dimmed"], 1.8, 2.4],
        "line-opacity": ["case", ["get", "_focused"], 1.0, ["get", "_dimmed"], 0.25, 0.95],
      },
    });

    exploreMap.addSource("explore-scan-tiles", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    exploreMap.addLayer({
      id: "explore-scan-tiles-fill",
      type: "fill",
      source: "explore-scan-tiles",
      paint: {
        "fill-color": ["case", ["get", "throttled"], "#ef4444", "#facc15"],
        "fill-opacity": ["case", ["get", "throttled"], 0.16, 0.11],
      },
    });
    exploreMap.addLayer({
      id: "explore-scan-tiles-casing",
      type: "line",
      source: "explore-scan-tiles",
      paint: {
        "line-color": "#0b1116",
        "line-width": 4.0,
        "line-opacity": 0.65,
      },
    });
    exploreMap.addLayer({
      id: "explore-scan-tiles-outline",
      type: "line",
      source: "explore-scan-tiles",
      paint: {
        "line-color": ["case", ["get", "throttled"], "#ef4444", "#facc15"],
        "line-width": 2.4,
        "line-opacity": 0.95,
        "line-dasharray": [2, 2],
      },
    });

    exploreMap.addSource("explore-badges", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });

    exploreMap.addLayer({
      id: "explore-badges-circle",
      type: "circle",
      source: "explore-badges",
      paint: {
        "circle-radius": ["case", ["get", "_focused"], 14.0, ["get", "_dimmed"], 7.0, 9.5],
        "circle-color": [
          "case",
          ["get", "_focused"],
          "#ff2e97",
          ["coalesce", ["get", "_color"], "#38bdf8"],
        ],
        "circle-opacity": ["case", ["get", "_dimmed"], 0.3, 1.0],
        "circle-stroke-width": ["case", ["get", "_focused"], 3, 2],
        "circle-stroke-color": ["case", ["get", "_focused"], "#ffffff", "#0b1116"],
      },
    });

    exploreMap.addLayer({
      id: "explore-badges-label",
      type: "symbol",
      source: "explore-badges",
      layout: {
        "text-field": ["to-string", ["get", "_num"]],
        "text-font": ["Noto Sans Regular"],
        "text-size": 10.5,
        "text-allow-overlap": false,
      },
      paint: {
        "text-color": "#000000",
        "text-halo-color": "rgba(255,255,255,0.55)",
        "text-halo-width": 0.6,
      },
    });

    exploreMap.addSource("explore-elev-hover-dot", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    exploreMap.addLayer({
      id: "explore-elev-hover-dot-layer",
      type: "circle",
      source: "explore-elev-hover-dot",
      paint: {
        "circle-color": "#38bdf8",
        "circle-radius": 8,
        "circle-stroke-width": 3,
        "circle-stroke-color": "#ffffff",
      },
    });

    const hoverPop = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 12, maxWidth: "300px" });
    let lastExploreHoverKey = null;
    const showExploreHover = (e) => {
      exploreMap.getCanvas().style.cursor = "pointer";
      const f = e.features?.[0];
      if (!f) return;
      const p = f.properties;
      hoverPop.setLngLat(e.lngLat);
      if (p.cache_key === lastExploreHoverKey && hoverPop.isOpen()) return;
      lastExploreHoverKey = p.cache_key;
      let acts = p.activities;
      if (typeof acts === "string") {
        try { acts = JSON.parse(acts); } catch { acts = []; }
      }
      const badgeColor = p._color || "#38bdf8";
      const badgeHtml = p._num
        ? `<span style="display:inline-block;background:${badgeColor};color:${pillTextColor(badgeColor)};border-radius:10px;padding:0 6px;font-size:11px;font-weight:700;margin-right:5px;">#${p._num}</span>`
        : "";
      hoverPop
        .setHTML(
          `
          <div class="popup-title" style="font-size:13px;margin-bottom:2px;">${badgeHtml}${escapeHtml(p.name)} ${activityIconsHtml(p.activities, p.name)}</div>
          <div class="popup-loc" style="margin-bottom:4px;">${escapeHtml(p.source_label)} • ${escapeHtml(p.route_type)}</div>
          <div class="popup-stats" style="margin-bottom:2px;">
            <b>${fmtDist(p.distance_km)}</b>${p.surface ? ` • ${escapeHtml(p.surface)}` : ""}${p.difficulty ? `<br/>${difficultyBadgeHtml(p.difficulty)}` : ""}<br/>
            ${Array.isArray(acts) && acts.length ? escapeHtml(acts.join(", ")) : ""}
          </div>
          <div class="muted" style="font-size:11px;">Click to highlight, preview elevation, or add to My Trails</div>
        `
        )
        .addTo(exploreMap);
    };
    const clearExploreHover = () => {
      lastExploreHoverKey = null;
      exploreMap.getCanvas().style.cursor = exploreIsBoxZoom ? "crosshair" : "";
      hoverPop.remove();
    };
    exploreMap.on("mousemove", "explore-lines-main", showExploreHover);
    exploreMap.on("mousemove", "explore-badges-circle", showExploreHover);
    exploreMap.on("mousemove", "explore-badges-label", showExploreHover);
    exploreMap.on("mouseleave", "explore-lines-main", clearExploreHover);
    exploreMap.on("mouseleave", "explore-badges-circle", clearExploreHover);
    exploreMap.on("mouseleave", "explore-badges-label", clearExploreHover);

    const openExploreFeaturePopup = (f, lngLat) => {
      hoverPop.remove();
      if (!f) return;
      const p = f.properties;
      const key = p.cache_key;
      if (exploreFocusPopup) {
        exploreFocusPopup.remove();
        exploreFocusPopup = null;
      }
      exploreFocusedKey = key;
      renderExploreLayer();
      const fullFeat = exploreFeatures.find((x) => x.properties.cache_key === key) || f;
      openExploreElevationDrawer(fullFeat);
      const listRow = document.querySelector(`#explore-trail-list .explore-trail-row[data-explore-key="${CSS.escape(key)}"]`);
      if (listRow) listRow.scrollIntoView({ behavior: "smooth", block: "nearest" });

      const badgeColor = p._color || "#38bdf8";
      const badgeHtml = p._num
        ? `<span style="display:inline-block;background:${badgeColor};color:${pillTextColor(badgeColor)};border-radius:10px;padding:0 6px;font-size:11px;font-weight:700;margin-right:5px;">#${p._num}</span>`
        : "";
      exploreFocusPopup = new maplibregl.Popup({ maxWidth: "330px" })
        .setLngLat(lngLat)
        .setHTML(
          `
          <div class="popup-title">${badgeHtml}${escapeHtml(p.name)} ${activityIconsHtml(p.activities, p.name)}</div>
          <div class="popup-loc">${escapeHtml(p.source_label)} • ${escapeHtml(p.state)}, ${escapeHtml(p.country)}</div>
          <div class="popup-stats">
            Distance: <b>${fmtDist(p.distance_km)}</b> (${escapeHtml(p.route_type)})${p.difficulty ? `<br/>Difficulty: ${difficultyBadgeHtml(p.difficulty)}` : ""}<br/>
            ${p.already_downloaded ? '<span class="status-tag tag-saved">Already in Library</span>' : '<span class="status-tag tag-new">Available</span>'}
          </div>
          <div class="popup-actions">
            ${
              p.already_downloaded
                ? `<button class="btn btn-sm" disabled title="Already in My Trails" data-save-key="${escapeHtml(key)}">✓ In My Trails</button>`
                : `<button class="btn btn-sm btn-primary" data-save-key="${escapeHtml(key)}" data-action="download-explore" data-key="${escapeHtml(key)}">+ Add to My Trails</button>`
            }
            <button class="btn btn-sm" data-action="preview-explore" data-key="${escapeHtml(key)}">🗺 Elev</button>
            <a class="btn btn-sm" href="${drivingDirectionsUrl(p.start_lat, p.start_lon)}" target="_blank" rel="noopener" style="text-decoration:none;">${STEERING_WHEEL_SVG} Drive</a>
            ${globeButtonHtml(p.name, p.state, p.activities)}
          </div>
        `
        )
        .addTo(exploreMap);
      exploreFocusPopup.on("close", () => {
        if (exploreFocusedKey === key) {
          exploreFocusedKey = null;
          renderExploreLayer();
        }
      });
    };

    // Generous hit-boxes for numbered trail badges (±14px) and trail lines (±8px)
    exploreMap.on("click", (e) => {
      if (exploreIsBoxZoom) return;
      const bPad = 14;
      const badgeHits = exploreMap.queryRenderedFeatures(
        [[e.point.x - bPad, e.point.y - bPad], [e.point.x + bPad, e.point.y + bPad]],
        { layers: ["explore-badges-circle", "explore-badges-label"] }
      );
      if (badgeHits.length) {
        openExploreFeaturePopup(badgeHits[0], e.lngLat);
        return;
      }
      const lPad = 8;
      const lineHits = exploreMap.queryRenderedFeatures(
        [[e.point.x - lPad, e.point.y - lPad], [e.point.x + lPad, e.point.y + lPad]],
        { layers: ["explore-lines-main"] }
      );
      if (lineHits.length) {
        openExploreFeaturePopup(lineHits[0], e.lngLat);
        return;
      }
      // Clicked away from any trail -> clear highlight, popup & elevation drawer
      if (exploreFocusedKey || exploreElevActiveKey) {
        exploreFocusedKey = null;
        if (exploreFocusPopup) {
          exploreFocusPopup.remove();
          exploreFocusPopup = null;
        }
        closeExploreElevationDrawer();
        renderExploreLayer();
      }
    });

    exploreMap.on("moveend", () => {
      updateExploreScanButton();
      if (exploreSuppressNextAutoScan) {
        exploreSuppressNextAutoScan = false;
        const infoNow = exploreBboxInfo();
        if (infoNow) exploreLastAutoBbox = _exploreBboxKey(infoNow);
      } else {
        const info = exploreBboxInfo();
        if (info && info.ok) {
          scheduleExploreAutoScan();
        } else {
          cancelActiveExploreScan();
          loadCachedInExploreView();
        }
      }
      const activeLayer = document.querySelector("#explore-basemap-switcher .map-btn.active")?.dataset.layer || "topo";
      updateSatelliteDateBadge(exploreMap, "explore-sat-date-badge", activeLayer);
      if (exploreIsWeather) {
        syncWeatherOverlay(exploreMap, exploreMapLoaded, true, "explore-weather-card", "explore-lines-casing", "explore-radar", "explore-radar-layer");
      }
      if (exploreIsCampWater) {
        syncCampWaterOverlay(exploreMap, exploreMapLoaded, true, "explore-pois-source", "explore-pois-circle", "explore-pois-label");
      }
      scheduleSaveUiState();
    });
    updateExploreScanButton();
    attachExploreBoxZoom(exploreMap);
    attachMapContextMenu(exploreMap, "explore");
    if (usedSavedView && !pendingExploreJump) {
      const info = exploreBboxInfo();
      if (info && info.ok) {
        setTimeout(() => runExploreScan(false), 120);
      } else {
        loadCachedInExploreView();
      }
    }
  });
}

document.getElementById("btn-explore-scan").addEventListener("click", () => runExploreScan(false));
document.getElementById("btn-explore-refresh").addEventListener("click", () => runExploreScan(true));
document.getElementById("explore-hide-saved").addEventListener("change", () => {
  renderExploreLayer();
  scheduleSaveUiState();
});

/* ==================== EXPLORE PLACE JUMP (GEOCODE) ==================== */
(function initExplorePlaceSearch() {
  const input = document.getElementById("explore-place-input");
  const goBtn = document.getElementById("btn-explore-place-go");
  const dropdown = document.getElementById("explore-place-dropdown");
  if (!input || !goBtn || !dropdown) return;

  let timer = null;
  let lastResults = [];

  const hideDropdown = () => { dropdown.classList.add("hidden"); input.setAttribute("aria-expanded", "false"); };

  const jumpToPlace = (place) => {
    if (!place || !exploreMap) return;
    hideDropdown();
    input.value = place.name || place.display_name || "";
    const [west, south, east, north] = place.bbox || [
      place.lon - 0.15,
      place.lat - 0.15,
      place.lon + 0.15,
      place.lat + 0.15,
    ];
    const span = Math.max(Math.abs(north - south), Math.abs(east - west));
    const wantGlobe = span > 12;
    if (exploreIsGlobe !== wantGlobe) {
      exploreIsGlobe = wantGlobe;
      const projBtn = document.getElementById("btn-explore-projection");
      if (projBtn) projBtn.textContent = exploreIsGlobe ? "3D Globe" : "Flat Map";
      try {
        exploreMap.setProjection({ type: exploreIsGlobe ? "globe" : "mercator" });
      } catch {}
    }
    const doFit = () => {
      try { exploreMap.stop(); } catch {}
      exploreMap.fitBounds(
        [[west, south], [east, north]],
        { padding: { top: 145, left: 45, right: 45, bottom: 55 }, maxZoom: 12.6, duration: motionDuration(500) }
      );
      toast(`Jumped to ${place.name || "location"}`, "ok");
    };
    requestAnimationFrame(() => requestAnimationFrame(doFit));
  };

  const renderDropdown = (results) => {
    lastResults = results || [];
    if (!lastResults.length) {
      dropdown.innerHTML = `<div class="explore-place-item muted" style="cursor:default;">No matching places found</div>`;
      dropdown.classList.remove("hidden");
      input.setAttribute("aria-expanded", "true");
      return;
    }
    dropdown.innerHTML = lastResults
      .map(
        (r, i) => `
        <button type="button" class="explore-place-item" data-idx="${i}" role="option">
          <b>${escapeHtml(r.name)}</b>${r.type ? ` <span class="muted" style="font-size:10px;">(${escapeHtml(r.type)})</span>` : ""}
          <span class="explore-place-item-sub">${escapeHtml(r.display_name)}</span>
        </button>`
      )
      .join("");
    dropdown.querySelectorAll(".explore-place-item[data-idx]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.idx);
        if (lastResults[idx]) jumpToPlace(lastResults[idx]);
      });
    });
    dropdown.classList.remove("hidden");
    input.setAttribute("aria-expanded", "true");
  };

  const fetchPlaces = async (q, autoJumpFirst = false) => {
    const clean = (q || "").trim();
    if (clean.length < 2) {
      hideDropdown();
      return;
    }
    try {
      const data = await api(`/api/geocode?q=${encodeURIComponent(clean)}`);
      const results = data.results || [];
      if (autoJumpFirst && results.length) {
        jumpToPlace(results[0]);
      } else {
        renderDropdown(results);
      }
    } catch {
      hideDropdown();
    }
  };

  input.addEventListener("input", () => {
    if (timer) clearTimeout(timer);
    const q = input.value.trim();
    if (q.length < 2) {
      hideDropdown();
      return;
    }
    timer = setTimeout(() => fetchPlaces(q, false), 380);
  });

  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      if (timer) clearTimeout(timer);
      fetchPlaces(input.value, true);
    } else if (e.key === "Escape") {
      hideDropdown();
    } else if (e.key === "ArrowDown") {
      const first = dropdown.querySelector(".explore-place-item[data-idx]");
      if (first && !dropdown.classList.contains("hidden")) {
        e.preventDefault();
        first.focus();
      }
    }
  });

  goBtn.addEventListener("click", () => {
    if (timer) clearTimeout(timer);
    fetchPlaces(input.value, true);
  });

  document.addEventListener("click", (e) => {
    if (!e.target.closest("#explore-place-search")) hideDropdown();
  });
})();

_wireTriStateChipBar("#explore-chips", exploreFilterState, renderExploreLayer);
_wireDifficultyChipBar("#explore-diff-chips", exploreFilterState, renderExploreLayer);

document.querySelectorAll("#explore-basemap-switcher .map-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#explore-basemap-switcher .map-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const chosen = btn.dataset.layer;
    ["topo", "satellite", "osm"].forEach((name) => {
      if (exploreMap && exploreMapLoaded) {
        exploreMap.setLayoutProperty(`e-${name}`, "visibility", name === chosen ? "visible" : "none");
      }
    });
    if (exploreMap && exploreMapLoaded) {
      refreshTerrainAfterBasemapSwitch(exploreMap, "explore-terrain-dem", chosen, () => exploreIsTerrain);
    }
    updateSatelliteDateBadge(exploreMap, "explore-sat-date-badge", chosen);
    scheduleSaveUiState();
  });
});

document.getElementById("btn-explore-projection").addEventListener("click", (e) => {
  exploreIsGlobe = !exploreIsGlobe;
  e.target.textContent = exploreIsGlobe ? "3D Globe" : "Flat Map";
  if (exploreMap && exploreMapLoaded) {
    if (exploreIsGlobe && exploreIsTerrain) {
      exploreIsTerrain = false;
      const tBtn = document.getElementById("btn-explore-terrain");
      if (tBtn) tBtn.classList.remove("active");
      exploreMap.setTerrain(null);
      exploreMap.easeTo({ pitch: 0, bearing: 0, duration: motionDuration(300) });
    }
    try { exploreMap.setProjection({ type: exploreIsGlobe ? "globe" : "mercator" }); } catch {}
  }
  scheduleSaveUiState();
});

document.getElementById("btn-explore-terrain").addEventListener("click", (e) => {
  exploreIsTerrain = !exploreIsTerrain;
  e.target.classList.toggle("active", exploreIsTerrain);
  if (exploreMap && exploreMapLoaded) {
    if (exploreIsTerrain) {
      // MapLibre GL v5 3D terrain draping can render black if setProjection + setTerrain
      // run on the same tick or before DEM tiles arrive. Switch to mercator, wait 2 frames,
      // attach terrain, and force a resize+repaint once DEM tiles finish loading.
      const hadGlobe = exploreIsGlobe;
      if (exploreIsGlobe) {
        exploreIsGlobe = false;
        const projBtn = document.getElementById("btn-explore-projection");
        if (projBtn) projBtn.textContent = "Flat Map";
        try { exploreMap.setProjection({ type: "mercator" }); } catch {}
      }
      setTerrainButtonLoading(e.target, true);
      const attachExploreTerrain = () => {
        enable3DTerrainSafely(exploreMap, "explore-terrain-dem", () => exploreIsTerrain, {
          hadGlobe,
          onBeforeMove: () => { exploreSuppressNextAutoScan = true; },
          onReady: () => setTerrainButtonLoading(
            document.getElementById("btn-explore-terrain"), false),
        });
      };
      if (hadGlobe) {
        requestAnimationFrame(() => requestAnimationFrame(attachExploreTerrain));
      } else {
        attachExploreTerrain();
      }
    } else {
      setTerrainButtonLoading(e.target, false);
      exploreMap.setTerrain(null);
      exploreSuppressNextAutoScan = true;
      exploreMap.easeTo({ pitch: 0, bearing: 0, duration: motionDuration(500) });
    }
  }
});

document.getElementById("btn-explore-weather").addEventListener("click", (e) => {
  exploreIsWeather = !exploreIsWeather;
  e.target.classList.toggle("active", exploreIsWeather);
  syncWeatherOverlay(
    exploreMap,
    exploreMapLoaded,
    exploreIsWeather,
    "explore-weather-card",
    "explore-lines-casing",
    "explore-radar",
    "explore-radar-layer"
  );
});

document.getElementById("btn-explore-public-lands").addEventListener("click", (e) => {
  exploreIsPublicLands = !exploreIsPublicLands;
  e.target.classList.toggle("active", exploreIsPublicLands);
  syncPublicLandsOverlay(
    exploreMap,
    exploreMapLoaded,
    exploreIsPublicLands,
    "explore-public-lands-legend",
    "explore-lines-casing",
    "explore-public-lands-src",
    "explore-public-lands-layer",
    true
  );
});

document.getElementById("btn-explore-camp-water").addEventListener("click", (e) => {
  exploreIsCampWater = !exploreIsCampWater;
  e.target.classList.toggle("active", exploreIsCampWater);
  syncCampWaterOverlay(exploreMap, exploreMapLoaded, exploreIsCampWater, "explore-pois-source", "explore-pois-circle", "explore-pois-label", "btn-explore-camp-water", true);
});



/* ==================== SHARE MENU ====================
   One menu for every shareable surface (My Trails row / map popup /
   elevation drawer, My Trips detail, snapshot modal + gallery):
   - Share…        navigator.share({files}) when canShare accepts the
                   file type. Files are pre-generated when the menu
                   opens so the click can call share() inside the
                   user-activation window instead of after a fetch.
   - Copy file(s)  backend stages real export files in data/shares/
                   and puts file *references* on the OS clipboard
                   (macOS NSPasteboard / Windows CF_HDROP), so paste
                   into Messages/Mail attaches the file itself.
   - Reveal        Finder (open -R) / Explorer (/select,) on the
                   staged file; multi-file shares open the folder.
   - Download      the existing export for the surface (trail format
                   download, trip .zip, snapshot image download).
   Staging starts on menu open (not on Share click) for the same
   activation reason; a failed stage only disables Copy/Reveal —
   Download keeps working. */

/* Pure menu model (unit-tested via Node extraction): which items
   show, their labels, and gating. Share… is omitted entirely when
   the browser cannot share files of this type (no dead button);
   Copy stays visible but disabled with the reason on platforms
   without a file clipboard, so the limitation is honest. */
function shareMenuModel(opts) {
  const count = Math.max(1, Number(opts.fileCount) || 1);
  const plural = count === 1 ? "file" : `${count} files`;
  const items = [];
  if (opts.canShareFiles) {
    items.push({ id: "share", label: "Share…", hint: "System share sheet", enabled: true });
  }
  items.push({
    id: "copy",
    label: `Copy ${plural}`,
    hint: opts.clipboardFiles
      ? (opts.pasteHint || "Paste into Messages or Mail to attach")
      : "Not supported on this operating system — use Download",
    enabled: !!opts.clipboardFiles,
  });
  items.push({
    id: "reveal",
    label: opts.revealLabel || "Reveal in Finder",
    hint: count === 1 ? "Show the staged export file" : "Open the staged export folder",
    enabled: true,
  });
  items.push({
    id: "download",
    label: opts.downloadLabel || "Download",
    hint: "Save to your Downloads folder",
    enabled: true,
  });
  return items;
}

/* Feature-detect per file type: canShare({files}) answers differ by
   MIME type (images yes, .gpx often no), so probe with a dummy File
   of the exact type this surface would share. */
function canShareFileType(type, nav) {
  const n = nav || (typeof navigator !== "undefined" ? navigator : null);
  if (!n || typeof n.share !== "function" || typeof n.canShare !== "function") return false;
  if (typeof File === "undefined") return false;
  try {
    const probe = new File(["x"], `probe.${String(type || "").split("/")[1] || "bin"}`,
      { type: type || "application/octet-stream" });
    return !!n.canShare({ files: [probe] });
  } catch { return false; }
}

let _shareCapsPromise = null;
function _shareCapabilities() {
  if (!_shareCapsPromise) {
    _shareCapsPromise = api("/api/share/capabilities").catch(() => ({
      platform: "unknown", clipboard_files: false,
      reveal_label: "Open containing folder", paste_hint: "",
    }));
  }
  return _shareCapsPromise;
}

const _shareMenu = {
  el: null, anchor: null, descriptor: null,
  staged: null, stagedPromise: null, files: null, filesPromise: null,
  caps: null, seq: 0,
};

function _shareMenuEl() {
  if (_shareMenu.el) return _shareMenu.el;
  const el = document.createElement("div");
  el.className = "share-menu hidden";
  el.setAttribute("role", "menu");
  document.body.appendChild(el);
  el.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-share-action]");
    if (!btn || btn.disabled) return;
    _runShareAction(btn.dataset.shareAction);
  });
  el.addEventListener("focusin", (e) => {
    _shareMenu.focusedAction = e.target.dataset?.shareAction || null;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!_shareMenu.el || _shareMenu.el.classList.contains("hidden")) return;
    e.preventDefault();
    e.stopPropagation(); // menu closes first; modal underneath stays
    closeShareMenu(true);
  }, true);
  el.addEventListener("keydown", (e) => {
    const items = [...el.querySelectorAll("[data-share-action]:not([disabled])")];
    const idx = items.indexOf(document.activeElement);
    if (e.key === "Escape") { e.preventDefault(); closeShareMenu(true); }
    else if (e.key === "Tab") { closeShareMenu(false); }
    else if (e.key === "ArrowDown") {
      e.preventDefault(); (items[idx + 1] || items[0])?.focus();
    } else if (e.key === "ArrowUp") {
      e.preventDefault(); (items[idx - 1] || items[items.length - 1])?.focus();
    } else if (e.key === "Home") { e.preventDefault(); items[0]?.focus(); }
    else if (e.key === "End") { e.preventDefault(); items[items.length - 1]?.focus(); }
  });
  document.addEventListener("pointerdown", (e) => {
    if (!_shareMenu.el || _shareMenu.el.classList.contains("hidden")) return;
    if (_shareMenu.el.contains(e.target)) return;
    if (_shareMenu.anchor && _shareMenu.anchor.contains(e.target)) return;
    closeShareMenu(false);
  }, true);
  _shareMenu.el = el;
  return el;
}

function closeShareMenu(restoreFocus) {
  const el = _shareMenu.el;
  if (!el || el.classList.contains("hidden")) return;
  el.classList.add("hidden");
  _shareMenu.seq += 1; // invalidate in-flight staging for this open
  if (_shareMenu.anchor) _shareMenu.anchor.setAttribute("aria-expanded", "false");
  if (restoreFocus && _shareMenu.anchor && document.contains(_shareMenu.anchor)) {
    _shareMenu.anchor.focus();
  }
  _shareMenu.anchor = null;
  _shareMenu.descriptor = null;
}

function _renderShareMenu() {
  const el = _shareMenuEl();
  const d = _shareMenu.descriptor;
  if (!d) return;
  const caps = _shareMenu.caps || {};
  const stagedFiles = _shareMenu.staged?.share?.files || null;
  const fileCount = stagedFiles ? stagedFiles.length : (d.fileCount || 1);
  const canShare = _shareMenu.files
    ? !!(navigator.canShare && navigator.canShare({ files: _shareMenu.files }))
    : canShareFileType(d.probeType);
  const items = shareMenuModel({
    canShareFiles: canShare,
    clipboardFiles: caps.clipboard_files,
    revealLabel: caps.reveal_label,
    pasteHint: caps.paste_hint,
    fileCount,
    downloadLabel: d.downloadLabel,
  });
  const hadFocus = el.contains(document.activeElement);
  const sub = stagedFiles
    ? stagedFiles.map((f) => f.name).join(", ")
    : "Preparing export…";
  el.setAttribute("aria-label", `Share ${d.title}`);
  el.innerHTML =
    `<div class="share-menu-title">${escapeHtml(d.title)}</div>` +
    `<div class="share-menu-sub" title="${escapeHtml(sub)}">${escapeHtml(sub)}</div>` +
    items.map((it) => `
      <button type="button" role="menuitem" class="share-menu-item"
        data-share-action="${it.id}" ${it.enabled ? "" : "disabled aria-disabled=\"true\""}>
        <span class="share-menu-item-label">${escapeHtml(it.label)}</span>
        <span class="share-menu-item-hint">${escapeHtml(it.hint)}</span>
      </button>`).join("");
  if (hadFocus && !el.classList.contains("hidden")) {
    const want = _shareMenu.focusedAction;
    (el.querySelector(`[data-share-action="${want}"]:not([disabled])`)
      || el.querySelector("[data-share-action]:not([disabled])"))?.focus();
  }
}

function _positionShareMenu(anchor) {
  const el = _shareMenuEl();
  const rect = anchor.getBoundingClientRect();
  el.style.visibility = "hidden";
  el.classList.remove("hidden");
  const w = el.offsetWidth;
  const h = el.offsetHeight;
  const left = Math.max(8, Math.min(rect.left, window.innerWidth - w - 8));
  let top = rect.bottom + 6;
  if (top + h > window.innerHeight - 8) top = Math.max(8, rect.top - h - 6);
  el.style.left = `${left}px`;
  el.style.top = `${top}px`;
  el.style.visibility = "";
}

/* descriptor: {title, text, probeType, fileCount, downloadLabel,
   stage: () => Promise<{share, capabilities}>, download: () => void} */
function openShareMenu(anchor, descriptor) {
  const el = _shareMenuEl();
  if (_shareMenu.anchor === anchor && !el.classList.contains("hidden")) {
    closeShareMenu(true);
    return;
  }
  closeShareMenu(false);
  const seq = ++_shareMenu.seq;
  _shareMenu.anchor = anchor;
  _shareMenu.descriptor = descriptor;
  _shareMenu.staged = null;
  _shareMenu.files = null;
  anchor.setAttribute("aria-haspopup", "menu");
  anchor.setAttribute("aria-expanded", "true");
  _renderShareMenu();
  _positionShareMenu(anchor);
  el.querySelector("[data-share-action]:not([disabled])")?.focus();

  // Pre-stage + pre-generate File objects now, while the user reads
  // the menu, so Share…/Copy are instant on click.
  _shareCapabilities().then((caps) => {
    if (seq !== _shareMenu.seq) return;
    _shareMenu.caps = caps;
    _renderShareMenu();
    _positionShareMenu(anchor);
  });
  _shareMenu.stagedPromise = Promise.resolve()
    .then(() => descriptor.stage())
    .then((staged) => {
      if (seq !== _shareMenu.seq) return staged;
      _shareMenu.staged = staged;
      if (staged.capabilities) _shareMenu.caps = staged.capabilities;
      _renderShareMenu();
      _positionShareMenu(anchor);
      return staged;
    });
  _shareMenu.filesPromise = _shareMenu.stagedPromise.then(async (staged) => {
    const files = [];
    for (const f of staged.share.files) {
      const res = await fetch(`/api/share/${staged.share.share_id}/files/${f.index}`);
      if (!res.ok) throw new Error(`Could not prepare ${f.name} (${res.status})`);
      const blob = await res.blob();
      files.push(new File([blob], f.name, { type: f.content_type }));
    }
    if (seq === _shareMenu.seq) {
      _shareMenu.files = files;
      _renderShareMenu();
      _positionShareMenu(anchor);
    }
    return files;
  });
  // Staging failure is surfaced on Copy/Reveal/Share click, not as a
  // toast just for opening the menu; Download never needs staging.
  _shareMenu.stagedPromise.catch(() => {});
  _shareMenu.filesPromise.catch(() => {});
}

async function _runShareAction(action) {
  const d = _shareMenu.descriptor;
  const anchor = _shareMenu.anchor;
  if (!d) return;
  if (action === "download") {
    closeShareMenu(true);
    d.download();
    return;
  }
  if (action === "share") {
    // Fast path: pre-generated files -> share() synchronously inside
    // this click's user activation.
    const ready = _shareMenu.files;
    closeShareMenu(true);
    try {
      const files = ready || (await _shareMenu.filesPromise);
      if (!navigator.canShare || !navigator.canShare({ files })) {
        toast("This browser can't share that file type — use Copy file or Download.", "warn");
        return;
      }
      await navigator.share({ title: d.title, text: d.text || d.title, files });
    } catch (err) {
      if (err.name !== "AbortError") {
        toast(`Share failed: ${err.message} — use Copy file or Download.`, "warn");
      }
    }
    return;
  }
  closeShareMenu(true);
  try {
    const staged = _shareMenu.staged || (await _shareMenu.stagedPromise);
    const shareId = staged.share.share_id;
    const count = staged.share.files.length;
    if (action === "copy") {
      const out = await api(`/api/share/${shareId}/copy`, { method: "POST" });
      const hint = out.paste_hint ? ` — ${out.paste_hint.toLowerCase()}` : "";
      toast(`Copied ${count === 1 ? staged.share.files[0].name : `${count} files`}${hint}.`, "ok");
    } else if (action === "reveal") {
      await api(`/api/share/${shareId}/reveal`, { method: "POST" });
    }
  } catch (err) {
    toast(err.message, "err");
  }
  void anchor;
}

/* ---- Share descriptors per surface ---- */
function _trailShareDescriptor(trail) {
  const fmt = preferredExportFmt();
  const mime = fmt === "kml" ? "application/vnd.google-earth.kml+xml"
    : fmt === "geojson" ? "application/geo+json" : "application/gpx+xml";
  return {
    title: trail.name || "Trail",
    text: `${trail.name || "Trail"} (GPX from FindTrails)`,
    probeType: mime,
    fileCount: 1,
    downloadLabel: `Download ${fmt.toUpperCase()}`,
    stage: () => api("/api/share/stage", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: "trail", trail_id: Number(trail.id), fmt }),
    }),
    download: () => triggerDownload(Number(trail.id), fmt),
  };
}

window.openTrailShareMenu = (anchor, trailId) => {
  const trail = _libraryTrailById(trailId) || { id: trailId, name: "Trail" };
  openShareMenu(anchor, _trailShareDescriptor(trail));
};

function _tripShareDescriptor(trip) {
  const datePrefix = document.getElementById("trip-date-prefix")?.checked !== false;
  return {
    title: trip.name || "Trip",
    text: `${trip.name || "Trip"} — ${(trip.trails || []).length} trail GPX files from FindTrails`,
    probeType: "application/gpx+xml",
    fileCount: (trip.trails || []).length || 1,
    downloadLabel: "Download .zip",
    stage: () => api("/api/share/stage", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: "trip", trip_id: Number(trip.id), date_prefix: datePrefix }),
    }),
    download: () => exportTripZip(),
  };
}

function _snapshotShareDescriptor() {
  const fmt = _snapshotFormat();
  const mime = fmt === "jpeg" ? "image/jpeg" : "image/png";
  const ext = fmt === "jpeg" ? "jpg" : "png";
  const filename = `${snapshotState.meta?.fileBase || "findtrails-map"}-snapshot.${ext}`;
  return {
    title: snapshotState.meta?.title || "FindTrails Map Snapshot",
    text: snapshotState.meta?.statsLine || "Trail map from FindTrails",
    probeType: mime,
    fileCount: 1,
    downloadLabel: "Download image",
    stage: async () => {
      const blob = await _taggedSnapshotBlob(fmt, _snapshotIncludeGps());
      const form = new FormData();
      form.append("file", blob, filename);
      form.append("name", filename);
      form.append("title", snapshotState.meta?.title || "Map Snapshot");
      return api("/api/share/stage-snapshot", { method: "POST", body: form });
    },
    download: () => document.getElementById("btn-snapshot-download")?.click(),
  };
}

function _galleryShareDescriptor(item) {
  const mime = item.format === "jpeg" ? "image/jpeg" : "image/png";
  return {
    title: item.title || "Map Snapshot",
    text: item.statsLine || "Trail map from FindTrails",
    probeType: mime,
    fileCount: 1,
    downloadLabel: "Download image",
    stage: () => api("/api/share/stage", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: "snapshot", snapshot_id: item.id }),
    }),
    download: () => downloadGalleryItem(),
  };
}

/* Drawer / trip / gallery share triggers (row + popup use the
   delegated data-action="open-share"). */
document.getElementById("btn-elev-share")?.addEventListener("click", (e) => {
  if (state.selectedTrailId != null) {
    window.openTrailShareMenu(e.currentTarget, state.selectedTrailId);
  }
});
document.getElementById("btn-trip-share")?.addEventListener("click", (e) => {
  if (tripsState.current) openShareMenu(e.currentTarget, _tripShareDescriptor(tripsState.current));
});
document.getElementById("btn-gallery-share")?.addEventListener("click", (e) => {
  if (galleryState.current) openShareMenu(e.currentTarget, _galleryShareDescriptor(galleryState.current));
});


/* ==================== SEND TO DEVICE MODAL ==================== */
let sendModalTrail = null;
const sendSelectedIds = new Set();
let sendBulkMode = false;

function getSelectedSendTrails() {
  return (state.trails || []).filter((t) => sendSelectedIds.has(t.id));
}

function triggerDownload(trailId, fmt = null) {
  const a = document.createElement("a");
  a.href = `/api/trails/${trailId}/download${fmt ? `?fmt=${encodeURIComponent(fmt)}` : ""}`;
  a.download = "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function exportSelectedTrails(trails, { forceGpx = false } = {}) {
  if (!trails.length) return { ok: false, count: 0, isZip: false };
  if (trails.length === 1) {
    triggerDownload(trails[0].id, forceGpx ? "gpx" : null);
    return { ok: true, count: 1, isZip: false };
  }
  await authReady;
  const res = await fetch("/api/trails/export-zip", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      trail_ids: trails.map((t) => t.id),
      fmt: forceGpx ? "gpx" : null,
    }),
  });
  if (!res.ok) {
    let errMsg = `Export failed (${res.status})`;
    try {
      const data = await res.json();
      errMsg = formatApiError(data.detail ?? data.message, res.status);
    } catch {}
    throw new Error(errMsg);
  }
  const blob = await res.blob();
  const count = Number(res.headers.get("X-FindTrails-Export-Count") || trails.length);
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `findtrails-export-${count}-trails.zip`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
  return { ok: true, count, isZip: true };
}

function updateSendModalState() {
  const allTrails = state.trails || [];
  const chosen = getSelectedSendTrails();
  const n = chosen.length;
  sendModalTrail = n === 1 ? chosen[0] : null;

  const titleEl = document.getElementById("send-modal-title");
  if (titleEl) {
    titleEl.textContent = sendBulkMode ? "Send & Export Trails" : "Send Trail to Device";
  }

  const subEl = document.getElementById("send-modal-trail-name");
  if (subEl) {
    if (!sendBulkMode && n === 1) {
      subEl.textContent = `${chosen[0].name} (${chosen[0].country} / ${chosen[0].state})`;
    } else if (!allTrails.length) {
      subEl.textContent = "Your library is empty — import or download trails first.";
    } else if (n === 0) {
      subEl.textContent = "Select one or more trails below to send or export.";
    } else if (n === 1) {
      subEl.textContent = `1 trail selected: ${chosen[0].name}`;
    } else {
      subEl.textContent = `${n} trails selected for bulk send / export`;
    }
  }

  const countEl = document.getElementById("send-selection-count");
  if (countEl) {
    countEl.textContent = `Select Trails (${n} of ${allTrails.length} selected)`;
  }

  const filtBtn = document.getElementById("btn-send-select-filtered");
  if (filtBtn) {
    const fn = getFilteredLibraryTrails().length;
    filtBtn.textContent = `Filtered (${fn})`;
    filtBtn.disabled = fn === 0;
  }
  const allBtn = document.getElementById("btn-send-select-all");
  if (allBtn) {
    allBtn.textContent = `Select All (${allTrails.length})`;
    allBtn.disabled = allTrails.length === 0;
  }
  const clrBtn = document.getElementById("btn-send-clear");
  if (clrBtn) clrBtn.disabled = n === 0;

  const toggleBtn = document.getElementById("btn-send-toggle-bulk");
  if (toggleBtn) {
    toggleBtn.classList.toggle("hidden", sendBulkMode || allTrails.length <= 1);
  }

  const disabled = n === 0;
  for (const id of [
    "btn-send-garmin-connect",
    "btn-send-garmin-explore",
    "btn-send-apple-phone",
    "btn-send-export-files",
    "btn-send-strava-upload",
    "btn-send-strava-route",
  ]) {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  }
  document.querySelectorAll("#usb-devices-list button[data-target]").forEach((btn) => {
    btn.disabled = disabled;
    const sub = btn.querySelector("[data-usb-sub]");
    if (sub && btn.dataset.destLabel) {
      sub.textContent = n > 1
        ? `Copy ${n} GPX files directly to ${btn.dataset.destLabel}`
        : `Copy GPX directly to ${btn.dataset.destLabel}`;
    }
  });
}

function renderSendTrailsList() {
  const listEl = document.getElementById("send-trails-list");
  if (!listEl) return;
  const allTrails = state.trails || [];
  if (!allTrails.length) {
    listEl.innerHTML = `<div class="muted small" style="padding:8px;">No trails in My Trails yet.</div>`;
    updateSendModalState();
    return;
  }
  const q = (document.getElementById("send-trail-filter")?.value || "").trim().toLowerCase();
  const shown = q
    ? allTrails.filter((t) =>
        `${t.name || ""} ${t.state || ""} ${t.country || ""}`.toLowerCase().includes(q)
      )
    : allTrails;
  if (!shown.length) {
    listEl.innerHTML = `<div class="muted small" style="padding:8px;">No trails match "${escapeHtml(q)}".</div>`;
    updateSendModalState();
    return;
  }
  // Cap rendered rows like the library list (300): a 5k library built
  // 5k DOM rows + listeners per filter keystroke. Selection lives in
  // sendSelectedIds, so unrendered selected trails stay selected.
  const SEND_LIST_CAP = 300;
  const capped = shown.slice(0, SEND_LIST_CAP);
  const capNote = shown.length > SEND_LIST_CAP
    ? `<div class="muted small" style="padding:8px;">Showing ${SEND_LIST_CAP} of ${shown.length} trails — narrow the filter to see the rest. Selected trails stay selected.</div>`
    : "";
  listEl.innerHTML = capNote + capped
    .map((t) => {
      const checked = sendSelectedIds.has(t.id) ? "checked" : "";
      const loc = [t.state, t.country].filter(Boolean).join(", ");
      const dist = t.distance_km ? fmtDist(t.distance_km) : "";
      const meta = [loc, dist].filter(Boolean).join(" • ");
      return `
        <label class="send-trail-row">
          <input type="checkbox" class="send-trail-check" data-id="${Number(t.id)}" ${checked} />
          <span class="send-trail-row-main">
            <span class="send-trail-row-name">${escapeHtml(t.name)}</span>
            <span class="send-trail-row-meta">${escapeHtml(meta)}</span>
          </span>
        </label>
      `;
    })
    .join("");
  updateSendModalState();
}

// One delegated change handler for the send picker (rows are re-rendered
// on filter/selection changes; per-row listeners were rebuilt each time).
document.addEventListener("change", (e) => {
  const cb = e.target;
  if (!cb.classList || !cb.classList.contains("send-trail-check")) return;
  const tid = Number(cb.dataset.id);
  if (cb.checked) sendSelectedIds.add(tid);
  else sendSelectedIds.delete(tid);
  updateSendModalState();
});


// Sends warn BEFORE exceeding the device course limit: the backend
// answers 409 with the capacity message; offer offload-or-send-anyway
// and retry once with confirm_over_limit only on explicit choice.
async function apiSendWithCapacityConfirm(url, body, opts = {}) {
  try {
    return await api(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      ...opts,
    });
  } catch (err) {
    if (!/would exceed the limit/i.test(err?.message || "")) throw err;
    const sendAnyway = window.confirm(
      `${err.message}\n\nOK = send anyway (the watch may drop it). ` +
      `Cancel = don't send; open ⌚ Device Courses to offload old courses first.`
    );
    if (!sendAnyway) {
      openDeviceCourses();
      throw new Error("Send cancelled — offload courses, then send again.");
    }
    return api(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...body, confirm_over_limit: true }),
      ...opts,
    });
  }
}
function capacityToastNote(out) {
  const cap = out?.capacity;
  if (cap?.warn && cap.message) return ` ⚠️ ${cap.message}`;
  return "";
}

async function sendTrailsToUsb(trails, targetDir, devName, btn = null) {
  if (!trails.length) return;
  if (trails.length === 1) {
    if (btn && !_setBtnBusy(btn, true, "Sending…")) return;
    try {
      const out = await apiSendWithCapacityConfirm(`/api/trails/${trails[0].id}/send-to-usb`,
        { target_dir: targetDir, include_turn_cues: document.getElementById("send-turn-cues")?.checked !== false });
      toast(`Sent to ${devName || "Garmin"}! Copied to ${out.destination}${out.turn_cues ? ` (${out.turn_cues} turn cues)` : ""}${out.note ? ` — ${out.note}` : ""}${capacityToastNote(out)}`);
      closeSendModal();
    } catch (err) {
      toast(err.message, "err");
    } finally {
      _setBtnBusy(btn, false);
      updateSendModalState();
    }
    return;
  }

  closeSendModal();
  let cancelled = false;
  const ctrl = new AbortController();
  bgTaskStart("bulk-send-usb", `Sending 1/${trails.length} to ${devName || "Garmin"}...`, () => {
    cancelled = true;
    ctrl.abort();
    toast("Stopped sending to Garmin");
  });

  let sent = 0;
  let errs = 0;
  try {
    for (let i = 0; i < trails.length; i++) {
      if (cancelled) break;
      const t = trails[i];
      bgTaskUpdate("bulk-send-usb", `Sending ${i + 1}/${trails.length} to ${devName || "Garmin"}: ${t.name}`);
      try {
        await apiSendWithCapacityConfirm(`/api/trails/${t.id}/send-to-usb`,
          { target_dir: targetDir, include_turn_cues: document.getElementById("send-turn-cues")?.checked !== false },
          { signal: ctrl.signal });
        sent++;
      } catch (err) {
        if (cancelled || err?.name === "AbortError") break;
        errs++;
      }
    }
    const label = devName || "Garmin";
    if (cancelled) {
      toast(`Stopped USB send (${sent} sent to ${label}${errs ? `, ${errs} failed` : ""})`, "warn");
    } else if (errs > 0) {
      toast(`Sent ${sent}/${trails.length} trail(s) to ${label} (${errs} failed)`, "warn");
    } else {
      toast(`✓ Sent ${sent} trail(s) to ${label}!`);
    }
  } finally {
    bgTaskEnd("bulk-send-usb");
  }
}

async function refreshUsbDevices() {
  const container = document.getElementById("usb-devices-list");
  container.innerHTML = `<div class="muted small">Scanning USB drives for Garmin devices...</div>`;
  try {
    const res = await api("/api/devices");
    const devs = res.usb_devices || [];
    if (!devs.length) {
      container.innerHTML = `
        <div class="muted small" style="padding:8px 10px; background:var(--bg); border-radius:6px; border:1px solid var(--border);">
          ${
            IS_MAC
              ? "No Garmin USB drive detected. macOS doesn't natively mount modern Garmin MTP watches (Fenix 6/7/8, Epix, Forerunner) — use <b>Garmin Connect Web</b> or <b>Garmin Explore</b> below for wireless sync, or transfer via free <b>OpenMTP</b> (quit Garmin Express first)."
              : "No Garmin USB or MTP watch detected. Plug in your watch via USB, or use <b>Garmin Connect Web</b> or <b>Garmin Explore</b> below for wireless sync."
          }
        </div>
      `;
      return;
    }
    const selCount = getSelectedSendTrails().length;
    container.innerHTML = devs
      .map((d) => {
        const isMtp = String(d.target_dir || "").startsWith("mtp::");
        const driveLabel = isMtp ? "USB MTP" : d.drive;
        const destLabel = isMtp
          ? String(d.target_dir).replace(/^mtp::/, "").split("|").slice(1).join("/")
          : d.target_dir;
        const copyText = selCount > 1
          ? `Copy ${selCount} GPX files directly to ${destLabel}`
          : `Copy GPX directly to ${destLabel}`;
        return `
        <button class="device-btn device-btn-primary" type="button" data-target="${escapeHtml(d.target_dir)}" data-dev-name="${escapeHtml(d.name)}" data-dest-label="${escapeHtml(destLabel)}" ${selCount === 0 ? "disabled" : ""}>
          <strong>⌚ ${escapeHtml(d.name)} (${escapeHtml(driveLabel)})</strong>
          <span class="muted small" data-usb-sub="1">${escapeHtml(copyText)}</span>
        </button>
      `;
      })
      .join("");

    container.querySelectorAll("button[data-target]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const chosen = getSelectedSendTrails();
        if (!chosen.length) return;
        sendTrailsToUsb(chosen, btn.dataset.target, btn.dataset.devName || "Garmin", btn);
      });
    });
  } catch (err) {
    container.innerHTML = `<div class="muted small">Could not scan USB devices: ${escapeHtml(err.message)}</div>`;
  }
}

window.openSendModal = (trailId = null) => {
  sendSelectedIds.clear();
  const filterInput = document.getElementById("send-trail-filter");
  if (filterInput) filterInput.value = "";

  const picker = document.getElementById("send-bulk-picker");
  const allTrails = state.trails || [];

  if (trailId != null) {
    const t = allTrails.find((x) => x.id === trailId);
    if (!t) return;
    sendBulkMode = false;
    sendSelectedIds.add(t.id);
    if (picker) picker.classList.add("hidden");
  } else {
    sendBulkMode = true;
    if (picker) picker.classList.remove("hidden");
    const filtered = getFilteredLibraryTrails();
    if (state.selectedTrailId && allTrails.some((x) => x.id === state.selectedTrailId)) {
      sendSelectedIds.add(state.selectedTrailId);
    } else if (filtered.length > 0 && filtered.length < allTrails.length) {
      for (const t of filtered) sendSelectedIds.add(t.id);
    } else if (allTrails.length === 1) {
      sendSelectedIds.add(allTrails[0].id);
    }
    renderSendTrailsList();
  }

  updateSendModalState();
  document.getElementById("send-modal").classList.remove("hidden");
  refreshUsbDevices();
};

function closeSendModal() {
  document.getElementById("send-modal").classList.add("hidden");
  sendModalTrail = null;
  sendSelectedIds.clear();
  sendBulkMode = false;
}

document.getElementById("btn-close-send-modal").addEventListener("click", closeSendModal);
document.getElementById("send-modal").addEventListener("click", (e) => {
  if (e.target.id === "send-modal") closeSendModal();
});
document.getElementById("btn-refresh-usb").addEventListener("click", refreshUsbDevices);

const _btnOpenBulkSend = document.getElementById("btn-open-bulk-send");
if (_btnOpenBulkSend) {
  _btnOpenBulkSend.addEventListener("click", () => window.openSendModal(null));
}

const _btnSendToggleBulk = document.getElementById("btn-send-toggle-bulk");
if (_btnSendToggleBulk) {
  _btnSendToggleBulk.addEventListener("click", () => {
    sendBulkMode = true;
    const picker = document.getElementById("send-bulk-picker");
    if (picker) picker.classList.remove("hidden");
    renderSendTrailsList();
  });
}

const _sendTrailFilter = document.getElementById("send-trail-filter");
if (_sendTrailFilter) {
  let _sendFilterTimer = null;
  _sendTrailFilter.addEventListener("input", () => {
    // Coalesce keystrokes: one render per pause, not per character.
    clearTimeout(_sendFilterTimer);
    _sendFilterTimer = setTimeout(renderSendTrailsList, 120);
  });
}

const _btnSendSelectFiltered = document.getElementById("btn-send-select-filtered");
if (_btnSendSelectFiltered) {
  _btnSendSelectFiltered.addEventListener("click", () => {
    sendSelectedIds.clear();
    for (const t of getFilteredLibraryTrails()) sendSelectedIds.add(t.id);
    renderSendTrailsList();
  });
}

const _btnSendSelectAll = document.getElementById("btn-send-select-all");
if (_btnSendSelectAll) {
  _btnSendSelectAll.addEventListener("click", () => {
    for (const t of state.trails || []) sendSelectedIds.add(t.id);
    renderSendTrailsList();
  });
}

const _btnSendClear = document.getElementById("btn-send-clear");
if (_btnSendClear) {
  _btnSendClear.addEventListener("click", () => {
    sendSelectedIds.clear();
    renderSendTrailsList();
  });
}

const _btnSendOpenDeviceSync = document.getElementById("btn-send-open-device-sync");
if (_btnSendOpenDeviceSync) {
  _btnSendOpenDeviceSync.addEventListener("click", () => {
    closeSendModal();
    openDeviceSyncModal("usb");
  });
}

const _SEND_ACTION_IDS = [
  "btn-send-garmin-connect", "btn-send-garmin-explore", "btn-send-apple-phone",
  "btn-send-export-files", "btn-send-strava-upload", "btn-send-strava-route",
];
async function _runSendAction(btnId, label, fn) {
  const btn = document.getElementById(btnId);
  if (!_setBtnBusy(btn, true, label)) return;
  for (const id of _SEND_ACTION_IDS) {
    const el = document.getElementById(id);
    if (el && el !== btn) el.disabled = true;
  }
  document.querySelectorAll("#usb-devices-list button[data-target]")
    .forEach((b) => { b.disabled = true; });
  try {
    await fn(); // fn runs synchronously to its first await (window.open stays in-gesture)
  } finally {
    _setBtnBusy(btn, false);
    updateSendModalState();
  }
}

document.getElementById("btn-send-garmin-connect").addEventListener("click", () => {
  const chosen = getSelectedSendTrails();
  if (!chosen.length) return;
  _runSendAction("btn-send-garmin-connect", "Exporting…", async () => {
    window.open("https://connect.garmin.com/modern/courses", "_blank", "noopener");
    try {
      const out = await exportSelectedTrails(chosen, { forceGpx: true });
      toast(
        out.isZip
          ? `Exported ${out.count} GPX files from My Trails as a .zip in your Downloads folder and opened Garmin Connect Courses. Unzip it, then click 'Import' there to sync wirelessly.`
          : "Exported GPX from My Trails to your Downloads folder and opened Garmin Connect Courses. Click 'Import' there and choose the file to sync wirelessly to your watch."
      );
      closeSendModal();
    } catch (err) {
      toast(err.message, "err");
    }
  });
});

document.getElementById("btn-send-garmin-explore").addEventListener("click", () => {
  const chosen = getSelectedSendTrails();
  if (!chosen.length) return;
  _runSendAction("btn-send-garmin-explore", "Exporting…", async () => {
    window.open("https://explore.garmin.com/Map", "_blank", "noopener");
    try {
      const out = await exportSelectedTrails(chosen, { forceGpx: true });
      toast(
        out.isZip
          ? `Exported ${out.count} GPX files from My Trails as a .zip in your Downloads folder and opened Garmin Explore. Unzip and import them there to sync wirelessly.`
          : "Exported GPX from My Trails to your Downloads folder and opened Garmin Explore. Import the file there to sync wirelessly to your watch."
      );
      closeSendModal();
    } catch (err) {
      toast(err.message, "err");
    }
  });
});

document.getElementById("btn-send-apple-phone").addEventListener("click", () => {
  const chosen = getSelectedSendTrails();
  if (!chosen.length) return;
  _runSendAction("btn-send-apple-phone", "Exporting…", async () => {
    try {
      const out = await exportSelectedTrails(chosen, { forceGpx: true });
      toast(
        out.isZip
          ? `Exported ${out.count} GPX files from My Trails as a .zip in your Downloads folder. Share it to your phone (AirDrop, iCloud/Drive, or email) to open in Garmin Connect Mobile, WorkOutDoors, or Gaia GPS.`
          : "Exported GPX from My Trails to your Downloads folder. Share it to your phone (AirDrop, iCloud/Drive, or email) to open in Garmin Connect Mobile, WorkOutDoors, or Gaia GPS."
      );
      closeSendModal();
    } catch (err) {
      toast(err.message, "err");
    }
  });
});

const _btnSendExportFiles = document.getElementById("btn-send-export-files");
if (_btnSendExportFiles) {
  _btnSendExportFiles.addEventListener("click", () => {
    const chosen = getSelectedSendTrails();
    if (!chosen.length) return;
    _runSendAction("btn-send-export-files", "Exporting…", async () => {
      try {
        const out = await exportSelectedTrails(chosen, { forceGpx: false });
        toast(
          out.isZip
            ? `Exported ${out.count} trail files from My Trails as a .zip in your Downloads folder.`
            : `Exported "${chosen[0].name}" from My Trails to your Downloads folder.`
        );
        closeSendModal();
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });
}

/* ==================== TRAIL PREVIEW MODAL ==================== */
let previewMap = null;
let previewMapLoaded = false;
let previewItem = null;
let pendingPreviewData = null;
const _previewGuard = createLatestRequestGuard();

function ensurePreviewMap() {
  if (!MAPLIBRE_AVAILABLE) { showMapUnavailable("preview-map"); return; }
  if (previewMap) return;
  previewMap = new maplibregl.Map({
    container: "preview-map",
    style: {
      version: 8,
      sources: {
        topo: {
          type: "raster",
          tiles: ["/api/tiles/opentopo/{z}/{x}/{y}.png"],
          tileSize: 256,
          maxzoom: 17,
          attribution: "© OpenTopoMap • © OpenStreetMap",
        },
        satellite: {
          type: "raster",
          tiles: [
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          ],
          tileSize: 256,
          maxzoom: 18,
          attribution: "Tiles © Esri",
        },
      },
      layers: [
        { id: "p-topo", type: "raster", source: "topo", layout: { visibility: "visible" } },
        { id: "p-satellite", type: "raster", source: "satellite", layout: { visibility: "none" } },
      ],
    },
    center: [-111.48, 33.46],
    zoom: 11,
  });
  previewMap.addControl(new maplibregl.NavigationControl(), "top-right");
  tuneMapScrollZoom(previewMap);
  previewMap.on("load", () => {
    previewMapLoaded = true;
    previewMap.addSource("preview-line", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    previewMap.addSource("preview-endpoints", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    previewMap.addSource("preview-hover-dot", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    previewMap.addLayer({
      id: "preview-line-casing",
      type: "line",
      source: "preview-line",
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": "#0b1116", "line-width": 7, "line-opacity": 0.8 },
    });
    previewMap.addLayer({
      id: "preview-line-main",
      type: "line",
      source: "preview-line",
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": ["case", ["==", ["get", "selected"], 1], "#38bdf8", "#ff6b2b"], "line-width": ["case", ["==", ["get", "selected"], 1], 7, 4] },
    });
    previewMap.addLayer({
      id: "preview-endpoints-circle",
      type: "circle",
      source: "preview-endpoints",
      paint: {
        "circle-color": ["match", ["get", "kind"], "S", "#22c55e", "S/E", "#22c55e", "#ef4444"],
        "circle-radius": ["match", ["get", "kind"], "S/E", 11.5, 9.5],
        "circle-stroke-width": 2,
        "circle-stroke-color": "#ffffff",
      },
    });
    previewMap.addLayer({
      id: "preview-endpoints-label",
      type: "symbol",
      source: "preview-endpoints",
      layout: { "text-field": ["get", "kind"], "text-font": ["Noto Sans Regular"], "text-size": 10.5 },
      paint: { "text-color": "#000000" },
    });
    previewMap.addLayer({
      id: "preview-hover-dot-layer",
      type: "circle",
      source: "preview-hover-dot",
      paint: {
        "circle-color": "#38bdf8",
        "circle-radius": 7.5,
        "circle-stroke-width": 2.5,
        "circle-stroke-color": "#ffffff",
      },
    });
    previewMap.on("mousemove", "preview-line-main", (e) => {
      previewMap.getCanvas().style.cursor = "crosshair";
      syncMapHoverToChart(e.lngLat, activePreviewProfile, activePreviewChartCtrl, previewMap, previewMapLoaded, "preview-hover-dot");
    });
    previewMap.on("mouseleave", "preview-line-main", () => {
      previewMap.getCanvas().style.cursor = "";
      if (activePreviewChartCtrl) activePreviewChartCtrl.clear();
      setMapHoverDot(previewMap, previewMapLoaded, "preview-hover-dot", null);
    });
    if (pendingPreviewData) {
      applyPreviewData(pendingPreviewData);
      pendingPreviewData = null;
    }
  });
}

function applyPreviewData(data) {
  if (!previewMap || !previewMapLoaded) {
    pendingPreviewData = data;
    return;
  }
  previewMap.getSource("preview-line").setData({
    type: "Feature",
    geometry: data.geojson,
    properties: { name: data.name },
  });
  setMapEndpoints(previewMap, previewMapLoaded, "preview-endpoints", data.start, data.end);
  setMapHoverDot(previewMap, previewMapLoaded, "preview-hover-dot", null);
  previewMap.fitBounds(
    [
      [data.min_lon, data.min_lat],
      [data.max_lon, data.max_lat],
    ],
    { padding: 55, maxZoom: 15, duration: motionDuration(500) }
  );
}

let previewLastCoords = null;
let pendingExploreJump = null;

window.jumpToExploreAt = (lat, lon, zoom = 12.8) => {
  const numLat = Number(lat);
  const numLon = Number(lon);
  if (
    lat == null ||
    lon == null ||
    !Number.isFinite(numLat) ||
    !Number.isFinite(numLon) ||
    numLat < -90 ||
    numLat > 90 ||
    numLon < -180 ||
    numLon > 180
  ) {
    toast("No coordinates available for this trail.", "warn");
    return;
  }

  pendingExploreJump = { lat: numLat, lon: numLon, zoom };

  const exploreTabBtn = document.querySelector('.tab-btn[data-tab="explore"]');
  if (exploreTabBtn) exploreTabBtn.click();

  const jumpAndScan = () => {
    const target = pendingExploreJump;
    if (!exploreMap || !target) return;
    pendingExploreJump = null;

    // Clear any stale state from the previous trail/area in Explore
    if (exploreAutoScanTimer) {
      clearTimeout(exploreAutoScanTimer);
      exploreAutoScanTimer = null;
    }
    cancelActiveExploreScan();
    if (exploreFocusPopup) {
      try { exploreFocusPopup.remove(); } catch {}
      exploreFocusPopup = null;
    }
    exploreFocusedKey = null;
    exploreHoveredKey = null;
    closeExploreElevationDrawer();
    exploreFeatures = [];
    exploreCheckedKeys.clear();
    renderExploreLayer();

    try { exploreMap.stop(); } catch {}
    exploreMap.resize();

    const doCameraJumpAndScan = () => {
      if (!exploreMap) return;
      exploreMap.resize();
      // Prevent moveend's debounced auto-scan from aborting the immediate scan below
      exploreSuppressNextAutoScan = true;
      exploreMap.jumpTo({
        center: [target.lon, target.lat],
        zoom: target.zoom,
        pitch: 0,
        bearing: 0,
      });
      exploreLastAutoBbox = "";
      updateExploreScanButton();
      runExploreScan(false);
    };

    if (exploreIsGlobe) {
      exploreIsGlobe = false;
      const projBtn = document.getElementById("btn-explore-projection");
      if (projBtn) projBtn.textContent = "Flat Map";
      try { exploreMap.setProjection({ type: "mercator" }); } catch {}
      // Wait a frame after switching projection in MapLibre GL v5 so jumpTo is never dropped
      requestAnimationFrame(() => requestAnimationFrame(doCameraJumpAndScan));
    } else {
      doCameraJumpAndScan();
    }
  };

  if (exploreMapLoaded || (exploreMap && typeof exploreMap.loaded === "function" && exploreMap.loaded())) {
    exploreMapLoaded = true;
    setTimeout(jumpAndScan, 80);
  } else if (exploreMap) {
    exploreMap.once("load", () => setTimeout(jumpAndScan, 80));
  }
};

window.exploreSearchResult = async (key) => {
  const item = (state.prefetchResults || []).find((r) => itemKey(r) === key);
  if (!item) return;
  const latNum = item.lat != null && item.lat !== "" ? Number(item.lat) : NaN;
  const lonNum = item.lon != null && item.lon !== "" ? Number(item.lon) : NaN;
  if (Number.isFinite(latNum) && Number.isFinite(lonNum) && !(latNum === 0 && lonNum === 0)) {
    window.jumpToExploreAt(latNum, lonNum, 13.0);
    return;
  }
  toast(`Locating "${item.name}"...`, "ok");
  try {
    const data = await api(
      `/api/discover/preview?source=${encodeURIComponent(item.source)}&source_id=${encodeURIComponent(item.source_id)}&name=${encodeURIComponent(item.name)}`
    );
    const lat = data.start?.lat ?? ((data.min_lat + data.max_lat) / 2);
    const lon = data.start?.lon ?? ((data.min_lon + data.max_lon) / 2);
    window.jumpToExploreAt(lat, lon, 13.0);
  } catch (err) {
    toast(`Could not locate trail coordinates: ${err.message}`, "err");
  }
};

window.previewSearchResult = async (key) => {
  const item = state.prefetchResults.find((r) => itemKey(r) === key);
  if (!item) return;
  const token = _previewGuard.begin();
  previewItem = item;
  pendingPreviewData = null;

  document.getElementById("preview-title").innerHTML = _elevTitleHtml(
    item.name, _normalizeRouteType(item.route_type));
  setGlobeLink(document.getElementById("preview-globe"), item.name, item.state || item.region, item.activities);
  document.getElementById("preview-meta").textContent = "Loading route geometry & elevation profile...";
  document.getElementById("btn-preview-download").disabled = true;
  document.getElementById("btn-preview-explore").disabled = true;
  previewLastCoords = null;
  document.getElementById("preview-elev-wrap").classList.add("hidden");
  document.getElementById("preview-modal").classList.remove("hidden");

  ensurePreviewMap();
  setTimeout(() => previewMap && previewMap.resize(), 60);

  try {
    const data = await api(
      `/api/discover/preview?source=${encodeURIComponent(item.source)}&source_id=${encodeURIComponent(item.source_id)}&name=${encodeURIComponent(item.name)}`
    );
    if (!_previewGuard.isCurrent(token)) return; // superseded by a newer preview
    document.getElementById("preview-title").innerHTML = _elevTitleHtml(
      item.name,
      _routeTypeLabel(_segmentsFromGeometry(data.geojson))
        || _normalizeRouteType(data.route_type));
    const metaParts = [
      `${data.state}, ${data.country}`,
      fmtDistWithType(data.distance_km, data.route_type),
      `Elev Gain: ${fmtElev(data.elevation_gain_m)}`,
    ];
    if (data.est_hike_min) metaParts.push(`${fmtDuration(data.est_hike_min, data.est_activity)} (${_estBasisTitle(data)})`);
    document.getElementById("preview-meta").textContent = metaParts.join(" • ");
    document.getElementById("btn-preview-download").disabled = false;
    const pLat = data.start?.lat ?? (data.min_lat != null && data.max_lat != null ? (data.min_lat + data.max_lat) / 2 : null);
    const pLon = data.start?.lon ?? (data.min_lon != null && data.max_lon != null ? (data.min_lon + data.max_lon) / 2 : null);
    if (pLat != null && pLon != null) {
      previewLastCoords = { lat: pLat, lon: pLon };
      document.getElementById("btn-preview-explore").disabled = false;
    }
    applyPreviewData(data);

    const elevWrap = document.getElementById("preview-elev-wrap");
    elevWrap.classList.remove("hidden");
    const eStats = [];
    if (data.min_ele_m != null && data.max_ele_m != null) {
      eStats.push(`Elevation: ${fmtElev(data.min_ele_m)} → ${fmtElev(data.max_ele_m)}`);
    }
    if (data.avg_grade_pct != null) {
      eStats.push(`Grade: ${data.avg_grade_pct}% avg / ${data.max_grade_pct}% max`);
    }
    document.getElementById("preview-elev-stats").textContent = eStats.join(" • ");
    activePreviewProfile = data;
    activePreviewChartCtrl = renderElevationChart(document.getElementById("preview-elev-chart"), data, (pt) => {
      setMapHoverDot(previewMap, previewMapLoaded, "preview-hover-dot", pt);
    });
  } catch (err) {
    if (!_previewGuard.isCurrent(token)) return;
    document.getElementById("preview-meta").textContent = `Preview failed: ${err.message}`;
    toast(err.message, "err");
  }
};

function closePreviewModal() {
  _previewGuard.invalidate();
  pendingPreviewData = null;
  document.getElementById("preview-modal").classList.add("hidden");
  previewItem = null;
}

document.getElementById("btn-close-preview-modal").addEventListener("click", closePreviewModal);
document.getElementById("preview-modal").addEventListener("click", (e) => {
  if (e.target.id === "preview-modal") closePreviewModal();
});

document.querySelectorAll("#preview-basemap-switcher .map-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#preview-basemap-switcher .map-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const chosen = btn.dataset.layer;
    if (previewMap && previewMapLoaded) {
      previewMap.setLayoutProperty("p-topo", "visibility", chosen === "topo" ? "visible" : "none");
      previewMap.setLayoutProperty("p-satellite", "visibility", chosen === "satellite" ? "visible" : "none");
    }
  });
});

document.getElementById("btn-preview-explore").addEventListener("click", () => {
  if (!previewLastCoords) return;
  const { lat, lon } = previewLastCoords;
  closePreviewModal();
  window.jumpToExploreAt(lat, lon, 13.0);
});

document.getElementById("btn-preview-download").addEventListener("click", async () => {
  if (!previewItem) return;
  const item = previewItem;
  try {
    const res = await api("/api/downloads/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: [
          {
            source: item.source,
            source_id: item.source_id,
            name: item.name,
            url: item.url,
          },
        ],
      }),
    });
    toast(`Queued '${item.name}' for download`);
    renderQueueStatus(res.status);
    closePreviewModal();
  } catch (err) {
    toast(err.message, "err");
  }
});

/* ==================== TRAIL IDEAS TAB ==================== */
let ideasItems = [];
let ideasExpandedGroups = new Set();

function renderIdeaCardHtml(it) {
  const cands = (it.candidates || []).map(
    (c) =>
      `<span class="idea-candidate">${globeButtonHtml(c, "")}<button type="button" class="idea-gpx-btn" data-action="find-gpx-idea" data-name="${escapeHtml(c)}">🔍 Find GPX: ${escapeHtml(c)}</button></span>`
  );
  return `
    <div class="idea-card">
      ${it.thumbnail ? `<img class="idea-thumb" src="${escapeHtml(safeUrl(it.thumbnail, { image: true }))}" alt="" loading="lazy" />` : ""}
      <div class="idea-body">
        <div class="idea-meta">
          <span class="mini-tag act">${escapeHtml(it.platform)}</span>
          <span>${escapeHtml([it.author, it.published].filter(Boolean).join(" • "))}</span>
        </div>
        <a class="idea-title" href="${escapeHtml(safeUrl(it.url))}" target="_blank" rel="noopener">${escapeHtml(it.title)} ↗</a>
        ${it.snippet ? `<div class="trail-desc">${escapeHtml(it.snippet)}</div>` : ""}
        <div class="idea-candidates">
          ${cands.join("")}
        </div>
      </div>
    </div>
  `;
}

function renderIdeasResults() {
  const container = document.getElementById("ideas-grid");
  const filterText = document.getElementById("ideas-filter").value.trim().toLowerCase();
  const groupBy = document.getElementById("ideas-group-by").value;

  const hasAny = ideasItems.length > 0;
  document.getElementById("ideas-filter").disabled = !hasAny;
  document.getElementById("btn-ideas-expand-all").disabled = !hasAny || groupBy === "none";
  document.getElementById("btn-ideas-collapse-all").disabled = !hasAny || groupBy === "none";

  const visible = ideasItems.filter((it) => {
    if (!filterText) return true;
    const hay = `${it.platform} ${it.author} ${it.title} ${it.snippet} ${(it.candidates || []).join(" ")}`.toLowerCase();
    return hay.includes(filterText);
  });

  if (!visible.length) {
    container.innerHTML = `<div class="empty-state">${
      hasAny ? "No trail ideas match your filter." : "No trail ideas found. Try another keyword!"
    }</div>`;
    return;
  }

  if (groupBy === "none") {
    container.innerHTML = `<div class="ideas-grid">${visible.map(renderIdeaCardHtml).join("")}</div>`;
    return;
  }

  const groups = new Map();
  for (const it of visible) {
    let label;
    if (groupBy === "date") {
      label = it.published && it.published.length >= 7 ? it.published.slice(0, 7) : "Undated";
    } else {
      label = it.platform || "Other";
    }
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(it);
  }

  const entries = [...groups.entries()].sort((a, b) => {
    if (groupBy === "date") {
      if (a[0] === "Undated") return 1;
      if (b[0] === "Undated") return -1;
      return b[0].localeCompare(a[0]); // Newest month first
    }
    return a[0].localeCompare(b[0]); // Alphabetical by platform
  });

  container.innerHTML = entries
    .map(([label, items]) => {
      const isOpen = ideasExpandedGroups.has(label);
      return `
        <div class="ideas-group">
          <div class="ideas-group-header" data-iglabel="${escapeHtml(label)}">
            <span><span class="group-chevron">${isOpen ? "▾" : "▸"}</span>${escapeHtml(label)} (${items.length})</span>
            <span class="muted small">${isOpen ? "Click to collapse" : "Click to expand"}</span>
          </div>
          ${isOpen ? `<div class="ideas-grid">${items.map(renderIdeaCardHtml).join("")}</div>` : ""}
        </div>
      `;
    })
    .join("");

  container.querySelectorAll(".ideas-group-header").forEach((hdr) => {
    hdr.addEventListener("click", () => {
      const lbl = hdr.dataset.iglabel;
      if (ideasExpandedGroups.has(lbl)) ideasExpandedGroups.delete(lbl);
      else ideasExpandedGroups.add(lbl);
      renderIdeasResults();
    });
  });
}

window.findGpxForIdea = (trailName) => {
  // Switch to Discover & Bulk Download tab, populate query, and trigger search
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
  const discoverBtn = document.querySelector('.tab-btn[data-tab="discover"]');
  if (discoverBtn) discoverBtn.classList.add("active");
  document.getElementById("tab-discover").classList.add("active");

  document.getElementById("discover-source").value = "all";
  updateSourceDescription();
  document.getElementById("discover-query").value = trailName;
  runPrefetch();
};

async function runIdeasSearch() {
  const q = document.getElementById("ideas-query").value.trim();
  const recency = document.getElementById("ideas-recency").value;
  if (!q) {
    toast("Enter a keyword like 'Arizona hike' or 'Phoenix MTB' first", "warn");
    return;
  }

  const btn = document.getElementById("btn-ideas-search");
  const grid = document.getElementById("ideas-grid");
  const statusEl = document.getElementById("ideas-status");
  const ctrl = new AbortController();
  btn.disabled = true;
  btn.textContent = "Searching...";
  bgTaskStart("ideas", `Finding trail ideas for "${q}"...`, () => {
    ctrl.abort();
    toast("Stopped trail ideas search");
  });
  grid.innerHTML = `<div class="empty-state">Searching for recent trail ideas...</div>`;

  try {
    const res = await api(
      `/api/ideas/search?query=${encodeURIComponent(q)}&recency=${encodeURIComponent(recency)}`,
      { signal: ctrl.signal }
    );
    const activeList = (res.sources_active || []).join(" • ");
    const tip =
      !res.has_youtube_key && !res.has_web_key
        ? " — Tip: Add a free YouTube or Brave Search API key in Settings to include recent YouTube, Reddit, Strava & Trailforks posts."
        : "";
    statusEl.textContent = `Found ${res.count} idea(s) via ${activeList}${tip}`;

    ideasItems = res.ideas || [];
    ideasExpandedGroups.clear();
    document.getElementById("ideas-filter").value = "";
    renderIdeasResults();
  } catch (err) {
    if (err?.name === "AbortError") {
      grid.innerHTML = `<div class="empty-state">Search stopped.</div>`;
    } else {
      toast(`Ideas search failed: ${err.message}`, "err");
      grid.innerHTML = `<div class="empty-state">Search failed: ${escapeHtml(err.message)}</div>`;
    }
  } finally {
    bgTaskEnd("ideas");
    btn.disabled = false;
    btn.textContent = "Find Trail Ideas";
  }
}

document.getElementById("btn-ideas-search").addEventListener("click", runIdeasSearch);
document.getElementById("ideas-query").addEventListener("keydown", (e) => {
  if (e.key === "Enter") runIdeasSearch();
});
document.getElementById("ideas-filter").addEventListener("input", debounce120(renderIdeasResults));
document.getElementById("ideas-group-by").addEventListener("change", () => {
  ideasExpandedGroups.clear();
  renderIdeasResults();
});
document.getElementById("btn-ideas-expand-all").addEventListener("click", () => {
  const groupBy = document.getElementById("ideas-group-by").value;
  for (const it of ideasItems) {
    const lbl = groupBy === "date" ? (it.published && it.published.length >= 7 ? it.published.slice(0, 7) : "Undated") : (it.platform || "Other");
    ideasExpandedGroups.add(lbl);
  }
  renderIdeasResults();
});
document.getElementById("btn-ideas-collapse-all").addEventListener("click", () => {
  ideasExpandedGroups.clear();
  renderIdeasResults();
});

document.querySelectorAll(".ideas-quick-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const q = document.getElementById("ideas-query").value.trim() || "Arizona hike";
    const enc = encodeURIComponent(q);
    const tag = encodeURIComponent(q.replace(/[^A-Za-z0-9]/g, "").toLowerCase());
    const urls = {
      youtube: `https://www.youtube.com/results?search_query=${enc}&sp=CAISBAgEEAE%253D`,
      reddit: `https://www.reddit.com/search/?q=${enc}&sort=new`,
      strava: `https://www.google.com/search?q=${encodeURIComponent(`site:strava.com/routes ${q}`)}`,
      trailforks: `https://www.trailforks.com/search/?search=${enc}`,
      instagram: `https://www.instagram.com/explore/tags/${tag}/`,
    };
    window.open(urls[btn.dataset.site] || urls.youtube, "_blank", "noopener");
  });
});

/* ==================== GPX EDITOR MODAL ==================== */
let editorMap = null;
let editorMapLoaded = false;
let editorOriginal = null;
let editorSegments = [];
let editorSegmentOrigins = [];
let editorWaypoints = [];
let editorDraftSeg = [];
let editorMode = "move"; // move | shift | add-seg | waypoint
let editorVertexMarkers = [];
let editorWptMarkers = [];
let editorShiftDrag = null;
let _editorCleanSnapshot = null;
let editorSelectedVertex = null; // { sIdx, pIdx } | null
let editorUndoStack = [];
let editorRedoStack = [];
const EDITOR_UNDO_CAP = 50;
let _editorSuppressMapClickUntil = 0;
let _editorTouchTap = null;
let _editorLastNudge = null; // { sIdx, pIdx, at } for undo coalescing
let editorSelectedSegment = -1; // index into editorSegments, -1 = none
let editorSegmentTrims = []; // parallel to editorSegments: {start, end} pts removed per segment
let editorLastClickLngLat = null; // {lat, lon} of last map click (split/trim target)
let editorSplitArmed = false; // next map click splits the selected segment there
let editorTrimClickTarget = null; // "start" | "end" | null: next click sets that global trim
let editorSpaceHeld = false; // hold-space temporary pan in any mode
let editorRightPan = null; // right-drag pan state {startX, startY, centerPx}
let _editorSnapCache = null; // { zoom, index } projected-point grid; see _findEditorSnapPoint
let _editorWptEditIdx = null; // waypoint index open in the popover, or null

function haversineKmJs(lat1, lon1, lat2, lon2) {
  const R = 6371.0;
  const dLat = ((lat2 - lat1) * Math.PI) / 180;
  const dLon = ((lon2 - lon1) * Math.PI) / 180;
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos((lat1 * Math.PI) / 180) * Math.cos((lat2 * Math.PI) / 180) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

/* ---- Editor undo/redo (snapshot stack, cap 50) ----
   Snapshot covers segments + origins + waypoints + trim + draft
   (plus the selected vertex, so undo lands selection sensibly).
   Every mutating op calls _editorPushUndo() BEFORE it mutates.
   Exposed on window so other editor areas can do the same. */
function _editorStateSnapshot() {
  const deep = (v) => JSON.parse(JSON.stringify(v));
  return {
    segments: deep(editorSegments),
    origins: [...editorSegmentOrigins],
    waypoints: deep(editorWaypoints),
    draft: deep(editorDraftSeg),
    trimStart: Number(document.getElementById("ed-trim-start")?.value || 0),
    trimEnd: Number(document.getElementById("ed-trim-end")?.value || 0),
    selected: editorSelectedVertex ? { ...editorSelectedVertex } : null,
    segTrims: typeof editorSegmentTrims !== "undefined" ? deep(editorSegmentTrims) : [],
    selectedSegment: typeof editorSelectedSegment !== "undefined" ? editorSelectedSegment : -1,
  };
}

function _validateEditorSelection() {
  if (!editorSelectedVertex) return;
  const seg = editorSegments[editorSelectedVertex.sIdx];
  if (!seg || editorSelectedVertex.pIdx < 0 || editorSelectedVertex.pIdx >= seg.length) {
    editorSelectedVertex = null;
  }
}

function _updateEditorUndoButtons() {
  const undoBtn = document.getElementById("btn-ed-undo");
  const redoBtn = document.getElementById("btn-ed-redo");
  const delBtn = document.getElementById("btn-ed-delete-vertex");
  if (undoBtn) undoBtn.disabled = editorUndoStack.length === 0;
  if (redoBtn) redoBtn.disabled = editorRedoStack.length === 0;
  if (delBtn) {
    _validateEditorSelection();
    const seg = editorSelectedVertex ? editorSegments[editorSelectedVertex.sIdx] : null;
    delBtn.disabled = !seg || seg.length <= 2;
  }
}

function _applyEditorStateSnapshot(snap) {
  const deep = (v) => JSON.parse(JSON.stringify(v));
  editorSegments = deep(snap.segments);
  editorSegmentOrigins = [...snap.origins];
  editorWaypoints = deep(snap.waypoints);
  editorDraftSeg = deep(snap.draft);
  editorSelectedVertex = snap.selected ? { ...snap.selected } : null;
  if (typeof editorSegmentTrims !== "undefined") editorSegmentTrims = snap.segTrims ? deep(snap.segTrims)
    : editorSegments.map(() => ({ start: 0, end: 0 }));
  if (typeof editorSelectedSegment !== "undefined") editorSelectedSegment = typeof snap.selectedSegment === "number" ? snap.selectedSegment : -1;
  const sEl = document.getElementById("ed-trim-start");
  const eEl = document.getElementById("ed-trim-end");
  if (sEl) sEl.value = snap.trimStart || 0;
  if (eEl) eEl.value = snap.trimEnd || 0;
  syncEditorTrimSliders(); // clamp only — restored trim is preserved
  _validateEditorSelection();
  _updateEditorUndoButtons();
  renderEditorGeometry();
}

function _editorPushUndo() {
  editorUndoStack.push(_editorStateSnapshot());
  while (editorUndoStack.length > EDITOR_UNDO_CAP) editorUndoStack.shift();
  editorRedoStack = [];
  _updateEditorUndoButtons();
}

function _editorUndo() {
  if (!editorUndoStack.length) return false;
  editorRedoStack.push(_editorStateSnapshot());
  while (editorRedoStack.length > EDITOR_UNDO_CAP) editorRedoStack.shift();
  _applyEditorStateSnapshot(editorUndoStack.pop());
  return true;
}

function _editorRedo() {
  if (!editorRedoStack.length) return false;
  editorUndoStack.push(_editorStateSnapshot());
  while (editorUndoStack.length > EDITOR_UNDO_CAP) editorUndoStack.shift();
  _applyEditorStateSnapshot(editorRedoStack.pop());
  return true;
}
if (typeof window !== "undefined") window._editorPushUndo = _editorPushUndo;
if (typeof window !== "undefined") window._editorUndo = _editorUndo;
if (typeof window !== "undefined") window._editorRedo = _editorRedo;

function _selectEditorVertex(sIdx, pIdx) {
  const seg = editorSegments[sIdx];
  if (!seg || pIdx < 0 || pIdx >= seg.length) {
    editorSelectedVertex = null;
  } else {
    editorSelectedVertex = { sIdx, pIdx };
  }
  for (const m of editorVertexMarkers) {
    const el = m.getElement();
    const on = Boolean(editorSelectedVertex) &&
      Number(el.dataset.sIdx) === sIdx && Number(el.dataset.pIdx) === pIdx;
    el.classList.toggle("selected", on);
    el.setAttribute("aria-pressed", on ? "true" : "false");
  }
  _updateEditorUndoButtons();
}

function _focusSelectedEditorVertex() {
  if (!editorSelectedVertex) return;
  for (const m of editorVertexMarkers) {
    const el = m.getElement();
    if (Number(el.dataset.sIdx) === editorSelectedVertex.sIdx &&
        Number(el.dataset.pIdx) === editorSelectedVertex.pIdx) {
      el.focus({ preventScroll: true });
      return;
    }
  }
}

function _deleteEditorVertex(sIdx, pIdx) {
  const seg = editorSegments[sIdx];
  if (!seg || pIdx < 0 || pIdx >= seg.length) return false;
  if (seg.length <= 2) {
    toast("A segment needs at least 2 points — cannot delete this vertex.", "warn");
    return false;
  }
  _editorPushUndo();
  seg.splice(pIdx, 1);
  if ((editorSegmentOrigins[sIdx] || "original") === "original") {
    editorSegmentOrigins[sIdx] = "modified";
  }
  editorSelectedVertex = { sIdx, pIdx: Math.min(pIdx, seg.length - 1) };
  syncEditorTrimSliders();
  _updateEditorUndoButtons();
  renderEditorGeometry();
  return true;
}

function _insertEditorVertex(sIdx, insertIdx, point) {
  const seg = editorSegments[sIdx];
  if (!seg || insertIdx < 1 || insertIdx > seg.length - 1) return false;
  _editorPushUndo();
  seg.splice(insertIdx, 0, point);
  if ((editorSegmentOrigins[sIdx] || "original") === "original") {
    editorSegmentOrigins[sIdx] = "modified";
  }
  editorSelectedVertex = { sIdx, pIdx: insertIdx };
  syncEditorTrimSliders();
  _updateEditorUndoButtons();
  renderEditorGeometry();
  return true;
}

/* Nearest point on segment AB to (x, y) in any planar units (pixels here).
   Returns the clamped projection, its parameter t in [0, 1], and distance. */
function _nearestPointOnSegmentJs(x, y, ax, ay, bx, by) {
  const dx = bx - ax;
  const dy = by - ay;
  const lenSq = dx * dx + dy * dy;
  let t = lenSq === 0 ? 0 : ((x - ax) * dx + (y - ay) * dy) / lenSq;
  t = Math.max(0, Math.min(1, t));
  const nx = ax + t * dx;
  const ny = ay + t * dy;
  return { x: nx, y: ny, t, distance: Math.hypot(x - nx, y - ny) };
}

/* ---- Time restamping for Reverse / Out & Back ----
   Reversing points makes their timestamps run backwards. Restamp so
   times are monotonic while the total duration (last - first) and the
   start time are preserved exactly, with the original pacing mirrored. */
function _editorPointTimeMs(p) {
  if (!p || !p.time) return null;
  const ms = Date.parse(p.time);
  return Number.isFinite(ms) ? ms : null;
}

function _makeEditorTimesMonotonicJs(points) {
  let prev = null;
  for (const p of points) {
    const ms = _editorPointTimeMs(p);
    if (ms === null) continue;
    const clamped = prev === null ? ms : Math.max(prev, ms);
    if (clamped !== ms) p.time = new Date(clamped).toISOString();
    prev = clamped;
  }
}

function _fillNullEditorTimesJs(points) {
  // Interpolate interior untimed points between timed neighbours
  // (weighted by distance, index fraction when distance is degenerate).
  let i = 0;
  while (i < points.length) {
    if (_editorPointTimeMs(points[i]) !== null) { i++; continue; }
    let j = i;
    while (j < points.length && _editorPointTimeMs(points[j]) === null) j++;
    if (i > 0 && j < points.length) {
      const t0 = _editorPointTimeMs(points[i - 1]);
      const t1 = _editorPointTimeMs(points[j]);
      const weights = [];
      let total = 0;
      for (let k = i; k <= j; k++) {
        total += haversineKmJs(points[k - 1].lat, points[k - 1].lon, points[k].lat, points[k].lon);
        weights.push(total);
      }
      for (let k = i; k < j; k++) {
        const frac = total > 0 ? weights[k - i] / total : (k - i + 1) / (j - i + 1);
        points[k].time = new Date(Math.round(t0 + frac * (t1 - t0))).toISOString();
      }
    }
    i = j;
  }
}

function _restampReversedTimesJs(segments) {
  // Segments/points are already in reversed order carrying old times:
  // reflect each time around the midpoint (start + end - t).
  const flat = segments.flat();
  const times = flat.map(_editorPointTimeMs).filter((ms) => ms !== null);
  if (times.length >= 2) {
    const start = Math.min(...times);
    const end = Math.max(...times);
    if (end > start) {
      for (const p of flat) {
        const ms = _editorPointTimeMs(p);
        if (ms !== null) p.time = new Date(start + end - ms).toISOString();
      }
    }
  }
  _makeEditorTimesMonotonicJs(flat);
  _fillNullEditorTimesJs(flat);
  return segments;
}

function _buildOutAndBackSegmentJs(flat) {
  // Out along flat, back along its reverse. Total duration is preserved:
  // each leg takes half the original duration, return pacing mirrored.
  const out = flat.map((p) => ({ ...p }));
  const back = [...flat].reverse().slice(1).map((p) => ({ ...p }));
  const points = [...out, ...back];
  const times = flat.map(_editorPointTimeMs).filter((ms) => ms !== null);
  if (times.length >= 2) {
    const start = Math.min(...times);
    const end = Math.max(...times);
    const duration = end - start;
    if (duration > 0) {
      for (const p of out) {
        const ms = _editorPointTimeMs(p);
        if (ms !== null) p.time = new Date(Math.round(start + (ms - start) / 2)).toISOString();
      }
      for (const p of back) {
        const ms = _editorPointTimeMs(p);
        if (ms !== null) {
          p.time = new Date(Math.round(start + duration / 2 + (end - ms) / 2)).toISOString();
        }
      }
    }
  }
  _makeEditorTimesMonotonicJs(points);
  _fillNullEditorTimesJs(points);
  return points;
}

/* ---- Join a finished draft onto existing segment endpoint(s) ----
   Pure: returns { segments, origins, joined: true, sIdx } with fresh
   point copies, or null when neither draft endpoint coincides with an
   existing segment endpoint (caller then appends it as a new segment).
   Both-ends matches bridge two segments into one (or close a loop). */
function _joinDraftToSegmentsJs(segments, origins, draft) {
  if (!draft || draft.length < 2 || !segments.length) return null;
  const copySegs = segments.map((seg) => seg.map((p) => ({ ...p })));
  const copyOrigins = [...origins];
  const samePt = (a, b) => Math.abs(a.lat - b.lat) <= 1e-6 && Math.abs(a.lon - b.lon) <= 1e-6;
  const findMatch = (pt) => {
    for (let sIdx = 0; sIdx < copySegs.length; sIdx++) {
      const seg = copySegs[sIdx];
      if (!seg.length) continue;
      if (samePt(pt, seg[0])) return { sIdx, atStart: true };
      if (samePt(pt, seg[seg.length - 1])) return { sIdx, atStart: false };
    }
    return null;
  };
  const mergeOrigin = (a, b) =>
    (a === "added" && b === "added") ? "added" : "modified";
  const draftCopy = draft.map((p) => ({ ...p }));
  const mStart = findMatch(draftCopy[0]);
  const mEnd = findMatch(draftCopy[draftCopy.length - 1]);
  if (!mStart && !mEnd) return null;

  if (mStart && mEnd && mStart.sIdx === mEnd.sIdx) {
    // Both ends on one segment: close/extend the loop in draft order,
    // orienting the segment so the draft start attaches at its end.
    const sIdx = mStart.sIdx;
    let seg = copySegs[sIdx];
    if (mStart.atStart && !mEnd.atStart) seg = [...seg].reverse();
    else if (mStart.atStart && mEnd.atStart) seg = [...seg].reverse();
    // mStart at end: draft appends as-is (ends back at seg start = loop,
    // or at seg end when the draft itself is a closed loop).
    copySegs[sIdx] = [...seg, ...draftCopy.slice(1)];
    copyOrigins[sIdx] = mergeOrigin(copyOrigins[sIdx] || "original", "added");
    return { segments: copySegs, origins: copyOrigins, joined: true, sIdx };
  }

  if (mStart && mEnd) {
    // Bridge: orient A so its match is last, B so its match is first.
    const aIdx = mStart.sIdx;
    const bIdx = mEnd.sIdx;
    let a = copySegs[aIdx];
    let b = copySegs[bIdx];
    if (mStart.atStart) a = [...a].reverse();
    if (!mEnd.atStart) b = [...b].reverse();
    const merged = [...a, ...draftCopy.slice(1, -1), ...b];
    const keepIdx = Math.min(aIdx, bIdx);
    const dropIdx = Math.max(aIdx, bIdx);
    copySegs[keepIdx] = merged;
    copyOrigins[keepIdx] = mergeOrigin(copyOrigins[aIdx] || "original", copyOrigins[bIdx] || "original");
    copySegs.splice(dropIdx, 1);
    copyOrigins.splice(dropIdx, 1);
    return { segments: copySegs, origins: copyOrigins, joined: true, sIdx: keepIdx };
  }

  const m = mStart || mEnd;
  const sIdx = m.sIdx;
  const seg = copySegs[sIdx];
  if (mStart && !m.atStart) {
    copySegs[sIdx] = [...seg, ...draftCopy.slice(1)]; // draft extends the end
  } else if (mStart && m.atStart) {
    copySegs[sIdx] = [...[...draftCopy].reverse().slice(0, -1), ...seg];
  } else if (mEnd && m.atStart) {
    copySegs[sIdx] = [...draftCopy.slice(0, -1), ...seg]; // draft leads into start
  } else {
    copySegs[sIdx] = [...seg, ...[...draftCopy].reverse().slice(1)];
  }
  copyOrigins[sIdx] = mergeOrigin(copyOrigins[sIdx] || "original", "added");
  return { segments: copySegs, origins: copyOrigins, joined: true, sIdx };
}

function _finishEditorDraftSegment() {
  // Caller guarantees editorDraftSeg.length >= 2. Pushes undo first, so
  // finishing (including an auto-join) is one undoable step.
  _editorPushUndo();
  const joined = _joinDraftToSegmentsJs(editorSegments, editorSegmentOrigins, editorDraftSeg);
  if (joined) {
    editorSegments = joined.segments;
    editorSegmentOrigins = joined.origins;
  } else {
    editorSegments.push(editorDraftSeg.map((p) => ({ ...p })));
    editorSegmentOrigins.push("added");
  }
  editorDraftSeg = [];
  editorSelectedVertex = null;
  syncEditorTrimSliders();
  renderEditorGeometry();
  return Boolean(joined);
}

/* editor-segment-pure:start (node-extractable, no DOM/map deps) */
function _dpSimplifyJs(points, toleranceM) {
  // Douglas-Peucker in local equirectangular meters; endpoints always kept.
  if (!points || points.length <= 2 || !(toleranceM > 0)) return points ? [...points] : [];
  const lat0 = (points[0].lat * Math.PI) / 180;
  const kx = 111320 * Math.cos(lat0);
  const ky = 111132;
  const xy = points.map((pt) => [pt.lon * kx, pt.lat * ky]);
  const keep = new Array(points.length).fill(false);
  keep[0] = keep[points.length - 1] = true;
  const stack = [[0, points.length - 1]];
  while (stack.length) {
    const [a, b] = stack.pop();
    const [ax, ay] = xy[a];
    const dx = xy[b][0] - ax;
    const dy = xy[b][1] - ay;
    const len2 = dx * dx + dy * dy;
    let worst = -1;
    let worstDist = toleranceM;
    for (let i = a + 1; i < b; i++) {
      let dist;
      if (len2 === 0) {
        dist = Math.hypot(xy[i][0] - ax, xy[i][1] - ay);
      } else {
        const t = Math.max(0, Math.min(1, ((xy[i][0] - ax) * dx + (xy[i][1] - ay) * dy) / len2));
        dist = Math.hypot(xy[i][0] - (ax + t * dx), xy[i][1] - (ay + t * dy));
      }
      if (dist > worstDist) { worstDist = dist; worst = i; }
    }
    if (worst > 0) {
      keep[worst] = true;
      stack.push([a, worst], [worst, b]);
    }
  }
  return points.filter((_, i) => keep[i]);
}

function _applySegmentTrimJs(seg, trim) {
  // Per-segment trim: drop trim.start pts from the head, trim.end from the
  // tail, always keeping at least 2 points (end yields first, then start).
  if (!seg || seg.length <= 2) return seg ? [...seg] : [];
  let start = Math.max(0, Math.floor((trim && trim.start) || 0));
  let end = Math.max(0, Math.floor((trim && trim.end) || 0));
  start = Math.min(start, seg.length - 2);
  end = Math.min(end, seg.length - 2 - start);
  return seg.slice(start, seg.length - end);
}

function _trimRemovedStatsJs(seg, count, fromEnd) {
  // Distance/time a head (fromEnd=false) or tail trim of `count` points
  // removes, including the boundary edge to the first kept point.
  const n = seg ? seg.length : 0;
  const c = Math.max(0, Math.min(Math.floor(count || 0), Math.max(0, n - 2)));
  if (!n || c === 0) return { points: 0, km: 0, seconds: 0 };
  const R = 6371.0;
  const edgeKm = (a, b) => {
    const dLat = ((b.lat - a.lat) * Math.PI) / 180;
    const dLon = ((b.lon - a.lon) * Math.PI) / 180;
    const h = Math.sin(dLat / 2) ** 2 +
      Math.cos((a.lat * Math.PI) / 180) * Math.cos((b.lat * Math.PI) / 180) * Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.atan2(Math.sqrt(h), Math.sqrt(1 - h));
  };
  let km = 0;
  const i0 = fromEnd ? n - c - 1 : 0;
  const i1 = fromEnd ? n - 2 : c - 1;
  for (let i = i0; i <= i1; i++) km += edgeKm(seg[i], seg[i + 1]);
  const tA = Date.parse(fromEnd ? seg[n - c - 1].time : seg[0].time);
  const tB = Date.parse(fromEnd ? seg[n - 1].time : seg[c].time);
  const seconds = Number.isFinite(tA) && Number.isFinite(tB) && tB >= tA ? (tB - tA) / 1000 : null;
  return { points: c, km, seconds };
}

function _nearestPointIndexJs(seg, lat, lon) {
  if (!seg || !seg.length) return -1;
  const kx = Math.cos((lat * Math.PI) / 180);
  let best = 0;
  let bestD = Infinity;
  for (let i = 0; i < seg.length; i++) {
    const d = ((seg[i].lon - lon) * kx) ** 2 + (seg[i].lat - lat) ** 2;
    if (d < bestD) { bestD = d; best = i; }
  }
  return best;
}

function _splitSegmentAtJs(seg, idx) {
  // Split at vertex idx (shared by both halves); null if either half < 2 pts.
  if (!seg || idx < 1 || idx > seg.length - 2) return null;
  return [seg.slice(0, idx + 1), seg.slice(idx)];
}

function _mergeSegmentsJs(a, b) {
  if (!a || !a.length) return b ? [...b] : [];
  if (!b || !b.length) return [...a];
  const last = a[a.length - 1];
  const jointDup = Math.abs(last.lat - b[0].lat) < 1e-6 && Math.abs(last.lon - b[0].lon) < 1e-6;
  return [...a, ...(jointDup ? b.slice(1) : b)];
}

function _closeLoopJs(seg) {
  // Append a copy of the start point (time cleared: it would run backwards).
  if (!seg || seg.length < 3) return null;
  const first = seg[0];
  const last = seg[seg.length - 1];
  if (Math.abs(last.lat - first.lat) < 1e-6 && Math.abs(last.lon - first.lon) < 1e-6) return null;
  return [...seg, { ...first, time: null }];
}

function _shiftedCoordsJs(origSegs, origWpts, dLat, dLon, roundPlaces) {
  // Apply a drag-origin delta to the ORIGINAL coords (never incrementally),
  // rounding only when roundPlaces is set (once, on release).
  const fix = (v) => (roundPlaces == null ? v : Number(v.toFixed(roundPlaces)));
  return {
    segments: (origSegs || []).map((seg) =>
      seg.map((pt) => ({ ...pt, lat: fix(pt.lat + dLat), lon: fix(pt.lon + dLon), ele: null }))),
    waypoints: (origWpts || []).map((wp) => ({ ...wp, lat: fix(wp.lat + dLat), lon: fix(wp.lon + dLon) })),
  };
}
/* editor-segment-pure:end */

function _editorPushUndoGuard() {
  // Undo stack lives in parallel work; call it when present, no-op standalone.
  if (typeof window !== "undefined" && typeof window._editorPushUndo === "function") {
    window._editorPushUndo();
  }
}

function _ensureSegmentTrims() {
  while (editorSegmentTrims.length < editorSegments.length) editorSegmentTrims.push({ start: 0, end: 0 });
  editorSegmentTrims.length = editorSegments.length;
  return editorSegmentTrims;
}

function _markSegmentModified(idx) {
  if ((editorSegmentOrigins[idx] || "original") === "original") editorSegmentOrigins[idx] = "modified";
}

/* ---- editor pure helpers (node-tested in tests/test_editor_ux.py) ---- */
// Live-stats math: distance, elevation gain/loss (null elevations are
// skipped — the next known elevation is compared with the last known one —
// and counted as holes), and distance delta vs the original segments.
function computeEditorStats(activeSegs, originalSegs) {
  let totalKm = 0;
  let totalPts = 0;
  let gainM = 0;
  let lossM = 0;
  let eleHoles = 0;
  for (const seg of activeSegs || []) {
    totalPts += seg.length;
    let lastEle = null;
    for (let i = 0; i < seg.length; i++) {
      if (i > 0) totalKm += haversineKmJs(seg[i - 1].lat, seg[i - 1].lon, seg[i].lat, seg[i].lon);
      const ele = seg[i].ele;
      if (ele === null || ele === undefined || !Number.isFinite(Number(ele))) {
        eleHoles++;
        continue;
      }
      const e = Number(ele);
      if (lastEle !== null) {
        if (e > lastEle) gainM += e - lastEle;
        else lossM += lastEle - e;
      }
      lastEle = e;
    }
  }
  let originalKm = null;
  if (originalSegs && originalSegs.length) {
    originalKm = 0;
    for (const seg of originalSegs) {
      for (let i = 1; i < seg.length; i++) {
        originalKm += haversineKmJs(seg[i - 1].lat, seg[i - 1].lon, seg[i].lat, seg[i].lon);
      }
    }
  }
  return {
    totalKm,
    totalPts,
    gainM,
    lossM,
    eleHoles,
    originalKm,
    deltaKm: originalKm === null ? null : totalKm - originalKm,
  };
}

// Snap spatial index: projected points bucketed into a uniform grid so a
// hover query only inspects cells overlapping the snap radius instead of
// projecting every trail point on every mousemove.
const EDITOR_SNAP_CELL_PX = 32;
// Numeric cell key (string keys measurably slow the 50k-point build).
// Offsets keep off-screen negative cells unique at any practical zoom.
function _editorSnapCellKey(cx, cy) {
  return (cx + 2097152) * 4194304 + (cy + 2097152);
}
// Flat typed arrays, not per-point objects: allocating 50k point objects
// made the one-time build costlier than the queries it saves.
function buildEditorSnapIndex(segments, projectFn) {
  let count = 0;
  for (const seg of segments) count += seg.length;
  const xs = new Float64Array(count);
  const ys = new Float64Array(count);
  const lats = new Float64Array(count);
  const lons = new Float64Array(count);
  const endpoints = new Uint8Array(count);
  const cells = new Map();
  let idx = 0;
  for (const seg of segments) {
    for (let i = 0; i < seg.length; i++, idx++) {
      const pt = seg[i];
      const px = projectFn(pt.lon, pt.lat);
      xs[idx] = px.x; ys[idx] = px.y; lats[idx] = pt.lat; lons[idx] = pt.lon;
      endpoints[idx] = i === 0 || i === seg.length - 1 ? 1 : 0;
      const key = _editorSnapCellKey(
        Math.floor(px.x / EDITOR_SNAP_CELL_PX), Math.floor(px.y / EDITOR_SNAP_CELL_PX));
      let bucket = cells.get(key);
      if (!bucket) { bucket = []; cells.set(key, bucket); }
      bucket.push(idx);
    }
  }
  return { cells, count, xs, ys, lats, lons, endpoints };
}

// Preserves the original snap semantics exactly: any segment endpoint
// within maxPx+4 wins (nearest such endpoint); otherwise the nearest
// interior point strictly within maxPx.
function queryEditorSnapIndex(index, cursorPx, maxPx = 18) {
  if (!index) return null;
  const radius = maxPx + 4;
  const cx0 = Math.floor((cursorPx.x - radius) / EDITOR_SNAP_CELL_PX);
  const cx1 = Math.floor((cursorPx.x + radius) / EDITOR_SNAP_CELL_PX);
  const cy0 = Math.floor((cursorPx.y - radius) / EDITOR_SNAP_CELL_PX);
  const cy1 = Math.floor((cursorPx.y + radius) / EDITOR_SNAP_CELL_PX);
  let bestEndpoint = -1;
  let bestEndpointDist = Infinity;
  let bestInterior = -1;
  let bestInteriorDist = maxPx;
  for (let cx = cx0; cx <= cx1; cx++) {
    for (let cy = cy0; cy <= cy1; cy++) {
      const bucket = index.cells.get(_editorSnapCellKey(cx, cy));
      if (!bucket) continue;
      for (const idx of bucket) {
        const d = Math.hypot(index.xs[idx] - cursorPx.x, index.ys[idx] - cursorPx.y);
        if (index.endpoints[idx]) {
          if (d <= radius && d < bestEndpointDist) { bestEndpointDist = d; bestEndpoint = idx; }
        } else if (d < bestInteriorDist) {
          bestInteriorDist = d; bestInterior = idx;
        }
      }
    }
  }
  const best = bestEndpoint >= 0 ? bestEndpoint : bestInterior;
  return best >= 0
    ? { lat: index.lats[best], lon: index.lons[best], isEndpoint: Boolean(index.endpoints[best]) }
    : null;
}
/* ---- end editor pure helpers ---- */

function _invalidateEditorSnapCache() {
  _editorSnapCache = null;
}

function getTrimmedEditorSegments() {
  if (!editorSegments.length) return [];
  const startSlider = Number(document.getElementById("ed-trim-start").value || 0);
  const endSlider = Number(document.getElementById("ed-trim-end").value || 0);
  _ensureSegmentTrims();
  // Per-segment trims first, then the global start/end sliders on top.
  const out = editorSegments.map((seg, idx) => _applySegmentTrimJs(seg, editorSegmentTrims[idx]));
  if (out.length === 1) {
    const s = out[0];
    const i0 = Math.min(startSlider, Math.max(0, s.length - 2));
    const i1 = Math.max(i0 + 2, s.length - endSlider);
    out[0] = s.slice(i0, i1);
  } else {
    if (startSlider > 0 && out[0].length > 2) {
      out[0] = out[0].slice(Math.min(startSlider, out[0].length - 2));
    }
    if (endSlider > 0 && out[out.length - 1].length > 2) {
      const last = out[out.length - 1];
      out[out.length - 1] = last.slice(0, Math.max(2, last.length - endSlider));
    }
  }
  return out;
}

function clearEditorMarkers() {
  for (const m of editorVertexMarkers) m.remove();
  editorVertexMarkers = [];
  for (const m of editorWptMarkers) m.remove();
  editorWptMarkers = [];
}

function getTrimmedOrigins() {
  const startSlider = Number(document.getElementById("ed-trim-start").value || 0);
  const endSlider = Number(document.getElementById("ed-trim-end").value || 0);
  _ensureSegmentTrims();
  return editorSegments.map((_, idx) => {
    let orig = editorSegmentOrigins[idx] || "original";
    if (orig === "original") {
      const t = editorSegmentTrims[idx] || { start: 0, end: 0 };
      if (t.start > 0 || t.end > 0 ||
          (idx === 0 && startSlider > 0) || (idx === editorSegments.length - 1 && endSlider > 0)) {
        orig = "modified";
      }
    }
    return orig;
  });
}

function _syncEditorTrimSliderA11y() {
  const sEl = document.getElementById("ed-trim-start");
  const eEl = document.getElementById("ed-trim-end");
  if (sEl) sEl.setAttribute("aria-valuetext", `${Number(sEl.value || 0)} points trimmed from start`);
  if (eEl) eEl.setAttribute("aria-valuetext", `${Number(eEl.value || 0)} points trimmed from end`);
}


function _editorLineFeatures(activeSegs, activeOrigins) {
  return activeSegs
    .map((s, idx) => ({ s, idx, origin: activeOrigins[idx] || "original" }))
    .filter(({ s }) => s.length >= 2)
    .map(({ s, idx, origin }) => ({
      type: "Feature",
      geometry: { type: "LineString", coordinates: s.map((p) => [p.lon, p.lat]) },
      properties: { idx, origin, selected: idx === editorSelectedSegment ? 1 : 0 },
    }));
}

function renderEditorGeometry(opts) {
  // opts.markers === false: line-only update during drags; vertex/waypoint
  // markers are rebuilt by the full render on release.
  const rebuildMarkers = !opts || opts.markers !== false;
  if (rebuildMarkers) _invalidateEditorSnapCache();
  _syncEditorTrimSliderA11y();
  _validateEditorSelection();
  _updateEditorUndoButtons();
  if (editorSelectedSegment >= editorSegments.length) editorSelectedSegment = -1;
  _updateTrimReadouts();
  _updateSegmentToolbar();
  if (!editorMap || !editorMapLoaded) return;
  const activeSegs = getTrimmedEditorSegments();
  const activeOrigins = getTrimmedOrigins();
  const lineFeats = _editorLineFeatures(activeSegs, activeOrigins);

  editorMap.getSource("ed-lines").setData({ type: "FeatureCollection", features: lineFeats });

  const draftFeats =
    editorDraftSeg.length >= 2
      ? [{ type: "Feature", geometry: { type: "LineString", coordinates: editorDraftSeg.map((p) => [p.lon, p.lat]) }, properties: {} }]
      : [];
  editorMap.getSource("ed-draft").setData({ type: "FeatureCollection", features: draftFeats });

  if (editorMap.getSource("ed-draft-pts")) {
    editorMap.getSource("ed-draft-pts").setData({
      type: "FeatureCollection",
      features: editorDraftSeg.map((p) => ({
        type: "Feature",
        geometry: { type: "Point", coordinates: [p.lon, p.lat] },
        properties: {},
      })),
    });
  }

  // Live stats (aria-live=polite in markup): distance, elevation gain/loss
  // with missing-elevation holes, and distance delta vs the original trail.
  const stats = computeEditorStats(activeSegs, editorOriginal?.segments);
  const mi = stats.totalKm * 0.621371;
  const gainFt = Math.round(stats.gainM * 3.28084);
  const lossFt = Math.round(stats.lossM * 3.28084);
  let statsText =
    `${activeSegs.length} seg(s) • ${stats.totalPts} pts • ${editorWaypoints.length} wpt(s) • ` +
    `${stats.totalKm.toFixed(2)} km / ${mi.toFixed(2)} mi • ` +
    `gain ${Math.round(stats.gainM)} m (${gainFt} ft) • loss ${Math.round(stats.lossM)} m (${lossFt} ft)`;
  if (stats.eleHoles > 0) statsText += ` • ${stats.eleHoles} pt(s) missing elevation`;
  if (stats.deltaKm !== null) {
    const sign = stats.deltaKm >= 0 ? "+" : "−";
    const absKm = Math.abs(stats.deltaKm);
    statsText += ` • ${sign}${absKm.toFixed(2)} km (${sign}${(absKm * 0.621371).toFixed(2)} mi) vs original`;
  }
  document.getElementById("editor-live-stats").textContent = statsText;

  if (opts && opts.markers === false) return;

  if (!rebuildMarkers) return;
  // Render a draggable handle for EVERY point in "move" mode.
  clearEditorMarkers();
  if (editorMode === "move") {
    editorSegments.forEach((seg, sIdx) => {
      for (let pIdx = 0; pIdx < seg.length; pIdx++) {
        const pt = seg[pIdx];
        const el = document.createElement("div");
        const isSelected = Boolean(editorSelectedVertex) &&
          editorSelectedVertex.sIdx === sIdx && editorSelectedVertex.pIdx === pIdx;
        el.className = isSelected ? "ed-vertex-marker selected" : "ed-vertex-marker";
        el.dataset.sIdx = String(sIdx);
        el.dataset.pIdx = String(pIdx);
        el.tabIndex = 0;
        el.setAttribute("role", "button");
        el.setAttribute("aria-pressed", isSelected ? "true" : "false");
        el.setAttribute("aria-label",
          `Vertex, segment ${sIdx + 1}, point ${pIdx + 1}. Drag to move, ` +
          "arrow keys nudge (Shift for coarse), Delete removes.");
        el.title = `Seg ${sIdx + 1}, Pt ${pIdx + 1} — drag to move, click to select, right-click to delete`;
        const marker = new maplibregl.Marker({ element: el, draggable: true })
          .setLngLat([pt.lon, pt.lat])
          .addTo(editorMap);
        el.addEventListener("click", (ev) => {
          ev.stopPropagation();
          _editorSuppressMapClickUntil = Date.now() + 350;
          _selectEditorVertex(sIdx, pIdx);
          el.focus({ preventScroll: true });
        });
        el.addEventListener("focus", () => _selectEditorVertex(sIdx, pIdx));
        el.addEventListener("contextmenu", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          _editorSuppressMapClickUntil = Date.now() + 350;
          _selectEditorVertex(sIdx, pIdx);
          _deleteEditorVertex(sIdx, pIdx);
        });
        let touchStart = null;
        el.addEventListener("touchstart", (ev) => {
          const t = ev.changedTouches && ev.changedTouches[0];
          touchStart = t ? { x: t.clientX, y: t.clientY, at: Date.now() } : null;
        }, { passive: true });
        el.addEventListener("touchend", (ev) => {
          const t = ev.changedTouches && ev.changedTouches[0];
          if (!touchStart || !t) return;
          const tap = Date.now() - touchStart.at < 500 &&
            Math.hypot(t.clientX - touchStart.x, t.clientY - touchStart.y) < 10;
          touchStart = null;
          if (!tap) return;
          ev.preventDefault();
          ev.stopPropagation();
          _editorSuppressMapClickUntil = Date.now() + 500;
          _selectEditorVertex(sIdx, pIdx);
        });
        marker.on("dragstart", () => {
          _editorPushUndo();
          _selectEditorVertex(sIdx, pIdx);
        });
        marker.on("drag", () => {
          const ll = marker.getLngLat();
          // Snap onto the nearest point ON a segment (endpoint priority,
          // own segment's neighbouring edges/points excluded).
          const snap = _findEditorSnapPoint(ll, 16, { sIdx, pIdx });
          const lat = snap ? snap.lat : ll.lat;
          const lon = snap ? snap.lon : ll.lng;
          if (snap) marker.setLngLat([snap.lon, snap.lat]);
          _showEditorSnapDot(snap);
          editorSegments[sIdx][pIdx].lat = Number(lat.toFixed(6));
          editorSegments[sIdx][pIdx].lon = Number(lon.toFixed(6));
          editorSegments[sIdx][pIdx].ele = null; // Re-enrich on save
          if ((editorSegmentOrigins[sIdx] || "original") === "original") {
            editorSegmentOrigins[sIdx] = "modified";
          }
          // Fast line update without rebuilding markers mid-drag
          editorMap.getSource("ed-lines").setData({
            type: "FeatureCollection",
            features: _editorLineFeatures(getTrimmedEditorSegments(), getTrimmedOrigins()),
          });
        });
        marker.on("dragend", () => {
          _editorSuppressMapClickUntil = Date.now() + 350;
          _showEditorSnapDot(null);
          renderEditorGeometry();
        });
        editorVertexMarkers.push(marker);
      }
    });
  }

  // Render waypoints: click (or Enter/Space) opens the inline edit popover —
  // never an instant delete; drag moves the waypoint.
  editorWaypoints.forEach((wp, wIdx) => {
    const el = document.createElement("div");
    el.className = "ed-wpt-marker";
    el.textContent = `📍 ${wp.name}`;
    el.title = "Click to edit waypoint (drag to move)";
    el.tabIndex = 0;
    el.setAttribute("role", "button");
    el.setAttribute("aria-label", `Edit waypoint ${wp.name}`);
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openEditorWaypointPopover(wIdx);
    });
    el.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        ev.stopPropagation();
        openEditorWaypointPopover(wIdx);
      }
    });
    const m = new maplibregl.Marker({ element: el, draggable: true })
      .setLngLat([wp.lon, wp.lat])
      .addTo(editorMap);
    m.on("dragstart", () => _editorPushUndo());
    m.on("dragend", () => {
      const ll = m.getLngLat();
      const lat = Number(ll.lat.toFixed(6));
      const lon = Number(ll.lng.toFixed(6));
      if (editorWaypoints[wIdx] && (editorWaypoints[wIdx].lat !== lat || editorWaypoints[wIdx].lon !== lon)) {
        window._editorPushUndo?.();
        editorWaypoints[wIdx].lat = lat;
        editorWaypoints[wIdx].lon = lon;
      }
      renderEditorGeometry();
      if (_editorWptEditIdx === wIdx) _positionEditorWaypointPopover(wIdx);
    });
    editorWptMarkers.push(m);
  });
}

function _positionEditorWaypointPopover(wIdx) {
  const pop = document.getElementById("ed-wpt-popover");
  const wp = editorWaypoints[wIdx];
  if (!pop || !wp || !editorMap || !editorMapLoaded) return;
  const px = editorMap.project([wp.lon, wp.lat]);
  const wrap = pop.parentElement;
  const maxLeft = Math.max(8, (wrap?.clientWidth || 320) - 248);
  const maxTop = Math.max(8, (wrap?.clientHeight || 320) - 220);
  pop.style.left = `${Math.min(Math.max(8, px.x + 12), maxLeft)}px`;
  pop.style.top = `${Math.min(Math.max(8, px.y + 12), maxTop)}px`;
}

function openEditorWaypointPopover(wIdx) {
  const wp = editorWaypoints[wIdx];
  const pop = document.getElementById("ed-wpt-popover");
  if (!wp || !pop) return;
  _editorWptEditIdx = wIdx;
  document.getElementById("ed-wpt-name").value = wp.name || "";
  document.getElementById("ed-wpt-ele").value =
    wp.ele === null || wp.ele === undefined || !Number.isFinite(Number(wp.ele)) ? "" : String(wp.ele);
  document.getElementById("ed-wpt-desc").value = wp.desc || "";
  pop.classList.remove("hidden");
  _positionEditorWaypointPopover(wIdx);
  document.getElementById("ed-wpt-name").focus();
  document.getElementById("ed-wpt-name").select();
}

function closeEditorWaypointPopover() {
  _editorWptEditIdx = null;
  document.getElementById("ed-wpt-popover")?.classList.add("hidden");
}

function saveEditorWaypointPopover() {
  const wIdx = _editorWptEditIdx;
  if (wIdx === null || !editorWaypoints[wIdx]) { closeEditorWaypointPopover(); return; }
  const name = document.getElementById("ed-wpt-name").value.trim() || "Waypoint";
  const eleRaw = document.getElementById("ed-wpt-ele").value.trim();
  const ele = eleRaw === "" ? null : Number(eleRaw);
  const desc = document.getElementById("ed-wpt-desc").value.trim();
  window._editorPushUndo?.();
  editorWaypoints[wIdx].name = name;
  editorWaypoints[wIdx].ele = ele !== null && Number.isFinite(ele) ? ele : null;
  editorWaypoints[wIdx].desc = desc;
  closeEditorWaypointPopover();
  renderEditorGeometry();
}

function deleteEditorWaypointPopover() {
  const wIdx = _editorWptEditIdx;
  if (wIdx === null || !editorWaypoints[wIdx]) { closeEditorWaypointPopover(); return; }
  window._editorPushUndo?.();
  editorWaypoints.splice(wIdx, 1);
  closeEditorWaypointPopover();
  renderEditorGeometry();
}

function syncEditorTrimSliders(arg) {
  // Default: preserve trim, clamp only. {reset:true} discards trim
  // (open/Reset/Out&Back). Legacy true from segment ops = preserve.
  const reset = Boolean(arg && arg.reset);
  const sEl = document.getElementById("ed-trim-start");
  const eEl = document.getElementById("ed-trim-end");
  if (!sEl || !eEl) return;
  const firstLen = editorSegments[0]?.length || 0;
  const lastLen = editorSegments[editorSegments.length - 1]?.length || 0;
  sEl.max = Math.max(0, firstLen - 2);
  eEl.max = Math.max(0, lastLen - 2);
  if (reset) {
    sEl.value = 0;
    eEl.value = 0;
  } else {
    sEl.value = Math.max(0, Math.min(Number(sEl.value || 0), Number(sEl.max)));
    eEl.value = Math.max(0, Math.min(Number(eEl.value || 0), Number(eEl.max)));
  }
  if (typeof _updateTrimReadouts === "function") _updateTrimReadouts();
  if (typeof _syncEditorTrimSliderA11y === "function") _syncEditorTrimSliderA11y();
}

function _fmtTrimReadout(seg, count, fromEnd) {
  const st = _trimRemovedStatsJs(seg, count, fromEnd);
  if (!st.points) return "nothing removed";
  let time = "time n/a";
  if (st.seconds != null) {
    const sec = Math.round(st.seconds);
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const ss = String(sec % 60).padStart(2, "0");
    time = h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
  }
  return `-${st.km.toFixed(2)} km / -${(st.km * 0.621371).toFixed(2)} mi • -${time} • ${st.points} pts`;
}

function _updateTrimReadouts() {
  const sOut = document.getElementById("ed-trim-start-readout");
  const eOut = document.getElementById("ed-trim-end-readout");
  if (!sOut || !eOut) return;
  const startSlider = Number(document.getElementById("ed-trim-start")?.value || 0);
  const endSlider = Number(document.getElementById("ed-trim-end")?.value || 0);
  sOut.textContent = _fmtTrimReadout(editorSegments[0], startSlider, false);
  eOut.textContent = _fmtTrimReadout(editorSegments[editorSegments.length - 1], endSlider, true);
}

function _updateSegmentToolbar() {
  const label = document.getElementById("ed-selected-seg-label");
  if (!label) return;
  _ensureSegmentTrims();
  const idx = editorSelectedSegment;
  const has = idx >= 0 && idx < editorSegments.length;
  label.textContent = has
    ? `Segment ${idx + 1} of ${editorSegments.length} selected (${editorSegments[idx].length} pts)`
    : "No segment selected (click one in Move Points)";
  const setDisabled = (id, disabled) => {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  };
  setDisabled("btn-ed-seg-delete", !has || editorSegments.length <= 1);
  setDisabled("btn-ed-seg-reverse", !has);
  setDisabled("btn-ed-seg-split", !has);
  setDisabled("btn-ed-seg-merge-next", !has || idx >= editorSegments.length - 1);
  setDisabled("btn-ed-seg-close-loop", !has);
  setDisabled("btn-ed-seg-up", !has || idx <= 0);
  setDisabled("btn-ed-seg-down", !has || idx >= editorSegments.length - 1);
  const splitBtn = document.getElementById("btn-ed-seg-split");
  if (splitBtn) splitBtn.classList.toggle("btn-primary", editorSplitArmed);
  const trimStartBtn = document.getElementById("btn-ed-trim-start-click");
  if (trimStartBtn) trimStartBtn.classList.toggle("btn-primary", editorTrimClickTarget === "start");
  const trimEndBtn = document.getElementById("btn-ed-trim-end-click");
  if (trimEndBtn) trimEndBtn.classList.toggle("btn-primary", editorTrimClickTarget === "end");
  // Per-segment trim sliders mirror the selected segment's trim.
  const tStart = document.getElementById("ed-seg-trim-start");
  const tEnd = document.getElementById("ed-seg-trim-end");
  const tLabel = document.getElementById("ed-seg-trim-label");
  if (tStart && tEnd) {
    const trim = has ? editorSegmentTrims[idx] : { start: 0, end: 0 };
    const len = has ? editorSegments[idx].length : 0;
    tStart.disabled = tEnd.disabled = !has;
    tStart.max = Math.max(0, len - 2 - trim.end);
    tEnd.max = Math.max(0, len - 2 - trim.start);
    tStart.value = trim.start;
    tEnd.value = trim.end;
    if (tLabel) {
      tLabel.textContent = has
        ? `Seg ${idx + 1} trim: -${trim.start} start / -${trim.end} end pts`
        : "Seg trim:";
    }
  }
}

function validateEditorNewName() {
  const input = document.getElementById("editor-new-name");
  const warn = document.getElementById("editor-name-warn");
  const saveBtn = document.getElementById("btn-ed-save");
  const val = input.value.trim().toLowerCase();
  const origStem = (editorOriginal?.original_filename || "").replace(/\.gpx$/i, "").trim().toLowerCase();
  const conflict = !val || val === origStem || `${val}.gpx` === (editorOriginal?.original_filename || "").toLowerCase();
  warn.style.display = val && conflict ? "block" : "none";
  saveBtn.disabled = conflict;
}

let editorFreehandDrawing = false;
let editorLastDrawPx = null;

function _editorTrimOffsets() {
  // Index of each trimmed segment's first point within editorSegments,
  // mirroring getTrimmedEditorSegments() so snap/insert indices map back.
  const startSlider = Number(document.getElementById("ed-trim-start")?.value || 0);
  _ensureSegmentTrims();
  return editorSegments.map((seg, idx) => {
    const t = editorSegmentTrims[idx] || { start: 0, end: 0 };
    const segStart = Math.min(Math.max(0, t.start || 0), Math.max(0, seg.length - 2));
    const remaining = seg.length - segStart - Math.min(Math.max(0, t.end || 0),
      Math.max(0, seg.length - segStart - 2));
    if (editorSegments.length === 1) {
      return segStart + Math.min(startSlider, Math.max(0, remaining - 2));
    }
    if (idx === 0 && startSlider > 0 && remaining > 2) {
      return segStart + Math.min(startSlider, remaining - 2);
    }
    return segStart;
  });
}

function _editorSnapEdgeIndex() {
  // Spatial grid over segment EDGES (32px cells), built once per
  // render/zoom and reused per mousemove: hover queries inspect only
  // nearby cells instead of projecting every point every move.
  const zoom = typeof editorMap.getZoom === "function" ? editorMap.getZoom() : null;
  if (_editorSnapCache && _editorSnapCache.zoom === zoom && _editorSnapCache.edges) {
    return _editorSnapCache;
  }
  const activeSegs = getTrimmedEditorSegments();
  const offsets = _editorTrimOffsets();
  const cell = 32;
  const grid = new Map();
  const edges = [];
  const endpoints = [];
  activeSegs.forEach((seg, sIdx) => {
    const projected = seg.map((pt) => editorMap.project([pt.lon, pt.lat]));
    for (const endIdx of [0, seg.length - 1]) {
      if (seg.length) endpoints.push({ sIdx, pIdx: offsets[sIdx] + endIdx,
        lat: seg[endIdx].lat, lon: seg[endIdx].lon, px: projected[endIdx] });
    }
    for (let i = 0; i + 1 < seg.length; i++) {
      const edge = { sIdx, edgeIdx: offsets[sIdx] + i, a: projected[i], b: projected[i + 1],
        aLat: seg[i].lat, aLon: seg[i].lon, bLat: seg[i + 1].lat, bLon: seg[i + 1].lon };
      const id = edges.length; edges.push(edge);
      const x0 = Math.floor(Math.min(edge.a.x, edge.b.x) / cell);
      const x1 = Math.floor(Math.max(edge.a.x, edge.b.x) / cell);
      const y0 = Math.floor(Math.min(edge.a.y, edge.b.y) / cell);
      const y1 = Math.floor(Math.max(edge.a.y, edge.b.y) / cell);
      // Cap pathological long edges: they are checked via endpoints/overflow list.
      if ((x1 - x0 + 1) * (y1 - y0 + 1) > 4096) {
        if (!grid.has("overflow")) grid.set("overflow", []);
        grid.get("overflow").push(id); continue;
      }
      for (let cx = x0; cx <= x1; cx++) for (let cy = y0; cy <= y1; cy++) {
        const key = cx + "," + cy;
        if (!grid.has(key)) grid.set(key, []);
        grid.get(key).push(id);
      }
    }
  });
  _editorSnapCache = { zoom, cell, grid, edges, endpoints };
  return _editorSnapCache;
}

function _findEditorSnapPoint(lngLat, maxPx = 18, exclude = null) {
  // Nearest point ON a segment (not just existing vertices), via the
  // edge grid above. Endpoint priority: a segment start/end within
  // maxPx + 4 wins. `exclude` = dragged vertex; its neighbouring
  // points/edges are skipped so a drag doesn't snap back onto itself.
  if (!editorMap || !editorMapLoaded) return null;
  const cursorPx = editorMap.project([lngLat.lng, lngLat.lat]);
  const idx = _editorSnapEdgeIndex();
  const isExcludedPoint = (sIdx, pIdx) =>
    Boolean(exclude) && exclude.sIdx === sIdx && Math.abs(exclude.pIdx - pIdx) <= 1;
  let bestEndpoint = null;
  for (const ep of idx.endpoints) {
    if (isExcludedPoint(ep.sIdx, ep.pIdx)) continue;
    const d = Math.hypot(ep.px.x - cursorPx.x, ep.px.y - cursorPx.y);
    if (d <= maxPx + 4 && (!bestEndpoint || d < bestEndpoint.distancePx)) {
      bestEndpoint = { lat: ep.lat, lon: ep.lon, isEndpoint: true,
        sIdx: ep.sIdx, pIdx: ep.pIdx, distancePx: d };
    }
  }
  if (bestEndpoint) return bestEndpoint;
  const r = Math.ceil(maxPx / idx.cell);
  const ccx = Math.floor(cursorPx.x / idx.cell);
  const ccy = Math.floor(cursorPx.y / idx.cell);
  const seen = new Set();
  let best = null;
  const consider = (id) => {
    if (seen.has(id)) return; seen.add(id);
    const e = idx.edges[id];
    if (exclude && exclude.sIdx === e.sIdx &&
        (e.edgeIdx === exclude.pIdx - 1 || e.edgeIdx === exclude.pIdx)) return;
    const near = _nearestPointOnSegmentJs(cursorPx.x, cursorPx.y, e.a.x, e.a.y, e.b.x, e.b.y);
    if (near.distance <= maxPx && (!best || near.distance < best.distancePx)) {
      best = { lat: e.aLat + near.t * (e.bLat - e.aLat),
        lon: e.aLon + near.t * (e.bLon - e.aLon),
        isEndpoint: false, sIdx: e.sIdx, pIdx: e.edgeIdx + 1, edgeIdx: e.edgeIdx,
        t: near.t, distancePx: near.distance };
    }
  };
  for (let cx = ccx - r; cx <= ccx + r; cx++)
    for (let cy = ccy - r; cy <= ccy + r; cy++)
      for (const id of idx.grid.get(cx + "," + cy) || []) consider(id);
  for (const id of idx.grid.get("overflow") || []) consider(id);
  return best;
}

function _showEditorSnapDot(snap) {
  const snapSrc = editorMap && editorMapLoaded ? editorMap.getSource("ed-snap-dot") : null;
  if (!snapSrc) return;
  snapSrc.setData({
    type: "FeatureCollection",
    features: snap
      ? [{ type: "Feature", geometry: { type: "Point", coordinates: [snap.lon, snap.lat] }, properties: { ep: snap.isEndpoint } }]
      : [],
  });
}

function _findEditorInsertPoint(lngLat, maxPx = 16) {
  // Move-mode click/tap on the line: nearest point on any displayed
  // segment. Clicks landing on/near an existing vertex select it
  // instead of inserting a near-duplicate.
  if (!editorMap || !editorMapLoaded) return null;
  const cursorPx = editorMap.project([lngLat.lng, lngLat.lat]);
  const activeSegs = getTrimmedEditorSegments();
  const offsets = _editorTrimOffsets();
  let best = null;
  activeSegs.forEach((seg, sIdx) => {
    const projected = seg.map((pt) => editorMap.project([pt.lon, pt.lat]));
    for (let i = 0; i + 1 < seg.length; i++) {
      const near = _nearestPointOnSegmentJs(
        cursorPx.x, cursorPx.y,
        projected[i].x, projected[i].y, projected[i + 1].x, projected[i + 1].y);
      if (near.distance > maxPx) continue;
      if (best && near.distance >= best.distancePx) continue;
      const dA = Math.hypot(projected[i].x - cursorPx.x, projected[i].y - cursorPx.y);
      const dB = Math.hypot(projected[i + 1].x - cursorPx.x, projected[i + 1].y - cursorPx.y);
      if (Math.min(dA, dB) < 10) {
        best = {
          kind: "select", sIdx,
          pIdx: offsets[sIdx] + (dA <= dB ? i : i + 1),
          distancePx: near.distance,
        };
      } else {
        const a = seg[i];
        const b = seg[i + 1];
        const ele = (a.ele !== null && a.ele !== undefined &&
                     b.ele !== null && b.ele !== undefined)
          ? Number((a.ele + near.t * (b.ele - a.ele)).toFixed(1)) : null;
        const tA = _editorPointTimeMs(a);
        const tB = _editorPointTimeMs(b);
        best = {
          kind: "insert", sIdx, insertIdx: offsets[sIdx] + i + 1,
          point: {
            lat: Number((a.lat + near.t * (b.lat - a.lat)).toFixed(6)),
            lon: Number((a.lon + near.t * (b.lon - a.lon)).toFixed(6)),
            ele,
            time: (tA !== null && tB !== null)
              ? new Date(Math.round(tA + near.t * (tB - tA))).toISOString() : null,
          },
          distancePx: near.distance,
        };
      }
    }
  });
  return best;
}

function _editorMoveModeLineTap(lngLat) {
  const hit = _findEditorInsertPoint(lngLat);
  if (!hit) return false;
  if (hit.kind === "select") {
    _selectEditorVertex(hit.sIdx, hit.pIdx);
    return true;
  }
  return _insertEditorVertex(hit.sIdx, hit.insertIdx, hit.point);
}

function _updateEditorSnapAndPreview(lngLat) {
  if (!editorMap || !editorMapLoaded) return;
  const snapSrc = editorMap.getSource("ed-snap-dot");
  const prevSrc = editorMap.getSource("ed-preview-line");
  if (!lngLat || editorMode !== "add-seg") {
    if (snapSrc) snapSrc.setData({ type: "FeatureCollection", features: [] });
    if (prevSrc) prevSrc.setData({ type: "FeatureCollection", features: [] });
    return;
  }

  const snap = _findEditorSnapPoint(lngLat);
  const targetLon = snap ? snap.lon : lngLat.lng;
  const targetLat = snap ? snap.lat : lngLat.lat;

  if (snapSrc) {
    snapSrc.setData({
      type: "FeatureCollection",
      features: snap
        ? [{ type: "Feature", geometry: { type: "Point", coordinates: [snap.lon, snap.lat] }, properties: { ep: snap.isEndpoint } }]
        : [],
    });
  }
  if (prevSrc) {
    const prevFeats =
      editorDraftSeg.length >= 1
        ? [{
            type: "Feature",
            geometry: {
              type: "LineString",
              coordinates: [
                [editorDraftSeg[editorDraftSeg.length - 1].lon, editorDraftSeg[editorDraftSeg.length - 1].lat],
                [targetLon, targetLat],
              ],
            },
            properties: {},
          }]
        : [];
    prevSrc.setData({ type: "FeatureCollection", features: prevFeats });
  }
}

function _applyEditorDragPan() {
  // Hold-space pans in every mode; otherwise shift/add-seg own the left drag.
  if (!editorMap) return;
  if (editorSpaceHeld) {
    editorMap.dragPan.enable();
    editorMap.getCanvas().style.cursor = "grab";
  } else if (editorMode === "shift") {
    editorMap.dragPan.disable();
    editorMap.getCanvas().style.cursor = "move";
  } else if (editorMode === "add-seg") {
    editorMap.dragPan.disable();
    editorMap.getCanvas().style.cursor = "crosshair";
  } else {
    editorMap.dragPan.enable();
    editorMap.getCanvas().style.cursor = editorMode === "waypoint" ? "crosshair" : "";
  }
  if (editorMap.doubleClickZoom) {
    // Double-click finishes a freehand draft instead of zooming in add-seg.
    if (editorMode === "add-seg") editorMap.doubleClickZoom.disable();
    else editorMap.doubleClickZoom.enable();
  }
}

function setEditorMode(mode) {
  editorMode = mode;
  editorFreehandDrawing = false;
  editorLastDrawPx = null;
  editorSplitArmed = false;
  editorTrimClickTarget = null;
  document.querySelectorAll(".editor-mode-btn").forEach((b) => {
    const active = b.dataset.mode === mode;
    b.classList.toggle("btn-primary", active);
    b.setAttribute("aria-pressed", String(active));
  });
  const isAdd = mode === "add-seg";
  document.getElementById("btn-ed-finish-seg").style.display = isAdd ? "inline-flex" : "none";
  document.getElementById("btn-ed-undo-pt").style.display = isAdd ? "inline-flex" : "none";
  const simplifyWrap = document.getElementById("ed-simplify-wrap");
  if (simplifyWrap) simplifyWrap.style.display = isAdd ? "inline-flex" : "none";
  if (isAdd && editorMap) {
    toast("Add Segment: click or drag to draw (snaps magnetically to existing trail). Enter/double-click finishes, Esc cancels.", "ok");
  }
  _applyEditorDragPan();
  _updateEditorSnapAndPreview(null);
  renderEditorGeometry();
}

function setEditorView(viewKey) {
  document.querySelectorAll("#editor-view-switcher .map-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === viewKey);
  });
  if (!editorMap || !editorMapLoaded) return;
  const isSat = viewKey.endsWith("sat");
  const is3D = viewKey.startsWith("3d");
  editorMap.setLayoutProperty("ed-topo", "visibility", isSat ? "none" : "visible");
  editorMap.setLayoutProperty("ed-sat", "visibility", isSat ? "visible" : "none");
  if (is3D) {
    enable3DTerrainSafely(editorMap, "ed-terrain-dem", () => {
      const activeBtn = document.querySelector("#editor-view-switcher .map-btn.active");
      return Boolean(activeBtn && activeBtn.dataset.view && activeBtn.dataset.view.startsWith("3d"));
    });
  } else {
    editorMap.setTerrain(null);
    editorMap.easeTo({ pitch: 0, bearing: 0, duration: motionDuration(450) });
  }
  updateSatelliteDateBadge(editorMap, "editor-sat-date-badge", isSat);
}

function _beginShiftDrag(lngLat) {
  editorShiftDrag = {
    originLat: lngLat.lat, originLon: lngLat.lng, dLat: 0, dLon: 0, moved: false,
    origSegs: editorSegments.map((seg) => seg.map((pt) => ({ ...pt }))),
    origWpts: editorWaypoints.map((wp) => ({ ...wp })),
  };
}
function _updateShiftDrag(lngLat) {
  if (!editorShiftDrag) return;
  const dLat = lngLat.lat - editorShiftDrag.originLat;
  const dLon = lngLat.lng - editorShiftDrag.originLon;
  if (!editorShiftDrag.moved && dLat === 0 && dLon === 0) return;
  if (!editorShiftDrag.moved) _editorPushUndoGuard();
  editorShiftDrag.moved = true;
  editorShiftDrag.dLat = dLat;
  editorShiftDrag.dLon = dLon;
  const shifted = _shiftedCoordsJs(editorShiftDrag.origSegs, editorShiftDrag.origWpts, dLat, dLon, null);
  editorSegments = shifted.segments;
  editorWaypoints = shifted.waypoints;
  for (let i = 0; i < editorSegments.length; i++) _markSegmentModified(i);
  renderEditorGeometry({ markers: false }); // line-only mid-drag
}
function _endShiftDrag() {
  if (!editorShiftDrag) return;
  const drag = editorShiftDrag;
  editorShiftDrag = null;
  if (drag.moved) {
    // Round once, on release, from the original coords + total delta.
    const shifted = _shiftedCoordsJs(drag.origSegs, drag.origWpts, drag.dLat, drag.dLon, 6);
    editorSegments = shifted.segments;
    editorWaypoints = shifted.waypoints;
  }
  renderEditorGeometry(); // markers rebuilt on release
}

function ensureEditorMap() {
  if (!MAPLIBRE_AVAILABLE) { showMapUnavailable("editor-map"); return; }
  if (editorMap) return;
  editorMap = new maplibregl.Map({
    container: "editor-map",
    style: {
      version: 8,
      sources: {
        topo: {
          type: "raster",
          tiles: ["/api/tiles/opentopo/{z}/{x}/{y}.png"],
          tileSize: 256,
          maxzoom: 17,
          attribution: "© OpenTopoMap • © OpenStreetMap",
        },
        sat: {
          type: "raster",
          tiles: [
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          ],
          tileSize: 256,
          maxzoom: 18,
          attribution: "Tiles © Esri",
        },
      },
      layers: [
        { id: "ed-topo", type: "raster", source: "topo", layout: { visibility: "visible" }, paint: { "raster-fade-duration": 0 } },
        { id: "ed-sat", type: "raster", source: "sat", layout: { visibility: "none" }, paint: { "raster-fade-duration": 0 } },
      ],
    },
    center: [-111.48, 33.46],
    zoom: 12,
  });
  if (editorMap.dragRotate) editorMap.dragRotate.disable(); // right-drag pans instead
  editorMap.getCanvas().addEventListener("contextmenu", (e) => e.preventDefault());
  editorMap.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), "top-right");
  tuneMapScrollZoom(editorMap);

  editorMap.on("load", () => {
    editorMapLoaded = true;
    editorMap.addSource("ed-terrain-dem", {
      type: "raster-dem",
      tiles: ["/api/tiles/terrarium/{z}/{x}/{y}.png"],
      tileSize: 256,
      maxzoom: 15,
      encoding: "terrarium",
    });
    editorMap.addSource("ed-lines", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    editorMap.addSource("ed-draft", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    editorMap.addSource("ed-draft-pts", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    editorMap.addSource("ed-preview-line", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    editorMap.addSource("ed-snap-dot", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    editorMap.addLayer({
      id: "ed-lines-casing",
      type: "line",
      source: "ed-lines",
      layout: { "line-join": "round", "line-cap": "round" },
      paint: {
        "line-color": "#0b1116",
        "line-width": ["case", ["==", ["get", "selected"], 1], 12, 7],
        "line-opacity": 0.8,
      },
    });
    // One layer per origin so origin is encoded by line pattern as well as
    // color (matches the legend): original solid, modified dashed, added
    // dotted. line-dasharray is not data-driven, hence separate layers.
    editorMap.addLayer({
      id: "ed-lines-main",
      type: "line",
      source: "ed-lines",
      filter: ["==", ["get", "origin"], "original"],
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": "#ff6b2b", "line-width": 4 },
    });
    editorMap.addLayer({
      id: "ed-lines-modified",
      type: "line",
      source: "ed-lines",
      filter: ["==", ["get", "origin"], "modified"],
      layout: { "line-join": "round", "line-cap": "butt" },
      paint: { "line-color": ["case", ["==", ["get", "selected"], 1], "#38bdf8", "#facc15"], "line-width": ["case", ["==", ["get", "selected"], 1], 7, 4], "line-dasharray": [2, 1.2] },
    });
    editorMap.addLayer({
      id: "ed-lines-added",
      type: "line",
      source: "ed-lines",
      filter: ["==", ["get", "origin"], "added"],
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": ["case", ["==", ["get", "selected"], 1], "#38bdf8", "#22c55e"], "line-width": ["case", ["==", ["get", "selected"], 1], 7, 4], "line-dasharray": [0.1, 1.8] },
    });
    editorMap.addLayer({
      id: "ed-draft-main",
      type: "line",
      source: "ed-draft",
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": "#22c55e", "line-width": 4 },
    });
    editorMap.addLayer({
      id: "ed-preview-main",
      type: "line",
      source: "ed-preview-line",
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": "#86efac", "line-width": 2.5, "line-dasharray": [2, 2], "line-opacity": 0.9 },
    });
    editorMap.addLayer({
      id: "ed-draft-pts-layer",
      type: "circle",
      source: "ed-draft-pts",
      paint: {
        "circle-radius": 4.5,
        "circle-color": "#22c55e",
        "circle-stroke-width": 2,
        "circle-stroke-color": "#ffffff",
      },
    });
    editorMap.addLayer({
      id: "ed-snap-dot-layer",
      type: "circle",
      source: "ed-snap-dot",
      paint: {
        "circle-radius": 9,
        "circle-color": "rgba(34, 197, 94, 0.25)",
        "circle-stroke-width": 2.5,
        "circle-stroke-color": "#4ade80",
      },
    });

    const _appendDraftPoint = (lngLat, pushUndo = false) => {
      const snap = _findEditorSnapPoint(lngLat);
      const lat = Number((snap ? snap.lat : lngLat.lat).toFixed(6));
      const lon = Number((snap ? snap.lon : lngLat.lng).toFixed(6));
      const prev = editorDraftSeg[editorDraftSeg.length - 1];
      if (prev && Math.abs(prev.lat - lat) < 1e-6 && Math.abs(prev.lon - lon) < 1e-6) return;
      // One undo step per click / freehand stroke start, not per point.
      if (pushUndo) _editorPushUndo();
      editorDraftSeg.push({ lat, lon, ele: null });
      renderEditorGeometry({ markers: false });
    };

    editorMap.on("dblclick", () => {
      if (editorMode === "add-seg" && editorDraftSeg.length >= 2) _finishEditorDraftSeg();
    });

    editorMap.on("click", (e) => {
      if (Date.now() < _editorSuppressMapClickUntil) return;
      editorLastClickLngLat = { lat: e.lngLat.lat, lon: e.lngLat.lng };
      if (editorSpaceHeld) return; // that click was a pan
      if (editorTrimClickTarget) {
        _applyTrimClick(editorTrimClickTarget, e.lngLat);
        return;
      }
      if (editorSplitArmed) {
        editorSplitArmed = false;
        _splitSelectedSegmentAt(e.lngLat);
        return;
      }
      if (editorMode === "move") {
        const box = [[e.point.x - 6, e.point.y - 6], [e.point.x + 6, e.point.y + 6]];
        const hits = editorMap.queryRenderedFeatures(box, { layers: ["ed-lines-main", "ed-lines-modified", "ed-lines-added"] });
        editorSelectedSegment = hits.length ? Number(hits[0].properties.idx) : -1;
        _editorMoveModeLineTap(e.lngLat);
        return;
      }
      if (editorMode === "waypoint") {
        // Create immediately with a default name and open the inline
        // popover to rename/annotate — no prompt dialog in the editor.
        let n = editorWaypoints.length + 1;
        while (editorWaypoints.some((w) => w.name === `Waypoint ${n}`)) n++;
        window._editorPushUndo?.();
        editorWaypoints.push({
          lat: Number(e.lngLat.lat.toFixed(6)),
          lon: Number(e.lngLat.lng.toFixed(6)),
          name: `Waypoint ${n}`,
          sym: "",
          ele: null,
          desc: "",
        });
        renderEditorGeometry();
        openEditorWaypointPopover(editorWaypoints.length - 1);
      }
    });

    // Add-Segment (click or freehand drag with magnetic trail snapping) + Shift Entire GPX.
    // Right-drag pans in every mode; hold-space + left-drag pans via dragPan.
    editorMap.on("mousedown", (e) => {
      if (e.originalEvent.button === 2) {
        e.preventDefault();
        const c = editorMap.getCenter();
        editorRightPan = { startX: e.point.x, startY: e.point.y, centerPx: editorMap.project(c) };
        editorMap.getCanvas().style.cursor = "grabbing";
        return;
      }
      if (e.originalEvent.button !== 0 || editorSpaceHeld) return;
      if (editorTrimClickTarget || editorSplitArmed) return; // click handler consumes it
      if (editorMode === "add-seg") {
        editorFreehandDrawing = true;
        editorLastDrawPx = e.point;
        _appendDraftPoint(e.lngLat, true);
      } else if (editorMode === "shift") {
        _beginShiftDrag(e.lngLat);
      }
    });
    editorMap.on("mousemove", (e) => {
      if (editorRightPan) {
        const dx = e.point.x - editorRightPan.startX;
        const dy = e.point.y - editorRightPan.startY;
        const center = editorMap.unproject([
          editorRightPan.centerPx.x - dx,
          editorRightPan.centerPx.y - dy,
        ]);
        editorMap.setCenter(center);
        return;
      }
      if (editorMode === "add-seg") {
        if (editorFreehandDrawing && !editorSpaceHeld) {
          if (!editorLastDrawPx || Math.hypot(e.point.x - editorLastDrawPx.x, e.point.y - editorLastDrawPx.y) >= 10) {
            editorLastDrawPx = e.point;
            _appendDraftPoint(e.lngLat);
          }
        }
        _updateEditorSnapAndPreview(e.lngLat);
        return;
      }
      if (editorMode === "shift") _updateShiftDrag(e.lngLat);
    });
    window.addEventListener("mouseup", () => {
      if (editorRightPan) {
        editorRightPan = null;
        _applyEditorDragPan();
      }
      _endShiftDrag();
      editorFreehandDrawing = false;
      editorLastDrawPx = null;
    });

    // Single-finger touch: Add Segment & Shift (2-finger pinch still
    // zooms); a move-mode tap on the line inserts, tap on a vertex
    // selects (vertex element handles its own tap).
    editorMap.on("touchstart", (e) => {
      if (!e.points || e.points.length !== 1) { _editorTouchTap = null; return; }
      if (editorMode === "add-seg") {
        e.preventDefault();
        editorFreehandDrawing = true;
        editorLastDrawPx = e.point;
        _appendDraftPoint(e.lngLat, true);
      } else if (editorMode === "shift") {
        e.preventDefault();
        _beginShiftDrag(e.lngLat);
      } else if (editorMode === "move") {
        _editorTouchTap = { x: e.point.x, y: e.point.y, at: Date.now() };
      }
    });
    editorMap.on("touchmove", (e) => {
      if (!e.points || e.points.length !== 1) return;
      if (_editorTouchTap &&
          Math.hypot(e.point.x - _editorTouchTap.x, e.point.y - _editorTouchTap.y) >= 10) {
        _editorTouchTap = null; // it is a pan, not a tap
      }
      if (editorMode === "add-seg" && editorFreehandDrawing) {
        e.preventDefault();
        if (!editorLastDrawPx || Math.hypot(e.point.x - editorLastDrawPx.x, e.point.y - editorLastDrawPx.y) >= 10) {
          editorLastDrawPx = e.point;
          _appendDraftPoint(e.lngLat);
        }
        _updateEditorSnapAndPreview(e.lngLat);
      } else if (editorMode === "shift" && editorShiftDrag) {
        e.preventDefault();
        _updateShiftDrag(e.lngLat);
      }
    });
    editorMap.on("touchend", (e) => {
      if (editorMode === "move" && _editorTouchTap && e.lngLat &&
          Date.now() - _editorTouchTap.at < 500 &&
          Date.now() >= _editorSuppressMapClickUntil) {
        _editorSuppressMapClickUntil = Date.now() + 500;
        _editorMoveModeLineTap(e.lngLat);
      }
      _editorTouchTap = null;
      _endShiftDrag();
      editorFreehandDrawing = false;
      editorLastDrawPx = null;
    });

    const editorCardEl = document.querySelector(".modal-card-editor");
    if (editorCardEl && typeof ResizeObserver !== "undefined") {
      new ResizeObserver(() => {
        if (editorMap) editorMap.resize();
      }).observe(editorCardEl);
    }

    editorMap.on("moveend", () => {
      _invalidateEditorSnapCache(); // projected screen coords shifted
      if (_editorWptEditIdx !== null) _positionEditorWaypointPopover(_editorWptEditIdx);
      const view = document.querySelector("#editor-view-switcher .map-btn.active")?.dataset.view || "";
      updateSatelliteDateBadge(editorMap, "editor-sat-date-badge", view.endsWith("sat"));
    });

    if (editorSegments.length) {
      renderEditorGeometry();
      fitEditorBounds();
    }
  });
}

function fitEditorBounds() {
  if (!editorMap || !editorSegments.length) return;
  let minLon = 180, maxLon = -180, minLat = 90, maxLat = -90;
  for (const seg of editorSegments) {
    for (const p of seg) {
      minLon = Math.min(minLon, p.lon);
      maxLon = Math.max(maxLon, p.lon);
      minLat = Math.min(minLat, p.lat);
      maxLat = Math.max(maxLat, p.lat);
    }
  }
  if (minLon < maxLon || minLat < maxLat) {
    editorMap.fitBounds([[minLon, minLat], [maxLon, maxLat]], { padding: 48, maxZoom: 16.5, duration: motionDuration(500) });
  }
}

let _editorOpenSeq = 0;
window.openGpxEditor = async (trailId) => {
  // Immediate shell: the modal opens on the click with a loading
  // overlay; the editable payload (a full GPX re-parse server-side)
  // fills it in. A sequence token drops stale responses if the user
  // closes/reopens or opens another trail meanwhile.
  const seq = ++_editorOpenSeq;
  const known = (state.trails || []).find((t) => t.id === trailId);
  editorOriginal = null;
  editorSegments = [];
  editorSegmentOrigins = [];
  editorWaypoints = [];
  editorDraftSeg = [];
  editorSelectedVertex = null;
  editorUndoStack = [];
  editorRedoStack = [];
  editorSelectedSegment = -1;
  editorSegmentTrims = [];
  _editorCleanSnapshot = null;
  closeEditorWaypointPopover();
  document.getElementById("editor-subtitle").textContent =
    known ? `Loading ${known.name}…` : "Loading trail…";
  document.getElementById("editor-loading-text").textContent =
    known ? `Loading ${known.name}…` : "Loading trail…";
  document.getElementById("editor-loading").classList.remove("hidden");
  document.getElementById("editor-new-name").value = "";
  document.getElementById("btn-ed-save").disabled = true;
  _setAriaBusy(document.querySelector("#editor-modal .modal-card"), true);
  document.getElementById("editor-modal").classList.remove("hidden");
  ensureEditorMap();
  if (editorMap && editorMapLoaded) renderEditorGeometry();
  setTimeout(() => { if (editorMap) editorMap.resize(); }, 60);
  try {
    const data = await api(`/api/trails/${trailId}/editable`);
    if (seq !== _editorOpenSeq) return; // superseded / closed meanwhile
    editorOriginal = data;
    editorSegments = data.segments.map((seg) => seg.map((p) => ({ ...p })));
    editorSegmentOrigins = (data.segment_origins && data.segment_origins.length === data.segments.length)
      ? [...data.segment_origins]
      : data.segments.map(() => "original");
    editorWaypoints = (data.waypoints || []).map((w) => ({ ...w }));
    editorDraftSeg = [];
    editorSelectedVertex = null;
    editorUndoStack = [];
    editorRedoStack = [];
    editorSelectedSegment = -1;
    editorSegmentTrims = editorSegments.map(() => ({ start: 0, end: 0 }));
    editorLastClickLngLat = null;
    editorSplitArmed = false;
    editorTrimClickTarget = null;
    closeEditorWaypointPopover();

    document.getElementById("editor-subtitle").textContent =
      `Source: ${data.original_filename} (${data.country} / ${data.state})${data.gpx_date ? ` • 📅 ${data.gpx_date}` : ""} — original file is protected` +
      (data.downsample_notice ? ` • ⚠ ${data.downsample_notice}` : "") +
      ((data.dropped_data_warnings || []).length
        ? ` • ⚠ ${data.dropped_data_warnings.join("; ")}` : "");
    document.getElementById("editor-new-name").value = `${data.name} (Edited)`;
    syncEditorTrimSliders({ reset: true });
    _updateEditorUndoButtons();
    validateEditorNewName();
    _editorCleanSnapshot = _editorSnapshot();

    document.getElementById("editor-loading").classList.add("hidden");
    _setAriaBusy(document.querySelector("#editor-modal .modal-card"), false);
    ensureEditorMap();
    setEditorMode("move");
    setEditorView("2d-topo");
    setTimeout(() => {
      if (editorMap) {
        editorMap.resize();
        if (editorMapLoaded) {
          renderEditorGeometry();
          fitEditorBounds();
        }
      }
    }, 60);
  } catch (err) {
    if (seq !== _editorOpenSeq) return;
    document.getElementById("editor-loading").classList.add("hidden");
    _setAriaBusy(document.querySelector("#editor-modal .modal-card"), false);
    document.getElementById("editor-modal").classList.add("hidden");
    toast(`Could not open GPX Editor: ${err.message}`, "err");
  }
};

function _editorSnapshot() {
  return JSON.stringify({
    seg: editorSegments, wpt: editorWaypoints, draft: editorDraftSeg,
    segTrims: editorSegmentTrims,
    trimStart: document.getElementById("ed-trim-start")?.value,
    trimEnd: document.getElementById("ed-trim-end")?.value,
  });
}
function _editorIsDirty() {
  return _editorCleanSnapshot !== null && _editorSnapshot() !== _editorCleanSnapshot;
}
function closeEditorModal() {
  _editorOpenSeq += 1; // a load still in flight must not reopen the modal
  document.getElementById("editor-loading")?.classList.add("hidden");
  _setAriaBusy(document.querySelector("#editor-modal .modal-card"), false);
  if (_editorIsDirty() &&
      !confirm("Discard unsaved GPX edits? The original trail file is untouched either way.")) {
    return;
  }
  document.getElementById("editor-modal").classList.add("hidden");
  closeEditorWaypointPopover();
  clearEditorMarkers();
  editorDraftSeg = [];
  editorSplitArmed = false;
  editorTrimClickTarget = null;
  editorSpaceHeld = false;
  editorSelectedVertex = null;
  _updateEditorUndoButtons();
}

function _nudgeSelectedEditorVertex(dLonSteps, dLatSteps, coarse) {
  _validateEditorSelection();
  if (!editorSelectedVertex) return false;
  const { sIdx, pIdx } = editorSelectedVertex;
  const pt = editorSegments[sIdx][pIdx];
  const step = coarse ? 0.0001 : 0.00001; // ~11 m coarse, ~1.1 m fine
  const now = Date.now();
  const coalesce = _editorLastNudge && _editorLastNudge.sIdx === sIdx &&
    _editorLastNudge.pIdx === pIdx && now - _editorLastNudge.at < 700;
  if (!coalesce) _editorPushUndo();
  _editorLastNudge = { sIdx, pIdx, at: now };
  pt.lat = Number((pt.lat + dLatSteps * step).toFixed(6));
  pt.lon = Number((pt.lon + dLonSteps * step).toFixed(6));
  pt.ele = null; // Re-enrich on save
  if ((editorSegmentOrigins[sIdx] || "original") === "original") {
    editorSegmentOrigins[sIdx] = "modified";
  }
  renderEditorGeometry();
  _focusSelectedEditorVertex();
  return true;
}

document.getElementById("btn-close-editor-modal").addEventListener("click", closeEditorModal);
document.querySelectorAll("#editor-view-switcher .map-btn").forEach((btn) => {
  btn.addEventListener("click", () => setEditorView(btn.dataset.view));
});
document.querySelectorAll(".editor-mode-btn").forEach((btn) => {
  btn.setAttribute("aria-pressed", String(btn.dataset.mode === editorMode));
  btn.addEventListener("click", () => setEditorMode(btn.dataset.mode));
});
for (const trimId of ["ed-trim-start", "ed-trim-end"]) {
  document.getElementById(trimId).addEventListener("input", () => renderEditorGeometry({ markers: false }));
  document.getElementById(trimId).addEventListener("change", () => renderEditorGeometry());
}
document.getElementById("ed-wpt-save").addEventListener("click", saveEditorWaypointPopover);
document.getElementById("ed-wpt-delete").addEventListener("click", deleteEditorWaypointPopover);
document.getElementById("ed-wpt-close").addEventListener("click", closeEditorWaypointPopover);
document.getElementById("ed-wpt-popover").addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") { ev.stopPropagation(); closeEditorWaypointPopover(); }
  else if (ev.key === "Enter") { ev.preventDefault(); saveEditorWaypointPopover(); }
});
document.getElementById("editor-new-name").addEventListener("input", validateEditorNewName);
document.getElementById("btn-ed-undo").addEventListener("click", () => _editorUndo());
document.getElementById("btn-ed-redo").addEventListener("click", () => _editorRedo());
document.getElementById("btn-ed-delete-vertex").addEventListener("click", () => {
  _validateEditorSelection();
  if (editorSelectedVertex &&
      _deleteEditorVertex(editorSelectedVertex.sIdx, editorSelectedVertex.pIdx)) {
    _focusSelectedEditorVertex();
  }
});

document.addEventListener("keydown", (e) => {
  const modal = document.getElementById("editor-modal");
  if (!modal || modal.classList.contains("hidden")) return;
  const target = e.target;
  const tag = target && target.tagName ? target.tagName.toLowerCase() : "";
  if (tag === "input" || tag === "textarea" || tag === "select" ||
      (target && target.isContentEditable)) {
    return; // never steal keys from form fields (incl. trim sliders)
  }
  const mod = e.ctrlKey || e.metaKey;
  const key = e.key.toLowerCase();
  if (mod && key === "z") {
    e.preventDefault();
    if (e.shiftKey) _editorRedo(); else _editorUndo();
    return;
  }
  if (mod && key === "y") {
    e.preventDefault();
    _editorRedo();
    return;
  }
  if (mod || e.altKey) return;
  _validateEditorSelection();
  if (!editorSelectedVertex) return;
  if (e.key === "Delete" || e.key === "Backspace") {
    e.preventDefault();
    if (_deleteEditorVertex(editorSelectedVertex.sIdx, editorSelectedVertex.pIdx)) {
      _focusSelectedEditorVertex();
    }
    return;
  }
  const arrows = {
    ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, 1], ArrowDown: [0, -1],
  };
  const delta = arrows[e.key];
  if (delta) {
    e.preventDefault();
    _nudgeSelectedEditorVertex(delta[0], delta[1], e.shiftKey);
  }
});

/* ---- Segment ops (selected segment) + trim-to-click + freehand finish ---- */
function _selectedSegOrWarn() {
  if (editorSelectedSegment < 0 || editorSelectedSegment >= editorSegments.length) {
    toast("Select a segment first (click it in Move Points).", "warn");
    return -1;
  }
  _ensureSegmentTrims();
  return editorSelectedSegment;
}

function _afterSegmentStructureChange() {
  syncEditorTrimSliders(true); // keep global trim, clamped to new first/last
  renderEditorGeometry();
}

function _deleteSelectedSegment() {
  const idx = _selectedSegOrWarn();
  if (idx < 0) return;
  if (editorSegments.length <= 1) {
    toast("Cannot delete the only remaining segment.", "warn");
    return;
  }
  _editorPushUndoGuard();
  editorSegments.splice(idx, 1);
  editorSegmentOrigins.splice(idx, 1);
  editorSegmentTrims.splice(idx, 1);
  editorSelectedSegment = Math.min(idx, editorSegments.length - 1);
  _afterSegmentStructureChange();
  toast(`Deleted segment ${idx + 1}`);
}

function _reverseSelectedSegment() {
  const idx = _selectedSegOrWarn();
  if (idx < 0) return;
  _editorPushUndoGuard();
  editorSegments[idx] = [...editorSegments[idx]].reverse();
  const t = editorSegmentTrims[idx];
  editorSegmentTrims[idx] = { start: t.end, end: t.start }; // trims follow the ends
  _markSegmentModified(idx);
  renderEditorGeometry();
  toast(`Reversed segment ${idx + 1}`);
}

function _splitSelectedSegmentAt(lngLat) {
  const idx = _selectedSegOrWarn();
  if (idx < 0) return;
  const seg = editorSegments[idx];
  const at = _nearestPointIndexJs(seg, lngLat.lat, lngLat.lng);
  const halves = _splitSegmentAtJs(seg, at);
  if (!halves) {
    toast("Too close to a segment end to split there.", "warn");
    renderEditorGeometry();
    return;
  }
  _editorPushUndoGuard();
  const trim = editorSegmentTrims[idx];
  editorSegments.splice(idx, 1, halves[0], halves[1]);
  editorSegmentOrigins.splice(idx, 1, editorSegmentOrigins[idx] || "original", editorSegmentOrigins[idx] || "original");
  editorSegmentTrims.splice(idx, 1, { start: trim.start, end: 0 }, { start: 0, end: trim.end });
  _markSegmentModified(idx);
  _markSegmentModified(idx + 1);
  editorSelectedSegment = idx;
  _afterSegmentStructureChange();
  toast(`Split segment ${idx + 1} at point ${at + 1} (${halves[0].length} + ${halves[1].length} pts)`);
}

function _mergeSelectedWithNext() {
  const idx = _selectedSegOrWarn();
  if (idx < 0) return;
  if (idx >= editorSegments.length - 1) {
    toast("No next segment to merge with.", "warn");
    return;
  }
  _editorPushUndoGuard();
  const bothAdded = editorSegmentOrigins[idx] === "added" && editorSegmentOrigins[idx + 1] === "added";
  editorSegments.splice(idx, 2, _mergeSegmentsJs(editorSegments[idx], editorSegments[idx + 1]));
  editorSegmentOrigins.splice(idx, 2, bothAdded ? "added" : "modified");
  editorSegmentTrims.splice(idx, 2, {
    start: editorSegmentTrims[idx].start,
    end: editorSegmentTrims[idx + 1].end,
  });
  editorSelectedSegment = idx;
  _afterSegmentStructureChange();
  toast(`Merged segments ${idx + 1} and ${idx + 2}`);
}

function _closeSelectedLoop() {
  const idx = _selectedSegOrWarn();
  if (idx < 0) return;
  const closed = _closeLoopJs(editorSegments[idx]);
  if (!closed) {
    toast(editorSegments[idx].length < 3
      ? "Segment needs at least 3 points to close a loop."
      : "Segment already ends at its start point.", "warn");
    return;
  }
  _editorPushUndoGuard();
  editorSegments[idx] = closed;
  _markSegmentModified(idx);
  _afterSegmentStructureChange();
  toast(`Closed loop on segment ${idx + 1}`);
}

function _moveSelectedSegment(dir) {
  const idx = _selectedSegOrWarn();
  if (idx < 0) return;
  const j = idx + dir;
  if (j < 0 || j >= editorSegments.length) {
    toast(dir < 0 ? "Already the first segment." : "Already the last segment.", "warn");
    return;
  }
  _editorPushUndoGuard();
  for (const arr of [editorSegments, editorSegmentOrigins, editorSegmentTrims]) {
    [arr[idx], arr[j]] = [arr[j], arr[idx]];
  }
  editorSelectedSegment = j;
  _afterSegmentStructureChange();
  toast(`Moved segment to position ${j + 1} of ${editorSegments.length}`);
}

function _applyTrimClick(target, lngLat) {
  editorTrimClickTarget = null;
  if (!editorSegments.length) return;
  _editorPushUndoGuard();
  if (target === "start") {
    const seg = editorSegments[0];
    const at = _nearestPointIndexJs(seg, lngLat.lat, lngLat.lng);
    const el = document.getElementById("ed-trim-start");
    el.value = Math.min(at, Number(el.max || 0));
    toast(`Trim start set to point ${Number(el.value) + 1} of segment 1`);
  } else {
    const seg = editorSegments[editorSegments.length - 1];
    const at = _nearestPointIndexJs(seg, lngLat.lat, lngLat.lng);
    const el = document.getElementById("ed-trim-end");
    el.value = Math.min(seg.length - 1 - at, Number(el.max || 0));
    toast(`Trim end set to point ${seg.length - Number(el.value)} of last segment`);
  }
  renderEditorGeometry();
}

function _finishEditorDraftSeg() {
  if (editorDraftSeg.length < 2) {
    toast("Click at least 2 points on the map to create a segment.", "warn");
    return false;
  }
  const tolEl = document.getElementById("ed-simplify-tolerance");
  const tol = tolEl ? Number(tolEl.value || 0) : 5;
  const before = editorDraftSeg.length;
  editorDraftSeg = _dpSimplifyJs(editorDraftSeg, tol);
  const joined = _finishEditorDraftSegment(); // pushes undo; auto-joins
  _ensureSegmentTrims();
  editorSelectedSegment = editorSegments.length - 1;
  setEditorMode("move");
  toast(joined ? "Draft joined onto the existing segment!" :
    `Segment added: simplified ${before} \u2192 ${editorSegments[editorSegments.length-1].length} pts (${tol} m tolerance)`);
  return true;
}

document.getElementById("btn-ed-seg-delete").addEventListener("click", _deleteSelectedSegment);
document.getElementById("btn-ed-seg-reverse").addEventListener("click", _reverseSelectedSegment);
document.getElementById("btn-ed-seg-merge-next").addEventListener("click", _mergeSelectedWithNext);
document.getElementById("btn-ed-seg-close-loop").addEventListener("click", _closeSelectedLoop);
document.getElementById("btn-ed-seg-up").addEventListener("click", () => _moveSelectedSegment(-1));
document.getElementById("btn-ed-seg-down").addEventListener("click", () => _moveSelectedSegment(1));
document.getElementById("btn-ed-seg-split").addEventListener("click", () => {
  if (_selectedSegOrWarn() < 0) return;
  if (editorLastClickLngLat) {
    _splitSelectedSegmentAt(editorLastClickLngLat); // nearest point to last click
  } else {
    editorSplitArmed = true;
    _updateSegmentToolbar();
    toast("Click on the selected segment where it should split.", "ok");
  }
});
for (const [btnId, target] of [["btn-ed-trim-start-click", "start"], ["btn-ed-trim-end-click", "end"]]) {
  document.getElementById(btnId).addEventListener("click", () => {
    editorTrimClickTarget = editorTrimClickTarget === target ? null : target;
    editorSplitArmed = false;
    _updateSegmentToolbar();
    if (editorTrimClickTarget) {
      toast(target === "start"
        ? "Click a point on the first segment to trim everything before it."
        : "Click a point on the last segment to trim everything after it.", "ok");
    }
  });
}
for (const [sliderId, key] of [["ed-seg-trim-start", "start"], ["ed-seg-trim-end", "end"]]) {
  const el = document.getElementById(sliderId);
  el.addEventListener("input", () => {
    const idx = editorSelectedSegment;
    if (idx < 0 || idx >= editorSegments.length) return;
    _ensureSegmentTrims();
    editorSegmentTrims[idx][key] = Number(el.value || 0);
    renderEditorGeometry({ markers: false }); // line-only while sliding
  });
  el.addEventListener("change", () => renderEditorGeometry());
}
const _simplifyTolEl = document.getElementById("ed-simplify-tolerance");
if (_simplifyTolEl) {
  _simplifyTolEl.addEventListener("input", () => {
    const out = document.getElementById("ed-simplify-value");
    if (out) out.textContent = `${_simplifyTolEl.value} m`;
  });
}

// Hold-space pan in all modes; Esc cancels a freehand draft (capture phase
// so it wins over the modal Escape-to-close), Enter finishes it.
document.addEventListener("keydown", (e) => {
  const modal = document.getElementById("editor-modal");
  if (!modal || modal.classList.contains("hidden")) return;
  const tag = (e.target && e.target.tagName) || "";
  const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || e.target.isContentEditable;
  if (e.code === "Space" && !typing && tag !== "BUTTON") {
    e.preventDefault();
    if (!e.repeat && !editorSpaceHeld) {
      editorSpaceHeld = true;
      _applyEditorDragPan();
    }
    return;
  }
  if (typing) return;
  if (e.key === "Escape" && editorMode === "add-seg" && editorDraftSeg.length) {
    e.preventDefault();
    e.stopPropagation();
    editorDraftSeg = [];
    _updateEditorSnapAndPreview(null);
    renderEditorGeometry();
    toast("Draft segment cancelled");
  } else if (e.key === "Enter" && editorMode === "add-seg" && editorDraftSeg.length >= 2 && tag !== "BUTTON") {
    e.preventDefault();
    _finishEditorDraftSeg();
  }
}, true);
document.addEventListener("keyup", (e) => {
  if (e.code === "Space" && editorSpaceHeld) {
    editorSpaceHeld = false;
    _applyEditorDragPan();
  }
});
window.addEventListener("blur", () => {
  if (editorSpaceHeld) {
    editorSpaceHeld = false;
    _applyEditorDragPan();
  }
});
document.getElementById("editor-new-name").addEventListener("input", validateEditorNewName);

document.getElementById("btn-ed-finish-seg").addEventListener("click", _finishEditorDraftSeg);

document.getElementById("btn-ed-undo-pt").addEventListener("click", () => {
  if (!editorDraftSeg.length) return;
  _editorPushUndo();
  editorDraftSeg.pop();
  renderEditorGeometry();
});

document.getElementById("btn-ed-reverse").addEventListener("click", () => {
  if (!editorSegments.length) return;
  _editorPushUndo();
  const trimStart = document.getElementById("ed-trim-start").value;
  const trimEnd = document.getElementById("ed-trim-end").value;
  if (editorSelectedVertex) {
    const segLen = editorSegments[editorSelectedVertex.sIdx]?.length || 0;
    editorSelectedVertex = {
      sIdx: editorSegments.length - 1 - editorSelectedVertex.sIdx,
      pIdx: Math.max(0, segLen - 1 - editorSelectedVertex.pIdx),
    };
  }
  editorSegments = editorSegments.reverse().map((seg) => seg.reverse());
  editorSegmentOrigins = editorSegmentOrigins.reverse().map((o) => (o === "original" ? "modified" : o));
  _restampReversedTimesJs(editorSegments);
  // Trimmed-off start is now at the end (and vice versa): swap, then clamp.
  document.getElementById("ed-trim-start").value = trimEnd;
  document.getElementById("ed-trim-end").value = trimStart;
  syncEditorTrimSliders();
  _ensureSegmentTrims();
  editorSegmentTrims = editorSegmentTrims.reverse().map((t) => ({ start: t.end, end: t.start }));
  if (editorSelectedSegment >= 0) editorSelectedSegment = editorSegments.length - 1 - editorSelectedSegment;
  renderEditorGeometry();
  toast("Reversed trail direction");
});

document.getElementById("btn-ed-outback").addEventListener("click", () => {
  const active = getTrimmedEditorSegments();
  if (!active.length) return;
  _editorPushUndo();
  editorSegments = [_buildOutAndBackSegmentJs(active.flat())];
  editorSegmentOrigins = ["modified"];
  editorSelectedVertex = null;
  syncEditorTrimSliders({ reset: true }); // trim was baked into `active`
  editorSegmentTrims = [{ start: 0, end: 0 }];
  editorSelectedSegment = 0;
  renderEditorGeometry();
  toast("Converted to Out & Back!");
});

document.getElementById("btn-ed-del-seg").addEventListener("click", () => {
  if (editorSegments.length <= 1) {
    toast("Cannot delete the only remaining segment.", "warn");
    return;
  }
  _editorPushUndo();
  editorSegments.pop();
  editorSegmentOrigins.pop();
  _validateEditorSelection();
  _ensureSegmentTrims();
  editorSegmentTrims.pop();
  if (editorSelectedSegment >= editorSegments.length) editorSelectedSegment = editorSegments.length - 1;
  syncEditorTrimSliders();
  renderEditorGeometry();
  toast("Removed last segment");
});

document.getElementById("btn-ed-reset").addEventListener("click", () => {
  if (!editorOriginal) return;
  if (_editorIsDirty() && !confirm("Reset all edits back to the original trail?")) return;
  _editorPushUndo();
  editorSegments = editorOriginal.segments.map((seg) => seg.map((p) => ({ ...p })));
  editorSegmentOrigins = (editorOriginal.segment_origins && editorOriginal.segment_origins.length === editorOriginal.segments.length)
    ? [...editorOriginal.segment_origins]
    : editorOriginal.segments.map(() => "original");
  editorWaypoints = (editorOriginal.waypoints || []).map((w) => ({ ...w }));
  editorDraftSeg = [];
  editorSelectedVertex = null;
  editorSelectedSegment = -1;
  editorSegmentTrims = editorSegments.map(() => ({ start: 0, end: 0 }));
  syncEditorTrimSliders({ reset: true });
  closeEditorWaypointPopover();
  _editorCleanSnapshot = _editorSnapshot();
  renderEditorGeometry();
  toast("Reset edits to original");
});

document.getElementById("btn-ed-save").addEventListener("click", async () => {
  if (!editorOriginal) return;
  const newName = document.getElementById("editor-new-name").value.trim();
  if (editorDraftSeg.length === 1) {
    if (!confirm("The unfinished draft segment has only 1 point and cannot " +
        "be saved as a segment. Save without it?")) {
      return; // cancel save, draft kept
    }
    _editorPushUndo();
    editorDraftSeg = [];
    renderEditorGeometry();
  } else if (editorDraftSeg.length >= 2) {
    if (confirm("You have an unfinished draft segment. Include it in the saved trail?")) {
      const tolEl = document.getElementById("ed-simplify-tolerance");
      editorDraftSeg = _dpSimplifyJs(editorDraftSeg, tolEl ? Number(tolEl.value || 0) : 5);
      _finishEditorDraftSegment(); // pushes undo; auto-joins on endpoint
    } else if (confirm("Save without the unfinished draft segment? (Cancel keeps editing.)")) {
      _editorPushUndo();
      editorDraftSeg = [];
      renderEditorGeometry();
    } else {
      return; // cancel: nothing mutated
    }
  }
  const btn = document.getElementById("btn-ed-save");
  if (!_setBtnBusy(btn, true,
    document.getElementById("ed-enrich-elevation")?.checked
      ? "Saving & Enriching…" : "Saving…")) return;
  try {
    const res = await api(`/api/trails/${editorOriginal.trail_id}/save-edit`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        new_name: newName,
        segments: getTrimmedEditorSegments(),
        segment_origins: getTrimmedOrigins(),
        waypoints: editorWaypoints,
        tracks: editorOriginal.tracks || undefined,
        segment_track_indexes:
          editorOriginal.segment_track_indexes &&
          editorOriginal.segment_track_indexes.length === getTrimmedEditorSegments().length
            ? editorOriginal.segment_track_indexes
            : undefined,
        enrich_elevation: document.getElementById("ed-enrich-elevation")?.checked ?? true,
      }),
    });
    const eleMissing = Number(res.elevation_missing || 0);
    if (eleMissing > 0 || res.warning) {
      const detail = res.warning ||
        `${eleMissing} point(s) still missing elevation after enrichment.`;
      toast(`Saved new GPX: ${res.message} — Warning: ${detail}`, "warn");
    } else {
      toast(`Saved new GPX: ${res.message}`);
    }
    _editorCleanSnapshot = _editorSnapshot();
    closeEditorModal();
    refreshLibrary();
  } catch (err) {
    toast(`Save failed: ${err.message}`, "err");
  } finally {
    _setBtnBusy(btn, false);
    validateEditorNewName();
  }
});

/* ==================== DEVICE TRAILS SYNC MODAL ==================== */
let deviceScannedTrails = [];
const deviceSelectedPaths = new Set();
const deviceActiveFolders = new Set();
let deviceAvailableFolders = [];

function _isActivityFolder(name) {
  return /^activit/i.test(String(name || "").trim());
}

function getFilteredDeviceTrails() {
  const q = (document.getElementById("device-filter-input")?.value || "").trim().toLowerCase();
  const sortBy = document.getElementById("device-sort-by")?.value || "date_desc";
  const filtered = deviceScannedTrails.filter((t) => {
    if (deviceAvailableFolders.length > 0 && !deviceActiveFolders.has(t.folder)) return false;
    if (q && !String(t.name || "").toLowerCase().includes(q) && !String(t.filename || "").toLowerCase().includes(q)) {
      return false;
    }
    return true;
  });
  filtered.sort((a, b) => {
    if (sortBy === "date_desc") return (b.mtime || 0) - (a.mtime || 0) || a.name.localeCompare(b.name);
    if (sortBy === "date_asc") return (a.mtime || 0) - (b.mtime || 0) || a.name.localeCompare(b.name);
    if (sortBy === "name_asc") return a.name.localeCompare(b.name);
    if (sortBy === "name_desc") return b.name.localeCompare(a.name);
    if (sortBy === "size_desc") return (b.size_kb || 0) - (a.size_kb || 0) || a.name.localeCompare(b.name);
    if (sortBy === "folder") return a.folder.localeCompare(b.folder) || (b.mtime || 0) - (a.mtime || 0);
    return 0;
  });
  return filtered;
}

function renderDeviceFolderFilters() {
  const bar = document.getElementById("device-folder-bar");
  const wrap = document.getElementById("device-folder-filters");
  if (!bar || !wrap) return;
  if (!deviceScannedTrails.length) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  const counts = {};
  for (const t of deviceScannedTrails) {
    counts[t.folder] = (counts[t.folder] || 0) + 1;
  }
  wrap.innerHTML = deviceAvailableFolders
    .map((folder) => {
      const on = deviceActiveFolders.has(folder);
      const label = _isActivityFolder(folder) ? "Activities" : folder;
      return `<button type="button" class="filter-chip ${on ? "active" : ""}" data-dev-folder="${escapeHtml(folder)}">${escapeHtml(label)} (${counts[folder] || 0})</button>`;
    })
    .join("");
  wrap.querySelectorAll(".filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const f = btn.dataset.devFolder;
      if (deviceActiveFolders.has(f)) deviceActiveFolders.delete(f);
      else deviceActiveFolders.add(f);
      renderDeviceFolderFilters();
      renderDeviceTrailsList();
    });
  });
}

let _deviceFocusKey = null;
function renderDeviceTrailsList() {
  const listEl = document.getElementById("device-trails-list");
  _deviceFocusKey = _captureFocusKey(listEl);
  const totalAll = deviceScannedTrails.length;
  const visible = getFilteredDeviceTrails();
  const total = visible.length;
  document.getElementById("device-trails-counter").textContent = totalAll
    ? `Showing ${total} of ${totalAll} trail(s) • ${deviceSelectedPaths.size} selected`
    : "No trails found on connected device";
  document.getElementById("btn-dev-select-all").disabled = total === 0;
  document.getElementById("btn-dev-clear").disabled = deviceSelectedPaths.size === 0;
  const impBtn = document.getElementById("btn-dev-import");
  impBtn.disabled = deviceSelectedPaths.size === 0;
  impBtn.textContent = `↓ Import Selected (${deviceSelectedPaths.size})`;

  if (!totalAll) {
    listEl.innerHTML = `<div class="empty-state small">${
      IS_MAC
        ? "No Garmin USB drive detected. On macOS, modern Garmin MTP watches (Fenix 6/7/8, Epix, Forerunner) don't mount in Finder — copy your .fit/.gpx files to a folder using free <b>OpenMTP</b> (quit Garmin Express first), then paste that folder path above."
        : "No Garmin USB/MTP device or .gpx/.fit trails detected. Plug in your watch or paste a folder path above."
    }</div>`;
    return;
  }

  if (!total) {
    listEl.innerHTML = `<div class="empty-state small">No trails match the selected folder filters above — click <b>Activities</b> or another filter chip to show them.</div>`;
    return;
  }

  listEl.innerHTML = visible
    .map((t) => {
      const checked = deviceSelectedPaths.has(t.file_path);
      const dateStr =
        t.mtime && t.mtime > 0 ? formatLocalDate(new Date(t.mtime * 1000)) : "";
      return `
        <div class="device-trail-row ${checked ? "selected-row" : ""}" data-fpath="${escapeHtml(t.file_path)}" tabindex="0" role="button" aria-pressed="${checked}" aria-label="${escapeHtml(t.name)}">
          <input type="checkbox" class="device-row-check" ${checked ? "checked" : ""} aria-label="Select ${escapeHtml(t.name)} for import" />
          <div style="flex:1;">
            <b>${escapeHtml(t.name)}</b>
            <div class="muted small">${escapeHtml(t.device_name)} • ${escapeHtml(t.folder)}${dateStr ? ` • ${dateStr}` : ""} • .${escapeHtml(t.ext)}${t.size_kb > 0 ? ` (${t.size_kb} KB)` : ""}</div>
          </div>
          <span class="mini-tag device">⌚ On Device</span>
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll(".device-trail-row").forEach((row) => {
    row.addEventListener("click", (event) => {
      if (event.target.closest("input, button, a")) return;
      const fp = row.dataset.fpath;
      if (deviceSelectedPaths.has(fp)) deviceSelectedPaths.delete(fp);
      else deviceSelectedPaths.add(fp);
      renderDeviceTrailsList();
    });
    const check = row.querySelector(".device-row-check");
    if (check) check.addEventListener("change", () => {
      const fp = row.dataset.fpath;
      if (check.checked) deviceSelectedPaths.add(fp);
      else deviceSelectedPaths.delete(fp);
      renderDeviceTrailsList();
    });
  });
  _restoreFocusKey(listEl, _deviceFocusKey);
}

async function runDeviceScan() {
  const customDir = document.getElementById("device-custom-dir").value.trim();
  const btn = document.getElementById("btn-scan-device");
  btn.disabled = true;
  btn.textContent = "Scanning...";
  bgTaskStart("device-scan", "Scanning connected Garmin device...");
  try {
    const q = customDir ? `?root_dir=${encodeURIComponent(customDir)}` : "";
    const res = await api(`/api/devices/trails${q}`);
    deviceScannedTrails = res.trails || [];
    deviceSelectedPaths.clear();

    // Build folder filter list; default to everything selected EXCEPT Activities
    const folderSet = [...new Set(deviceScannedTrails.map((t) => t.folder).filter(Boolean))];
    folderSet.sort((a, b) => {
      const aAct = _isActivityFolder(a) ? 1 : 0;
      const bAct = _isActivityFolder(b) ? 1 : 0;
      if (aAct !== bAct) return aAct - bAct;
      return a.localeCompare(b);
    });
    deviceAvailableFolders = folderSet;
    deviceActiveFolders.clear();
    for (const f of folderSet) {
      if (!_isActivityFolder(f)) deviceActiveFolders.add(f);
    }
    const filterInput = document.getElementById("device-filter-input");
    if (filterInput) filterInput.value = "";
    renderDeviceFolderFilters();
    renderDeviceTrailsList();
    await refreshDeviceSyncPlan();
    if (res.count > 0) {
      toast(`Found ${res.count} trail(s) on device!`);
    } else if (!customDir && !(res.usb_devices || []).length) {
      toast("No Garmin USB/MTP device detected. Plug in your watch or enter a folder path.", "warn");
    }
  } catch (err) {
    toast(`Device scan failed: ${err.message}`, "err");
  } finally {
    bgTaskEnd("device-scan");
    btn.disabled = false;
    btn.textContent = "Scan Device";
  }
}

const _devFilterInput = document.getElementById("device-filter-input");
if (_devFilterInput) {
  _devFilterInput.addEventListener("input", debounce120(() => renderDeviceTrailsList()));
}
const _devSortBy = document.getElementById("device-sort-by");
if (_devSortBy) {
  _devSortBy.addEventListener("change", () => renderDeviceTrailsList());
}

let watchSyncMode = "usb";
let watchWirelessScope = "filtered";

function getWatchWirelessTrails() {
  const all = state.trails || [];
  if (watchWirelessScope === "selected") {
    const sel = all.find((t) => t.id === state.selectedTrailId);
    return sel ? [sel] : [];
  }
  if (watchWirelessScope === "all") return all;
  return getFilteredLibraryTrails();
}

function updateWatchWirelessState() {
  const all = state.trails || [];
  const filtered = getFilteredLibraryTrails();
  const sel = all.find((t) => t.id === state.selectedTrailId) || null;

  if (watchWirelessScope === "selected" && !sel) {
    watchWirelessScope = filtered.length ? "filtered" : "all";
  }

  const fBtn = document.getElementById("btn-watch-scope-filtered");
  const aBtn = document.getElementById("btn-watch-scope-all");
  const sBtn = document.getElementById("btn-watch-scope-selected");
  if (fBtn) {
    fBtn.textContent = `Filtered (${filtered.length})`;
    const active = watchWirelessScope === "filtered";
    fBtn.classList.toggle("active", active);
    fBtn.setAttribute("aria-pressed", String(active));
  }
  if (aBtn) {
    aBtn.textContent = `All My Trails (${all.length})`;
    const active = watchWirelessScope === "all";
    aBtn.classList.toggle("active", active);
    aBtn.setAttribute("aria-pressed", String(active));
  }
  if (sBtn) {
    sBtn.textContent = sel ? `Selected: ${sel.name.slice(0, 22)}${sel.name.length > 22 ? "…" : ""}` : "Selected Trail (none)";
    sBtn.disabled = !sel;
    const active = watchWirelessScope === "selected";
    sBtn.classList.toggle("active", active);
    sBtn.setAttribute("aria-pressed", String(active));
  }

  const chosen = getWatchWirelessTrails();
  const sumEl = document.getElementById("watch-wireless-summary");
  if (sumEl) {
    if (!all.length) {
      sumEl.textContent = "Your library is empty — import or download trails first, then sync wirelessly via Garmin Connect or Explore.";
    } else if (!chosen.length) {
      sumEl.textContent = "No trails match this scope — choose another scope above or click Choose Specific Trails.";
    } else if (chosen.length === 1) {
      sumEl.textContent = `Ready: exports "${chosen[0].name}" from My Trails as a GPX file in your Downloads folder and opens Garmin in your browser to import.`;
    } else {
      sumEl.textContent = `Ready: exports ${chosen.length} trails from My Trails as a .zip in your Downloads folder and opens Garmin in your browser to import.`;
    }
  }

  const disabled = chosen.length === 0;
  for (const id of ["btn-watch-garmin-connect", "btn-watch-garmin-explore", "btn-watch-phone-app"]) {
    const el = document.getElementById(id);
    if (el) el.disabled = disabled;
  }
}

function setWatchSyncMode(mode) {
  watchSyncMode = mode === "wireless" ? "wireless" : "usb";
  const usbPanel = document.getElementById("watch-panel-usb");
  const wlPanel = document.getElementById("watch-panel-wireless");
  const usbBtn = document.getElementById("btn-watch-mode-usb");
  const wlBtn = document.getElementById("btn-watch-mode-wireless");

  if (usbPanel) usbPanel.classList.toggle("hidden", watchSyncMode !== "usb");
  if (wlPanel) wlPanel.classList.toggle("hidden", watchSyncMode !== "wireless");
  if (usbBtn) {
    usbBtn.classList.toggle("active", watchSyncMode === "usb");
    usbBtn.setAttribute("aria-pressed", String(watchSyncMode === "usb"));
  }
  if (wlBtn) {
    wlBtn.classList.toggle("active", watchSyncMode === "wireless");
    wlBtn.setAttribute("aria-pressed", String(watchSyncMode === "wireless"));
  }
  updateWatchWirelessState();
}

function openDeviceSyncModal(initialMode = "usb") {
  const all = state.trails || [];
  const sel = all.find((t) => t.id === state.selectedTrailId);
  watchWirelessScope = sel ? "selected" : "filtered";
  setWatchSyncMode(initialMode);
  document.getElementById("device-sync-modal").classList.remove("hidden");
  if (watchSyncMode === "usb") runDeviceScan();
}

document.getElementById("btn-open-device-sync").addEventListener("click", () => {
  openDeviceSyncModal("usb");
});

const _btnWatchModeUsb = document.getElementById("btn-watch-mode-usb");
if (_btnWatchModeUsb) {
  _btnWatchModeUsb.addEventListener("click", () => {
    const wasWireless = watchSyncMode !== "usb";
    setWatchSyncMode("usb");
    if (wasWireless && !deviceScannedTrails.length) runDeviceScan();
  });
}
const _btnWatchModeWireless = document.getElementById("btn-watch-mode-wireless");
if (_btnWatchModeWireless) {
  _btnWatchModeWireless.addEventListener("click", () => setWatchSyncMode("wireless"));
}

document.querySelectorAll("[data-watch-scope]").forEach((btn) => {
  btn.addEventListener("click", () => {
    watchWirelessScope = btn.dataset.watchScope || "filtered";
    updateWatchWirelessState();
  });
});

function _openBulkSendFromWatchModal() {
  document.getElementById("device-sync-modal").classList.add("hidden");
  window.openSendModal(null);
}
const _btnWatchChooseTrails = document.getElementById("btn-watch-choose-trails");
if (_btnWatchChooseTrails) _btnWatchChooseTrails.addEventListener("click", _openBulkSendFromWatchModal);
const _btnWatchAllSendOpts = document.getElementById("btn-watch-all-send-opts");
if (_btnWatchAllSendOpts) _btnWatchAllSendOpts.addEventListener("click", _openBulkSendFromWatchModal);

const _btnWatchGarminConnect = document.getElementById("btn-watch-garmin-connect");
if (_btnWatchGarminConnect) {
  _btnWatchGarminConnect.addEventListener("click", async () => {
    const chosen = getWatchWirelessTrails();
    if (!chosen.length) return;
    window.open("https://connect.garmin.com/modern/courses", "_blank", "noopener");
    try {
      const out = await exportSelectedTrails(chosen, { forceGpx: true });
      toast(
        out.isZip
          ? `Exported ${out.count} GPX files from My Trails as a .zip in your Downloads folder and opened Garmin Connect Courses. Unzip it, then click 'Import' there to sync wirelessly.`
          : "Exported GPX from My Trails to your Downloads folder and opened Garmin Connect Courses. Click 'Import' there and choose the file to sync wirelessly to your watch."
      );
      document.getElementById("device-sync-modal").classList.add("hidden");
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

const _btnWatchGarminExplore = document.getElementById("btn-watch-garmin-explore");
if (_btnWatchGarminExplore) {
  _btnWatchGarminExplore.addEventListener("click", async () => {
    const chosen = getWatchWirelessTrails();
    if (!chosen.length) return;
    window.open("https://explore.garmin.com/Map", "_blank", "noopener");
    try {
      const out = await exportSelectedTrails(chosen, { forceGpx: true });
      toast(
        out.isZip
          ? `Exported ${out.count} GPX files from My Trails as a .zip in your Downloads folder and opened Garmin Explore. Unzip and import them there to sync wirelessly.`
          : "Exported GPX from My Trails to your Downloads folder and opened Garmin Explore. Import the file there to sync wirelessly to your watch."
      );
      document.getElementById("device-sync-modal").classList.add("hidden");
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

const _btnWatchPhoneApp = document.getElementById("btn-watch-phone-app");
if (_btnWatchPhoneApp) {
  _btnWatchPhoneApp.addEventListener("click", async () => {
    const chosen = getWatchWirelessTrails();
    if (!chosen.length) return;
    try {
      const out = await exportSelectedTrails(chosen, { forceGpx: true });
      toast(
        out.isZip
          ? `Exported ${out.count} GPX files from My Trails as a .zip in your Downloads folder. Share it to your phone to open in Garmin Connect Mobile, Gaia GPS, or WorkOutDoors.`
          : "Exported GPX from My Trails to your Downloads folder. Share it to your phone to open in Garmin Connect Mobile, Gaia GPS, or WorkOutDoors."
      );
      document.getElementById("device-sync-modal").classList.add("hidden");
    } catch (err) {
      toast(err.message, "err");
    }
  });
}
const _toggleImportBtn = document.getElementById("btn-toggle-import-box");
if (_toggleImportBtn) {
  _toggleImportBtn.addEventListener("click", () => {
    const body = document.getElementById("import-subwindow-body");
    if (!body) return;
    const collapsed = body.classList.toggle("hidden");
    _toggleImportBtn.textContent = collapsed ? "▸" : "▾";
    _toggleImportBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
  });
}
document.getElementById("btn-close-device-sync").addEventListener("click", () => {
  document.getElementById("device-sync-modal").classList.add("hidden");
});
document.getElementById("device-sync-modal").addEventListener("click", (e) => {
  if (e.target.id === "device-sync-modal") {
    document.getElementById("device-sync-modal").classList.add("hidden");
  }
});
document.getElementById("btn-scan-device").addEventListener("click", runDeviceScan);

let lastDeviceSyncPlan = null;

async function refreshDeviceSyncPlan() {
  const summaryEl = document.getElementById("device-full-sync-summary");
  const fullBtn = document.getElementById("btn-dev-full-sync");
  if (!summaryEl || !fullBtn) return;

  const customDir = (document.getElementById("device-custom-dir")?.value || "").trim();
  const incAct = !!document.getElementById("device-sync-include-activities")?.checked;
  const params = new URLSearchParams();
  if (customDir) params.set("root_dir", customDir);
  if (incAct) params.set("include_activities", "true");

  summaryEl.textContent = "Checking what's new on your watch vs. My Trails...";
  fullBtn.disabled = true;
  try {
    const plan = await api(`/api/devices/sync-plan?${params.toString()}`);
    lastDeviceSyncPlan = plan;
    const impN = (plan.to_import || []).length;
    const pushN = plan.can_push ? (plan.to_push || []).length : 0;
    const syncedN = plan.already_synced || 0;

    if (!plan.can_push && impN === 0) {
      summaryEl.innerHTML = IS_MAC
        ? "No mounted Garmin USB folder found. On macOS, point <b>Optional Custom Folder</b> to a folder synced with OpenMTP/Commander One, or use <b>Send to Device → Garmin Connect Web</b>."
        : "No Garmin watch detected yet. Plug in your watch via USB (or pick a folder above) and click <b>Scan Device</b>.";
      fullBtn.disabled = true;
      fullBtn.textContent = "🔄 Full Two-Way Sync";
      return;
    }

    if (impN === 0 && pushN === 0) {
      summaryEl.innerHTML = `<span style="color:#86efac;font-weight:600;">✓ All caught up!</span> <b>${escapeHtml(plan.device_name)}</b> and My Trails are already in sync (${syncedN} trail${syncedN === 1 ? "" : "s"}).`;
      fullBtn.disabled = true;
      fullBtn.textContent = "✓ Already In Sync";
      return;
    }

    const parts = [];
    if (impN > 0) parts.push(`<b>↓ ${impN}</b> new on watch → import`);
    if (pushN > 0) parts.push(`<b>↑ ${pushN}</b> new in My Trails → send to watch`);
    if (syncedN > 0) parts.push(`${syncedN} already in sync`);
    const ambN = (plan.ambiguous || []).length;
    if (ambN > 0) parts.push(`⚠ ${ambN} same-name/different-route (dedup will decide on import)`);
    summaryEl.innerHTML = `<b>${escapeHtml(plan.device_name)}</b>: ${parts.join(" • ")} <span class="muted">(non-destructive)</span>`;
    fullBtn.disabled = false;
    fullBtn.textContent = `🔄 Sync All (${impN + pushN})`;
  } catch (err) {
    lastDeviceSyncPlan = null;
    summaryEl.textContent = `Could not build sync plan: ${err.message}`;
    fullBtn.disabled = true;
  }
}

const _devIncAct = document.getElementById("device-sync-include-activities");
if (_devIncAct) {
  _devIncAct.addEventListener("change", () => refreshDeviceSyncPlan());
}

const _btnFullSync = document.getElementById("btn-dev-full-sync");
if (_btnFullSync) {
  _btnFullSync.addEventListener("click", async () => {
    const plan = lastDeviceSyncPlan;
    if (!plan) return;
    const toImport = plan.to_import || [];
    const toPush = plan.can_push ? (plan.to_push || []) : [];
    const total = toImport.length + toPush.length;
    if (!total) return;

    document.getElementById("device-sync-modal").classList.add("hidden");

    let cancelled = false;
    const ctrl = new AbortController();
    bgTaskStart("device-full-sync", `Syncing ${total} trail(s) with ${plan.device_name}...`, () => {
      cancelled = true;
      ctrl.abort();
      toast("Stopped Full Sync");
    });

    let imported = 0, dups = 0, pushed = 0, errs = 0;
    let step = 0;
    try {
      // 1. Pull missing trails from watch -> FindTrails
      for (let i = 0; i < toImport.length; i++) {
        if (cancelled) break;
        step++;
        const item = toImport[i];
        bgTaskUpdate("device-full-sync", `Sync ${step}/${total} • Importing: ${item.name || item.filename}`);
        try {
          const res = await api("/api/devices/import", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ file_paths: [item.file_path], device_name: plan.device_name }),
            signal: ctrl.signal,
          });
          for (const r of res.results || []) {
            if (r.status === "imported") { imported++; refreshLibraryProgressive(); }
            else if (String(r.status).startsWith("duplicate")) dups++;
            else errs++;
          }
        } catch (err) {
          if (cancelled || err?.name === "AbortError") break;
          errs++;
        }
      }

      // 2. Push missing local trails from FindTrails -> watch
      for (let i = 0; i < toPush.length; i++) {
        if (cancelled) break;
        step++;
        const item = toPush[i];
        bgTaskUpdate("device-full-sync", `Sync ${step}/${total} • Sending to ${plan.device_name}: ${item.name}`);
        try {
          await apiSendWithCapacityConfirm(`/api/trails/${item.id}/send-to-usb`,
            { target_dir: plan.target_dir }, { signal: ctrl.signal });
          pushed++;
        } catch (err) {
          if (cancelled || err?.name === "AbortError") break;
          errs++;
        }
      }

      refreshLibrary();
      const summaryParts = [];
      if (imported > 0) summaryParts.push(`Imported ${imported} from ${plan.device_name}`);
      if (pushed > 0) summaryParts.push(`Sent ${pushed} to ${plan.device_name}`);
      if (dups > 0) summaryParts.push(`${dups} already in library`);
      if (errs > 0) summaryParts.push(`${errs} failed`);
      toast(
        cancelled
          ? `Full Sync stopped (${summaryParts.join(" • ") || "no changes"})`
          : `✓ Full Sync complete! ${summaryParts.join(" • ") || "Everything already in sync"}`,
        errs > 0 ? "warn" : "ok"
      );
    } finally {
      bgTaskEnd("device-full-sync");
    }
  });
}
document.getElementById("btn-dev-select-all").addEventListener("click", () => {
  for (const t of getFilteredDeviceTrails()) deviceSelectedPaths.add(t.file_path);
  renderDeviceTrailsList();
});
document.getElementById("btn-dev-clear").addEventListener("click", () => {
  deviceSelectedPaths.clear();
  renderDeviceTrailsList();
});
document.getElementById("btn-dev-import").addEventListener("click", async () => {
  const paths = [...deviceSelectedPaths];
  if (!paths.length) return;
  const firstDev = deviceScannedTrails.find((t) => deviceSelectedPaths.has(t.file_path))?.device_name || "Garmin Device";

  // Close the modal right away and run the import as a background task with live x/y progress!
  deviceSelectedPaths.clear();
  renderDeviceTrailsList();
  document.getElementById("device-sync-modal").classList.add("hidden");

  let cancelled = false;
  const ctrl = new AbortController();
  bgTaskStart("device-import", `Importing 1/${paths.length} from ${firstDev}...`, () => {
    cancelled = true;
    ctrl.abort();
    toast("Stopped device import");
  });

  let ok = 0, dups = 0, errs = 0;
  try {
    for (let i = 0; i < paths.length; i++) {
      if (cancelled) break;
      const fp = paths[i];
      const fname = fp.split(/[|/\\]/).pop() || "trail";
      bgTaskUpdate("device-import", `Importing ${i + 1}/${paths.length}: ${fname}`);
      const res = await api("/api/devices/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file_paths: [fp], device_name: firstDev }),
        signal: ctrl.signal,
      });
      for (const r of res.results || []) {
        if (r.status === "imported") { ok++; refreshLibraryProgressive(); }
        else if (String(r.status).startsWith("duplicate")) dups++;
        else errs++;
      }
    }
    if (ok > 0) refreshLibrary();
    if (!cancelled) {
      toast(`Device import: ${ok} imported, ${dups} duplicate(s), ${errs} error(s)`, errs ? "warn" : "ok");
    }
  } catch (err) {
    if (err?.name !== "AbortError") {
      toast(`Device import failed: ${err.message}`, "err");
    }
  } finally {
    bgTaskEnd("device-import");
  }
});


/* ---- Pace apply: 'Use my stats' / 'Reset values' ----
   Standard defaults mirror STANDARD_PACES in app/gpx_utils.py and
   AppSettings defaults (hike = Naismith's Rule). Nothing applies
   silently: material overwrites confirm first, skipped buckets are
   disclosed, and every apply offers Undo restoring previous values. */
const STANDARD_PACES = {
  hike: { label: "Hiking", flat: 3.0, climb: 2000, flatInput: "set-hike-mph", climbInput: "set-hike-climb" },
  bike: { label: "Bike / MTB", flat: 8.0, climb: 3000, flatInput: "set-bike-mph", climbInput: "set-bike-climb" },
  horse: { label: "Horse", flat: 4.0, climb: null, flatInput: "set-horse-mph", climbInput: null },
  ohv: { label: "4WD / OHV", flat: 12.0, climb: null, flatInput: "set-ohv-mph", climbInput: null },
  ski: { label: "Ski / Snow", flat: 4.5, climb: null, flatInput: "set-ski-mph", climbInput: null },
};
let _recordedPacesByAct = {};

function _paceChanges(source, activities) {
  // Returns {changes:[{act,label,kind,inputId,from,to}], skipped:[strings]}
  const changes = [], skipped = [];
  for (const act of activities) {
    const std = STANDARD_PACES[act];
    if (!std) continue;
    const stats = _recordedPacesByAct[act];
    const fields = [["flat", std.flatInput, "mph"], ["climb", std.climbInput, "ft/hr"]];
    for (const [kind, inputId, unit] of fields) {
      if (!inputId) continue;
      let to = null;
      if (source === "standard") {
        to = std[kind];
      } else if (!stats) {
        skipped.push(`${std.label} ${kind}: no recorded trails`);
        continue;
      } else if (kind === "flat") {
        if (!stats.flat_sufficient) {
          skipped.push(`${std.label} flat: not enough flat recorded data yet`);
          continue;
        }
        to = act === "ohv" ? stats.raw_avg_mph : stats.naismith_pace_mph;
      } else {
        if (!stats.climb_sufficient || stats.fit_climb_fph == null) {
          skipped.push(`${std.label} climb: not enough uphill recorded data yet`);
          continue;
        }
        to = stats.fit_climb_fph;
      }
      const el = document.getElementById(inputId);
      const from = Number(el?.value);
      if (to == null || !Number.isFinite(from)) continue;
      if (Math.abs(to - from) < 0.005) continue; // already that value
      changes.push({ act, label: std.label, kind, unit, inputId, from, to });
    }
  }
  return { changes, skipped };
}

async function _applyPaceChanges(source, activities, actionLabel) {
  if (source === "stats" && !Object.keys(_recordedPacesByAct).length) {
    await loadRecordedPacesInfo();
  }
  const { changes, skipped } = _paceChanges(source, activities);
  const skipNote = skipped.length ? ` Skipped: ${skipped.join("; ")}.` : "";
  if (!changes.length) {
    toast(`Nothing to change — values already match.${skipNote}`, skipped.length ? "warn" : "ok");
    return;
  }
  // Confirm when overwriting a materially different custom value
  // (>10% away from the incoming value and not just the standard).
  const material = changes.filter((c) => {
    const stdVal = STANDARD_PACES[c.act][c.kind];
    return Math.abs(c.from - c.to) / c.to > 0.10 && Math.abs(c.from - stdVal) > 0.005;
  });
  const lines = changes.map((c) =>
    `${c.label} ${c.kind}: ${c.from} → ${c.to} ${c.unit}`).join("\n");
  if (material.length && !confirm(
    `${actionLabel} will overwrite your custom pace value(s):\n\n${lines}\n\nContinue?`)) {
    return;
  }
  const previous = changes.map((c) => ({ inputId: c.inputId, value: c.from }));
  for (const c of changes) document.getElementById(c.inputId).value = c.to;
  const ok = await saveSettingsFromForm();
  if (!ok) {
    for (const prev of previous) document.getElementById(prev.inputId).value = prev.value;
    return;
  }
  toastWithUndo(
    `${actionLabel}: ${changes.length} value(s) updated.${skipNote}`,
    async () => {
      for (const prev of previous) document.getElementById(prev.inputId).value = prev.value;
      if (await saveSettingsFromForm()) toast("Pace values restored");
    });
}

document.getElementById("btn-pace-use-my-stats")?.addEventListener("click", () =>
  _applyPaceChanges("stats", Object.keys(STANDARD_PACES), "Use my stats"));
document.getElementById("btn-pace-reset-values")?.addEventListener("click", () =>
  _applyPaceChanges("standard", Object.keys(STANDARD_PACES), "Reset values"));

async function loadRecordedPacesInfo() {
  const infoEl = document.getElementById("recorded-paces-info");
  if (!infoEl) return;
  try {
    const res = await api("/api/settings/recorded-paces");
    const byAct = {};
    for (const a of res.activities || []) byAct[a.activity] = a;
    _recordedPacesByAct = byAct;
    const setHint = (id, text) => {
      const el = document.getElementById(id);
      if (el) el.textContent = text ? `(${text})` : "";
    };
    setHint("pace-yours-hike", byAct.hike ? `your stats: ${byAct.hike.naismith_pace_mph}` : "");
    setHint(
      "pace-yours-climb",
      byAct.hike && byAct.hike.fit_climb_fph != null ? `your stats: ${byAct.hike.fit_climb_fph.toLocaleString()}` : ""
    );
    setHint("pace-yours-bike", byAct.bike ? `your stats: ${byAct.bike.naismith_pace_mph}` : "");
    setHint(
      "pace-yours-bike-climb",
      byAct.bike && byAct.bike.fit_climb_fph != null ? `your stats: ${byAct.bike.fit_climb_fph.toLocaleString()}` : ""
    );
    setHint("pace-yours-horse", byAct.horse ? `your stats: ${byAct.horse.naismith_pace_mph}` : "");
    setHint("pace-yours-ohv", byAct.ohv ? `your stats: ${byAct.ohv.raw_avg_mph}` : "");
    setHint("pace-yours-ski", byAct.ski ? `your stats: ${byAct.ski.naismith_pace_mph}` : "");

    if (!res.activities || !res.activities.length) {
      infoEl.classList.add("hidden");
      return;
    }
    const lines = res.activities.map((a) => {
      const elevPart =
        a.fit_climb_fph != null
          ? `, ${a.fit_climb_fph.toLocaleString()} ft/hr uphill`
          : "";
      return `<b>${escapeHtml(a.label)}:</b> <span style="color:#7dd3fc;font-weight:600;">${a.raw_avg_mph} mph</span> overall avg across ${a.count} recorded trail${a.count === 1 ? "" : "s"}, ${a.total_mi} mi / ${a.total_gain_ft.toLocaleString()} ft gain <span class="muted">(GPS measured: ${a.naismith_pace_mph} mph flat${elevPart})</span> <button class="btn btn-sm" type="button" data-pace-apply="${escapeHtml(a.activity)}" title="Use my stats for ${escapeHtml(a.label)}">Use my stats</button> <button class="btn btn-sm" type="button" data-pace-reset="${escapeHtml(a.activity)}" title="Reset values for ${escapeHtml(a.label)} to standard defaults">Reset values</button>`;
    });
    infoEl.innerHTML =
      `<div style="margin-bottom:4px;color:var(--text);font-weight:600;">Your Recorded Pace Averages (based on ${res.recorded_trails} timestamped trail${res.recorded_trails === 1 ? "" : "s"}):</div>` +
      lines.join("<br/>");
    infoEl.classList.remove("hidden");
    infoEl.querySelectorAll("[data-pace-apply]").forEach((btn) =>
      btn.addEventListener("click", () =>
        _applyPaceChanges("stats", [btn.dataset.paceApply], "Use my stats")));
    infoEl.querySelectorAll("[data-pace-reset]").forEach((btn) =>
      btn.addEventListener("click", () =>
        _applyPaceChanges("standard", [btn.dataset.paceReset], "Reset values")));
  } catch {}
}

async function refreshCacheCountBadge() {
  try {
    const res = await api("/api/cache/stats");
    const el = document.getElementById("cache-count");
    if (el) el.textContent = res.total_cached ?? 0;
  } catch {}
}

async function refreshTileCacheStats() {
  const el = document.getElementById("tile-cache-stats");
  if (!el) return;
  try {
    const res = await api("/api/tiles/stats");
    const mb = (res.bytes / 1048576).toFixed(1);
    el.textContent = `${res.tiles.toLocaleString()} tile(s), ${mb} MB of ${res.cap_mb} MB` +
      (res.enabled ? "" : " (caching off — tiles pass through unstored)");
  } catch { el.textContent = "unavailable"; }
}

document.getElementById("btn-clear-tile-cache")?.addEventListener("click", async () => {
  if (!confirm("Clear all cached map tiles? Basemaps for areas you have browsed will need internet again until re-cached. Saved trails are not affected.")) return;
  try {
    const res = await api("/api/tiles/cache", { method: "DELETE" });
    toast(`Cleared ${res.tiles_cleared} cached map tile(s)`);
    refreshTileCacheStats();
  } catch (err) {
    toast(`Clear tile cache failed: ${err.message}`, "err");
  }
});

const _settingsTabBtn = document.querySelector('.tab-btn[data-tab="settings"]');
if (_settingsTabBtn) {
  _settingsTabBtn.addEventListener("click", () => {
    loadRecordedPacesInfo();
    refreshCacheCountBadge();
    refreshTileCacheStats();
  });
}

/* ==================== STRAVA OAUTH, IMPORT & UPLOAD ==================== */
let stravaItems = [];
const stravaSelectedKeys = new Set();
const stravaActiveKinds = new Set(["Routes", "Segments"]);

function updateStravaStatusUI(s) {
  const pill = document.getElementById("strava-status-pill");
  const discBtn = document.getElementById("btn-disconnect-strava");
  const connBtn = document.getElementById("btn-connect-strava");
  const connected = !!(s && s.strava_client_id && (s.strava_client_secret_set || s.strava_client_secret) && (s.strava_refresh_token_set || s.strava_refresh_token));
  if (pill) {
    if (connected) {
      pill.textContent = `● Connected: ${s.strava_athlete_name || "Strava"}`;
      pill.classList.add("online");
    } else {
      pill.textContent = "Not Connected";
      pill.classList.remove("online");
    }
  }
  if (discBtn) discBtn.classList.toggle("hidden", !connected);
  if (connBtn) connBtn.textContent = connected ? "Reconnect Strava" : "Connect Strava";
}

const _btnConnectStrava = document.getElementById("btn-connect-strava");
if (_btnConnectStrava) {
  _btnConnectStrava.addEventListener("click", async () => {
    // Save settings first (awaited, not a fixed timer) so Client ID &
    // Secret are persisted before requesting the auth URL.
    if (_btnConnectStrava.disabled) return;
    _btnConnectStrava.disabled = true;
    try {
      const saved = await saveSettingsFromForm();
      if (!saved) return;
      const res = await api("/api/strava/auth-url");
      if (res.auth_url) window.location.href = res.auth_url;
    } catch (err) {
      toast(err.message, "err");
    } finally {
      _btnConnectStrava.disabled = false;
    }
  });
}

const _btnDisconnectStrava = document.getElementById("btn-disconnect-strava");
if (_btnDisconnectStrava) {
  _btnDisconnectStrava.addEventListener("click", async () => {
    if (!confirm("Disconnect Strava? You will need to reconnect to import routes/activities again.")) return;
    try {
      await api("/api/strava/disconnect", { method: "POST" });
      toast("Disconnected from Strava");
      const res = await api("/api/settings");
      state.currentSettings = res.settings;
      updateStravaStatusUI(res.settings);
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

function getFilteredStravaItems() {
  const q = (document.getElementById("strava-filter-input")?.value || "").trim().toLowerCase();
  const sortBy = document.getElementById("strava-sort-by")?.value || "date_desc";
  const list = stravaItems.filter((it) => {
    if (!stravaActiveKinds.has(it.kind)) return false;
    if (q && !String(it.name || "").toLowerCase().includes(q) && !String(it.sport || "").toLowerCase().includes(q)) {
      return false;
    }
    return true;
  });
  list.sort((a, b) => {
    if (sortBy === "date_desc") return (b.mtime || 0) - (a.mtime || 0);
    if (sortBy === "name_asc") return a.name.localeCompare(b.name);
    if (sortBy === "dist_desc") return (b.distance_km || 0) - (a.distance_km || 0);
    return 0;
  });
  return list;
}

function renderStravaKindFilters() {
  const wrap = document.getElementById("strava-kind-filters");
  if (!wrap) return;
  const counts = { Routes: 0, Segments: 0, Activities: 0 };
  for (const it of stravaItems) counts[it.kind] = (counts[it.kind] || 0) + 1;
  wrap.innerHTML = ["Routes", "Segments", "Activities"]
    .map((k) => {
      const on = stravaActiveKinds.has(k);
      const label = k === "Segments" ? "★ Starred Segments" : k;
      return `<button type="button" class="filter-chip ${on ? "active" : ""}" data-strava-kind="${k}">${label} (${counts[k] || 0})</button>`;
    })
    .join("");
  wrap.querySelectorAll(".filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const k = btn.dataset.stravaKind;
      if (stravaActiveKinds.has(k)) stravaActiveKinds.delete(k);
      else stravaActiveKinds.add(k);
      renderStravaKindFilters();
      renderStravaList();
    });
  });
}

let _stravaFocusKey = null;
function renderStravaList() {
  const listEl = document.getElementById("strava-trails-list");
  _stravaFocusKey = _captureFocusKey(listEl);
  const visible = getFilteredStravaItems();
  document.getElementById("strava-trails-counter").textContent = stravaItems.length
    ? `Showing ${visible.length} of ${stravaItems.length} item(s) • ${stravaSelectedKeys.size} selected`
    : "No Strava items loaded";
  document.getElementById("btn-strava-select-all").disabled = visible.length === 0;
  document.getElementById("btn-strava-clear").disabled = stravaSelectedKeys.size === 0;
  const impBtn = document.getElementById("btn-strava-import");
  impBtn.disabled = stravaSelectedKeys.size === 0;
  impBtn.textContent = `↓ Import Selected (${stravaSelectedKeys.size})`;

  if (!stravaItems.length) {
    listEl.innerHTML = `<div class="empty-state small">No Strava routes, starred segments, or GPS activities found.</div>`;
    return;
  }
  if (!visible.length) {
    listEl.innerHTML = `<div class="empty-state small">No items match the selected filter — click <b>Routes</b>, <b>★ Starred Segments</b>, or <b>Activities</b> above.</div>`;
    return;
  }
  listEl.innerHTML = visible
    .map((it) => {
      const checked = stravaSelectedKeys.has(it.item_key);
      return `
        <div class="device-trail-row ${checked ? "selected-row" : ""}" data-skey="${escapeHtml(it.item_key)}" tabindex="0" role="button" aria-pressed="${checked}" aria-label="${escapeHtml(it.name)}">
          <input type="checkbox" class="strava-row-check" ${checked ? "checked" : ""} aria-label="Select ${escapeHtml(it.name)} for import" />
          <div style="flex:1;">
            <b>${it.starred ? "★ " : ""}${escapeHtml(it.name)}</b>
            <div class="muted small">${escapeHtml(it.kind === "Segments" ? "Starred Segment" : it.kind)} • ${escapeHtml(it.sport)}${it.place ? ` • ${escapeHtml(it.place)}` : ""}${it.date ? ` • ${escapeHtml(it.date)}` : ""} • ${fmtDist(it.distance_km)}${it.elevation_gain_m > 0 ? ` • ↗ ${fmtElev(it.elevation_gain_m)}` : ""}${it.average_grade != null ? ` • ${escapeHtml(it.average_grade)}% avg` : ""}${it.pr_elapsed_s ? ` • PR ${escapeHtml(fmtPrTime(it.pr_elapsed_s))}` : ""}${it.effort_count ? ` • ${escapeHtml(it.effort_count)} efforts` : ""}</div>
          </div>
          ${it.kind !== "Activities" ? `<button class="btn btn-sm" type="button" data-strava-garmin="${escapeHtml(it.item_key)}" title="Send to a plugged-in Garmin as a course with turn cues (no library import needed)">→ Garmin</button>` : ""}
          <span class="mini-tag" style="background:rgba(252,76,2,0.16);color:#fb923c;">Strava</span>
        </div>
      `;
    })
    .join("");
  listEl.querySelectorAll(".device-trail-row").forEach((row) => {
    row.addEventListener("click", (event) => {
      if (event.target.closest("input, button, a")) return;
      const k = row.dataset.skey;
      if (stravaSelectedKeys.has(k)) stravaSelectedKeys.delete(k);
      else stravaSelectedKeys.add(k);
      renderStravaList();
    });
    const garminBtn = row.querySelector("[data-strava-garmin]");
    if (garminBtn) garminBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      sendStravaItemToGarmin(row.dataset.skey, garminBtn);
    });
    const check = row.querySelector(".strava-row-check");
    if (check) check.addEventListener("change", () => {
      const k = row.dataset.skey;
      if (check.checked) stravaSelectedKeys.add(k);
      else stravaSelectedKeys.delete(k);
      renderStravaList();
    });
  });
  _restoreFocusKey(listEl, _stravaFocusKey);
}

function fmtPrTime(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, "0");
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

async function sendStravaItemToGarmin(itemKey, btn) {
  const it = stravaItems.find((x) => x.item_key === itemKey);
  if (!it) return;
  if (!_setBtnBusy(btn, true, "Sending…")) return;
  try {
    const out = await api("/api/strava/send-to-garmin", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        kind: it.kind, strava_id: it.strava_id, name: it.name,
        include_turn_cues: document.getElementById("strava-turn-cues")?.checked !== false,
      }),
    });
    toast(`✓ Sent "${out.course_name}" to Garmin (${out.turn_cues} turn cues) — no library import needed.${out.note ? ` ${out.note}` : ""}`, "ok");
  } catch (err) {
    toast(err.message, "err");
  } finally {
    _setBtnBusy(btn, false);
  }
}

async function loadStravaItems() {
  const listEl = document.getElementById("strava-trails-list");
  listEl.innerHTML = `<div class="empty-state small">Loading Routes, Starred Segments &amp; Activities from Strava...</div>`;
  bgTaskStart("strava-load", "Loading Strava Routes, Segments & Activities...");
  try {
    const res = await api("/api/strava/items");
    stravaItems = res.items || [];
    stravaSelectedKeys.clear();
    const sub = document.getElementById("strava-sync-subtitle");
    if (sub && res.athlete_name) sub.textContent = `Connected as ${res.athlete_name}`;
    renderStravaKindFilters();
    renderStravaList();
  } catch (err) {
    listEl.innerHTML = `<div class="empty-state small">${escapeHtml(err.message)}</div>`;
    toast(err.message, "warn");
  } finally {
    bgTaskEnd("strava-load");
  }
}

const _btnOpenStrava = document.getElementById("btn-open-strava-sync");
if (_btnOpenStrava) {
  _btnOpenStrava.addEventListener("click", async () => {
    try {
      const st = await api("/api/strava/status");
      if (!st.connected) {
        toast("Connect your Strava account in Settings first", "warn");
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
        const sb = document.querySelector('.tab-btn[data-tab="settings"]');
        if (sb) sb.classList.add("active");
        document.getElementById("tab-settings").classList.add("active");
        return;
      }
      document.getElementById("strava-sync-modal").classList.remove("hidden");
      loadStravaItems();
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

const _btnCloseStrava = document.getElementById("btn-close-strava-sync");
if (_btnCloseStrava) {
  _btnCloseStrava.addEventListener("click", () => {
    document.getElementById("strava-sync-modal").classList.add("hidden");
  });
}
const _stravaModal = document.getElementById("strava-sync-modal");
if (_stravaModal) {
  _stravaModal.addEventListener("click", (e) => {
    if (e.target.id === "strava-sync-modal") _stravaModal.classList.add("hidden");
  });
}
const _btnRefreshStrava = document.getElementById("btn-refresh-strava");
if (_btnRefreshStrava) _btnRefreshStrava.addEventListener("click", loadStravaItems);
const _stravaFilterIn = document.getElementById("strava-filter-input");
if (_stravaFilterIn) _stravaFilterIn.addEventListener("input", debounce120(renderStravaList));
const _stravaSortSel = document.getElementById("strava-sort-by");
if (_stravaSortSel) _stravaSortSel.addEventListener("change", renderStravaList);
const _btnStravaSelAll = document.getElementById("btn-strava-select-all");
if (_btnStravaSelAll) {
  _btnStravaSelAll.addEventListener("click", () => {
    for (const it of getFilteredStravaItems()) stravaSelectedKeys.add(it.item_key);
    renderStravaList();
  });
}
const _btnStravaClear = document.getElementById("btn-strava-clear");
if (_btnStravaClear) {
  _btnStravaClear.addEventListener("click", () => {
    stravaSelectedKeys.clear();
    renderStravaList();
  });
}
const _btnStravaImport = document.getElementById("btn-strava-import");
if (_btnStravaImport) {
  _btnStravaImport.addEventListener("click", async () => {
    const chosen = stravaItems.filter((it) => stravaSelectedKeys.has(it.item_key));
    if (!chosen.length) return;
    stravaSelectedKeys.clear();
    renderStravaList();
    document.getElementById("strava-sync-modal").classList.add("hidden");

    let cancelled = false;
    const ctrl = new AbortController();
    bgTaskStart("strava-import", `Importing 1/${chosen.length} from Strava...`, () => {
      cancelled = true;
      ctrl.abort();
      toast("Stopped Strava import");
    });
    let ok = 0, dups = 0, errs = 0;
    try {
      for (let i = 0; i < chosen.length; i++) {
        if (cancelled) break;
        const it = chosen[i];
        bgTaskUpdate("strava-import", `Strava ${i + 1}/${chosen.length}: ${it.name}`);
        const res = await api("/api/strava/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ items: [{ kind: it.kind, strava_id: it.strava_id, name: it.name }] }),
          signal: ctrl.signal,
        });
        for (const r of res.results || []) {
          if (r.status === "imported") { ok++; refreshLibraryProgressive(); }
          else if (String(r.status).startsWith("duplicate")) dups++;
          else errs++;
        }
      }
      if (ok > 0) refreshLibrary();
      if (!cancelled) {
        toast(`Strava import: ${ok} imported, ${dups} duplicate(s), ${errs} error(s)`, errs ? "warn" : "ok");
      } else if (ok > 0) {
        refreshLibrary();
      }
    } catch (err) {
      if (err?.name !== "AbortError") toast(`Strava import failed: ${err.message}`, "err");
    } finally {
      bgTaskEnd("strava-import");
    }
  });
}

const _btnSendStravaUpload = document.getElementById("btn-send-strava-upload");
if (_btnSendStravaUpload) {
  _btnSendStravaUpload.addEventListener("click", async () => {
    const chosen = getSelectedSendTrails();
    if (!chosen.length) return;
    if (chosen.length === 1) {
      const t = chosen[0];
      await _runSendAction("btn-send-strava-upload", "Uploading…", async () => {
        try {
          const res = await api(`/api/trails/${t.id}/send-to-strava`, { method: "POST" });
          toast(`Uploaded "${t.name}" to Strava (${res.status || "processing"})`);
          closeSendModal();
        } catch (err) {
          toast(err.message, "err");
        }
      });
      return;
    }

    closeSendModal();
    let cancelled = false;
    const ctrl = new AbortController();
    bgTaskStart("bulk-send-strava", `Uploading 1/${chosen.length} to Strava...`, () => {
      cancelled = true;
      ctrl.abort();
      toast("Stopped Strava upload");
    });

    let ok = 0;
    let errs = 0;
    let lastErr = "";
    try {
      const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
      for (let i = 0; i < chosen.length; i++) {
        if (cancelled) break;
        const t = chosen[i];
        bgTaskUpdate("bulk-send-strava", `Uploading ${i + 1}/${chosen.length} to Strava: ${t.name}`);
        // Pace bulk uploads (Strava: 100 requests / 15 min) and back
        // off on rate-limit responses instead of hammering through.
        if (i > 0) await sleep(1000);
        let attempt = 0;
        for (;;) {
          try {
            await api(`/api/trails/${t.id}/send-to-strava`, { method: "POST", signal: ctrl.signal });
            ok++;
            break;
          } catch (err) {
            if (cancelled || err?.name === "AbortError") break;
            if (/429|rate/i.test(err.message || "") && attempt < 3) {
              const waitMs = [5000, 15000, 45000][attempt++];
              bgTaskUpdate("bulk-send-strava", `Strava rate limit — waiting ${waitMs / 1000}s before retrying ${t.name}...`);
              await sleep(waitMs);
              if (cancelled) break;
              continue;
            }
            errs++;
            lastErr = err.message;
            break;
          }
        }
        if (cancelled) break;
      }
      if (cancelled) {
        toast(`Stopped Strava upload (${ok} uploaded${errs ? `, ${errs} failed` : ""})`, "warn");
      } else if (errs > 0) {
        toast(`Uploaded ${ok}/${chosen.length} to Strava (${errs} failed${lastErr ? `: ${lastErr}` : ""})`, "warn");
      } else {
        toast(`✓ Uploaded ${ok} trail(s) to Strava!`);
      }
    } finally {
      bgTaskEnd("bulk-send-strava");
    }
  });
}
const _btnSendStravaRoute = document.getElementById("btn-send-strava-route");
if (_btnSendStravaRoute) {
  _btnSendStravaRoute.addEventListener("click", () => {
    const chosen = getSelectedSendTrails();
    if (!chosen.length) return;
    _runSendAction("btn-send-strava-route", "Exporting…", async () => {
      window.open("https://www.strava.com/routes/new", "_blank", "noopener");
      try {
        const out = await exportSelectedTrails(chosen, { forceGpx: true });
        toast(
          out.isZip
            ? `Exported ${out.count} GPX files from My Trails as a .zip in your Downloads folder and opened Strava Route Builder. Unzip and import them there.`
            : "Exported GPX from My Trails to your Downloads folder and opened Strava Route Builder. Upload the file there to create a route."
        );
        closeSendModal();
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });
}

// Show toast after Strava OAuth redirect callback
(function _checkStravaCallbackParam() {
  const params = new URLSearchParams(window.location.search);
  const st = params.get("strava");
  if (!st) return;
  if (st === "connected") toast("Connected to Strava!");
  else if (st === "error") toast("Strava authorization failed or was cancelled.", "warn");
  params.delete("strava");
  const clean = params.toString();
  window.history.replaceState({}, "", window.location.pathname + (clean ? `?${clean}` : ""));
})();

/* ==================== GPX HEALTH / NEEDS ATTENTION ==================== */
let gpxHealthIssues = [];

function renderAttentionModal() {
  const listEl = document.getElementById("attention-list");
  if (!listEl) return;
  if (!gpxHealthIssues.length) {
    listEl.innerHTML = `<div class="empty-state small">All GPX files in your library look healthy!</div>`;
    return;
  }
  listEl.innerHTML = gpxHealthIssues
    .map((item) => {
      const isErr = item.status === "error";
      const issueCodes = new Set((item.issues || []).map((i) => i.code));
      const canShowOnMap =
        !issueCodes.has("missing_file") &&
        !issueCodes.has("corrupt_xml") &&
        !issueCodes.has("too_few_points");
      const badge = isErr
        ? `<span class="status-tag" style="background:rgba(239,68,68,0.18);color:#f87171;">Error</span>`
        : `<span class="status-tag" style="background:rgba(251,191,36,0.16);color:#fcd34d;">Warning</span>`;
      const ul = (item.issues || [])
        .map((iss) => `<li>${escapeHtml(iss.message)}</li>`)
        .join("");
      return `
        <div class="attention-row ${isErr ? "is-error" : ""}" data-trail-id="${Number(item.trail_id)}" data-trail-name="${escapeHtml(item.name)}">
          <div style="flex:1;min-width:0;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              ${badge}
              <b>${escapeHtml(item.name)}</b>
              <span class="muted small">${escapeHtml(item.state || "")}${item.country ? `, ${escapeHtml(item.country)}` : ""}</span>
            </div>
            <ul class="attention-issues">${ul}</ul>
          </div>
          <div class="attention-actions">
            ${
              canShowOnMap
                ? `<button class="btn btn-sm" type="button" data-action="attention-map" data-id="${Number(item.trail_id)}">🗺 Show on Map</button>`
                : ""
            }
            ${
              item.auto_fixable
                ? `<button class="btn btn-sm btn-primary" type="button" data-action="attention-autofix" data-id="${Number(item.trail_id)}">🔧 Auto-Fix</button>`
                : ""
            }
            ${
              canShowOnMap
                ? `<button class="btn btn-sm" type="button" data-action="attention-edit" data-id="${Number(item.trail_id)}">✏ Edit GPX</button>`
                : ""
            }
            <button class="btn btn-sm btn-ghost" type="button" data-action="attention-dismiss" data-id="${Number(item.trail_id)}" title="Ignore this warning">Dismiss</button>
            <button class="btn btn-sm btn-ghost btn-danger-ghost" type="button" data-action="attention-delete" data-id="${Number(item.trail_id)}">🗑 Delete</button>
          </div>
        </div>
      `;
    })
    .join("");
}

let _gpxHealthInFlight = false;
async function pollGpxHealth() {
  if (_gpxHealthInFlight) return;
  _gpxHealthInFlight = true;
  try {
    const res = await api("/api/health/gpx");
    gpxHealthIssues = res.issues || [];
    const pill = document.getElementById("btn-open-attention");
    if (pill) {
      if (gpxHealthIssues.length > 0) {
        pill.textContent = `⚠ Needs Attention (${gpxHealthIssues.length})`;
        pill.classList.remove("hidden");
      } else {
        pill.classList.add("hidden");
      }
    }
    const modal = document.getElementById("attention-modal");
    // Don't rebuild the list under the user's focus/click.
    if (modal && !modal.classList.contains("hidden") && !modal.contains(document.activeElement)) {
      renderAttentionModal();
    }
  } catch {} finally {
    _gpxHealthInFlight = false;
  }
}

function _setAttentionBanner(msg, level = "ok") {
  const el = document.getElementById("attention-status-banner");
  if (!el) return;
  if (!msg) {
    el.classList.add("hidden");
    el.textContent = "";
    return;
  }
  const styles = {
    ok: { border: "rgba(34,197,94,0.45)", bg: "rgba(34,197,94,0.12)", color: "#bbf7d0" },
    warn: { border: "rgba(251,191,36,0.5)", bg: "rgba(251,191,36,0.13)", color: "#fde68a" },
    err: { border: "rgba(239,68,68,0.5)", bg: "rgba(239,68,68,0.14)", color: "#fecaca" },
  };
  const st = styles[level] || styles.ok;
  el.style.borderColor = st.border;
  el.style.background = st.bg;
  el.style.color = st.color;
  el.textContent = msg;
  el.classList.remove("hidden");
}

window.autofixGpxHealth = async (trailId) => {
  const target = gpxHealthIssues.find((x) => x.trail_id === trailId);
  const name = target ? target.name : `Trail #${trailId}`;
  _setAttentionBanner(`⏳ Running Auto-Fix on "${name}"...`, "warn");
  try {
    const res = await api(`/api/health/gpx/${trailId}/autofix`, { method: "POST" });
    const summary = (res.changes || []).join(", ") || "re-checked";
    const ok = res.status === "ok";
    const msg = ok
      ? `✓ Auto-fixed "${name}": ${summary} — trail is now healthy!`
      : `⚠ Auto-fix on "${name}" (${summary}) — some issues still remain.`;
    _setAttentionBanner(msg, ok ? "ok" : "warn");
    toast(msg, ok ? "ok" : "warn");
    await pollGpxHealth();
    refreshLibrary();
  } catch (err) {
    const msg = `✕ Auto-fix failed for "${name}": ${err.message}`;
    _setAttentionBanner(msg, "err");
    toast(msg, "err");
  }
};

window.dismissGpxHealth = async (trailId) => {
  const target = gpxHealthIssues.find((x) => x.trail_id === trailId);
  const name = target ? target.name : `Trail #${trailId}`;
  try {
    await api(`/api/health/gpx/${trailId}/dismiss`, { method: "POST" });
    _setAttentionBanner(`Dismissed warning for "${name}".`, "ok");
    await pollGpxHealth();
  } catch (err) {
    _setAttentionBanner(`Dismiss failed: ${err.message}`, "err");
    toast(`Dismiss failed: ${err.message}`, "err");
  }
};

window.showAttentionOnMap = (trailId) => {
  document.getElementById("attention-modal").classList.add("hidden");
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
  const mapBtn = document.querySelector('.tab-btn[data-tab="map"]');
  if (mapBtn) mapBtn.classList.add("active");
  document.getElementById("tab-map").classList.add("active");
  if (state.map) state.map.resize();
  setTimeout(() => window.zoomToTrail(trailId), 60);
};

window.editGpxFromAttention = (trailId) => {
  document.getElementById("attention-modal").classList.add("hidden");
  window.openGpxEditor(trailId);
};

window.deleteFromAttention = (trailId) => {
  const row = document.querySelector(`.attention-row[data-trail-id="${trailId}"]`);
  const name = row ? row.dataset.trailName : undefined;
  document.getElementById("attention-modal").classList.add("hidden");
  window.openDeleteTrailModal(trailId, name);
};

const _btnOpenAttention = document.getElementById("btn-open-attention");
if (_btnOpenAttention) {
  _btnOpenAttention.addEventListener("click", () => {
    _setAttentionBanner("");
    document.getElementById("attention-modal").classList.remove("hidden");
    renderAttentionModal();
    pollGpxHealth();
  });
}
const _btnCloseAttention = document.getElementById("btn-close-attention");
if (_btnCloseAttention) {
  _btnCloseAttention.addEventListener("click", () => {
    document.getElementById("attention-modal").classList.add("hidden");
  });
}
const _attModal = document.getElementById("attention-modal");
if (_attModal) {
  _attModal.addEventListener("click", (e) => {
    if (e.target.id === "attention-modal") _attModal.classList.add("hidden");
  });
}
const _triggerHealthScan = async () => {
  try {
    _setAttentionBanner("⏳ Running low-priority GPX health check on all trails...", "warn");
    await api("/api/health/gpx/scan?force_all=true", { method: "POST" });
    toast("Running low-priority GPX health check in background...");
    setTimeout(async () => {
      await pollGpxHealth();
      if (!gpxHealthIssues.length) {
        _setAttentionBanner("✓ Re-check complete — all GPX files look healthy!", "ok");
      }
    }, 2500);
    setTimeout(pollGpxHealth, 7000);
  } catch (err) {
    _setAttentionBanner(`Health check failed: ${err.message}`, "err");
    toast(`Health check failed: ${err.message}`, "err");
  }
};
const _btnAttRescan = document.getElementById("btn-attention-rescan");
if (_btnAttRescan) _btnAttRescan.addEventListener("click", _triggerHealthScan);
const _btnCheckHealth = document.getElementById("btn-check-gpx-health");
if (_btnCheckHealth) _btnCheckHealth.addEventListener("click", _triggerHealthScan);

// Gentle background polling (starts 8s after load, every 30s)
setTimeout(() => {
  pollGpxHealth();
  setInterval(() => { if (!document.hidden) pollGpxHealth(); }, 30000);
}, 8000);

/* ==================== DELETE TRAIL MODAL ==================== */
let pendingDeleteTrailId = null;

window.openDeleteTrailModal = (id, fallbackName) => {
  const t = (state.trails || []).find((x) => x.id === id);
  pendingDeleteTrailId = id;
  document.getElementById("delete-trail-name").textContent =
    (t && t.name) || fallbackName || "this trail";
  document.getElementById("delete-trail-subtitle").textContent =
    (t && [t.state, t.country].filter(Boolean).join(", ")) || "Saved trail";
  document.getElementById("delete-trail-from-disk").checked = true;
  document.getElementById("delete-trail-modal").classList.remove("hidden");
};

function closeDeleteTrailModal() {
  pendingDeleteTrailId = null;
  document.getElementById("delete-trail-modal").classList.add("hidden");
}

document.getElementById("btn-close-delete-trail").addEventListener("click", closeDeleteTrailModal);
document.getElementById("btn-cancel-delete-trail").addEventListener("click", closeDeleteTrailModal);
document.getElementById("delete-trail-modal").addEventListener("click", (e) => {
  if (e.target.id === "delete-trail-modal") closeDeleteTrailModal();
});

document.getElementById("btn-confirm-delete-trail").addEventListener("click", async () => {
  if (pendingDeleteTrailId == null) return;
  const id = pendingDeleteTrailId;
  const t = (state.trails || []).find((x) => x.id === id);
  const name = t ? t.name : "trail";
  const deleteFile = document.getElementById("delete-trail-from-disk").checked;
  const btn = document.getElementById("btn-confirm-delete-trail");
  btn.disabled = true;
  try {
    await api(`/api/trails/${id}?delete_file=${deleteFile ? "true" : "false"}`, { method: "DELETE" });
    closeDeleteTrailModal();
    if (state.selectedTrailId === id) {
      state.selectedTrailId = null;
      document.getElementById("elev-drawer").classList.add("hidden");
      setMapEndpoints(state.map, state.mapLoaded, "selected-endpoints", null, null);
      updateSelectedTrailStyle();
      clearSelectedTrailCallout();
    }
    await refreshLibrary();
    toast(`Deleted "${name}"`, "ok");
  } catch (err) {
    toast(`Delete failed: ${err.message}`, "err");
  } finally {
    btn.disabled = false;
  }
});

/* ==================== SNAPSHOT IMAGE METADATA (EXIF GPS / PNG text) ====================
   Hand-rolled, no dependency. JPEG gets an APP1 EXIF segment (GPS lat/lon,
   altitude when known, DateTimeOriginal, ImageDescription, Software);
   PNG gets iTXt chunks (Title/Description/Creation Time/GPS). Pure
   Uint8Array -> Uint8Array so tests can exercise them under Node. */
function _snapAsciiBytes(str) {
  const clean = String(str || "")
    .replace(/•/g, "|").replace(/↗/g, "gain").replace(/—/g, "-")
    .replace(/[^\x20-\x7e]/g, "?");
  const out = new Uint8Array(clean.length + 1);
  for (let i = 0; i < clean.length; i++) out[i] = clean.charCodeAt(i);
  return out;
}
function _snapUtf8Bytes(str) {
  return new TextEncoder().encode(String(str || ""));
}
function _snapExifDateTime(date) {
  const d = date instanceof Date ? date : new Date(date || Date.now());
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}:${p(d.getMonth() + 1)}:${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function _snapDmsRationals(absDeg) {
  let deg = Math.floor(absDeg);
  const minFloat = (absDeg - deg) * 60;
  let min = Math.floor(minFloat);
  let sec = Math.round((minFloat - min) * 60 * 10000);
  if (sec >= 600000) {
    sec -= 600000;
    min += 1;
  }
  if (min >= 60) {
    min -= 60;
    deg += 1;
  }
  return [[deg, 1], [min, 1], [sec, 10000]];
}
function _snapHasGps(meta) {
  if (!meta || meta.coordLat === null || meta.coordLat === undefined || meta.coordLat === "") return false;
  if (meta.coordLon === null || meta.coordLon === undefined || meta.coordLon === "") return false;
  const lat = Number(meta.coordLat);
  const lon = Number(meta.coordLon);
  return Number.isFinite(lat) && Number.isFinite(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180;
}
function _buildExifTiff(meta) {
  const lat = Number(meta.coordLat);
  const lon = Number(meta.coordLon);
  const hasGps = _snapHasGps(meta);
  const ele = Number(meta.coordEle);
  const hasEle = hasGps && meta.coordEle !== null && meta.coordEle !== undefined &&
    meta.coordEle !== "" && Number.isFinite(ele);
  const desc = [meta.title, meta.statsLine, meta.locationLine].filter(Boolean).join(" | ");
  const when = _snapExifDateTime(meta.createdAt);

  // Entry: [tag, type, values] type 1=BYTE 2=ASCII 4=LONG 5=RATIONAL.
  // Pointer entries get their offset filled in during layout.
  const ifd0 = [
    [0x010e, 2, _snapAsciiBytes(desc)],
    [0x0131, 2, _snapAsciiBytes("FindTrails")],
    [0x0132, 2, _snapAsciiBytes(when)],
    [0x8769, 4, "EXIF_PTR"],
  ];
  if (hasGps) ifd0.push([0x8825, 4, "GPS_PTR"]);
  const exifIfd = [[0x9003, 2, _snapAsciiBytes(when)]];
  const gpsIfd = hasGps ? [
    [0x0000, 1, new Uint8Array([2, 3, 0, 0])],
    [0x0001, 2, _snapAsciiBytes(lat >= 0 ? "N" : "S")],
    [0x0002, 5, _snapDmsRationals(Math.abs(lat))],
    [0x0003, 2, _snapAsciiBytes(lon >= 0 ? "E" : "W")],
    [0x0004, 5, _snapDmsRationals(Math.abs(lon))],
  ] : [];
  if (hasEle) {
    gpsIfd.push([0x0005, 1, new Uint8Array([ele < 0 ? 1 : 0])]);
    gpsIfd.push([0x0006, 5, [[Math.round(Math.abs(ele) * 100), 100]]]);
  }
  const typeSize = { 1: 1, 2: 1, 4: 4, 5: 8 };
  const entryBytes = (e) => {
    if (e[1] === 5) return e[2].length * 8;
    if (typeof e[2] === "string") return 4;
    return e[2].length * typeSize[e[1]];
  };
  const entryCount = (e) => (e[1] === 5 ? e[2].length : typeof e[2] === "string" ? 1 : e[2].length);
  const ifdSize = (entries) => 2 + entries.length * 12 + 4;

  const ifd0Off = 8;
  const exifOff = ifd0Off + ifdSize(ifd0);
  const gpsOff = exifOff + ifdSize(exifIfd);
  let dataOff = gpsOff + (hasGps ? ifdSize(gpsIfd) : 0);
  const blobs = [];
  const layout = (entries) => entries.map((e) => {
    let valueOff = null;
    if (entryBytes(e) > 4) {
      valueOff = dataOff;
      dataOff += entryBytes(e);
      if (dataOff % 2) dataOff += 1;
      blobs.push([valueOff, e]);
    }
    return [e, valueOff];
  });
  const laid0 = layout(ifd0);
  const laidExif = layout(exifIfd);
  const laidGps = layout(gpsIfd);

  const out = new Uint8Array(dataOff);
  const dv = new DataView(out.buffer);
  out[0] = 0x49; out[1] = 0x49; // little-endian "II"
  dv.setUint16(2, 42, true);
  dv.setUint32(4, ifd0Off, true);
  const writeEntryValue = (pos, e) => {
    if (typeof e[2] === "string") {
      dv.setUint32(pos, e[2] === "EXIF_PTR" ? exifOff : gpsOff, true);
    } else if (e[1] === 5) {
      e[2].forEach(([num, den], i) => {
        dv.setUint32(pos + i * 8, num, true);
        dv.setUint32(pos + i * 8 + 4, den, true);
      });
    } else if (e[1] === 4) {
      dv.setUint32(pos, e[2][0] || 0, true);
    } else {
      out.set(e[2], pos);
    }
  };
  const writeIfd = (off, laid) => {
    dv.setUint16(off, laid.length, true);
    laid.forEach(([e, valueOff], i) => {
      const pos = off + 2 + i * 12;
      dv.setUint16(pos, e[0], true);
      dv.setUint16(pos + 2, e[1], true);
      dv.setUint32(pos + 4, entryCount(e), true);
      if (valueOff === null) writeEntryValue(pos + 8, e);
      else dv.setUint32(pos + 8, valueOff, true);
    });
    dv.setUint32(off + 2 + laid.length * 12, 0, true);
  };
  writeIfd(ifd0Off, laid0);
  writeIfd(exifOff, laidExif);
  if (hasGps) writeIfd(gpsOff, laidGps);
  for (const [off, e] of blobs) writeEntryValue(off, e);
  return out;
}
function embedJpegExif(bytes, meta) {
  if (!bytes || bytes.length < 2 || bytes[0] !== 0xff || bytes[1] !== 0xd8) return bytes;
  const tiff = _buildExifTiff(meta || {});
  const header = _snapAsciiBytes("Exif").slice(0, 4);
  const segLen = 2 + 6 + tiff.length;
  if (segLen > 0xffff) return bytes;
  const seg = new Uint8Array(2 + segLen);
  seg[0] = 0xff; seg[1] = 0xe1;
  seg[2] = (segLen >> 8) & 0xff; seg[3] = segLen & 0xff;
  seg.set(header, 4);
  seg.set(tiff, 10);
  const out = new Uint8Array(bytes.length + seg.length);
  out.set(bytes.subarray(0, 2), 0);
  out.set(seg, 2);
  out.set(bytes.subarray(2), 2 + seg.length);
  return out;
}
const _PNG_CRC_TABLE = (() => {
  const table = new Int32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c;
  }
  return table;
})();
function _pngCrc32(bytes) {
  let c = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) {
    c = _PNG_CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}
function _pngTextChunk(keyword, text) {
  // iTXt: keyword\0 compressionFlag(0) compressionMethod(0) language\0 translated\0 text(UTF-8)
  const kw = _snapAsciiBytes(keyword).slice(0, -1);
  const body = _snapUtf8Bytes(text);
  const data = new Uint8Array(kw.length + 1 + 2 + 1 + 1 + body.length);
  data.set(kw, 0);
  data.set(body, kw.length + 5);
  const chunk = new Uint8Array(12 + data.length);
  const dv = new DataView(chunk.buffer);
  dv.setUint32(0, data.length, false);
  chunk.set(_snapAsciiBytes("iTXt").slice(0, 4), 4);
  chunk.set(data, 8);
  dv.setUint32(8 + data.length, _pngCrc32(chunk.subarray(4, 8 + data.length)), false);
  return chunk;
}
function embedPngText(bytes, meta) {
  const magic = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];
  if (!bytes || bytes.length < 33 || magic.some((b, i) => bytes[i] !== b)) return bytes;
  const m = meta || {};
  const lat = Number(m.coordLat);
  const lon = Number(m.coordLon);
  const hasGps = _snapHasGps(m);
  const pairs = [
    ["Title", m.title || "FindTrails Map Snapshot"],
    ["Description", [m.title, m.statsLine, m.locationLine, m.overlaysText].filter(Boolean).join(" | ")],
    ["Creation Time", m.createdAt || new Date().toISOString()],
    ["Software", "FindTrails"],
  ];
  if (hasGps) {
    pairs.push(["GPSLatitude", lat.toFixed(6)]);
    pairs.push(["GPSLongitude", lon.toFixed(6)]);
    if (Number.isFinite(Number(m.coordEle)) && m.coordEle !== null && m.coordEle !== undefined) {
      pairs.push(["GPSAltitude", `${Number(m.coordEle).toFixed(1)} m`]);
    }
  }
  const chunks = pairs.filter(([, v]) => v).map(([k, v]) => _pngTextChunk(k, v));
  const insertAt = 33; // signature (8) + IHDR chunk (25)
  const total = chunks.reduce((n, c) => n + c.length, 0);
  const out = new Uint8Array(bytes.length + total);
  out.set(bytes.subarray(0, insertAt), 0);
  let pos = insertAt;
  for (const c of chunks) { out.set(c, pos); pos += c.length; }
  out.set(bytes.subarray(insertAt), pos);
  return out;
}
async function _snapshotBlobWithMetadata(canvas, fmt, meta, includeGps) {
  const mime = fmt === "jpeg" ? "image/jpeg" : "image/png";
  const blob = await _canvasToBlob(canvas, mime, 0.92);
  if (!blob) return blob;
  const bytes = new Uint8Array(await blob.arrayBuffer());
  const effective = includeGps ? meta : { ...meta, coordLat: null, coordLon: null, coordEle: null };
  const tagged = fmt === "jpeg" ? embedJpegExif(bytes, effective) : embedPngText(bytes, effective);
  return new Blob([tagged], { type: mime });
}
function _snapshotIncludeGps() {
  const el = document.getElementById("snapshot-include-gps");
  return !el || el.checked;
}


/* ==================== MAP SNAPSHOT ==================== */
const snapshotState = {
  rawCanvas: null, // 2D copy of the WebGL canvas; no base64 dataURL retained
  rawWidth: 0,
  rawHeight: 0,
  meta: null,
  elevSvgDataUrl: null,
  elevImg: null,
  compositeCanvas: null,
  compositeKey: null, // "footer" | "plain" for the current capture
  previewUrl: null, // objectURL currently shown in the preview <img>
  previewKey: null, // compositeKey the preview encodes, null = raw capture
  taggedCache: new Map(), // `${compositeKey}|${fmt}|gps|nogps` -> Promise<Blob>
  thumbCache: new Map(), // compositeKey -> Promise<Blob|null>
  renderSeq: 0,
  opening: false,
};
const SNAPSHOT_THUMB_MAX_PX = 400;

function _snapshotFormat() {
  return document.getElementById("snapshot-format")?.value || "png";
}

function _setSnapshotActionsEnabled(enabled) {
  for (const id of [
    "btn-snapshot-copy", "btn-snapshot-download", "btn-snapshot-share",
    "btn-snapshot-print", "btn-snapshot-gallery-save",
  ]) {
    const btn = document.getElementById(id);
    if (btn && !btn.dataset.busy) btn.disabled = !enabled;
  }
}

function _showSnapshotLoading(text) {
  const el = document.getElementById("snapshot-loading");
  document.getElementById("snapshot-loading-text").textContent = text;
  el.classList.remove("hidden");
  _setAriaBusy(document.getElementById("snapshot-preview-wrap"), true);
}

function _hideSnapshotLoading() {
  document.getElementById("snapshot-loading").classList.add("hidden");
  _setAriaBusy(document.getElementById("snapshot-preview-wrap"), false);
}

function _setSnapshotPreview(blob, previewKey) {
  if (!blob) return;
  if (snapshotState.previewUrl) URL.revokeObjectURL(snapshotState.previewUrl);
  snapshotState.previewUrl = URL.createObjectURL(blob);
  snapshotState.previewKey = previewKey;
  document.getElementById("snapshot-preview-img").src = snapshotState.previewUrl;
}

function _resetSnapshotCapture() {
  snapshotState.renderSeq += 1; // invalidate any in-flight capture/render
  if (snapshotState.previewUrl) URL.revokeObjectURL(snapshotState.previewUrl);
  snapshotState.previewUrl = null;
  snapshotState.previewKey = null;
  snapshotState.rawCanvas = null;
  snapshotState.compositeCanvas = null;
  snapshotState.compositeKey = null;
  snapshotState.meta = null;
  snapshotState.elevSvgDataUrl = null;
  snapshotState.elevImg = null;
  snapshotState.taggedCache.clear();
  snapshotState.thumbCache.clear();
  document.getElementById("snapshot-preview-img").removeAttribute("src");
}

/* Tagged (EXIF/PNG-text) blob per format + GPS toggle + footer state,
   encoded once and reused by Download/Share/Save-to-Gallery. Toggling
   format or GPS back and forth never re-encodes an unchanged combo. */
function _taggedSnapshotBlob(fmt, includeGps) {
  const key = `${snapshotState.compositeKey}|${fmt}|${includeGps ? "gps" : "nogps"}`;
  let pending = snapshotState.taggedCache.get(key);
  if (!pending) {
    pending = _snapshotBlobWithMetadata(
      snapshotState.compositeCanvas, fmt, snapshotState.meta, includeGps
    ).then((blob) => {
      if (!blob) throw new Error("Image encoding failed");
      return blob;
    }).catch((err) => {
      snapshotState.taggedCache.delete(key);
      throw err;
    });
    snapshotState.taggedCache.set(key, pending);
  }
  return pending;
}

function _copySnapshotBlob() {
  const key = `${snapshotState.compositeKey}|copy-png`;
  let pending = snapshotState.taggedCache.get(key);
  if (!pending) {
    pending = _canvasToBlob(snapshotState.compositeCanvas, "image/png")
      .then((blob) => {
        if (!blob) throw new Error("Image encoding failed");
        return blob;
      }).catch((err) => {
        snapshotState.taggedCache.delete(key);
        throw err;
      });
    snapshotState.taggedCache.set(key, pending);
  }
  return pending;
}

/* Encode the currently-selected tagged combo in the background so
   Download/Share/Save are instant (and Share keeps its user gesture). */
function _preencodeSnapshotBlob() {
  if (!snapshotState.compositeCanvas) return;
  _taggedSnapshotBlob(_snapshotFormat(), _snapshotIncludeGps()).catch(() => {});
}

/* 400px JPEG thumbnail from any drawable source (composite canvas at
   save time, or a loaded gallery <img> when backfilling a legacy
   item). Returns null if encoding is unavailable/tainted. */
async function _makeThumbBlob(source, srcWidth, srcHeight) {
  if (!source || !srcWidth || !srcHeight) return null;
  const scale = Math.min(1, SNAPSHOT_THUMB_MAX_PX / srcWidth);
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(srcWidth * scale));
  canvas.height = Math.max(1, Math.round(srcHeight * scale));
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#0f1419"; // JPEG has no alpha
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(source, 0, 0, canvas.width, canvas.height);
  return _canvasToBlob(canvas, "image/jpeg", 0.8);
}

function _snapshotThumbBlob() {
  const key = snapshotState.compositeKey;
  let pending = snapshotState.thumbCache.get(key);
  if (!pending) {
    pending = _makeThumbBlob(
      snapshotState.compositeCanvas,
      snapshotState.compositeCanvas?.width,
      snapshotState.compositeCanvas?.height
    ).catch(() => null);
    snapshotState.thumbCache.set(key, pending);
  }
  return pending;
}

function _getActiveBasemapLabel(switcherId) {
  const active = document.querySelector(`#${switcherId} .map-btn.active`);
  return active ? active.textContent.trim() : "Topo";
}

function _collectSnapshotMeta(mode) {
  const isExplore = mode === "explore";
  const targetMap = isExplore ? exploreMap : state.map;
  const center = targetMap ? targetMap.getCenter() : { lat: 0, lng: 0 };
  const basemap = _getActiveBasemapLabel(isExplore ? "explore-basemap-switcher" : "basemap-switcher");

  const activeOverlays = [basemap];
  const checkActive = (id, label) => {
    const el = document.getElementById(id);
    if (el && el.classList.contains("active")) activeOverlays.push(label);
  };
  if (isExplore) {
    checkActive("btn-explore-projection", "3D Globe");
    checkActive("btn-explore-terrain", "3D Terrain");
    checkActive("btn-explore-weather", "Weather");
    checkActive("btn-explore-public-lands", "Public Lands");
    checkActive("btn-explore-camp-water", "Camp & Water");
  } else {
    checkActive("btn-projection", "3D Globe");
    checkActive("btn-terrain", "3D Terrain");
    checkActive("btn-weather", "Weather");
    checkActive("btn-public-lands", "Public Lands");
    checkActive("btn-camp-water", "Camp & Water");
  }

  let title = isExplore ? "FindTrails — Globe Explore" : "FindTrails — Map Snapshot";
  let locationLine = `${center.lat.toFixed(5)}, ${center.lng.toFixed(5)}`;
  let statsLine = "";
  let fileBase = isExplore ? "findtrails-explore" : "findtrails-map";
  let coordLat = center.lat;
  let coordLon = center.lng;
  let coordEle = null;
  let trailId = null;
  let trailName = "";

  if (!isExplore && state.selectedTrailId) {
    const trail = (state.trails || []).find((t) => t.id === state.selectedTrailId);
    if (trail) {
      title = trail.name || title;
      fileBase = (trail.name || "trail").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "trail";
      const locParts = [trail.state, trail.country].filter(Boolean);
      if (locParts.length) locationLine = locParts.join(", ");
      const statParts = [];
      if (trail.distance_km) statParts.push(fmtDist(trail.distance_km));
      if (trail.elevation_gain_m) statParts.push(`↗ ${fmtElev(trail.elevation_gain_m)}`);
      if (trail.route_type) statParts.push(trail.route_type);
      const elevStatsEl = document.getElementById("elev-stats");
      if (elevStatsEl && elevStatsEl.textContent.trim()) {
        const estMatch = elevStatsEl.textContent.match(/~[^•\u00b7]+/);
        if (estMatch) statParts.push(estMatch[0].trim());
      }
      statsLine = statParts.join("  •  ");
      trailId = trail.id || null;
      trailName = trail.name || "";
      if (trail.start_lat != null && trail.start_lon != null) {
        coordLat = trail.start_lat;
        coordLon = trail.start_lon;
      }
    }
  }

  // Sample terrain elevation at the final resolved coordinates (trailhead if a
  // trail is selected, else map center) so EXIF altitude matches EXIF lat/lon.
  try {
    const ele = targetMap && targetMap.queryTerrainElevation
      ? targetMap.queryTerrainElevation({ lng: coordLon, lat: coordLat })
      : null;
    if (Number.isFinite(ele)) coordEle = ele;
  } catch {}

  const satBadge = document.getElementById(isExplore ? "explore-sat-date-badge" : "sat-date-badge");
  const satNote = satBadge && !satBadge.classList.contains("hidden") ? satBadge.textContent.trim() : "";

  return {
    mode,
    title,
    locationLine,
    statsLine,
    overlaysText: activeOverlays.join(" • "),
    satNote,
    dateStr: new Date().toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }),
    fileBase,
    coordLat,
    coordLon,
    coordEle,
    trailId,
    trailName,
    createdAt: new Date().toISOString(),
  };
}

function _loadImage(src) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = reject;
    img.src = src;
  });
}

function _captureElevSvgDataUrl() {
  const drawer = document.getElementById("elev-drawer");
  if (!drawer || drawer.classList.contains("hidden")) return null;
  const svg = drawer.querySelector("#elev-chart-container svg");
  if (!svg) return null;
  const clone = svg.cloneNode(true);
  clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  const xml = new XMLSerializer().serializeToString(clone);
  return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(xml);
}

async function _renderSnapshotComposite() {
  if (!snapshotState.rawCanvas) return;
  const seq = ++snapshotState.renderSeq;
  const includeFooter = document.getElementById("snapshot-include-footer").checked;
  const key = includeFooter ? "footer" : "plain";
  const meta = snapshotState.meta;
  _setSnapshotActionsEnabled(false);
  _showSnapshotLoading("Preparing snapshot…");
  try {
    if (snapshotState.compositeKey !== key || !snapshotState.compositeCanvas) {
      const w = snapshotState.rawCanvas.width;
      const h = snapshotState.rawCanvas.height;
      const scale = Math.max(1, Math.min(2, w / 1200));

      let elevImg = null;
      if (includeFooter && snapshotState.elevSvgDataUrl) {
        if (!snapshotState.elevImg) {
          try {
            snapshotState.elevImg = await _loadImage(snapshotState.elevSvgDataUrl);
          } catch { snapshotState.elevImg = null; }
        }
        elevImg = snapshotState.elevImg;
      }
      if (seq !== snapshotState.renderSeq) return;

      const footerH = includeFooter ? Math.round((elevImg ? 156 : 74) * scale) : 0;
      const out = document.createElement("canvas");
      out.width = w;
      out.height = h + footerH;
      const ctx = out.getContext("2d");

      ctx.fillStyle = "#0f1419";
      ctx.fillRect(0, 0, out.width, out.height);
      ctx.drawImage(snapshotState.rawCanvas, 0, 0, w, h);

      if (includeFooter && meta) {
        const padX = Math.round(20 * scale);
        const topY = h;
        ctx.fillStyle = "#121820";
        ctx.fillRect(0, topY, w, footerH);
        ctx.fillStyle = "#2a3642";
        ctx.fillRect(0, topY, w, Math.max(1, Math.round(scale)));

        // Left: Title & stats
        ctx.fillStyle = "#f1f5f9";
        ctx.font = `700 ${Math.round(18 * scale)}px system-ui, -apple-system, Segoe UI, sans-serif`;
        ctx.fillText(meta.title, padX, topY + Math.round(28 * scale));

        const subText = [meta.locationLine, meta.statsLine].filter(Boolean).join("   |   ");
        ctx.fillStyle = "#94a3b8";
        ctx.font = `500 ${Math.round(12.5 * scale)}px system-ui, -apple-system, Segoe UI, sans-serif`;
        ctx.fillText(subText, padX, topY + Math.round(50 * scale));

        // Right: Active overlays & date
        ctx.textAlign = "right";
        ctx.fillStyle = "#cbd5e1";
        ctx.font = `600 ${Math.round(12 * scale)}px system-ui, -apple-system, Segoe UI, sans-serif`;
        ctx.fillText(meta.overlaysText, w - padX, topY + Math.round(26 * scale));

        const rightSub = [meta.satNote, meta.dateStr, "FindTrails"].filter(Boolean).join("  •  ");
        ctx.fillStyle = "#64748b";
        ctx.font = `500 ${Math.round(11 * scale)}px system-ui, -apple-system, Segoe UI, sans-serif`;
        ctx.fillText(rightSub, w - padX, topY + Math.round(46 * scale));
        ctx.textAlign = "left";

        // Optional elevation chart strip
        if (elevImg) {
          const chartY = topY + Math.round(62 * scale);
          const chartH = Math.round(82 * scale);
          const chartW = w - padX * 2;
          ctx.fillStyle = "#0b1016";
          ctx.fillRect(padX, chartY, chartW, chartH);
          ctx.drawImage(elevImg, padX, chartY, chartW, chartH);
        }
      }
      snapshotState.compositeCanvas = out;
      snapshotState.compositeKey = key;
    }

    // Preview is a JPEG objectURL, re-encoded only when the composite
    // itself changes — format/GPS toggles never touch it.
    if (snapshotState.previewKey !== key || !snapshotState.previewUrl) {
      const previewBlob = await _canvasToBlob(snapshotState.compositeCanvas, "image/jpeg", 0.9);
      if (seq !== snapshotState.renderSeq) return;
      _setSnapshotPreview(previewBlob, key);
    }
    _hideSnapshotLoading();
    _setSnapshotActionsEnabled(true);
    _preencodeSnapshotBlob();
  } catch (err) {
    if (seq !== snapshotState.renderSeq) return;
    _showSnapshotLoading(`Could not prepare snapshot: ${err.message}`);
    toast(`Could not prepare snapshot: ${err.message}`, "err");
  }
}

async function openMapSnapshot(mode) {
  if (snapshotState.opening) return;
  const isExplore = mode === "explore";
  const targetMap = isExplore ? exploreMap : state.map;
  if (!targetMap) {
    toast("Map is still loading — try again in a second.", "warn");
    return;
  }
  snapshotState.opening = true;
  const triggerBtn = document.getElementById(
    isExplore ? "btn-explore-snapshot" : "btn-map-snapshot");
  _setBtnBusy(triggerBtn, true, "Capturing…");
  _resetSnapshotCapture();
  const seq = snapshotState.renderSeq;

  // Immediate shell: modal + loading state on the click, before the
  // WebGL capture (render callback) and composite encode.
  document.getElementById("snapshot-subtitle").textContent = "Capturing map…";
  _setSnapshotActionsEnabled(false);
  const shareBtn = document.getElementById("btn-snapshot-share");
  shareBtn.classList.remove("hidden"); // menu gates Share… per type; Copy/Reveal/Download always offered
  document.getElementById("snapshot-modal").classList.remove("hidden");
  _showSnapshotLoading("Capturing map…");

  try {
    // Copy the WebGL canvas into a 2D canvas synchronously inside the
    // render callback (works with preserveDrawingBuffer: false). The
    // raw capture stays a canvas bitmap — no base64 dataURL is kept.
    const canvas = targetMap.getCanvas();
    const rawCanvas = await new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        const copy = document.createElement("canvas");
        copy.width = canvas.width;
        copy.height = canvas.height;
        copy.getContext("2d").drawImage(canvas, 0, 0);
        resolve(copy);
      };
      targetMap.once("render", finish);
      targetMap.triggerRepaint();
      setTimeout(finish, 400);
    });
    if (seq !== snapshotState.renderSeq) return; // closed meanwhile

    snapshotState.rawCanvas = rawCanvas;
    snapshotState.rawWidth = rawCanvas.width;
    snapshotState.rawHeight = rawCanvas.height;
    snapshotState.meta = _collectSnapshotMeta(mode);
    snapshotState.elevSvgDataUrl = isExplore ? null : _captureElevSvgDataUrl();
    document.getElementById("snapshot-subtitle").textContent =
      `${snapshotState.meta.title} — ${snapshotState.meta.overlaysText}`;

    // Raw capture shows first; the footer composite swaps in async.
    const rawBlob = await _canvasToBlob(rawCanvas, "image/jpeg", 0.85);
    if (seq !== snapshotState.renderSeq) return;
    _setSnapshotPreview(rawBlob, null);
    await _renderSnapshotComposite();
  } catch (err) {
    if (seq !== snapshotState.renderSeq) return;
    _showSnapshotLoading(`Could not capture map snapshot: ${err.message}`);
    toast(`Could not capture map snapshot: ${err.message}`, "err");
  } finally {
    snapshotState.opening = false;
    _setBtnBusy(triggerBtn, false);
  }
}

function _closeSnapshotModal() {
  _resetSnapshotCapture();
  _hideSnapshotLoading();
  document.getElementById("snapshot-modal").classList.add("hidden");
}

function _canvasToBlob(canvas, mime, quality = 0.92) {
  return new Promise((resolve) => canvas.toBlob(resolve, mime, quality));
}

document.getElementById("btn-map-snapshot").addEventListener("click", () => openMapSnapshot("map"));
document.getElementById("btn-explore-from-map").addEventListener("click", () => {
  if (!state.map || !state.mapLoaded) return;
  const c = state.map.getCenter();
  const z = Math.min(13.8, Math.max(11.5, state.map.getZoom() - 0.5));
  window.jumpToExploreAt(c.lat, c.lng, z);
});
document.getElementById("btn-explore-snapshot").addEventListener("click", () => openMapSnapshot("explore"));
document.getElementById("btn-close-snapshot").addEventListener("click", _closeSnapshotModal);
document.getElementById("snapshot-modal").addEventListener("click", (e) => {
  if (e.target.id === "snapshot-modal") _closeSnapshotModal();
});
document.getElementById("snapshot-include-footer").addEventListener("change", _renderSnapshotComposite);
// Format/GPS changes only affect the tagged encode, which is cached
// per combo — no composite rebuild, no preview re-encode.
document.getElementById("snapshot-format").addEventListener("change", _preencodeSnapshotBlob);

document.getElementById("btn-snapshot-copy").addEventListener("click", async () => {
  if (!snapshotState.compositeCanvas) return;
  const btn = document.getElementById("btn-snapshot-copy");
  if (!_setBtnBusy(btn, true, "Copying…")) return;
  try {
    const blob = await _copySnapshotBlob();
    await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
    toast("Snapshot copied to clipboard — paste into email, chat, or docs!", "ok");
    _setBtnBusy(btn, false);
    btn.textContent = "✓ Copied!";
    setTimeout(() => { btn.textContent = "📋 Copy Image"; }, 1800);
  } catch (err) {
    _setBtnBusy(btn, false);
    toast(`Clipboard copy blocked by browser (${err.message}). Use Download instead.`, "warn");
  }
});

document.getElementById("btn-snapshot-download").addEventListener("click", async () => {
  if (!snapshotState.compositeCanvas) return;
  const btn = document.getElementById("btn-snapshot-download");
  if (!_setBtnBusy(btn, true, "Downloading…")) return;
  try {
    const fmt = _snapshotFormat();
    const ext = fmt === "jpeg" ? "jpg" : "png";
    const blob = await _taggedSnapshotBlob(fmt, _snapshotIncludeGps());
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${snapshotState.meta?.fileBase || "findtrails-map"}-snapshot.${ext}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(`Saved ${a.download}`, "ok");
  } catch (err) {
    toast(`Download failed: ${err.message}`, "err");
  } finally {
    _setBtnBusy(btn, false);
  }
});

document.getElementById("btn-snapshot-share").addEventListener("click", (e) => {
  if (!snapshotState.compositeCanvas) return;
  openShareMenu(e.currentTarget, _snapshotShareDescriptor());
});
document.getElementById("btn-snapshot-print").addEventListener("click", async () => {
  if (!snapshotState.compositeCanvas) return;
  const btn = document.getElementById("btn-snapshot-print");
  // Open the print window synchronously so popup blockers allow it,
  // then fill it once the (cached) PNG blob is ready.
  const win = window.open("", "_blank");
  if (!win) {
    toast("Pop-up blocked — allow pop-ups to print or save PDF.", "warn");
    return;
  }
  if (!_setBtnBusy(btn, true, "Preparing…")) { win.close(); return; }
  try {
    const blob = await _copySnapshotBlob();
    const url = URL.createObjectURL(blob);
    setTimeout(() => URL.revokeObjectURL(url), 60000);
    const m = snapshotState.meta || {};
    const gmapsUrl = `https://www.google.com/maps/search/?api=1&query=${m.coordLat?.toFixed(5) || 0},${m.coordLon?.toFixed(5) || 0}`;
    win.document.write(`<!DOCTYPE html>
<html><head><title>${escapeHtml(m.title || "FindTrails Map")}</title>
<style>
  body { font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 18px; color: #111827; }
  h1 { margin: 0 0 4px; font-size: 20px; }
  .meta { color: #4b5563; font-size: 13px; margin-bottom: 12px; }
  img { width: 100%; height: auto; border: 1px solid #d1d5db; border-radius: 6px; }
  .foot { margin-top: 10px; font-size: 11.5px; color: #6b7280; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
  @media print { body { margin: 8mm; } }
</style></head><body>
  <h1>${escapeHtml(m.title || "FindTrails Map Snapshot")}</h1>
  <div class="meta">${escapeHtml([m.locationLine, m.statsLine, m.overlaysText].filter(Boolean).join("  •  "))}</div>
  <img src="${url}" />
  <div class="foot">
    <span>Coordinates: ${m.coordLat?.toFixed(5) || ""}, ${m.coordLon?.toFixed(5) || ""} • Directions: ${gmapsUrl}</span>
    <span>Generated by FindTrails on ${escapeHtml(m.dateStr || "")} — Verify conditions &amp; carry backup navigation.</span>
  </div>
  <script>window.onload = () => { setTimeout(() => window.print(), 250); };<\/script>
</body></html>`);
    win.document.close();
  } catch (err) {
    win.close();
    toast(`Print failed: ${err.message}`, "err");
  } finally {
    _setBtnBusy(btn, false);
  }
});

/* ==================== SNAPSHOT GALLERY ==================== */
const galleryState = {
  items: [], total: 0, totalBytes: 0, offset: 0, current: null,
  loading: false, loadSeq: 0,
  backfillAttempted: new Set(), backfillQueue: [], backfillActive: 0,
};
const GALLERY_PAGE = 60;

function _fmtBytes(n) {
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

async function saveSnapshotToGallery() {
  if (!snapshotState.compositeCanvas) return;
  const btn = document.getElementById("btn-snapshot-gallery-save");
  if (!_setBtnBusy(btn, true, "Saving…")) return;
  const fmt = _snapshotFormat();
  const meta = { ...snapshotState.meta, includeGps: _snapshotIncludeGps() };
  try {
    // Tagged blob is cached per format/GPS/footer; the 400px JPEG
    // thumb rides along so the grid never downloads the original.
    const [blob, thumb] = await Promise.all([
      _taggedSnapshotBlob(fmt, meta.includeGps),
      _snapshotThumbBlob(),
    ]);
    const form = new FormData();
    form.append("file", blob, `snapshot.${fmt === "jpeg" ? "jpg" : "png"}`);
    if (thumb) form.append("thumb", thumb, "thumb.jpg");
    form.append("meta", JSON.stringify(meta));
    await api("/api/snapshots", { method: "POST", body: form });
    toast("Saved to snapshot gallery 🖼", "ok");
  } catch (err) {
    toast(`Could not save to gallery: ${err.message}`, "err");
  } finally {
    _setBtnBusy(btn, false);
  }
}

function _galleryCardHtml(item) {
  const title = escapeHtml(item.title || "Map Snapshot");
  const when = escapeHtml(item.dateStr || (item.createdAt || "").slice(0, 10));
  // Grid always uses the thumb endpoint. ?v=1 versions the URL once a
  // real thumb exists, so an immutable-cached legacy fallback (the
  // original served at the unversioned URL) is never mistaken for it.
  const thumbSrc = `/api/snapshots/${escapeHtml(item.id)}/thumb${item.hasThumb ? "?v=1" : ""}`;
  const legacy = item.hasThumb ? "" : ` data-legacy-thumb="${escapeHtml(item.id)}"`;
  return `<button type="button" class="gallery-card" data-gallery-id="${escapeHtml(item.id)}" aria-label="View snapshot: ${title}">
    <img class="gallery-thumb" loading="lazy" decoding="async" alt="" src="${thumbSrc}"${legacy} />
    <span class="gallery-card-title">${title}</span>
    <span class="gallery-card-meta muted small">${when}${item.locationLine ? ` • ${escapeHtml(item.locationLine)}` : ""}</span>
  </button>`;
}

/* Legacy backfill: a pre-thumbnail snapshot's grid img is the original
   (thumb endpoint fallback). Once it has loaded for viewing, generate
   the 400px thumb from that already-decoded img and upload it, so the
   next grid view is thumb-sized. Same-origin, so the canvas is clean;
   any failure (taint, encode, upload) leaves the fallback in place
   and is not retried this session. Concurrency-capped. */
function _queueThumbBackfill(item, img) {
  if (item.hasThumb || galleryState.backfillAttempted.has(item.id)) return;
  galleryState.backfillAttempted.add(item.id);
  galleryState.backfillQueue.push({ item, img });
  _pumpThumbBackfill();
}

function _pumpThumbBackfill() {
  while (galleryState.backfillActive < 3 && galleryState.backfillQueue.length) {
    const { item, img } = galleryState.backfillQueue.shift();
    galleryState.backfillActive += 1;
    _backfillThumb(item, img).finally(() => {
      galleryState.backfillActive -= 1;
      _pumpThumbBackfill();
    });
  }
}

async function _backfillThumb(item, img) {
  try {
    if (!img.naturalWidth || !img.naturalHeight) return;
    const thumb = await _makeThumbBlob(img, img.naturalWidth, img.naturalHeight);
    if (!thumb) return;
    const form = new FormData();
    form.append("file", thumb, "thumb.jpg");
    const data = await api(`/api/snapshots/${item.id}/thumb`, { method: "POST", body: form });
    item.hasThumb = true;
    item.thumbSize = data.snapshot?.thumbSize || thumb.size;
    if (img.isConnected) img.src = `/api/snapshots/${item.id}/thumb?v=1`;
  } catch { /* fallback original stays; no retry loop */ }
}

function _wireLegacyThumbBackfill() {
  document.querySelectorAll("#gallery-grid img[data-legacy-thumb]").forEach((img) => {
    const item = galleryState.items.find((i) => i.id === img.dataset.legacyThumb);
    if (!item || item.hasThumb) return;
    if (img.complete && img.naturalWidth) _queueThumbBackfill(item, img);
    else img.addEventListener("load", () => _queueThumbBackfill(item, img), { once: true });
  });
}

async function loadGalleryPage(reset) {
  if (galleryState.loading && !reset) return; // Load-more double-click
  const seq = ++galleryState.loadSeq;
  galleryState.loading = true;
  if (reset) {
    galleryState.items = [];
    galleryState.offset = 0;
  }
  const grid = document.getElementById("gallery-grid");
  const empty = document.getElementById("gallery-empty");
  const moreBtn = document.getElementById("btn-gallery-more");
  _setAriaBusy(grid, true);
  if (reset) {
    // Skeleton grid on the click, not a blank modal.
    _setBtnBusy(moreBtn, false);
    empty.classList.add("hidden");
    grid.classList.remove("hidden");
    grid.innerHTML = _loadingShellHtml("Loading snapshots…", "skeleton-gallery-card", 6);
    document.getElementById("gallery-subtitle").textContent = "Loading snapshots…";
  } else {
    _setBtnBusy(moreBtn, true, "Loading…");
  }
  try {
    const data = await api(`/api/snapshots?limit=${GALLERY_PAGE}&offset=${galleryState.offset}`);
    if (seq !== galleryState.loadSeq) return;
    galleryState.items = galleryState.items.concat(data.items || []);
    galleryState.total = data.total || 0;
    galleryState.totalBytes = data.totalBytes || 0;
    galleryState.offset = galleryState.items.length;
    grid.innerHTML = galleryState.items.map(_galleryCardHtml).join("");
    empty.classList.toggle("hidden", galleryState.total > 0);
    grid.classList.toggle("hidden", galleryState.total === 0);
    moreBtn.classList.toggle("hidden", galleryState.items.length >= galleryState.total);
    document.getElementById("gallery-subtitle").textContent =
      galleryState.total
        ? `${galleryState.total} snapshot${galleryState.total === 1 ? "" : "s"} • ${_fmtBytes(galleryState.totalBytes)} stored in the app`
        : "Snapshots you save from the Snapshot dialog live here";
    _wireLegacyThumbBackfill();
  } catch (err) {
    if (seq !== galleryState.loadSeq) return;
    if (reset) {
      grid.innerHTML = `<div class="empty-state">Couldn't load the gallery: ${escapeHtml(err.message)}</div>`;
      empty.classList.add("hidden");
      document.getElementById("gallery-subtitle").textContent =
        "Snapshots you save from the Snapshot dialog live here";
    } else {
      toast(`Couldn't load more snapshots: ${err.message}`, "err");
    }
  } finally {
    if (seq === galleryState.loadSeq) {
      galleryState.loading = false;
      _setAriaBusy(grid, false);
      if (!reset) _setBtnBusy(moreBtn, false);
    }
  }
}

function openSnapshotGallery() {
  document.getElementById("gallery-viewer").classList.add("hidden");
  document.getElementById("gallery-list-wrap").classList.remove("hidden");
  document.getElementById("gallery-modal").classList.remove("hidden");
  loadGalleryPage(true);
}

function openGalleryItem(id) {
  const item = galleryState.items.find((i) => i.id === id);
  if (!item) return;
  galleryState.current = item;
  const viewer = document.getElementById("gallery-viewer");
  const img = document.getElementById("gallery-viewer-img");
  _setAriaBusy(viewer, true); // cleared on img load/error (wiring below)
  img.src = `/api/snapshots/${item.id}/image`;
  document.getElementById("gallery-viewer-title").textContent = item.title || "Map Snapshot";
  const lines = [item.locationLine, item.statsLine, item.overlaysText, item.dateStr]
    .filter(Boolean).join("  •  ");
  document.getElementById("gallery-viewer-meta").textContent = lines;
  const coordsEl = document.getElementById("gallery-viewer-coords");
  if (Number.isFinite(item.coordLat) && Number.isFinite(item.coordLon)) {
    const gmaps = `https://www.google.com/maps/search/?api=1&query=${item.coordLat.toFixed(5)},${item.coordLon.toFixed(5)}`;
    coordsEl.innerHTML = `Coordinates: ${item.coordLat.toFixed(5)}, ${item.coordLon.toFixed(5)} • <a href="${gmaps}" target="_blank" rel="noopener">Open in Google Maps</a>`;
  } else {
    coordsEl.textContent = "";
  }
  document.getElementById("gallery-list-wrap").classList.add("hidden");
  viewer.classList.remove("hidden");
}

async function downloadGalleryItem() {
  const item = galleryState.current;
  if (!item) return;
  const btn = document.getElementById("btn-gallery-download");
  if (!_setBtnBusy(btn, true, "Downloading…")) return;
  try {
    await authReady;
    const res = await fetch(`/api/snapshots/${item.id}/image`);
    if (!res.ok) throw new Error(`Server returned ${res.status}`);
    const blob = await res.blob();
    const ext = item.format === "jpeg" ? "jpg" : "png";
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${item.fileBase || "findtrails-map"}-snapshot.${ext}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (err) {
    toast(`Download failed: ${err.message}`, "err");
  } finally {
    _setBtnBusy(btn, false);
  }
}

async function copyGalleryItem() {
  const item = galleryState.current;
  if (!item) return;
  const btn = document.getElementById("btn-gallery-copy");
  if (!_setBtnBusy(btn, true, "Copying…")) return;
  try {
    await authReady;
    const res = await fetch(`/api/snapshots/${item.id}/image`);
    if (!res.ok) throw new Error(`Server returned ${res.status}`);
    let blob = await res.blob();
    if (item.format !== "png") {
      const tmpUrl = URL.createObjectURL(blob);
      try {
        const img = await _loadImage(tmpUrl);
        const canvas = document.createElement("canvas");
        canvas.width = img.naturalWidth;
        canvas.height = img.naturalHeight;
        canvas.getContext("2d").drawImage(img, 0, 0);
        blob = await _canvasToBlob(canvas, "image/png");
      } finally {
        URL.revokeObjectURL(tmpUrl);
      }
    }
    await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
    toast("Snapshot copied to clipboard!", "ok");
  } catch (err) {
    toast(`Clipboard copy blocked by browser (${err.message}). Use Download instead.`, "warn");
  } finally {
    _setBtnBusy(btn, false);
  }
}

async function deleteGalleryItem() {
  const item = galleryState.current;
  if (!item) return;
  if (!confirm(`Delete this snapshot from the gallery?\n\n${item.title || "Map Snapshot"}`)) return;
  const btn = document.getElementById("btn-gallery-delete");
  if (!_setBtnBusy(btn, true, "Deleting…")) return;
  try {
    await api(`/api/snapshots/${item.id}`, { method: "DELETE" });
    toast("Snapshot deleted", "ok");
    document.getElementById("gallery-viewer").classList.add("hidden");
    document.getElementById("gallery-list-wrap").classList.remove("hidden");
    galleryState.current = null;
    loadGalleryPage(true);
  } catch (err) {
    toast(`Delete failed: ${err.message}`, "err");
  } finally {
    _setBtnBusy(btn, false);
  }
}

document.getElementById("btn-open-gallery").addEventListener("click", openSnapshotGallery);
document.getElementById("btn-close-gallery").addEventListener("click", () => {
  document.getElementById("gallery-modal").classList.add("hidden");
});
document.getElementById("gallery-modal").addEventListener("click", (e) => {
  if (e.target.id === "gallery-modal") document.getElementById("gallery-modal").classList.add("hidden");
});
document.getElementById("gallery-grid").addEventListener("click", (e) => {
  const card = e.target.closest("[data-gallery-id]");
  if (card) openGalleryItem(card.dataset.galleryId);
});
document.getElementById("btn-gallery-more").addEventListener("click", () => loadGalleryPage(false));
document.getElementById("btn-gallery-back").addEventListener("click", () => {
  document.getElementById("gallery-viewer").classList.add("hidden");
  document.getElementById("gallery-list-wrap").classList.remove("hidden");
});
document.getElementById("btn-gallery-download").addEventListener("click", downloadGalleryItem);
document.getElementById("btn-gallery-copy").addEventListener("click", copyGalleryItem);
document.getElementById("btn-gallery-delete").addEventListener("click", deleteGalleryItem);
document.getElementById("btn-snapshot-gallery-save").addEventListener("click", saveSnapshotToGallery);
document.getElementById("snapshot-include-gps").addEventListener("change", () => {
  scheduleSaveUiState();
  _preencodeSnapshotBlob(); // cached per GPS combo; preview untouched
});
for (const evt of ["load", "error"]) {
  document.getElementById("gallery-viewer-img").addEventListener(evt, () => {
    _setAriaBusy(document.getElementById("gallery-viewer"), false);
  });
}

/* ==================== MAP RIGHT-CLICK CONTEXT MENU & KEYBOARD NAV ==================== */
let ctxMenuTarget = null;

function hideMapContextMenu() {
  const menu = document.getElementById("map-context-menu");
  if (menu) menu.classList.add("hidden");
  ctxMenuTarget = null;
}

function attachMapContextMenu(targetMap, mode) {
  if (!targetMap) return;
  const canvas = targetMap.getCanvas();
  let rightDownPt = null;

  canvas.addEventListener("mousedown", (e) => {
    if (e.button === 2) {
      rightDownPt = { x: e.clientX, y: e.clientY };
    } else {
      hideMapContextMenu();
    }
  });

  canvas.addEventListener("contextmenu", (e) => {
    // If user dragged right mouse button (>= 6px), it was a 3D rotate/tilt gesture — don't open menu
    if (rightDownPt && Math.hypot(e.clientX - rightDownPt.x, e.clientY - rightDownPt.y) >= 6) {
      rightDownPt = null;
      return;
    }
    rightDownPt = null;
    e.preventDefault();

    const rect = canvas.getBoundingClientRect();
    const lngLat = targetMap.unproject([e.clientX - rect.left, e.clientY - rect.top]);
    ctxMenuTarget = { map: targetMap, mode, lngLat };

    const menu = document.getElementById("map-context-menu");
    if (!menu) return;
    menu.classList.remove("hidden");
    const mw = menu.offsetWidth || 190;
    const mh = menu.offsetHeight || 170;
    const left = Math.min(window.innerWidth - mw - 10, Math.max(8, e.clientX));
    const top = Math.min(window.innerHeight - mh - 10, Math.max(8, e.clientY));
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
  });

  targetMap.on("movestart", hideMapContextMenu);
}

document.getElementById("map-context-menu").addEventListener("click", async (e) => {
  const btn = e.target.closest(".ctx-item");
  if (!btn || !ctxMenuTarget) return;
  const { map: m, mode, lngLat } = ctxMenuTarget;
  const act = btn.dataset.act;
  hideMapContextMenu();

  if (act === "zoom-in") {
    m.easeTo({ center: lngLat, zoom: Math.min(18, m.getZoom() + 1.5), duration: motionDuration(320) });
  } else if (act === "zoom-out") {
    m.easeTo({ center: lngLat, zoom: Math.max(1.5, m.getZoom() - 1.5), duration: motionDuration(320) });
  } else if (act === "box-zoom") {
    const bzBtn = document.getElementById(mode === "explore" ? "btn-explore-box-zoom" : "btn-box-zoom");
    if (bzBtn) bzBtn.click();
  } else if (act === "reset-view") {
    if (mode === "explore") {
      if (exploreIsTerrain) {
        exploreIsTerrain = false;
        const tBtn = document.getElementById("btn-explore-terrain");
        if (tBtn) tBtn.classList.remove("active");
        try { m.setTerrain(null); } catch {}
      }
      exploreIsGlobe = true;
      const projBtn = document.getElementById("btn-explore-projection");
      if (projBtn) projBtn.textContent = "3D Globe";
      try { m.setProjection({ type: "globe" }); } catch {}
      closeExploreElevationDrawer();
      if (exploreFocusPopup) {
        try { exploreFocusPopup.remove(); } catch {}
        exploreFocusPopup = null;
      }
      exploreSuppressNextAutoScan = true;
      m.easeTo({ center: [-98.5, 39.5], zoom: 2.6, pitch: 0, bearing: 0, duration: motionDuration(750) });
    } else {
      if (state.isTerrain3D) {
        state.isTerrain3D = false;
        const tBtn = document.getElementById("btn-terrain");
        if (tBtn) tBtn.classList.remove("active");
        try { m.setTerrain(null); } catch {}
        const helpCard = document.getElementById("terrain-help-card");
        if (helpCard) helpCard.classList.add("hidden");
      }
      state.isGlobe = true;
      const projBtn = document.getElementById("btn-projection");
      if (projBtn) projBtn.textContent = "3D Globe";
      try { m.setProjection({ type: "globe" }); } catch {}
      m.easeTo({ center: [-98.5, 39.5], zoom: 2.4, pitch: 0, bearing: 0, duration: motionDuration(750) });
    }
  } else if (act === "explore-here") {
    if (mode === "explore") {
      m.easeTo({ center: lngLat, zoom: Math.max(12.2, m.getZoom()), duration: motionDuration(400) });
      exploreLastAutoBbox = "";
      setTimeout(() => runExploreScan(false), 450);
    } else {
      window.jumpToExploreAt(lngLat.lat, lngLat.lng, Math.max(12.2, m.getZoom()));
    }
  } else if (act === "copy-coords") {
    const coords = `${lngLat.lat.toFixed(5)}, ${lngLat.lng.toFixed(5)}`;
    try {
      await navigator.clipboard.writeText(coords);
      toast(`Copied coordinates: ${coords}`, "ok");
    } catch {
      toast(`Coordinates: ${coords}`, "ok");
    }
  } else if (act === "drive-here") {
    window.open(drivingDirectionsUrl(lngLat.lat, lngLat.lng), "_blank", "noopener");
  }
});

document.addEventListener("click", (e) => {
  if (!e.target.closest("#map-context-menu")) hideMapContextMenu();
});

// Keyboard navigation (+/- to zoom, arrow keys to pan) on My Trails & Explore maps
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    hideMapContextMenu();
    return;
  }
  const tag = (document.activeElement?.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || document.activeElement?.isContentEditable) {
    return;
  }
  if (document.querySelector(".modal-backdrop:not(.hidden)")) return;

  const isExploreActive = document.getElementById("tab-explore")?.classList.contains("active");
  const isMapActive = document.getElementById("tab-map")?.classList.contains("active");
  const activeMap = isExploreActive ? exploreMap : isMapActive ? state.map : null;
  if (!activeMap) return;

  if (e.key === "+" || e.key === "=") {
    e.preventDefault();
    activeMap.zoomIn({ duration: motionDuration(220) });
  } else if (e.key === "-" || e.key === "_") {
    e.preventDefault();
    activeMap.zoomOut({ duration: motionDuration(220) });
  } else if (e.key === "ArrowUp") {
    e.preventDefault();
    activeMap.panBy([0, -140], { duration: motionDuration(180) });
  } else if (e.key === "ArrowDown") {
    e.preventDefault();
    activeMap.panBy([0, 140], { duration: motionDuration(180) });
  } else if (e.key === "ArrowLeft") {
    e.preventDefault();
    activeMap.panBy([-140, 0], { duration: motionDuration(180) });
  } else if (e.key === "ArrowRight") {
    e.preventDefault();
    activeMap.panBy([140, 0], { duration: motionDuration(180) });
  }
});

/* ==================== AUTO-UPDATE CHECKER ==================== */
let latestUpdateInfo = null;

async function checkAppUpdate(force = false, showFeedback = false) {
  try {
    const info = await api(`/api/update/check?force=${force ? "true" : "false"}`);
    latestUpdateInfo = info;
    const verEl = document.getElementById("app-version-label");
    if (verEl && info.current_version) verEl.textContent = `v${info.current_version}`;
    const cornerVer = document.getElementById("version-corner-badge");
    if (cornerVer && info.current_version) cornerVer.textContent = `FindTrails v${info.current_version}`;

    const pill = document.getElementById("btn-open-update");
    if (info.update_available) {
      if (pill) {
        pill.textContent = `⬆ Update v${info.latest_version}`;
        pill.classList.remove("hidden");
      }
      if (showFeedback) {
        openUpdateModal();
      }
    } else {
      if (pill) pill.classList.add("hidden");
      if (showFeedback) {
        if (info.error) {
          toast(`Could not check updates: ${info.error}`, "warn");
        } else {
          toast(`FindTrails v${info.current_version} is up to date!`, "ok");
        }
      }
    }
  } catch (err) {
    if (showFeedback) toast(`Update check failed: ${err.message}`, "warn");
  }
}

function openUpdateModal() {
  if (!latestUpdateInfo) return;
  const info = latestUpdateInfo;
  document.getElementById("update-modal-title").textContent =
    `⬆ FindTrails v${info.latest_version} Available`;
  const sizeTxt = info.asset_size_mb ? ` • ${info.asset_size_mb} MB` : "";
  const modeTxt = info.is_frozen && info.asset_name
    ? `Downloads & launches ${info.asset_name}${sizeTxt}`
    : "Runs safe git pull or opens GitHub Releases";
  document.getElementById("update-modal-subtitle").textContent =
    `Installed: v${info.current_version} → Latest: v${info.latest_version} (${modeTxt})`;
  document.getElementById("update-modal-notes").textContent =
    info.release_notes || "Includes new features, performance improvements, and bug fixes.";
  document.getElementById("update-modal-status").textContent = "";
  const ghLink = document.getElementById("btn-update-github");
  if (ghLink && info.release_url) ghLink.href = safeUrl(info.release_url);
  const applyBtn = document.getElementById("btn-apply-update");
  applyBtn.disabled = false;
  applyBtn.textContent = info.is_frozen && info.asset_name ? "⬆ Download & Install" : "⬆ Upgrade Now";
  document.getElementById("update-modal").classList.remove("hidden");
}

document.getElementById("btn-open-update").addEventListener("click", openUpdateModal);
document.getElementById("btn-close-update").addEventListener("click", () => {
  document.getElementById("update-modal").classList.add("hidden");
});
document.getElementById("update-modal").addEventListener("click", (e) => {
  if (e.target.id === "update-modal") document.getElementById("update-modal").classList.add("hidden");
});
document.getElementById("btn-check-update").addEventListener("click", async () => {
  const btn = document.getElementById("btn-check-update");
  btn.disabled = true;
  try {
    await checkAppUpdate(true, true);
  } finally {
    btn.disabled = false;
  }
});
document.getElementById("btn-apply-update").addEventListener("click", async () => {
  const btn = document.getElementById("btn-apply-update");
  const statusEl = document.getElementById("update-modal-status");
  btn.disabled = true;
  btn.textContent = "⏳ Upgrading...";
  statusEl.textContent = "Downloading latest release from GitHub...";
  try {
    const res = await api("/api/update/apply", { method: "POST" });
    statusEl.textContent = res.message || "Update finished.";
    if (res.shutting_down) {
      userInitiatedShutdown = true;
      toast(res.message, "ok");
      setTimeout(() => setServerStatus(false, true), 1200);
    } else if (res.status === "pulled" || res.status === "downloaded") {
      toast(res.message, "ok");
    } else if (res.status === "manual" && res.release_url) {
      window.open(safeUrl(res.release_url), "_blank", "noopener");
    } else if (res.status === "error") {
      toast(res.message, "warn");
    }
  } catch (err) {
    statusEl.textContent = `Upgrade failed: ${err.message}`;
    toast(`Upgrade failed: ${err.message}`, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "⬆ Upgrade Now";
  }
});

/* ==================== BOOT ==================== */
document.getElementById("btn-open-support").addEventListener("click", () => {
  document.getElementById("support-modal").classList.remove("hidden");
});
document.getElementById("btn-close-support").addEventListener("click", () => {
  document.getElementById("support-modal").classList.add("hidden");
});
document.getElementById("support-modal").addEventListener("click", (e) => {
  if (e.target.id === "support-modal") document.getElementById("support-modal").classList.add("hidden");
});

document.getElementById("btn-close-disclaimer").addEventListener("click", () => {
  document.getElementById("disclaimer-bar").classList.add("hidden");
  if (state.map) setTimeout(() => state.map.resize(), 40);
});

/* ==================== SESSION PERSISTENCE ==================== */
let restoredExploreView = null;
let _uiStateRestoring = false;
let _uiStateSaveTimer = null;

function _serializeChipState(fs) {
  return {
    include: [...(fs?.include || [])],
    exclude: [...(fs?.exclude || [])],
    mode: fs?.mode || "all",
    diffTiers: [...(fs?.diffTiers || [])],
    diffUnknown: fs?.diffUnknown !== false,
  };
}

function _restoreChipState(fs, saved) {
  if (!fs || !saved || typeof saved !== "object") return;
  fs.include.clear();
  fs.exclude.clear();
  for (const c of saved.include || []) fs.include.add(c);
  for (const c of saved.exclude || []) fs.exclude.add(c);
  fs.mode = typeof saved.mode === "string" ? saved.mode : "all";
  if (!fs.diffTiers) fs.diffTiers = new Set();
  fs.diffTiers.clear();
  for (const t of saved.diffTiers || []) {
    if (DIFFICULTY_TIERS.includes(t)) fs.diffTiers.add(t);
  }
  fs.diffUnknown = saved.diffUnknown !== false;
  // Legacy Trail Search easy/hard mode chips became difficulty tiers.
  if (fs.mode === "easy" || fs.mode === "hard") {
    for (const t of fs.mode === "easy" ? ["green", "blue"] : ["black", "double"]) fs.diffTiers.add(t);
    fs.diffUnknown = false;
    fs.mode = "all";
  }
  if (typeof fs._syncVisuals === "function") fs._syncVisuals();
  if (typeof fs._syncDiffVisuals === "function") fs._syncDiffVisuals();
}

function collectUiState() {
  const activeTab = document.querySelector(".tab-btn.active")?.dataset?.tab || "map";
  const exploreBasemap =
    document.querySelector("#explore-basemap-switcher .map-btn.active")?.dataset?.layer ||
    restoredExploreView?.basemap ||
    "topo";

  let exploreView = restoredExploreView ? { ...restoredExploreView } : null;
  if (exploreMap) {
    try {
      const c = exploreMap.getCenter();
      exploreView = {
        center: [Number(c.lng.toFixed(6)), Number(c.lat.toFixed(6))],
        zoom: Number(exploreMap.getZoom().toFixed(2)),
        pitch: Number(exploreMap.getPitch().toFixed(1)),
        bearing: Number(exploreMap.getBearing().toFixed(1)),
        isGlobe: !!exploreIsGlobe,
        basemap: exploreBasemap,
      };
    } catch {}
  }

  let mapView = null;
  if (state.map && state.mapLoaded) {
    try {
      const c = state.map.getCenter();
      mapView = {
        center: [Number(c.lng.toFixed(6)), Number(c.lat.toFixed(6))],
        zoom: Number(state.map.getZoom().toFixed(2)),
      };
    } catch {}
  }

  return {
    v: 1,
    activeTab,
    explore: {
      view: exploreView,
      filters: _serializeChipState(exploreFilterState),
      hideSaved: !!document.getElementById("explore-hide-saved")?.checked,
      listFilter: document.getElementById("explore-list-filter")?.value || "",
    },
    discover: {
      source: document.getElementById("discover-source")?.value || "all",
      query: document.getElementById("discover-query")?.value || "",
      maxResults: Number(document.getElementById("discover-max")?.value || 250),
      resultsFilter: document.getElementById("results-filter")?.value || "",
      groupBy: document.getElementById("results-group-by")?.value || "location",
      hideDownloaded: !!document.getElementById("filter-hide-downloaded")?.checked,
      filters: _serializeChipState(discoverFilterState),
      sortCol: state.sortCol || "name",
      sortAsc: state.sortAsc !== false,
      expandedGroups: [...(state.expandedGroups || [])],
      results: Array.isArray(state.prefetchResults) ? state.prefetchResults.slice(0, 1000) : [],
      webResults: state.webResults || null,
      webLinksOpen: !!state.webLinksOpen,
    },
    ideas: {
      query: document.getElementById("ideas-query")?.value || "",
      recency: document.getElementById("ideas-recency")?.value || "",
    },
    map: {
      view: mapView,
    },
    library: {
      filters: _serializeChipState(libFilterState),
    },
    snapshot: {
      includeGps: document.getElementById("snapshot-include-gps")?.checked !== false,
    },
  };
}

let _uiStateSaveChain = Promise.resolve();
function saveUiStateNow(useBeacon = false) {
  _uiStateSaveChain = _uiStateSaveChain.then(() => _saveUiStateNowImpl(useBeacon));
  return _uiStateSaveChain;
}
async function _saveUiStateNowImpl(useBeacon = false) {
  if (_uiStateRestoring) return;
  if (_uiStateSaveTimer) {
    clearTimeout(_uiStateSaveTimer);
    _uiStateSaveTimer = null;
  }
  const payload = collectUiState();
  const body = JSON.stringify(payload);
  if (useBeacon && navigator.sendBeacon) {
    try {
      navigator.sendBeacon("/api/ui-state", new Blob([body], { type: "application/json" }));
      return;
    } catch {}
  }
  try {
    await authReady;
    await fetch("/api/ui-state", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
      keepalive: true,
    });
  } catch {}
}

function scheduleSaveUiState() {
  if (_uiStateRestoring) return;
  if (_uiStateSaveTimer) clearTimeout(_uiStateSaveTimer);
  _uiStateSaveTimer = setTimeout(() => {
    _uiStateSaveTimer = null;
    saveUiStateNow(false);
  }, 900);
}

function applyRestoredUiState(saved) {
  if (!saved || typeof saved !== "object" || !Object.keys(saved).length) return;
  _uiStateRestoring = true;
  try {
    // 1. Explore filters & saved view (applied when Explore map initializes)
    if (saved.explore) {
      if (saved.explore.view) restoredExploreView = saved.explore.view;
      _restoreChipState(exploreFilterState, saved.explore.filters);
      const hideEl = document.getElementById("explore-hide-saved");
      if (hideEl && typeof saved.explore.hideSaved === "boolean") hideEl.checked = saved.explore.hideSaved;
      const listFilterEl = document.getElementById("explore-list-filter");
      if (listFilterEl && typeof saved.explore.listFilter === "string") listFilterEl.value = saved.explore.listFilter;
    }

    // 2. Trail Search (Discover) form, filters & results
    if (saved.discover) {
      const d = saved.discover;
      const srcEl = document.getElementById("discover-source");
      if (srcEl && d.source && [...srcEl.options].some((o) => o.value === d.source)) {
        srcEl.value = d.source;
      }
      const qEl = document.getElementById("discover-query");
      if (qEl && typeof d.query === "string") qEl.value = d.query;
      const maxEl = document.getElementById("discover-max");
      if (maxEl && Number.isFinite(Number(d.maxResults))) maxEl.value = String(d.maxResults);
      const rfEl = document.getElementById("results-filter");
      if (rfEl && typeof d.resultsFilter === "string") rfEl.value = d.resultsFilter;
      const gbEl = document.getElementById("results-group-by");
      if (gbEl && d.groupBy) gbEl.value = d.groupBy;
      const hdEl = document.getElementById("filter-hide-downloaded");
      if (hdEl && typeof d.hideDownloaded === "boolean") hdEl.checked = d.hideDownloaded;

      _restoreChipState(discoverFilterState, d.filters);
      if (d.sortCol) state.sortCol = d.sortCol;
      if (typeof d.sortAsc === "boolean") state.sortAsc = d.sortAsc;
      if (Array.isArray(d.expandedGroups)) {
        state.expandedGroups = new Set(d.expandedGroups);
      }
      if (d.webResults && !(Array.isArray(d.results) && d.results.length)) {
        state.webResults = d.webResults;
        state.webLinksOpen = !!d.webLinksOpen;
        renderWebLinksPanel();
      }
      if (Array.isArray(d.results) && d.results.length) {
        state.prefetchResults = d.results;
        state.webResults = d.webResults || null;
        state.webLinksOpen = !!d.webLinksOpen;
        renderPrefetchResults();
      }
    }

    // 3. Trail Ideas inputs
    if (saved.ideas) {
      const iq = document.getElementById("ideas-query");
      if (iq && typeof saved.ideas.query === "string") iq.value = saved.ideas.query;
      const ir = document.getElementById("ideas-recency");
      if (ir && saved.ideas.recency && [...ir.options].some((o) => o.value === saved.ideas.recency)) {
        ir.value = saved.ideas.recency;
      }
    }

    // 3b. My Trails chip filters (activity/mode/difficulty; absent in
    // older saved state -> defaults, Unknown difficulty on)
    if (saved.library?.filters) {
      _restoreChipState(libFilterState, saved.library.filters);
      renderTrailList();
      _applyLibraryGeometry(getFilteredLibraryTrails());
    }

    // 3c. Snapshot GPS-metadata opt-out (default on)
    if (saved.snapshot && typeof saved.snapshot.includeGps === "boolean") {
      const gpsEl = document.getElementById("snapshot-include-gps");
      if (gpsEl) gpsEl.checked = saved.snapshot.includeGps;
    }

    // 4. My Trails map view (if saved)
    if (saved.map?.view?.center && state.map) {
      const mv = saved.map.view;
      const applyMapView = () => {
        try {
          state.map.jumpTo({
            center: [Number(mv.center[0]), Number(mv.center[1])],
            zoom: Number(mv.zoom || 6),
          });
        } catch {}
      };
      if (state.mapLoaded) applyMapView();
      else state.map.once("load", applyMapView);
    }

    // 5. Re-open last active tab (must run after restoredExploreView is set!)
    if (saved.activeTab && saved.activeTab !== "map") {
      const tabBtn = document.querySelector(`.tab-btn[data-tab="${saved.activeTab}"]`);
      if (tabBtn) tabBtn.click();
    }
  } finally {
    _uiStateRestoring = false;
  }
}

let _uiStateFlushedOnUnload = false;
function _flushUiStateOnUnload() {
  if (_uiStateFlushedOnUnload) return;
  _uiStateFlushedOnUnload = true;
  saveUiStateNow(true);
}
window.addEventListener("pagehide", _flushUiStateOnUnload);
window.addEventListener("beforeunload", _flushUiStateOnUnload);
window.addEventListener("pageshow", (e) => {
  // bfcache restore: the pagehide flush already ran, but this is a live
  // page again — allow the next real unload to flush too.
  if (e.persisted) _uiStateFlushedOnUnload = false;
});

/* ==================== MY TRIPS ====================
   Trip-centric flow (Craig's method): create a trip here, add details,
   then add trails from the My Trails library via the picker. A trip is
   an ordered playlist of library trails — membership only, library
   trails are never copied or deleted by trip actions. */
const tripsState = {
  trips: [],
  loaded: false, // first /api/trips response landed
  loading: false,
  loadError: null,
  openSeq: 0,
  current: null, // full trip detail incl. trails[]
  showArchived: false,
  editingTripId: null, // null = create
  pickerSelected: new Set(),
  map: null,
  mapLoaded: false,
  selectedTrailId: null,
  memberships: {}, // trail_id -> [trip names], for the My Trails badge
};
const TRIP_DAY_COLORS = ["#ff6b2b", "#38bdf8", "#4ade80", "#f472b6", "#facc15", "#a78bfa", "#2dd4bf", "#fb923c"];

function _tripDateLabel(trip) {
  if (!trip.start_date && !trip.end_date) return "No dates set";
  const fmt = (iso) => {
    const d = new Date(`${iso}T12:00:00`);
    return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  };
  if (trip.start_date && trip.end_date && trip.start_date !== trip.end_date) {
    return `${fmt(trip.start_date)} – ${fmt(trip.end_date)}`;
  }
  return fmt(trip.start_date || trip.end_date);
}

function _tripDayKey(member) {
  return member.day_date || member.day_label || "";
}

function _tripDayLabel(trip, member) {
  if (member.day_date) {
    const d = new Date(`${member.day_date}T12:00:00`);
    const pretty = Number.isNaN(d.getTime())
      ? member.day_date
      : d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
    if (trip.start_date) {
      const dayNum = Math.round((d - new Date(`${trip.start_date}T12:00:00`)) / 86400000) + 1;
      if (dayNum >= 1) return `Day ${dayNum} · ${pretty}`;
    }
    return pretty;
  }
  return member.day_label || "Unscheduled";
}

async function loadTrips() {
  tripsState.loading = true;
  // First load: skeleton shell immediately, never "No trips yet"
  // while the request is in flight. Later loads keep the current
  // list on screen (aria-busy only) instead of blanking it.
  renderTripsList();
  try {
    const data = await api(`/api/trips?include_archived=${tripsState.showArchived ? "true" : "false"}`);
    tripsState.trips = data.trips || [];
    tripsState.loadError = null;
    tripsState.loaded = true;
  } catch (err) {
    toast(`Could not load trips: ${err.message}`, "err");
    tripsState.loadError = err.message;
    if (!tripsState.loaded) tripsState.trips = [];
  } finally {
    tripsState.loading = false;
    renderTripsList();
  }
}

async function loadTripMemberships() {
  try {
    const data = await api("/api/trips/memberships");
    tripsState.memberships = data.memberships || {};
    renderTrailList();
  } catch { /* badge is decorative; never block the library */ }
}

function renderTripsList() {
  const el = document.getElementById("trips-list");
  if (!el) return;
  _setAriaBusy(el, tripsState.loading);
  if (!tripsState.loaded && tripsState.loading) {
    el.innerHTML = _loadingShellHtml("Loading your trips…", "skeleton-card", 3);
    return;
  }
  if (!tripsState.loaded && tripsState.loadError) {
    el.innerHTML = `<div class="empty-state trips-empty">
      Couldn't load your trips: ${escapeHtml(tripsState.loadError)}
      <br/><button class="btn btn-sm" type="button" data-trip-action="retry-trips" style="margin-top:8px;">Retry</button>
    </div>`;
    return;
  }
  if (!tripsState.trips.length) {
    el.innerHTML = `<div class="empty-state trips-empty">
      <strong>No trips yet.</strong><br/>
      Create a trip, add dates if you have them, then pick trails from your
      My Trails library. Send the whole trip to your device in one go when you're ready.
      <br/><button class="btn btn-primary" type="button" data-trip-action="create" style="margin-top:10px;">＋ Create New Trip</button>
    </div>`;
    return;
  }
  el.innerHTML = tripsState.trips.map((trip) => `
    <article class="card trip-card ${trip.archived ? "archived" : ""}" data-trip-id="${Number(trip.id)}" tabindex="0" role="button" aria-label="Open trip ${escapeHtml(trip.name)}">
      <div class="trip-card-title">🧳 ${escapeHtml(trip.name)}${trip.archived ? ' <span class="mini-tag">Archived</span>' : ""}</div>
      <div class="muted small">📅 ${escapeHtml(_tripDateLabel(trip))}</div>
      <div class="trip-card-stats">
        <span>${trip.trail_count} trail${trip.trail_count === 1 ? "" : "s"}</span>
        <span>${fmtDist(trip.total_distance_km)}</span>
        <span class="muted">↗ ${fmtElev(trip.total_elevation_gain_m)}</span>
        ${trip.total_est_minutes ? `<span title="Estimated total moving time at your pace settings">⏱ ~${escapeHtml(fmtRawDuration(trip.total_est_minutes))}</span>` : ""}
      </div>
      ${trip.notes ? `<p class="trip-card-notes">${escapeHtml(trip.notes)}</p>` : ""}
    </article>`).join("");
}

async function openTrip(tripId, { preserveSelection = false, fitMap = true } = {}) {
  const seq = ++tripsState.openSeq;
  // Immediate shell when opening a different trip: detail view with
  // the known name + skeleton rows on the click. Refetches of the
  // already-open trip (member edits) keep the current detail/focus.
  const showShell = tripsState.current?.id !== tripId;
  if (showShell) {
    const known = tripsState.trips.find((t) => t.id === tripId);
    document.getElementById("trip-detail-name").textContent =
      known ? `🧳 ${known.name}` : "🧳 Loading trip…";
    document.getElementById("trip-detail-meta").textContent = "Loading trip…";
    document.getElementById("trip-detail-notes").classList.add("hidden");
    document.getElementById("trip-trails-list").innerHTML =
      _loadingShellHtml("Loading trip trails…", "skeleton-row", 3);
    document.getElementById("btn-trip-send").disabled = true;
    document.getElementById("btn-trip-export").disabled = true;
    document.getElementById("btn-trip-share").disabled = true;
    tripsState.map?.getSource("trip-lines")
      ?.setData({ type: "FeatureCollection", features: [] });
    _setAriaBusy(document.getElementById("trip-detail-view"), true);
    document.getElementById("trips-list-view").classList.add("hidden");
    document.getElementById("trip-detail-view").classList.remove("hidden");
  }
  try {
    const data = await api(`/api/trips/${tripId}`);
    if (seq !== tripsState.openSeq) return;
    tripsState.current = data.trip;
    if (!preserveSelection) tripsState.selectedTrailId = null;
    document.getElementById("trips-list-view").classList.add("hidden");
    document.getElementById("trip-detail-view").classList.remove("hidden");
    _setAriaBusy(document.getElementById("trip-detail-view"), false);
    renderTripDetail(fitMap);
  } catch (err) {
    if (seq !== tripsState.openSeq) return;
    _setAriaBusy(document.getElementById("trip-detail-view"), false);
    if (showShell) {
      document.getElementById("trip-detail-view").classList.add("hidden");
      document.getElementById("trips-list-view").classList.remove("hidden");
    }
    toast(`Could not open trip: ${err.message}`, "err");
  }
}

function closeTripDetail() {
  tripsState.current = null;
  document.getElementById("trip-detail-view").classList.add("hidden");
  document.getElementById("trips-list-view").classList.remove("hidden");
  loadTrips();
}

function _tripDayGroups(trip) {
  // Preserve trip order; group consecutive trails sharing a day key, but
  // merge non-consecutive same-day trails into their first group so day
  // totals are whole. Group order = first appearance.
  const groups = [];
  const byKey = new Map();
  for (const member of trip.trails || []) {
    const key = _tripDayKey(member);
    if (!byKey.has(key)) {
      const group = { key, label: _tripDayLabel(trip, member), members: [] };
      byKey.set(key, group);
      groups.push(group);
    }
    byKey.get(key).members.push(member);
  }
  return groups;
}

function renderTripDetail(fitMap = true) {
  const trip = tripsState.current;
  if (!trip) return;
  document.getElementById("trip-detail-name").textContent = `🧳 ${trip.name}`;
  const meta = [
    `📅 ${_tripDateLabel(trip)}`,
    `${trip.trail_count} trail${trip.trail_count === 1 ? "" : "s"}`,
    fmtDist(trip.total_distance_km),
    `↗ ${fmtElev(trip.total_elevation_gain_m)}`,
    trip.total_est_minutes ? `⏱ ~${fmtRawDuration(trip.total_est_minutes)} moving` : "",
    trip.archived ? "Archived" : "",
  ].filter(Boolean).join("  •  ");
  document.getElementById("trip-detail-meta").textContent = meta;
  const notesEl = document.getElementById("trip-detail-notes");
  notesEl.textContent = trip.notes || "";
  notesEl.classList.toggle("hidden", !trip.notes);
  document.getElementById("btn-trip-archive").textContent = trip.archived ? "Unarchive" : "Archive";
  const hasTrails = (trip.trails || []).length > 0;
  document.getElementById("btn-trip-send").disabled = !hasTrails;
  document.getElementById("btn-trip-export").disabled = !hasTrails;
  document.getElementById("btn-trip-share").disabled = !hasTrails;

  const listEl = document.getElementById("trip-trails-list");
  if (!hasTrails) {
    listEl.innerHTML = `<div class="empty-state">No trails in this trip yet.
      <button class="btn btn-primary btn-sm" type="button" data-trip-action="add-trails" style="margin-left:8px;">＋ Add trails from My Trails</button></div>`;
  } else {
    const groups = _tripDayGroups(trip);
    const showGroups = groups.length > 1 || groups[0].key !== "";
    listEl.innerHTML = groups.map((group, gi) => {
      const dist = group.members.reduce((s, m) => s + Number(m.distance_km || 0), 0);
      const gain = group.members.reduce((s, m) => s + Number(m.elevation_gain_m || 0), 0);
      const dayEst = group.members.reduce((s, m) => s + Number(m.est_minutes || 0), 0);
      const color = TRIP_DAY_COLORS[gi % TRIP_DAY_COLORS.length];
      const header = showGroups
        ? `<div class="trip-day-header"><span class="trip-day-dot" style="background:${color};"></span>
             <strong>${escapeHtml(group.label)}</strong>
             <span class="muted small">${group.members.length} trail${group.members.length === 1 ? "" : "s"} • ${fmtDist(dist)} • ↗ ${fmtElev(gain)}${dayEst ? ` • ⏱ ~${escapeHtml(fmtRawDuration(dayEst))} moving` : ""}</span></div>`
        : "";
      return header + group.members.map((m) => _tripTrailRowHtml(trip, m, color)).join("");
    }).join("");
  }
  renderTripMap(fitMap);
}

function _tripTrailRowHtml(trip, m, color) {
  const loc = [m.state, m.country].filter(Boolean).join(", ");
  const dayControl = trip.start_date || trip.end_date
    ? `<input type="date" class="trip-member-day" data-trip-member-day="${Number(m.id)}"
         value="${escapeHtml(m.day_date || "")}"
         ${trip.start_date ? `min="${escapeHtml(trip.start_date)}"` : ""}
         ${trip.end_date ? `max="${escapeHtml(trip.end_date)}"` : ""}
         aria-label="Date for ${escapeHtml(m.name)}" title="Which day of the trip" />`
    : `<input type="text" class="trip-member-day" data-trip-member-daylabel="${Number(m.id)}"
         value="${escapeHtml(m.day_label || "")}" maxlength="40" placeholder="Day 1"
         aria-label="Day label for ${escapeHtml(m.name)}" title="Day label (e.g. Day 1)" />`;
  return `
  <div class="trip-trail-row ${tripsState.selectedTrailId === m.id ? "selected" : ""}" draggable="true"
       data-trip-trail-id="${Number(m.id)}" style="border-left-color:${color};">
    <span class="trip-drag-handle" title="Drag to reorder" aria-hidden="true">⠿</span>
    <div class="trip-trail-main">
      <button type="button" class="trip-trail-name" data-trip-action="focus-trail" data-id="${Number(m.id)}"
              title="Show on map">${escapeHtml(m.name)}</button>
      ${difficultyBadgeHtml(m.difficulty)}
      <div class="muted small">${escapeHtml(loc)}${loc ? " • " : ""}${fmtDist(m.distance_km)} • ↗ ${fmtElev(m.elevation_gain_m)}${m.est_minutes ? ` • <span title="${escapeHtml(_estBasisTitle({ est_flat_mph: m.est_flat_mph, est_climb_ft_per_hr: m.est_climb_ft_per_hr, est_basis: m.est_basis }))}">⏱ ${escapeHtml(fmtDuration(m.est_minutes, m.est_activity))}</span>` : ""} • ${escapeHtml(m.route_type || "")}</div>
      <input type="text" class="trip-member-note" data-trip-member-note="${Number(m.id)}"
             value="${escapeHtml(m.trip_note || "")}" maxlength="500"
             placeholder="Note (Saturday, early start, no water…)"
             aria-label="Note for ${escapeHtml(m.name)}" />
    </div>
    <div class="trip-trail-controls">
      ${dayControl}
      <button class="btn btn-sm btn-ghost" type="button" data-trip-action="move-up" data-id="${Number(m.id)}" aria-label="Move ${escapeHtml(m.name)} up" title="Move up">↑</button>
      <button class="btn btn-sm btn-ghost" type="button" data-trip-action="move-down" data-id="${Number(m.id)}" aria-label="Move ${escapeHtml(m.name)} down" title="Move down">↓</button>
      <button class="btn btn-sm btn-ghost" type="button" data-trip-action="open-elevation" data-id="${Number(m.id)}" title="Open in My Trails with elevation profile">⛰</button>
      <button class="btn btn-sm btn-ghost btn-danger-ghost" type="button" data-trip-action="remove-trail" data-id="${Number(m.id)}" aria-label="Remove ${escapeHtml(m.name)} from trip" title="Remove from trip (stays in My Trails)">✕</button>
    </div>
  </div>`;
}

/* ---- Trip map: own lightweight MapLibre instance, topo basemap ---- */
function _ensureTripMap() {
  if (tripsState.map || !MAPLIBRE_AVAILABLE) {
    if (!MAPLIBRE_AVAILABLE) showMapUnavailable("trip-map");
    return;
  }
  tripsState.map = new maplibregl.Map({
    container: "trip-map",
    style: {
      version: 8,
      glyphs: "/static/vendor/fonts/{fontstack}/{range}.pbf",
      sources: {
        topo: {
          type: "raster",
          tiles: ["/api/tiles/opentopo/{z}/{x}/{y}.png"],
          tileSize: 256,
          maxzoom: 17,
          attribution: "© OpenTopoMap (CC-BY-SA) • © OpenStreetMap contributors",
        },
      },
      layers: [{ id: "topo", type: "raster", source: "topo" }],
    },
    center: [-98.5, 39.5],
    zoom: 3,
  });
  tripsState.map.addControl(new maplibregl.NavigationControl({ showCompass: true }), "top-right");
  tripsState.map.on("load", () => {
    tripsState.mapLoaded = true;
    tripsState.map.addSource("trip-lines", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    tripsState.map.addLayer({
      id: "trip-lines-casing", type: "line", source: "trip-lines",
      paint: { "line-color": "#0f1419", "line-width": 5, "line-opacity": 0.65 },
    });
    tripsState.map.addLayer({
      id: "trip-lines-layer", type: "line", source: "trip-lines",
      paint: {
        "line-color": ["get", "color"],
        "line-width": ["case", ["==", ["get", "id"], tripsState.selectedTrailId ?? -1], 4.5, 2.8],
        "line-opacity": 0.95,
      },
    });
    renderTripMap();
  });
}

function renderTripMap(fit = true) {
  const trip = tripsState.current;
  const mapEl = document.getElementById("trip-map");
  if (!trip || !mapEl) return;
  mapEl.classList.toggle("hidden", !(trip.trails || []).length);
  if (!(trip.trails || []).length) return;
  _ensureTripMap();
  if (!tripsState.map || !tripsState.mapLoaded) return;
  tripsState.map.resize();
  const groups = _tripDayGroups(trip);
  const colorByTrail = new Map();
  groups.forEach((g, gi) => g.members.forEach((m) => colorByTrail.set(m.id, TRIP_DAY_COLORS[gi % TRIP_DAY_COLORS.length])));
  const features = (trip.trails || [])
    .filter((m) => m.geojson)
    .map((m) => ({
      type: "Feature",
      geometry: m.geojson,
      properties: { id: m.id, name: m.name, color: colorByTrail.get(m.id) || TRIP_DAY_COLORS[0] },
    }));
  tripsState.map.getSource("trip-lines")?.setData({ type: "FeatureCollection", features });
  tripsState.map.setPaintProperty("trip-lines-layer", "line-width",
    ["case", ["==", ["get", "id"], tripsState.selectedTrailId ?? -1], 4.5, 2.8]);
  if (fit) {
    const bounds = new maplibregl.LngLatBounds();
    for (const m of trip.trails) {
      if (m.min_lat == null || m.max_lat == null || m.min_lon == null || m.max_lon == null) continue;
      if (m.min_lon <= m.max_lon) {
        bounds.extend([m.min_lon, m.min_lat]);
        bounds.extend([m.max_lon, m.max_lat]);
      } else {
        // Antimeridian-crossing trail: unwrap east side past +180 so fitBounds doesn't invert.
        bounds.extend([m.min_lon, m.min_lat]);
        bounds.extend([m.max_lon + 360, m.max_lat]);
      }
    }
    if (!bounds.isEmpty()) {
      tripsState.map.fitBounds(bounds, { padding: 36, maxZoom: 14, duration: motionDuration(450) });
    }
  }
}

function _focusTripTrail(trailId) {
  const trip = tripsState.current;
  const member = (trip?.trails || []).find((m) => m.id === trailId);
  if (!member) return;
  tripsState.selectedTrailId = trailId;
  renderTripDetail(false);
  if (tripsState.map && tripsState.mapLoaded && member.min_lat != null && member.min_lon != null) {
    const maxLon = member.min_lon <= member.max_lon ? member.max_lon : member.max_lon + 360;
    tripsState.map.fitBounds(
      [[member.min_lon, member.min_lat], [maxLon, member.max_lat]],
      { padding: 48, maxZoom: 15, duration: motionDuration(450) }
    );
  }
}

/* ---- Create / edit details ---- */
function openTripForm(trip = null) {
  tripsState.editingTripId = trip ? trip.id : null;
  document.getElementById("trip-edit-title").textContent = trip ? "Edit Trip Details" : "Create New Trip";
  document.getElementById("btn-trip-form-save").textContent = trip ? "Save details" : "Create trip";
  document.getElementById("trip-form-name").value = trip?.name || "";
  document.getElementById("trip-form-start").value = trip?.start_date || "";
  document.getElementById("trip-form-end").value = trip?.end_date || "";
  document.getElementById("trip-form-notes").value = trip?.notes || "";
  document.getElementById("trip-edit-modal").classList.remove("hidden");
}

async function saveTripForm() {
  const payload = {
    name: document.getElementById("trip-form-name").value.trim(),
    start_date: document.getElementById("trip-form-start").value,
    end_date: document.getElementById("trip-form-end").value,
    notes: document.getElementById("trip-form-notes").value.trim(),
  };
  if (!payload.name) {
    toast("Give the trip a name first", "warn");
    document.getElementById("trip-form-name").focus();
    return;
  }
  const saveBtn = document.getElementById("btn-trip-form-save");
  if (!_setBtnBusy(saveBtn, true, "Saving…")) return;
  try {
    if (tripsState.editingTripId) {
      const data = await api(`/api/trips/${tripsState.editingTripId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      document.getElementById("trip-edit-modal").classList.add("hidden");
      // Detail payload lacks geojson; reopen for the map.
      await openTrip(data.trip.id, { preserveSelection: true, fitMap: false });
      toast(
        data.trip.cleared_dates
          ? `Trip details saved (${data.trip.cleared_dates} trail date(s) outside the new range were cleared)`
          : "Trip details saved"
      );
    } else {
      const data = await api("/api/trips", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      document.getElementById("trip-edit-modal").classList.add("hidden");
      toast(`Trip "${data.trip.name}" created — now add trails`);
      await openTrip(data.trip.id);
      openTripPicker();
    }
    loadTripMemberships();
  } catch (err) {
    toast(err.message, "err");
  } finally {
    _setBtnBusy(saveBtn, false);
  }
}

/* ---- Add-trails picker (My Trails library only) ---- */
function openTripPicker() {
  const trip = tripsState.current;
  if (!trip) return;
  tripsState.pickerSelected = new Set();
  document.getElementById("trip-picker-subtitle").textContent =
    `Adding to "${trip.name}" — pick from your My Trails library.`;
  document.getElementById("trip-picker-search").value = "";
  const stateSel = document.getElementById("trip-picker-state");
  const states = [...new Set((state.trails || []).map((t) => t.state).filter(Boolean))].sort();
  stateSel.innerHTML = `<option value="">All States / Regions</option>` +
    states.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
  document.getElementById("trip-picker-difficulty").value = "";
  document.getElementById("trip-picker-type").value = "";
  renderTripPickerList();
  document.getElementById("trip-picker-modal").classList.remove("hidden");
}

function _tripPickerFiltered() {
  const q = document.getElementById("trip-picker-search").value.trim().toLowerCase();
  const stateFilter = document.getElementById("trip-picker-state").value;
  const diffFilter = document.getElementById("trip-picker-difficulty").value;
  const typeFilter = document.getElementById("trip-picker-type").value;
  return (state.trails || []).filter((t) => {
    if (q && !`${t.name || ""} ${t.state || ""} ${t.country || ""}`.toLowerCase().includes(q)) return false;
    if (stateFilter && t.state !== stateFilter) return false;
    if (diffFilter && difficultyTier(t.difficulty) !== diffFilter) return false;
    if (typeFilter) {
      const blob = `${t.name || ""} ${(t.activities || []).join(" ")}`.toLowerCase();
      const hasKind = typeFilter === "hiking"
        ? !/4wd|4x4|jeep|ohv|atv|ski|snow/.test(blob) || /hik|walk|foot/.test(blob)
        : _matchesTrailTypeBlob(typeFilter, blob);
      if (!hasKind) return false;
    }
    return true;
  });
}

function renderTripPickerList() {
  const listEl = document.getElementById("trip-picker-list");
  const trip = tripsState.current;
  if (!listEl || !trip) return;
  const inTrip = new Set((trip.trails || []).map((m) => m.id));
  const shown = _tripPickerFiltered();
  const PICKER_CAP = 300;
  const capped = shown.slice(0, PICKER_CAP);
  const capNote = shown.length > PICKER_CAP
    ? `<div class="muted small" style="padding:8px;">Showing ${PICKER_CAP} of ${shown.length} trails — narrow the filter to see the rest. Selected trails stay selected.</div>`
    : "";
  if (!shown.length) {
    listEl.innerHTML = `<div class="muted small" style="padding:8px;">No My Trails match — clear the filters, or add trails to My Trails first.</div>`;
  } else {
    listEl.innerHTML = capNote + capped.map((t) => {
      const already = inTrip.has(t.id);
      const loc = [t.state, t.country].filter(Boolean).join(", ");
      const meta = [loc, t.distance_km ? fmtDist(t.distance_km) : ""].filter(Boolean).join(" • ");
      return `
        <label class="send-trail-row ${already ? "trip-picker-already" : ""}">
          <input type="checkbox" class="trip-picker-check" data-id="${Number(t.id)}"
                 ${tripsState.pickerSelected.has(t.id) ? "checked" : ""} ${already ? "disabled" : ""} />
          <span class="send-trail-row-main">
            <span class="send-trail-row-name">${escapeHtml(t.name)}${difficultyBadgeHtml(t.difficulty)}${already ? ' <span class="mini-tag">In trip ✓</span>' : ""}</span>
            <span class="send-trail-row-meta">${escapeHtml(meta)}</span>
          </span>
        </label>`;
    }).join("");
  }
  const n = tripsState.pickerSelected.size;
  const addBtn = document.getElementById("btn-trip-picker-add");
  addBtn.textContent = `Add (${n})`;
  addBtn.disabled = n === 0;
  document.getElementById("trip-picker-count").textContent =
    `${shown.length} of ${(state.trails || []).length} My Trails shown`;
}

async function addPickedTrails() {
  const trip = tripsState.current;
  const ids = [...tripsState.pickerSelected];
  if (!trip || !ids.length) return;
  const addBtn = document.getElementById("btn-trip-picker-add");
  if (!_setBtnBusy(addBtn, true, "Adding…")) return;
  try {
    const data = await api(`/api/trips/${trip.id}/trails`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ trail_ids: ids }),
    });
    document.getElementById("trip-picker-modal").classList.add("hidden");
    toast(`Added ${data.trip.added} trail${data.trip.added === 1 ? "" : "s"} to "${trip.name}"`);
    await openTrip(trip.id);
    loadTripMemberships();
  } catch (err) {
    toast(err.message, "err");
  } finally {
    _setBtnBusy(addBtn, false);
    renderTripPickerList(); // restore Add (n) label/disabled state
  }
}

/* ---- Member edits / reorder (optimistic) ---- */
function _recomputeTripTotals(trip) {
  const members = trip.trails || [];
  trip.trail_count = members.length;
  trip.total_distance_km = Math.round(
    members.reduce((sum, m) => sum + Number(m.distance_km || 0), 0) * 1000) / 1000;
  trip.total_elevation_gain_m = Math.round(
    members.reduce((sum, m) => sum + Number(m.elevation_gain_m || 0), 0) * 10) / 10;
}

async function _patchTripMember(trailId, fields) {
  const trip = tripsState.current;
  if (!trip) return;
  const member = (trip.trails || []).find((x) => x.id === trailId);
  if (!member) return;
  const isNoteOnly = Object.keys(fields).length === 1 && "note" in fields;
  // Apply locally first: day changes regroup/recolor in place, notes
  // are already showing in their input. No trip refetch, no map refit.
  const prev = {
    day_date: member.day_date, day_label: member.day_label,
    trip_note: member.trip_note,
  };
  if ("day_date" in fields) member.day_date = fields.day_date;
  if ("day_label" in fields) member.day_label = fields.day_label;
  if ("note" in fields) member.trip_note = fields.note;
  if (!isNoteOnly) {
    renderTripDetail(false);
    // The re-render rebuilt the day input; put focus back on it.
    document.querySelector(
      `[data-trip-member-day="${trailId}"], [data-trip-member-daylabel="${trailId}"]`
    )?.focus();
  }
  try {
    await api(`/api/trips/${trip.id}/trails/${trailId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(fields),
    });
  } catch (err) {
    Object.assign(member, prev);
    renderTripDetail(false);
    toast(`Change not saved: ${err.message}`, "err");
  }
}

async function _reorderTripTrails(orderedIds) {
  const trip = tripsState.current;
  if (!trip) return;
  const prevOrder = [...(trip.trails || [])];
  const byId = new Map(prevOrder.map((m) => [m.id, m]));
  // Optimistic: the dropped row stays where the user put it instead
  // of snapping back while the server round-trips.
  trip.trails = orderedIds.map((id) => byId.get(id)).filter(Boolean);
  renderTripDetail(false);
  try {
    await api(`/api/trips/${trip.id}/reorder`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ trail_ids: orderedIds }),
    });
  } catch (err) {
    trip.trails = prevOrder;
    renderTripDetail(false);
    toast(`Reorder not saved: ${err.message}`, "err");
  }
}

async function _removeTripTrail(trailId) {
  const trip = tripsState.current;
  if (!trip) return;
  const prevMembers = [...(trip.trails || [])];
  trip.trails = prevMembers.filter((m) => m.id !== trailId);
  if (tripsState.selectedTrailId === trailId) tripsState.selectedTrailId = null;
  _recomputeTripTotals(trip);
  renderTripDetail(false); // member edit: never refit the map
  try {
    await api(`/api/trips/${trip.id}/trails/${trailId}`, { method: "DELETE" });
    toast("Removed from trip (still in My Trails)");
    loadTripMemberships();
  } catch (err) {
    trip.trails = prevMembers;
    _recomputeTripTotals(trip);
    renderTripDetail(false);
    toast(`Remove not saved: ${err.message}`, "err");
  }
}

function _moveTripTrail(trailId, delta) {
  const ids = (tripsState.current?.trails || []).map((m) => m.id);
  const idx = ids.indexOf(trailId);
  const swap = idx + delta;
  if (idx < 0 || swap < 0 || swap >= ids.length) return;
  [ids[idx], ids[swap]] = [ids[swap], ids[idx]];
  _reorderTripTrails(ids);
}

/* ---- Send / export ---- */
let _tripSendInFlight = false;
async function sendTripToDevice() {
  const trip = tripsState.current;
  if (!trip || _tripSendInFlight) return;
  const datePrefix = document.getElementById("trip-date-prefix").checked;
  const btn = document.getElementById("btn-trip-send");
  _tripSendInFlight = true;
  _setBtnBusy(btn, true, "Sending…");
  try {
    toast(`Sending "${trip.name}" to your Garmin…`);
    const out = await apiSendWithCapacityConfirm(`/api/trips/${trip.id}/send-to-usb`,
      { date_prefix: datePrefix, include_turn_cues: document.getElementById("trip-turn-cues")?.checked !== false });
    const sent = (out.sent || []).length;
    const errs = out.errors || [];
    if (errs.length) {
      toast(`Sent ${sent} trail(s); ${errs.length} failed: ${errs.map((e) => e.name).join(", ")}`, "warn");
    } else {
      toast(`✓ Sent ${sent} trail(s) from "${trip.name}" to your Garmin!${capacityToastNote(out)}`);
    }
  } catch (err) {
    toast(err.message, "err");
  } finally {
    _tripSendInFlight = false;
    _setBtnBusy(btn, false);
    if (btn) btn.disabled = !(tripsState.current?.trails || []).length;
  }
}

async function exportTripZip() {
  const trip = tripsState.current;
  if (!trip) return;
  const btn = document.getElementById("btn-trip-export");
  if (!_setBtnBusy(btn, true, "Exporting…")) return;
  const datePrefix = document.getElementById("trip-date-prefix").checked;
  try {
    await authReady;
    const res = await fetch(`/api/trips/${trip.id}/export-zip`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ date_prefix: datePrefix }),
    });
    if (!res.ok) {
      let msg = `Export failed (${res.status})`;
      try { const d = await res.json(); msg = formatApiError(d.detail ?? d.message, res.status); } catch {}
      throw new Error(msg);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const safeSlug = String(trip.name || "trip").replace(/[^a-zA-Z0-9 ._\-()]/g, "_").trim() || "trip";
    a.href = url;
    a.download = `${safeSlug}.zip`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    toast(`Exported "${trip.name}" as a .zip of GPX files`);
  } catch (err) {
    toast(err.message, "err");
  } finally {
    _setBtnBusy(btn, false);
    if (btn) btn.disabled = !(tripsState.current?.trails || []).length;
  }
}

/* ---- Wiring ---- */
document.querySelector('.tab-btn[data-tab="trips"]')?.addEventListener("click", () => {
  if (tripsState.current) {
    setTimeout(() => renderTripMap(false), 60);
  } else {
    loadTrips();
  }
  loadTripMemberships();
});
document.getElementById("btn-create-trip")?.addEventListener("click", () => openTripForm());
document.getElementById("trips-show-archived")?.addEventListener("change", (e) => {
  tripsState.showArchived = e.target.checked;
  loadTrips();
});
document.getElementById("btn-trip-back")?.addEventListener("click", closeTripDetail);
document.getElementById("btn-trip-add-trails")?.addEventListener("click", openTripPicker);
document.getElementById("btn-trip-send")?.addEventListener("click", sendTripToDevice);
document.getElementById("btn-trip-export")?.addEventListener("click", exportTripZip);
document.getElementById("btn-trip-edit")?.addEventListener("click", () => openTripForm(tripsState.current));
document.getElementById("btn-trip-duplicate")?.addEventListener("click", async (e) => {
  const trip = tripsState.current;
  if (!trip || !_setBtnBusy(e.currentTarget, true, "Duplicating…")) return;
  try {
    const data = await api(`/api/trips/${trip.id}/duplicate`, { method: "POST" });
    toast(`Duplicated as "${data.trip.name}"`);
    await openTrip(data.trip.id);
    loadTripMemberships();
  } catch (err) { toast(err.message, "err"); }
  finally { _setBtnBusy(e.currentTarget, false); }
});
document.getElementById("btn-trip-archive")?.addEventListener("click", async (e) => {
  const trip = tripsState.current;
  if (!trip || !_setBtnBusy(e.currentTarget, true, trip.archived ? "Unarchiving…" : "Archiving…")) return;
  try {
    await api(`/api/trips/${trip.id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ archived: !trip.archived }),
    });
    toast(trip.archived ? `"${trip.name}" unarchived` : `"${trip.name}" archived`);
    loadTripMemberships();
    closeTripDetail();
  } catch (err) { toast(err.message, "err"); }
  finally { _setBtnBusy(e.currentTarget, false); }
});
document.getElementById("btn-trip-delete")?.addEventListener("click", async (e) => {
  const trip = tripsState.current;
  if (!trip) return;
  if (!confirm(`Delete trip "${trip.name}"? The trails stay in My Trails — only the trip is removed.`)) return;
  if (!_setBtnBusy(e.currentTarget, true, "Deleting…")) return;
  try {
    await api(`/api/trips/${trip.id}`, { method: "DELETE" });
    toast(`Trip "${trip.name}" deleted`);
    loadTripMemberships();
    closeTripDetail();
  } catch (err) { toast(err.message, "err"); }
  finally { _setBtnBusy(e.currentTarget, false); }
});
document.getElementById("btn-close-trip-edit")?.addEventListener("click", () =>
  document.getElementById("trip-edit-modal").classList.add("hidden"));
document.getElementById("btn-trip-form-cancel")?.addEventListener("click", () =>
  document.getElementById("trip-edit-modal").classList.add("hidden"));
document.getElementById("btn-trip-form-save")?.addEventListener("click", saveTripForm);
document.getElementById("trip-form-name")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); saveTripForm(); }
});
document.getElementById("btn-close-trip-picker")?.addEventListener("click", () =>
  document.getElementById("trip-picker-modal").classList.add("hidden"));
document.getElementById("btn-trip-picker-cancel")?.addEventListener("click", () =>
  document.getElementById("trip-picker-modal").classList.add("hidden"));
document.getElementById("btn-trip-picker-add")?.addEventListener("click", addPickedTrails);
let _tripPickerTimer = null;
document.getElementById("trip-picker-search")?.addEventListener("input", () => {
  clearTimeout(_tripPickerTimer);
  _tripPickerTimer = setTimeout(renderTripPickerList, 120);
});
for (const id of ["trip-picker-state", "trip-picker-difficulty", "trip-picker-type"]) {
  document.getElementById(id)?.addEventListener("change", renderTripPickerList);
}

document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.classList?.contains("trip-picker-check")) {
    const tid = Number(el.dataset.id);
    if (el.checked) tripsState.pickerSelected.add(tid);
    else tripsState.pickerSelected.delete(tid);
    const n = tripsState.pickerSelected.size;
    const addBtn = document.getElementById("btn-trip-picker-add");
    addBtn.textContent = `Add (${n})`;
    addBtn.disabled = n === 0;
  } else if (el.dataset?.tripMemberDay !== undefined) {
    _patchTripMember(Number(el.dataset.tripMemberDay), { day_date: el.value });
  } else if (el.dataset?.tripMemberDaylabel !== undefined) {
    _patchTripMember(Number(el.dataset.tripMemberDaylabel), { day_label: el.value });
  } else if (el.dataset?.tripMemberNote !== undefined) {
    _patchTripMember(Number(el.dataset.tripMemberNote), { note: el.value });
  }
});

document.addEventListener("click", (e) => {
  const card = e.target.closest(".trip-card");
  if (card && !e.target.closest("button, a, input, select")) {
    openTrip(Number(card.dataset.tripId));
    return;
  }
  const el = e.target.closest("[data-trip-action]");
  if (!el) return;
  const action = el.dataset.tripAction;
  const id = Number(el.dataset.id);
  if (action === "create") openTripForm();
  else if (action === "retry-trips") loadTrips();
  else if (action === "add-trails") openTripPicker();
  else if (action === "focus-trail") _focusTripTrail(id);
  else if (action === "move-up") _moveTripTrail(id, -1);
  else if (action === "move-down") _moveTripTrail(id, 1);
  else if (action === "remove-trail") {
    _removeTripTrail(id);
  } else if (action === "open-elevation") {
    // Elevation drawer lives on the My Trails tab — jump there seamless.
    document.querySelector('.tab-btn[data-tab="map"]')?.click();
    setTimeout(() => window.zoomToTrail(id), 80);
  }
});
document.addEventListener("keydown", (e) => {
  const card = e.target.closest?.(".trip-card");
  if (card && (e.key === "Enter" || e.key === " ")) {
    e.preventDefault();
    openTrip(Number(card.dataset.tripId));
  }
});

/* Drag reorder (HTML5 drag; ↑/↓ buttons are the keyboard path). */
let _tripDragTrailId = null;
document.addEventListener("dragstart", (e) => {
  const row = e.target.closest?.(".trip-trail-row");
  if (!row) return;
  _tripDragTrailId = Number(row.dataset.tripTrailId);
  row.classList.add("dragging");
  e.dataTransfer.effectAllowed = "move";
  try { e.dataTransfer.setData("text/plain", String(_tripDragTrailId)); } catch {}
});
document.addEventListener("dragend", () => {
  _tripDragTrailId = null;
  document.querySelectorAll(".trip-trail-row.dragging, .trip-trail-row.drag-over")
    .forEach((r) => r.classList.remove("dragging", "drag-over"));
});
document.addEventListener("dragover", (e) => {
  const row = e.target.closest?.(".trip-trail-row");
  if (!row || _tripDragTrailId == null) return;
  e.preventDefault();
  document.querySelectorAll(".trip-trail-row.drag-over")
    .forEach((r) => { if (r !== row) r.classList.remove("drag-over"); });
  row.classList.add("drag-over");
});
document.addEventListener("drop", (e) => {
  const row = e.target.closest?.(".trip-trail-row");
  if (!row || _tripDragTrailId == null) return;
  e.preventDefault();
  const targetId = Number(row.dataset.tripTrailId);
  const ids = (tripsState.current?.trails || []).map((m) => m.id);
  const from = ids.indexOf(_tripDragTrailId);
  const to = ids.indexOf(targetId);
  _tripDragTrailId = null;
  if (from < 0 || to < 0 || from === to) return;
  ids.splice(to, 0, ids.splice(from, 1)[0]);
  _reorderTripTrails(ids);
});

/* ---- Polling loops with hidden/idle backoff ----
   Visible + active: heartbeat 2s, queue 2.5s (unchanged feel).
   Visible + idle 3min: 10s / 15s (queue stays 2.5s while downloads
   run, so progress never stalls). Hidden: 15s / 30s (10s while
   downloads run). Returning to the tab polls both immediately. */
let _lastUserActivity = Date.now();
for (const evt of ["pointerdown", "keydown", "wheel", "touchstart"]) {
  window.addEventListener(evt, () => { _lastUserActivity = Date.now(); },
    { passive: true });
}
let _heartbeatTimer = null;
let _queueTimer = null;

function _pollDelay(kind) {
  const idle = Date.now() - _lastUserActivity > 180000;
  if (document.hidden) {
    if (kind === "heartbeat") return 15000;
    return _queueActive ? 10000 : 30000;
  }
  if (kind === "heartbeat") return idle ? 10000 : 2000;
  return _queueActive || !idle ? 2500 : 15000;
}

function _scheduleHeartbeat() {
  clearTimeout(_heartbeatTimer);
  _heartbeatTimer = setTimeout(async () => {
    await checkServerHeartbeat();
    _scheduleHeartbeat();
  }, _pollDelay("heartbeat"));
}

function _scheduleQueuePoll() {
  clearTimeout(_queueTimer);
  _queueTimer = setTimeout(async () => {
    await pollQueue();
    _scheduleQueuePoll();
  }, _pollDelay("queue"));
}

function startPollingLoops() {
  _scheduleHeartbeat();
  _scheduleQueuePoll();
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    _lastUserActivity = Date.now();
    checkServerHeartbeat();
    pollQueue();
    _scheduleHeartbeat();
    _scheduleQueuePoll();
  });
}

(async function boot() {
  applyPlatformLabels();
  hydrateTrailTypeChipIcons();
  initDraggableBgWindow();
  initModalDialogs();
  labelIconOnlyButtons();
  syncPressedStates();
  initMap();
  // Library loads independently of the map so a CDN failure can't
  // strand the app on "Loading library...". The map-load refresh
  // coalesces into this one instead of re-fetching everything.
  refreshLibrary({ coalesce: true });
  api("/api/health", { timeoutMs: 5000 }).then((h) => {
    if (h && h.version) {
      const verEl = document.getElementById("app-version-label");
      if (verEl) verEl.textContent = `v${h.version}`;
      const cornerVer = document.getElementById("version-corner-badge");
      if (cornerVer) cornerVer.textContent = `FindTrails v${h.version}`;
    }
  }).catch(() => {});
  startPollingLoops();
  try {
    const [, , savedUi] = await Promise.all([
      loadSources(),
      loadSettingsUI(),
      api("/api/ui-state").catch(() => ({})),
    ]);
    applyRestoredUiState(savedUi);
  } catch {
    // One failed boot load is a reconnecting hiccup, not "app closed".
    _applyServerHealth(serverHealth.record(false));
  }
  setTimeout(() => checkAppUpdate(false, false), 3000);
})();


/* ---- Device course manager / capacity ---- */
let deviceCoursesState = { courses: [], selected: new Set(), capacity: null };

function openDeviceCourses() {
  const modal = document.getElementById("device-courses-modal");
  modal.classList.remove("hidden");
  const limitInput = document.getElementById("device-course-limit-input");
  const override = Number(state.currentSettings?.device_course_limit_override || 0);
  limitInput.value = override > 0 ? String(override) : "";
  loadDeviceCourses();
  modal.querySelector(".modal-card")?.focus?.();
}
function closeDeviceCourses() {
  document.getElementById("device-courses-modal").classList.add("hidden");
}
async function loadDeviceCourses() {
  const list = document.getElementById("device-courses-list");
  const capEl = document.getElementById("device-courses-capacity");
  list.innerHTML = `<div class="empty-state small">Reading courses from your watch…</div>`;
  const custom = document.getElementById("device-custom-dir")?.value?.trim();
  try {
    const data = await api(`/api/devices/courses${custom ? `?root_dir=${encodeURIComponent(custom)}` : ""}`);
    deviceCoursesState.courses = data.courses || [];
    deviceCoursesState.capacity = data.capacity || null;
    deviceCoursesState.selected = new Set(
      [...deviceCoursesState.selected].filter((fp) =>
        deviceCoursesState.courses.some((c) => c.file_path === fp)));
    document.getElementById("device-courses-subtitle").textContent =
      `${data.device_name || "Garmin"} — courses actually on the device. Offload old ones to this computer before hitting its course limit.`;
    const cap = data.capacity || {};
    if (cap.limit) {
      const pct = Math.min(100, Math.round((cap.count / cap.limit) * 100));
      capEl.innerHTML = `
        <div><strong>${cap.count} of ${cap.limit} courses</strong> on ${escapeHtml(data.device_name || "device")}
        ${cap.state === "full" || cap.state === "over" ? "— <strong>at the limit; new sends may be dropped by the watch.</strong>" :
          cap.state === "near" ? `— only ${cap.remaining} slot(s) left.` : `(${cap.remaining} slots left)`}</div>
        <div class="device-capacity-bar"><div class="device-capacity-fill ${escapeHtml(cap.state || "")}" style="width:${pct}%"></div></div>
        <div class="muted small">Limit source: ${escapeHtml(data.limit_source || "")}</div>`;
    } else {
      capEl.innerHTML = `<div><strong>${cap.count ?? deviceCoursesState.courses.length} course(s)</strong> on ${escapeHtml(data.device_name || "device")} — limit unknown for this model. Set it at right if you know it (most Garmin watches: 100).</div>`;
    }
    renderDeviceCourses();
  } catch (err) {
    capEl.innerHTML = "";
    list.innerHTML = `<div class="empty-state small">Could not read device courses: ${escapeHtml(err.message)}</div>`;
  }
}
function sortedDeviceCourses() {
  const mode = document.getElementById("device-courses-sort")?.value || "stale";
  const rows = [...deviceCoursesState.courses];
  const by = {
    stale: (a, b) => (b.stale_score || 0) - (a.stale_score || 0) || (a.mtime || 0) - (b.mtime || 0),
    date_asc: (a, b) => (a.mtime || 0) - (b.mtime || 0),
    date_desc: (a, b) => (b.mtime || 0) - (a.mtime || 0),
    size_desc: (a, b) => (b.size_kb || 0) - (a.size_kb || 0),
    name_asc: (a, b) => String(a.name).localeCompare(String(b.name)),
  }[mode];
  return rows.sort(by);
}
function renderDeviceCourses() {
  const list = document.getElementById("device-courses-list");
  const rows = sortedDeviceCourses();
  if (!rows.length) {
    list.innerHTML = `<div class="empty-state small">No courses found on the device (Courses / NewFiles / GPX folders). Plug in your watch, or enter its folder in Garmin Watch Sync first.</div>`;
  } else {
    list.innerHTML = rows.map((c) => {
      const badges = [];
      if (c.in_library) badges.push(`<span class="device-course-badge ok">✓ In My Trails</span>`);
      else if (c.name_in_library) badges.push(`<span class="device-course-badge">Name in My Trails</span>`);
      if (c.duplicate_on_device) badges.push(`<span class="device-course-badge warn">Duplicate on device</span>`);
      for (const reason of c.stale_reasons || []) {
        if (reason !== "Already in My Trails" && reason !== "Duplicate on device") {
          badges.push(`<span class="device-course-badge warn">${escapeHtml(reason)}</span>`);
        }
      }
      const meta = [c.folder, c.date || "date unknown",
        c.distance_km != null ? `${Number(c.distance_km).toFixed(1)} km` : null,
        c.size_kb != null ? `${Math.round(c.size_kb)} KB` : null,
        c.filename].filter(Boolean).join(" · ");
      return `<label class="device-course-row">
        <input type="checkbox" class="device-course-check" data-path="${escapeHtml(c.file_path)}" ${deviceCoursesState.selected.has(c.file_path) ? "checked" : ""} aria-label="Select ${escapeHtml(c.name)} for offload" />
        <span class="device-course-main">
          <span class="device-course-name">${escapeHtml(c.name)}</span>
          <span class="device-course-meta">${escapeHtml(meta)}</span>
          ${badges.length ? `<span class="device-course-badges">${badges.join("")}</span>` : ""}
        </span>
      </label>`;
    }).join("");
  }
  const n = deviceCoursesState.selected.size;
  document.getElementById("device-courses-selected-count").textContent =
    `${n} selected to offload (the rest stay on the watch)`;
  document.getElementById("btn-device-courses-offload").disabled = n === 0;
}
document.addEventListener("change", (e) => {
  const cb = e.target;
  if (!cb.classList || !cb.classList.contains("device-course-check")) return;
  if (cb.checked) deviceCoursesState.selected.add(cb.dataset.path);
  else deviceCoursesState.selected.delete(cb.dataset.path);
  renderDeviceCourses();
});
document.getElementById("btn-device-courses")?.addEventListener("click", openDeviceCourses);
document.getElementById("btn-close-device-courses")?.addEventListener("click", closeDeviceCourses);
document.getElementById("device-courses-modal")?.addEventListener("click", (e) => {
  if (e.target.id === "device-courses-modal") closeDeviceCourses();
});
document.getElementById("device-courses-sort")?.addEventListener("change", renderDeviceCourses);
document.getElementById("btn-device-courses-refresh")?.addEventListener("click", loadDeviceCourses);
document.getElementById("btn-device-courses-keep")?.addEventListener("click", () => {
  deviceCoursesState.selected.clear();
  renderDeviceCourses();
});
document.getElementById("btn-device-courses-select-stale")?.addEventListener("click", () => {
  for (const c of deviceCoursesState.courses) {
    if ((c.stale_score || 0) > 0) deviceCoursesState.selected.add(c.file_path);
  }
  renderDeviceCourses();
});
document.getElementById("btn-device-course-limit-save")?.addEventListener("click", async () => {
  const raw = document.getElementById("device-course-limit-input").value.trim();
  const value = raw === "" ? 0 : Math.max(0, Math.min(10000, parseInt(raw, 10) || 0));
  await saveStickyPreference({ device_course_limit_override: value });
  toast(value > 0 ? `Course limit set to ${value}` : "Course limit back to auto-detect");
  loadDeviceCourses();
});
document.getElementById("btn-device-courses-offload")?.addEventListener("click", async () => {
  const paths = [...deviceCoursesState.selected];
  if (!paths.length) return;
  const names = deviceCoursesState.courses
    .filter((c) => deviceCoursesState.selected.has(c.file_path))
    .map((c) => c.name);
  const ok = window.confirm(
    `Offload ${paths.length} course(s) from the watch?\n\n` +
    names.slice(0, 12).join("\n") + (names.length > 12 ? `\n…and ${names.length - 12} more` : "") +
    `\n\nEach is backed up on this computer and imported into My Trails (deduped) first; ` +
    `it is deleted from the watch only after that copy is verified.`
  );
  if (!ok) return;
  const btn = document.getElementById("btn-device-courses-offload");
  if (!_setBtnBusy(btn, true, "Offloading…")) return;
  try {
    const out = await api("/api/devices/courses/offload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file_paths: paths, confirm: true, import_to_library: true }),
    });
    const failed = (out.results || []).filter((r) => !r.deleted);
    deviceCoursesState.selected.clear();
    toast(
      failed.length
        ? `Offloaded ${out.offloaded}; ${failed.length} kept on watch (${failed[0].error || "see manager"})`
        : `✓ Offloaded ${out.offloaded} course(s) to this computer and removed them from the watch`,
      failed.length ? "warn" : "ok"
    );
    refreshLibraryProgressive?.();
    loadDeviceCourses();
  } catch (err) {
    toast(err.message, "err");
  } finally {
    _setBtnBusy(btn, false);
    renderDeviceCourses();
  }
});
