from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from app.config import DB_PATH, DATA_DIR


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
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
                distance_km, elevation_gain_m, elevation_loss_m, route_type,
                min_lat, max_lat, min_lon, max_lon,
                center_lat, center_lon, start_lat, start_lon, end_lat, end_lon,
                point_count, geojson, created_at
            ) VALUES (
                :name, :filename, :file_path, :country, :state,
                :source, :source_id, :source_url, :sha256,
                :distance_km, :elevation_gain_m, :elevation_loss_m, :route_type,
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
) -> None:
    with get_db() as conn:
        conn.execute(
            """
            UPDATE trails
            SET elevation_gain_m = ?, elevation_loss_m = ?, route_type = ?, sha256 = ?
            WHERE id = ?
            """,
            (elevation_gain_m, elevation_loss_m, route_type, sha256, trail_id),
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
        return {
            "total_trails": totals["total_trails"],
            "total_countries": totals["total_countries"],
            "total_states": totals["total_states"],
            "total_distance_km": round(float(totals["total_distance_km"]), 2),
            "locations": [dict(r) for r in locations],
        }
