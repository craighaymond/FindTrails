from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import threading
from typing import Any

_INGEST_DB_LOCK = threading.Lock()

from app.config import AppSettings, load_settings
from app.database import (
    backfill_trail_difficulty,
    delete_trail_record,
    get_known_sha256s,
    get_trail_file_index,
    get_spatial_candidates,
    get_trail_by_id,
    get_trail_by_sha256,
    insert_trail,
    list_trails,
    record_trail_origin,
    update_trail_from_scan,
    update_trail_stats,
)
from app.elevation import enrich_gpx_elevation_detailed
from app.file_safety import atomic_replace_with_backup, restore_from_backup
from app.geocoder import reverse_geocode_offline, sanitize_fs_name
from app.gpx_utils import haversine_m, parse_gpx_bytes
from app.threading_pool import get_worker_pool


@dataclass
class IngestResult:
    status: str  # "imported" | "duplicate_exact" | "duplicate_spatial" | "error"
    message: str
    trail: dict[str, Any] | None = None
    duplicate_of: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "message": self.message,
            "trail": self.trail,
            "duplicate_of": self.duplicate_of,
        }


# Interior-shape thresholds for spatial dedup. Endpoints alone swallowed
# distinct trails sharing a trailhead (west loop vs east loop, loop vs
# out-and-back, short trails at one trailhead). Bias: when in doubt import
# as new — a duplicate in the library is recoverable, a silently swallowed
# trail is not.
_DEDUP_INTERIOR_TOLERANCE_M = 75.0
_DEDUP_INTERIOR_COVERAGE = 0.85


def _candidate_sample_points(cand: dict[str, Any]) -> list[tuple[float, float]]:
    """Sampled (lat, lon) points from a candidate's stored GeoJSON."""
    raw = cand.get("geojson")
    if not raw:
        return []
    try:
        geom = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    lines: list[list[Any]] = []
    if isinstance(geom, dict):
        if geom.get("type") == "LineString":
            lines = [geom.get("coordinates") or []]
        elif geom.get("type") == "MultiLineString":
            lines = geom.get("coordinates") or []
    pts: list[tuple[float, float]] = []
    for line in lines:
        for c in line:
            if isinstance(c, (list, tuple)) and len(c) >= 2:
                pts.append((float(c[1]), float(c[0])))
    if len(pts) <= 25:
        return pts
    step = (len(pts) - 1) / 24.0
    sampled = [pts[round(i * step)] for i in range(25)]
    return sampled


def _point_to_polyline_m(
    lat: float, lon: float, polyline: list[tuple[float, float]]
) -> float:
    """Distance from a point to the nearest polyline vertex/segment (local approx)."""
    if not polyline:
        return float("inf")
    # Local equirectangular projection around the query point; accurate
    # enough at dedup tolerances (< a few hundred metres).
    kx = 111320.0 * math.cos(math.radians(lat))
    ky = 110540.0

    def xy(p: tuple[float, float]) -> tuple[float, float]:
        dlon = (p[1] - lon + 540.0) % 360.0 - 180.0
        return (dlon * kx, (p[0] - lat) * ky)

    best = float("inf")
    prev = xy(polyline[0])
    best = min(best, math.hypot(*prev))
    for pt in polyline[1:]:
        cur = xy(pt)
        dx, dy = cur[0] - prev[0], cur[1] - prev[1]
        seg_len2 = dx * dx + dy * dy
        if seg_len2 == 0:
            dist = math.hypot(*cur)
        else:
            t = max(0.0, min(1.0, -(prev[0] * dx + prev[1] * dy) / seg_len2))
            dist = math.hypot(prev[0] + t * dx, prev[1] + t * dy)
        best = min(best, dist)
        prev = cur
    return best


def _interior_matches(
    sample_points: list[tuple[float, float]],
    cand: dict[str, Any],
) -> bool:
    """True when the two routes trace the same path, not just endpoints."""
    cand_pts = _candidate_sample_points(cand)
    if len(sample_points) < 3 or len(cand_pts) < 3:
        # Too little geometry to judge shape: bias toward importing.
        return False
    tol = _DEDUP_INTERIOR_TOLERANCE_M
    covered_new = sum(
        1 for lat, lon in sample_points if _point_to_polyline_m(lat, lon, cand_pts) <= tol
    )
    covered_cand = sum(
        1 for lat, lon in cand_pts if _point_to_polyline_m(lat, lon, sample_points) <= tol
    )
    return (
        covered_new / len(sample_points) >= _DEDUP_INTERIOR_COVERAGE
        and covered_cand / len(cand_pts) >= _DEDUP_INTERIOR_COVERAGE
    )


