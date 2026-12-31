"""Planned routes: Edit GPX alongside Edit Route + merge connected.

Saved Route Builder plans (source=planned_trip) must offer both
Edit Route (Route Builder) and Edit GPX (saved combined GPX directly
in the editor, no rebuild), and the editor must join contiguous
segments into one singular route without bridging disconnected gaps.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")


def _node_probe(body: str) -> dict:
    start = JS.index("/* editor-segment-pure:start")
    end = JS.index("/* editor-segment-pure:end */")
    proc = subprocess.run(["node", "-e", JS[start:end] + body],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _seg(lat0, lon0, n, dlat=0.001, dlon=0.0005, ele0=400):
    return [{"lat": lat0 + i * dlat, "lon": lon0 + i * dlon,
             "ele": ele0 + i * 5, "hr": 120 + i} for i in range(n)]


def test_merge_connected_contiguous_seam_and_disconnected():
    a = _seg(33.52, -111.97, 10)
    b = _seg(a[-1]["lat"], a[-1]["lon"], 10)  # shares seam point exactly
    c = _seg(b[-1]["lat"] + 0.0001, b[-1]["lon"], 8)  # ~11 m gap: joins
    d = _seg(33.60, -111.90, 6)  # disconnected: stays separate
    segments = [a, b, c, d]
    out = _node_probe(
        f"const segments = {json.dumps(segments)};"
        "console.log(JSON.stringify(_mergeConnectedSegmentsJs(segments)));")
    assert out["segmentsBefore"] == 4
    assert out["segmentsAfter"] == 2, out
    assert out["groups"] == [[0, 1, 2], [3]]
    # Seam duplicate emitted once; near gap point kept; exact sequence.
    merged = out["segments"][0]
    assert len(merged) == len(a) + len(b) - 1 + len(c)
    assert merged[0] == a[0] and merged[-1] == c[-1]
    assert out["segments"][1] == d  # disconnected untouched exact
    assert len(out["gaps"]) == 1 and out["gaps"][0]["gapM"] > 1000
    # HR/ele carried on kept points.
    assert merged[5]["hr"] == a[5]["hr"]


def test_merge_connected_long_route_not_capped():
    # Three 220-pt contiguous segments: joining after per-segment
    # downsampling must not collapse the route to a 500-pt cap.
    segs = []
    lat, lon = 33.52, -111.97
    for _ in range(3):
        seg = _seg(lat, lon, 220, dlat=0.0001, dlon=0.00005)
        segs.append(seg)
        lat, lon = seg[-1]["lat"], seg[-1]["lon"]
    out = _node_probe(
        f"const segments = {json.dumps(segs)};"
        "const r = _mergeConnectedSegmentsJs(segments);"
        "console.log(JSON.stringify({after: r.segmentsAfter,"
        " pts: r.pointsAfter, len: r.segments[0].length}));")
    assert out["after"] == 1
    assert out["pts"] == out["len"] == 220 * 3 - 2


def test_merge_connected_no_bridge_when_all_disconnected():
    segments = [_seg(33.52, -111.97, 5), _seg(33.60, -111.90, 5),
                _seg(33.70, -111.80, 5)]
    out = _node_probe(
        f"const segments = {json.dumps(segments)};"
        "console.log(JSON.stringify(_mergeConnectedSegmentsJs(segments)));")
    assert out["segmentsAfter"] == 3
    assert len(out["gaps"]) == 2
    assert out["segments"] == segments


def test_planned_route_edit_gpx_wiring():
    # Row + inspector both offer Edit Route AND Edit GPX; Edit GPX uses
    # the direct editor action (saved GPX, no save-combined rebuild).
    assert JS.count("Edit Route") >= 2
    assert JS.count("Edit GPX") >= 2
    assert "no rebuild from the plan" in JS
    assert 'data-action="open-editor"' in JS
    assert 'data-action="open-trip-builder"' in JS
    # Merge-connected button + handler + preview/confirm + one undo.
    assert 'id="btn-ed-merge-connected"' in HTML
    assert "Merge connected into one route" in HTML
    for needle in ("_mergeConnectedSegmentsJs", "_mergeConnectedIntoOneRoute",
                   "never bridged", "One Undo restores",
                   "mergeConnectedSegments:"):
        assert needle in JS, needle
    # Save semantics: planned-route warning + Save As recommendation,
    # editable payload carries source for the editor to warn with.
    assert "Save As keeps the Route Builder plan intact" in JS
    assert "regenerates the combined GPX" in JS
    assert '"source": trail.get("source")' in MAIN
