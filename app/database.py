from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import DB_PATH, DATA_DIR

CUSTOM_TRAIL_SOURCES: frozenset[str] = frozenset(
    {"edited", "planned_trip", "connector", "custom", "created", "drawn"}
)


def is_custom_source(source: str | None) -> bool:
    return str(source or "").strip().lower() in CUSTOM_TRAIL_SOURCES


def _connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA cache_size=-16000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


# Thread-local persistent connection (issue #13 item 1): connect +
# mkdir + pragma setup per operation was pure overhead on every query.
# Keyed by DB_PATH so a path switch (tests, data-dir move) reconnects
# instead of silently serving the old database. Nested get_db() on the
# same thread uses a SAVEPOINT so inner rollback/commit semantics match
# the old separate-connection behaviour.
_local = threading.local()


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "path", None) != str(DB_PATH):
        if conn is not None:
            conn.close()
        conn = _connect()
        _local.conn = conn
        _local.path = str(DB_PATH)
        _local.depth = 0
    depth = _local.depth
    _local.depth = depth + 1
    savepoint = f"ft_nested_{depth}"
    try:
        if depth:
            conn.execute(f"SAVEPOINT {savepoint}")
        yield conn
        if depth:
            conn.execute(f"RELEASE {savepoint}")
        else:
            conn.commit()
    except Exception:
        if depth:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
        else:
            conn.rollback()
        raise
    finally:
        _local.depth = depth


