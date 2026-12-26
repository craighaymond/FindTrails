"""Garmin course builder with turn cues rebuilt from geometry.

Why GPX route + course-point waypoints (not FIT, not TCX):
- The existing send path copies a file into ``GARMIN/NewFiles``
  (USB mass-storage or Windows MTP) and the watch converts it to a
  course. Fenix/Forerunner-class watches accept GPX (and FIT) there;
  TCX course points are an Edge-era format watches do not reliably
  ingest from NewFiles.
- Writing FIT would mean hand-rolling the binary FIT encoder (the
  bundled ``fitdecode`` is read-only) with no way to verify device
  acceptance here; a malformed FIT fails silently on the watch.
- A GPX ``<rte>`` is the planned-course shape (vs a recorded
  ``<trk>``), and course points ride as ``<wpt>`` entries whose
  ``<name>``/``<sym>``/``<type>`` carry Left / Right / Sharp Left /
  Sharp Right / Summit / Valley / Water plus distance-along-course
  in the name (``Left · 1.24 km``), so the cue is readable even on
  firmware that only surfaces waypoint names.

Cue detection is geometry-only (no map matching): bearings are
measured over ~40 m windows either side of a vertex so GPS jitter
and tight switchback wiggles do not fire, a turn must change bearing
by >= 30 degrees, cues are at least 80 m apart (strongest wins), and
the first/last 50 m never cue. Summit/Valley need >= 30 m of
prominence over a 300 m window. Water cues come only from source
waypoints that already say so — never invented.
"""
from __future__ import annotations

import math
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import gpxpy

# (lat, lon, ele|None)
Point = tuple[float, float, "float | None"]

BEARING_WINDOW_M = 40.0
MIN_TURN_DEG = 30.0
HAIRPIN_DEG = 135.0
MIN_CUE_SPACING_M = 80.0
EDGE_GUARD_M = 50.0
# Most Garmin watches support 50 course points per course (Edge: 200);
# cap at the watch limit so cues are not silently dropped.
# https://support.garmin.com/en-MY/?faq=aisqGZTLwH5LvbExSdO6L6
MAX_CUES = 50
MAX_ROUTE_POINTS = 4000
SUMMIT_PROMINENCE_M = 30.0
SUMMIT_WINDOW_M = 300.0
_EARTH_R = 6371000.0


def _haversine_m(a: Point, b: Point) -> float:
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp = math.radians(b[0] - a[0])
    dl = math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_R * math.asin(min(1.0, math.sqrt(h)))


def _bearing_deg(a: Point, b: Point) -> float:
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dl = math.radians(b[1] - a[1])
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def _cumulative(points: list[Point]) -> list[float]:
    dist = [0.0]
    for i in range(1, len(points)):
        dist.append(dist[-1] + _haversine_m(points[i - 1], points[i]))
    return dist


def _index_at_distance(dist: list[float], target: float) -> int:
    lo, hi = 0, len(dist) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if dist[mid] < target:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _fmt_km(distance_m: float) -> str:
    return f"{distance_m / 1000.0:.2f} km"


def detect_turn_cues(points: list[Point]) -> list[dict[str, Any]]:
    """Left/Right/Sharp cues from bearing changes along the line."""
    if len(points) < 3:
        return []
    dist = _cumulative(points)
    total = dist[-1]
    if total < 2 * EDGE_GUARD_M + BEARING_WINDOW_M:
        return []
    candidates: list[dict[str, Any]] = []
    for i in range(1, len(points) - 1):
        d = dist[i]
        if d < EDGE_GUARD_M or d > total - EDGE_GUARD_M:
            continue
        before = points[_index_at_distance(dist, d - BEARING_WINDOW_M)]
        after = points[_index_at_distance(dist, d + BEARING_WINDOW_M)]
        if _haversine_m(before, points[i]) < 10 or _haversine_m(points[i], after) < 10:
            continue
        turn = (_bearing_deg(points[i], after) - _bearing_deg(before, points[i]) + 540.0) % 360.0 - 180.0
        if abs(turn) < MIN_TURN_DEG:
            continue
        side = "Right" if turn > 0 else "Left"
        kind = f"Sharp {side}" if abs(turn) >= HAIRPIN_DEG else side
        candidates.append({
            "lat": points[i][0], "lon": points[i][1], "ele": points[i][2],
            "distance_m": round(d, 1), "kind": kind,
            "turn_deg": round(turn, 1), "_strength": abs(turn),
        })
    # Non-maximum suppression: strongest cue wins within the spacing
    # window, so one corner sampled by many vertices cues once and
    # switchback zigzags collapse instead of spamming the watch.
    cues: list[dict[str, Any]] = []
    for cand in sorted(candidates, key=lambda c: -c["_strength"]):
        if any(abs(cand["distance_m"] - c["distance_m"]) < MIN_CUE_SPACING_M
               for c in cues):
            continue
        cues.append(cand)
        if len(cues) >= MAX_CUES:
            break
    cues.sort(key=lambda c: c["distance_m"])
    for cue in cues:
        cue.pop("_strength", None)
        cue["name"] = f"{cue['kind']} · {_fmt_km(cue['distance_m'])}"
    return cues


