"""Regression tests for the editor stats/waypoint/a11y/perf batch.

Covers: live stats (elevation gain/loss skipping nulls with hole count,
distance delta vs original, aria-live), waypoint inline popover (no
prompt dialog, no instant click-delete, default "Waypoint N" creation,
guarded undo hook), aria-pressed mode buttons, trim slider labels,
origin legend (text + line pattern, not color-only), responsive editor
modal + focus styles, snap spatial-index pruning with cache
invalidation, renderEditorGeometry({markers: false}), and the save
enrich-elevation checkbox + elevation_missing/warning toast.
Pure JS helpers are exercised via Node extraction; the rest via source
assertions. All offline.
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

EDITOR = JS[JS.index("let editorMap = null;"):JS.index("DEVICE TRAILS SYNC MODAL")]


def _node_probe(body: str) -> dict:
    start = JS.index("function haversineKmJs")
    end = JS.index("function getTrimmedEditorSegments")
    probe = JS[start:end] + body
    proc = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# ------------------------------------------------------------- live stats ----

def test_compute_editor_stats_gain_loss_holes_delta():
    out = _node_probe(
        """
const seg = [
  { lat: 33.40, lon: -111.50, ele: 100 },
  { lat: 33.41, lon: -111.50, ele: 150 },   // +50 gain
  { lat: 33.42, lon: -111.50, ele: null },  // hole, skipped
  { lat: 33.43, lon: -111.50, ele: 120 },   // -30 loss vs last known
  { lat: 33.44, lon: -111.50, ele: undefined }, // hole
];
const seg2 = [
  { lat: 34.00, lon: -111.50, ele: 500 },   // new segment: no diff vs seg1
  { lat: 34.01, lon: -111.50, ele: 480 },   // -20 loss
];
const original = [[
  { lat: 33.40, lon: -111.50, ele: 100 },
  { lat: 33.41, lon: -111.50, ele: 150 },
]];
const s = computeEditorStats([seg, seg2], original);
const noOrig = computeEditorStats([seg], null);
console.log(JSON.stringify({ s, noOrigDelta: noOrig.deltaKm, empty: computeEditorStats([], []) }));
"""
    )
    s = out["s"]
    assert s["gainM"] == 50
    assert s["lossM"] == 50  # 30 + 20, no cross-segment diff
    assert s["eleHoles"] == 2
    assert s["totalPts"] == 7
    assert s["originalKm"] > 1.0
    assert s["deltaKm"] == s["totalKm"] - s["originalKm"]
    assert s["deltaKm"] > 0
    assert out["noOrigDelta"] is None
    assert out["empty"]["totalKm"] == 0 and out["empty"]["eleHoles"] == 0


def test_live_stats_markup_and_rendering():
    assert 'id="editor-live-stats"' in HTML
    stats_tag = re.search(r'<span[^>]*id="editor-live-stats"[^>]*>', HTML).group(0)
    assert 'aria-live="polite"' in stats_tag
    assert "computeEditorStats(activeSegs, editorOriginal?.segments)" in EDITOR
    assert "gain ${Math.round(stats.gainM)} m" in EDITOR
    assert "loss ${Math.round(stats.lossM)} m" in EDITOR
    assert "missing elevation" in EDITOR
    assert "vs original" in EDITOR


# ------------------------------------------------------- waypoint popover ----

def test_waypoint_popover_markup():
    for el_id in ("ed-wpt-popover", "ed-wpt-name", "ed-wpt-ele", "ed-wpt-desc",
                  "ed-wpt-save", "ed-wpt-delete", "ed-wpt-close"):
        assert f'id="{el_id}"' in HTML, el_id
    pop = HTML[HTML.index('id="ed-wpt-popover"'):]
    assert 'role="group"' in pop[:200] and 'aria-label="Edit waypoint"' in pop[:200]
    assert ">Save<" in pop and ">Delete<" in pop and ">Close<" in pop


def test_no_prompt_or_click_delete_in_editor():
    assert "prompt(" not in EDITOR
    assert "Click to remove waypoint" not in EDITOR
    # The only waypoint splice is the popover Delete action.
    assert EDITOR.count("editorWaypoints.splice") == 1
    delete_fn = EDITOR[EDITOR.index("function deleteEditorWaypointPopover"):]
    assert "editorWaypoints.splice(wIdx, 1)" in delete_fn[:600]
    # Marker click opens the popover instead.
    assert "openEditorWaypointPopover(wIdx)" in EDITOR
    assert 'el.title = "Click to edit waypoint (drag to move)"' in EDITOR


def test_waypoint_create_default_name_and_open_popover():
    assert "name: `Waypoint ${n}`" in EDITOR
    click = EDITOR[EDITOR.index('if (editorMode === "waypoint") {'):]
    assert "openEditorWaypointPopover(editorWaypoints.length - 1)" in click[:900]


def test_waypoint_mutations_use_guarded_undo_hook():
    # create, popover save, popover delete, drag-move
    assert EDITOR.count("window._editorPushUndo?.()") >= 4


def test_waypoint_drag_moves_and_rerenders():
    drag = EDITOR[EDITOR.index('m.on("dragend"'):]
    assert "editorWaypoints[wIdx].lat = lat" in drag[:700]
    assert "renderEditorGeometry()" in drag[:700]


# ------------------------------------------------------------------- a11y ----

def test_mode_buttons_aria_pressed_synced():
    set_mode = EDITOR[EDITOR.index("function setEditorMode"):]
    assert 'b.setAttribute("aria-pressed", String(active))' in set_mode[:600]
    # Initial state set at wiring time too.
    assert 'btn.setAttribute("aria-pressed", String(btn.dataset.mode === editorMode))' in EDITOR


def test_trim_sliders_labelled_with_valuetext():
    for el_id, label in (("ed-trim-start", "Trim start"), ("ed-trim-end", "Trim end")):
        tag = re.search(rf'<input[^>]*id="{el_id}"[^>]*>', HTML).group(0)
        assert f'aria-label="{label}' in tag
        assert "aria-valuetext=" in tag
    assert "points trimmed from start" in EDITOR
    assert "points trimmed from end" in EDITOR
    assert "_syncEditorTrimSliderA11y()" in EDITOR


def test_origin_legend_text_and_patterns_not_color_only():
    for text in ("Original (solid line)", "Modified (dashed line)", "Added (dotted line)"):
        assert text in HTML
    assert "editor-legend-modified" in HTML and "editor-legend-added" in HTML
    assert ".editor-legend-modified { border-top: 4px dashed" in CSS
    assert ".editor-legend-added { border-top: 4px dotted" in CSS
    # Map layers carry the same patterns (dasharray is not data-driven).
    assert '"line-dasharray": [2, 1.2]' in EDITOR
    assert '"line-dasharray": [0.1, 1.8]' in EDITOR
    assert 'id: "ed-lines-modified"' in EDITOR and 'id: "ed-lines-added"' in EDITOR


def test_editor_modal_responsive_and_focus_styles():
    assert "min-width: min(680px, 94vw)" in CSS
    narrow = CSS[CSS.index("@media (max-width: 720px)"):]
    assert ".modal-card-editor" in narrow[:400]
    assert "min-width: 0" in narrow[:400]
    for sel in (".editor-mode-btn:focus-visible",
                '.editor-trim-row input[type="range"]:focus-visible',
                ".ed-wpt-marker:focus-visible",
                ".ed-wpt-popover button:focus-visible"):
        assert sel in CSS, sel
    assert ".ed-wpt-popover {" in CSS


# -------------------------------------------------------------- snap perf ----

def test_snap_index_semantics_and_brute_force_equivalence():
    out = _node_probe(
        """