def init_db() -> None:
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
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
                difficulty TEXT NOT NULL DEFAULT '',
                activities TEXT NOT NULL DEFAULT '[]',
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
                is_custom INTEGER NOT NULL DEFAULT 0,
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
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trails_loc_name ON trails(country, state, name)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trails_name ON trails(name)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trails_start ON trails(start_lat, start_lon)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trails_end ON trails(end_lat, end_lon)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trails_file_path ON trails(file_path)")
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
        if "difficulty" not in cols:
            conn.execute("ALTER TABLE trails ADD COLUMN difficulty TEXT NOT NULL DEFAULT ''")
        if "activities" not in cols:
            conn.execute("ALTER TABLE trails ADD COLUMN activities TEXT NOT NULL DEFAULT '[]'")
        had_is_custom = "is_custom" in cols
        if not had_is_custom:
            conn.execute("ALTER TABLE trails ADD COLUMN is_custom INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "UPDATE trails SET is_custom = 1 "
            "WHERE is_custom = 0 AND LOWER(source) IN "
            "('edited', 'planned_trip', 'connector', 'custom', 'created', 'drawn', 'pin')"
        )
        if not had_is_custom:
            edited_ids: list[tuple[int]] = []
            for r in conn.execute(
                "SELECT id, file_path FROM trails WHERE is_custom = 0"
            ).fetchall():
                try:
                    fp = r["file_path"]
                    if fp and Path(fp).is_file():
                        head = Path(fp).read_bytes()[:4096]
                        if b"Edited GPX (base:" in head or b"<trail_origin>" in head:
                            edited_ids.append((int(r["id"]),))
                except OSError:
                    pass
            if edited_ids:
                conn.executemany("UPDATE trails SET is_custom = 1 WHERE id = ?", edited_ids)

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
            "CREATE INDEX IF NOT EXISTS idx_cache_cached_at ON discovered_cache(cached_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_source_label ON discovered_cache(source_label)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_start ON discovered_cache(start_lat, start_lon)"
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
                scanned_at TEXT NOT NULL,
                unnamed_verified INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        scanned_cols = {r["name"] for r in conn.execute("PRAGMA table_info(scanned_tiles)").fetchall()}
        if "unnamed_verified" not in scanned_cols:
            conn.execute(
                "ALTER TABLE scanned_tiles ADD COLUMN unnamed_verified INTEGER NOT NULL DEFAULT 0"
            )
            # Heal `:unnamed` tile entries from v1.0.55-v1.0.62 that were marked scanned
            # when Overpass/OSM failed and yielded zero `osm_unnamed` trails.
            conn.execute(
                """
                DELETE FROM scanned_tiles
                WHERE tile_key LIKE '%:unnamed'
                  AND NOT EXISTS (
                    SELECT 1 FROM discovered_cache d
                    WHERE d.source = 'osm_unnamed'
                      AND d.max_lat >= scanned_tiles.south
                      AND d.min_lat <= scanned_tiles.north
                      AND d.max_lon >= scanned_tiles.west
                      AND d.min_lon <= scanned_tiles.east
                  )
                """
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                start_date TEXT NOT NULL DEFAULT '',
                end_date TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0,
                area_south REAL,
                area_north REAL,
                area_west REAL,
                area_east REAL,
                area_label TEXT NOT NULL DEFAULT '',
                connector_rules_json TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        trip_cols = {r["name"] for r in conn.execute("PRAGMA table_info(trips)").fetchall()}
        for col_name, col_ddl in (
            ("area_south", "REAL"),
            ("area_north", "REAL"),
            ("area_west", "REAL"),
            ("area_east", "REAL"),
            ("area_label", "TEXT NOT NULL DEFAULT ''"),
            ("connector_rules_json", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col_name not in trip_cols:
                conn.execute(f"ALTER TABLE trips ADD COLUMN {col_name} {col_ddl}")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trip_trails (
                trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
                trail_id INTEGER NOT NULL REFERENCES trails(id) ON DELETE CASCADE,
                position INTEGER NOT NULL DEFAULT 0,
                day_date TEXT NOT NULL DEFAULT '',
                day_label TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                reversed INTEGER NOT NULL DEFAULT 0,
                trim_start_idx INTEGER,
                trim_end_idx INTEGER,
                PRIMARY KEY (trip_id, trail_id)
            )
            """
        )
        tt_cols = {r["name"] for r in conn.execute("PRAGMA table_info(trip_trails)").fetchall()}
        for col_name, col_ddl in (
            ("reversed", "INTEGER NOT NULL DEFAULT 0"),
            ("trim_start_idx", "INTEGER"),
            ("trim_end_idx", "INTEGER"),
        ):
            if col_name not in tt_cols:
                conn.execute(f"ALTER TABLE trip_trails ADD COLUMN {col_name} {col_ddl}")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trip_trails_trail ON trip_trails(trail_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trip_connectors (
                trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
                leg_index INTEGER NOT NULL,
                from_trail_id INTEGER NOT NULL REFERENCES trails(id) ON DELETE CASCADE,
                to_trail_id INTEGER NOT NULL REFERENCES trails(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'ok',
                distance_km REAL NOT NULL DEFAULT 0,
                elevation_gain_m REAL NOT NULL DEFAULT 0,
                elevation_loss_m REAL NOT NULL DEFAULT 0,
                max_grade_pct REAL NOT NULL DEFAULT 0,
                on_network_pct REAL NOT NULL DEFAULT 0,
                summary TEXT NOT NULL DEFAULT '',
                warnings_json TEXT NOT NULL DEFAULT '[]',
                geojson TEXT NOT NULL DEFAULT '',
                search_south REAL,
                search_north REAL,
                search_west REAL,
                search_east REAL,
                search_cell_m REAL,
                search_rows INTEGER,
                search_cols INTEGER,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (trip_id, leg_index)
            )
            """
        )
        tc_cols = {r["name"] for r in conn.execute("PRAGMA table_info(trip_connectors)").fetchall()}
        for col_name, col_ddl in (
            ("search_south", "REAL"),
            ("search_north", "REAL"),
            ("search_west", "REAL"),
            ("search_east", "REAL"),
            ("search_cell_m", "REAL"),
            ("search_rows", "INTEGER"),
            ("search_cols", "INTEGER"),
            ("used_trails_json", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if col_name not in tc_cols:
                conn.execute(f"ALTER TABLE trip_connectors ADD COLUMN {col_name} {col_ddl}")

        # Labeled cost-profile variants per connector leg (issue #3).
        # trip_connectors remains the SELECTED route mirror so totals/GPX
        # keep reading one row per leg; variants carry every profile.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trip_connector_variants (
                trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
                leg_index INTEGER NOT NULL,
                profile TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ok',
                distance_km REAL NOT NULL DEFAULT 0,
                elevation_gain_m REAL NOT NULL DEFAULT 0,
                elevation_loss_m REAL NOT NULL DEFAULT 0,
                max_grade_pct REAL NOT NULL DEFAULT 0,
                on_network_pct REAL NOT NULL DEFAULT 0,
                summary TEXT NOT NULL DEFAULT '',
                warnings_json TEXT NOT NULL DEFAULT '[]',
                used_trails_json TEXT NOT NULL DEFAULT '[]',
                geojson TEXT NOT NULL DEFAULT '',
                deduped_into TEXT NOT NULL DEFAULT '',
                selected INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (trip_id, leg_index, profile)
            )
            """
        )
        tcv_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(trip_connector_variants)").fetchall()
        }
        if "used_trails_json" not in tcv_cols:
            conn.execute(
                "ALTER TABLE trip_connector_variants ADD COLUMN used_trails_json TEXT NOT NULL DEFAULT '[]'"
            )
        # Backfill legacy single-route legs as the Balanced selected variant.
        conn.execute(
            """
            INSERT OR IGNORE INTO trip_connector_variants (
                trip_id, leg_index, profile, status, distance_km,
                elevation_gain_m, elevation_loss_m, max_grade_pct,
                on_network_pct, summary, warnings_json, used_trails_json, geojson,
                deduped_into, selected, updated_at)
            SELECT trip_id, leg_index, 'balanced', status, distance_km,
                   elevation_gain_m, elevation_loss_m, max_grade_pct,
                   on_network_pct, summary, warnings_json, used_trails_json, geojson,
                   '', 1, updated_at FROM trip_connectors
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

        # Monotonic library version, bumped by trigger on ANY trails
        # mutation (insert/update/delete, including direct SQL). The
        # aggregate fingerprint alone misses same-stat edits (rename,
        # notes), which would make ETag/bytes-cache invalidation serve
        # stale list/geojson payloads; version makes it exact.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS library_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                version INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute("INSERT OR IGNORE INTO library_meta (id, version) VALUES (1, 0)")
        # Device groups / trip packs (#24): membership keyed by
        # geometry identity; trail_id SET NULL keeps missing members.
        from app.device_groups import ensure_tables as _ensure_groups
        _ensure_groups(conn)
        # Origin attribution for editor Save-As copies: pairs an edited
        # copy with its original (stable uid also embedded in the GPX).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trail_origins (
                trail_id INTEGER PRIMARY KEY REFERENCES trails(id) ON DELETE CASCADE,
                uid TEXT NOT NULL,
                origin_trail_id INTEGER REFERENCES trails(id) ON DELETE SET NULL,
                origin_name TEXT NOT NULL DEFAULT '',
                origin_filename TEXT NOT NULL DEFAULT '',
                origin_sha256 TEXT NOT NULL DEFAULT '',
                origin_geometry_hash TEXT NOT NULL DEFAULT '',
                edited_at TEXT NOT NULL DEFAULT '',
                edit_summary TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trail_origins_uid ON trail_origins(uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_trail_origins_origin ON trail_origins(origin_trail_id)")
        for event in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS trails_version_{event.lower()}
                AFTER {event} ON trails
                BEGIN
                    UPDATE library_meta SET version = version + 1 WHERE id = 1;
                END
                """
            )

        # Backfill difficulty/activities for library trails saved before
        # those columns existed, from the discovered cache (same
        # source::source_id key). Idempotent: only empty fields fill, so
        # repeat boots match no rows. cache_key is the PK, so each
        # candidate is an index lookup, not a scan of the cache.
        conn.execute(
            """
            UPDATE trails SET
                difficulty = CASE WHEN difficulty = '' THEN COALESCE(
                    (SELECT difficulty FROM discovered_cache
                     WHERE cache_key = trails.source || '::' || trails.source_id), '')
                    ELSE difficulty END,
                activities = CASE WHEN activities = '[]' THEN COALESCE(
                    (SELECT activities FROM discovered_cache
                     WHERE cache_key = trails.source || '::' || trails.source_id), '[]')
                    ELSE activities END
            WHERE source_id IS NOT NULL
              AND (difficulty = '' OR activities = '[]')
              AND EXISTS (SELECT 1 FROM discovered_cache
                          WHERE cache_key = trails.source || '::' || trails.source_id
                            AND (difficulty <> '' OR activities <> '[]'))
            """
        )


def _parse_activities(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    if not value or value == "[]":
        return []
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return [str(v) for v in parsed] if isinstance(parsed, list) else []


def _row_to_dict(row: sqlite3.Row, include_geojson: bool = False) -> dict[str, Any]:
    item = dict(row)
    if "activities" in item:
        item["activities"] = _parse_activities(item["activities"])
    if "is_custom" in item:
        item["is_custom"] = bool(item["is_custom"]) or is_custom_source(item.get("source"))
    if include_geojson:
        item["geojson"] = json.loads(item["geojson"])
    else:
        item.pop("geojson", None)
    return item


def record_trail_origin(trail_id: int, record: dict[str, Any]) -> None:
    """Upsert the origin record for a Save-As copy (pairing key = uid)."""
    origin_trail_id = record.get("origin_trail_id")
    with get_db() as conn:
        if origin_trail_id is None and record.get("origin_sha256"):
            row = conn.execute(
                "SELECT id FROM trails WHERE sha256 = ? AND id != ?",
                (record["origin_sha256"], trail_id)).fetchone()
            origin_trail_id = int(row["id"]) if row else None
        conn.execute(
            """
            INSERT INTO trail_origins (trail_id, uid, origin_trail_id, origin_name,
                origin_filename, origin_sha256, origin_geometry_hash, edited_at, edit_summary)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trail_id) DO UPDATE SET uid=excluded.uid,
                origin_trail_id=excluded.origin_trail_id, origin_name=excluded.origin_name,
                origin_filename=excluded.origin_filename, origin_sha256=excluded.origin_sha256,
                origin_geometry_hash=excluded.origin_geometry_hash,
                edited_at=excluded.edited_at, edit_summary=excluded.edit_summary
            """,
            (trail_id, record.get("uid") or "", origin_trail_id,
             record.get("origin_name") or "", record.get("origin_filename") or "",
             record.get("origin_sha256") or "", record.get("origin_geometry_hash") or "",
             record.get("edited_at") or "", record.get("edit_summary") or ""))


def get_trail_origin(trail_id: int) -> dict[str, Any] | None:
    with get_db() as conn:
        try:
            row = conn.execute(
                "SELECT * FROM trail_origins WHERE trail_id = ?", (trail_id,)).fetchone()
        except Exception:
            return None
        return dict(row) if row else None


def find_trails_by_origin_uid(uid: str) -> list[dict[str, Any]]:
    """Edited copies sharing one origin uid (future compare pairing)."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT o.*, t.name AS trail_name FROM trail_origins o "
            "JOIN trails t ON t.id = o.trail_id WHERE o.uid = ? ORDER BY o.trail_id",
            (uid,)).fetchall()
        return [dict(r) for r in rows]


def get_trail_by_sha256(sha256: str) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trails WHERE sha256 = ?", (sha256,)).fetchone()
        return _row_to_dict(row) if row else None


def get_trail_by_id(trail_id: int, include_geojson: bool = True) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        return _row_to_dict(row, include_geojson=include_geojson) if row else None


def get_trails_by_ids(
    trail_ids: list[int], include_geojson: bool = False
) -> dict[int, dict[str, Any]]:
    """Batch fetch by id in one connection / one IN query (export-zip
    used to open a fresh connection per trail). Missing ids are absent
    from the result; callers keep their own ordering."""
    if not trail_ids:
        return {}
    result: dict[int, dict[str, Any]] = {}
    with get_db() as conn:
        # Chunked: export-zip accepts up to 100k ids, far past
        # SQLite's bound-variable limit for a single IN (...).
        for start in range(0, len(trail_ids), 500):
            chunk = trail_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT * FROM trails WHERE id IN ({placeholders})", chunk
            ).fetchall()
            for row in rows:
                result[row["id"]] = _row_to_dict(
                    row, include_geojson=include_geojson)
    return result


def get_trail_by_source(source: str, source_id: str) -> dict[str, Any] | None:
    """Most recent trail saved from a provenance key (e.g. a trip plan)."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trails WHERE source = ? AND source_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (source, source_id),
        ).fetchone()
        return _row_to_dict(row, include_geojson=False) if row else None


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
    # Longitude window(s), wrapping across the antimeridian when needed.
    lo, hi = lon - margin_deg, lon + margin_deg
    if lo < -180.0:
        lon_ranges = [(-180.0, hi), (lo + 360.0, 180.0)]
    elif hi > 180.0:
        lon_ranges = [(lo, 180.0), (-180.0, hi - 360.0)]
    else:
        lon_ranges = [(lo, hi)]
    lon_clause = " OR ".join("(start_lon BETWEEN ? AND ?)" for _ in lon_ranges)
    lon_clause_end = " OR ".join("(end_lon BETWEEN ? AND ?)" for _ in lon_ranges)
    params: list[Any] = [lat - margin_deg, lat + margin_deg]
    for a, b in lon_ranges:
        params.extend([a, b])
    params.extend([lat - margin_deg, lat + margin_deg])
    for a, b in lon_ranges:
        params.extend([a, b])
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT id, name, country, state, file_path, distance_km,
                   start_lat, start_lon, end_lat, end_lon, geojson
            FROM trails
            WHERE (
                (start_lat BETWEEN ? AND ? AND ({lon_clause}))
                OR
                (end_lat BETWEEN ? AND ? AND ({lon_clause_end}))
            )
            """,
            params,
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
                distance_km, elevation_gain_m, elevation_loss_m, route_type, difficulty, activities, gpx_date,
                min_lat, max_lat, min_lon, max_lon,
                center_lat, center_lon, start_lat, start_lon, end_lat, end_lon,
                point_count, is_custom, geojson, created_at
            ) VALUES (
                :name, :filename, :file_path, :country, :state,
                :source, :source_id, :source_url, :sha256,
                :distance_km, :elevation_gain_m, :elevation_loss_m, :route_type, :difficulty, :activities, :gpx_date,
                :min_lat, :max_lat, :min_lon, :max_lon,
                :center_lat, :center_lon, :start_lat, :start_lon, :end_lat, :end_lon,
                :point_count, :is_custom, :geojson, :created_at
            )
            """,
            {**record, "difficulty": record.get("difficulty") or "",
             "activities": json.dumps(_parse_activities(record.get("activities"))),
             "is_custom": 1 if (record.get("is_custom") or is_custom_source(record.get("source"))) else 0,
             "created_at": now},
        )
        trail_id = cur.lastrowid
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        return _row_to_dict(row, include_geojson=False)


# Explicit column lists: SELECT * dragged the (large) geojson TEXT column
# through every list/scan/dedup call only to pop it afterwards.
_TRAIL_COLUMNS = (
    "id, name, filename, file_path, country, state, source, source_id, source_url, "
    "sha256, distance_km, elevation_gain_m, elevation_loss_m, route_type, difficulty, activities, gpx_date, "
    "user_rating, notes, min_lat, max_lat, min_lon, max_lon, center_lat, center_lon, "
    "start_lat, start_lon, end_lat, end_lon, point_count, is_custom, created_at"
)
_TRAIL_COLUMNS_GEOJSON = _TRAIL_COLUMNS + ", geojson"
# API list payload: only fields the frontend list consumers read (audited
# in app.js: rows/filters/drawer/send/trip-picker/snapshot). Dropped:
# filename, file_path, source_url, sha256, end_lat/lon,
# center_lat/lon, point_count -- full record stays available
# at GET /api/trails/{id}; internal list_trails callers keep "full".
_TRAIL_COLUMNS_LIST = (
    "id, name, country, state, source, source_id, distance_km, elevation_gain_m, "
    "elevation_loss_m, route_type, difficulty, activities, gpx_date, "
    "user_rating, notes, min_lat, max_lat, min_lon, max_lon, "
    "start_lat, start_lon, is_custom, created_at"
)
# Map geometry payload: point features need id (+device flag derived
# from source), line features id/name/device; popup/hover stats resolve
# from the list payload client-side.
_TRAIL_COLUMNS_GEO = "id, name, source, center_lat, center_lon, geojson"
_TRAIL_COLUMN_SETS = {
    "full": _TRAIL_COLUMNS,
    "full_geojson": _TRAIL_COLUMNS_GEOJSON,
    "list": _TRAIL_COLUMNS_LIST,
    "geo": _TRAIL_COLUMNS_GEO,
}


def _bbox_clause(
    bbox: tuple[float, float, float, float],
) -> tuple[str, list[Any]]:
    """SQL overlap test for (south, north, west, east).

    Both the query bbox and a trail's stored bounds may wrap the
    antimeridian (west > east / min_lon > max_lon, the minimal-arc
    convention from gpx_utils._longitude_bounds).
    """
    south, north, west, east = bbox
    lat = "max_lat >= ? AND min_lat <= ?"
    if west <= east:
        # Query is a plain interval. Normal stored bounds overlap plainly;
        # wrapped stored bounds cover [min_lon,180] U [-180,max_lon], so
        # they overlap iff the query reaches either side.
        lon = (
            "((min_lon <= max_lon AND max_lon >= ? AND min_lon <= ?) "
            "OR (min_lon > max_lon AND (? >= min_lon OR ? <= max_lon)))"
        )
        return f"{lat} AND {lon}", [south, north, west, east, east, west]
    # Query wraps: [west,180] U [-180,east]. Wrapped stored bounds always
    # overlap it (both cover the antimeridian); normal bounds overlap iff
    # they reach either side.
    lon = "(min_lon > max_lon OR max_lon >= ? OR min_lon <= ?)"
    return f"{lat} AND {lon}", [south, north, west, east]


def _center_order_clause(
    center: tuple[float, float], lat_col: str, lon_col: str
) -> tuple[str, list[Any]]:
    """ORDER BY squared distance from (lat, lon) center, antimeridian-safe.

    Longitude difference is wrapped to [-180, 180] and scaled by cos(lat)
    so ordering approximates ground distance. Name/id tiebreaks keep the
    order deterministic.
    """
    import math

    clat, clon = center
    cos_lat = max(0.01, math.cos(math.radians(clat)))
    # Floating-point longitude wrap into [-180, 180] (SQLite's % operator
    # truncates floats to integers, which would collapse <1 deg deltas to 0).
    dlon = (
        f"(CASE WHEN ({lon_col} - ?) > 180.0 THEN ({lon_col} - ?) - 360.0 "
        f"WHEN ({lon_col} - ?) < -180.0 THEN ({lon_col} - ?) + 360.0 "
        f"ELSE ({lon_col} - ?) END)"
    )
    expr = (
        f"(({lat_col} - ?) * ({lat_col} - ?) + "
        f"({dlon} * {cos_lat:.6f}) * ({dlon} * {cos_lat:.6f}))"
    )
    return expr, [clat, clat, clon, clon, clon, clon, clon, clon, clon, clon, clon, clon]


def _trail_where(q, country, state, source, bbox):
    clauses: list[str] = []
    params: list[Any] = []
    if q:
        escaped = (
            q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        like = f"%{escaped}%"
        clauses.append(
            "(name LIKE ? ESCAPE '\\' OR country LIKE ? ESCAPE '\\' "
            "OR state LIKE ? ESCAPE '\\' OR filename LIKE ? ESCAPE '\\')"
        )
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
    if bbox is not None:
        clause, bbox_params = _bbox_clause(bbox)
        clauses.append(f"({clause})")
        params.extend(bbox_params)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def count_trails(q=None, country=None, state=None, source=None, bbox=None) -> int:
    where, params = _trail_where(q, country, state, source, bbox)
    with get_db() as conn:
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM trails {where}", params).fetchone()
        return int(row["cnt"])


def list_trails(
    q: str | None = None,
    country: str | None = None,
    state: str | None = None,
    source: str | None = None,
    include_geojson: bool = False,
    bbox: tuple[float, float, float, float] | None = None,
    limit: int | None = None,
    offset: int = 0,
    order_center: tuple[float, float] | None = None,
    column_set: str = "full",
) -> list[dict[str, Any]]:
    where, params = _trail_where(q, country, state, source, bbox)
    if include_geojson and column_set == "full":
        column_set = "full_geojson"
    if column_set not in _TRAIL_COLUMN_SETS:
        raise ValueError(f"unknown column_set: {column_set!r}")
    columns = _TRAIL_COLUMN_SETS[column_set]
    parse_geojson = include_geojson or column_set in ("full_geojson", "geo")
    if order_center is not None:
        expr, center_params = _center_order_clause(order_center, "center_lat", "center_lon")
        order = f"ORDER BY {expr} ASC, name ASC, id ASC"
        params.extend(center_params)
    else:
        order = "ORDER BY country ASC, state ASC, name ASC"
    sql = f"SELECT {columns} FROM trails {where} {order}"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r, include_geojson=parse_geojson) for r in rows]


def list_trails_in_bbox(
    south: float,
    north: float,
    west: float,
    east: float,
    include_geojson: bool = True,
    limit: int | None = None,
    order_center: tuple[float, float] | None = None,
) -> list[dict[str, Any]]:
    """Library trails overlapping a bbox, filtered in SQL (idx_trails_bounds)."""
    return list_trails(
        include_geojson=include_geojson,
        bbox=(south, north, west, east),
        limit=limit,
        order_center=order_center,
    )


def count_trails_in_bbox(
    south: float, north: float, west: float, east: float
) -> int:
    clause, params = _bbox_clause((south, north, west, east))
    with get_db() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM trails WHERE {clause}", params
        ).fetchone()
        return int(row["cnt"])


def get_trail_file_index() -> dict[str, dict[str, Any]]:
    """{file_path: {id, sha256}} for scan change-detection without parsing."""
    with get_db() as conn:
        rows = conn.execute("SELECT id, file_path, sha256 FROM trails").fetchall()
        return {r["file_path"]: {"id": r["id"], "sha256": r["sha256"]} for r in rows}


def get_known_sha256s() -> set[str]:
    with get_db() as conn:
        rows = conn.execute("SELECT sha256 FROM trails").fetchall()
        return {str(r["sha256"]) for r in rows}


def delete_trail_record(trail_id: int) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM gpx_health WHERE trail_id = ?", (trail_id,))
        # Trip memberships cascade with the trail (explicit, so it holds
        # even on a database created before the FK existed).
        conn.execute("DELETE FROM trip_trails WHERE trail_id = ?", (trail_id,))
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


def update_pin_trail(
    trail_id: int,
    *,
    name: str,
    notes: str,
    lat: float,
    lon: float,
    country: str,
    state: str,
    sha256: str,
    geojson: str,
    file_path: str | None = None,
    filename: str | None = None,
    invalidate_adjacent_connectors: bool = False,
) -> dict[str, Any] | None:
    """Update a saved pin (`source='pin'`) in place, optionally clearing stale
    trip connectors touching this pin when its coordinates changed."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        if not row or str(row["source"] or "").lower() != "pin":
            return None
        new_fp = file_path if file_path is not None else row["file_path"]
        new_fn = filename if filename is not None else row["filename"]
        conn.execute(
            """
            UPDATE trails
            SET name = ?, notes = ?, country = ?, state = ?, sha256 = ?,
                file_path = ?, filename = ?,
                min_lat = ?, max_lat = ?, min_lon = ?, max_lon = ?,
                center_lat = ?, center_lon = ?,
                start_lat = ?, start_lon = ?, end_lat = ?, end_lon = ?,
                geojson = ?, is_custom = 1
            WHERE id = ?
            """,
            (
                name, notes, country, state, sha256,
                new_fp, new_fn,
                lat, lat, lon, lon,
                lat, lon,
                lat, lon, lat, lon,
                geojson, trail_id,
            ),
        )
        if invalidate_adjacent_connectors:
            conn.execute(
                "DELETE FROM trip_connectors WHERE from_trail_id = ? OR to_trail_id = ?",
                (trail_id, trail_id),
            )
        updated = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        return _row_to_dict(updated, include_geojson=True)


