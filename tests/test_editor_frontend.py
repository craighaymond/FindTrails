"""FindTrails GPX editor frontend core.

Pure JS helpers exercised via Node extraction (undo/redo stack, nearest
point on segment, time restamping, draft join, trim clamping, vertex
insert/delete); wiring/surfaces via source checks. All offline.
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

_HELPERS = (
    "haversineKmJs",
    "_editorStateSnapshot",
    "_validateEditorSelection",
    "_updateEditorUndoButtons",
    "_applyEditorStateSnapshot",
    "_editorPushUndo",
    "_editorUndo",
    "_editorRedo",
    "_selectEditorVertex",
    "_deleteEditorVertex",
    "_insertEditorVertex",
    "_nearestPointOnSegmentJs",
    "_editorPointTimeMs",
    "_makeEditorTimesMonotonicJs",
    "_fillNullEditorTimesJs",
    "_restampReversedTimesJs",
    "_buildOutAndBackSegmentJs",
    "_joinDraftToSegmentsJs",
    "syncEditorTrimSliders",
)


def _extract(name: str) -> str:
    start = JS.index(f"function {name}(")
    depth = 0
    for i in range(JS.index("{", start), len(JS)):
        if JS[i] == "{":
            depth += 1
        elif JS[i] == "}":
            depth -= 1
            if depth == 0:
                return JS[start : i + 1]
    raise AssertionError(name)


def _node(body: str) -> dict:
    snippet = "\n".join(_extract(n) for n in _HELPERS)
    prelude = """
const EDITOR_UNDO_CAP = 50;
let editorSegments = [];
let editorSegmentOrigins = [];
let editorWaypoints = [];
let editorDraftSeg = [];
let editorSelectedVertex = null;
let editorUndoStack = [];
let editorRedoStack = [];
let editorVertexMarkers = [];
let renders = 0;
let toasts = [];
function renderEditorGeometry() { renders++; }
function toast(msg, kind) { toasts.push([msg, kind || "ok"]); }
const _els = {
  "ed-trim-start": { value: 0, max: 0 },
  "ed-trim-end": { value: 0, max: 0 },
  "btn-ed-undo": { disabled: true },
  "btn-ed-redo": { disabled: true },
  "btn-ed-delete-vertex": { disabled: true },
};
const document = { getElementById: (id) => _els[id] || null };
const pt = (lat, lon, extra) => Object.assign({ lat, lon, ele: null, time: null }, extra || {});
"""
    proc = subprocess.run(
        ["node", "-e", prelude + snippet + body],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_nearest_point_on_segment():
    out = _node(
        """
console.log(JSON.stringify({
  interior: _nearestPointOnSegmentJs(5, 3, 0, 0, 10, 0),
  clampStart: _nearestPointOnSegmentJs(-4, 3, 0, 0, 10, 0),
  clampEnd: _nearestPointOnSegmentJs(14, -2, 0, 0, 10, 0),
  diagonal: _nearestPointOnSegmentJs(0, 10, 0, 0, 10, 10),
  degenerate: _nearestPointOnSegmentJs(4, 5, 1, 1, 1, 1),
}));
"""
    )
    assert out["interior"] == {"x": 5, "y": 0, "t": 0.5, "distance": 3}
    assert out["clampStart"]["t"] == 0 and out["clampStart"]["x"] == 0
    assert out["clampEnd"]["t"] == 1 and out["clampEnd"]["x"] == 10
    assert out["diagonal"] == {"x": 5, "y": 5, "t": 0.5, "distance": 7.0710678118654755}
    assert out["degenerate"]["t"] == 0 and out["degenerate"]["distance"] == 5


def test_undo_redo_roundtrip_and_cap():
    out = _node(
        """