def detect_summit_valley_cues(
    points: list[Point], existing: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Prominent high/low points; turn cues win nearby ground."""
    if len(points) < 5 or any(p[2] is None for p in points):
        return []
    dist = _cumulative(points)
    total = dist[-1]
    cues: list[dict[str, Any]] = []
    for i in range(1, len(points) - 1):
        d = dist[i]
        if d < EDGE_GUARD_M or d > total - EDGE_GUARD_M:
            continue
        lo = _index_at_distance(dist, d - SUMMIT_WINDOW_M)
        hi = _index_at_distance(dist, d + SUMMIT_WINDOW_M)
        window = [points[j][2] for j in range(lo, hi + 1)]
        ele = points[i][2]
        assert ele is not None
        kind = None
        if ele >= max(window) and ele - min(window) >= SUMMIT_PROMINENCE_M:
            kind = "Summit"
        elif ele <= min(window) and max(window) - ele >= SUMMIT_PROMINENCE_M:
            kind = "Valley"
        if not kind:
            continue
        if any(abs(d - c["distance_m"]) < MIN_CUE_SPACING_M for c in existing):
            continue
        # Plateau tops sample many near-equal maxima; one cue per
        # summit/valley massif.
        if any(abs(d - c["distance_m"]) < SUMMIT_WINDOW_M for c in cues):
            continue
        cues.append({
            "lat": points[i][0], "lon": points[i][1], "ele": ele,
            "distance_m": round(d, 1), "kind": kind, "turn_deg": 0.0,
            "name": f"{kind} · {_fmt_km(d)}",
        })
        if len(existing) + len(cues) >= MAX_CUES:
            break
    return cues


def extract_course_points(
    gpx_bytes: bytes,
) -> tuple[list[Point], list[dict[str, Any]]]:
    """(line points, water cues) from GPX tracks/routes/waypoints.

    Track segments concatenate in order (a course is one line);
    routes are used when there is no track. Water cues keep source
    waypoints whose name/symbol/type mentions water/spring — data
    the source already asserted, positioned by nearest line vertex.
    """
    gpx = gpxpy.parse(gpx_bytes.decode("utf-8", errors="replace"))
    points: list[Point] = []
    for track in gpx.tracks:
        for seg in track.segments:
            points.extend(
                (p.latitude, p.longitude, p.elevation) for p in seg.points
            )
    if len(points) < 2:
        points = []
        for route in gpx.routes:
            points.extend(
                (p.latitude, p.longitude, p.elevation) for p in route.points
            )
    if len(points) < 2:
        raise ValueError("Course needs at least 2 GPS points")
    dist = _cumulative(points)
    water: list[dict[str, Any]] = []
    for wpt in gpx.waypoints:
        label = f"{wpt.name or ''} {wpt.symbol or ''} {wpt.type or ''}".lower()
        if not any(k in label for k in ("water", "spring", "fountain", "drinking")):
            continue
        nearest = min(
            range(len(points)),
            key=lambda i: _haversine_m(points[i], (wpt.latitude, wpt.longitude, None)),
        )
        water.append({
            "lat": wpt.latitude, "lon": wpt.longitude, "ele": wpt.elevation,
            "distance_m": round(dist[nearest], 1), "kind": "Water",
            "turn_deg": 0.0,
            "name": f"Water · {_fmt_km(dist[nearest])}",
        })
    return points, water


def _downsample(points: list[Point], keep_distances: list[float]) -> list[Point]:
    if len(points) <= MAX_ROUTE_POINTS:
        return points
    dist = _cumulative(points)
    keep = set(range(0, len(points), math.ceil(len(points) / MAX_ROUTE_POINTS)))
    keep.add(len(points) - 1)
    for d in keep_distances:
        keep.add(_index_at_distance(dist, d))
    return [points[i] for i in sorted(keep)]


def build_course_gpx(
    gpx_bytes: bytes,
    course_name: str,
    include_turn_cues: bool = True,
) -> tuple[bytes, list[dict[str, Any]]]:
    """GPX route + course-point waypoints; returns (bytes, cues).

    With cues off this is still a clean planned route (no recorded
    timestamps), just without course points.
    """
    points, water = extract_course_points(gpx_bytes)
    cues: list[dict[str, Any]] = []
    if include_turn_cues:
        cues = detect_turn_cues(points)
        cues += detect_summit_valley_cues(points, cues)
        for cue in water:
            if not any(abs(cue["distance_m"] - c["distance_m"]) < 20 for c in cues):
                cues.append(cue)
        cues.sort(key=lambda c: c["distance_m"])
        cues = cues[:MAX_CUES]
    route_points = _downsample(points, [c["distance_m"] for c in cues])
    name = (course_name or "Course").strip()[:120] or "Course"

    out: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="FindTrails (Garmin Course)" '
        'xmlns="http://www.topografix.com/GPX/1/1">',
        f"<metadata><name>{xml_escape(name)}</name></metadata>",
    ]
    for cue in cues:
        ele = f"<ele>{cue['ele']:.1f}</ele>" if cue.get("ele") is not None else ""
        out.append(
            f'<wpt lat="{cue["lat"]:.7f}" lon="{cue["lon"]:.7f}">{ele}'
            f"<name>{xml_escape(cue['name'])}</name>"
            f"<cmt>{xml_escape(cue['kind'])} at {_fmt_km(cue['distance_m'])}</cmt>"
            f"<desc>Course point: {xml_escape(cue['kind'])}</desc>"
            f"<sym>{xml_escape(cue['kind'])}</sym>"
            f"<type>Course Point</type></wpt>"
        )
    out.append(f"<rte><name>{xml_escape(name)}</name>")
    for lat, lon, ele in route_points:
        ele_xml = f"<ele>{ele:.1f}</ele>" if ele is not None else ""
        out.append(f'<rtept lat="{lat:.7f}" lon="{lon:.7f}">{ele_xml}</rtept>')
    out.append("</rte></gpx>")
    return ("\n".join(out)).encode("utf-8"), cues
