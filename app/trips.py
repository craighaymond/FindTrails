"""My Trips & Regional Route Planner: ordered collections of library trails,
area candidate pools, non-destructive loop/trail slicing, user-confirmed
reversals, 3D DEM + OSM connector legs, and Super-Set GPX generation.

A trip is a playlist, not a destructive copy: membership rows reference library
trails, removing or slicing/reversing a trail in a trip never mutates or deletes
the library GPX file on disk, and deleting a library trail cascades its
memberships and adjacent connectors away.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

import gpxpy
import gpxpy.gpx

from app.bounded_cache import BoundedTTLCache
from app.config import load_settings
from app.connector import (CONNECTOR_PROFILES, PROFILE_ORDER, ConnectorRules,
                           compute_connector_variants,
                           search_corridor_bounds, suggest_trail_reversals)
from app.database import (
    _parse_activities,
    count_unnamed_in_bbox,
    get_db,
    get_discovered_trail_by_key,
    get_existing_source_keys_for,
    get_trail_by_id,
    get_trail_by_source,
    list_trails_in_bbox,
    query_discovered_in_bbox,
)
from app.geometry import simplify_geojson
from app.gpx_utils import (
    detect_trail_activity,
    elevation_gain_loss,
    estimate_activity_detail,
    haversine_m,
)

_GPX_PROFILE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=256, ttl_seconds=None)

MAX_TRIP_NAME = 120
MAX_TRIP_NOTES = 2000
MAX_MEMBER_NOTE = 500
MAX_DAY_LABEL = 40
MAX_AREA_LABEL = 160
MAX_TRIP_TRAILS = 500


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_date(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ValueError(f"{field} must be a date like 2027-04-12")


def _validate_trip_fields(name: Any, start: Any, end: Any, notes: Any) -> tuple[str, str, str, str]:
    clean_name = str(name or "").strip()[:MAX_TRIP_NAME]
    if not clean_name:
        raise ValueError("Trip name is required")
    start_date = _clean_date(start, "Start date")
    end_date = _clean_date(end, "End date")
    if start_date and end_date and end_date < start_date:
        raise ValueError("End date is before the start date")
    return clean_name, start_date, end_date, str(notes or "").strip()[:MAX_TRIP_NOTES]


def _clean_area_bbox(raw: Any) -> tuple[float, float, float, float] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        s, n, w, e = raw.get("south"), raw.get("north"), raw.get("west"), raw.get("east")
    elif isinstance(raw, (list, tuple)) and len(raw) == 4:
        s, n, w, e = raw
    else:
        raise ValueError("area_bbox must contain south, north, west, east")
    if s is None or n is None or w is None or e is None:
        return None
    sf, nf, wf, ef = float(s), float(n), float(w), float(e)
    if not all(math.isfinite(v) for v in (sf, nf, wf, ef)):
        raise ValueError("area_bbox coordinates must be finite numbers")
    sf = max(-89.9, min(89.9, sf))
    nf = max(-89.9, min(89.9, nf))
    if sf >= nf:
        raise ValueError("Invalid area_bbox latitude bounds")
    if wf < -180.0 or wf > 180.0:
        wf = ((wf + 180.0) % 360.0) - 180.0
    if ef < -180.0 or ef > 180.0:
        ef = ((ef + 180.0) % 360.0) - 180.0
    if abs(wf - ef) < 1e-6:
        raise ValueError("Invalid area_bbox longitude bounds")
    return (round(sf, 6), round(nf, 6), round(wf, 6), round(ef, 6))


_TRIP_TOTALS = """
    COUNT(tt.trail_id) AS trail_count,
    COALESCE(SUM(t.distance_km), 0) AS total_distance_km,
    COALESCE(SUM(t.elevation_gain_m), 0) AS total_elevation_gain_m
"""


def _parse_rules_json(raw_json: Any) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            obj = json.loads(raw_json)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = {}
    elif isinstance(raw_json, dict):
        parsed = raw_json
    return ConnectorRules.from_dict(parsed).to_dict()


def _trip_row(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["archived"] = bool(item.get("archived"))
    item["trail_count"] = int(item.get("trail_count") or 0)
    item["total_distance_km"] = round(float(item.get("total_distance_km") or 0), 3)
    item["total_elevation_gain_m"] = round(float(item.get("total_elevation_gain_m") or 0), 1)

    s = item.pop("area_south", None)
    n = item.pop("area_north", None)
    w = item.pop("area_west", None)
    e = item.pop("area_east", None)
    if s is not None and n is not None and w is not None and e is not None:
        item["area_bbox"] = {"south": float(s), "north": float(n), "west": float(w), "east": float(e)}
    else:
        item["area_bbox"] = None
    item["area_label"] = str(item.get("area_label") or "")
    raw_rules = item.pop("connector_rules_json", "")
    item["connector_rules"] = _parse_rules_json(raw_rules)
    return item


def _flatten_geojson_with_breaks(
    geojson_obj: Any,
) -> tuple[list[list[float]], list[int]]:
    """Flatten LineString/MultiLineString coordinates while recording indices
    where disconnected segments begin so multi-segment trails never get bridged
    with a straight line across empty space."""
    if not isinstance(geojson_obj, dict):
        return [], []
    gtype = geojson_obj.get("type")
    coords = geojson_obj.get("coordinates") or []
    flat: list[list[float]] = []
    breaks: list[int] = []
    if gtype == "LineString":
        for pt in coords:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                flat.append([float(pt[0]), float(pt[1])])
    elif gtype == "MultiLineString":
        for seg in coords:
            if not isinstance(seg, list):
                continue
            seg_pts = [
                [float(pt[0]), float(pt[1])]
                for pt in seg
                if isinstance(pt, (list, tuple)) and len(pt) >= 2
            ]
            if not seg_pts:
                continue
            if flat:
                if flat[-1][0] == seg_pts[0][0] and flat[-1][1] == seg_pts[0][1]:
                    seg_pts = seg_pts[1:]
                else:
                    breaks.append(len(flat))
            flat.extend(seg_pts)
    return flat, breaks


def _flatten_geojson_coords(geojson_obj: Any) -> list[list[float]]:
    flat, _ = _flatten_geojson_with_breaks(geojson_obj)
    return flat


def _polyline_cum_km(
    flat: list[list[float]], segment_breaks: list[int] | None = None
) -> list[float]:
    if not flat:
        return []
    brk_set = set(segment_breaks or ())
    cum = [0.0]
    acc = 0.0
    for i in range(1, len(flat)):
        if i not in brk_set:
            acc += haversine_m(flat[i - 1][1], flat[i - 1][0], flat[i][1], flat[i][0]) / 1000.0
        cum.append(acc)
    return cum


def _build_sliced_geojson(
    flat: list[list[float]],
    segment_breaks: list[int],
    s_idx: int,
    e_idx: int,
    reversed_flag: bool,
) -> dict[str, Any]:
    breaks = [b for b in segment_breaks if s_idx < b <= e_idx]
    segs: list[list[list[float]]] = []
    cur = s_idx
    for brk in breaks:
        piece = flat[cur:brk]
        if len(piece) >= 2:
            segs.append(piece)
        cur = brk
    tail = flat[cur : e_idx + 1]
    if len(tail) >= 2:
        segs.append(tail)
    if not segs:
        segs = [flat[s_idx : e_idx + 1]]
    if reversed_flag:
        segs = [list(reversed(seg)) for seg in reversed(segs)]
    if len(segs) == 1:
        return {"type": "LineString", "coordinates": segs[0]}
    return {"type": "MultiLineString", "coordinates": segs}


def _slice_point_index(
    cum: list[float],
    latlons: list[tuple[float, float]],
    target_arc: float,
    coord: tuple[float, float] | None,
    lo: int = 0,
    hi: int | None = None,
) -> int:
    """Index of the full-resolution point a stored-geometry slice endpoint means.

    Slice endpoints are vertices of the stored (downsampled) geojson, so the
    exact full-res point exists in the GPX: prefer a recorded point matching
    the endpoint's coordinates, using the arc-length fraction only to pick
    between repeated matches on self-overlapping trails. Mapping the
    fraction alone onto the full-res geometry drifts (the downsampled
    polyline is shorter and shortens non-uniformly), which dropped recorded
    points at one end of a slice and overshot the junction at the other.
    Falls back to the fraction-nearest point when no recorded point matches
    (e.g. the library file changed after the trim was set).
    """
    hi = len(cum) if hi is None else hi
    nearest = min(range(lo, hi), key=lambda k: abs(cum[k] - target_arc))
    if coord is None:
        return nearest
    matches = [
        k
        for k in range(lo, hi)
        if haversine_m(latlons[k][0], latlons[k][1], coord[0], coord[1]) < 1.0
    ]
    if not matches:
        return nearest
    return min(matches, key=lambda k: abs(cum[k] - target_arc))


def _load_gpx_cum_and_ele(
    file_path: str | None,
) -> tuple[list[float], list[float | None], list[tuple[float, float]]] | None:
    """Return cached (cum_km, elevations, latlons) for full-resolution GPX track points."""
    if not file_path:
        return None
    fp = Path(str(file_path))
    try:
        st = fp.stat()
    except OSError:
        return None
    cache_key = (str(fp), st.st_mtime_ns, st.st_size)
    cached = _GPX_PROFILE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        raw = fp.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        parsed = gpxpy.parse(text)
    except Exception:
        return None

    latlons: list[tuple[float, float]] = []
    eles: list[float | None] = []
    for trk in parsed.tracks:
        for seg in trk.segments:
            for p in seg.points:
                latlons.append((float(p.latitude), float(p.longitude)))
                eles.append(float(p.elevation) if p.elevation is not None else None)
    if not latlons:
        for rte in parsed.routes:
            for p in rte.points:
                latlons.append((float(p.latitude), float(p.longitude)))
                eles.append(float(p.elevation) if p.elevation is not None else None)
    if len(latlons) < 2:
        return None

    cum_km = [0.0]
    acc = 0.0
    for i in range(1, len(latlons)):
        acc += haversine_m(latlons[i - 1][0], latlons[i - 1][1], latlons[i][0], latlons[i][1]) / 1000.0
        cum_km.append(acc)
    res = (cum_km, eles, latlons)
    _GPX_PROFILE_CACHE[cache_key] = res
    return res


def _compute_sliced_gpx_stats(
    file_path: str | None,
    start_frac: float,
    end_frac: float,
    reversed_flag: bool,
    start_coord: tuple[float, float] | None = None,
    end_coord: tuple[float, float] | None = None,
) -> tuple[float, float, float] | None:
    """Compute exact (distance_km, elevation_gain_m, elevation_loss_m) for a sliced/reversed GPX."""
    loaded = _load_gpx_cum_and_ele(file_path)
    if not loaded:
        return None
    cum_km, eles, latlons = loaded
    total_km = cum_km[-1]
    if total_km <= 0 or len(cum_km) < 2:
        return None
    target_s = max(0.0, min(1.0, start_frac)) * total_km
    target_e = max(0.0, min(1.0, end_frac)) * total_km
    s_i = _slice_point_index(cum_km, latlons, target_s, start_coord, hi=len(cum_km) - 1)
    e_i = _slice_point_index(cum_km, latlons, target_e, end_coord, lo=s_i + 1)
    dist_km = max(0.01, cum_km[e_i] - cum_km[s_i])
    sliced_eles = eles[s_i : e_i + 1]
    if reversed_flag:
        sliced_eles = list(reversed(sliced_eles))
    has_ele = any(e is not None for e in sliced_eles)
    if not has_ele:
        return None
    up_m, down_m = elevation_gain_loss(sliced_eles)
    return dist_km, up_m, down_m


def _apply_member_slice_and_direction(
    item: dict[str, Any], raw_geojson: Any, include_geojson: bool
) -> None:
    """Compute effective sliced/reversed endpoints, distance, gain, and optional geojson."""
    item["reversed"] = bool(item.get("reversed"))
    full_dist = float(item.get("distance_km") or 0.0)
    full_gain = float(item.get("elevation_gain_m") or 0.0)
    full_loss = float(item.get("elevation_loss_m") or 0.0)
    item["full_distance_km"] = round(full_dist, 3)
    item["full_elevation_gain_m"] = round(full_gain, 1)

    flat, seg_breaks = _flatten_geojson_with_breaks(raw_geojson)
    n_pts = len(flat)
    item["total_vertex_count"] = n_pts

    raw_ts = item.get("trim_start_idx")
    raw_te = item.get("trim_end_idx")
    s_idx = 0
    e_idx = max(0, n_pts - 1)
    is_trimmed = False

    if n_pts >= 2 and (raw_ts is not None or raw_te is not None):
        cs = max(0, min(n_pts - 2, int(raw_ts) if raw_ts is not None else 0))
        ce = max(cs + 1, min(n_pts - 1, int(raw_te) if raw_te is not None else (n_pts - 1)))
        if cs > 0 or ce < n_pts - 1:
            s_idx, e_idx = cs, ce
            is_trimmed = True

    item["trim_start_idx"] = s_idx if is_trimmed else None
    item["trim_end_idx"] = e_idx if is_trimmed else None
    item["is_trimmed"] = is_trimmed

    if n_pts >= 2:
        cum = _polyline_cum_km(flat, seg_breaks)
        total_poly_km = cum[-1] if cum[-1] > 0 else full_dist
        start_frac = (cum[s_idx] / total_poly_km) if total_poly_km > 0 else 0.0
        end_frac = (cum[e_idx] / total_poly_km) if total_poly_km > 0 else 1.0
        item["trim_start_frac"] = round(start_frac, 6)
        item["trim_end_frac"] = round(end_frac, 6)

        sliced = flat[s_idx : e_idx + 1]
        if is_trimmed:
            exact = _compute_sliced_gpx_stats(
                item.get("file_path"),
                start_frac,
                end_frac,
                item["reversed"],
                start_coord=(sliced[0][1], sliced[0][0]),
                end_coord=(sliced[-1][1], sliced[-1][0]),
            )
            if exact is not None:
                item["distance_km"] = round(exact[0], 3)
                item["elevation_gain_m"] = round(exact[1], 1)
                item["elevation_loss_m"] = round(exact[2], 1)
            else:
                sliced_km = max(0.01, cum[e_idx] - cum[s_idx])
                ratio = min(1.0, sliced_km / total_poly_km) if total_poly_km > 0 else 1.0
                item["distance_km"] = round(sliced_km, 3)
                est_gain = round(full_gain * ratio, 1)
                est_loss = round(full_loss * ratio, 1)
                if item["reversed"]:
                    item["elevation_gain_m"], item["elevation_loss_m"] = est_loss, est_gain
                else:
                    item["elevation_gain_m"], item["elevation_loss_m"] = est_gain, est_loss
            lats = [pt[1] for pt in sliced]
            lons = [pt[0] for pt in sliced]
            item["min_lat"], item["max_lat"] = min(lats), max(lats)
            item["min_lon"], item["max_lon"] = min(lons), max(lons)
        elif item["reversed"]:
            item["elevation_gain_m"] = round(full_loss, 1)
            item["elevation_loss_m"] = round(full_gain, 1)

        raw_start = (round(sliced[0][1], 6), round(sliced[0][0], 6))
        raw_end = (round(sliced[-1][1], 6), round(sliced[-1][0], 6))
        eff_start = raw_end if item["reversed"] else raw_start
        eff_end = raw_start if item["reversed"] else raw_end

        item["raw_sliced_start"] = [raw_start[0], raw_start[1]]
        item["raw_sliced_end"] = [raw_end[0], raw_end[1]]
        item["effective_start_lat"], item["effective_start_lon"] = eff_start
        item["effective_end_lat"], item["effective_end_lon"] = eff_end

        if is_trimmed:
            orig_rt = str(item.get("route_type") or "").strip().lower()
            if haversine_m(raw_start[0], raw_start[1], raw_end[0], raw_end[1]) > 100.0:
                if orig_rt == "loop":
                    item["route_type"] = "Partial Loop"
                elif orig_rt in ("out & back", "out-and-back", "out and back"):
                    item["route_type"] = "One-Way"

        if include_geojson:
            if is_trimmed or item["reversed"]:
                item["geojson"] = _build_sliced_geojson(
                    flat, seg_breaks, s_idx, e_idx, item["reversed"]
                )
            else:
                item["geojson"] = raw_geojson
    else:
        slat = float(item.get("start_lat") or 0.0)
        slon = float(item.get("start_lon") or 0.0)
        elat = float(item.get("end_lat") or slat)
        elon = float(item.get("end_lon") or slon)
        item["trim_start_frac"] = 0.0
        item["trim_end_frac"] = 1.0
        item["raw_sliced_start"] = [slat, slon]
        item["raw_sliced_end"] = [elat, elon]
        if item["reversed"]:
            item["effective_start_lat"], item["effective_start_lon"] = elat, elon
            item["effective_end_lat"], item["effective_end_lon"] = slat, slon
        else:
            item["effective_start_lat"], item["effective_start_lon"] = slat, slon
            item["effective_end_lat"], item["effective_end_lon"] = elat, elon
        if include_geojson:
            item["geojson"] = raw_geojson

    if not include_geojson:
        item.pop("geojson", None)


def _clear_trip_connectors_conn(conn: Any, trip_id: int) -> None:
    conn.execute("DELETE FROM trip_connectors WHERE trip_id = ?", (trip_id,))
    conn.execute("DELETE FROM trip_connector_variants WHERE trip_id = ?", (trip_id,))


def list_trips(include_archived: bool = False) -> list[dict[str, Any]]:
    """Upcoming dated trips first, then undated, then past; archived last."""
    where = "" if include_archived else "WHERE tr.archived = 0"
    today = date.today().isoformat()
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT tr.*, {_TRIP_TOTALS}
            FROM trips tr
            LEFT JOIN trip_trails tt ON tt.trip_id = tr.id
            LEFT JOIN trails t ON t.id = tt.trail_id
            {where}
            GROUP BY tr.id
            ORDER BY tr.archived ASC,
                     CASE
                       WHEN tr.start_date <> '' AND COALESCE(NULLIF(tr.end_date, ''), tr.start_date) >= ? THEN 0
                       WHEN tr.start_date = '' THEN 1
                       ELSE 2
                     END ASC,
                     CASE WHEN tr.start_date <> '' THEN tr.start_date ELSE '' END ASC,
                     CASE WHEN tr.start_date = '' THEN tr.updated_at ELSE '' END DESC,
                     tr.name ASC
            """,
            (today,),
        ).fetchall()
    trips = [_trip_row(r) for r in rows]
    if trips:
        settings = load_settings()
        ids = [t["id"] for t in trips]
        marks = ",".join("?" * len(ids))
        with get_db() as conn:
            mem = conn.execute(
                f"""SELECT tt.trip_id, tt.reversed, tt.trim_start_idx, tt.trim_end_idx,
                           t.name, t.source, t.activities, t.file_path,
                           t.distance_km, t.elevation_gain_m, t.elevation_loss_m,
                           t.start_lat, t.start_lon, t.end_lat, t.end_lon, t.geojson
                    FROM trip_trails tt JOIN trails t ON t.id = tt.trail_id
                    WHERE tt.trip_id IN ({marks})""", ids).fetchall()
            conn_agg = conn.execute(
                f"""SELECT trip_id,
                           COALESCE(SUM(distance_km), 0) AS cdist,
                           COALESCE(SUM(elevation_gain_m), 0) AS cgain
                    FROM trip_connectors
                    WHERE trip_id IN ({marks}) AND status = 'ok'
                    GROUP BY trip_id""", ids).fetchall()
        conn_by_trip = {
            int(r["trip_id"]): (float(r["cdist"] or 0.0), float(r["cgain"] or 0.0))
            for r in conn_agg
        }
        totals_min: dict[int, int] = {}
        totals_dist: dict[int, float] = {}
        totals_gain: dict[int, float] = {}
        for m in mem:
            tid = int(m["trip_id"])
            item = dict(m)
            is_trimmed = item.get("trim_start_idx") is not None or item.get("trim_end_idx") is not None
            if is_trimmed:
                try:
                    raw_geo = json.loads(item["geojson"]) if item.get("geojson") else None
                except (TypeError, ValueError):
                    raw_geo = None
                _apply_member_slice_and_direction(item, raw_geo, include_geojson=False)
            eff_d = float(item.get("distance_km") or 0.0)
            eff_g = float(item.get("elevation_gain_m") or 0.0)
            totals_dist[tid] = totals_dist.get(tid, 0.0) + eff_d
            totals_gain[tid] = totals_gain.get(tid, 0.0) + eff_g
            act = detect_trail_activity(
                trail_name=str(item.get("name") or ""), source=str(item.get("source") or ""),
                activities=", ".join(_parse_activities(item.get("activities"))))
            totals_min[tid] = totals_min.get(tid, 0) + estimate_activity_detail(
                eff_d, eff_g, activity=act, settings=settings)["minutes"]
        for t in trips:
            tid = int(t["id"])
            eff_d = totals_dist.get(tid, 0.0)
            eff_g = totals_gain.get(tid, 0.0)
            cdist, cgain = conn_by_trip.get(tid, (0.0, 0.0))
            t["total_distance_km"] = round(eff_d, 3)
            t["total_elevation_gain_m"] = round(eff_g, 1)
            t["connector_distance_km"] = round(cdist, 3)
            t["connector_elevation_gain_m"] = round(cgain, 1)
            t["combined_distance_km"] = round(eff_d + cdist, 3)
            t["combined_elevation_gain_m"] = round(eff_g + cgain, 1)
            t["total_est_minutes"] = totals_min.get(tid, 0)
    return trips


