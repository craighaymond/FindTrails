from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import threading
from typing import Any

_INGEST_DB_LOCK = threading.Lock()

from app.config import AppSettings, load_settings
from app.database import (
    delete_trail_record,
    get_known_sha256s,
    get_trail_file_index,
    get_spatial_candidates,
    get_trail_by_id,
    get_trail_by_sha256,
    insert_trail,
    list_trails,
    update_trail_stats,
)
from app.elevation import enrich_gpx_elevation
from app.file_safety import atomic_replace_with_backup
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


def _find_spatial_duplicate(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    distance_km: float,
    settings: AppSettings,
) -> dict[str, Any] | None:
    candidates = get_spatial_candidates(start_lat, start_lon, margin_deg=0.05)
    max_dist_m = settings.spatial_dedup_distance_m
    len_tol = settings.spatial_dedup_length_pct

    for cand in candidates:
        cand_km = float(cand["distance_km"] or 0.0)
        if distance_km > 0.2 and cand_km > 0.2:
            diff_ratio = abs(distance_km - cand_km) / max(distance_km, cand_km)
            if diff_ratio > len_tol:
                continue

        # Check forward direction (start->start and end->end)
        d_ss = haversine_m(start_lat, start_lon, cand["start_lat"], cand["start_lon"])
        d_ee = haversine_m(end_lat, end_lon, cand["end_lat"], cand["end_lon"])
        if d_ss <= max_dist_m and d_ee <= max_dist_m:
            return cand

        # Check reversed direction (start->end and end->start)
        d_se = haversine_m(start_lat, start_lon, cand["end_lat"], cand["end_lon"])
        d_es = haversine_m(end_lat, end_lon, cand["start_lat"], cand["start_lon"])
        if d_se <= max_dist_m and d_es <= max_dist_m:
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


def ingest_gpx_bytes(
    data: bytes,
    original_filename: str,
    source: str = "upload",
    source_id: str | None = None,
    source_url: str | None = None,
    override_name: str | None = None,
    allow_spatial_duplicate: bool = False,
    settings: AppSettings | None = None,
) -> IngestResult:
    cfg = settings or load_settings()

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
            duplicate_of=existing_exact,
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
        )
        if existing_spatial:
            return IngestResult(
                status="duplicate_spatial",
                message=(
                    f"Route matches existing trail '{existing_spatial['name']}' "
                    f"({existing_spatial['country']}/{existing_spatial['state']})"
                ),
                duplicate_of=existing_spatial,
            )

    # 2b. Auto-enrich missing elevation (<ele>) via Open-Meteo Copernicus DEM (runs in parallel!)
    if parsed.elevation_gain_m == 0.0 and parsed.elevation_loss_m == 0.0:
        enriched_bytes, was_enriched = enrich_gpx_elevation(data)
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
                duplicate_of=existing_exact,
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
        saved = insert_trail(record)
    try:
        from app.gpx_health import gpx_health_checker

        gpx_health_checker.schedule_check(delay_sec=4.0)
    except Exception:
        pass
    return IngestResult(
        status="imported",
        message=f"Saved to {country}/{state}/{target_path.name}",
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
            insert_trail(record)
            known_shas.add(parsed.sha256)
            counts["imported"] += 1
        except Exception:
            counts["error"] += 1

    return counts


def delete_trail(trail_id: int, delete_file: bool = True) -> bool:
    removed = delete_trail_record(trail_id)
    if not removed:
        return False
    if delete_file:
        path = Path(removed["file_path"])
        try:
            if path.exists():
                path.unlink()
        except Exception:
            pass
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
                return (t["id"], None, False)
            with _ENRICH_ATTEMPTED_LOCK:
                if file_sha in _ENRICH_ATTEMPTED_SHAS:
                    return (t["id"], None, False)
        parsed = parse_gpx_bytes(data, fallback_name=path.name, override_name=t["name"])
        did_ele = False
        if parsed.elevation_gain_m == 0.0 and parsed.elevation_loss_m == 0.0:
            new_data, did_ele = enrich_gpx_elevation(data)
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
        return (t["id"], parsed, did_ele)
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
    _, parsed, did_ele = res
    update_trail_stats(
        trail_id,
        parsed.elevation_gain_m,
        parsed.elevation_loss_m,
        parsed.route_type,
        parsed.sha256,
        parsed.gpx_date,
    )
    return {
        "enriched": did_ele,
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
    if not trails:
        return {"enriched_elevation": 0, "updated_route_type": 0, "skipped": 0}

    pool = get_worker_pool()
    for res in pool.map(_enrich_single_trail, trails):
        if res is None:
            skipped += 1
            continue
        trail_id, parsed, did_ele = res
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
        else:
            updated_shape += 1
    return {"enriched_elevation": enriched, "updated_route_type": updated_shape, "skipped": skipped}