editorSegments = [[pt(1, 1), pt(2, 2), pt(3, 3)]];
editorSegmentOrigins = ["original"];
editorWaypoints = [{ lat: 1, lon: 1, name: "TH", sym: "" }];
editorDraftSeg = [pt(9, 9)];
_els["ed-trim-start"].value = 1;
_editorPushUndo();                       // snapshot BEFORE mutation
editorSegments[0][1].lat = 22;
editorSegmentOrigins[0] = "modified";
editorWaypoints = [];
editorDraftSeg = [];
_els["ed-trim-start"].value = 0;
const afterPush = { undoDisabled: _els["btn-ed-undo"].disabled,
                    redoDisabled: _els["btn-ed-redo"].disabled };
const undone = _editorUndo();
const restored = {
  lat: editorSegments[0][1].lat, origin: editorSegmentOrigins[0],
  wpts: editorWaypoints.length, draft: editorDraftSeg.length,
  trimStart: Number(_els["ed-trim-start"].value),
  undoDisabled: _els["btn-ed-undo"].disabled,
  redoDisabled: _els["btn-ed-redo"].disabled,
};
const redone = _editorRedo();
const reapplied = { lat: editorSegments[0][1].lat, wpts: editorWaypoints.length };
// A fresh push clears redo.
_editorUndo();
_editorPushUndo();
const redoCleared = editorRedoStack.length === 0 && _els["btn-ed-redo"].disabled;
// Cap 50: oldest snapshots drop off.
editorUndoStack = [];
for (let i = 0; i < 60; i++) { editorSegments = [[pt(i, i), pt(i + 1, i + 1)]]; _editorPushUndo(); }
const cap = { len: editorUndoStack.length, oldestLat: editorUndoStack[0].segments[0][0].lat };
console.log(JSON.stringify({ afterPush, undone, restored, redone, reapplied, redoCleared, cap }));
"""
    )
    assert out["afterPush"] == {"undoDisabled": False, "redoDisabled": True}
    assert out["undone"] is True
    assert out["restored"] == {
        "lat": 2, "origin": "original", "wpts": 1, "draft": 1,
        "trimStart": 1, "undoDisabled": True, "redoDisabled": False,
    }
    assert out["redone"] is True
    assert out["reapplied"] == {"lat": 22, "wpts": 0}
    assert out["redoCleared"] is True
    assert out["cap"] == {"len": 50, "oldestLat": 10}


def test_trim_sliders_clamp_not_zero():
    out = _node(
        """
editorSegments = [[pt(0,0),pt(1,1),pt(2,2),pt(3,3),pt(4,4),pt(5,5)]];
_els["ed-trim-start"].value = 2;
_els["ed-trim-end"].value = 1;
syncEditorTrimSliders();                 // preserve
const kept = [Number(_els["ed-trim-start"].value), Number(_els["ed-trim-end"].value)];
editorSegments = [[pt(0,0),pt(1,1),pt(2,2)]];   // shrink: clamp to max 1
syncEditorTrimSliders();
const clamped = [Number(_els["ed-trim-start"].value), Number(_els["ed-trim-end"].value),
                 Number(_els["ed-trim-start"].max)];
syncEditorTrimSliders({ reset: true });  // explicit reset only (merged semantics)
const reset = [Number(_els["ed-trim-start"].value), Number(_els["ed-trim-end"].value)];
_els["ed-trim-start"].value = 1;
syncEditorTrimSliders({ reset: true });
const resetObj = Number(_els["ed-trim-start"].value);
console.log(JSON.stringify({ kept, clamped, reset, resetObj }));
"""
    )
    assert out == {"kept": [2, 1], "clamped": [1, 1, 1], "reset": [0, 0], "resetObj": 0}


def test_reverse_restamps_times_monotonic_preserving_duration():
    out = _node(
        """
const t = (s) => new Date(Date.UTC(2026, 0, 1, 10, 0, s)).toISOString();
const seg = [pt(0,0,{time:t(0)}), pt(0,1,{time:t(10)}),
             pt(0,2,{time:null}), pt(0,3,{time:t(40)})];
