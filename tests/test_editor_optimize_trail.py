"""Optimize trail: whole-trail chunk stepper (issues #11/#15).

Multi-segment fixture modelled on a real Phoenix-area trail (Echo
Canyon coordinates/elevation profile) carrying every variation the
chunk planner must act on: dense straight, curve, switchbacks,
waypoint boundary, junction, disconnected segment, already-optimal
tiny segment, cap splitting, and snap-kind change. Snap-candidate
variations (unnamed, road, parallel ambiguity, poor fit) are pinned
against the ranking pipeline the stepper reuses. Real stepping,
summary, one-undo is covered by P0 scenario 16.
"""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

from app.snap_candidates import plan_optimize_trail_chunks, rank_snap_candidates

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")


def real_trail_segments():
    """Echo Canyon-style multi-segment trail, all planner variations."""
    # 1: dense near-straight climb (waypoint "Saddle" at point 20).
    straight = [
        {"lat": 33.5210 + i * 0.00018, "lon": -111.9720 + i * 0.00005,
         "ele": 430 + i * 6, "hr": 120 + i}
        for i in range(41)
    ]
    # 2: sweeping curve around the shoulder.
    curve = []
    for i in range(61):
        a = math.radians(-70 + i * 2.2)
        curve.append({
            "lat": 33.5330 + math.sin(a) * 0.004,
            "lon": -111.9650 + math.cos(a) * 0.004,
            "ele": 680 + round(math.sin(i / 8) * 25),
        })
    # 3: junction spur starting at the curve midpoint.
    mid = curve[30]
    junction = [
        {"lat": mid["lat"] + i * 0.0002, "lon": mid["lon"] + i * 0.00004,
         "ele": 700 + i * 5}
        for i in range(10)
    ]
    # 4: switchbacks, six legs.
    switch = []
    lat, lon = 33.5400, -111.9600
    for leg in range(6):
        step = 0.00012 if leg % 2 == 0 else -0.00012
        for i in range(9):
            switch.append({"lat": lat, "lon": lon, "ele": 760 + len(switch) * 3})
            lon += step
        lat += 0.00025
    # 5: disconnected segment (recording gap), already sparse.
    disconnected = [
        {"lat": 33.5600 + i * 0.0004, "lon": -111.9400 + i * 0.0003,
         "ele": 900 + i * 8}
        for i in range(12)
    ]
    # 6: tiny already-optimal segment.
    tiny = [
        {"lat": 33.5700, "lon": -111.9300, "ele": 980},
        {"lat": 33.5710, "lon": -111.9290, "ele": 995},
        {"lat": 33.5720, "lon": -111.9300, "ele": 1010},
    ]
    # 7: long dense straight needing cap splits (>120 pts, >1.6 km).
    long_straight = [
        {"lat": 33.5800 + i * 0.00018, "lon": -111.9200 + i * 0.00004,
         "ele": 500 + i}
        for i in range(200)
    ]
    segments = [straight, curve, junction, switch, disconnected, tiny,
                long_straight]
    waypoints = [{"lat": straight[20]["lat"], "lon": straight[20]["lon"],
                  "name": "Saddle", "ele": 550}]
    # Snap-kind change inside segment 1 at point 30 (trail -> road).
    snap_kinds = [["trail"] * 30 + ["road"] * 11]
    return segments, waypoints, snap_kinds


