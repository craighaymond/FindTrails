from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import timezone
from pathlib import Path
from typing import Any

import gpxpy
import gpxpy.geo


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
    # Evenly sampled (lat, lon) interior points for spatial dedup shape checks.
    sample_points: list[tuple[float, float]] = field(default_factory=list)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def validate_coordinate(lat: float, lon: float, context: str = "point") -> None:
    """Reject non-finite / out-of-range / Null Island coordinates.

    Consistent with the GPX health checker, which treats (0, 0) as a GPS
    dropout marker rather than a real location.
    """
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise ValueError(f"Invalid coordinate at {context}: lat={lat!r}, lon={lon!r} (not finite).")
    if abs(lat) > 90.0:
        raise ValueError(f"Invalid latitude at {context}: {lat} (must be within ±90).")
    if abs(lon) > 180.0:
        raise ValueError(f"Invalid longitude at {context}: {lon} (must be within ±180).")
    if lat == 0.0 and lon == 0.0:
        raise ValueError(
            f"Invalid coordinate at {context}: (0, 0) Null Island GPS dropout point."
        )


def elevation_gain_loss(elevations: list[float | None]) -> tuple[float, float]:
    """Single gain/loss computation path for DB stats and elevation profile.

    Uses gpxpy's 0.3/0.4/0.3 smoothing (same as GPXTrack.get_uphill_downhill)
    so the stored trail stats and the profile chart always agree.
    """
    up, down = gpxpy.geo.calculate_uphill_downhill(list(elevations))
    return float(up or 0.0), float(down or 0.0)


def _gpx_date_str(dt: Any) -> str:
    """Calendar date of a GPX timestamp in UTC (naive timestamps as-is)."""
    if dt is None:
        return ""
    try:
        if getattr(dt, "tzinfo", None) is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


def _longitude_bounds(lons: list[float]) -> tuple[float, float, float]:
    """Minimal longitudinal arc covering lons: (west, east, center).

    When the arc crosses the antimeridian, west > east (e.g. 179.9, -179.8),
    matching the bbox convention used by database._bbox_clause.
    """
    uniq = sorted(set(lons))
    if len(uniq) == 1:
        return uniq[0], uniq[0], uniq[0]
    # Largest empty gap between consecutive longitudes (wrapping) is the
    # part of the circle the trail does NOT cover.
    best_gap = -1.0
    best_idx = 0
    for i in range(len(uniq)):
        cur = uniq[i]
        nxt = uniq[(i + 1) % len(uniq)]
        gap = (nxt - cur) % 360.0
        if gap > best_gap:
            best_gap = gap
            best_idx = i
    west = uniq[(best_idx + 1) % len(uniq)]
    east = uniq[best_idx]
    width = (east - west) % 360.0
    center = west + width / 2.0
    if center > 180.0:
        center -= 360.0
    return west, east, center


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
    if len(valid) <= 1 or len(valid) > 180:
        # Avoid O(N^2) CPU stall on huge multi-hundred-segment continental/regional routes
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


def _sample_points(
    points: list[tuple[float, float]], max_points: int = 25
) -> list[tuple[float, float]]:
    if len(points) <= max_points:
        return list(points)
    step = (len(points) - 1) / (max_points - 1)
    sampled = [points[round(i * step)] for i in range(max_points - 1)]
    sampled.append(points[-1])
    return sampled


