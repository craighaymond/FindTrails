"""Explore 3D satellite performance (2026-12-23).

Pitched/rotated getBounds() reaches toward the horizon, so Explore
planned many times the flat-view tiles (z14: 12 vs 2), each missing
tile a multi-source live scan. Fixes: flat-equivalent scan bbox when
pitched/rotated, tile-set auto-scan key, 0.01-degree snapped cached
bundle so small pans hit the response cache. Offline, no timing asserts.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

JS = (Path(__file__).parent.parent / "app" / "static" / "app.js").read_text(encoding="utf-8")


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
    snippet = "\n".join(_extract(n) for n in ("_exploreScanBbox", "_exploreBboxKey"))
    proc = subprocess.run(
        ["node", "-e", snippet + body], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_pitched_scan_bbox_is_flat_equivalent():
    out = _node(
        """
const horizon = {south:33.30, north:33.55, west:-112.0, east:-111.8};
const base = {centerLat:33.4, centerLng:-111.9, zoom:14, width:1400, height:900, bounds:horizon};
const pitched = _exploreScanBbox({...base, bearing:30, pitch:55});
const flat = _exploreScanBbox({...base, bearing:0, pitch:0});
const rotated = _exploreScanBbox({...base, bearing:90, pitch:0});
console.log(JSON.stringify({pitched, flat, rotated,
  keyA: _exploreBboxKey({...pitched, zoom:14}),
  keyB: _exploreBboxKey({south:pitched.south+0.001, north:pitched.north+0.001,
    west:pitched.west+0.001, east:pitched.east+0.001, zoom:14}),
}));
"""
    )
    # Flat north-up: exact bounds untouched.
    assert out["flat"] == {"south": 33.30, "north": 33.55, "west": -112.0, "east": -111.8}
    p = out["pitched"]
    assert p["north"] - p["south"] < 0.08  # vs 0.25 horizon span
    assert p["east"] - p["west"] < 0.10   # vs 0.20
    assert abs((p["south"] + p["north"]) / 2 - 33.4) < 1e-9
    r = out["rotated"]
    assert r["east"] - r["west"] < p["east"] - p["west"] + 0.05
    # Tiny wobble inside same tile set: same auto-scan key.
    assert out["keyA"] == out["keyB"]


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from app import database, explore

    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    database.init_db()
    explore._EXPLORE_BUNDLE_CACHE.clear()
    return database


def test_cached_bundle_small_pan_hits_response_cache(db):
    from app.explore import get_cached_explore_bbox

    db.upsert_discovered_trails([dict(
        cache_key="src::1", source="src", source_id="1", source_label="Src",
        name="T", country="USA", state="AZ", region="", distance_km=5.0,
        route_type="Loop", difficulty="", surface="", activities='["Hiking"]',
        description="", url="", min_lat=33.4, max_lat=33.45,
        min_lon=-111.91, max_lon=-111.89, start_lat=33.4, start_lon=-111.9,
        geojson=json.dumps({"type": "LineString",
                            "coordinates": [[-111.9, 33.4], [-111.89, 33.45]]}),
    )])
    first = get_cached_explore_bbox(33.335, 33.465, -112.02, -111.78, zoom=12)
    second = get_cached_explore_bbox(33.336, 33.466, -112.019, -111.779, zoom=12)
    assert first["response_cache"] is False
    assert second["response_cache"] is True
    assert second["count"] == first["count"] == 1


def test_bg_label_updates_when_all_cached():
    assert 'bgTaskUpdate("explore", "Explore: loading cached trails...")' in JS