const reversed = [[...seg].reverse()];
_restampReversedTimesJs(reversed);
const times = reversed[0].map((p) => Date.parse(p.time));
const noTimes = [[pt(0,0), pt(1,1)]];
_restampReversedTimesJs(noTimes);
console.log(JSON.stringify({
  times, start: Date.parse(t(0)), end: Date.parse(t(40)),
  monotonic: times.every((v, i) => i === 0 || v >= times[i - 1]),
  noTimes: noTimes[0].map((p) => p.time),
}));
"""
    )
    # Mirrored pacing: 40s total, gaps 30 / (filled) / 10 reversed.
    assert out["times"][0] == out["start"] and out["times"][-1] == out["end"]
    assert out["times"][-1] - out["times"][0] == 40000
    assert out["monotonic"] is True
    assert out["noTimes"] == [None, None]


def test_out_and_back_restamps_times_preserving_duration():
    out = _node(
        """
const t = (s) => new Date(Date.UTC(2026, 0, 1, 10, 0, s)).toISOString();
const flat = [pt(0,0,{time:t(0)}), pt(0,1,{time:t(20)}), pt(0,2,{time:t(60)})];
const points = _buildOutAndBackSegmentJs(flat);
const times = points.map((p) => Date.parse(p.time));
console.log(JSON.stringify({
  lons: points.map((p) => p.lon), times,
  start: Date.parse(t(0)), duration: times[times.length - 1] - times[0],
  monotonic: times.every((v, i) => i === 0 || v >= times[i - 1]),
  inputUntouched: flat.map((p) => p.time),
}));
"""
    )
    assert out["lons"] == [0, 1, 2, 1, 0]
    assert out["duration"] == 60000  # total duration preserved
    assert out["times"][0] == out["start"]
    assert out["times"][2] == out["start"] + 30000  # turnaround at half
    assert out["monotonic"] is True


def test_join_draft_onto_segment_endpoints():
    out = _node(
        """
const base = () => [[pt(0,0), pt(0,1), pt(0,2)]];
const lons = (segs) => segs.map((s) => s.map((p) => p.lon));
const append = _joinDraftToSegmentsJs(base(), ["original"], [pt(0,2), pt(0,3), pt(0,4)]);
const prepend = _joinDraftToSegmentsJs(base(), ["original"], [pt(0,-2), pt(0,-1), pt(0,0)]);
const atStart = _joinDraftToSegmentsJs(base(), ["added"], [pt(0,0), pt(0,-1), pt(0,-2)]);
const atEnd = _joinDraftToSegmentsJs(base(), ["original"], [pt(0,4), pt(0,3), pt(0,2)]);
const bridge = _joinDraftToSegmentsJs(
  [[pt(0,0), pt(0,1)], [pt(0,5), pt(0,6)]], ["original", "added"],
  [pt(0,1), pt(0,3), pt(0,5)]);
const loop = _joinDraftToSegmentsJs(base(), ["original"], [pt(0,2), pt(1,1), pt(0,0)]);
const none = _joinDraftToSegmentsJs(base(), ["original"], [pt(5,5), pt(6,6)]);
const src = base();
_joinDraftToSegmentsJs(src, ["original"], [pt(0,2), pt(0,3)]);
console.log(JSON.stringify({
  append: lons(append.segments), appendOrigin: append.origins,
  prepend: lons(prepend.segments),
  atStart: lons(atStart.segments), atStartOrigin: atStart.origins,
  atEnd: lons(atEnd.segments),
  bridge: lons(bridge.segments), bridgeOrigin: bridge.origins,
  loop: loop.segments[0].map((p) => [p.lat, p.lon]),
  none, srcUntouched: lons(src),
}));
"""
    )
    assert out["append"] == [[0, 1, 2, 3, 4]] and out["appendOrigin"] == ["modified"]
    assert out["prepend"] == [[-2, -1, 0, 1, 2]]
    assert out["atStart"] == [[-2, -1, 0, 1, 2]] and out["atStartOrigin"] == ["added"]
    assert out["atEnd"] == [[0, 1, 2, 3, 4]]
    assert out["bridge"] == [[0, 1, 3, 5, 6]] and out["bridgeOrigin"] == ["modified"]
    assert out["loop"] == [[0, 0], [0, 1], [0, 2], [1, 1], [0, 0]]
    assert out["none"] is None
    assert out["srcUntouched"] == [[0, 1, 2]]


def test_insert_delete_vertex_and_min_points_guard():
    out = _node(
        """