def backfill_trail_difficulty(
    trail_id: int, difficulty: str = "", activities: Any = None
) -> dict[str, Any] | None:
    """Fill empty difficulty/activities on an existing trail (duplicate
    re-save path); never overwrites values already present."""
    acts = _parse_activities(activities)
    if not difficulty and not acts:
        return get_trail_by_id(trail_id, include_geojson=False)
    with get_db() as conn:
        conn.execute(
            """
            UPDATE trails SET
                difficulty = CASE WHEN difficulty = '' THEN ? ELSE difficulty END,
                activities = CASE WHEN activities = '[]' THEN ? ELSE activities END
            WHERE id = ?
            """,
            (difficulty or "", json.dumps(acts), trail_id),
        )
        row = conn.execute("SELECT * FROM trails WHERE id = ?", (trail_id,)).fetchone()
        return _row_to_dict(row) if row else None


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


def update_trail_from_scan(trail_id: int, record: dict[str, Any]) -> None:
    """Update an existing library row when its .gpx file was modified on disk."""
    with get_db() as conn:
        conn.execute(
            """
            UPDATE trails
            SET name = ?, filename = ?, country = ?, state = ?, sha256 = ?,
                distance_km = ?, elevation_gain_m = ?, elevation_loss_m = ?,
                route_type = ?, gpx_date = ?,
                min_lat = ?, max_lat = ?, min_lon = ?, max_lon = ?,
                center_lat = ?, center_lon = ?,
                start_lat = ?, start_lon = ?, end_lat = ?, end_lon = ?,
                point_count = ?, is_custom = CASE WHEN ? = 1 THEN 1 ELSE is_custom END,
                geojson = ?
            WHERE id = ?
            """,
            (
                record["name"], record["filename"], record["country"], record["state"],
                record["sha256"], record["distance_km"], record["elevation_gain_m"],
                record["elevation_loss_m"], record["route_type"], record.get("gpx_date") or "",
                record["min_lat"], record["max_lat"], record["min_lon"], record["max_lon"],
                record["center_lat"], record["center_lon"],
                record["start_lat"], record["start_lon"], record["end_lat"], record["end_lon"],
                record["point_count"], 1 if record.get("is_custom") else 0,
                record["geojson"], trail_id,
            ),
        )