def get_trip(trip_id: int, include_geojson: bool = False) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            f"""
            SELECT tr.*, {_TRIP_TOTALS}
            FROM trips tr
            LEFT JOIN trip_trails tt ON tt.trip_id = tr.id
            LEFT JOIN trails t ON t.id = tt.trail_id
            WHERE tr.id = ?
            GROUP BY tr.id
            """,
            (trip_id,),
        ).fetchone()
        if not row:
            return None
        trip = _trip_row(row)
        members = conn.execute(
            """
            SELECT tt.position, tt.day_date, tt.day_label, tt.note AS trip_note,
                   tt.reversed, tt.trim_start_idx, tt.trim_end_idx,
                   t.id, t.name, t.filename, t.file_path, t.country, t.state,
                   t.source, t.distance_km, t.elevation_gain_m,
                   t.elevation_loss_m, t.route_type, t.difficulty,
                   t.activities, t.min_lat, t.max_lat, t.min_lon, t.max_lon,
                   t.start_lat, t.start_lon, t.end_lat, t.end_lon, t.geojson
            FROM trip_trails tt
            JOIN trails t ON t.id = tt.trail_id
            WHERE tt.trip_id = ?
            ORDER BY tt.position ASC, tt.trail_id ASC
            """,
            (trip_id,),
        ).fetchall()
        conn_rows = conn.execute(
            """
            SELECT * FROM trip_connectors
            WHERE trip_id = ?
            ORDER BY leg_index ASC
            """,
            (trip_id,),
        ).fetchall()
        var_rows = conn.execute(
            "SELECT * FROM trip_connector_variants WHERE trip_id = ?"
            " ORDER BY leg_index ASC",
            (trip_id,),
        ).fetchall()

    trails = []
    settings = load_settings()
    total_est_min = 0
    eff_dist_sum = 0.0
    eff_gain_sum = 0.0
    for m in members:
        item = dict(m)
        item["activities"] = _parse_activities(item.get("activities"))
        try:
            raw_geo = json.loads(item["geojson"]) if item.get("geojson") else None
        except (TypeError, ValueError):
            raw_geo = None
        _apply_member_slice_and_direction(item, raw_geo, include_geojson=include_geojson)
        eff_dist_sum += float(item.get("distance_km") or 0.0)
        eff_gain_sum += float(item.get("elevation_gain_m") or 0.0)
        act = detect_trail_activity(
            trail_name=str(item.get("name") or ""),
            source=str(item.get("source") or ""),
            activities=", ".join(item["activities"]),
        )
        est = estimate_activity_detail(
            float(item.get("distance_km") or 0),
            float(item.get("elevation_gain_m") or 0),
            activity=act,
            settings=settings,
        )
        item["est_minutes"] = est["minutes"]
        item["est_activity"] = act
        item["est_flat_mph"] = est["flat_mph"]
        item["est_climb_ft_per_hr"] = est["climb_ft_per_hr"]
        item["est_basis"] = est["basis"]
        total_est_min += est["minutes"]
        trails.append(item)

    trip["trails"] = trails
    trip["total_est_minutes"] = total_est_min
    trip["total_distance_km"] = round(eff_dist_sum, 3)
    trip["total_elevation_gain_m"] = round(eff_gain_sum, 1)

    trip_trail_ids = {int(m["id"]) for m in trails}
    trip_trail_norms = {" ".join(str(m.get("name") or "").strip().lower().split()) for m in trails}
    trail_norm_by_id = {
        int(m["id"]): " ".join(str(m.get("name") or "").strip().lower().split()) for m in trails
    }

    def _parse_used_trails(raw_json: Any, from_id: int | None, to_id: int | None) -> list[dict[str, Any]]:
        try:
            items = json.loads(raw_json or "[]")
        except (TypeError, ValueError):
            items = []
        if not isinstance(items, list):
            return []
        end_ids = {x for x in (from_id, to_id) if x is not None}
        end_norms = {trail_norm_by_id.get(x, "") for x in end_ids} - {""}
        cleaned: list[dict[str, Any]] = []
        for ut in items:
            if not isinstance(ut, dict) or not ut.get("name"):
                continue
            ut_tid = ut.get("trail_id")
            ut_norm = " ".join(str(ut.get("name") or "").strip().lower().split())
            if (ut_tid is not None and int(ut_tid) in end_ids) or (ut_norm and ut_norm in end_norms):
                continue
            item = dict(ut)
            item["in_trip"] = bool(
                (ut_tid is not None and int(ut_tid) in trip_trail_ids)
                or (ut_norm and ut_norm in trip_trail_norms)
            )
            cleaned.append(item)
        return cleaned

    connectors: list[dict[str, Any]] = []
    conn_dist_sum = 0.0
    conn_gain_sum = 0.0
    for cr in conn_rows:
        cd = dict(cr)
        try:
            cd["warnings"] = json.loads(cd.pop("warnings_json", "[]") or "[]")
        except (TypeError, ValueError):
            cd["warnings"] = []
        from_tid = int(cd["from_trail_id"]) if cd.get("from_trail_id") is not None else None
        to_tid = int(cd["to_trail_id"]) if cd.get("to_trail_id") is not None else None
        cd["used_trails"] = _parse_used_trails(cd.pop("used_trails_json", "[]"), from_tid, to_tid)
        raw_cgeo = cd.get("geojson") or ""
        if include_geojson and raw_cgeo:
            try:
                cd["geojson"] = json.loads(raw_cgeo)
            except (TypeError, ValueError):
                cd["geojson"] = None
        else:
            cd.pop("geojson", None)
        _sc = {k: cd.pop(f"search_{k}", None) for k in
               ("south", "north", "west", "east", "cell_m", "rows", "cols")}
        cd["search_corridor"] = (
            _sc if all(_sc[k] is not None for k in ("south", "north", "west", "east"))
            else None
        )
        if cd.get("status") == "ok":
            conn_dist_sum += float(cd.get("distance_km") or 0.0)
            conn_gain_sum += float(cd.get("elevation_gain_m") or 0.0)
        variants = []
        for vr in var_rows:
            if int(vr["leg_index"]) != int(cd["leg_index"]):
                continue
            vd = dict(vr)
            try:
                vd["warnings"] = json.loads(vd.pop("warnings_json", "[]") or "[]")
            except (TypeError, ValueError):
                vd["warnings"] = []
            vd["used_trails"] = _parse_used_trails(
                vd.pop("used_trails_json", "[]"), from_tid, to_tid
            )
            vd["profile_label"] = str(
                CONNECTOR_PROFILES.get(vd["profile"], {}).get("label") or vd["profile"])
            vd["selected"] = bool(vd.get("selected"))
            raw_vgeo = vd.get("geojson") or ""
            if include_geojson and raw_vgeo:
                try:
                    vd["geojson"] = json.loads(raw_vgeo)
                except (TypeError, ValueError):
                    vd["geojson"] = None
            else:
                vd.pop("geojson", None)
            variants.append(vd)
        order = {name: i for i, name in enumerate(PROFILE_ORDER)}
        variants.sort(key=lambda v: order.get(v["profile"], 99))
        cd["variants"] = variants
        sel = next((v for v in variants if v["selected"]), None)
        cd["selected_profile"] = sel["profile"] if sel else "balanced"
        cd["deduped_profiles"] = [
            {"profile": v["profile"], "profile_label": v["profile_label"],
             "deduped_into": v.get("deduped_into") or ""}
            for v in variants if v.get("status") == "deduped"]
        connectors.append(cd)

    trip["connectors"] = connectors
    trip["connector_distance_km"] = round(conn_dist_sum, 3)
    trip["connector_elevation_gain_m"] = round(conn_gain_sum, 1)
    trip["combined_distance_km"] = round(eff_dist_sum + conn_dist_sum, 3)
    trip["combined_elevation_gain_m"] = round(eff_gain_sum + conn_gain_sum, 1)
    saved = get_trail_by_source("planned_trip", f"trip:{trip_id}")
    trip["combined_saved_trail"] = (
        {"id": saved["id"], "name": saved["name"]} if saved else None
    )
    return trip


