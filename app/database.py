from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from app.config import DB_PATH, DATA_DIR


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA cache_size=-16000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trails (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                filename TEXT NOT NULL,
                file_path TEXT NOT NULL UNIQUE,
                country TEXT NOT NULL,
                state TEXT NOT NULL,
                source TEXT NOT NULL,
                source_id TEXT,
                source_url TEXT,
                sha256 TEXT NOT NULL UNIQUE,
                distance_km REAL NOT NULL DEFAULT 0,
                elevation_gain_m REAL NOT NULL DEFAULT 0,
                elevation_loss_m REAL NOT NULL DEFAULT 0,
                route_type TEXT NOT NULL DEFAULT 'One-Way',
                gpx_date TEXT NOT NULL DEFAULT '',
                user_rating INTEGER,
                notes TEXT NOT NULL DEFAULT '',
                min_lat REAL NOT NULL,
                max_lat REAL NOT NULL,
                min_lon REAL NOT NULL,
                max_lon REAL NOT NULL,
                center_lat REAL NOT NULL,
                center_lon REAL NOT NULL,
                start_lat REAL NOT NULL,
                start_lon REAL NOT NULL,
                end_lat REAL NOT NULL,
                end_lon REAL NOT NULL,
                point_count INTEGER NOT NULL DEFAULT 0,
                geojson TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trails_location ON trails(country, state)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trails_source ON trails(source, source_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trails_bounds ON trails(min_lat, max_lat, min_lon, max_lon)"
        )
        # Safe schema migration for existing databases
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(trails)").fetchall()}
        if "route_type" not in cols:
            conn.execute("ALTER TABLE trails ADD COLUMN route_type TEXT NOT NULL DEFAULT 'One-Way'")
        if "user_rating" not in cols:
            conn.execute("ALTER TABLE trails ADD COLUMN user_rating INTEGER")
        if "notes" not in cols:
            conn.execute("ALTER TABLE trails ADD COLUMN notes TEXT NOT NULL DEFAULT ''")
        if "gpx_date" not in cols:
            conn.execute("ALTER TABLE trails ADD COLUMN gpx_date TEXT NOT NULL DEFAULT ''")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS discovered_cache (
                cache_key TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                source_id TEXT NOT NULL,
                source_label TEXT NOT NULL,
                name TEXT NOT NULL,
                country TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT '',
                region TEXT NOT NULL DEFAULT '',
                distance_km REAL NOT NULL DEFAULT 0,
                route_type TEXT NOT NULL DEFAULT 'Trail',
                difficulty TEXT NOT NULL DEFAULT '',
                surface TEXT NOT NULL DEFAULT '',
                activities TEXT NOT NULL DEFAULT '[]',
                description TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                min_lat REAL NOT NULL,
                max_lat REAL NOT NULL,
                min_lon REAL NOT NULL,
                max_lon REAL NOT NULL,
                start_lat REAL NOT NULL,
                start_lon REAL NOT NULL,
                geojson TEXT NOT NULL,
                cached_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_bounds ON discovered_cache(min_lat, max_lat, min_lon, max_lon)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scanned_tiles (
                tile_key TEXT PRIMARY KEY,
                south REAL NOT NULL,
                north REAL NOT NULL,
                west REAL NOT NULL,
                east REAL NOT NULL,
                trail_count INTEGER NOT NULL DEFAULT 0,
                scanned_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gpx_health (
                trail_id INTEGER PRIMARY KEY,
                sha256 TEXT NOT NULL,
                status TEXT NOT NULL,
                issues_json TEXT NOT NULL DEFAULT '[]',
                auto_fixable INTEGER NOT NULL DEFAULT 0,
                dismissed INTEGER NOT NULL DEFAULT 0,
                checked_at TEXT NOT NULL
            )
            """
        )


def _row_to_dict(row: sqlite3.Row, include_geojson: bool = False) -> dict[str, Any]:
    item = dict(row)
    if include_geojson:
        item["geojson"] = json.loads(item["geojson"])
    else:
        item.pop("geojson", None)
    return item


def get_trail_by_sha256(sha256: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trails WHERE sha256 = ?", (sha256,)).fetchone()
        return _row_to_dict(row) if row else None


def get_trail_by_id(trail_id: int, include_geojson: bool = True) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        return _row_to_dict(row, include_geojson=include_geojson) if row else None


def get_existing_source_ids(source: str) -> set[str]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT source_id FROM trails WHERE source = ? AND source_id IS NOT NULL",
            (source,),
        ).fetchall()
        return {str(r["source_id"]) for r in rows}


def get_spatial_candidates(
    lat: float,
    lon: float,
    margin_deg: float = 0.05,
) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, name, country, state, file_path, distance_km,
                   start_lat, start_lon, end_lat, end_lon
            FROM trails
            WHERE (
                (start_lat BETWEEN ? AND ? AND start_lon BETWEEN ? AND ?)
                OR
                (end_lat BETWEEN ? AND ? AND end_lon BETWEEN ? AND ?)
            )
            """,
            (
                lat - margin_deg,
                lat + margin_deg,
                lon - margin_deg,
                lon + margin_deg,
                lat - margin_deg,
                lat + margin_deg,
                lon - margin_deg,
                lon + margin_deg,
            ),
        ).fetchall()
        return [dict(r) for r in rows]


def insert_trail(record: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO trails (
                name, filename, file_path, country, state,
                source, source_id, source_url, sha256,
                distance_km, elevation_gain_m, elevation_loss_m, route_type, gpx_date,
                min_lat, max_lat, min_lon, max_lon,
                center_lat, center_lon, start_lat, start_lon, end_lat, end_lon,
                point_count, geojson, created_at
            ) VALUES (
                :name, :filename, :file_path, :country, :state,
                :source, :source_id, :source_url, :sha256,
                :distance_km, :elevation_gain_m, :elevation_loss_m, :route_type, :gpx_date,
                :min_lat, :max_lat, :min_lon, :max_lon,
                :center_lat, :center_lon, :start_lat, :start_lon, :end_lat, :end_lon,
                :point_count, :geojson, :created_at
            )
            """,
            {**record, "created_at": now},
        )
        trail_id = cur.lastrowid
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        return _row_to_dict(row, include_geojson=False)


def list_trails(
    q: str | None = None,
    country: str | None = None,
    state: str | None = None,
    source: str | None = None,
    include_geojson: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if q:
        like = f"%{q.strip()}%"
        clauses.append("(name LIKE ? OR country LIKE ? OR state LIKE ? OR filename LIKE ?)")
        params.extend([like, like, like, like])
    if country:
        clauses.append("country = ?")
        params.append(country)
    if state:
        clauses.append("state = ?")
        params.append(state)
    if source:
        clauses.append("source = ?")
        params.append(source)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM trails {where} ORDER BY country ASC, state ASC, name ASC"
    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r, include_geojson=include_geojson) for r in rows]


def delete_trail_record(trail_id: int) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM gpx_health WHERE trail_id = ?", (trail_id,))
        conn.execute("DELETE FROM trails WHERE id = ?", (trail_id,))
        return _row_to_dict(row, include_geojson=False)


def update_trail_meta(trail_id: int, user_rating: int | None = None, notes: str | None = None) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        if not row:
            return None
        new_rating = user_rating if user_rating is not None else row["user_rating"]
        if new_rating == 0:
            new_rating = None
        new_notes = notes if notes is not None else row["notes"]
        conn.execute(
            "UPDATE trails SET user_rating = ?, notes = ? WHERE id = ?",
            (new_rating, new_notes, trail_id),
        )
        updated = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        return _row_to_dict(updated, include_geojson=False)


def update_trail_stats(
    trail_id: int,
    elevation_gain_m: float,
    elevation_loss_m: float,
    route_type: str,
    sha256: str,
    gpx_date: str = "",
) -> None:
    with get_db() as conn:
        conn.execute(
            """
            UPDATE trails
            SET elevation_gain_m = ?, elevation_loss_m = ?, route_type = ?, sha256 = ?,
                gpx_date = CASE WHEN ? <> '' THEN ? ELSE gpx_date END
            WHERE id = ?
            """,
            (elevation_gain_m, elevation_loss_m, route_type, sha256, gpx_date, gpx_date, trail_id),
        )


def get_library_summary() -> dict[str, Any]:
    with get_db() as conn:
        totals = conn.execute(
            """
            SELECT
                COUNT(*) AS total_trails,
                COUNT(DISTINCT country) AS total_countries,
                COUNT(DISTINCT country || '|' || state) AS total_states,
                COALESCE(SUM(distance_km), 0) AS total_distance_km
            FROM trails
            """
        ).fetchone()
        locations = conn.execute(
            """
            SELECT country, state, COUNT(*) AS count
            FROM trails
            GROUP BY country, state
            ORDER BY country ASC, state ASC
            """
        ).fetchall()
        cache_row = conn.execute("SELECT COUNT(*) AS cnt FROM discovered_cache").fetchone()
        return {
            "total_trails": totals["total_trails"],
            "total_countries": totals["total_countries"],
            "total_states": totals["total_states"],
            "total_distance_km": round(float(totals["total_distance_km"]), 2),
            "cached_discovered": cache_row["cnt"] if cache_row else 0,
            "locations": [dict(r) for r in locations],
        }


def upsert_discovered_trails(records: list[dict[str, Any]]) -> int:
    if not records:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.executemany(
            """
            INSERT INTO discovered_cache (
                cache_key, source, source_id, source_label, name,
                country, state, region, distance_km, route_type,
                difficulty, surface, activities, description, url,
                min_lat, max_lat, min_lon, max_lon, start_lat, start_lon,
                geojson, cached_at
            ) VALUES (
                :cache_key, :source, :source_id, :source_label, :name,
                :country, :state, :region, :distance_km, :route_type,
                :difficulty, :surface, :activities, :description, :url,
                :min_lat, :max_lat, :min_lon, :max_lon, :start_lat, :start_lon,
                :geojson, :cached_at
            )
            ON CONFLICT(cache_key) DO UPDATE SET
                name = excluded.name,
                distance_km = excluded.distance_km,
                route_type = excluded.route_type,
                difficulty = excluded.difficulty,
                surface = excluded.surface,
                activities = excluded.activities,
                description = excluded.description,
                geojson = excluded.geojson,
                cached_at = excluded.cached_at
            """,
            [{**r, "cached_at": now} for r in records],
        )
    return len(records)


def query_discovered_in_bbox(
    south: float, north: float, west: float, east: float, limit: int = 500
) -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT * FROM discovered_cache
            WHERE max_lat >= ? AND min_lat <= ?
              AND max_lon >= ? AND min_lon <= ?
            ORDER BY name ASC
            LIMIT ?
            """,
            (south, north, west, east, limit),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["activities"] = json.loads(item["activities"] or "[]")
            item["geojson"] = json.loads(item["geojson"])
            out.append(item)
        return out


def get_all_existing_source_keys() -> set[str]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT source, source_id FROM trails WHERE source_id IS NOT NULL"
        ).fetchall()
        return {f"{r['source']}::{r['source_id']}" for r in rows}


def get_cache_stats() -> dict[str, Any]:
    with get_db() as conn:
        total = conn.execute("SELECT COUNT(*) AS cnt FROM discovered_cache").fetchone()["cnt"]
        by_src = conn.execute(
            "SELECT source_label, COUNT(*) AS cnt FROM discovered_cache GROUP BY source_label ORDER BY cnt DESC"
        ).fetchall()
        return {
            "total_cached": total,
            "by_source": [{"label": r["source_label"], "count": r["cnt"]} for r in by_src],
        }


def list_all_cluster_points() -> list[dict[str, Any]]:
    """Return lightweight (lat, lon, name, kind) points for all cached & saved library trails."""
    points: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    with get_db() as conn:
        for r in conn.execute(
            "SELECT cache_key, name, start_lat, start_lon FROM discovered_cache WHERE start_lat IS NOT NULL AND start_lon IS NOT NULL"
        ).fetchall():
            k = r["cache_key"]
            seen_keys.add(k)
            points.append(
                {
                    "lat": float(r["start_lat"]),
                    "lon": float(r["start_lon"]),
                    "name": r["name"],
                    "kind": "cached",
                }
            )
        for r in conn.execute(
            "SELECT id, source, source_id, name, start_lat, start_lon FROM trails WHERE start_lat IS NOT NULL AND start_lon IS NOT NULL"
        ).fetchall():
            sk = f"{r['source'] or ''}::{r['source_id'] or ''}"
            if sk in seen_keys:
                continue
            points.append(
                {
                    "lat": float(r["start_lat"]),
                    "lon": float(r["start_lon"]),
                    "name": r["name"],
                    "kind": "library",
                }
            )
    return points


def get_fresh_scanned_tiles(tile_keys: list[str], ttl_days: int = 30) -> set[str]:
    """Return subset of tile_keys that were scanned within ttl_days."""
    if not tile_keys:
        return set()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
    placeholders = ",".join("?" for _ in tile_keys)
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT tile_key FROM scanned_tiles WHERE tile_key IN ({placeholders}) AND scanned_at >= ?",
            [*tile_keys, cutoff],
        ).fetchall()
        return {str(r["tile_key"]) for r in rows}


def mark_tile_scanned(
    tile_key: str,
    south: float,
    north: float,
    west: float,
    east: float,
    trail_count: int,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO scanned_tiles (tile_key, south, north, west, east, trail_count, scanned_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tile_key) DO UPDATE SET
                trail_count = excluded.trail_count,
                scanned_at = excluded.scanned_at
            """,
            (tile_key, south, north, west, east, int(trail_count), now),
        )


def get_discovered_trail_by_key(cache_key: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM discovered_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    return dict(row) if row else None


def clear_discovered_cache() -> int:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM discovered_cache")
        conn.execute("DELETE FROM scanned_tiles")
        return cur.rowcount


def get_checked_health_hashes() -> dict[int, str]:
    """Return {trail_id: sha256} for trails already checked by the GPX health checker."""
    with get_db() as conn:
        rows = conn.execute("SELECT trail_id, sha256 FROM gpx_health").fetchall()
        return {int(r["trail_id"]): str(r["sha256"]) for r in rows}


def upsert_gpx_health(
    trail_id: int,
    sha256: str,
    status: str,
    issues: list[dict[str, Any]],
    auto_fixable: bool,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO gpx_health (trail_id, sha256, status, issues_json, auto_fixable, dismissed, checked_at)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(trail_id) DO UPDATE SET
                sha256 = excluded.sha256,
                status = excluded.status,
                issues_json = excluded.issues_json,
                auto_fixable = excluded.auto_fixable,
                dismissed = CASE WHEN gpx_health.sha256 = excluded.sha256 THEN gpx_health.dismissed ELSE 0 END,
                checked_at = excluded.checked_at
            """,
            (
                trail_id,
                sha256,
                status,
                json.dumps(issues),
                1 if auto_fixable else 0,
                now,
            ),
        )


def list_gpx_health_issues(include_dismissed: bool = False) -> list[dict[str, Any]]:
    where = "WHERE h.status <> 'ok'" + ("" if include_dismissed else " AND h.dismissed = 0")
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT h.trail_id, h.status, h.issues_json, h.auto_fixable, h.dismissed, h.checked_at,
                   t.name, t.country, t.state, t.distance_km, t.file_path, t.source
            FROM gpx_health h
            JOIN trails t ON t.id = h.trail_id
            {where}
            ORDER BY CASE h.status WHEN 'error' THEN 0 ELSE 1 END, t.name ASC
            """
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["issues"] = json.loads(item.pop("issues_json") or "[]")
            item["auto_fixable"] = bool(item["auto_fixable"])
            item["dismissed"] = bool(item["dismissed"])
            out.append(item)
        return out


def dismiss_gpx_health(trail_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE gpx_health SET dismissed = 1 WHERE trail_id = ?", (trail_id,)
        )
        return cur.rowcount > 0


def reset_gpx_health_cache() -> None:
    with get_db() as conn:
        conn.execute("DELETE FROM gpx_health")