def parse_gpx_bytes(
    data: bytes,
    fallback_name: str = "Untitled Trail",
    override_name: str | None = None,
) -> ParsedGPX:
    from app.security import reject_xml_entities

    reject_xml_entities(data)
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
        detected_date = _gpx_date_str(gpx.time)

    for track in gpx.tracks:
        if not detected_name and track.name and track.name.strip():
            detected_name = track.name.strip()
        # Trail distance is 2D (horizontal) haversine, matching other tools;
        # length_3d inflated steep trails (100 m across + 100 m up counted
        # as 141 m). No 3D distance figure is kept anywhere.
        distance_m += track.length_2d() or 0.0
        for seg in track.segments:
            up, down = elevation_gain_loss([p.elevation for p in seg.points])
            uphill += up
            downhill += down

        for seg in track.segments:
            if not seg.points:
                continue
            if not detected_date:
                for p in seg.points[:20]:
                    if p.time is not None:
                        detected_date = _gpx_date_str(p.time)
                        break
            for idx, p in enumerate(seg.points):
                validate_coordinate(p.latitude, p.longitude, f"track point {idx}")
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
            for idx, p in enumerate(route.points):
                validate_coordinate(p.latitude, p.longitude, f"route point {idx}")
            up, down = elevation_gain_loss([p.elevation for p in route.points])
            uphill += up
            downhill += down
            coords = [[round(p.longitude, 6), round(p.latitude, 6)] for p in route.points]
            lines.append(_downsample_coords(coords, max_points=350))
            pts = [(p.latitude, p.longitude) for p in route.points]
            all_points.extend(pts)
            for i in range(1, len(pts)):
                distance_m += haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1])

    # Fallback to waypoints (<wpt>) if neither tracks nor routes exist
    if not all_points and gpx.waypoints:
        for idx, w in enumerate(gpx.waypoints):
            validate_coordinate(w.latitude, w.longitude, f"waypoint {idx}")
        pts = [(w.latitude, w.longitude) for w in gpx.waypoints]
        all_points.extend(pts)
        coords = [[round(w.longitude, 6), round(w.latitude, 6)] for w in gpx.waypoints]
        lines.append(_downsample_coords(coords, max_points=200))

    if not all_points:
        raise ValueError("GPX file contains no track, route, or waypoint coordinates.")

    lats = [p[0] for p in all_points]
    lons = [p[1] for p in all_points]
    min_lat, max_lat = min(lats), max(lats)
    min_lon, max_lon, center_lon = _longitude_bounds(lons)

    mid_idx = len(all_points) // 2
    center_lat = all_points[mid_idx][0]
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
        sample_points=_sample_points(all_points, max_points=25),
    )


def detect_trail_activity(
    trail_name: str = "",
    source: str = "",
    notes: str = "",
    gpx_type: str = "",
    activities: str = "",
) -> str:
    """Infer primary activity ('hike', 'bike', 'horse', 'ohv', 'ski') from metadata."""
    def _norm_act(tok: str) -> str | None:
        t = tok.strip().lower()
        if not t:
            return None
        if any(w in t for w in ("ski", "snow", "piste")):
            return "ski"
        if any(w in t for w in ("4wd", "4x4", "ohv", "atv", "motor")):
            return "ohv"
        if any(w in t for w in ("mtb", "bike", "cycl")):
            return "bike"
        if any(w in t for w in ("horse", "equest")):
            return "horse"
        if any(w in t for w in ("hik", "walk", "foot")):
            return "hike"
        return None

    raw_act = str(activities or "").strip()
    tokens: list[str] = []
    if raw_act.startswith("["):
        try:
            parsed_acts = json.loads(raw_act)
            if isinstance(parsed_acts, list):
                tokens = [str(x) for x in parsed_acts]
        except Exception:
            tokens = re.split(r"[,;/|]+", raw_act)
    elif raw_act:
        tokens = re.split(r"[,;/|]+", raw_act)

    act_norm = {a for a in (_norm_act(tok) for tok in tokens) if a}
    if act_norm:
        if len(act_norm) == 1:
            return next(iter(act_norm))
        # Multiple traversal methods (e.g. Hike + Ski, Hike + Bike, Bike + Horse):
        # always default to hiking for the elevation duration estimate.
        return "hike"

    blob = f"{gpx_type} {trail_name} {source} {notes}".lower()
    if any(w in blob for w in ("4wd", "4x4", "jeep", "ohv", "atv", "off-road", "offroad", "motor")):
        return "ohv"
    if any(w in blob for w in ("mtb", "mountain bike", "bike", "biking", "cycling", "cycle", "ridewithgps", "tf:", "trailforks")):
        return "bike"
    if any(w in blob for w in ("ski", "piste", "snowshoe", "nordic", "snowmobile", "backcountry ski")):
        return "ski"
    if any(w in blob for w in ("horse", "equestrian", "bridle", "saddle")):
        return "horse"
    return "hike"