def _find_spatial_duplicate(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    distance_km: float,
    settings: AppSettings,
    sample_points: list[tuple[float, float]] | None = None,
) -> dict[str, Any] | None:
    candidates = get_spatial_candidates(start_lat, start_lon, margin_deg=0.05)
    max_dist_m = settings.spatial_dedup_distance_m
    len_tol = settings.spatial_dedup_length_pct

    for cand in candidates:
        cand_km = float(cand["distance_km"] or 0.0)
        # Length check always applies (previously skipped under 0.2 km,
        # which swallowed distinct short trails at one trailhead). A small
        # absolute allowance keeps GPS jitter on tiny trails from mattering.
        if distance_km > 0 and cand_km > 0:
            diff_km = abs(distance_km - cand_km)
            diff_ratio = diff_km / max(distance_km, cand_km)
            if diff_ratio > len_tol and diff_km > 0.05:
                continue

        endpoints_match = (
            haversine_m(start_lat, start_lon, cand["start_lat"], cand["start_lon"]) <= max_dist_m
            and haversine_m(end_lat, end_lon, cand["end_lat"], cand["end_lon"]) <= max_dist_m
        ) or (
            haversine_m(start_lat, start_lon, cand["end_lat"], cand["end_lon"]) <= max_dist_m
            and haversine_m(end_lat, end_lon, cand["start_lat"], cand["start_lon"]) <= max_dist_m
        )
        if not endpoints_match:
            continue
        if sample_points and not _interior_matches(sample_points, cand):
            continue
        return cand

    return None


def _unique_target_path(folder: Path, base_name: str) -> Path:
    stem = sanitize_fs_name(base_name, "Untitled Trail")
    candidate = folder / f"{stem}.gpx"
    counter = 2
    while candidate.exists():
        candidate = folder / f"{stem} ({counter}).gpx"
        counter += 1
    return candidate


def _record_origin_from_gpx(trail_id: int, data: bytes) -> None:
    """Persist GPX-embedded origin attribution (Save-As pairing)."""
    try:
        from app.trail_origin import parse_origin_extension
        record = parse_origin_extension(data)
        if record:
            record_trail_origin(trail_id, record)
    except Exception:
        pass  # attribution must never fail an import