def create_trip(
    name: Any,
    start_date: Any = "",
    end_date: Any = "",
    notes: Any = "",
    *,
    area_bbox: Any = None,
    area_label: Any = "",
    connector_rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clean = _validate_trip_fields(name, start_date, end_date, notes)
    bbox = _clean_area_bbox(area_bbox)
    clean_area_label = str(area_label or "").strip()[:MAX_AREA_LABEL]
    rules_json = (
        json.dumps(ConnectorRules.from_dict(connector_rules).to_dict(), separators=(",", ":"))
        if connector_rules
        else ""
    )
    now = _now()
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO trips (name, start_date, end_date, notes, archived,"
            " area_south, area_north, area_west, area_east, area_label, connector_rules_json,"
            " created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                *clean,
                bbox[0] if bbox else None,
                bbox[1] if bbox else None,
                bbox[2] if bbox else None,
                bbox[3] if bbox else None,
                clean_area_label,
                rules_json,
                now,
                now,
            ),
        )
        trip_id = int(cur.lastrowid)
    return get_trip(trip_id)  # type: ignore[return-value]


def update_trip(trip_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        if not row:
            return None
        merged = dict(row)
        for key in ("name", "start_date", "end_date", "notes"):
            if key in fields and fields[key] is not None:
                merged[key] = fields[key]
        clean = _validate_trip_fields(
            merged["name"], merged["start_date"], merged["end_date"], merged["notes"]
        )
        archived = merged["archived"]
        if "archived" in fields and fields["archived"] is not None:
            archived = 1 if fields["archived"] else 0

        s, n, w, e = (
            merged.get("area_south"),
            merged.get("area_north"),
            merged.get("area_west"),
            merged.get("area_east"),
        )
        if "area_bbox" in fields:
            bbox = _clean_area_bbox(fields["area_bbox"])
            s, n, w, e = bbox if bbox else (None, None, None, None)

        area_label = merged.get("area_label") or ""
        if "area_label" in fields and fields["area_label"] is not None:
            area_label = str(fields["area_label"]).strip()[:MAX_AREA_LABEL]

        rules_json = merged.get("connector_rules_json") or ""
        if "connector_rules" in fields and fields["connector_rules"] is not None:
            rules_json = json.dumps(
                ConnectorRules.from_dict(fields["connector_rules"]).to_dict(),
                separators=(",", ":"),
            )

        conn.execute(
            "UPDATE trips SET name = ?, start_date = ?, end_date = ?, notes = ?,"
            " archived = ?, area_south = ?, area_north = ?, area_west = ?, area_east = ?,"
            " area_label = ?, connector_rules_json = ?, updated_at = ? WHERE id = ?",
            (*clean, archived, s, n, w, e, area_label, rules_json, _now(), trip_id),
        )
        new_start, new_end = clean[1], clean[2]
        cleared_dates = 0
        if new_start or new_end:
            clauses: list[str] = []
            params: list[Any] = []
            if new_start:
                clauses.append("day_date < ?")
                params.append(new_start)
            if new_end:
                clauses.append("day_date > ?")
                params.append(new_end)
            cur = conn.execute(
                f"UPDATE trip_trails SET day_date = '' "
                f"WHERE trip_id = ? AND day_date <> '' AND ({' OR '.join(clauses)})",
                [trip_id, *params],
            )
            cleared_dates = cur.rowcount or 0
    trip = get_trip(trip_id)
    if trip is not None and cleared_dates:
        trip["cleared_dates"] = cleared_dates
    return trip


def delete_trip(trip_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
        return cur.rowcount > 0


def duplicate_trip(trip_id: int) -> dict[str, Any] | None:
    source = get_trip(trip_id)
    if not source:
        return None
    copy = create_trip(
        f"{source['name']} copy"[:MAX_TRIP_NAME],
        source["start_date"],
        source["end_date"],
        source["notes"],
        area_bbox=source.get("area_bbox"),
        area_label=source.get("area_label") or "",
        connector_rules=source.get("connector_rules"),
    )
    with get_db() as conn:
        conn.execute(
            "INSERT INTO trip_trails (trip_id, trail_id, position, day_date, day_label, note,"
            " reversed, trim_start_idx, trim_end_idx)"
            " SELECT ?, trail_id, position, day_date, day_label, note,"
            " reversed, trim_start_idx, trim_end_idx"
            " FROM trip_trails WHERE trip_id = ?",
            (copy["id"], trip_id),
        )
    return get_trip(copy["id"])


def add_trails_to_trip(trip_id: int, trail_ids: list[int]) -> dict[str, Any] | None:
    """Add library trails (existing members skipped). Returns trip + added count."""
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        existing = {
            r["trail_id"]
            for r in conn.execute(
                "SELECT trail_id FROM trip_trails WHERE trip_id = ?", (trip_id,)
            ).fetchall()
        }
        if len(existing) >= MAX_TRIP_TRAILS:
            raise ValueError(f"A trip holds at most {MAX_TRIP_TRAILS} trails")
        next_pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM trip_trails WHERE trip_id = ?",
            (trip_id,),
        ).fetchone()["p"]
        added = 0
        seen: set[int] = set()
        for tid in trail_ids:
            tid = int(tid)
            if tid in seen or tid in existing:
                continue
            seen.add(tid)
            if len(existing) + added >= MAX_TRIP_TRAILS:
                raise ValueError(f"A trip holds at most {MAX_TRIP_TRAILS} trails")
            if not conn.execute("SELECT 1 FROM trails WHERE id = ?", (tid,)).fetchone():
                continue  # not a library trail; picker only offers library trails
            conn.execute(
                "INSERT INTO trip_trails (trip_id, trail_id, position) VALUES (?, ?, ?)",
                (trip_id, tid, next_pos),
            )
            next_pos += 1
            added += 1
        if added:
            _clear_trip_connectors_conn(conn, trip_id)
            conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    trip = get_trip(trip_id)
    if trip is not None:
        trip["added"] = added
    return trip


def remove_trail_from_trip(trip_id: int, trail_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM trip_trails WHERE trip_id = ? AND trail_id = ?",
            (trip_id, trail_id),
        )
        if cur.rowcount:
            _clear_trip_connectors_conn(conn, trip_id)
            conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
        return cur.rowcount > 0


def update_trip_trail(
    trip_id: int, trail_id: int, fields: dict[str, Any]
) -> dict[str, Any] | None:
    with get_db() as conn:
        trip = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        member = conn.execute(
            "SELECT * FROM trip_trails WHERE trip_id = ? AND trail_id = ?",
            (trip_id, trail_id),
        ).fetchone()
        if not trip or not member:
            return None
        trail_row = conn.execute(
            "SELECT geojson FROM trails WHERE id = ?", (trail_id,)
        ).fetchone()

        day_date = member["day_date"]
        if "day_date" in fields and fields["day_date"] is not None:
            day_date = _clean_date(fields["day_date"], "Trail date")
            if day_date and trip["start_date"] and day_date < trip["start_date"]:
                raise ValueError("Trail date is before the trip start date")
            if day_date and trip["end_date"] and day_date > trip["end_date"]:
                raise ValueError("Trail date is after the trip end date")
        day_label = member["day_label"]
        if "day_label" in fields and fields["day_label"] is not None:
            day_label = str(fields["day_label"]).strip()[:MAX_DAY_LABEL]
        note = member["note"]
        if "note" in fields and fields["note"] is not None:
            note = str(fields["note"]).strip()[:MAX_MEMBER_NOTE]

        old_rev = int(member["reversed"] or 0)
        new_rev = old_rev
        if "reversed" in fields and fields["reversed"] is not None:
            new_rev = 1 if bool(fields["reversed"]) else 0

        old_ts = member["trim_start_idx"]
        old_te = member["trim_end_idx"]
        new_ts = old_ts
        new_te = old_te

        if "reset_trim" in fields and fields["reset_trim"]:
            new_ts, new_te = None, None
        elif "trim_start_idx" in fields or "trim_end_idx" in fields:
            raw_geo = None
            if trail_row and trail_row["geojson"]:
                try:
                    raw_geo = json.loads(trail_row["geojson"])
                except ValueError:
                    raw_geo = None
            n_pts = len(_flatten_geojson_coords(raw_geo))
            if n_pts < 2:
                raise ValueError("Trail has too few vertices to cut/trim")
            cand_s = fields.get("trim_start_idx", old_ts)
            cand_e = fields.get("trim_end_idx", old_te)
            if cand_s is None and cand_e is None:
                new_ts, new_te = None, None
            else:
                s_val = 0 if cand_s is None else int(cand_s)
                e_val = (n_pts - 1) if cand_e is None else int(cand_e)
                if s_val < 0 or e_val >= n_pts or s_val >= e_val:
                    raise ValueError(
                        f"Cut range [{s_val}..{e_val}] is invalid for trail with {n_pts} points"
                    )
                if s_val == 0 and e_val == n_pts - 1:
                    new_ts, new_te = None, None
                else:
                    new_ts, new_te = s_val, e_val

        geom_changed = (new_rev != old_rev) or (new_ts != old_ts) or (new_te != old_te)

        conn.execute(
            "UPDATE trip_trails SET day_date = ?, day_label = ?, note = ?,"
            " reversed = ?, trim_start_idx = ?, trim_end_idx = ?"
            " WHERE trip_id = ? AND trail_id = ?",
            (day_date, day_label, note, new_rev, new_ts, new_te, trip_id, trail_id),
        )
        if geom_changed:
            _clear_trip_connectors_conn(conn, trip_id)
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    return get_trip(trip_id, include_geojson=True)


def replace_trip_trail(
    trip_id: int,
    old_trail_id: int,
    new_trail_id: int,
    *,
    reversed_flag: bool = False,
    trim_start_idx: int | None = None,
    trim_end_idx: int | None = None,
) -> dict[str, Any] | None:
    """Swap a trip member slot in-place (preserving position, day, and note).

    Used when editing a plan trail in the GPX Editor (creates a new library GPX
    and slots it into the plan) and when stepping back via Undo / Revert Original.
    """
    with get_db() as conn:
        member = conn.execute(
            "SELECT * FROM trip_trails WHERE trip_id = ? AND trail_id = ?",
            (trip_id, old_trail_id),
        ).fetchone()
        if not member:
            return None
        new_row = conn.execute(
            "SELECT id, geojson FROM trails WHERE id = ?", (new_trail_id,)
        ).fetchone()
        if not new_row:
            raise ValueError("Replacement trail not found in library")
        if int(new_trail_id) != int(old_trail_id):
            dup = conn.execute(
                "SELECT 1 FROM trip_trails WHERE trip_id = ? AND trail_id = ?",
                (trip_id, new_trail_id),
            ).fetchone()
            if dup:
                raise ValueError("That trail is already in this trip")

        new_ts, new_te = None, None
        if trim_start_idx is not None or trim_end_idx is not None:
            raw_geo = None
            if new_row["geojson"]:
                try:
                    raw_geo = json.loads(new_row["geojson"])
                except ValueError:
                    raw_geo = None
            n_pts = len(_flatten_geojson_coords(raw_geo))
            if n_pts >= 2:
                s_val = 0 if trim_start_idx is None else max(0, min(n_pts - 2, int(trim_start_idx)))
                e_val = (n_pts - 1) if trim_end_idx is None else max(s_val + 1, min(n_pts - 1, int(trim_end_idx)))
                if s_val > 0 or e_val < n_pts - 1:
                    new_ts, new_te = s_val, e_val

        conn.execute(
            "UPDATE trip_trails SET trail_id = ?, reversed = ?, trim_start_idx = ?, trim_end_idx = ?"
            " WHERE trip_id = ? AND trail_id = ?",
            (int(new_trail_id), 1 if reversed_flag else 0, new_ts, new_te, trip_id, int(old_trail_id)),
        )
        _clear_trip_connectors_conn(conn, trip_id)
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    return get_trip(trip_id, include_geojson=True)


def reorder_trip_trails(trip_id: int, trail_ids: list[int]) -> dict[str, Any] | None:
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        members = [
            r["trail_id"]
            for r in conn.execute(
                "SELECT trail_id FROM trip_trails WHERE trip_id = ? ORDER BY position",
                (trip_id,),
            ).fetchall()
        ]
        wanted = [int(t) for t in trail_ids if int(t) in set(members)]
        ordered = wanted + [t for t in members if t not in set(wanted)]
        if ordered != members:
            for pos, tid in enumerate(ordered):
                conn.execute(
                    "UPDATE trip_trails SET position = ? WHERE trip_id = ? AND trail_id = ?",
                    (pos, trip_id, tid),
                )
            _clear_trip_connectors_conn(conn, trip_id)
            conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    return get_trip(trip_id)


def get_trip_member_full_geometry(trip_id: int, trail_id: int) -> dict[str, Any] | None:
    """Return canonical un-simplified coordinates + cumulative km for interactive loop cutting."""
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT tt.reversed, tt.trim_start_idx, tt.trim_end_idx,
                   t.id, t.name, t.route_type, t.distance_km, t.geojson
            FROM trip_trails tt
            JOIN trails t ON t.id = tt.trail_id
            WHERE tt.trip_id = ? AND tt.trail_id = ?
            """,
            (trip_id, trail_id),
        ).fetchone()
    if not row:
        return None
    try:
        raw_geo = json.loads(row["geojson"]) if row["geojson"] else None
    except ValueError:
        raw_geo = None
    flat, seg_breaks = _flatten_geojson_with_breaks(raw_geo)
    cum = [round(v, 4) for v in _polyline_cum_km(flat, seg_breaks)]
    return {
        "trail_id": int(row["id"]),
        "name": row["name"],
        "route_type": row["route_type"],
        "reversed": bool(row["reversed"]),
        "trim_start_idx": row["trim_start_idx"],
        "trim_end_idx": row["trim_end_idx"],
        "total_vertex_count": len(flat),
        "coordinates": flat,
        "cumulative_km": cum,
        "segment_breaks": seg_breaks,
    }


def trip_memberships() -> dict[str, list[str]]:
    """{trail_id: [trip names]} for the My Trails 🧳 badge."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT tt.trail_id, tr.name FROM trip_trails tt"
            " JOIN trips tr ON tr.id = tt.trip_id WHERE tr.archived = 0"
            " ORDER BY tr.name ASC"
        ).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(str(r["trail_id"]), []).append(r["name"])
    return out


