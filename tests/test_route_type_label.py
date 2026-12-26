"""Route-type label in elevation chart titles (Loop / Out-and-back / ...).

Classifier exercised via Node extraction on synthetic geometry; title
surfaces via source checks. All offline.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")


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
    snippet = "\n".join(
        _extract(n)
        for n in (
            "escapeHtml",
            "_normalizeRouteType",
            "_segmentsFromGeometry",
            "_segmentsFromProfile",
            "_routeTypeLabel",
            "_elevTitleHtml",
        )
    )
    proc = subprocess.run(
        ["node", "-e", snippet + body], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# Synthetic geometry in metres east/north of a Phoenix-area origin.
_PRELUDE = """
const LAT = 33.4, LON = -111.9;
const pt = (x, y) => [LON + x / (111320 * Math.cos(LAT * Math.PI / 180)),
                      LAT + y / 110540];
const line = (pts, step = 50) => {
  const out = [];
  for (let i = 1; i < pts.length; i++) {
    const [x0, y0] = pts[i - 1], [x1, y1] = pts[i];
    const n = Math.max(1, Math.round(Math.hypot(x1 - x0, y1 - y0) / step));
    for (let k = i === 1 ? 0 : 1; k <= n; k++)
      out.push(pt(x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n));
  }
  return out;
};
"""


def test_route_type_classification():
    out = _node(
        _PRELUDE
        + """
const cases = {
  loop: [line([[0,0],[500,0],[500,500],[0,500],[0,0]])],
  outBack: [line([[0,0],[2000,0],[2000,5],[0,5]])],
  oneWay: [line([[0,0],[2000,300]])],
  // Stem out, square loop, stem back: classic lollipop.
  lollipop: [line([[0,0],[800,0],[800,400],[1200,400],[1200,0],[800,0],[0,0]])],
  // Out 2 km, back only partway, ends away from start.
  partialOpen: [line([[0,0],[2000,0],[800,5]])],
  multi: [line([[0,0],[1000,0]]), line([[3000,2000],[4000,2000]])],
  contiguousSegs: [line([[0,0],[1000,0]]), line([[1000,0],[2000,0]])],
  tiny: [line([[0,0],[80,0]])],
  empty: [],
  dupes: [line([[0,0],[0,0],[1500,0],[1500,0]])],
};
const labels = {};
for (const [k, v] of Object.entries(cases)) labels[k] = _routeTypeLabel(v);
console.log(JSON.stringify({ labels }));
"""
    )
    assert out["labels"] == {
        "loop": "Loop",
        "outBack": "Out-and-back",
        "oneWay": "One-way",
        "lollipop": "Partial out-and-back",
        "partialOpen": "Partial out-and-back",
        "multi": "One-way · 2 segments",
        "contiguousSegs": "One-way",
        "tiny": "",
        "empty": "",
        "dupes": "One-way",
    }


def test_route_type_stored_fallback_and_geometry_adapters():
    out = _node(
        _PRELUDE
        + """
const geom = { type: "MultiLineString",
  coordinates: [line([[0,0],[2000,0],[0,5]])] };
const prof = { profile: line([[0,0],[500,0],[500,500],[0,500],[0,0]])
  .map(([lon, lat]) => ({ lon, lat, ele_m: 300 })) };
console.log(JSON.stringify({
  stored: ["Loop", "Out & Back", "One-Way", "Trail", "", null]
    .map(_normalizeRouteType),
  fromGeom: _routeTypeLabel(_segmentsFromGeometry(geom)),
  fromProf: _routeTypeLabel(_segmentsFromProfile(prof)),
}));
"""
    )
    assert out["stored"] == ["Loop", "Out-and-back", "One-way", "", "", ""]
    assert out["fromGeom"] == "Out-and-back"
    assert out["fromProf"] == "Loop"


def test_title_format_name_then_type():
    out = _node(
        """
console.log(JSON.stringify({
  plain: _elevTitleHtml("Slickrock", "Loop"),
  badge: _elevTitleHtml("A<B>", "Out-and-back", "<span>badge</span>"),
  none: _elevTitleHtml("Slickrock", ""),
}));
"""
    )
    assert out["plain"] == (
        'Slickrock <span class="route-type-label">(Loop)</span>'
    )
    assert out["badge"].startswith(
        'A&lt;B&gt; <span class="route-type-label">(Out-and-back)</span> '
    )
    assert out["none"] == "Slickrock"


def test_title_surfaces_wired_before_globe():
    # Library drawer, Explore drawer, preview modal: name element precedes
    # the globe link in the DOM, label renders inside the name element.
    for name_id, globe_id in (
        ("elev-trail-name", "elev-globe"),
        ("explore-elev-trail-name", "explore-elev-globe"),
        ("preview-title", "preview-globe"),
    ):
        assert HTML.index(f'id="{name_id}"') < HTML.index(f'id="{globe_id}"')
    assert "_routeTypeLabel(_segmentsFromProfile(prof))" in JS
    assert "_routeTypeLabel(_segmentsFromGeometry(feature.geometry))" in JS
    assert "_routeTypeLabel(_segmentsFromGeometry(data.geojson))" in JS
    assert ".route-type-label" in CSS
    assert "onclick=" not in JS


def test_classifier_cost_bounded_at_50k_points():
    out = _node(
        _PRELUDE
        + """
const seg = line([[0,0],[5000,0],[5000,5000],[0,5000],[0,0]], 0.4);
const t0 = Date.now();
const label = _routeTypeLabel([seg]);
console.log(JSON.stringify({ n: seg.length, label, ms: Date.now() - t0 }));
"""
    )
    assert out["n"] > 40000
    assert out["label"] == "Loop"
    assert out["ms"] < 1000