def ingest_gpx_bytes(
    data: bytes,
    original_filename: str,
    source: str = "upload",
    source_id: str | None = None,
    source_url: str | None = None,
    override_name: str | None = None,
    allow_spatial_duplicate: bool = False,
    settings: AppSettings | None = None,
    difficulty: str = "",
    activities: Any = None,
) -> IngestResult:
    cfg = settings or load_settings()

    def _dup(existing: dict[str, Any]) -> dict[str, Any]:
        # Re-saving a known trail with richer metadata fills blanks on
        # the existing row instead of dropping the difficulty again.
        if difficulty or activities:
            filled = backfill_trail_difficulty(existing["id"], difficulty, activities)
            if filled:
                return filled
        return existing

    try:
        parsed = parse_gpx_bytes(
            data=data,
            fallback_name=original_filename,
            override_name=override_name,
        )
    except Exception as exc:
        return IngestResult(status="error", message=f"Invalid GPX: {exc}")

    # 1. Exact SHA-256 deduplication
    existing_exact = get_trail_by_sha256(parsed.sha256)
    if existing_exact:
        return IngestResult(
            status="duplicate_exact",
            message=f"Exact duplicate of '{existing_exact['name']}'",
            duplicate_of=_dup(existing_exact),
        )

    # 2. Spatial/route deduplication
    if not allow_spatial_duplicate:
        existing_spatial = _find_spatial_duplicate(
            parsed.start_lat,
            parsed.start_lon,
            parsed.end_lat,
            parsed.end_lon,
            parsed.distance_km,
            cfg,
            sample_points=parsed.sample_points,
        )
        if existing_spatial:
            return IngestResult(
                status="duplicate_spatial",
                message=(
                    f"Route matches existing trail '{existing_spatial['name']}' "
                    f"({existing_spatial['country']}/{existing_spatial['state']})"
                ),
                duplicate_of=_dup(existing_spatial),
            )

    # 2b. Auto-enrich missing elevation (<ele>) via Open-Meteo Copernicus DEM (runs in parallel!)
    elevation_holes = 0
    if parsed.elevation_gain_m == 0.0 and parsed.elevation_loss_m == 0.0:
        enriched_bytes, was_enriched, elevation_holes, _total = (
            enrich_gpx_elevation_detailed(data)
        )
        if was_enriched:
            data = enriched_bytes
            parsed = parse_gpx_bytes(
                data=data,
                fallback_name=original_filename,
                override_name=override_name or parsed.name,
            )

    # 3. Offline Country / State reverse geocoding
    country, state = reverse_geocode_offline(parsed.start_lat, parsed.start_lon)

    # 4-5. Atomic duplicate re-check + file save + SQLite insert
    with _INGEST_DB_LOCK:
        existing_exact = get_trail_by_sha256(parsed.sha256)
        if existing_exact:
            return IngestResult(
                status="duplicate_exact",
                message=f"Exact duplicate of '{existing_exact['name']}'",
                duplicate_of=_dup(existing_exact),
            )
        # Spatial re-check inside the lock: two concurrent near-identical
        # imports previously both passed the unlocked check.
        if not allow_spatial_duplicate:
            existing_spatial = _find_spatial_duplicate(
                parsed.start_lat,
                parsed.start_lon,
                parsed.end_lat,
                parsed.end_lon,
                parsed.distance_km,
                cfg,
                sample_points=parsed.sample_points,
            )
            if existing_spatial:
                return IngestResult(
                    status="duplicate_spatial",
                    message=(
                        f"Route matches existing trail '{existing_spatial['name']}' "
                        f"({existing_spatial['country']}/{existing_spatial['state']})"
                    ),
                    duplicate_of=_dup(existing_spatial),
                )

        target_dir = Path(cfg.trails_dir) / country / state
        target_dir.mkdir(parents=True, exist_ok=True)
        target_path = _unique_target_path(target_dir, parsed.name)
        target_path.write_bytes(data)

        record = {
            "name": parsed.name,
            "filename": target_path.name,
            "file_path": str(target_path),
            "country": country,
            "state": state,
            "source": source,
            "source_id": str(source_id) if source_id is not None else None,
            "source_url": source_url,
            "sha256": parsed.sha256,
            "distance_km": parsed.distance_km,
            "elevation_gain_m": parsed.elevation_gain_m,
            "elevation_loss_m": parsed.elevation_loss_m,
            "route_type": parsed.route_type,
            "difficulty": difficulty or "",
            "activities": activities or [],
            "gpx_date": parsed.gpx_date,
            "min_lat": parsed.min_lat,
            "max_lat": parsed.max_lat,
            "min_lon": parsed.min_lon,
            "max_lon": parsed.max_lon,
            "center_lat": parsed.center_lat,
            "center_lon": parsed.center_lon,
            "start_lat": parsed.start_lat,
            "start_lon": parsed.start_lon,
            "end_lat": parsed.end_lat,
            "end_lon": parsed.end_lon,
            "point_count": parsed.point_count,
            "geojson": parsed.geojson_str,
        }
        try:
            saved = insert_trail(record)
            _record_origin_from_gpx(int(saved["id"]), data)
        except Exception:
            # Don't leave an orphan file that a later scan would resurrect.
            try:
                target_path.unlink(missing_ok=True)
            except Exception:
                pass
            raise
    try:
        from app.gpx_health import gpx_health_checker

        gpx_health_checker.schedule_check(delay_sec=4.0)
    except Exception:
        pass
    message = f"Saved to {country}/{state}/{target_path.name}"
    if elevation_holes:
        message += (
            f" (elevation missing for {elevation_holes} point(s) "
            "after enrichment)"
        )
    return IngestResult(status="imported", message=message, trail=saved)


