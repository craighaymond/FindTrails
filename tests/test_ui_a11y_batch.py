"""Regression tests for the UI/accessibility fix batch (2026-12-23 review).

Covers: modal dialog semantics, keyboard-operable rows/checkboxes,
heartbeat grace period, API error formatting, stale-preview guard,
palette-pill contrast, local device dates, hardcoded version removal,
MapLibre boot guard, destructive-action confirmations, and responsive /
reduced-motion CSS. JS logic is exercised via Node extraction of the
pure helpers; markup/CSS via source assertions. All offline.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")


def _node_probe(body: str) -> dict:
    start = JS.index("function escapeHtml")
    end = JS.index("/* ---- API access token")
    snippet = JS[start:end]
    probe = (
        "global.window = { location: { href: 'http://127.0.0.1:8765/' },"
        " matchMedia: () => ({ matches: false }) };\n"
        + snippet
        + body
    )
    proc = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# ------------------------------------------------------------- pure JS ----

def test_format_api_error_shapes():
    out = _node_probe(
        """
const out = {
  str: formatApiError("Trail not found", 404),
  empty: formatApiError("", 500),
  nul: formatApiError(null, 503),
  arr422: formatApiError([
    { loc: ["body", "max_results"], msg: "Input should be less than or equal to 1000", type: "less_than_equal" },
    { loc: ["query", "q"], msg: "Field required", type: "missing" },
  ], 422),
  objMsg: formatApiError({ msg: "bad input" }, 400),
  objOther: formatApiError({ code: "x" }, 400),
};
console.log(JSON.stringify(out));
"""
    )
    assert out["str"] == "Trail not found"
    assert out["empty"] == "Request failed (500)"
    assert out["nul"] == "Request failed (503)"
    assert "max_results: Input should be less than or equal to 1000" in out["arr422"]
    assert "q: Field required" in out["arr422"]
    assert "[object Object]" not in json.dumps(out)
    assert out["objMsg"] == "bad input"


def test_server_health_tracker_grace_period():
    out = _node_probe(
        """
const t = createServerHealthTracker(3);
const seq = [t.record(false), t.record(false), t.record(true),
             t.record(false), t.record(false), t.record(false), t.record(true)];
const t2 = createServerHealthTracker(3);
const forced = t2.forceOffline();
console.log(JSON.stringify({ seq, forced }));
"""
    )
    # One or two failed polls must NOT declare the app closed.
    assert out["seq"] == [
        "reconnecting", "reconnecting", "online",
        "reconnecting", "reconnecting", "offline", "online",
    ]
    assert out["forced"] == "offline"


def test_latest_request_guard():
    out = _node_probe(
        """
const g = createLatestRequestGuard();
const a = g.begin();
const b = g.begin();
const out = { aCurrent: g.isCurrent(a), bCurrent: g.isCurrent(b) };
g.invalidate();
out.bAfterInvalidate = g.isCurrent(b);
console.log(JSON.stringify(out));
"""
    )
    assert out == {"aCurrent": False, "bCurrent": True, "bAfterInvalidate": False}


def test_palette_pill_contrast():
    palette = re.findall(r'"(#[0-9a-fA-F]{6})"', JS[JS.index("const EXPLORE_PALETTE"):JS.index("const EXPLORE_PALETTE") + 400])
    assert len(palette) == 12
    out = _node_probe(
        f"""
const palette = {json.dumps(palette + ["#ff6b2b", "#38bdf8"])};
const out = palette.map((c) => ({{
  c, text: pillTextColor(c),
  ratio: contrastRatio(c, pillTextColor(c)),
  white: contrastRatio(c, "#ffffff"),
}}));
console.log(JSON.stringify({{ out }}));
"""
    )
    for entry in out["out"]:
        assert entry["ratio"] >= 4.5, entry
    # The old white text failed on most of the palette.
    assert sum(1 for e in out["out"] if e["white"] < 4.5) >= 10


def test_format_local_date():
    out = _node_probe(
        """