def get_library_fingerprint() -> str:
    """Cheap exact change token for ETag/bytes-cache keys.

    One indexed query (trigger-maintained version + count/max-id belt
    and braces) instead of get_library_summary()'s aggregate scans."""
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT
                (SELECT version FROM library_meta WHERE id = 1) AS version,
                COUNT(*) AS total,
                COALESCE(MAX(id), 0) AS max_id
            FROM trails
            """
        ).fetchone()
        return f"{row['version'] or 0}:{row['total']}:{row['max_id']}"


def get_library_summary() -> dict[str, Any]:
    with get_db() as conn:
        totals = conn.execute(
            """
            SELECT
                COUNT(*) AS total_trails,
                COUNT(DISTINCT country) AS total_countries,
                COUNT(DISTINCT country || '|' || state) AS total_states,
                COALESCE(SUM(distance_km), 0) AS total_distance_km,
                COALESCE(MAX(id), 0) AS max_id,
                COALESCE(SUM(point_count), 0) AS total_points,
                COALESCE(SUM(difficulty <> ''), 0) AS with_difficulty,
                COALESCE(SUM(elevation_gain_m), 0) AS total_elev_gain,
                COALESCE(SUM(COALESCE(user_rating, 0)), 0) AS total_rating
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
        version_row = conn.execute(
            "SELECT version FROM library_meta WHERE id = 1"
        ).fetchone()
        return {
            "total_trails": totals["total_trails"],
            "total_countries": totals["total_countries"],
            "total_states": totals["total_states"],
            "total_distance_km": round(float(totals["total_distance_km"]), 2),
            "cached_discovered": cache_row["cnt"] if cache_row else 0,
            # Cheap change fingerprint so the frontend and GeoJSON response
            # cache invalidate on structural, elevation, or rating changes.
            "library_fingerprint": (
                f"{version_row['version'] if version_row else 0}:"
                f"{totals['total_trails']}:{totals['max_id']}:"
                f"{totals['total_points']}:{float(totals['total_distance_km']):.3f}:"
                f"{totals['with_difficulty']}:{float(totals['total_elev_gain']):.1f}:{totals['total_rating']}"
            ),
            "locations": [dict(r) for r in locations],
        }