# ---------------------------------------------------------- Area Candidates

def get_trip_area_candidates(
    trip_id: int, *, include_unnamed: bool = False
) -> dict[str, Any] | None:
    """Return all My Trails + Explore cached trails in the trip's area bbox."""
    trip = get_trip(trip_id, include_geojson=False)
    if not trip:
        return None
    bbox = trip.get("area_bbox")
    inferred = False
    if not bbox and trip["trails"]:
        lats = [m["min_lat"] for m in trip["trails"] if m.get("min_lat") is not None] + [
            m["max_lat"] for m in trip["trails"] if m.get("max_lat") is not None
        ]
        lons = [m["min_lon"] for m in trip["trails"] if m.get("min_lon") is not None] + [
            m["max_lon"] for m in trip["trails"] if m.get("max_lon") is not None
        ]
        if lats and lons:
            pad = 0.06
            bbox = {
                "south": max(-89.9, min(lats) - pad),
                "north": min(89.9, max(lats) + pad),
                "west": max(-180.0, min(lons) - pad),
                "east": min(180.0, max(lons) + pad),
            }
            inferred = True

    if not bbox:
        return {
            "trip_id": trip_id,
            "has_area": False,
            "inferred_bbox": False,
            "area_bbox": None,
            "area_label": trip.get("area_label") or "",
            "candidates": [],
        }

    s, n, w, e = bbox["south"], bbox["north"], bbox["west"], bbox["east"]
    center = ((s + n) * 0.5, (w + e) * 0.5)
    in_trip_ids = {int(m["id"]) for m in trip["trails"]}
    # Keep fine ~4m tolerance so switchbacks remain faithful when zoomed in on the Plan map
    tol = 0.00004

    lib_rows = list_trails_in_bbox(s, n, w, e, include_geojson=True, limit=300, order_center=center)
    disc_rows = query_discovered_in_bbox(
        s, n, w, e, limit=350, center=center, include_unnamed=include_unnamed
    )
    saved_source_keys = get_existing_source_keys_for([r["cache_key"] for r in disc_rows])

    candidates: list[dict[str, Any]] = []
    for t in lib_rows:
        tid = int(t["id"])
        geo = simplify_geojson(t.get("geojson"), tol) if t.get("geojson") else None
        candidates.append(
            {
                "cache_key": f"library::{tid}",
                "library_id": tid,
                "in_library": True,
                "in_trip": tid in in_trip_ids,
                "source": t.get("source") or "library",
                "source_label": "My Trails",
                "name": t["name"],
                "country": t.get("country") or "",
                "state": t.get("state") or "",
                "distance_km": round(float(t.get("distance_km") or 0.0), 2),
                "elevation_gain_m": round(float(t.get("elevation_gain_m") or 0.0), 1),
                "route_type": t.get("route_type") or "One-Way",
                "difficulty": t.get("difficulty") or "",
                "activities": t.get("activities") or [],
                "start_lat": t.get("start_lat"),
                "start_lon": t.get("start_lon"),
                "geojson": geo,
            }
        )

    for d in disc_rows:
        ckey = d["cache_key"]
        if ckey in saved_source_keys:
            continue  # already represented by the My Trails row above
        try:
            dgeo = json.loads(d["geojson"]) if isinstance(d.get("geojson"), str) else d.get("geojson")
        except (TypeError, ValueError):
            dgeo = None
        if dgeo:
            dgeo = simplify_geojson(dgeo, tol)
        candidates.append(
            {
                "cache_key": ckey,
                "library_id": None,
                "in_library": False,
                "in_trip": False,
                "source": d.get("source") or "",
                "source_id": d.get("source_id") or "",
                "source_label": d.get("source_label") or d.get("source") or "Explore",
                "name": d["name"],
                "country": d.get("country") or "",
                "state": d.get("state") or "",
                "distance_km": round(float(d.get("distance_km") or 0.0), 2),
                "elevation_gain_m": 0.0,
                "route_type": d.get("route_type") or "Trail",
                "difficulty": d.get("difficulty") or "",
                "activities": _parse_activities(d.get("activities")),
                "start_lat": d.get("start_lat"),
                "start_lon": d.get("start_lon"),
                "url": d.get("url") or "",
                "geojson": dgeo,
            }
        )

    return {
        "trip_id": trip_id,
        "has_area": True,
        "inferred_bbox": inferred,
        "area_bbox": bbox,
        "area_label": trip.get("area_label") or "",
        "excluded_unnamed_count": 0 if include_unnamed else count_unnamed_in_bbox(s, n, w, e),
        "candidates": candidates,
    }


async def scan_trip_area_candidates(
    trip_id: int,
    *,
    area_bbox: Any = None,
    refresh: bool = False,
    max_tiles: int = 9,
    include_unnamed: bool = False,
) -> dict[str, Any] | None:
    """Update optional area_bbox, run live public trail discovery (OSM / USFS / NPS / etc.)
    for uncached tiles in the area, and return both library and discovered non-library candidates."""
    from app.explore import explore_bbox, plan_explore_tiles

    if area_bbox is not None:
        updated = update_trip(trip_id, {"area_bbox": area_bbox})
        if updated is None:
            return None

    base = get_trip_area_candidates(trip_id, include_unnamed=include_unnamed)
    if base is None:
        return None
    bbox = base.get("area_bbox")
    if not bbox:
        base["scanned_tiles"] = 0
        base["cached_tiles"] = 0
        base["newly_discovered"] = 0
        base["scan_note"] = ""
        base["scan_warnings"] = []
        return base

    s, n, w, e = bbox["south"], bbox["north"], bbox["west"], bbox["east"]
    plan = plan_explore_tiles(s, n, w, e, refresh=refresh, include_unnamed=include_unnamed)
    tiles = plan.get("tiles") or []
    uncached = [t for t in tiles if not t.get("cached")]
    cached_count = len(tiles) - len(uncached)

    scan_note = ""
    if len(uncached) > max_tiles:
        uncached = uncached[:max_tiles]
        scan_note = "View is wide — scanned center tiles; zoom in closer for full coverage."

    scanned_tiles = 0
    newly_discovered = 0
    scan_warnings: list[str] = []

    if uncached:
        sem = asyncio.Semaphore(2)

        async def _scan_one(tile: dict[str, Any]) -> tuple[bool, int, str | None]:
            async with sem:
                try:
                    extra_kw = {"include_unnamed": True} if include_unnamed else {}
                    res = await explore_bbox(
                        float(tile["south"]),
                        float(tile["north"]),
                        float(tile["west"]),
                        float(tile["east"]),
                        refresh=refresh,
                        tile_key=str(tile["tile_key"]),
                        **extra_kw,
                    )
                    return True, int(res.get("newly_cached") or 0), None
                except Exception as exc:
                    return False, 0, str(exc)

        results = await asyncio.gather(*(_scan_one(t) for t in uncached))
        for ok, added, err in results:
            if ok:
                scanned_tiles += 1
                newly_discovered += added
            elif err:
                scan_warnings.append(err)

    refreshed = get_trip_area_candidates(trip_id, include_unnamed=include_unnamed)
    if refreshed is None:
        return None
    refreshed["scanned_tiles"] = scanned_tiles
    refreshed["cached_tiles"] = cached_count
    refreshed["newly_discovered"] = newly_discovered
    refreshed["scan_note"] = scan_note
    refreshed["scan_warnings"] = scan_warnings[:3]
    return refreshed


async def materialize_discovered_trail(cache_key: str) -> int:
    """Ensure ``cache_key`` exists in My Trails library and return its ``trail_id``."""
    from app.organizer import ingest_gpx_bytes
    from app.sources import get_source

    if cache_key.startswith("library::"):
        tid = int(cache_key.split("::", 1)[1])
        with get_db() as conn:
            row = conn.execute("SELECT id FROM trails WHERE id = ?", (tid,)).fetchone()
        if not row:
            raise ValueError("Library trail not found")
        return tid

    if "::" not in cache_key:
        raise ValueError("Invalid area trail key")

    source, source_id = cache_key.split("::", 1)
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM trails WHERE source = ? AND source_id = ? LIMIT 1",
            (source, source_id),
        ).fetchone()
    if existing:
        return int(existing["id"])

    cached = get_discovered_trail_by_key(cache_key)
    tname = (cached or {}).get("name") or f"Route {source_id}"
    url = (cached or {}).get("url") or ""

    gpx_bytes: bytes | None = None
    filename = f"{tname}.gpx"
    try:
        adapter = get_source(source)
        gpx_bytes, filename = await adapter.download_gpx(source_id, fallback_name=tname)
    except Exception:
        if not cached or not cached.get("geojson"):
            raise ValueError(f"Could not download or reconstruct '{tname}'")
        geom = (
            json.loads(cached["geojson"])
            if isinstance(cached["geojson"], str)
            else cached["geojson"]
        )
        gtype = (geom or {}).get("type")
        coords = (geom or {}).get("coordinates") or []
        lines = [coords] if gtype == "LineString" else (coords if gtype == "MultiLineString" else [])
        if not lines:
            raise ValueError(f"No route geometry available for '{tname}'")
        gpx = gpxpy.gpx.GPX()
        gpx.creator = f"FindTrails ({source})"
        gpx.name = tname
        trk = gpxpy.gpx.GPXTrack(name=tname)
        gpx.tracks.append(trk)
        for line in lines:
            seg = gpxpy.gpx.GPXTrackSegment()
            for pt in line:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    seg.points.append(
                        gpxpy.gpx.GPXTrackPoint(latitude=float(pt[1]), longitude=float(pt[0]))
                    )
            if len(seg.points) >= 2:
                trk.segments.append(seg)
        if not trk.segments:
            raise ValueError(f"Track segments too short for '{tname}'")
        gpx_bytes = gpx.to_xml().encode("utf-8")

    settings = load_settings()
    activities = _parse_activities((cached or {}).get("activities"))
    difficulty = (cached or {}).get("difficulty") or ""
    result = await asyncio.to_thread(
        ingest_gpx_bytes,
        gpx_bytes,
        filename,
        source,
        source_id,
        url,
        tname,
        False,
        settings,
        difficulty,
        activities,
    )
    if result.trail and result.trail.get("id"):
        return int(result.trail["id"])
    raise ValueError(result.message or f"Failed to import '{tname}'")


async def add_area_candidates_to_trip(
    trip_id: int,
    *,
    trail_ids: list[int] | None = None,
    cache_keys: list[str] | None = None,
) -> dict[str, Any] | None:
    if not get_trip(trip_id, include_geojson=False):
        return None
    resolved_ids: list[int] = [int(t) for t in (trail_ids or [])]
    for key in cache_keys or []:
        tid = await materialize_discovered_trail(str(key))
        resolved_ids.append(tid)
    if not resolved_ids:
        return get_trip(trip_id, include_geojson=True)
    add_trails_to_trip(trip_id, resolved_ids)
    return get_trip(trip_id, include_geojson=True)


# ---------------------------------------------------------- Reversals & Connectors

def preview_trip_reversals(
    trip_id: int, leg_index: int | None = None
) -> list[dict[str, Any]] | None:
    trip = get_trip(trip_id, include_geojson=True)
    if not trip:
        return None
    trails = trip["trails"]
    chain: list[dict[str, Any]] = []
    for m in trails:
        rs = tuple(m["raw_sliced_start"])
        re_pt = tuple(m["raw_sliced_end"])
        is_closed = (not m.get("is_trimmed")) and (
            str(m.get("route_type") or "").lower() == "loop"
            or haversine_m(rs[0], rs[1], re_pt[0], re_pt[1]) <= 120.0
        )
        chain.append(
            {
                "id": int(m["id"]),
                "name": m["name"],
                "raw_start": rs,
                "raw_end": re_pt,
                "reversed": bool(m.get("reversed")),
                "is_loop": is_closed,
            }
        )
    proposals = suggest_trail_reversals(chain)
    if leg_index is None:
        return proposals
    if leg_index < 0 or leg_index >= len(trails) - 1:
        return []
    allowed_ids = {int(trails[leg_index + 1]["id"])}
    if leg_index == 0:
        allowed_ids.add(int(trails[0]["id"]))
    else:
        prev_conn = next(
            (c for c in (trip.get("connectors") or []) if int(c.get("leg_index", -1)) == leg_index - 1),
            None,
        )
        prev_a, prev_b = trails[leg_index - 1], trails[leg_index]
        prev_gap = haversine_m(
            float(prev_a["effective_end_lat"]),
            float(prev_a["effective_end_lon"]),
            float(prev_b["effective_start_lat"]),
            float(prev_b["effective_start_lon"]),
        )
        prev_connected = (prev_conn is not None and prev_conn.get("status") == "ok") or prev_gap <= 8.0
        if not prev_connected:
            allowed_ids.add(int(trails[leg_index]["id"]))
    return [p for p in proposals if int(p["trail_id"]) in allowed_ids]


def apply_trip_reversals(
    trip_id: int, reversals: dict[int, bool]
) -> dict[str, Any] | None:
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        changed_ids: list[int] = []
        for tid, rev in reversals.items():
            int_tid = int(tid)
            want = 1 if rev else 0
            row = conn.execute(
                "SELECT reversed FROM trip_trails WHERE trip_id = ? AND trail_id = ?",
                (trip_id, int_tid),
            ).fetchone()
            if not row:
                continue
            if int(row["reversed"] or 0) != want:
                conn.execute(
                    "UPDATE trip_trails SET reversed = ? WHERE trip_id = ? AND trail_id = ?",
                    (want, trip_id, int_tid),
                )
                changed_ids.append(int_tid)
        if changed_ids:
            # Invalidate only connectors touching a reversed trail so earlier
            # already-confirmed legs remain intact during step-by-step routing.
            placeholders = ",".join("?" for _ in changed_ids)
            affected_legs = [
                int(r["leg_index"])
                for r in conn.execute(
                    f"SELECT leg_index FROM trip_connectors WHERE trip_id = ?"
                    f" AND (from_trail_id IN ({placeholders}) OR to_trail_id IN ({placeholders}))",
                    [trip_id, *changed_ids, *changed_ids],
                ).fetchall()
            ]
            for leg in affected_legs:
                conn.execute(
                    "DELETE FROM trip_connectors WHERE trip_id = ? AND leg_index = ?",
                    (trip_id, leg),
                )
                conn.execute(
                    "DELETE FROM trip_connector_variants WHERE trip_id = ? AND leg_index = ?",
                    (trip_id, leg),
                )
            conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    return get_trip(trip_id, include_geojson=True)