# Industry-standard pace defaults (hike = Naismith's Rule). These mirror
# AppSettings defaults in app/config.py exactly; 'Reset values' in
# Settings restores them, and estimate basis labels compare against them.
STANDARD_PACES: dict[str, dict[str, float | None]] = {
    "hike": {"flat_mph": 3.0, "climb_ft_per_hr": 2000.0},
    "bike": {"flat_mph": 8.0, "climb_ft_per_hr": 3000.0},
    "horse": {"flat_mph": 4.0, "climb_ft_per_hr": None},
    "ohv": {"flat_mph": 12.0, "climb_ft_per_hr": None},
    "ski": {"flat_mph": 4.5, "climb_ft_per_hr": None},
}

_PACE_SETTING_FIELDS = {
    "hike": ("hike_pace_mph", "hike_climb_ft_per_hr"),
    "bike": ("bike_pace_mph", "bike_climb_ft_per_hr"),
    "horse": ("horse_pace_mph", None),
    "ohv": ("ohv_pace_mph", None),
    "ski": ("ski_pace_mph", None),
}


def pace_basis(activity: str, settings: Any | None = None) -> dict[str, Any]:
    """Effective flat/climb pace for an activity + whether it is the
    standard default or the user's own Settings value. Horse/ski climb
    derives from the hike climb setting (x1.15 / x0.9, as before)."""
    act = activity if activity in STANDARD_PACES else "hike"
    std = STANDARD_PACES[act]
    flat_field, climb_field = _PACE_SETTING_FIELDS[act]
    flat = float(getattr(settings, flat_field, std["flat_mph"]) or std["flat_mph"])
    climb: float | None
    if climb_field:
        climb = float(getattr(settings, climb_field, std["climb_ft_per_hr"]) or std["climb_ft_per_hr"])
        is_std = flat == std["flat_mph"] and climb == std["climb_ft_per_hr"]
    elif act in ("horse", "ski"):
        hike_climb = float(getattr(settings, "hike_climb_ft_per_hr", 2000.0) or 2000.0)
        climb = hike_climb * (1.15 if act == "horse" else 0.9)
        is_std = flat == std["flat_mph"] and hike_climb == 2000.0
    else:  # ohv: distance only, no climb term
        climb = None
        is_std = flat == std["flat_mph"]
    return {
        "activity": act,
        "flat_mph": flat,
        "climb_ft_per_hr": round(climb) if climb else None,
        "basis": "standard" if is_std else "your settings",
    }


def estimate_activity_detail(
    distance_km: float,
    elevation_gain_m: float,
    activity: str = "hike",
    settings: Any | None = None,
) -> dict[str, Any]:
    """Estimated moving time + the pace basis behind it (for tooltips)."""
    basis = pace_basis(activity, settings)
    if distance_km <= 0:
        return {"minutes": 0, **basis}
    dist_mi = distance_km * 0.621371
    gain_ft = max(0.0, elevation_gain_m) * 3.28084
    act = basis["activity"]
    flat_floor = 1.0 if act in ("ohv", "bike", "horse") else 0.5
    hours = dist_mi / max(flat_floor, basis["flat_mph"])
    if basis["climb_ft_per_hr"]:
        climb_floor = {"bike": 300.0, "horse": 250.0}.get(act, 200.0)
        hours += gain_ft / max(climb_floor, float(basis["climb_ft_per_hr"]))
    return {"minutes": max(5, round(hours * 60)), **basis}


def estimate_activity_minutes(
    distance_km: float,
    elevation_gain_m: float,
    activity: str = "hike",
    settings: Any | None = None,
) -> int:
    """
    Activity-aware trail duration estimate in minutes.
    Hiking defaults to Naismith's Rule (3.0 mph flat + 2,000 ft/hr climb) and respects user Settings.
    """
    return estimate_activity_detail(distance_km, elevation_gain_m, activity, settings)["minutes"]


def estimate_hike_minutes(distance_km: float, elevation_gain_m: float) -> int:
    """Naismith's Rule estimate in minutes (3.0 mph horizontal + 2,000 ft/h climb)."""
    return estimate_activity_minutes(distance_km, elevation_gain_m, activity="hike")