DISCOVERED_CACHE_MAX_ROWS = 20000
DISCOVERED_CACHE_TTL_DAYS = 90


def prune_discovered_cache(
    max_rows: int = DISCOVERED_CACHE_MAX_ROWS,
    ttl_days: int = DISCOVERED_CACHE_TTL_DAYS,
) -> int:
    """Evict stale/overflow discovered-cache rows. Miss = rescan, never wrong data."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl_days)).isoformat()
    removed = 0
    with get_db() as conn:
        cur = conn.execute("DELETE FROM discovered_cache WHERE cached_at < ?", (cutoff,))
        removed += cur.rowcount or 0
        total = conn.execute("SELECT COUNT(*) AS cnt FROM discovered_cache").fetchone()["cnt"]
        overflow = int(total) - int(max_rows)
        if overflow > 0:
            cur = conn.execute(
                """
                DELETE FROM discovered_cache WHERE cache_key IN (
                    SELECT cache_key FROM discovered_cache ORDER BY cached_at ASC LIMIT ?
                )
                """,
                (overflow,),
            )
            removed += cur.rowcount or 0
    return removed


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
    prune_discovered_cache()
    return len(records)


_DISCOVERED_COLUMNS = (
    "cache_key, source, source_id, source_label, name, country, state, region, "
    "distance_km, route_type, difficulty, surface, activities, description, url, "
    "min_lat, max_lat, min_lon, max_lon, start_lat, start_lon, geojson, cached_at"
)


def query_discovered_in_bbox(
    south: float,
    north: float,
    west: float,
    east: float,
    limit: int = 500,
    center: tuple[float, float] | None = None,
    *,
    include_unnamed: bool = False,
) -> list[dict[str, Any]]:
    clause, params = _bbox_clause((south, north, west, east))
    if not include_unnamed:
        clause = f"({clause}) AND source <> 'osm_unnamed'"
    if center is not None:
        # Nearest start point to viewport center first: a LIMIT cap must
        # not silently keep an alphabetical slice (a centered "Z…" trail
        # losing to 600 "A…" trails).
        expr, center_params = _center_order_clause(center, "start_lat", "start_lon")
        order = f"ORDER BY {expr} ASC, name ASC, cache_key ASC"
        params = [*params, *center_params]
    else:
        order = "ORDER BY name ASC"
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT {_DISCOVERED_COLUMNS} FROM discovered_cache
            WHERE {clause}
            {order}
            LIMIT ?
            """,
            (*params, limit),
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