def clear_trip_connectors(trip_id: int) -> dict[str, Any] | None:
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        _clear_trip_connectors_conn(conn, trip_id)
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    return get_trip(trip_id, include_geojson=True)


def delete_trip_connector(trip_id: int, leg_index: int) -> dict[str, Any] | None:
    """Delete a single generated connector leg (and its variants) without disturbing other legs."""
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        cur = conn.execute(
            "DELETE FROM trip_connectors WHERE trip_id = ? AND leg_index = ?",
            (trip_id, int(leg_index)),
        )
        conn.execute(
            "DELETE FROM trip_connector_variants WHERE trip_id = ? AND leg_index = ?",
            (trip_id, int(leg_index)),
        )
        if not cur.rowcount:
            raise ValueError("Connector leg not found")
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    return get_trip(trip_id, include_geojson=True)


def reverse_trip_connector(trip_id: int, leg_index: int) -> dict[str, Any] | None:
    """Reverse a single routed connector leg's coordinates and swap climb/descent stats."""
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        row = conn.execute(
            "SELECT * FROM trip_connectors WHERE trip_id = ? AND leg_index = ?",
            (trip_id, int(leg_index)),
        ).fetchone()
        if not row:
            raise ValueError("Connector leg not found")
        if row["status"] != "ok" or not row["geojson"]:
            raise ValueError("Only a routed connector path can be reversed")
        try:
            geo = json.loads(row["geojson"])
        except ValueError as exc:
            raise ValueError("Connector geometry is invalid") from exc
        coords = geo.get("coordinates") if isinstance(geo, dict) else None
        if not isinstance(coords, list) or len(coords) < 2:
            raise ValueError("Connector has too few coordinates to reverse")

        rev_coords = list(reversed(coords))
        geo["coordinates"] = rev_coords
        new_gain = round(float(row["elevation_loss_m"] or 0.0), 1)
        new_loss = round(float(row["elevation_gain_m"] or 0.0), 1)

        summary = str(row["summary"] or "")
        new_ft = round(new_gain * 3.28084)
        summary = re.sub(r"↗\s*\d+\s*ft", f"↗ {new_ft} ft", summary)
        if " • Reversed" in summary:
            summary = summary.replace(" • Reversed", "")
        else:
            summary = f"{summary} • Reversed" if summary else "Reversed"

        def _reverse_used_trails_json(raw_ut: Any) -> str:
            try:
                items = json.loads(raw_ut or "[]")
            except (TypeError, ValueError):
                return "[]"
            if not isinstance(items, list) or not items:
                return "[]"
            rev_items = []
            for ut in reversed(items):
                if not isinstance(ut, dict):
                    continue
                d = dict(ut)
                if "entry_lat" in d and "exit_lat" in d:
                    d["entry_lat"], d["exit_lat"] = d["exit_lat"], d["entry_lat"]
                    d["entry_lon"], d["exit_lon"] = d["exit_lon"], d["entry_lon"]
                rev_items.append(d)
            return json.dumps(rev_items, separators=(",", ":"))

        now = _now()
        rev_ut_json = _reverse_used_trails_json(row["used_trails_json"] if "used_trails_json" in row.keys() else "[]")
        conn.execute(
            """
            UPDATE trip_connectors
            SET from_trail_id = ?, to_trail_id = ?,
                elevation_gain_m = ?, elevation_loss_m = ?,
                summary = ?, used_trails_json = ?, geojson = ?, updated_at = ?
            WHERE trip_id = ? AND leg_index = ?
            """,
            (
                int(row["to_trail_id"]),
                int(row["from_trail_id"]),
                new_gain,
                new_loss,
                summary,
                rev_ut_json,
                json.dumps(geo, separators=(",", ":")),
                now,
                trip_id,
                int(leg_index),
            ),
        )
        var_rows = conn.execute(
            "SELECT profile, status, elevation_gain_m, elevation_loss_m, summary, used_trails_json, geojson"
            " FROM trip_connector_variants WHERE trip_id = ? AND leg_index = ?",
            (trip_id, int(leg_index)),
        ).fetchall()
        for vr in var_rows:
            if vr["status"] != "ok" or not vr["geojson"]:
                continue
            try:
                vgeo = json.loads(vr["geojson"])
            except ValueError:
                continue
            vcoords = vgeo.get("coordinates") if isinstance(vgeo, dict) else None
            if not isinstance(vcoords, list) or len(vcoords) < 2:
                continue
            vgeo["coordinates"] = list(reversed(vcoords))
            vgain = round(float(vr["elevation_loss_m"] or 0.0), 1)
            vloss = round(float(vr["elevation_gain_m"] or 0.0), 1)
            vsum = str(vr["summary"] or "")
            vft = round(vgain * 3.28084)
            vsum = re.sub(r"↗\s*\d+\s*ft", f"↗ {vft} ft", vsum)
            if " • Reversed" in vsum:
                vsum = vsum.replace(" • Reversed", "")
            else:
                vsum = f"{vsum} • Reversed" if vsum else "Reversed"
            vrev_ut = _reverse_used_trails_json(vr["used_trails_json"] if "used_trails_json" in vr.keys() else "[]")
            conn.execute(
                """
                UPDATE trip_connector_variants
                SET elevation_gain_m = ?, elevation_loss_m = ?,
                    summary = ?, used_trails_json = ?, geojson = ?
                WHERE trip_id = ? AND leg_index = ? AND profile = ?
                """,
                (
                    vgain,
                    vloss,
                    vsum,
                    vrev_ut,
                    json.dumps(vgeo, separators=(",", ":")),
                    trip_id,
                    int(leg_index),
                    vr["profile"],
                ),
            )
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (now, trip_id))
    return get_trip(trip_id, include_geojson=True)


def promote_trip_connector_to_trail(
    trip_id: int, leg_index: int, *, new_name: str | None = None
) -> dict[str, Any] | None:
    """Save a routed connector leg as a custom GPX in My Trails and insert it
    into the trip right between Trail #leg_index and Trail #(leg_index + 1)."""
    from app.geocoder import sanitize_fs_name
    from app.organizer import ingest_gpx_bytes

    trip = get_trip(trip_id, include_geojson=True)
    if not trip:
        return None
    leg = int(leg_index)
    conn_item = next((c for c in trip["connectors"] if int(c["leg_index"]) == leg), None)
    if not conn_item:
        raise ValueError("Connector leg not found")
    if conn_item.get("status") != "ok":
        raise ValueError("Only a routed connector path can be added as a GPX trail")
    geo = conn_item.get("geojson")
    coords = geo.get("coordinates") if isinstance(geo, dict) else None
    if not isinstance(coords, list) or len(coords) < 2:
        raise ValueError("Connector has no route geometry to save")

    from_name = (
        trip["trails"][leg]["name"] if 0 <= leg < len(trip["trails"]) else f"Trail {leg + 1}"
    )
    to_name = (
        trip["trails"][leg + 1]["name"]
        if 0 <= leg + 1 < len(trip["trails"])
        else (trip["trails"][0]["name"] if leg == len(trip["trails"]) - 1 and trip["trails"] else f"Trail {leg + 2}")
    )
    base_name = (new_name or "").strip() or f"Connector - {from_name} to {to_name}"
    clean_name = sanitize_fs_name(base_name, "Connector").strip()[:110] or "Connector"

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails Connector"
    gpx.name = clean_name
    trk = gpxpy.gpx.GPXTrack(name=clean_name)
    trk.description = conn_item.get("summary") or ""
    gpx.tracks.append(trk)
    seg = gpxpy.gpx.GPXTrackSegment()
    for pt in coords:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            continue
        ele = float(pt[2]) if len(pt) >= 3 and pt[2] is not None else None
        seg.points.append(
            gpxpy.gpx.GPXTrackPoint(latitude=float(pt[1]), longitude=float(pt[0]), elevation=ele)
        )
    if len(seg.points) < 2:
        raise ValueError("Connector has too few valid points to save")
    trk.segments.append(seg)

    xml_bytes = gpx.to_xml().encode("utf-8")
    settings = load_settings()
    rule_act = (trip.get("connector_rules") or {}).get("activity") or "hiking"
    act_label = {
        "hiking": "Hiking",
        "bike": "Mountain Biking",
        "horse": "Horseback",
        "ohv": "4WD / OHV",
        "ski": "Skiing",
    }.get(rule_act, "Hiking")
    ingest = ingest_gpx_bytes(
        data=xml_bytes,
        original_filename=f"{clean_name}.gpx",
        source="connector",
        source_id=None,
        source_url=None,
        override_name=clean_name,
        allow_spatial_duplicate=True,
        settings=settings,
        activities=[act_label],
    )
    if not ingest.trail or not ingest.trail.get("id"):
        raise ValueError(ingest.message or "Could not save connector GPX to library")
    new_trail_id = int(ingest.trail["id"])

    # Insert the new trail right between leg and leg + 1, remove this connector leg,
    # and shift any later connectors' leg_index up by +1 so they stay aligned!
    now = _now()
    insert_pos = leg + 1
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        members = conn.execute(
            "SELECT trail_id, position FROM trip_trails WHERE trip_id = ? ORDER BY position ASC, trail_id ASC",
            (trip_id,),
        ).fetchall()
        ordered_ids = [int(r["trail_id"]) for r in members]
        clamped_pos = max(0, min(len(ordered_ids), insert_pos))
        if new_trail_id not in ordered_ids:
            ordered_ids.insert(clamped_pos, new_trail_id)
            conn.execute(
                "INSERT INTO trip_trails (trip_id, trail_id, position) VALUES (?, ?, ?)",
                (trip_id, new_trail_id, clamped_pos),
            )
        for pos, tid in enumerate(ordered_ids):
            conn.execute(
                "UPDATE trip_trails SET position = ? WHERE trip_id = ? AND trail_id = ?",
                (pos, trip_id, tid),
            )

        conn.execute(
            "DELETE FROM trip_connectors WHERE trip_id = ? AND leg_index = ?",
            (trip_id, leg),
        )
        conn.execute(
            "DELETE FROM trip_connector_variants WHERE trip_id = ? AND leg_index = ?",
            (trip_id, leg),
        )
        later_legs = [
            int(r["leg_index"])
            for r in conn.execute(
                "SELECT leg_index FROM trip_connectors WHERE trip_id = ? AND leg_index > ? ORDER BY leg_index DESC",
                (trip_id, leg),
            ).fetchall()
        ]
        for old_leg in later_legs:
            conn.execute(
                "UPDATE trip_connectors SET leg_index = ? WHERE trip_id = ? AND leg_index = ?",
                (old_leg + 1, trip_id, old_leg),
            )
        later_var_legs = [
            int(r["leg_index"])
            for r in conn.execute(
                "SELECT DISTINCT leg_index FROM trip_connector_variants WHERE trip_id = ? AND leg_index > ? ORDER BY leg_index DESC",
                (trip_id, leg),
            ).fetchall()
        ]
        for old_leg in later_var_legs:
            conn.execute(
                "UPDATE trip_connector_variants SET leg_index = ? WHERE trip_id = ? AND leg_index = ?",
                (old_leg + 1, trip_id, old_leg),
            )
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (now, trip_id))

    updated_trip = get_trip(trip_id, include_geojson=True)
    if not updated_trip:
        return None
    return {"trip": updated_trip, "trail": ingest.trail}


def preview_trip_corridors(
    trip_id: int,
    rules_override: dict[str, Any] | None = None,
    *,
    include_return: bool = False,
) -> list[dict[str, Any]] | None:
    """Per-leg real search corridors, without solving (for the map outline).

    Uses the same ``search_corridor_bounds`` the solver uses, so the area
    outlined while generating is exactly the area that will be searched.
    Legs with no search (direct junction / over cap) get ``corridor: None``.
    """
    trip = get_trip(trip_id, include_geojson=True)
    if not trip:
        return None
    rules = ConnectorRules.from_dict(
        rules_override if rules_override is not None else trip.get("connector_rules")
    )
    trails = trip["trails"]
    out: list[dict[str, Any]] = []
    for i in range(len(trails) - 1):
        a, b = trails[i], trails[i + 1]
        start = (float(a["effective_end_lat"]), float(a["effective_end_lon"]))
        end = (float(b["effective_start_lat"]), float(b["effective_start_lon"]))
        out.append({"leg_index": i, "corridor": search_corridor_bounds(start, end, rules)})
    if include_return and len(trails) >= 1:
        a, b = trails[-1], trails[0]
        start = (float(a["effective_end_lat"]), float(a["effective_end_lon"]))
        end = (float(b["effective_start_lat"]), float(b["effective_start_lon"]))
        out.append(
            {
                "leg_index": len(trails) - 1,
                "corridor": search_corridor_bounds(start, end, rules),
                "is_return": True,
            }
        )
    return out


def _pick_default_variant(variants, rules, preferred=None):
    """Selected variant: user's prior profile if still ok, else Most mapped
    (falling back to Balanced when Most mapped converged to the same route),
    else next ok profile. Any default exceeding the climb cap yields to a
    variant within cap."""
    ok = [v for v in variants if v.status == "ok"]
    if not ok:
        return next(
            (v for v in variants if v.profile == "most_mapped"),
            next((v for v in variants if v.profile == "balanced"), variants[0]),
        )
    cap = rules.max_elevation_gain_m
    def within(v):
        return cap is None or v.elevation_gain_m <= cap + 1.0
    for name in (preferred, "most_mapped", "balanced", "least_paved", "least_climb", "shortest"):
        v = next((x for x in ok if x.profile == name), None)
        if v is not None and (within(v) or name == preferred):
            return v
    return ok[0]


