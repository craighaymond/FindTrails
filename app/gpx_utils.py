from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gpxpy


@dataclass
class ParsedGPX:
    name: str
    sha256: str
    distance_km: float
    elevation_gain_m: float
    elevation_loss_m: float
    route_type: str
    gpx_date: str
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float
    center_lat: float
    center_lon: float
    start_lat: float
    start_lon: float
    end_lat: float
    end_lon: float
    point_count: int
    geojson_str: str


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def chain_segments(
    segments: list[list[tuple[Any, ...]]],
    merge_gap_m: float = 50.0,
) -> list[list[tuple[Any, ...]]]:
    """
    Order and orient multi-segment polylines so connected segments flow continuously
    end-to-end instead of jumping or running backwards.
    Each point tuple must have (lat, lon, ...).
    """
    valid = [list(s) for s in segments if len(s) >= 2]
    if len(valid) <= 1:
        return valid

    def _pt_dist(a: tuple[Any, ...], b: tuple[Any, ...]) -> float:
        return haversine_m(float(a[0]), float(a[1]), float(b[0]), float(b[1]))

    # Pick a starting segment that has an outer (unconnected) endpoint if possible
    best_start_idx = 0
    best_flip = False
    best_min_deg = -1.0
    for idx, seg in enumerate(valid):
        for flip, ep in ((False, seg[0]), (True, seg[-1])):
            nearest_other = min(
                (
                    min(_pt_dist(ep, other[0]), _pt_dist(ep, other[-1]))
                    for j, other in enumerate(valid)
                    if j != idx
                ),
                default=0.0,
            )
            if nearest_other > best_min_deg:
                best_min_deg = nearest_other
                best_start_idx = idx
                best_flip = flip

    first = valid.pop(best_start_idx)
    if best_flip:
        first.reverse()

    ordered: list[list[tuple[Any, ...]]] = [first]
    while valid:
        cur_end = ordered[-1][-1]
        best_j = 0
        best_rev = False
        best_d = float("inf")
        for j, seg in enumerate(valid):
            d_start = _pt_dist(cur_end, seg[0])
            d_end = _pt_dist(cur_end, seg[-1])
            if d_start < best_d:
                best_d = d_start
                best_j = j
                best_rev = False
            if d_end < best_d:
                best_d = d_end
                best_j = j
                best_rev = True

        nxt = valid.pop(best_j)
        if best_rev:
            nxt.reverse()

        if best_d <= merge_gap_m:
            # Seamlessly merge into current segment, avoiding duplicate junction vertex
            if best_d <= 3.0 and len(nxt) > 1:
                ordered[-1].extend(nxt[1:])
            else:
                ordered[-1].extend(nxt)
        else:
            ordered.append(nxt)

    return ordered


def _downsample_coords(coords: list[list[float]], max_points: int = 400) -> list[list[float]]:
    if len(coords) <= max_points:
        return coords
    step = (len(coords) - 1) / (max_points - 1)
    sampled = [coords[round(i * step)] for i in range(max_points - 1)]
    sampled.append(coords[-1])
    return sampled