// 2026-12-23 20:30 local — UTC would already be Dec 24 in US timezones
const d = new Date(2026, 11, 23, 20, 30);
console.log(JSON.stringify({ local: formatLocalDate(d) }));
"""
    )
    assert out["local"] == "2026-12-23"


# ------------------------------------------------------------ markup ------

def test_all_modals_are_dialogs():
    assert HTML.count('role="dialog"') == 15  # + trip-edit, trip-picker, device-courses, pin-modal
    assert HTML.count('aria-modal="true"') == 17  # 15 modals + offline + overwrite alertdialogs
    assert 'role="alertdialog"' in HTML
    for modal in ["send", "preview", "editor", "device-sync", "delete-trail",
                  "snapshot", "gallery", "update", "support", "strava-sync", "attention",
                  "trip-edit", "trip-picker", "device-courses", "pin"]:
        block = HTML[HTML.index(f'id="{modal}-modal"'):]
        assert 'aria-labelledby="' in block[:600], modal
    assert HTML.count('aria-label="Close dialog"') == 15


def test_tabs_and_live_regions():
    assert 'role="tablist"' in HTML
    assert HTML.count('role="tab"') == 7  # + Devices (#17)
    assert HTML.count('role="tabpanel"') == 7
    assert 'id="toast-container" class="toast-container" role="status" aria-live="polite"' in HTML
    assert 'role="progressbar"' in HTML
    assert 'id="reconnecting-banner"' in HTML
    assert 'class="skip-link"' in HTML


def test_no_hardcoded_stale_version():
    assert "1.0.23" not in HTML
    assert "1.0.23" not in JS
    # Version comes from the server at boot.
    assert 'api("/api/health"' in JS
    assert "h.version" in JS


def test_no_inline_onclick_reintroduced():
    assert "onclick=" not in JS
    assert "onclick=" not in HTML


# ------------------------------------------------------------ JS wiring ---

def test_modal_manager_wiring():
    assert "initModalDialogs" in JS
    assert "MutationObserver" in JS
    assert 'event.key === "Escape"' in JS
    assert "_closeModalViaButton" in JS
    assert "initModalDialogs();" in JS  # called at boot


def test_keyboard_rows_and_checkboxes():
    for marker in [
        'tabindex="0" role="button"',          # focusable rows
        "result-row-check", "device-row-check", "strava-row-check",
        'addEventListener("change"',            # real checkbox handlers
        "ArrowDown", "ArrowUp",                 # row arrow navigation
        'aria-sort',                            # sortable headers
        'aria-pressed',                         # chips/stars/rows
        "_captureFocusKey", "_restoreFocusKey", # focus survives re-render
    ]:
        assert marker in JS, marker


def test_heartbeat_and_poll_share_tracker():
    assert "createServerHealthTracker(3)" in JS
    # pollQueue must not single-handedly declare offline anymore.
    poll = JS[JS.index("async function pollQueue"):]
    poll = poll[: poll.index("\n}\n")]
    assert "setServerStatus(false)" not in poll
    assert "serverHealth.record(false)" in poll
    assert "_pollQueueInFlight" in JS


def test_api_timeout_and_error_formatting():
    assert "timeoutMs = 120000" in JS
    assert "formatApiError(detail" in JS
    assert "TimeoutError" in JS
    assert "new Error(detail)" not in JS


def test_destructive_confirmations():
    for marker in [
        'confirm("Exit FindTrails?',
        'confirm("Clear cached Explore trails only?',
        'confirm("Clear cached map tiles only?',
        'confirm("Cancel all pending downloads',
        'confirm("Disconnect Strava?',
        "Discard unsaved GPX edits?",
        "Reset all edits back to the original trail?",
    ]:
        assert marker in JS, marker
    # Popup delete routes through the modal, no bare confirm path.
    assert "window.openDeleteTrailModal(id);" in JS
    assert 'confirm("Delete this trail' not in JS


def test_race_guards():
    assert "_previewGuard = createLatestRequestGuard()" in JS
    assert "_previewGuard.isCurrent(token)" in JS
    assert "_overlayGuard(cardId)" in JS       # weather
    assert "_overlayGuard(sourceId)" in JS     # camp & water
    assert "await saveSettingsFromForm()" in JS  # Strava, no 350ms timer
    assert "}, 350);" not in JS
    assert "state.webResults = d.webResults" in JS  # webLinks restore
    assert "webResults: state.webResults" in JS
    assert "_exploreSaveInFlight" in JS
    assert "updateExploreBulkBar(getVisibleExploreFeatures().length)" in JS


def test_boot_guard_maplibre():
    assert 'typeof maplibregl !== "undefined"' in JS
    assert "showMapUnavailable" in JS
    boot = JS[JS.index("async function boot()"):]
    assert "refreshLibrary({ coalesce: true });" in boot  # independent of map load; map-load refresh joins it
    for fn in ["initMap", "ensureExploreMap", "ensureDiscoverMap",
               "ensurePreviewMap", "ensureEditorMap"]:
        body = JS[JS.index(f"function {fn}()"):]
        assert "MAPLIBRE_AVAILABLE" in body[:300], fn


def test_empty_error_states():
    assert "state.libraryLoadError" in JS
    assert "No trails yet" in JS
    assert "No trails match the current filter" in JS
    assert "Every trail source failed" in JS
    assert 'data-action="retry-library"' in JS


def test_device_dates_local_and_strava_escaped():
    assert "formatLocalDate(new Date(t.mtime * 1000))" in JS
    assert "toISOString().slice(0, 10)" not in JS
    assert "escapeHtml(it.date)" in JS


# ---------------------------------------------------------------- CSS -----

def test_responsive_and_motion_css():
    assert ":focus-visible" in CSS
    assert "@media (max-width: 820px)" in CSS
    assert "@media (max-height: 700px)" in CSS
    assert "prefers-reduced-motion" in CSS
    assert "max-height: calc(100dvh - 32px)" in CSS
    assert "flex-wrap: wrap" in CSS  # topbar wraps instead of clipping Exit
    assert ".skip-link" in CSS
    assert ".map-unavailable" in CSS
    assert ".reconnecting-banner" in CSS