def count_discovered_in_bbox(
    south: float,
    north: float,
    west: float,
    east: float,
    *,
    include_unnamed: bool = False,
) -> int:
    clause, params = _bbox_clause((south, north, west, east))
    if not include_unnamed:
        clause = f"({clause}) AND source <> 'osm_unnamed'"
    with get_db() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM discovered_cache WHERE {clause}", params
        ).fetchone()
        return int(row["cnt"])


def count_unnamed_in_bbox(
    south: float,
    north: float,
    west: float,
    east: float,
) -> int:
    """Fast indexed count of cached `osm_unnamed` trails in a bbox."""
    clause, params = _bbox_clause((south, north, west, east))
    with get_db() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM discovered_cache "
            f"WHERE ({clause}) AND source = 'osm_unnamed'",
            params,
        ).fetchone()
        return int(row["cnt"])


def find_nearby_unnamed_in_bbox(
    lat: float,
    lon: float,
    radius_m: float = 85.0,
) -> dict[str, Any] | None:
    """Return the nearest cached `osm_unnamed` trail within `radius_m` of (lat, lon)."""
    import math

    pad_lat = max(0.0008, (radius_m / 111132.0) * 1.6)
    cos_lat = max(0.15, math.cos(math.radians(lat)))
    pad_lon = max(0.0008, (radius_m / (111320.0 * cos_lat)) * 1.6)
    clause, params = _bbox_clause((lat - pad_lat, lat + pad_lat, lon - pad_lon, lon + pad_lon))
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT cache_key, name, distance_km, geojson FROM discovered_cache "
            f"WHERE ({clause}) AND source = 'osm_unnamed' LIMIT 40",
            params,
        ).fetchall()
    if not rows:
        return None
    kx = 111320.0 * cos_lat
    ky = 111132.0
    px, py = lon * kx, lat * ky
    best: dict[str, Any] | None = None
    best_d = float(radius_m)
    for r in rows:
        try:
            gj = json.loads(r["geojson"])
        except Exception:
            continue
        gtype = gj.get("type")
        lines = (
            [gj.get("coordinates") or []]
            if gtype == "LineString"
            else (gj.get("coordinates") or [] if gtype == "MultiLineString" else [])
        )
        for line in lines:
            for i in range(len(line) - 1):
                a, b = line[i], line[i + 1]
                ax, ay = float(a[0]) * kx, float(a[1]) * ky
                bx, by = float(b[0]) * kx, float(b[1]) * ky
                dx, dy = bx - ax, by - ay
                len2 = dx * dx + dy * dy
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len2)) if len2 > 0 else 0.0
                d = math.hypot(ax + t * dx - px, ay + t * dy - py)
                if d <= best_d:
                    best_d = d
                    best = {
                        "cache_key": r["cache_key"],
                        "name": r["name"],
                        "distance_km": float(r["distance_km"] or 0.0),
                        "distance_m": round(d, 1),
                    }
    return best