def replace_trail_gpx_bytes(
    trail_id: int,
    data: bytes,
    override_name: str | None = None,
    *,
    mark_custom: bool = True,
) -> IngestResult:
    """Overwrite an existing library trail's GPX in place (editor Save).

    Identity is preserved: same trail id, file path, source/provenance,
    rating and notes. The previous file is kept as ``<name>.gpx.bak`` and
    restored if the DB update fails. Refuses when the new content is an
    exact duplicate of a *different* trail (sha256 is UNIQUE) rather
    than silently merging two library items.
    """
    existing = get_trail_by_id(trail_id, include_geojson=False)
    if not existing:
        return IngestResult(status="error", message="Trail not found")
    path = Path(existing["file_path"])
    if not path.exists():
        return IngestResult(status="error", message="GPX file missing on disk")
    try:
        parsed = parse_gpx_bytes(
            data=data,
            fallback_name=existing["filename"],
            override_name=override_name or existing["name"],
        )
    except Exception as exc:
        return IngestResult(status="error", message=f"Invalid GPX: {exc}")
    with _INGEST_DB_LOCK:
        conflict = get_trail_by_sha256(parsed.sha256)
        if conflict and int(conflict["id"]) != int(trail_id):
            return IngestResult(
                status="duplicate_exact",
                message=f"Exact duplicate of '{conflict['name']}'",
                duplicate_of=conflict,
            )
        record = {
            "name": override_name or existing["name"],
            "filename": existing["filename"],
            "country": existing["country"],
            "state": existing["state"],
            "sha256": parsed.sha256,
            "distance_km": parsed.distance_km,
            "elevation_gain_m": parsed.elevation_gain_m,
            "elevation_loss_m": parsed.elevation_loss_m,
            "route_type": parsed.route_type,
            "gpx_date": parsed.gpx_date or existing.get("gpx_date") or "",
            "min_lat": parsed.min_lat,
            "max_lat": parsed.max_lat,
            "min_lon": parsed.min_lon,
            "max_lon": parsed.max_lon,
            "center_lat": parsed.center_lat,
            "center_lon": parsed.center_lon,
            "start_lat": parsed.start_lat,
            "start_lon": parsed.start_lon,
            "end_lat": parsed.end_lat,
            "end_lon": parsed.end_lon,
            "point_count": parsed.point_count,
            "is_custom": 1 if mark_custom else 0,
            "geojson": parsed.geojson_str,
        }
        atomic_replace_with_backup(path, data)
        try:
            update_trail_from_scan(trail_id, record)
        except Exception:
            restore_from_backup(path)
            raise
    saved = get_trail_by_id(trail_id, include_geojson=False)
    return IngestResult(
        status="updated",
        message=f"Updated '{record['name']}' in place (previous version kept as {path.name}.bak)",
        trail=saved,
    )


def _parse_local_file(gpx_file: Path) -> tuple[Path, Any, tuple[str, str]] | None:
    try:
        data = gpx_file.read_bytes()
        parsed = parse_gpx_bytes(data, fallback_name=gpx_file.name)
        loc = reverse_geocode_offline(parsed.start_lat, parsed.start_lon)
        return (gpx_file, parsed, loc)
    except Exception:
        return None


def _hash_local_file(gpx_file: Path) -> tuple[Path, str | None]:
    try:
        return gpx_file, hashlib.sha256(gpx_file.read_bytes()).hexdigest()
    except Exception:
        return gpx_file, None


