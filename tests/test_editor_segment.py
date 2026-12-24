"""Editor segment/trim/shift/freehand improvements (items 11-14, 17-part).

Pure JS helpers are node-extracted between the editor-segment-pure markers;
DOM/map wiring is covered by source assertions. All offline.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")


def _node_probe(body: str) -> dict:
    start = JS.index("/* editor-segment-pure:start")
    end = JS.index("/* editor-segment-pure:end */")
    snippet = JS[start:end]
    proc = subprocess.run(
        ["node", "-e", snippet + body], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# ------------------------------------------------------------- DP simplify

def test_dp_simplify_collinear_and_spike():
    out = _node_probe(
        """
// ~111 m per 0.001 deg lat; collinear run + one ~55 m spike at index 3.
const pts = [];
for (let i = 0; i <= 20; i++) pts.push({ lat: 33 + i * 0.001, lon: -111, ele: null });
// triangular bump peaking ~55 m at index 10 (straight flanks)
for (let i = 0; i <= 20; i++) pts[i].lon += Math.max(0, 0.0006 - Math.abs(i - 10) * 0.00012);
const out = {
  tol0: _dpSimplifyJs(pts, 0).length,
  tol5: _dpSimplifyJs(pts, 5).map((p) => pts.indexOf(p)),
  tol100: _dpSimplifyJs(pts, 100).length,
  short: _dpSimplifyJs(pts.slice(0, 2), 5).length,
  empty: _dpSimplifyJs([], 5).length,
};
console.log(JSON.stringify(out));
"""
    )
    assert out["tol0"] == 21  # zero tolerance keeps every point
    assert out["tol5"] == [0, 5, 10, 15, 20]  # endpoints + bump feet/apex survive 5 m
    assert out["tol100"] == 2  # spike within 100 m of the chord
    assert out["short"] == 2
    assert out["empty"] == 0


def test_dp_simplify_keeps_endpoints_on_curve():
    out = _node_probe(
        """
const pts = [];
for (let i = 0; i <= 40; i++) {
  pts.push({ lat: 33 + Math.sin(i / 40 * Math.PI) * 0.01, lon: -111 + i * 0.001, ele: null });
}
const simp = _dpSimplifyJs(pts, 5);
console.log(JSON.stringify({
  n: simp.length, total: pts.length,
  first: simp[0] === pts[0], last: simp[simp.length - 1] === pts[pts.length - 1],
}));
"""
    )
    assert 2 < out["n"] < out["total"]
    assert out["first"] and out["last"]


# ------------------------------------------------------------- trim math

def test_apply_segment_trim_clamps_to_two_points():
    out = _node_probe(
        """
const seg = [0,1,2,3,4].map((i) => ({ lat: 33 + i * 0.001, lon: -111 }));
const ids = (a) => a.map((p) => seg.indexOf(p));
console.log(JSON.stringify({
  none: ids(_applySegmentTrimJs(seg, { start: 0, end: 0 })),
  both: ids(_applySegmentTrimJs(seg, { start: 1, end: 1 })),
  over: ids(_applySegmentTrimJs(seg, { start: 99, end: 99 })),
  overEnd: ids(_applySegmentTrimJs(seg, { start: 1, end: 99 })),
  missing: ids(_applySegmentTrimJs(seg, null)),
  tiny: _applySegmentTrimJs(seg.slice(0, 2), { start: 1, end: 1 }).length,
}));
"""
    )
    assert out["none"] == [0, 1, 2, 3, 4]
    assert out["both"] == [1, 2, 3]
    assert out["over"] == [3, 4]  # start clamped, end yields
    assert out["overEnd"] == [1, 2]
    assert out["missing"] == [0, 1, 2, 3, 4]
    assert out["tiny"] == 2


def test_trim_removed_stats_distance_and_time():
    out = _node_probe(
        """