def _save_leg_connector_conn(
    conn: Any,
    trip_id: int,
    leg_idx: int,
    from_id: int,
    to_id: int,
    variants: list[Any],
    rules: ConnectorRules,
    preferred: str | None,
    now: str,
) -> None:
    selected = _pick_default_variant(variants, rules, preferred)
    conn.execute(
        "DELETE FROM trip_connectors WHERE trip_id = ? AND leg_index = ?",
        (trip_id, leg_idx),
    )
    conn.execute(
        "DELETE FROM trip_connector_variants WHERE trip_id = ? AND leg_index = ?",
        (trip_id, leg_idx),
    )
    for v in variants:
        geo = v.to_geojson()
        conn.execute(
            """INSERT INTO trip_connector_variants (
                trip_id, leg_index, profile, status, distance_km,
                elevation_gain_m, elevation_loss_m, max_grade_pct,
                on_network_pct, summary, warnings_json, used_trails_json, geojson,
                deduped_into, selected, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (trip_id, leg_idx, v.profile, v.status, v.distance_km,
             v.elevation_gain_m, v.elevation_loss_m, v.max_grade_pct,
             v.on_network_pct, v.summary, json.dumps(v.warnings),
             json.dumps(v.used_trails or [], separators=(",", ":")),
             json.dumps(geo, separators=(",", ":")) if geo else "",
             v.deduped_into or "", 1 if v is selected else 0, now))
    res = selected
    geo = res.to_geojson()
    conn.execute(
        """INSERT INTO trip_connectors (
            trip_id, leg_index, from_trail_id, to_trail_id, status,
            distance_km, elevation_gain_m, elevation_loss_m, max_grade_pct,
            on_network_pct, summary, warnings_json, used_trails_json, geojson,
            search_south, search_north, search_west, search_east,
            search_cell_m, search_rows, search_cols, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (trip_id, leg_idx, from_id, to_id, res.status, res.distance_km,
         res.elevation_gain_m, res.elevation_loss_m, res.max_grade_pct,
         res.on_network_pct, res.summary, json.dumps(res.warnings),
         json.dumps(res.used_trails or [], separators=(",", ":")),
         json.dumps(geo, separators=(",", ":")) if geo else "",
         (res.search_corridor or {}).get("south"),
         (res.search_corridor or {}).get("north"),
         (res.search_corridor or {}).get("west"),
         (res.search_corridor or {}).get("east"),
         (res.search_corridor or {}).get("cell_m"),
         (res.search_corridor or {}).get("rows"),
         (res.search_corridor or {}).get("cols"), now))


async def generate_trip_connector_leg(
    trip_id: int, leg_index: int, rules_override: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Solve and persist connector variants for a single leg without disturbing other legs.

    ``leg_index == len(trails) - 1`` is the optional return-to-start leg connecting
    the end of the last trail back to the start of Trail #1.
    """
    if rules_override is not None:
        updated = update_trip(trip_id, {"connector_rules": rules_override})
        if not updated:
            return None
    trip = get_trip(trip_id, include_geojson=True)
    if not trip:
        return None
    trails = trip["trails"]
    if not trails or leg_index < 0 or leg_index >= len(trails):
        raise ValueError(f"Connector leg {leg_index} is out of range for {len(trails)} trails")
    rules = ConnectorRules.from_dict(trip.get("connector_rules"))
    is_return = leg_index == len(trails) - 1
    a = trails[leg_index]
    b = trails[0] if is_return else trails[leg_index + 1]
    from_id, to_id = int(a["id"]), int(b["id"])
    preferred = None
    for c in trip.get("connectors") or []:
        if (
            int(c["leg_index"]) == leg_index
            and int(c["from_trail_id"]) == from_id
            and int(c["to_trail_id"]) == to_id
        ):
            preferred = c.get("selected_profile")
            break
    start = (float(a["effective_end_lat"]), float(a["effective_end_lon"]))
    end = (float(b["effective_start_lat"]), float(b["effective_start_lon"]))
    variants = await compute_connector_variants(start, end, rules)
    now = _now()
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        _save_leg_connector_conn(
            conn, trip_id, leg_index, from_id, to_id, variants, rules, preferred, now
        )
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (now, trip_id))
    return get_trip(trip_id, include_geojson=True)


async def generate_trip_connectors(
    trip_id: int, rules_override: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    if rules_override is not None:
        updated = update_trip(trip_id, {"connector_rules": rules_override})
        if not updated:
            return None
    trip = get_trip(trip_id, include_geojson=True)
    if not trip:
        return None
    trails = trip["trails"]
    if len(trails) < 2:
        return clear_trip_connectors(trip_id)
    rules = ConnectorRules.from_dict(trip.get("connector_rules"))
    # Preserve the user's per-leg profile choice across re-generation when
    # the leg still connects the same two trails.
    prev_selected = {}
    for c in trip.get("connectors") or []:
        prev_selected[(int(c["leg_index"]), int(c["from_trail_id"]), int(c["to_trail_id"]))] = c.get("selected_profile")
    sem = asyncio.Semaphore(3)

    async def _solve_leg(leg_idx: int):
        a, b = trails[leg_idx], trails[leg_idx + 1]
        start = (float(a["effective_end_lat"]), float(a["effective_end_lon"]))
        end = (float(b["effective_start_lat"]), float(b["effective_start_lon"]))
        async with sem:
            variants = await compute_connector_variants(start, end, rules)
        return leg_idx, int(a["id"]), int(b["id"]), variants

    solved = await asyncio.gather(*(_solve_leg(i) for i in range(len(trails) - 1)))
    now = _now()
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        _clear_trip_connectors_conn(conn, trip_id)
        for leg_idx, from_id, to_id, variants in solved:
            preferred = prev_selected.get((leg_idx, from_id, to_id))
            _save_leg_connector_conn(
                conn, trip_id, leg_idx, from_id, to_id, variants, rules, preferred, now
            )
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (now, trip_id))
    return get_trip(trip_id, include_geojson=True)


def select_connector_variant(trip_id: int, leg_index: int, profile: str):
    """Pick one profile variant for a leg; mirror it into trip_connectors
    so totals and combined GPX use the selected route only."""
    profile = str(profile or "").strip().lower()
    if profile not in CONNECTOR_PROFILES:
        raise ValueError(f"Unknown connector profile: {profile}")
    now = _now()
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        var = conn.execute(
            "SELECT * FROM trip_connector_variants WHERE trip_id = ? AND leg_index = ? AND profile = ?",
            (trip_id, leg_index, profile)).fetchone()
        if not var:
            raise ValueError("Connector variant not found for this leg")
        if var["status"] != "ok":
            raise ValueError(
                f"{CONNECTOR_PROFILES[profile]['label']} is not selectable "
                f"({var['status']}" + (f", same route as {var['deduped_into']}" if var["deduped_into"] else "") + ")")
        conn.execute(
            "UPDATE trip_connector_variants SET selected = CASE WHEN profile = ? THEN 1 ELSE 0 END"
            " WHERE trip_id = ? AND leg_index = ?", (profile, trip_id, leg_index))
        conn.execute(
            """UPDATE trip_connectors SET status = ?, distance_km = ?,
                   elevation_gain_m = ?, elevation_loss_m = ?, max_grade_pct = ?,
                   on_network_pct = ?, summary = ?, warnings_json = ?,
                   used_trails_json = ?, geojson = ?, updated_at = ?
               WHERE trip_id = ? AND leg_index = ?""",
            (var["status"], var["distance_km"], var["elevation_gain_m"],
             var["elevation_loss_m"], var["max_grade_pct"], var["on_network_pct"],
             var["summary"], var["warnings_json"], var["used_trails_json"],
             var["geojson"], now, trip_id, leg_index))
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (now, trip_id))
    return get_trip(trip_id, include_geojson=True)


async def swap_connector_trail(
    trip_id: int,
    leg_index: int,
    *,
    trail_index: int | None = None,
    name: str = "",
    trail_id: int | None = None,
    cache_key: str = "",
) -> dict[str, Any] | None:
    """One-click swap in a real named trail used by a connector leg.

    Resolves/materializes the real trail into My Trails (library GPX, Explore
    cache GPX, or OSM trail GPX), auto-slices & orients it to the connector's
    entry/exit overlap when partial, inserts it into the plan right between
    Trail #leg_index and Trail #(leg_index + 1) (re-numbering trails), removes
    the replaced connector leg, and shifts any later connectors cleanly.
    """
    from app.geocoder import sanitize_fs_name
    from app.organizer import ingest_gpx_bytes

    trip = get_trip(trip_id, include_geojson=True)
    if not trip:
        return None
    leg = int(leg_index)
    conn_item = next((c for c in trip["connectors"] if int(c["leg_index"]) == leg), None)
    if not conn_item:
        raise ValueError("Connector leg not found")
    used_trails = conn_item.get("used_trails") or []
    if not used_trails:
        raise ValueError("This connector has no named trail segments to swap in")

    ut: dict[str, Any] | None = None
    if trail_index is not None and 0 <= int(trail_index) < len(used_trails):
        ut = used_trails[int(trail_index)]
    if ut is None and trail_id is not None:
        ut = next((u for u in used_trails if u.get("trail_id") == int(trail_id)), None)
    if ut is None and cache_key:
        ut = next((u for u in used_trails if u.get("cache_key") == cache_key), None)
    if ut is None and name:
        want = " ".join(name.strip().lower().split())
        ut = next(
            (u for u in used_trails if " ".join(str(u.get("name") or "").strip().lower().split()) == want),
            None,
        )
    if ut is None:
        raise ValueError("Named trail segment not found on this connector")

    real_trail_id: int | None = None
    ut_kind = str(ut.get("kind") or "osm")
    ut_name = str(ut.get("name") or "Trail").strip()

    if ut_kind == "library" and ut.get("trail_id") is not None:
        existing = get_trail_by_id(int(ut["trail_id"]), include_geojson=True)
        if existing:
            real_trail_id = int(existing["id"])
    elif ut_kind == "explore" and ut.get("cache_key"):
        real_trail_id = await materialize_discovered_trail(str(ut["cache_key"]))

    if real_trail_id is None:
        # Materialize an OSM named trail into a real GPX in My Trails.
        osm_coords = ut.get("coordinates") or []
        if len(osm_coords) < 2:
            # Fall back to connector's sub-segment between entry and exit if OSM coords absent.
            cgeo = conn_item.get("geojson") or {}
            osm_coords = cgeo.get("coordinates") or []
        if len(osm_coords) < 2:
            raise ValueError(f'No trail geometry available to import "{ut_name}"')

        clean_name = sanitize_fs_name(ut_name, "Trail").strip()[:110] or "Trail"
        gpx = gpxpy.gpx.GPX()
        gpx.creator = "FindTrails"
        gpx.name = clean_name
        trk = gpxpy.gpx.GPXTrack(name=clean_name)
        gpx.tracks.append(trk)
        seg = gpxpy.gpx.GPXTrackSegment()
        for pt in osm_coords:
            if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                continue
            ele = float(pt[2]) if len(pt) >= 3 and pt[2] is not None else None
            seg.points.append(
                gpxpy.gpx.GPXTrackPoint(latitude=float(pt[1]), longitude=float(pt[0]), elevation=ele)
            )
        if len(seg.points) < 2:
            raise ValueError(f'"{ut_name}" has too few valid coordinates to import')
        trk.segments.append(seg)
        settings = load_settings()
        ingest = ingest_gpx_bytes(
            data=gpx.to_xml().encode("utf-8"),
            original_filename=f"{clean_name}.gpx",
            source="osm",
            source_id=None,
            source_url=None,
            override_name=clean_name,
            allow_spatial_duplicate=True,
            settings=settings,
        )
        if not ingest.trail or not ingest.trail.get("id"):
            raise ValueError(ingest.message or f'Could not import "{ut_name}" into My Trails')
        real_trail_id = int(ingest.trail["id"])

    real_row = get_trail_by_id(real_trail_id, include_geojson=True)
    if not real_row:
        raise ValueError("Resolved trail could not be loaded from library")

    # Compute optional partial slice & direction from connector entry/exit overlap.
    trim_start_idx: int | None = None
    trim_end_idx: int | None = None
    reversed_flag = False
    raw_geo = real_row.get("geojson")
    pts = _flatten_geojson_coords(raw_geo)
    if (
        len(pts) >= 3
        and ut.get("entry_lat") is not None
        and ut.get("entry_lon") is not None
        and ut.get("exit_lat") is not None
        and ut.get("exit_lon") is not None
    ):
        e_lat, e_lon = float(ut["entry_lat"]), float(ut["entry_lon"])
        x_lat, x_lon = float(ut["exit_lat"]), float(ut["exit_lon"])
        i_entry = min(range(len(pts)), key=lambda i: haversine_m(e_lat, e_lon, pts[i][1], pts[i][0]))
        i_exit = min(range(len(pts)), key=lambda i: haversine_m(x_lat, x_lon, pts[i][1], pts[i][0]))
        if i_entry != i_exit:
            reversed_flag = i_entry > i_exit
            lo, hi = min(i_entry, i_exit), max(i_entry, i_exit)
            coverage = (hi - lo) / max(1, len(pts) - 1)
            if hi - lo >= 1 and coverage < 0.90:
                trim_start_idx, trim_end_idx = lo, hi

    now = _now()
    insert_pos = leg + 1
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        members = conn.execute(
            "SELECT trail_id, position FROM trip_trails WHERE trip_id = ? ORDER BY position ASC, trail_id ASC",
            (trip_id,),
        ).fetchall()
        ordered_ids = [int(r["trail_id"]) for r in members]
        if real_trail_id in ordered_ids:
            raise ValueError(f'"{real_row["name"]}" is already in this plan')

        clamped_pos = max(0, min(len(ordered_ids), insert_pos))
        ordered_ids.insert(clamped_pos, real_trail_id)
        conn.execute(
            """INSERT INTO trip_trails
               (trip_id, trail_id, position, reversed, trim_start_idx, trim_end_idx)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                trip_id,
                real_trail_id,
                clamped_pos,
                1 if reversed_flag else 0,
                trim_start_idx,
                trim_end_idx,
            ),
        )
        for pos, tid in enumerate(ordered_ids):
            conn.execute(
                "UPDATE trip_trails SET position = ? WHERE trip_id = ? AND trail_id = ?",
                (pos, trip_id, tid),
            )

        conn.execute(
            "DELETE FROM trip_connectors WHERE trip_id = ? AND leg_index = ?",
            (trip_id, leg),
        )
        conn.execute(
            "DELETE FROM trip_connector_variants WHERE trip_id = ? AND leg_index = ?",
            (trip_id, leg),
        )
        later_legs = [
            int(r["leg_index"])
            for r in conn.execute(
                "SELECT leg_index FROM trip_connectors WHERE trip_id = ? AND leg_index > ? ORDER BY leg_index DESC",
                (trip_id, leg),
            ).fetchall()
        ]
        for old_leg in later_legs:
            conn.execute(
                "UPDATE trip_connectors SET leg_index = ? WHERE trip_id = ? AND leg_index = ?",
                (old_leg + 1, trip_id, old_leg),
            )
        later_var_legs = [
            int(r["leg_index"])
            for r in conn.execute(
                "SELECT DISTINCT leg_index FROM trip_connector_variants WHERE trip_id = ? AND leg_index > ? ORDER BY leg_index DESC",
                (trip_id, leg),
            ).fetchall()
        ]
        for old_leg in later_var_legs:
            conn.execute(
                "UPDATE trip_connector_variants SET leg_index = ? WHERE trip_id = ? AND leg_index = ?",
                (old_leg + 1, trip_id, old_leg),
            )
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (now, trip_id))

    trail_summary = {
        "id": int(real_row["id"]),
        "name": str(real_row["name"]),
        "source": str(real_row.get("source") or ""),
        "distance_km": float(real_row.get("distance_km") or 0.0),
    }
    return {
        "trip": get_trip(trip_id, include_geojson=True),
        "trail": trail_summary,
        "inserted_position": clamped_pos,
        "is_trimmed": bool(trim_start_idx is not None or trim_end_idx is not None),
        "reversed": reversed_flag,
    }