// Deterministic pseudo-random segments in pixel space via identity project.
let seed = 42;
const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
const segs = [];
for (let s = 0; s < 20; s++) {
  const seg = [];
  let x = rnd() * 800, y = rnd() * 600;
  for (let i = 0; i < 60; i++) { x += rnd() * 30 - 15; y += rnd() * 30 - 15; seg.push({ lat: y, lon: x }); }
  segs.push(seg);
}
const project = (lon, lat) => ({ x: lon, y: lat });
const index = buildEditorSnapIndex(segs, project);
// Brute force with the original semantics: nearest endpoint within
// maxPx+4 wins; otherwise nearest interior strictly within maxPx.
function brute(cx, cy, maxPx = 18) {
  let be = null, bed = Infinity, bi = null, bid = maxPx;
  for (const seg of segs) seg.forEach((pt, i) => {
    const d = Math.hypot(pt.lon - cx, pt.lat - cy);
    if (i === 0 || i === seg.length - 1) { if (d <= maxPx + 4 && d < bed) { bed = d; be = pt; } }
    else if (d < bid) { bid = d; bi = pt; }
  });
  const b = be || bi;
  return b ? { lat: b.lat, lon: b.lon, isEndpoint: Boolean(be) } : null;
}
let mismatches = 0, hits = 0;
for (let q = 0; q < 500; q++) {
  const cx = rnd() * 900 - 50, cy = rnd() * 700 - 50;
  const a = queryEditorSnapIndex(index, { x: cx, y: cy });
  const b = brute(cx, cy);
  if (JSON.stringify(a) !== JSON.stringify(b)) mismatches++;
  if (a) hits++;
}
// Endpoint priority: interior point nearer, endpoint within radius wins.
const prio = buildEditorSnapIndex(
  [[{ lat: 0, lon: 20 }, { lat: 0, lon: 5 }, { lat: 0, lon: 100 }]], project);