editorSegments = [[pt(0,0), pt(0,2), pt(0,4)]];
editorSegmentOrigins = ["original"];
const inserted = _insertEditorVertex(0, 1, pt(0, 1));
const afterInsert = {
  lons: editorSegments[0].map((p) => p.lon),
  selected: editorSelectedVertex, origin: editorSegmentOrigins[0],
  delDisabled: _els["btn-ed-delete-vertex"].disabled,
};
const deleted = _deleteEditorVertex(0, 1);
const afterDelete = {
  lons: editorSegments[0].map((p) => p.lon), selected: editorSelectedVertex,
};
_editorUndo();  // insert restored
const afterUndo = editorSegments[0].map((p) => p.lon);
editorSegments = [[pt(0,0), pt(0,1)]];
editorSelectedVertex = { sIdx: 0, pIdx: 0 };
_updateEditorUndoButtons();
const guard = _deleteEditorVertex(0, 0);
console.log(JSON.stringify({
  inserted, afterInsert, deleted, afterDelete, afterUndo,
  guard, guardLen: editorSegments[0].length, toasts,
  delDisabledAtMin: _els["btn-ed-delete-vertex"].disabled,
}));
"""
    )
    assert out["inserted"] is True
    assert out["afterInsert"] == {
        "lons": [0, 1, 2, 4], "selected": {"sIdx": 0, "pIdx": 1},
        "origin": "modified", "delDisabled": False,
    }
    assert out["deleted"] is True
    assert out["afterDelete"] == {"lons": [0, 2, 4], "selected": {"sIdx": 0, "pIdx": 1}}
    assert out["afterUndo"] == [0, 1, 2, 4]
    assert out["guard"] is False and out["guardLen"] == 2
    assert out["delDisabledAtMin"] is True
    assert any("at least 2 points" in msg for msg, _ in out["toasts"])


def test_editor_toolbar_buttons_and_marker_css():
    for btn in ("btn-ed-undo", "btn-ed-redo", "btn-ed-delete-vertex"):
        assert re.search(rf'id="{btn}"[^>]*disabled', HTML), btn
    marker = re.search(r"\.ed-vertex-marker \{([^}]*)\}", CSS).group(1)
    assert "width: 24px" in marker and "height: 24px" in marker
    assert ".ed-vertex-marker.selected::after" in CSS
    assert ".ed-vertex-marker:focus-visible" in CSS


def test_editor_wiring_source():
    # Undo exposure + keyboard shortcuts, guarded from form fields.
    assert "const EDITOR_UNDO_CAP = 50;" in JS
    assert "window._editorPushUndo = _editorPushUndo;" in JS
    assert "window._editorUndo = _editorUndo;" in JS
    assert "window._editorRedo = _editorRedo;" in JS
    assert 'key === "z"' in JS and "e.shiftKey" in JS and 'key === "y"' in JS
    assert 'tag === "input"' in JS and "isContentEditable" in JS
    assert 'modal.classList.contains("hidden")' in JS
    # Push-before-mutation at every touched op.
    for snippet in (
        'marker.on("dragstart", () => {\n          _editorPushUndo();',
        'm.on("dragstart", () => _editorPushUndo());',
        "if (!editorShiftDrag.moved) _editorPushUndoGuard();",
        "if (pushUndo) _editorPushUndo();",
    ):
        assert snippet in JS, snippet
    # All points get handles (no sampling), focusable + selected class.
    assert "seg.length / 28" not in JS and "pIdx % step" not in JS
    assert "el.tabIndex = 0;" in JS
    assert '"ed-vertex-marker selected"' in JS
    assert 'el.addEventListener("contextmenu"' in JS
    assert "_deleteEditorVertex(sIdx, pIdx)" in JS
    # Line click/tap: Move selects only, Insert Point inserts (05b);
    # snap-on-segment with neighbour exclusion.
    assert '_editorLineTap(e.lngLat, editorMode === "insert")' in JS
    assert "_findEditorSnapPoint(ll, 16, { sIdx, pIdx })" in JS
    assert "e.edgeIdx === exclude.pIdx - 1 || e.edgeIdx === exclude.pIdx" in JS
    assert "bestEndpoint" in JS  # endpoint priority kept
    # Arrow nudge, coarse with Shift.
    assert "_nudgeSelectedEditorVertex(delta[0], delta[1], e.shiftKey)" in JS
    assert "coarse ? 0.0001 : 0.00001" in JS
    # Save with open draft: include/discard/cancel + 1-point warning.
    assert "Include it in the saved trail?" in JS and "Save without the unfinished draft segment?" in JS
    assert "only 1 point and cannot" in JS
    assert "_finishEditorDraftSegment(); // pushes undo; auto-joins" in JS
    assert "onclick=" not in JS and "onclick=" not in HTML


def test_editor_multi_segment_center_cut_trim_and_bulk_range():
    import json
    import subprocess

    pure = JS.split("/* editor-segment-pure:start", 1)[1].split("/* editor-segment-pure:end */", 1)[0]
    pure = pure[pure.index("\n") + 1 :]
    script = pure + r"""