# ---------------------------------------------------------- Full-Res GPX Slicing & Super-Set GPX

def _extract_member_gpx_points(member: dict[str, Any]) -> list[gpxpy.gpx.GPXTrackPoint]:
    """Load full-resolution GPX points for a trip member, applying slice + reversal."""
    pts: list[gpxpy.gpx.GPXTrackPoint] = []
    fpath = Path(str(member.get("file_path") or ""))
    if fpath.is_file():
        try:
            raw = fpath.read_bytes()
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
            parsed = gpxpy.parse(text)
            for trk in parsed.tracks:
                for seg in trk.segments:
                    for p in seg.points:
                        pts.append(
                            gpxpy.gpx.GPXTrackPoint(
                                latitude=float(p.latitude),
                                longitude=float(p.longitude),
                                elevation=float(p.elevation) if p.elevation is not None else None,
                            )
                        )
            if not pts:
                for rte in parsed.routes:
                    for p in rte.points:
                        pts.append(
                            gpxpy.gpx.GPXTrackPoint(
                                latitude=float(p.latitude),
                                longitude=float(p.longitude),
                                elevation=float(p.elevation) if p.elevation is not None else None,
                            )
                        )
        except Exception:
            pts = []

    if len(pts) < 2:
        # Fallback to GeoJSON coordinates
        flat = _flatten_geojson_coords(member.get("geojson"))
        # Note: if member["geojson"] was already sliced/reversed by get_trip, handle directly
        if flat:
            return [gpxpy.gpx.GPXTrackPoint(latitude=pt[1], longitude=pt[0]) for pt in flat]
        return []

    if member.get("is_trimmed") and len(pts) >= 2:
        # Slice at the exact stored-geometry vertices the trim indices name:
        # those vertices are recorded full-res points, located by coordinate
        # via _slice_point_index. The arc-length fractions are only the
        # disambiguation anchor (self-overlapping loops must never confuse
        # outbound vs return trailhead vertices) — mapping the fractions
        # alone onto the full-res GPX drifts by tens of metres, because the
        # downsampled polyline the fractions were measured on is shorter
        # than the full-res one and shortens non-uniformly.
        cum_m = [0.0]
        acc = 0.0
        for i in range(1, len(pts)):
            acc += haversine_m(pts[i - 1].latitude, pts[i - 1].longitude, pts[i].latitude, pts[i].longitude)
            cum_m.append(acc)
        total_m = cum_m[-1]
        if total_m > 0:
            fs = float(member.get("trim_start_frac") or 0.0)
            fe = float(member.get("trim_end_frac") or 1.0)
            target_s = fs * total_m
            target_e = fe * total_m
            latlons = [(p.latitude, p.longitude) for p in pts]
            raw_start = member.get("raw_sliced_start")
            raw_end = member.get("raw_sliced_end")
            s_coord = (
                (float(raw_start[0]), float(raw_start[1]))
                if isinstance(raw_start, (list, tuple)) and len(raw_start) >= 2
                else None
            )
            e_coord = (
                (float(raw_end[0]), float(raw_end[1]))
                if isinstance(raw_end, (list, tuple)) and len(raw_end) >= 2
                else None
            )
            s_i = _slice_point_index(cum_m, latlons, target_s, s_coord, hi=len(pts) - 1)
            e_i = _slice_point_index(cum_m, latlons, target_e, e_coord, lo=s_i + 1)
            pts = pts[s_i : e_i + 1]

    if member.get("reversed"):
        pts = list(reversed(pts))
    return pts


def _append_joined_points(
    dest: list[gpxpy.gpx.GPXTrackPoint],
    incoming: list[gpxpy.gpx.GPXTrackPoint],
) -> None:
    """Append ``incoming`` track points onto ``dest``, deduplicating an
    identical (< 1.0 m) seam vertex where one segment ends and the next begins."""
    if not incoming:
        return
    start_idx = 0
    if dest:
        prev = dest[-1]
        first = incoming[0]
        if haversine_m(prev.latitude, prev.longitude, first.latitude, first.longitude) < 1.0:
            if prev.elevation is None and first.elevation is not None:
                prev.elevation = first.elevation
            start_idx = 1
    for p in incoming[start_idx:]:
        dest.append(p)


def _trim_pts_at_junction(
    pts: list[gpxpy.gpx.GPXTrackPoint],
    next_start: gpxpy.gpx.GPXTrackPoint,
) -> list[gpxpy.gpx.GPXTrackPoint]:
    """Trim a member's written points at the junction with the next member.

    When the next member starts at a recorded point of this member's slice,
    the plan's travel order leaves this member at that junction. Points past
    the LAST occurrence of the junction point are an unreachable backtrack
    tail (the combined route would have to reverse over itself to reach
    them and come back), so they are not written. Occurrences the route
    passes and returns through (out-and-back spurs) are preserved.
    """
    last_match: int | None = None
    for i, p in enumerate(pts):
        if (
            haversine_m(p.latitude, p.longitude, next_start.latitude, next_start.longitude)
            < 1.0
        ):
            last_match = i
    if last_match is not None and last_match < len(pts) - 1:
        return pts[: last_match + 1]
    return pts


def flatten_gpx_for_external_export(raw_bytes: bytes) -> bytes:
    """Ensure GPX exported/shared to external apps (Garmin Connect, watches,
    Komoot, Strava, etc.) uses ONE continuous ``<trkseg>`` per ``<trk>`` and
    omits internal ``<trail_origin>`` tags.

    Garmin Connect Mobile's GPX Course importer only reads ``segments[0]`` of
    a ``<trk>`` and silently drops later ``<trkseg>`` blocks. Single-segment
    files without ``<trail_origin>`` are returned byte-for-byte untouched.
    """
    if raw_bytes.count(b"<trkseg") <= 1 and b"trail_origin" not in raw_bytes:
        return raw_bytes
    try:
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1")
        parsed = gpxpy.parse(text)
    except Exception:
        return raw_bytes

    def _strip_internal_ext(exts: list[Any] | None) -> list[Any]:
        if not exts:
            return []
        kept: list[Any] = []
        for ext in exts:
            tag = str(getattr(ext, "tag", "") or "")
            local = tag.rsplit("}", 1)[-1] if "}" in tag else tag
            if local != "trail_origin":
                kept.append(ext)
        return kept

    parsed.extensions = _strip_internal_ext(getattr(parsed, "extensions", None))
    changed = False
    for trk in parsed.tracks:
        new_trk_ext = _strip_internal_ext(getattr(trk, "extensions", None))
        if len(new_trk_ext) != len(getattr(trk, "extensions", None) or []):
            changed = True
        trk.extensions = new_trk_ext

        non_empty = [seg for seg in trk.segments if seg.points]
        seg_origins: list[str] = []
        for seg in non_empty:
            origin_label = "original"
            for ext in getattr(seg, "extensions", None) or []:
                tag = str(getattr(ext, "tag", "") or "")
                local = tag.rsplit("}", 1)[-1] if "}" in tag else tag
                if local == "trail_origin" and getattr(ext, "text", None):
                    origin_label = str(ext.text).strip().lower()
            seg_origins.append(origin_label)
            cleaned = _strip_internal_ext(getattr(seg, "extensions", None))
            if len(cleaned) != len(getattr(seg, "extensions", None) or []):
                changed = True
            seg.extensions = cleaned

        if len(non_empty) <= 1:
            if len(non_empty) != len(trk.segments):
                trk.segments = non_empty
                changed = True
            continue

        # If a custom/edited multi-segment trail has no waypoints yet, add <wpt>
        # markers at segment transitions so apps that display GPX waypoints
        # (Hiiker, Gaia, CalTopo, Garmin Explore) mark each segment boundary.
        if not parsed.waypoints:
            trk_title = (trk.name or parsed.name or "Trail").strip()
            p0 = non_empty[0].points[0]
            parsed.waypoints.append(
                gpxpy.gpx.GPXWaypoint(
                    latitude=float(p0.latitude),
                    longitude=float(p0.longitude),
                    elevation=float(p0.elevation) if p0.elevation is not None else None,
                    name=f"Start: {trk_title}",
                    symbol="Flag, Green",
                )
            )
            for s_idx in range(1, len(non_empty)):
                sp = non_empty[s_idx].points[0]
                kind = seg_origins[s_idx] if s_idx < len(seg_origins) else "segment"
                kind_pretty = {
                    "connector": "Connector",
                    "modified": "Modified Section",
                    "added": "Added Section",
                    "original": "Trail Segment",
                }.get(kind, "Segment")
                parsed.waypoints.append(
                    gpxpy.gpx.GPXWaypoint(
                        latitude=float(sp.latitude),
                        longitude=float(sp.longitude),
                        elevation=float(sp.elevation) if sp.elevation is not None else None,
                        name=f"Segment #{s_idx + 1}: {kind_pretty}",
                        symbol="Crossing" if kind == "connector" else "Flag, Blue",
                    )
                )
            p_last = non_empty[-1].points[-1]
            parsed.waypoints.append(
                gpxpy.gpx.GPXWaypoint(
                    latitude=float(p_last.latitude),
                    longitude=float(p_last.longitude),
                    elevation=float(p_last.elevation) if p_last.elevation is not None else None,
                    name=f"Finish: {trk_title}",
                    symbol="Flag, Red",
                )
            )

        merged_pts: list[gpxpy.gpx.GPXTrackPoint] = []
        for seg in non_empty:
            cloned = [
                gpxpy.gpx.GPXTrackPoint(
                    latitude=float(p.latitude),
                    longitude=float(p.longitude),
                    elevation=float(p.elevation) if p.elevation is not None else None,
                    time=p.time,
                )
                for p in seg.points
            ]
            _append_joined_points(merged_pts, cloned)

        # If spliced segments mix timed and untimed points (or regress in time),
        # clear timestamps so Garmin Connect treats it cleanly as a planned course.
        if merged_pts:
            all_timed = all(p.time is not None for p in merged_pts)
            monotonic = all_timed and all(
                merged_pts[i].time >= merged_pts[i - 1].time  # type: ignore[operator]
                for i in range(1, len(merged_pts))
            )
            if not monotonic and any(p.time is not None for p in merged_pts):
                for p in merged_pts:
                    p.time = None

        merged_seg = gpxpy.gpx.GPXTrackSegment()
        merged_seg.points = merged_pts
        trk.segments = [merged_seg]
        changed = True

    if not changed:
        return raw_bytes
    return parsed.to_xml().encode("utf-8")