def get_existing_source_keys_for(cache_keys: Any) -> set[str]:
    """Subset of ``cache_keys`` (``source::source_id``) already in the library.

    Scoped IN query over just the candidate source_ids instead of scanning
    every library row on each Explore pan.
    """
    wanted = {str(k) for k in cache_keys if k}
    if not wanted:
        return set()
    source_ids = sorted({k.split("::", 1)[1] for k in wanted if "::" in k})
    if not source_ids:
        return set()
    found: set[str] = set()
    with get_db() as conn:
        for i in range(0, len(source_ids), 400):
            chunk = source_ids[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT source, source_id FROM trails "
                f"WHERE source_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for r in rows:
                key = f"{r['source']}::{r['source_id']}"
                if key in wanted:
                    found.add(key)
    return found


def explore_data_fingerprint() -> str:
    """Cheap aggregate fingerprint of everything Explore bundles render.

    Changes on library insert/delete/edit (count/max-id/points/name-length),
    discovered upsert/clear (count/latest cached_at), and tile scans.
    Used to key the Explore cached-bundle response cache so repeat pans
    are near-instant yet never serve stale trails.
    """
    with get_db() as conn:
        lib = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(MAX(id),0) AS m, "
            "COALESCE(SUM(point_count),0) AS p, "
            "COALESCE(SUM(LENGTH(name)),0) AS n FROM trails"
        ).fetchone()
        disc = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(MAX(cached_at),'') AS m "
            "FROM discovered_cache"
        ).fetchone()
        tiles = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(MAX(scanned_at),'') AS m "
            "FROM scanned_tiles"
        ).fetchone()
    return (
        f"L{lib['c']}:{lib['m']}:{lib['p']}:{lib['n']}"
        f"|D{disc['c']}:{disc['m']}|T{tiles['c']}:{tiles['m']}"
    )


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


