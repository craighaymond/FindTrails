"""Box-select + Optimize points (selected-range point reduction).

Pure optimizer is node-extracted between the editor-segment-pure
markers; UI wiring asserted from source; real drag/box/apply/undo is
covered by the P0 UX harness scenario 14.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")


def _node_probe(body: str) -> dict:
    start = JS.index("/* editor-segment-pure:start")
    end = JS.index("/* editor-segment-pure:end */")
    proc = subprocess.run(
        ["node", "-e", JS[start:end] + body],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_optimize_straight_line_tens_of_points_to_two():
    out = _node_probe(
        """
const pts = [];
for (let i = 0; i < 60; i++) pts.push({
  lat: 33 + i * 0.001, lon: -111 + i * 0.0006, ele: 300 + i,
  time: new Date(Date.UTC(2026, 0, 1, 10, 0, i * 30)).toISOString(),
  hr: 120 + i,
});
const sug = _optimizePointsJs(pts, 999);
const two = _optimizePointsJs(pts, 2);
console.log(JSON.stringify({
  suggested: sug.suggested,
  indices: two.indices,
  endpointsSame: two.points[0] === pts[0] && two.points[1] === pts[59],
  hrKept: [two.points[0].hr, two.points[1].hr],
  maxDev: two.maxDeviationM,
  distDeltaM: (two.afterKm - two.beforeKm) * 1000,
}));
"""
    )
    assert out["suggested"] == 2
    assert out["indices"] == [0, 59]
    assert out["endpointsSame"] is True
    assert out["hrKept"] == [120, 179]
    assert out["maxDev"] < 0.5
    assert abs(out["distDeltaM"]) < 1


def test_optimize_curved_excessive_points_error_bounded():
    out = _node_probe(
        """
const pts = [];
for (let i = 0; i <= 200; i++) {
  pts.push({ lat: 33 + Math.sin(i / 200 * Math.PI * 2) * 0.01,
             lon: -111 + i * 0.0005, ele: 300 + Math.round(Math.sin(i / 9) * 20) });
}
const sug = _optimizePointsJs(pts, 999);
const atSug = _optimizePointsJs(pts, sug.suggested);
const ten = _optimizePointsJs(pts, 10);
console.log(JSON.stringify({
  suggested: sug.suggested, total: pts.length,
  devAtSuggested: atSug.maxDeviationM,
  tenIndices: ten.indices, tenDev: ten.maxDeviationM,
  gainBefore: ten.beforeGainM, gainAfter: ten.afterGainM,
}));
"""
    )
    assert 2 < out["suggested"] < out["total"] // 2
    assert out["devAtSuggested"] <= 3.01  # suggested tolerance bound
    assert out["tenIndices"][0] == 0 and out["tenIndices"][-1] == 200
    assert len(out["tenIndices"]) == 10
    assert out["tenDev"] > out["devAtSuggested"]


def test_optimize_target_clamped_and_nested():
    out = _node_probe(
        """
const pts = [];
for (let i = 0; i <= 80; i++) {
  pts.push({ lat: 33 + Math.sin(i / 80 * Math.PI) * 0.008,
             lon: -111 + i * 0.001, ele: null });
}
const few = _optimizePointsJs(pts, 5).indices;
const more = _optimizePointsJs(pts, 12).indices;
console.log(JSON.stringify({
  few, more,
  nested: few.every((i) => more.includes(i)),
  clampLow: _optimizePointsJs(pts, 1).indices.length,
  clampHigh: _optimizePointsJs(pts, 9999).indices.length,
}));
"""
    )
    assert out["nested"] is True
    assert out["clampLow"] == 2
    assert out["clampHigh"] == 81


def test_optimize_ui_wiring():
    assert 'data-mode="box-select"' in HTML
    assert 'id="btn-ed-optimize-points"' in HTML
    assert 'id="ed-optimize-target"' in HTML
    assert 'id="ed-optimize-preview"' in HTML
    assert "ed-optimize-glow" in CSS
    assert "multi-selected" in CSS
    # Glowing button only when >2 selected; apply only selected range.
    assert "count > 2" in JS
    assert "...seg.slice(0, sel.start)" in JS
    assert "...seg.slice(sel.end + 1)" in JS
    assert "kept points keep ele/time/HR exactly" in JS