def _is_synthetic_constant_speed(gpx: Any) -> bool:
    """
    Detect synthetic Virtual Partner timestamps embedded in Garmin planned Course files.
    Real human GPS recordings vary naturally in speed across 100m chunks (CV > 10-50%),
    whereas planned Courses run at a near-constant synthetic speed (CV < 8%).
    """
    import statistics

    chunk_speeds: list[float] = []
    for trk in gpx.tracks:
        for seg in trk.segments:
            pts = seg.points
            if len(pts) < 4:
                continue
            acc_d = 0.0
            acc_t = 0.0
            for i in range(1, len(pts)):
                p0, p1 = pts[i - 1], pts[i]
                if p0.time is None or p1.time is None:
                    acc_d = 0.0
                    acc_t = 0.0
                    continue
                dt = (p1.time - p0.time).total_seconds()
                if dt <= 0 or dt > 120:
                    acc_d = 0.0
                    acc_t = 0.0
                    continue
                acc_d += haversine_m(p0.latitude, p0.longitude, p1.latitude, p1.longitude)
                acc_t += dt
                if acc_d >= 100.0:
                    chunk_speeds.append(acc_d / acc_t)
                    acc_d = 0.0
                    acc_t = 0.0
    if len(chunk_speeds) < 4:
        return False
    mean_s = statistics.mean(chunk_speeds)
    if mean_s <= 0:
        return False
    cv = statistics.stdev(chunk_speeds) / mean_s
    return cv < 0.08