const prioHit = queryEditorSnapIndex(prio, { x: 0, y: 0 });
const miss = queryEditorSnapIndex(prio, { x: 500, y: 500 });
console.log(JSON.stringify({ mismatches, hits, count: index.count, prioHit, miss }));
"""
    )
    assert out["mismatches"] == 0
    assert out["hits"] > 50  # queries actually exercised hits, not all misses
    assert out["count"] == 20 * 60
    assert out["prioHit"] == {"lat": 0, "lon": 20, "isEndpoint": True}
    assert out["miss"] is None


def test_snap_cache_invalidation_and_markers_option():
    assert "_editorSnapCache" in EDITOR
    assert "buildEditorSnapIndex(" in EDITOR
    assert "_editorSnapEdgeIndex()" in EDITOR  # merged: edge-grid snap (on-segment)
    # Invalidated on full render and on moveend; zoom change rebuilds.
    render_fn = EDITOR[EDITOR.index("function renderEditorGeometry"):]
    assert "_invalidateEditorSnapCache()" in render_fn[:500]
    moveend = EDITOR[EDITOR.index('editorMap.on("moveend"'):]
    assert "_invalidateEditorSnapCache()" in moveend[:300]
    assert "_editorSnapCache.zoom === zoom" in EDITOR  # edge-grid cache keyed by zoom
    # markers:false support + draft drawing uses the cheap path.
    assert "opts.markers === false" in EDITOR
    assert "renderEditorGeometry({ markers: false })" in EDITOR


# -------------------------------------------------------------------- save ----

def test_enrich_checkbox_default_checked_and_sent():
    tag = re.search(r'<input[^>]*id="ed-enrich-elevation"[^>]*>', HTML).group(0)
    assert 'type="checkbox"' in tag and "checked" in tag
    assert 'enrich_elevation: document.getElementById("ed-enrich-elevation")?.checked ?? true' in EDITOR
    assert "enrich_elevation: true" not in EDITOR


def test_save_warns_on_elevation_missing_or_warning():
    save = EDITOR[EDITOR.index('document.getElementById("btn-ed-save")'):]
    assert "res.elevation_missing" in save
    assert "res.warning" in save
    assert '"warn"' in save
    assert "still missing elevation" in save


def test_zero_onclick_handlers():
    assert "onclick" not in JS
    assert "onclick" not in HTML