def build_trip_combined_gpx_bytes(
    trip_id: int,
    plan_name: str | None = None,
    *,
    single_segment: bool = False,
) -> tuple[bytes, str, dict[str, int]]:
    """Construct the Super-Set GPX XML bytes for ``trip_id``.

    When ``single_segment=False`` (internal library save for FindTrails' GPX
    Editor), preserves separate ``<trkseg>`` blocks tagged with
    ``<trail_origin>original|connector</trail_origin>``.
    When ``single_segment=True`` (external Share / Download GPX), merges all
    trails and connectors into ONE continuous ``<trkseg>`` with pure GPX 1.1
    markup so Garmin Connect Mobile, Hiiker, watches, and route importers all
    display the entire multi-segment trip.
    """
    trip = get_trip(trip_id, include_geojson=True)
    if not trip:
        raise ValueError("Trip not found")
    trails = trip["trails"]
    if not trails:
        raise ValueError("Add at least one trail to the plan before saving a combined GPX")

    title = (str(plan_name or "").strip() or f"{trip['name']} (Complete Plan)")[:MAX_TRIP_NAME]
    conn_by_leg = {int(c["leg_index"]): c for c in (trip.get("connectors") or [])}

    # Extract every member's written points up front, then trim any member
    # whose slice runs past the next member's start at that junction — but
    # only on legs where travel leaves this member directly for the next
    # one. A leg with a routed connector leaves from this member's end, so
    # its points are written exactly as sliced.
    member_pts: dict[int, list[gpxpy.gpx.GPXTrackPoint]] = {}
    for _idx, _member in enumerate(trails):
        if str(_member.get("source") or "").lower() == "pin":
            continue
        _pts = _extract_member_gpx_points(_member)
        if len(_pts) >= 2:
            member_pts[_idx] = _pts
    for _idx in range(len(trails) - 1):
        if _idx not in member_pts or (_idx + 1) not in member_pts:
            continue
        _leg_conn = conn_by_leg.get(_idx)
        if _leg_conn and _leg_conn.get("status") == "ok" and _leg_conn.get("geojson"):
            continue
        member_pts[_idx] = _trim_pts_at_junction(
            member_pts[_idx], member_pts[_idx + 1][0]
        )

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (Trip Planner)"
    gpx.name = title

    trk = gpxpy.gpx.GPXTrack(name=title)
    gpx.tracks.append(trk)

    real_seg_count = 0
    conn_seg_count = 0
    merged_single_pts: list[gpxpy.gpx.GPXTrackPoint] = []

    for idx, member in enumerate(trails):
        is_pin = str(member.get("source") or "").lower() == "pin"
        dir_suffix = ""
        if is_pin:
            plat = member.get("effective_start_lat")
            plon = member.get("effective_start_lon")
            if plat is None or plon is None:
                plat = member.get("start_lat")
                plon = member.get("start_lon")
            if plat is None or plon is None:
                continue
            p_start = gpxpy.gpx.GPXTrackPoint(latitude=float(plat), longitude=float(plon), elevation=None)
            p_end = p_start
            pin_desc = str(member.get("notes") or "").strip() or (
                f"Plan start pin '{member['name']}'." if idx == 0 else f"Plan waypoint pin #{idx + 1}: '{member['name']}'."
            )
            gpx.waypoints.append(
                gpxpy.gpx.GPXWaypoint(
                    latitude=p_start.latitude,
                    longitude=p_start.longitude,
                    elevation=p_start.elevation,
                    name=(f"Start #1 (Pin): {member['name']}" if idx == 0 else f"Pin #{idx + 1}: {member['name']}"),
                    symbol="Flag, Green" if idx == 0 else "Pin, Red",
                    description=pin_desc,
                )
            )
        else:
            pts = member_pts.get(idx) or []
            if len(pts) < 2:
                continue

            dir_notes: list[str] = []
            if member.get("is_trimmed"):
                dir_notes.append("partial/cut section")
            if member.get("reversed"):
                dir_notes.append("reversed direction")
            dir_suffix = f" ({', '.join(dir_notes)})" if dir_notes else ""

            if single_segment:
                _append_joined_points(merged_single_pts, pts)
            else:
                gseg = gpxpy.gpx.GPXTrackSegment()
                ext_origin = ET.Element("trail_origin")
                ext_origin.text = "original"
                gseg.extensions.append(ext_origin)
                for p in pts:
                    gseg.points.append(p)
                trk.segments.append(gseg)
            real_seg_count += 1

            p_start = pts[0]
            p_end = pts[-1]
            prev_conn = conn_by_leg.get(idx - 1) if idx > 0 else None
            prev_had_conn = bool(
                prev_conn and prev_conn.get("status") == "ok" and prev_conn.get("geojson")
            )

            if idx == 0:
                gpx.waypoints.append(
                    gpxpy.gpx.GPXWaypoint(
                        latitude=p_start.latitude,
                        longitude=p_start.longitude,
                        elevation=p_start.elevation,
                        name=f"Start #1: {member['name']}",
                        symbol="Flag, Green",
                        description=f"Plan start on real trail '{member['name']}'{dir_suffix}.",
                    )
                )
            else:
                wdesc = (
                    f"End of Connector {idx}->{idx + 1}; entering real trail '{member['name']}'{dir_suffix}."
                    if prev_had_conn
                    else f"Start of real trail #{idx + 1}: '{member['name']}'{dir_suffix}."
                )
                gpx.waypoints.append(
                    gpxpy.gpx.GPXWaypoint(
                        latitude=p_start.latitude,
                        longitude=p_start.longitude,
                        elevation=p_start.elevation,
                        name=f"Trail #{idx + 1} Start: {member['name']}",
                        symbol="Flag, Blue",
                        description=wdesc,
                    )
                )

        if idx < len(trails) - 1:
            next_member = trails[idx + 1]
            leg_conn = conn_by_leg.get(idx)
            cgeo = (leg_conn or {}).get("geojson") if leg_conn else None
            ccoords = (cgeo or {}).get("coordinates") if isinstance(cgeo, dict) else None
            if leg_conn and leg_conn.get("status") == "ok" and isinstance(ccoords, list) and len(ccoords) >= 2:
                gpx.waypoints.append(
                    gpxpy.gpx.GPXWaypoint(
                        latitude=p_end.latitude,
                        longitude=p_end.longitude,
                        elevation=p_end.elevation,
                        name=f"Connector {idx + 1}->{idx + 2} Start ({member['name']} -> {next_member['name']})",
                        symbol="Crossing",
                        description=(
                            f"End of real trail '{member['name']}'. "
                            f"App-derived connecting route to '{next_member['name']}': {leg_conn.get('summary') or ''}."
                        ),
                    )
                )
                cpts: list[gpxpy.gpx.GPXTrackPoint] = []
                for cpt in ccoords:
                    if isinstance(cpt, (list, tuple)) and len(cpt) >= 2:
                        cele = float(cpt[2]) if len(cpt) >= 3 and cpt[2] is not None else None
                        # Avoid fake 0.0 m sea-level elevation on direct-junction stubs
                        if (
                            cele is not None
                            and cele == 0.0
                            and p_end.elevation is not None
                            and abs(float(p_end.elevation)) > 20.0
                        ):
                            cele = float(p_end.elevation)
                        cpts.append(
                            gpxpy.gpx.GPXTrackPoint(
                                latitude=float(cpt[1]),
                                longitude=float(cpt[0]),
                                elevation=cele,
                            )
                        )
                # Skip degenerate <=1 m direct-junction stubs (adjacent trails already touch)
                conn_span_m = (
                    haversine_m(
                        cpts[0].latitude, cpts[0].longitude, cpts[-1].latitude, cpts[-1].longitude
                    )
                    if len(cpts) >= 2
                    else 0.0
                )
                if len(cpts) >= 2 and (len(cpts) > 2 or conn_span_m > 1.0):
                    if single_segment:
                        _append_joined_points(merged_single_pts, cpts)
                    else:
                        cseg = gpxpy.gpx.GPXTrackSegment()
                        cext = ET.Element("trail_origin")
                        cext.text = "connector"
                        cseg.extensions.append(cext)
                        cseg.points.extend(cpts)
                        trk.segments.append(cseg)
                    conn_seg_count += 1
            else:
                gap_reason = (leg_conn or {}).get("summary") or "Unconnected gap to next trail."
                gpx.waypoints.append(
                    gpxpy.gpx.GPXWaypoint(
                        latitude=p_end.latitude,
                        longitude=p_end.longitude,
                        elevation=p_end.elevation,
                        name=f"Trail #{idx + 1} End: {member['name']}",
                        symbol="Pin, Red",
                        description=f"End of real trail '{member['name']}'. {gap_reason}",
                    )
                )
        else:
            ret_conn = conn_by_leg.get(idx)
            rgeo = (ret_conn or {}).get("geojson") if ret_conn else None
            rcoords = (rgeo or {}).get("coordinates") if isinstance(rgeo, dict) else None
            if ret_conn and ret_conn.get("status") == "ok" and isinstance(rcoords, list) and len(rcoords) >= 2:
                first_member = trails[0]
                gpx.waypoints.append(
                    gpxpy.gpx.GPXWaypoint(
                        latitude=p_end.latitude,
                        longitude=p_end.longitude,
                        elevation=p_end.elevation,
                        name=f"Return to Start ({member['name']} -> {first_member['name']})",
                        symbol="Crossing",
                        description=(
                            f"End of real trail '{member['name']}'. "
                            f"Return-to-start connecting route back to '{first_member['name']}': {ret_conn.get('summary') or ''}."
                        ),
                    )
                )
                rpts: list[gpxpy.gpx.GPXTrackPoint] = []
                for cpt in rcoords:
                    if isinstance(cpt, (list, tuple)) and len(cpt) >= 2:
                        cele = float(cpt[2]) if len(cpt) >= 3 and cpt[2] is not None else None
                        if (
                            cele is not None
                            and cele == 0.0
                            and p_end.elevation is not None
                            and abs(float(p_end.elevation)) > 20.0
                        ):
                            cele = float(p_end.elevation)
                        rpts.append(
                            gpxpy.gpx.GPXTrackPoint(
                                latitude=float(cpt[1]),
                                longitude=float(cpt[0]),
                                elevation=cele,
                            )
                        )
                ret_span_m = (
                    haversine_m(
                        rpts[0].latitude, rpts[0].longitude, rpts[-1].latitude, rpts[-1].longitude
                    )
                    if len(rpts) >= 2
                    else 0.0
                )
                if len(rpts) >= 2 and (len(rpts) > 2 or ret_span_m > 1.0):
                    if single_segment:
                        _append_joined_points(merged_single_pts, rpts)
                    else:
                        rseg = gpxpy.gpx.GPXTrackSegment()
                        rext = ET.Element("trail_origin")
                        rext.text = "connector"
                        rseg.extensions.append(rext)
                        rseg.points.extend(rpts)
                        trk.segments.append(rseg)
                    conn_seg_count += 1
                    r_end = rpts[-1]
                    gpx.waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=r_end.latitude,
                            longitude=r_end.longitude,
                            elevation=r_end.elevation,
                            name=f"Finish (Back at Start): {first_member['name']}",
                            symbol="Flag, Red",
                            description=f"Plan finish back at start of '{first_member['name']}'.",
                        )
                    )
                else:
                    gpx.waypoints.append(
                        gpxpy.gpx.GPXWaypoint(
                            latitude=p_end.latitude,
                            longitude=p_end.longitude,
                            elevation=p_end.elevation,
                            name=f"Finish: {member['name']}",
                            symbol="Flag, Red",
                            description=f"Plan finish at end of real trail '{member['name']}'{dir_suffix}.",
                        )
                    )
            else:
                gpx.waypoints.append(
                    gpxpy.gpx.GPXWaypoint(
                        latitude=p_end.latitude,
                        longitude=p_end.longitude,
                        elevation=p_end.elevation,
                        name=f"Finish: {member['name']}",
                        symbol="Flag, Red",
                        description=f"Plan finish at end of real trail '{member['name']}'{dir_suffix}.",
                    )
                )

    if single_segment and len(merged_single_pts) >= 2:
        only_seg = gpxpy.gpx.GPXTrackSegment()
        only_seg.points = merged_single_pts
        trk.segments = [only_seg]

    if not trk.segments:
        raise ValueError("Selected trails had no valid track coordinates to export")

    desc = (
        f"FindTrails combined plan from trip '{trip['name']}': "
        f"{real_seg_count} real trail segment(s), {conn_seg_count} auto-derived connector segment(s)."
    )
    gpx.description = desc
    trk.description = desc

    meta = {
        "real_segments": real_seg_count,
        "connector_segments": conn_seg_count,
        "waypoints": len(gpx.waypoints),
    }
    return gpx.to_xml().encode("utf-8"), title, meta


def save_trip_combined_gpx_to_library(
    trip_id: int, new_name: str | None = None, mode: str = "update"
) -> dict[str, Any]:
    """Build the Super-Set GPX and save it to My Trails.

    mode="update" (Save): overwrite the combined trail previously saved
    from this trip (provenance source_id ``trip:<id>``) in place, with
    a .bak of the prior version; first save creates it.
    mode="as_new" (Save As): always create a separate library trail.
    """
    from app.geocoder import sanitize_fs_name
    from app.organizer import ingest_gpx_bytes, replace_trail_gpx_bytes

    trip = get_trip(trip_id, include_geojson=False)
    if not trip:
        raise ValueError("Trip not found")

    requested = sanitize_fs_name(new_name or f"{trip['name']} - Complete Plan", "").strip()
    if not requested:
        raise ValueError("Please enter a valid trail name for the combined GPX")

    xml_bytes, clean_title, meta = build_trip_combined_gpx_bytes(trip_id, plan_name=requested)
    settings = load_settings()
    rule_act = (trip.get("connector_rules") or {}).get("activity") or "hiking"
    act_label = {
        "hiking": "Hiking",
        "bike": "Mountain Biking",
        "horse": "Horseback",
        "ohv": "4WD / OHV",
        "ski": "Skiing",
    }.get(rule_act, "Hiking")

    existing = (
        get_trail_by_source("planned_trip", f"trip:{trip_id}")
        if mode == "update" else None
    )
    if existing:
        res = replace_trail_gpx_bytes(
            int(existing["id"]), xml_bytes, override_name=clean_title
        )
        out = res.to_dict()
        out.update(meta)
        out["save_mode"] = "updated"
        return out
    res = ingest_gpx_bytes(
        data=xml_bytes,
        original_filename=f"{clean_title}.gpx",
        source="planned_trip",
        source_id=f"trip:{trip_id}",
        source_url=None,
        override_name=clean_title,
        allow_spatial_duplicate=True,
        settings=settings,
        difficulty="",
        activities=[act_label],
    )
    out = res.to_dict()
    out.update(meta)
    out["save_mode"] = "created"
    return out


# ---------------------------------------------------------- date-prefix naming & per-member export

def member_display_date(trip: dict[str, Any], member: dict[str, Any]) -> str:
    """ISO date for a member: its own day_date, else trip start (single-day)."""
    if member.get("day_date"):
        return str(member["day_date"])
    if trip.get("start_date") and trip.get("start_date") == trip.get("end_date"):
        return str(trip["start_date"])
    return ""


def prefixed_course_name(trip: dict[str, Any], member: dict[str, Any]) -> str:
    """'2027-04-12 Moab Rim Trail' — devices sort courses alphabetically,
    so the trip lands on the watch in chronological order."""
    name = str(member.get("name") or "Trail").strip()
    day = member_display_date(trip, member)
    if day and not name.startswith(day):
        return f"{day} {name}"
    return name


def safe_gpx_filename(course_name: str, fallback_stem: str) -> str:
    stem = "".join(
        c if c.isalnum() or c in " ._-()" else "_" for c in course_name
    ).strip() or fallback_stem
    return f"{stem[:120]}.gpx"


_NAME_RE = re.compile(r"(<name>)(.*?)(</name>)", re.DOTALL)
_TRK_BODY_RE = re.compile(r"<(?:trkseg|rtept|/(?:trk|rte))\b")


def rename_gpx_course(data: bytes, new_name: str) -> bytes:
    """Rename the track/route <name> in a GPX copy (library file untouched).

    Devices show the internal course name, not the filename, so the date
    prefix must go inside the file. Searching only within the <trk>/<rte>
    header (before the first <trkseg>/<rtept> or closing tag) guarantees we
    never overwrite a <trkpt> or trailing <wpt> <name> when the track itself
    has no <name>.
    """
    text = data.decode("utf-8", errors="replace")
    escaped = xml_escape(new_name)
    for tag in ("trk", "rte"):
        start = text.find(f"<{tag}>")
        if start == -1:
            start = text.find(f"<{tag} ")
        if start == -1:
            continue
        open_end = text.find(">", start)
        if open_end == -1:
            continue
        body_start = open_end + 1
        stop_match = _TRK_BODY_RE.search(text, body_start)
        header_end = stop_match.start() if stop_match else len(text)
        match = _NAME_RE.search(text, body_start, header_end)
        if match:
            return (text[: match.start()] + f"<name>{escaped}</name>" + text[match.end():]).encode("utf-8")
        return (text[:body_start] + f"<name>{escaped}</name>" + text[body_start:]).encode("utf-8")
    match = _NAME_RE.search(text)
    if match:
        return (text[: match.start()] + f"<name>{escaped}</name>" + text[match.end():]).encode("utf-8")
    return data


def render_member_export_bytes(
    trip: dict[str, Any], member: dict[str, Any], raw_bytes: bytes, date_prefix: bool
) -> bytes:
    """Produce per-member GPX copy bytes, honoring any loop slice or reversal."""
    course_name = prefixed_course_name(trip, member) if date_prefix else str(member.get("name") or "Trail")
    if not member.get("is_trimmed") and not member.get("reversed"):
        return rename_gpx_course(raw_bytes, course_name) if date_prefix else raw_bytes

    pts = _extract_member_gpx_points(member)
    if len(pts) < 2:
        return rename_gpx_course(raw_bytes, course_name) if date_prefix else raw_bytes

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (Trip Planner)"
    gpx.name = course_name
    trk = gpxpy.gpx.GPXTrack(name=course_name)
    seg = gpxpy.gpx.GPXTrackSegment()
    for p in pts:
        seg.points.append(p)
    trk.segments.append(seg)
    gpx.tracks.append(trk)
    return gpx.to_xml().encode("utf-8")
