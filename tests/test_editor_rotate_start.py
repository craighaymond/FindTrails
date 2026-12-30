"""Loop-start rotation (issue #11 P1: rotate loop start to parking spot).

Pure JS `_rotateLoopStartJs` is node-extracted between the
editor-segment-pure markers, same pattern as test_editor_segment.py.
Contract: closed loop only, direction preserved, distance/gain
unchanged, exact rotated sequence, timestamps restamped monotonic
with original start + duration, HR carried, disconnected/open routes
refused with a reason (never silently bridged).
"""
from __future__ import annotations

import json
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


LOOP_JS = """
const mk = (lat, lon, ele, t, hr) => ({
  lat, lon, ele, hr,
  time: new Date(Date.UTC(2026, 5, 1, 15, 0, 0) + t * 1000).toISOString(),
});
// Square loop, SW start, closing duplicate at the end.
const loop = [
  mk(33.40, -111.90, 300, 0, 100),
  mk(33.41, -111.90, 400, 60, 110),
  mk(33.41, -111.89, 350, 120, 120),
  mk(33.40, -111.89, 320, 180, 105),
  mk(33.40, -111.90, 300, 240, 100),
];
"""


def test_rotate_to_edge_midpoint_exact_sequence():
    out = _node_probe(LOOP_JS + """
const r = _rotateLoopStartJs([loop], ["original"], 33.41, -111.895);
console.log(JSON.stringify({
  seq: r.segments[0].map((p) => [p.lat, p.lon, p.ele, p.hr]),
  times: r.segments[0].map((p) => p.time),
  distDeltaM: r.distanceDeltaM, gainDeltaM: r.gainDeltaM,
  origins: r.origins,
}));
""")
    assert out["seq"] == [
        [33.41, -111.895, 375, 120],   # interpolated start (HR nearer vertex)
        [33.41, -111.89, 350, 120],
        [33.40, -111.89, 320, 105],
        [33.40, -111.90, 300, 100],
        [33.41, -111.90, 400, 110],
        [33.41, -111.895, 375, 120],   # closes at the new start
    ]
    assert out["distDeltaM"] == 0 and out["gainDeltaM"] == 0
    assert out["origins"] == ["modified"]
    times = out["times"]
    assert times[0] == "2026-06-01T15:00:00.000Z"   # original start kept
    assert times[-1] == "2026-06-01T15:04:00.000Z"  # duration kept
    assert times == sorted(times) and len(set(times)) == len(times)


def test_rotate_to_vertex_and_closing_edge():
    out = _node_probe(LOOP_JS + """
const atVertex = _rotateLoopStartJs([loop], ["original"], 33.40, -111.89);
const closingEdge = _rotateLoopStartJs([loop], ["original"], 33.40, -111.895);
console.log(JSON.stringify({
  vertex: atVertex.segments[0].map((p) => [p.lat, p.lon]),
  closing: closingEdge.segments[0].map((p) => [p.lat, p.lon]),
  vertexDelta: [atVertex.distanceDeltaM, atVertex.gainDeltaM],
  closingDelta: [closingEdge.distanceDeltaM, closingEdge.gainDeltaM],
}));
""")
    assert out["vertex"][0] == [33.40, -111.89]
    assert out["vertex"][-1] == [33.40, -111.89]
    assert len(out["vertex"]) == 5  # no duplicated vertex mid-sequence
    assert out["closing"][0] == [33.40, -111.895]
    assert out["closing"][-1] == [33.40, -111.895]
    assert out["vertexDelta"] == [0, 0]
    assert out["closingDelta"] == [0, 0]


def test_rotate_multi_segment_contiguous_loop():
    out = _node_probe(LOOP_JS + """
// Same loop split across two segments sharing the joint vertex.
const r = _rotateLoopStartJs(
  [loop.slice(0, 3), loop.slice(2)], ["original", "original"], 33.41, -111.90);
console.log(JSON.stringify({
  error: r.error || null,
  seq: r.segments ? r.segments[0].map((p) => [p.lat, p.lon]) : null,
  segCount: r.segments ? r.segments.length : null,
}));
""")
    assert out["error"] is None
    assert out["segCount"] == 1
    assert out["seq"][0] == [33.41, -111.90]
    assert out["seq"][-1] == [33.41, -111.90]


def test_rotate_refuses_open_and_disconnected():
    out = _node_probe(LOOP_JS + """
const open = _rotateLoopStartJs([loop.slice(0, 4)], ["original"], 33.41, -111.89);
const far = loop.map((p) => ({ ...p, lat: p.lat + 0.05 }));
const disc = _rotateLoopStartJs([loop, far], ["original", "original"], 33.41, -111.89);
console.log(JSON.stringify({ open: open.error, disc: disc.error }));
""")
    assert "Not a closed loop" in out["open"]
    assert "apart" in out["disc"]


def test_rotate_direction_preserved_not_reversed():
    out = _node_probe(LOOP_JS + """
const r = _rotateLoopStartJs([loop], ["original"], 33.405, -111.90);
const seq = r.segments[0].map((p) => [p.lat, p.lon]);
// Original cyclic order of vertices must appear in the same order.
const verts = [[33.40,-111.90],[33.41,-111.90],[33.41,-111.89],[33.40,-111.89]];
const idx = verts.map((v) => seq.findIndex((p) => p[0] === v[0] && p[1] === v[1]));
console.log(JSON.stringify({ seq, idx }));
""")
    # Starting on the west edge going north: NW, NE, SE, SW in order.
    assert out["seq"][1] == [33.41, -111.90]   # next vertex is NW (northbound)
    assert out["seq"][2] == [33.41, -111.89]


def test_rotate_ui_wiring_present():
    assert 'id="btn-ed-rotate-start"' in HTML
    assert "Rotate Start" in HTML
    assert "_applyRotateLoopStart" in JS
    assert "editorRotateArmed" in JS