def scan_library_folder(settings: AppSettings | None = None) -> dict[str, int]:
    """Index any .gpx files already present in the configured trails folder using the bounded thread pool.

    Change detection first: files whose SHA-256 already matches the DB row
    for that path (or any known trail) are skipped without GPX parsing or
    reverse geocoding, so an unchanged rescan is hash-only.
    """
    cfg = settings or load_settings()
    root = Path(cfg.trails_dir)
    root.mkdir(parents=True, exist_ok=True)

    gpx_files = [p for p in root.rglob("*.gpx") if p.is_file()]
    counts = {"imported": 0, "duplicate_exact": 0, "duplicate_spatial": 0, "error": 0}
    if not gpx_files:
        return counts

    file_index = get_trail_file_index()
    known_shas = get_known_sha256s()
    pool = get_worker_pool()

    to_parse: list[Path] = []
    for gpx_file, sha in pool.map(_hash_local_file, gpx_files):
        if sha is None:
            counts["error"] += 1
            continue
        existing = file_index.get(str(gpx_file))
        if (existing and existing["sha256"] == sha) or sha in known_shas:
            counts["duplicate_exact"] += 1
            continue
        to_parse.append(gpx_file)

    for item in pool.map(_parse_local_file, to_parse):
        if item is None:
            counts["error"] += 1
            continue
        gpx_file, parsed, (country, state) = item
        if parsed.sha256 in known_shas or get_trail_by_sha256(parsed.sha256):
            counts["duplicate_exact"] += 1
            continue

        record = {
            "name": parsed.name,
            "filename": gpx_file.name,
            "file_path": str(gpx_file),
            "country": country,
            "state": state,
            "source": "local_scan",
            "source_id": None,
            "source_url": None,
            "sha256": parsed.sha256,
            "distance_km": parsed.distance_km,
            "elevation_gain_m": parsed.elevation_gain_m,
            "elevation_loss_m": parsed.elevation_loss_m,
            "route_type": parsed.route_type,
            "gpx_date": parsed.gpx_date,
            "min_lat": parsed.min_lat,
            "max_lat": parsed.max_lat,
            "min_lon": parsed.min_lon,
            "max_lon": parsed.max_lon,
            "center_lat": parsed.center_lat,
            "center_lon": parsed.center_lon,
            "start_lat": parsed.start_lat,
            "start_lon": parsed.start_lon,
            "end_lat": parsed.end_lat,
            "end_lon": parsed.end_lon,
            "point_count": parsed.point_count,
            "geojson": parsed.geojson_str,
        }
        try:
            with _INGEST_DB_LOCK:
                existing_row = file_index.get(str(gpx_file))
                if existing_row is not None:
                    update_trail_from_scan(int(existing_row["id"]), record)
                    _record_origin_from_gpx(int(existing_row["id"]), gpx_file.read_bytes())
                else:
                    _saved = insert_trail(record)
                    _record_origin_from_gpx(int(_saved["id"]), gpx_file.read_bytes())
            known_shas.add(parsed.sha256)
            counts["imported"] += 1
        except Exception:
            counts["error"] += 1

    return counts


class DeleteTrailError(RuntimeError):
    """Delete could not be completed consistently; nothing was pretended."""


def delete_trail(trail_id: int, delete_file: bool = True) -> bool:
    """Delete a trail. Returns False only when the trail doesn't exist.

    With delete_file=True the file is removed (and verified gone) BEFORE
    the DB row, so a failure leaves both intact and raises DeleteTrailError
    instead of reporting success while the file resurrects on next scan.
    With delete_file=False the file is intentionally kept (explicit
    keep-file option) and only the library record is removed.
    """
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        return False
    if delete_file:
        path = Path(trail["file_path"])
        if path.exists() or path.is_symlink():
            try:
                path.unlink()
            except Exception as exc:
                raise DeleteTrailError(
                    f"Could not delete the trail file {path}: {exc}. "
                    "The trail was NOT deleted."
                ) from exc
            if path.exists():
                raise DeleteTrailError(
                    f"Trail file {path} still exists after delete attempt. "
                    "The trail was NOT deleted."
                )
    removed = delete_trail_record(trail_id)
    if not removed:
        return False
    return True


# SHAs already DEM-checked this process (flat trails stay gain=loss=0, so
# without this every library enrich re-asks the DEM for them).
_ENRICH_ATTEMPTED_SHAS: set[str] = set()
_ENRICH_ATTEMPTED_LOCK = threading.Lock()