const seg = [0,1,2,3,4].map((i) => ({
  lat: 33 + i * 0.001, lon: -111,
  time: new Date(Date.UTC(2026, 0, 1, 10, 0, i * 60)).toISOString(),
}));
const noTime = seg.map((p) => ({ lat: p.lat, lon: p.lon, time: null }));
console.log(JSON.stringify({
  head: _trimRemovedStatsJs(seg, 2, false),
  tail: _trimRemovedStatsJs(seg, 1, true),
  zero: _trimRemovedStatsJs(seg, 0, false),
  clamp: _trimRemovedStatsJs(seg, 99, false).points,
  noTime: _trimRemovedStatsJs(noTime, 2, false).seconds,
}));
"""
    )
    # 0.001 deg lat ~ 0.111 km; head trim of 2 removes 2 edges incl. boundary.
    assert out["head"]["points"] == 2
    assert abs(out["head"]["km"] - 0.222) < 0.005
    assert out["head"]["seconds"] == 120
    assert out["tail"]["points"] == 1
    assert abs(out["tail"]["km"] - 0.111) < 0.005
    assert out["tail"]["seconds"] == 60
    assert out["zero"] == {"points": 0, "km": 0, "seconds": 0}
    assert out["clamp"] == 3  # never below 2 kept points
    assert out["noTime"] is None


# ------------------------------------------------------------- segment ops

def test_split_merge_close_nearest():
    out = _node_probe(
        """
const seg = [0,1,2,3,4].map((i) => ({ lat: 33 + i * 0.001, lon: -111, time: "t" + i }));
const halves = _splitSegmentAtJs(seg, 2);
const closed = _closeLoopJs(seg);
console.log(JSON.stringify({
  halves: halves.map((h) => h.length),
  sharedVertex: halves[0][2] === seg[2] && halves[1][0] === seg[2],
  splitAtEnd: _splitSegmentAtJs(seg, 0),
  splitAtLast: _splitSegmentAtJs(seg, 4),
  mergedDup: _mergeSegmentsJs(halves[0], halves[1]).length,
  mergedGap: _mergeSegmentsJs(seg.slice(0, 2), seg.slice(3)).length,
  closedLen: closed.length,
  closedTime: closed[closed.length - 1].time,
  closedAgain: _closeLoopJs(closed),
  closeTiny: _closeLoopJs(seg.slice(0, 2)),
  nearest: _nearestPointIndexJs(seg, 33.0026, -111),
}));
"""
    )
    assert out["halves"] == [3, 3]
    assert out["sharedVertex"]
    assert out["splitAtEnd"] is None and out["splitAtLast"] is None
    assert out["mergedDup"] == 5  # joint vertex de-duplicated
    assert out["mergedGap"] == 4
    assert out["closedLen"] == 6 and out["closedTime"] is None
    assert out["closedAgain"] is None and out["closeTiny"] is None
    assert out["nearest"] == 3


def test_shift_delta_from_origin_rounds_once():
    out = _node_probe(
        """