def parse_gpx_bytes(
    data: bytes,
    fallback_name: str = "Untitled Trail",
    override_name: str | None = None,
) -> ParsedGPX:
    sha256 = hashlib.sha256(data).hexdigest()

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")

    gpx = gpxpy.parse(text)

    lines: list[list[list[float]]] = []
    all_points: list[tuple[float, float]] = []
    distance_m = 0.0
    uphill = 0.0
    downhill = 0.0
    detected_name: str | None = None
    detected_date: str = ""

    if gpx.name and gpx.name.strip():
        detected_name = gpx.name.strip()
    if gpx.time is not None:
        detected_date = gpx.time.strftime("%Y-%m-%d")

    for track in gpx.tracks:
        if not detected_name and track.name and track.name.strip():
            detected_name = track.name.strip()
        length = track.length_3d() or track.length_2d() or 0.0
        distance_m += length
        up, down = track.get_uphill_downhill()
        uphill += up or 0.0
        downhill += down or 0.0

        for seg in track.segments:
            if not seg.points:
                continue
            if not detected_date:
                for p in seg.points[:20]:
                    if p.time is not None:
                        detected_date = p.time.strftime("%Y-%m-%d")
                        break
            coords = [[round(p.longitude, 6), round(p.latitude, 6)] for p in seg.points]
            lines.append(_downsample_coords(coords, max_points=350))
            all_points.extend((p.latitude, p.longitude) for p in seg.points)

    # Fallback to routes (<rte>) if no track points
    if not all_points and gpx.routes:
        for route in gpx.routes:
            if not detected_name and route.name and route.name.strip():
                detected_name = route.name.strip()
            if not route.points:
                continue
            coords = [[round(p.longitude, 6), round(p.latitude, 6)] for p in route.points]
            lines.append(_downsample_coords(coords, max_points=350))
            pts = [(p.latitude, p.longitude) for p in route.points]
            all_points.extend(pts)
            for i in range(1, len(pts)):
                distance_m += haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1])

    # Fallback to waypoints (<wpt>) if neither tracks nor routes exist
    if not all_points and gpx.waypoints:
        pts = [(w.latitude, w.longitude) for w in gpx.waypoints]
        all_points.extend(pts)
        coords = [[round(w.longitude, 6), round(w.latitude, 6)] for w in gpx.waypoints]
        lines.append(_downsample_coords(coords, max_points=200))

    if not all_points:
        raise ValueError("GPX file contains no track, route, or waypoint coordinates.")

    lats = [p[0] for p in all_points]
    lons = [p[1] for p in all_points]
    min_lat, max_lat = min(lats), max(lats)
    min_lon, max_lon = min(lons), max(lons)

    mid_idx = len(all_points) // 2
    center_lat, center_lon = all_points[mid_idx]
    start_lat, start_lon = all_points[0]
    end_lat, end_lon = all_points[-1]

    # Classify Loop vs Out & Back vs One-Way
    dist_km_val = distance_m / 1000.0
    end_gap_m = haversine_m(start_lat, start_lon, end_lat, end_lon)
    if dist_km_val > 0.25 and end_gap_m <= 200.0:
        # Check if second half retraces first half (Out & Back) vs separate return path (Loop)
        sample_pairs = 0
        close_pairs = 0
        half = len(all_points) // 2
        if half >= 6:
            step = max(1, half // 12)
            for i in range(step, half - step, step):
                p_out = all_points[i]
                p_back = all_points[len(all_points) - 1 - i]
                sample_pairs += 1
                if haversine_m(p_out[0], p_out[1], p_back[0], p_back[1]) <= 75.0:
                    close_pairs += 1
        if sample_pairs > 0 and (close_pairs / sample_pairs) >= 0.65:
            route_type = "Out & Back"
        else:
            route_type = "Loop"
    else:
        route_type = "One-Way"

    if len(lines) == 1:
        geometry: dict[str, Any] = {"type": "LineString", "coordinates": lines[0]}
    else:
        geometry = {"type": "MultiLineString", "coordinates": lines}

    final_name = (
        (override_name or "").strip()
        or (detected_name or "").strip()
        or Path(fallback_name).stem.strip()
        or "Untitled Trail"
    )

    return ParsedGPX(
        name=final_name,
        sha256=sha256,
        distance_km=round(distance_m / 1000.0, 2),
        elevation_gain_m=round(uphill, 1),
        elevation_loss_m=round(downhill, 1),
        route_type=route_type,
        gpx_date=detected_date,
        min_lat=min_lat,
        max_lat=max_lat,
        min_lon=min_lon,
        max_lon=max_lon,
        center_lat=center_lat,
        center_lon=center_lon,
        start_lat=start_lat,
        start_lon=start_lon,
        end_lat=end_lat,
        end_lon=end_lon,
        point_count=len(all_points),
        geojson_str=json.dumps(geometry, separators=(",", ":")),
    )


def estimate_hike_minutes(distance_km: float, elevation_gain_m: float) -> int:
    """Naismith's Rule estimate in minutes (~4.8 km/h horizontal + 600 m/h climb)."""
    if distance_km <= 0:
        return 0
    hours = (distance_km / 4.8) + (max(0.0, elevation_gain_m) / 600.0)
    return max(5, round(hours * 60))


def extract_elevation_profile(data: bytes, max_points: int = 140) -> dict[str, Any]:
    """Extract cumulative-distance elevation profile + min/max elevation + grade + est time."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")

    gpx = gpxpy.parse(text)
    raw_segments: list[list[tuple[float, float, float | None]]] = []

    for track in gpx.tracks:
        for seg in track.segments:
            if len(seg.points) >= 2:
                raw_segments.append([(p.latitude, p.longitude, p.elevation) for p in seg.points])
    if not raw_segments:
        for route in gpx.routes:
            if len(route.points) >= 2:
                raw_segments.append([(p.latitude, p.longitude, p.elevation) for p in route.points])

    chained = chain_segments(raw_segments) if len(raw_segments) > 1 else raw_segments
    raw_pts: list[tuple[float, float, float | None]] = [pt for seg in chained for pt in seg]

    if len(raw_pts) < 2:
        return {
            "has_elevation": False,
            "profile": [],
            "min_ele_m": None,
            "max_ele_m": None,
            "avg_grade_pct": None,
            "max_grade_pct": None,
            "est_hike_min": 0,
            "start": None,
            "end": None,
        }

    # Build cumulative distance array
    cum_km = 0.0
    series: list[tuple[float, float, float, float | None]] = [
        (0.0, raw_pts[0][0], raw_pts[0][1], raw_pts[0][2])
    ]
    gain_m = 0.0
    for i in range(1, len(raw_pts)):
        d_m = haversine_m(raw_pts[i - 1][0], raw_pts[i - 1][1], raw_pts[i][0], raw_pts[i][1])
        cum_km += d_m / 1000.0
        e_prev = raw_pts[i - 1][2]
        e_cur = raw_pts[i][2]
        if e_prev is not None and e_cur is not None and e_cur > e_prev:
            gain_m += e_cur - e_prev
        series.append((cum_km, raw_pts[i][0], raw_pts[i][1], e_cur))

    # Downsample cleanly for chart rendering
    if len(series) > max_points:
        step = (len(series) - 1) / (max_points - 1)
        sampled = [series[round(i * step)] for i in range(max_points - 1)]
        sampled.append(series[-1])
    else:
        sampled = series

    eles = [p[3] for p in sampled if p[3] is not None]
    has_ele = len(eles) >= max(2, int(len(sampled) * 0.4))

    profile_pts: list[dict[str, Any]] = []
    grades: list[float] = []
    for idx, (dkm, lat, lon, ele) in enumerate(sampled):
        grade_pct = 0.0
        if idx > 0 and ele is not None and sampled[idx - 1][3] is not None:
            dd_m = (dkm - sampled[idx - 1][0]) * 1000.0
            if dd_m >= 5.0:
                grade_pct = ((ele - sampled[idx - 1][3]) / dd_m) * 100.0
                grade_pct = max(-60.0, min(60.0, grade_pct))
                grades.append(abs(grade_pct))
        profile_pts.append(
            {
                "d_km": round(dkm, 3),
                "ele_m": round(float(ele), 1) if ele is not None else None,
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "grade_pct": round(grade_pct, 1),
            }
        )

    return {
        "has_elevation": has_ele,
        "profile": profile_pts,
        "min_ele_m": round(min(eles), 1) if eles else None,
        "max_ele_m": round(max(eles), 1) if eles else None,
        "avg_grade_pct": round(sum(grades) / len(grades), 1) if grades else None,
        "max_grade_pct": round(max(grades), 1) if grades else None,
        "est_hike_min": estimate_hike_minutes(cum_km, gain_m),
        "start": {"lat": round(raw_pts[0][0], 6), "lon": round(raw_pts[0][1], 6)},
        "end": {"lat": round(raw_pts[-1][0], 6), "lon": round(raw_pts[-1][1], 6)},
    }