// 1) 170-segment contiguous stitched trail (~2,295 pts, MTB 2-like)
const segs170 = [];
const orig170 = [];
let x = -111.90;
for (let s = 0; s < 170; s++) {
  const seg = [];
  for (let i = 0; i < 14; i++) {
    const lon = Number((x + i * 0.0001).toFixed(6));
    seg.push({ lat: 33.50, lon, ele: 400 + s * 2 + i * 0.5, time: null });
  }
  x = seg[seg.length - 1].lon;
  segs170.push(seg);
  orig170.push("original");
}
// Cut from middle of seg 23 (index 22) to middle of seg 85 (index 84), clicked in reverse order!
const ptA = segs170[84][6];
const ptB = segs170[22][5];
const locA = _nearestFlattenedLocationJs(segs170, ptA.lat, ptA.lon + 0.00005);
const locB = _nearestFlattenedLocationJs(segs170, ptB.lat, ptB.lon + 0.00005);
const extracted170 = _extractCenterRangeJs(segs170, orig170, locA, locB, 60);

// 2) Trim start & trim end on middle segments of a 5-segment trail
const segs5 = segs170.slice(0, 5);
const orig5 = orig170.slice(0, 5);
const midLocStart = _nearestFlattenedLocationJs(segs5, segs5[2][4].lat, segs5[2][4].lon);
const trimmedStart = _trimAcrossSegmentsJs(segs5, orig5, "start", midLocStart);
const midLocEnd = _nearestFlattenedLocationJs(segs5, segs5[3][8].lat, segs5[3][8].lon);
const trimmedEnd = _trimAcrossSegmentsJs(segs5, orig5, "end", midLocEnd);

// 3) Single-segment center extraction with interpolated endpoints
const seg1 = [[
  { lat: 33.50, lon: -111.9000, ele: 100, time: null },
  { lat: 33.50, lon: -111.8900, ele: 200, time: null },
  { lat: 33.50, lon: -111.8800, ele: 300, time: null },
]];
const l1 = _nearestFlattenedLocationJs(seg1, 33.50, -111.8950);
const l2 = _nearestFlattenedLocationJs(seg1, 33.50, -111.8850);
const extracted1 = _extractCenterRangeJs(seg1, ["original"], l1, l2, 60);

