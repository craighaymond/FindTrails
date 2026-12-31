"""Snap-to candidates in the Optimize panel: dedupe, rank, warnings,
endpoint source gathering, UI wiring, full-trail optimize hook."""
from __future__ import annotations

from pathlib import Path

from app.snap_candidates import (
    geojson_raw_candidates,
    osm_raw_candidates,
    plan_full_trail_optimize,
    rank_snap_candidates,
)

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")

# Recorded selection: slightly offset east of the mapped trail.
SELECTION = [(33.0 + i * 0.001, -111.0 + 0.0001, 300.0 + i) for i in range(11)]
MAPPED = [(33.0 + i * 0.001, -111.0, None) for i in range(11)]


def _raw(name, sources, pts, **kw):
    return {"name": name, "sources": sources, "points": pts, **kw}


def test_identical_geometry_deduped_sources_merged():
    out = rank_snap_candidates(SELECTION, [
        _raw("Unnamed trail", ["OpenStreetMap"], MAPPED,
             kind="unnamed_trail", legality_rank=1, confidence=0.6,
             warnings=["unnamed trail — lower confidence"]),
        _raw("Desert Trail", ["Official source"], MAPPED, confidence=0.95),
        _raw("Desert Trail copy", ["My Library"], MAPPED, confidence=0.8),
    ])
    assert len(out) == 1
    assert out[0]["name"] == "Desert Trail"
    assert set(out[0]["sources"]) == {"OpenStreetMap", "Official source", "My Library"}
    # Endpoints preserved exactly so the snap joins untouched geometry.
    assert out[0]["points"][0]["lat"] == SELECTION[0][0]
    assert out[0]["points"][0]["lon"] == SELECTION[0][1]
    assert out[0]["points"][-1]["lat"] == SELECTION[-1][0]
    assert out[0]["coverage_pct"] == 100
    assert out[0]["rank"] == 1


def test_rank_legality_then_deviation_and_warnings():
    road = [(33.0 + i * 0.001, -111.0 + 0.00005, None) for i in range(11)]
    far_trail = [(33.0 + i * 0.001, -111.0 - 0.00015, None) for i in range(11)]
    out = rank_snap_candidates(SELECTION, [
        _raw("Close Road", ["OpenStreetMap"], road, kind="road",
             legality_rank=1, warnings=["road/street, not a trail"]),
        _raw("Far Trail", ["OpenStreetMap"], far_trail, kind="trail"),
    ])
    assert [c["name"] for c in out] == ["Far Trail", "Close Road"]
    assert "road/street, not a trail" in out[1]["warnings"]


def test_poor_fit_candidate_rejected():
    elsewhere = [(34.0 + i * 0.001, -112.0, None) for i in range(11)]
    assert rank_snap_candidates(SELECTION, [_raw("Nope", ["X"], elsewhere)]) == []


def test_osm_classification_and_exclusions():
    def way(hw, name=None, **tags):
        t = {"highway": hw, **tags}
        if name:
            t["name"] = name
        return {"type": "way", "tags": t,
                "geometry": [{"lat": 33.0, "lon": -111.0},
                             {"lat": 33.01, "lon": -111.0}]}
    out = osm_raw_candidates([
        way("path", "Named Trail"), way("path"), way("residential", "Main St"),
        way("primary", "Big Road"), way("motorway", "Freeway"),
        way("path", "Private", access="private"),
        way("path", "No Foot", foot="no"),
    ])
    kinds = {c["name"]: c["kind"] for c in out}
    assert kinds == {"Named Trail": "trail", "Unnamed trail": "unnamed_trail",
                     "Main St": "road"}
    out_hw = osm_raw_candidates([way("primary", "Big Road")], allow_highways=True)
    assert out_hw[0]["kind"] == "highway" and out_hw[0]["legality_rank"] == 2


def test_geojson_candidates_and_full_trail_hook():
    recs = [{"name": "Cached Trail", "source_label": "Official",
             "geojson": {"type": "LineString",
                         "coordinates": [[-111.0, 33.0, 300], [-111.0, 33.01, 320]]}}]
    out = geojson_raw_candidates(recs, "Discovered trails")
    assert out[0]["points"][0] == (33.0, -111.0, 300.0)
    plan = plan_full_trail_optimize([[1, 2, 3], [1, 2], [1, 2, 3, 4]])
    assert plan == [
        {"segment_index": 0, "start": 0, "end": 2, "point_count": 3},
        {"segment_index": 2, "start": 0, "end": 3, "point_count": 4},
    ]


def test_snap_ui_wiring_and_hook():
    for needle in ('id="btn-ed-snap-find"', 'id="ed-snap-list"',
                   'id="ed-snap-highways"', "Snap to mapped trail/road"):
        assert needle in HTML
    for needle in ("/api/editor/snap-candidates", "_findSnapCandidates",
                   "_applySnapCandidate", "_previewSnapCandidate",
                   "ed-snap-preview", "planFullTrailOptimize",
                   "window.FindTrailsOptimize"):
        assert needle in JS