def extract_elevation_profile(
    data: bytes,
    max_points: int = 140,
    settings: Any | None = None,
    trail_name: str = "",
    source: str = "",
    notes: str = "",
    activities: str = "",
) -> dict[str, Any]:
    """Extract cumulative-distance elevation profile + min/max elevation + grade + est & recorded time."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")

    gpx = gpxpy.parse(text)
    raw_segments: list[list[tuple[float, float, float | None]]] = []
    all_times: list[Any] = []
    gpx_type = ""

    for track in gpx.tracks:
        if not gpx_type and getattr(track, "type", None):
            gpx_type = str(track.type)
        for seg in track.segments:
            if len(seg.points) >= 2:
                raw_segments.append([(p.latitude, p.longitude, p.elevation) for p in seg.points])
                for p in seg.points:
                    if p.time is not None:
                        all_times.append(p.time)
    if not raw_segments:
        for route in gpx.routes:
            if len(route.points) >= 2:
                raw_segments.append([(p.latitude, p.longitude, p.elevation) for p in route.points])

    recorded_min: int | None = None
    if len(all_times) >= 2 and not _is_synthetic_constant_speed(gpx):
        try:
            delta_s = (all_times[-1] - all_times[0]).total_seconds()
            if 60.0 <= delta_s <= 7 * 86400:
                recorded_min = round(delta_s / 60.0)
        except Exception:
            recorded_min = None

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
            "est_activity": "hike",
            "recorded_min": recorded_min,
            "start": None,
            "end": None,
        }

    # Build cumulative distance array
    cum_km = 0.0
    series: list[tuple[float, float, float, float | None]] = [
        (0.0, raw_pts[0][0], raw_pts[0][1], raw_pts[0][2])
    ]
    # Same computation path as the stored DB stats (per-segment smoothed
    # gain/loss), so profile and library numbers always agree.
    gain_m = 0.0
    loss_m = 0.0
    for seg in raw_segments:
        up, down = elevation_gain_loss([pt[2] for pt in seg])
        gain_m += up
        loss_m += down
    for i in range(1, len(raw_pts)):
        d_m = haversine_m(raw_pts[i - 1][0], raw_pts[i - 1][1], raw_pts[i][0], raw_pts[i][1])
        cum_km += d_m / 1000.0
        series.append((cum_km, raw_pts[i][0], raw_pts[i][1], raw_pts[i][2]))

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

    activity = detect_trail_activity(
        trail_name=trail_name,
        source=source,
        notes=notes,
        gpx_type=gpx_type,
        activities=activities,
    )
    est = estimate_activity_detail(cum_km, gain_m, activity=activity, settings=settings)
    est_min = est["minutes"]

    return {
        "has_elevation": has_ele,
        "profile": profile_pts,
        "min_ele_m": round(min(eles), 1) if eles else None,
        "max_ele_m": round(max(eles), 1) if eles else None,
        "avg_grade_pct": round(sum(grades) / len(grades), 1) if grades else None,
        "max_grade_pct": round(max(grades), 1) if grades else None,
        "elevation_gain_m": round(gain_m, 1),
        "elevation_loss_m": round(loss_m, 1),
        "est_hike_min": est_min,
        "est_activity": activity,
        "est_flat_mph": est["flat_mph"],
        "est_climb_ft_per_hr": est["climb_ft_per_hr"],
        "est_basis": est["basis"],
        "recorded_min": recorded_min,
        "start": {"lat": round(raw_pts[0][0], 6), "lon": round(raw_pts[0][1], 6)},
        "end": {"lat": round(raw_pts[-1][0], 6), "lon": round(raw_pts[-1][1], 6)},
    }


# Per-file recorded-pace extraction cache: parsing every GPX on every call
# was ~11 s at 200 files. Keyed by (path, mtime_ns, size) so any file change
# invalidates exactly that entry; aggregation inputs (distance/gain/name)
# are read fresh from the DB row each call.
from app.bounded_cache import BoundedTTLCache as _BoundedTTLCache

_PACE_EXTRACT_CACHE: _BoundedTTLCache = _BoundedTTLCache(maxsize=2000, ttl_seconds=None)


def _extract_pace_data(fp: Path) -> dict[str, Any] | None:
    """Parse one GPX for pace analysis: duration, type, synthetic flag, ~80 m chunks."""
    try:
        stat = fp.stat()
    except Exception:
        return None
    key = (str(fp), stat.st_mtime_ns, stat.st_size)
    cached = _PACE_EXTRACT_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        raw = fp.read_bytes()
        text = raw.decode("utf-8-sig", errors="replace")
        gpx = gpxpy.parse(text)
    except Exception:
        return None

    times: list[Any] = []
    gpx_type = ""
    for trk in gpx.tracks:
        if not gpx_type and getattr(trk, "type", None):
            gpx_type = str(trk.type)
        for seg in trk.segments:
            for pt in seg.points:
                if pt.time is not None:
                    times.append(pt.time)
    if len(times) < 2:
        result: dict[str, Any] | None = {"delta_s": None, "gpx_type": gpx_type,
                                       "synthetic": False, "chunks": []}
        _PACE_EXTRACT_CACHE[key] = result
        return result
    try:
        delta_s = (times[-1] - times[0]).total_seconds()
    except Exception:
        return None

    chunks: list[tuple[float, float, float]] = []  # (acc_d_m, acc_t_s, delta_ele_m)
    for trk in gpx.tracks:
        for seg in trk.segments:
            pts = seg.points
            if len(pts) < 4:
                continue
            acc_d = 0.0
            acc_t = 0.0
            start_e = pts[0].elevation
            for i in range(1, len(pts)):
                p0, p1 = pts[i - 1], pts[i]
                if p0.time is None or p1.time is None or p0.elevation is None or p1.elevation is None:
                    acc_d = 0.0
                    acc_t = 0.0
                    start_e = p1.elevation
                    continue
                dt = (p1.time - p0.time).total_seconds()
                if dt <= 0 or dt > 120:
                    acc_d = 0.0
                    acc_t = 0.0
                    start_e = p1.elevation
                    continue
                dm = haversine_m(p0.latitude, p0.longitude, p1.latitude, p1.longitude)
                acc_d += dm
                acc_t += dt
                if acc_d >= 80.0 and start_e is not None:
                    chunks.append((acc_d, acc_t, p1.elevation - start_e))
                    acc_d = 0.0
                    acc_t = 0.0
                    start_e = p1.elevation

    result = {
        "delta_s": delta_s,
        "gpx_type": gpx_type,
        "synthetic": _is_synthetic_constant_speed(gpx),
        "chunks": chunks,
    }
    _PACE_EXTRACT_CACHE[key] = result
    return result


def analyze_recorded_paces(
    trails: list[dict[str, Any]],
    climb_ft_per_hr: float = 2000.0,
) -> dict[str, Any]:
    """
    Analyze all imported library trails that contain GPX timestamps and directly
    measure flat pace (|grade| <= 3%) and uphill climb rate (grade >= 5%) from
    the GPS trackpoint segments, plus overall raw average speed per activity.
    """
    from pathlib import Path

    buckets: dict[str, dict[str, float]] = {}
    scanned = 0
    used = 0
    # Moving-speed bounds (mph) per activity to exclude standing-still pauses & GPS spikes
    speed_bounds = {
        "hike": (0.8, 6.5),
        "bike": (2.0, 35.0),
        "horse": (1.0, 15.0),
        "ohv": (1.5, 55.0),
        "ski": (0.8, 25.0),
    }

    for t in trails:
        fp = Path(str(t.get("file_path") or ""))
        if not fp.exists() or not fp.is_file():
            continue
        scanned += 1
        extracted = _extract_pace_data(fp)
        if extracted is None or extracted["delta_s"] is None:
            continue
        if "_course" in str(t.get("source_id") or "").lower() or extracted["synthetic"]:
            continue
        delta_s = float(extracted["delta_s"])
        if delta_s < 180.0 or delta_s > 24 * 3600.0:
            continue

        dist_km = float(t.get("distance_km") or 0.0)
        if dist_km < 0.3:
            continue
        dist_mi = dist_km * 0.621371
        gain_ft = max(0.0, float(t.get("elevation_gain_m") or 0.0)) * 3.28084
        hours = delta_s / 3600.0

        act = detect_trail_activity(
            trail_name=str(t.get("name") or ""),
            source=str(t.get("source") or ""),
            notes=str(t.get("notes") or ""),
            gpx_type=extracted["gpx_type"],
        )
        min_spd, max_spd = speed_bounds.get(act, (0.8, 10.0))

        b = buckets.setdefault(
            act,
            {
                "count": 0.0,
                "dist_mi": 0.0,
                "gain_ft": 0.0,
                "hours": 0.0,
                "flat_mi": 0.0,
                "flat_hr": 0.0,
                "up_ft": 0.0,
                "up_hr": 0.0,
            },
        )
        b["count"] += 1.0
        b["dist_mi"] += dist_mi
        b["gain_ft"] += gain_ft
        b["hours"] += hours
        used += 1

        for acc_d, acc_t, de in extracted["chunks"]:
            seg_mi = acc_d * 0.000621371
            seg_hr = acc_t / 3600.0
            spd_mph = seg_mi / seg_hr if seg_hr > 0 else 0.0
            grade = (de / acc_d) * 100.0
            if min_spd <= spd_mph <= max_spd:
                if abs(grade) <= 3.0:
                    b["flat_mi"] += seg_mi
                    b["flat_hr"] += seg_hr
                elif grade >= 5.0 and de > 0:
                    b["up_ft"] += de * 3.28084
                    b["up_hr"] += seg_hr

    labels = {
        "hike": "Hiking",
        "bike": "Bike / MTB",
        "horse": "Horse",
        "ohv": "4WD / OHV",
        "ski": "Ski / Snow",
    }
    summary: list[dict[str, Any]] = []
    for act in ("hike", "bike", "horse", "ohv", "ski"):
        b = buckets.get(act)
        if not b or b["count"] <= 0 or b["hours"] <= 0:
            continue

        raw_avg_mph = round(b["dist_mi"] / b["hours"], 2)
        # Sufficiency gates for one-click 'Use my stats': only buckets
        # with real measured flat/climb data may overwrite Settings.
        # OHV has no climb term; its raw average is the flat value.
        flat_sufficient = b["flat_hr"] >= 0.05 or act == "ohv"
        flat_pace_mph = round(b["flat_mi"] / b["flat_hr"], 2) if b["flat_hr"] >= 0.05 else raw_avg_mph
        climb_fph: int | None = None
        climb_sufficient = act != "ohv" and b["up_hr"] >= 0.05 and b["up_ft"] >= 100.0
        if climb_sufficient:
            climb_fph = round(b["up_ft"] / b["up_hr"])

        summary.append(
            {
                "activity": act,
                "label": labels[act],
                "count": int(b["count"]),
                "total_mi": round(b["dist_mi"], 1),
                "total_gain_ft": round(b["gain_ft"]),
                "naismith_pace_mph": flat_pace_mph,
                "fit_climb_fph": climb_fph,
                "raw_avg_mph": raw_avg_mph,
                "flat_sufficient": flat_sufficient,
                "climb_sufficient": climb_sufficient,
                "flat_hours": round(b["flat_hr"], 3),
                "climb_hours": round(b["up_hr"], 3),
                "standard_flat_mph": STANDARD_PACES[act]["flat_mph"],
                "standard_climb_ft_per_hr": STANDARD_PACES[act]["climb_ft_per_hr"],
            }
        )

    return {
        "scanned_trails": scanned,
        "recorded_trails": used,
        "climb_ft_per_hr": climb_ft_per_hr,
        "activities": summary,
    }