def _enrich_single_trail(
    t: dict[str, Any], force: bool = False
) -> tuple[int, Any, bool] | None:
    path = Path(t["file_path"])
    if not path.exists():
        return None
    try:
        data = path.read_bytes()
        file_sha = hashlib.sha256(data).hexdigest()
        if not force and file_sha == t.get("sha256"):
            has_elevation = float(t.get("elevation_gain_m") or 0) > 0 or float(
                t.get("elevation_loss_m") or 0
            ) > 0
            if has_elevation:
                # DB stats already reflect this exact file; re-parsing would
                # reproduce them. Sentinel parsed=None means "unchanged".
                return (t["id"], None, False, 0)
            with _ENRICH_ATTEMPTED_LOCK:
                if file_sha in _ENRICH_ATTEMPTED_SHAS:
                    return (t["id"], None, False, 0)
        parsed = parse_gpx_bytes(data, fallback_name=path.name, override_name=t["name"])
        did_ele = False
        holes = 0
        if parsed.elevation_gain_m == 0.0 and parsed.elevation_loss_m == 0.0:
            new_data, did_ele, holes, _total = enrich_gpx_elevation_detailed(data)
            if did_ele:
                # Validate before replacing: enriched GPX must parse and keep
                # every point; then atomic replace with a .bak of the original.
                new_parsed = parse_gpx_bytes(
                    new_data, fallback_name=path.name, override_name=t["name"]
                )
                if new_parsed.point_count != parsed.point_count:
                    raise ValueError(
                        "Elevation enrichment changed the point count "
                        f"({parsed.point_count} -> {new_parsed.point_count}); file left unchanged."
                    )
                atomic_replace_with_backup(path, new_data)
                parsed = new_parsed
        with _ENRICH_ATTEMPTED_LOCK:
            if len(_ENRICH_ATTEMPTED_SHAS) > 10000:
                _ENRICH_ATTEMPTED_SHAS.clear()
            _ENRICH_ATTEMPTED_SHAS.add(file_sha)
            _ENRICH_ATTEMPTED_SHAS.add(parsed.sha256)
        return (t["id"], parsed, did_ele, holes)
    except Exception:
        return None


def enrich_trail_by_id(trail_id: int) -> dict[str, Any] | None:
    """Fetch DEM elevation for a single library trail and persist it to disk + SQLite."""
    t = get_trail_by_id(trail_id, include_geojson=False)
    if not t:
        return None
    res = _enrich_single_trail(t, force=True)
    if res is None:
        return {
            "enriched": False,
            "elevation_gain_m": t["elevation_gain_m"],
            "elevation_loss_m": t["elevation_loss_m"],
            "route_type": t["route_type"],
        }
    _, parsed, did_ele, holes = res
    try:
        update_trail_stats(
            trail_id,
            parsed.elevation_gain_m,
            parsed.elevation_loss_m,
            parsed.route_type,
            parsed.sha256,
            parsed.gpx_date,
        )
    except Exception:
        if did_ele:
            try:
                restore_from_backup(Path(t["file_path"]))
            except Exception:
                pass
        raise
    return {
        "enriched": did_ele,
        "elevation_holes": holes,
        "elevation_warning": (
            f"Elevation is still missing for {holes} point(s)."
            if holes else ""
        ),
        "elevation_gain_m": parsed.elevation_gain_m,
        "elevation_loss_m": parsed.elevation_loss_m,
        "route_type": parsed.route_type,
    }


def enrich_library_trails() -> dict[str, int]:
    """Backfill DEM elevation and route_type for existing trails using the bounded thread pool."""
    trails = list_trails(include_geojson=False)
    enriched = 0
    updated_shape = 0
    skipped = 0
    with_holes = 0
    if not trails:
        return {"enriched_elevation": 0, "updated_route_type": 0,
                "skipped": 0, "trails_with_elevation_holes": 0}

    pool = get_worker_pool()
    for res in pool.map(_enrich_single_trail, trails):
        if res is None:
            skipped += 1
            continue
        trail_id, parsed, did_ele, holes = res
        if parsed is None:
            skipped += 1  # unchanged file, DB stats already current
            continue
        update_trail_stats(
            trail_id,
            parsed.elevation_gain_m,
            parsed.elevation_loss_m,
            parsed.route_type,
            parsed.sha256,
            parsed.gpx_date,
        )
        if did_ele:
            enriched += 1
            if holes:
                with_holes += 1
        else:
            updated_shape += 1
    return {"enriched_elevation": enriched, "updated_route_type": updated_shape,
            "skipped": skipped, "trails_with_elevation_holes": with_holes}
