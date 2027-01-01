"""Optimization fidelity score (issues #11/#15).

Headline 0-100 per chunk/range and whole trail, with geometry / snap /
preservation / reduction / risk breakdown. Warnings are never hidden
and poor fits cap the headline. JS pure functions and the Python
mirror must agree; scoring must be monotonic in deviation.
"""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

from app.snap_candidates import (
    optimization_fidelity,
    trail_optimization_fidelity,
)

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")


def straight(n=41):
    return [{"lat": 33.5210 + i * 0.00018, "lon": -111.9720 + i * 0.00005,
             "ele": 430 + i * 6, "hr": 120 + i,
             "time": f"2026-12-30T10:{i:02d}:00Z"} for i in range(n)]


def curve(n=61):
    pts = []
    for i in range(n):
        a = math.radians(-70 + i * 2.2)
        pts.append({"lat": 33.5330 + math.sin(a) * 0.004,
                    "lon": -111.9650 + math.cos(a) * 0.004,
                    "ele": 680 + round(math.sin(i / 8) * 25)})
    return pts


def offset(pts, dlon):
    return [dict(p, lon=p["lon"] + dlon) for p in pts]


def _node_probe(body: str) -> dict:
    start = JS.index("/* editor-segment-pure:start")
    end = JS.index("/* editor-segment-pure:end */")
    proc = subprocess.run(["node", "-e", JS[start:end] + body],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_keep_original_is_perfect_fidelity_zero_reduction():
    pts = curve()
    f = optimization_fidelity(pts, pts, mode="keep")
    assert f["score"] == 100 and f["grade"] == "Excellent"
    assert f["reduction"]["removed"] == 0
    assert f["geometry"]["max_deviation_m"] == 0
    assert f["preservation"]["endpoints_preserved"] is True


def test_straight_collapse_scores_excellent():
    pts = straight()
    f = optimization_fidelity(pts, [pts[0], pts[-1]])
    assert f["score"] >= 95, f
    assert f["geometry"]["within_3m_pct"] == 100
    assert f["reduction"]["removed"] == len(pts) - 2
    assert f["reduction"]["removed_pct"] >= 90
    assert f["snap"] is None  # geometry mode: no snap component
    assert f["warnings"] == []


def test_scoring_monotonic_in_deviation():
    pts = curve()
    scores = []
    for dlon in (0.0, 0.00005, 0.00015, 0.0004, 0.001):
        repl = offset(pts[::4], dlon)
        repl[0], repl[-1] = pts[0], pts[-1]  # endpoints preserved
        f = optimization_fidelity(pts, repl)
        scores.append(f["score"])
        assert f["geometry"]["mean_deviation_m"] >= 0
    assert scores == sorted(scores, reverse=True), scores
    assert scores[0] > scores[-1] + 30, scores


def test_poor_fit_capped_and_warnings_never_hidden():
    pts = straight()
    far = offset(pts, 0.001)  # ~93 m off the recorded line
    f = optimization_fidelity(
        pts, far, mode="snap",
        candidate={"fit_score": 20, "coverage_pct": 40, "confidence": 0.6,
                   "warnings": ["unnamed trail — lower confidence",
                                "another mapped line fits almost as well"
                                " — check the preview"]})
    assert f["score"] <= 49 and f["grade"] == "Poor", f
    assert f["snap"]["score"] < 50
    assert f["risk"]["score"] < 70
    assert len(f["warnings"]) == 2
    assert f["risk"]["warnings"] == f["warnings"]


def test_severe_warning_caps_headline():
    pts = straight()
    f = optimization_fidelity(
        pts, [pts[0], pts[-1]], mode="snap",
        candidate={"fit_score": 100, "coverage_pct": 100, "confidence": 1.0,
                   "warnings": ["access: private"]})
    assert f["score"] <= 79, f
    assert f["warnings"] == ["access: private"]


def test_breakdown_components_present():
    pts = curve()
    f = optimization_fidelity(
        pts, pts[::3], mode="snap",
        candidate={"fit_score": 88, "coverage_pct": 95, "confidence": 0.9,
                   "warnings": []})
    for key in ("geometry", "snap", "preservation", "reduction", "risk"):
        assert 0 <= f[key]["score"] <= 100, (key, f)
    assert f["preservation"]["data_preserved_pct"] > 0
    assert "distance_delta_pct" in f["preservation"]


def test_js_python_parity_and_whole_trail():
    segments = [straight(), curve()]
    out = _node_probe(
        f"const segments = {json.dumps(segments)};"
        """
const chunks = _planOptimizeTrailChunksJs(segments, []);
const decisions = chunks.map(() => null);
decisions[0] = { type: "geometry", target: chunks[0].suggested };
const trail = _trailOptimizationFidelityJs(segments, chunks, decisions);
const single = _optimizationFidelityJs(
  segments[0], [segments[0][0], segments[0][segments[0].length - 1]],
  { mode: "geometry" });
const poor = _optimizationFidelityJs(
  segments[0],
  segments[0].map(p => ({ ...p, lon: p.lon + 0.001 })),
  { mode: "snap", candidate: { fit_score: 20, coverage_pct: 40,
    confidence: 0.6, warnings: ["unnamed trail — lower confidence"] } });
console.log(JSON.stringify({ chunks, trail, single, poor }));
""")
    py_single = optimization_fidelity(
        segments[0], [segments[0][0], segments[0][-1]])
    assert abs(out["single"]["score"] - py_single["score"]) <= 1
    assert out["poor"]["score"] <= 49
    assert out["poor"]["warnings"]
    trail = out["trail"]
    assert 0 <= trail["score"] <= 100
    assert trail["changedChunks"] == 1
    assert trail["worstChunk"] is not None
    assert len(trail["perChunk"]) == len(out["chunks"])
    # Python whole-trail mirror agrees on kept-original trail.
    py_chunks = [{"segment_index": c["sIdx"], "start": c["start"],
                  "end": c["end"]} for c in out["chunks"]]
    py_trail = trail_optimization_fidelity(
        segments, py_chunks, [None] * len(py_chunks))
    assert py_trail["score"] == 100
    assert py_trail["worst_chunk"]["score"] == 100


def test_fidelity_ui_wiring_clean_presentation():
    for needle in ('id="ed-optimize-fidelity"', 'id="ed-ot-fidelity"',
                   'id="ed-ot-summary-fidelity"'):
        assert needle in HTML, needle
    for needle in ("_optimizationFidelityJs", "_trailOptimizationFidelityJs",
                   "_fidelityHtml", "Chunk fidelity (suggested)",
                   "Whole-trail fidelity", "fidelity ", "Scoring (approx):",
                   "safety ${f.risk.score}", "Chunk fidelity (staged)",
                   "pts (staged — applies at Finish)",
                   "optimizationFidelity:", "trailOptimizationFidelity:"):
        assert needle in JS, needle
    for needle in (".ed-fidelity", ".ed-fidelity-score",
                   ".ed-fidelity-warn", ".fid-poor"):
        assert needle in CSS, needle
    # Warnings render on their own line, never folded into the score.
    assert "ed-fidelity-warn" in JS


def test_scoring_label_safety_not_risk():
    # Craig 2027-01-01: "risk 100" reads backwards. User-facing label is
    # "Scoring (approx): ... safety N" (100 = safest); internal key stays.
    assert "Scoring (approx):" in JS
    assert "safety ${f.risk.score}" in JS
    assert "`risk ${f.risk.score}`" not in JS