def list_cluster_points(
    bbox: tuple[float, float, float, float] | None = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    """Lightweight (lat, lon, name, kind) points, optionally bbox-gated in SQL."""
    points: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    if bbox is not None:
        south, north, west, east = bbox
        if west <= east:
            point_clause = "start_lat BETWEEN ? AND ? AND start_lon BETWEEN ? AND ?"
            point_params: list[Any] = [south, north, west, east]
        else:  # antimeridian wrap
            point_clause = "start_lat BETWEEN ? AND ? AND (start_lon >= ? OR start_lon <= ?)"
            point_params = [south, north, west, east]
    else:
        point_clause = "1 = 1"
        point_params = []
    with get_db() as conn:
        for r in conn.execute(
            f"SELECT cache_key, name, start_lat, start_lon FROM discovered_cache "
            f"WHERE start_lat IS NOT NULL AND start_lon IS NOT NULL AND {point_clause} LIMIT ?",
            (*point_params, int(limit)),
        ).fetchall():
            seen_keys.add(r["cache_key"])
            points.append(
                {
                    "lat": float(r["start_lat"]),
                    "lon": float(r["start_lon"]),
                    "name": r["name"],
                    "kind": "cached",
                }
            )
        remaining = max(0, int(limit) - len(points))
        if remaining:
            for r in conn.execute(
                f"SELECT id, source, source_id, name, start_lat, start_lon FROM trails "
                f"WHERE start_lat IS NOT NULL AND start_lon IS NOT NULL AND {point_clause} LIMIT ?",
                (*point_params, remaining),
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


def list_all_cluster_points() -> list[dict[str, Any]]:
    return list_cluster_points(bbox=None)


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
    where = (
        "WHERE h.status <> 'ok' AND LOWER(t.source) <> 'pin'"
        + ("" if include_dismissed else " AND h.dismissed = 0")
    )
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
            issues = json.loads(item.pop("issues_json") or "[]")
            if str(item.get("source") or "").strip().lower() == "connector":
                issues = [i for i in issues if i.get("code") != "zero_distance"]
                if not issues:
                    continue
            item["issues"] = issues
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
