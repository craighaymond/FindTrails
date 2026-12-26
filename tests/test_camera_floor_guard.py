"""3D camera floor guard: clearance math via Node extraction, wiring checks."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")


def _extract(name: str) -> str:
    start = JS.index(f"function {name}(")
    depth = 0
    body = JS.index(") {", start) + 2
    for i in range(body, len(JS)):
        if JS[i] == "{":
            depth += 1
        elif JS[i] == "}":
            depth -= 1
            if depth == 0:
                return JS[start : i + 1]
    raise AssertionError(name)


def _node(body: str) -> dict:
    consts = (
        "const CAMERA_FLOOR_MIN_PITCH = 15;\n"
        "const CAMERA_FLOOR_MAX_ZOOM_OUT = 2.5;\n"
    )
    snippet = "\n".join(_extract(n) for n in ("_cameraEstimate", "_cameraFloorPlan"))
    proc = subprocess.run(
        ["node", "-e", consts + snippet + body],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_clear_camera_untouched():
    out = _node("""
console.log(JSON.stringify({
  clear: _cameraFloorPlan({altitudeM: 3000, groundM: 500, exaggeration: 1.2,
    pitchDeg: 55, zoom: 14, targetElevM: 0}),
  graze: _cameraFloorPlan({altitudeM: 632, groundM: 500, exaggeration: 1.2,
    pitchDeg: 55, zoom: 14, targetElevM: 0}),
  nan: _cameraFloorPlan({altitudeM: NaN, groundM: 500, exaggeration: 1.2,
    pitchDeg: 55, zoom: 14, targetElevM: 0}),
}));""")
    assert out == {"clear": None, "graze": None, "nan": None}


def test_below_ground_lifts_via_pitch_first():
    out = _node("""
const plan = _cameraFloorPlan({altitudeM: 400, groundM: 500, exaggeration: 1.2,
  pitchDeg: 55, zoom: 14, targetElevM: 0});
console.log(JSON.stringify(plan));""")
    # required = 500*1.2 + max(30, 12) = 630; deficit 230
    assert abs(out["requiredAltM"] - 630) < 0.01
    assert abs(out["deficitM"] - 230) < 0.01
    assert out["zoom"] == 14  # pitch alone suffices
    assert 15 <= out["pitch"] < 55
    # resulting altitude above target reaches the requirement
    import math
    gained = 400 * math.cos(math.radians(out["pitch"])) / math.cos(math.radians(55))
    assert gained >= 630 - 0.5


def test_deep_below_ground_also_zooms_out():
    out = _node("""
const plan = _cameraFloorPlan({altitudeM: 100, groundM: 2000, exaggeration: 1.2,
  pitchDeg: 70, zoom: 16, targetElevM: 0});
console.log(JSON.stringify(plan));""")
    assert out["pitch"] == 15
    assert out["zoom"] < 16
    assert out["zoom"] >= 16 - 2.5


def test_camera_estimate_matches_maplibre_probe():
    # Headless probe of vendored MapLibre 5.24.2: center (-111.9, 33.4),
    # zoom 14, pitch 55, bearing 30, height 800 -> altitude 2742.07,
    # camera lng/lat (-111.92109, 33.36949).
    out = _node("""
console.log(JSON.stringify(_cameraEstimate(-111.9, 33.4, 14, 55, 30, 800, 0)));""")
    assert abs(out["altitude"] - 2742.07) < 25
    assert abs(out["lng"] - (-111.92109)) < 0.002
    assert abs(out["lat"] - 33.36949) < 0.002


def test_guard_wiring():
    assert "attachCameraFloorGuard(map, isTerrainActive)" in JS
    assert "map._terrainExaggeration = exaggeration" in JS
    assert 'map.on("moveend"' in JS and 'map.on("idle"' in JS
    assert "queryTerrainElevation" in JS
    assert "motionDuration(450)" in JS  # reduced-motion respected
    assert "onclick=" not in JS