const segs = [[{ lat: 33.0000004, lon: -111.0000004, ele: 500, time: "t" }]];
const wpts = [{ lat: 33.1, lon: -111.1, name: "W" }];
// Two half-drags applied from the origin, unrounded mid-drag...
const mid = _shiftedCoordsJs(segs, wpts, 0.0000012, -0.0000012, null);
// ...then rounded once on release with the total delta.
const end = _shiftedCoordsJs(segs, wpts, 0.0000024, -0.0000024, 6);
console.log(JSON.stringify({
  midLat: mid.segments[0][0].lat, midEle: mid.segments[0][0].ele,
  endLat: end.segments[0][0].lat, endLon: end.segments[0][0].lon,
  endTime: end.segments[0][0].time, wptLat: end.waypoints[0].lat,
  origUntouched: segs[0][0].lat,
}));
"""
    )
    assert abs(out["midLat"] - 33.0000016) < 1e-12  # full precision mid-drag
    assert out["midEle"] is None  # elevation re-enriched on save
    assert out["endLat"] == 33.000003  # 33.0000004 + 0.0000024, rounded once
    assert out["endLon"] == -111.000003
    assert out["endTime"] == "t"
    assert out["wptLat"] == 33.100002
    assert out["origUntouched"] == 33.0000004


# ------------------------------------------------------------- wiring

def test_segment_toolbar_and_trim_elements_exist():
    for el_id in [
        "editor-segment-ops", "ed-selected-seg-label",
        "btn-ed-seg-delete", "btn-ed-seg-reverse", "btn-ed-seg-split",
        "btn-ed-seg-merge-next", "btn-ed-seg-close-loop",
        "btn-ed-seg-up", "btn-ed-seg-down",
        "ed-seg-trim-start", "ed-seg-trim-end", "ed-seg-trim-label",
        "ed-trim-start-readout", "ed-trim-end-readout",
        "btn-ed-trim-start-click", "btn-ed-trim-end-click",
        "ed-simplify-tolerance", "ed-simplify-value", "ed-simplify-wrap",
    ]:
        assert f'id="{el_id}"' in HTML, el_id
    # simplify slider: meters, sensible default
    m = re.search(r'id="ed-simplify-tolerance"[^>]*value="(\d+)"', HTML)
    assert m and m.group(1) == "5"
    assert "onclick" not in HTML and "onclick" not in JS


def test_selection_highlight_and_click_wiring():
    assert "let editorSelectedSegment = -1" in JS
    assert 'selected: idx === editorSelectedSegment ? 1 : 0' in JS
    assert '["==", ["get", "selected"], 1]' in JS  # paint width/color case
    assert '"#38bdf8"' in JS
    assert 'queryRenderedFeatures(box, { layers: ["ed-lines-main", "ed-lines-modified", "ed-lines-added"] })' in JS
    assert 'editorMode === "move"' in JS


def test_segment_ops_guards_origins_and_undo_guard():
    for fn in [
        "_deleteSelectedSegment", "_reverseSelectedSegment",
        "_splitSelectedSegmentAt", "_mergeSelectedWithNext",
        "_closeSelectedLoop", "_moveSelectedSegment",
    ]:
        assert f"function {fn}(" in JS, fn
    assert "Cannot delete the only remaining segment." in JS
    assert "No next segment to merge with." in JS
    # trims follow segment structure through ops
    assert "editorSegmentTrims.splice(idx, 1)" in JS
    assert "{ start: trim.start, end: 0 }, { start: 0, end: trim.end }" in JS
    assert "start: editorSegmentTrims[idx].start" in JS
    # guarded undo helper from parallel work, called before mutations
    assert 'typeof window._editorPushUndo === "function"' in JS
    assert JS.count("_editorPushUndoGuard();") >= 8


def test_per_segment_trim_honored_and_snapshot():
    assert "_applySegmentTrimJs(seg, editorSegmentTrims[idx])" in JS
    assert "segTrims: editorSegmentTrims" in JS  # dirty snapshot includes trims
    assert "function _applyTrimClick(" in JS
    assert "editorTrimClickTarget" in JS
    assert "_trimRemovedStatsJs(seg, count, fromEnd)" in JS
    assert 'getElementById("ed-trim-start-readout")' in JS
    assert 'getElementById("ed-trim-end-readout")' in JS


def test_shift_pan_and_line_only_drag_render():
    assert "function renderEditorGeometry(opts)" in JS
    assert "opts.markers !== false" in JS
    # shift + trim drags render line-only; release rebuilds markers
    assert JS.count("renderEditorGeometry({ markers: false })") >= 3
    assert "function _beginShiftDrag(" in JS
    assert "function _updateShiftDrag(" in JS
    assert "function _endShiftDrag(" in JS
    assert "_shiftedCoordsJs(drag.origSegs, drag.origWpts, drag.dLat, drag.dLon, 6)" in JS
    # hold-space + right-drag pan in all modes
    assert 'e.code === "Space"' in JS
    assert "editorSpaceHeld = true" in JS
    assert "e.originalEvent.button === 2" in JS
    assert "editorRightPan" in JS
    assert "dragRotate.disable()" in JS
    assert '"contextmenu"' in JS
    # touch shift uses the same origin-based path
    assert JS.count("_beginShiftDrag(e.lngLat)") == 2
    assert JS.count("_updateShiftDrag(e.lngLat)") == 2


def test_freehand_finish_cancel_keys():
    assert "function _dpSimplifyJs(" in JS
    assert "function _finishEditorDraftSeg(" in JS
    assert "_dpSimplifyJs(editorDraftSeg, tol)" in JS
    assert "simplified ${before}" in JS  # before/after point count toast
    assert 'e.key === "Escape" && editorMode === "add-seg" && editorDraftSeg.length' in JS
    assert 'e.key === "Enter" && editorMode === "add-seg"' in JS
    assert 'editorMap.on("dblclick"' in JS
    assert "doubleClickZoom.disable()" in JS