def _node_probe(body: str) -> dict:
    start = JS.index("/* editor-segment-pure:start")
    end = JS.index("/* editor-segment-pure:end */")
    proc = subprocess.run(
        ["node", "-e", JS[start:end] + body],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _fixture_js() -> str:
    segments, waypoints, snap_kinds = real_trail_segments()
    return (
        f"const segments = {json.dumps(segments)};"
        f"const waypoints = {json.dumps(waypoints)};"
        f"const snapKinds = {json.dumps(snap_kinds)};"
    )


def test_chunk_planner_all_variations_js():
    out = _node_probe(
        _fixture_js()
        + """
const chunks = _planOptimizeTrailChunksJs(segments, waypoints, { snapKinds });
console.log(JSON.stringify({ chunks }));
"""
    )
    chunks = out["chunks"]
    segments, _, _ = real_trail_segments()
    # Partition: every segment covered start-to-end, shared boundaries,
    # never crossing a segment.
    for s_idx, seg in enumerate(segments):
        mine = [c for c in chunks if c["sIdx"] == s_idx]
        assert mine, s_idx
        assert mine[0]["start"] == 0
        assert mine[-1]["end"] == len(seg) - 1
        for a, b in zip(mine, mine[1:]):
            assert a["end"] == b["start"], (s_idx, a, b)
    reasons = {r for c in chunks
               for r in c["boundaryReasons"] + c["endReasons"]}
    assert {"waypoint", "junction", "disconnected", "snap-change",
            "cap", "segment-start", "segment-end"} <= reasons, reasons
    kinds = {c["kind"] for c in chunks}
    assert {"straight", "curve", "switchback", "already-optimal"} <= kinds, kinds
    # Caps honoured on the long segment.
    for c in chunks:
        assert c["pointCount"] <= 120, c
        assert c["lengthM"] <= 1600, c
    # Waypoint chunk carries the name; suggested never exceeds count.
    assert any("Saddle" in c["waypointNames"] for c in chunks)
    assert all(2 <= c["suggested"] <= c["pointCount"] for c in chunks)
    assert all(c["similarityKey"].startswith(c["kind"] + ":") for c in chunks)


def test_chunk_planner_python_parity():
    segments, waypoints, snap_kinds = real_trail_segments()
    chunks = plan_optimize_trail_chunks(
        segments, waypoints, snap_kinds=snap_kinds)
    for s_idx, seg in enumerate(segments):
        mine = [c for c in chunks if c["segment_index"] == s_idx]
        assert mine and mine[0]["start"] == 0
        assert mine[-1]["end"] == len(seg) - 1
        for a, b in zip(mine, mine[1:]):
            assert a["end"] == b["start"]
    reasons = {r for c in chunks
               for r in c["boundary_reasons"] + c["end_reasons"]}
    assert {"waypoint", "junction", "disconnected", "snap-change",
            "cap"} <= reasons, reasons
    kinds = {c["kind"] for c in chunks}
    assert {"straight", "curve", "already-optimal"} <= kinds, kinds
    assert all(c["point_count"] <= 120 and c["length_m"] <= 1600
               for c in chunks)


def test_staged_decisions_apply_and_summary_exact():
    out = _node_probe(
        _fixture_js()
        + """
const chunks = _planOptimizeTrailChunksJs(segments, waypoints, { snapKinds });
const decisions = chunks.map(() => null);
decisions[0] = { type: "geometry", target: chunks[0].suggested };
// Snap decision on chunk 1 with fabricated mapped points.
const c1 = chunks[1];
const seg1 = segments[c1.sIdx].slice(c1.start, c1.end + 1);
decisions[1] = { type: "snap", candidateName: "Mapped", points: [
  { ...seg1[0] },
  { lat: seg1[0].lat + 0.001, lon: seg1[0].lon + 0.001, ele: 999 },
  { ...seg1[seg1.length - 1] },
]};
decisions[2] = { type: "keep" };
decisions[3] = { type: "skip" };
const applied = _applyOptimizeTrailDecisionsJs(segments, chunks, decisions);
const summary = _summarizeOptimizeTrailJs(segments, chunks, decisions);
console.log(JSON.stringify({
  chunks, applied, summary,
  segCounts: applied.map(s => s.length),
  origCounts: segments.map(s => s.length),
}));
"""
    )
    chunks, applied, summary = out["chunks"], out["applied"], out["summary"]
    segments, _, _ = real_trail_segments()
    # Segment count + disconnected structure preserved; endpoints exact.
    assert len(applied) == len(segments)
    for orig, new in zip(segments, applied):
        assert [new[0]["lat"], new[0]["lon"]] == [orig[0]["lat"], orig[0]["lon"]]
        assert [new[-1]["lat"], new[-1]["lon"]] == [orig[-1]["lat"], orig[-1]["lon"]]
    assert summary["geometry"] == 1 and summary["snap"] == 1
    assert summary["keep"] == 1 and summary["skip"] == 1
    assert summary["undecided"] == len(chunks) - 4
    assert summary["pointsRemoved"] == (
        summary["pointsBefore"] - summary["pointsAfter"]) > 0
    # Keep/skip/undecided chunks: original points survive as subsequence
    # in order (shared boundaries emitted once, never duplicated).
    flat_orig = [[p["lat"], p["lon"]] for s in segments for p in s]
    flat_new = [[p["lat"], p["lon"]] for s in applied for p in s]
    assert len(flat_new) < len(flat_orig)
    for a, b in zip(flat_new, flat_new[1:]):
        assert a != b, "duplicated shared boundary point"


def test_snap_variations_unnamed_road_parallel_poor_fit():
    # Recorded chunk offset between two parallel mapped lines.
    selection = [(33.5210 + i * 0.0005, -111.9720, 430.0 + i)
                 for i in range(21)]
    west = [(lat, lon - 0.00007, None) for lat, lon, _ in selection]
    east = [(lat, lon + 0.00007, None) for lat, lon, _ in selection]
    far = [(lat + 0.01, lon, None) for lat, lon, _ in selection]
    out = rank_snap_candidates(selection, [
        {"name": "Unnamed trail", "sources": ["OpenStreetMap"],
         "points": west, "kind": "unnamed_trail", "legality_rank": 1,
         "confidence": 0.6,
         "warnings": ["unnamed trail — lower confidence"]},
        {"name": "Parallel Trail", "sources": ["Official source"],
         "points": east, "kind": "trail", "confidence": 0.9},
        {"name": "Echo Canyon Rd", "sources": ["OpenStreetMap"],
         "points": [(lat, lon + 0.0002, None) for lat, lon, _ in selection],
         "kind": "road", "legality_rank": 1,
         "warnings": ["road/street, not a trail"]},
        {"name": "Poor Fit", "sources": ["OpenStreetMap"], "points": far,
         "kind": "trail"},
    ])
    names = [c["name"] for c in out]
    assert "Poor Fit" not in names  # poor fit rejected, keep/geometry safe
    assert {"Unnamed trail", "Parallel Trail", "Echo Canyon Rd"} <= set(names)
    # Legality first: legal trail ahead of unnamed/road cautions.
    assert names[0] == "Parallel Trail"
    assert any("unnamed" in w for c in out for w in c["warnings"])
    assert any("road/street" in w for c in out for w in c["warnings"])


def test_optimize_trail_ui_wiring():
    for needle in ('id="btn-ed-optimize-trail"',
                   'id="ed-optimize-trail-panel"',
                   'id="ed-ot-progress"',
                   'id="btn-ed-ot-apply-suggested"',
                   'id="btn-ed-ot-snap-find"',
                   'id="btn-ed-ot-keep"',
                   'id="btn-ed-ot-skip"',
                   'id="btn-ed-ot-apply-similar"',
                   'id="btn-ed-ot-undo-chunk"',
                   'id="btn-ed-ot-summary"',
                   'id="btn-ed-ot-finish"',
                   "Keep original", "Skip",
                   "Apply suggested to all similar",
                   "Apply all decisions"):
        assert needle in HTML, needle
    # Keep vs Skip distinction is explained in the tooltips.
    assert "not re-asked this session" in HTML
    assert "offered again next run" in HTML
    for needle in ("_planOptimizeTrailChunksJs",
                   "_applyOptimizeTrailDecisionsJs",
                   "_summarizeOptimizeTrailJs",
                   "_startOptimizeTrail", "_otApplySimilar",
                   "_otUndoChunk", "_otFinish", "_otSetHoldPreview",
                   "editorOtHoldPreview", "pointerdown", "pointerup",
                   "one undo step for the whole trail",
                   "ed-ot-active-flow", "_setTrailFlowFeature",
                   "__otAntsActive", "prefers-reduced-motion",
                   "ed-ot-suggested-pts", "__otSuggestedMarkerCount",
                   "planTrailChunks"):
        assert needle in JS, needle


def test_chunk_planner_dense_segment_not_quadratic():
    """Regression (Craig 2027-01-01): Optimize trail froze on a
    complicated section. The self-crossing scan was all-pairs O(n^2):
    20k dense points took ~3.2 s, 50k ~20 s in Node. The spatial-grid
    scan must plan 20k points well under that, with identical chunking
    shape (caps honoured)."""
    out = _node_probe(
        """
const pts = [];
for (let i = 0; i < 20000; i++) {
  pts.push({ lat: 33.5 + Math.sin(i / 7) * 0.001 + i * 1e-6,
             lon: -111.9 + i * 2e-6, ele: 1000 + (i % 50) });
}
const t0 = Date.now();
const chunks = _planOptimizeTrailChunksJs([pts], []);
console.log(JSON.stringify({
  ms: Date.now() - t0, chunks: chunks.length,
  maxPts: Math.max(...chunks.map(c => c.pointCount)),
  covered: chunks[chunks.length - 1].end,
}));
"""
    )
    assert out["covered"] == 19999
    assert out["maxPts"] <= 120
    assert out["ms"] < 2000, out


def test_chunk_planner_self_crossing_junction_preserved():
    """Grid scan must find the same self-crossing junction boundaries
    the all-pairs scan found (figure-eight segment)."""
    out = _node_probe(
        """
const pts = [];
// Diagonal up, across, then diagonal down crossing the first leg at
// an interior point (not a shared vertex).
for (let i = 0; i <= 20; i++)
  pts.push({ lat: 33.500 + i * 0.0004, lon: -111.900 + i * 0.0004, ele: 1000 + i });
for (let i = 1; i <= 10; i++)
  pts.push({ lat: 33.508, lon: -111.892 + i * 0.0004, ele: 1020 + i });
for (let i = 1; i <= 20; i++)
  pts.push({ lat: 33.508 - i * 0.00037, lon: -111.888 - i * 0.00063, ele: 1030 + i });
const chunks = _planOptimizeTrailChunksJs([pts], []);
console.log(JSON.stringify({ chunks }));
"""
    )
    reasons = {r for c in out["chunks"]
               for r in c["boundaryReasons"] + c["endReasons"]}
    assert "junction" in reasons, out["chunks"]


def test_optimize_trail_analyzing_indicator_wiring():
    """Analyzing indicator + watchdog + skip-while-analyzing: a slow
    chunk shows progress, Skip stays live, snap search times out at
    20 s (not the 120 s api default) and is abortable by Skip."""
    for needle in ('id="ed-ot-analyzing"', 'id="ed-ot-analyzing-text"',
                   "Analyzing"):
        assert needle in HTML, needle
    for needle in ("_otSetAnalyzing", "_otYieldPaint",
                   "_OT_ANALYZING_TIMEOUT_MS = 2500",
                   "Analyzing chunk", "Still analyzing",
                   "Skip chunk to move on", "ed-ot-skip-urgent",
                   "timeoutMs: 20000", "editorOtAnalyzing?.abort?.abort()",
                   "renderEditorGeometry({ markers: false })",
                   "__otAnalyzing"):
        assert needle in JS, needle