// 4) Disconnected segments with a ~300m gap inside the kept range -> gap preserved & disclosed!
const gapSegs = [
  [
    { lat: 33.50, lon: -111.900, ele: 100, time: null },
    { lat: 33.50, lon: -111.898, ele: 110, time: null },
    { lat: 33.50, lon: -111.896, ele: 120, time: null },
  ],
  [
    { lat: 33.50, lon: -111.892, ele: 130, time: null }, // ~370m east gap!
    { lat: 33.50, lon: -111.890, ele: 140, time: null },
    { lat: 33.50, lon: -111.888, ele: 150, time: null },
  ],
];
const gA = _nearestFlattenedLocationJs(gapSegs, 33.50, -111.899);
const gB = _nearestFlattenedLocationJs(gapSegs, 33.50, -111.889);
const extractedGap = _extractCenterRangeJs(gapSegs, ["original", "original"], gA, gB, 60);

// 5) Bulk segment range delete and keep-only
const trims170 = segs170.map(() => ({ start: 0, end: 0 }));
const delRange = _bulkSegmentRangeOpJs(segs170, orig170, trims170, 1, 22, "delete");
const keepRange = _bulkSegmentRangeOpJs(segs170, orig170, trims170, 23, 85, "keep");
const delAllGuard = _bulkSegmentRangeOpJs(segs170, orig170, trims170, 1, 170, "delete");

console.log(JSON.stringify({
  extracted170: {
    segCount: extracted170.segments.length,
    keptPoints: extracted170.keptPoints,
    removedPoints: extracted170.removedPoints,
    gapCount: extracted170.gapCount,
    firstLon: extracted170.segments[0][0].lon,
    lastLon: extracted170.segments[0][extracted170.segments[0].length - 1].lon,
  },
  trimmedStartPts: trimmedStart.keptPoints,
  trimmedEndPts: trimmedEnd.keptPoints,
  extracted1: {
    pts: extracted1.segments[0],
    keptKm: Number(extracted1.keptKm.toFixed(3)),
  },
  extractedGap: {
    segCount: extractedGap.segments.length,
    gapCount: extractedGap.gapCount,
    maxGapM: extractedGap.maxGapM,
  },
  delRange: { kept: delRange.keptCount, removed: delRange.removedCount },
  keepRange: { kept: keepRange.keptCount, removed: keepRange.removedCount },
  delAllGuard,
}));
"""
    proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    # 170-segment contiguous extraction stitches cleanly into 1 coherent track without gaps
    assert out["extracted170"]["segCount"] == 1
    assert out["extracted170"]["gapCount"] == 0
    assert out["extracted170"]["keptPoints"] > 700
    assert out["extracted170"]["removedPoints"] > 1400
    # Middle-segment trim start & trim end both work
    assert 20 <= out["trimmedStartPts"] < 65
    assert 35 <= out["trimmedEndPts"] < 65
    # Single-segment interpolated endpoints
    pts1 = out["extracted1"]["pts"]
    assert len(pts1) == 3
    assert abs(pts1[0]["lon"] - (-111.895)) < 1e-5
    assert abs(pts1[0]["ele"] - 150.0) < 0.2
    assert abs(pts1[2]["lon"] - (-111.885)) < 1e-5
    assert abs(pts1[2]["ele"] - 250.0) < 0.2
    # Disconnected gap > 60m preserved as 2 separate segments and disclosed
    assert out["extractedGap"]["segCount"] == 2
    assert out["extractedGap"]["gapCount"] == 1
    assert out["extractedGap"]["maxGapM"] > 300
    # Bulk segment range delete / keep-only
    assert out["delRange"] == {"kept": 148, "removed": 22}
    assert out["keepRange"] == {"kept": 63, "removed": 107}
    assert out["delAllGuard"] is None
    # HTML wiring present
    for eid in (
        "btn-ed-extract-center",
        "ed-center-preview-bar",
        "btn-ed-center-apply",
        "ed-seg-range-from",
        "ed-seg-range-to",
        "btn-ed-seg-range-del",
        "btn-ed-seg-range-keep",
    ):
        assert f'id="{eid}"' in HTML, eid
