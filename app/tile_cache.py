"""Passive basemap tile cache (permitted sources only).

Policy basis (verified 2026-12-23):
- OSM standard tiles: caching viewed tiles is REQUIRED (honour HTTP cache
  headers, minimum 7-day TTL); bulk download/prefetch/offline-area features
  are PROHIBITED. Identifying User-Agent required.
- OpenTopoMap: CC-BY-SA; passive caching fine, no mass downloads.
- AWS Terrarium elevation + BLM public lands: open/public data.
- Esri World Imagery: NO persistent caching/harvesting/offline retention --
  deliberately absent from the registry; the frontend keeps loading it
  directly from Esri. RainViewer radar likewise stays direct.

Passive only: a tile is fetched upstream solely because the map asked for
it for display. There is no prefetch, area-download, or background warming.

Storage: files under data/tile_cache/{source}/{z}/{x}/{y}.<ext> plus a
small SQLite index (metadata, expiry, last-access) so TTL/LRU/stats queries
never scan the tree. Writes are atomic (temp file + rename).
"""
from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from app.config import DATA_DIR
from app.version import APP_VERSION

USER_AGENT = f"FindTrails/{APP_VERSION} (+https://github.com/craighaymond/FindTrails)"
MAX_TILE_BYTES = 2 * 1024 * 1024
_DAY = 86400


@dataclass(frozen=True)
class TileSource:
    name: str
    template: str  # fixed upstream template; never user-supplied
    max_zoom: int
    default_ttl: int  # seconds, used when upstream sends no cache headers
    min_ttl: int = 0  # policy floor (OSM: 7 days)
    concurrency: int = 4


TILE_SOURCES: dict[str, TileSource] = {
    "osm": TileSource(
        "osm", "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        max_zoom=19, default_ttl=7 * _DAY, min_ttl=7 * _DAY, concurrency=2,
    ),
    "opentopo": TileSource(
        "opentopo", "https://tile.opentopomap.org/{z}/{x}/{y}.png",
        max_zoom=17, default_ttl=14 * _DAY,
    ),
    "terrarium": TileSource(
        "terrarium",
        "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png",
        max_zoom=15, default_ttl=90 * _DAY,
    ),
    "blm": TileSource(
        "blm",
        "https://gis.blm.gov/arcgis/rest/services/lands/"
        "BLM_Natl_SMA_Cached_with_PriUnk/MapServer/tile/{z}/{y}/{x}",
        max_zoom=13, default_ttl=30 * _DAY,
    ),
}

# Sources that must never be persistently cached (see module docstring).
NON_CACHEABLE_SOURCES = frozenset({"esri", "satellite", "rainviewer", "radar"})

_IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"GIF8", "image/gif", "gif"),
    (b"RIFF", "image/webp", "webp"),
)


def cache_dir() -> Path:
    override = os.environ.get("FINDTRAILS_TILE_CACHE_DIR")
    return Path(override) if override else DATA_DIR / "tile_cache"


def upstream_url(source: TileSource, z: int, x: int, y: int) -> str:
    # Test-only override (mock upstream in offline proof); template is still
    # fixed-format with validated ints, never request-supplied.
    template = os.environ.get(f"FINDTRAILS_TILE_UPSTREAM_{source.name.upper()}") or source.template
    return template.format(z=z, x=x, y=y)


def validate_tile_coords(source: TileSource, z: int, x: int, y: int) -> bool:
    if z < 0 or z > source.max_zoom:
        return False
    n = 1 << z
    return 0 <= x < n and 0 <= y < n


def detect_image(data: bytes) -> tuple[str, str] | None:
    for magic, ctype, ext in _IMAGE_MAGIC:
        if data.startswith(magic):
            if ext == "webp" and data[8:12] != b"WEBP":
                continue
            return ctype, ext
    return None


def compute_ttl(source: TileSource, headers: httpx.Headers, now: float) -> int:
    """Honour upstream cache headers; apply policy floor; else default."""
    cc = (headers.get("cache-control") or "").lower()
    ttl: int | None = None
    m = re.search(r"max-age=(\d+)", cc)
    if m:
        ttl = int(m.group(1))
    elif headers.get("expires"):
        try:
            ttl = int(parsedate_to_datetime(headers["expires"]).timestamp() - now)
        except Exception:
            ttl = None
    if ttl is None:
        ttl = source.default_ttl
    # Stricter upstream headers cap the default, but a policy floor (OSM
    # 7 days) wins over a shorter upstream max-age.
    return max(ttl, source.min_ttl, 0)


class TileCache:
    def __init__(self, root: Path | None = None):
        self.root = root or cache_dir()
        self._lock = threading.Lock()
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._evict_task: asyncio.Task | None = None

    # -- index ------------------------------------------------------------
    def _db(self) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.root / "index.db", timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS tiles(
                 source TEXT, z INT, x INT, y INT, ext TEXT, size INT,
                 content_type TEXT, etag TEXT, last_modified TEXT,
                 fetched_at REAL, expires_at REAL, last_access REAL,
                 PRIMARY KEY(source, z, x, y))"""
        )
        return conn

    def _path(self, source: str, z: int, x: int, y: int, ext: str) -> Path:
        return self.root / source / str(z) / str(x) / f"{y}.{ext}"

    def _lookup(self, source: str, z: int, x: int, y: int) -> dict | None:
        with self._lock, self._db() as conn:
            row = conn.execute(
                "SELECT ext,size,content_type,etag,last_modified,expires_at "
                "FROM tiles WHERE source=? AND z=? AND x=? AND y=?",
                (source, z, x, y),
            ).fetchone()
        if not row:
            return None
        ext, size, ctype, etag, lm, expires = row
        path = self._path(source, z, x, y, ext)
        if not path.exists():
            return None
        return {"path": path, "size": size, "content_type": ctype,
                "etag": etag, "last_modified": lm, "expires_at": expires}

    def _touch(self, source: str, z: int, x: int, y: int) -> None:
        with self._lock, self._db() as conn:
            conn.execute(
                "UPDATE tiles SET last_access=? WHERE source=? AND z=? AND x=? AND y=?",
                (time.time(), source, z, x, y),
            )

    def _store(self, source: TileSource, z: int, x: int, y: int, data: bytes,
               ctype: str, ext: str, headers: httpx.Headers, now: float) -> Path:
        path = self._path(source.name, z, x, y, ext)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{ext}.tmp{os.getpid()}-{threading.get_ident()}")
        tmp.write_bytes(data)
        os.replace(tmp, path)  # atomic
        expires = now + compute_ttl(source, headers, now)
        with self._lock, self._db() as conn:
            old = conn.execute(
                "SELECT ext FROM tiles WHERE source=? AND z=? AND x=? AND y=?",
                (source.name, z, x, y)).fetchone()
            conn.execute(
                "INSERT OR REPLACE INTO tiles VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (source.name, z, x, y, ext, len(data), ctype,
                 headers.get("etag"), headers.get("last-modified"),
                 now, expires, now),
            )
        if old and old[0] != ext:
            self._path(source.name, z, x, y, old[0]).unlink(missing_ok=True)
        return path

    def _refresh_expiry(self, source: TileSource, z: int, x: int, y: int,
                        headers: httpx.Headers, now: float) -> None:
        with self._lock, self._db() as conn:
            conn.execute(
                "UPDATE tiles SET expires_at=?, last_access=?, "
                "etag=COALESCE(?,etag), last_modified=COALESCE(?,last_modified) "
                "WHERE source=? AND z=? AND x=? AND y=?",
                (now + compute_ttl(source, headers, now), now,
                 headers.get("etag"), headers.get("last-modified"),
                 source.name, z, x, y),
            )

    def _drop(self, source: str, z: int, x: int, y: int) -> None:
        entry = self._lookup(source, z, x, y)
        if entry:
            entry["path"].unlink(missing_ok=True)
        with self._lock, self._db() as conn:
            conn.execute("DELETE FROM tiles WHERE source=? AND z=? AND x=? AND y=?",
                         (source, z, x, y))

    # -- stats / clear / evict ---------------------------------------------
    def stats(self) -> dict:
        if not (self.root / "index.db").exists():
            return {"tiles": 0, "bytes": 0}
        with self._lock, self._db() as conn:
            count, total = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(size),0) FROM tiles").fetchone()
        return {"tiles": int(count), "bytes": int(total)}

    def clear(self) -> dict:
        before = self.stats()
        if self.root.exists():
            for src in TILE_SOURCES:
                d = self.root / src
                if d.exists():
                    for p in sorted(d.rglob("*"), reverse=True):
                        p.unlink() if p.is_file() else p.rmdir()
                    d.rmdir()
            with self._lock, self._db() as conn:
                conn.execute("DELETE FROM tiles")
        return before

    def evict_to_cap(self, cap_bytes: int) -> int:
        """LRU eviction by last_access until under cap. Returns bytes freed."""
        freed = 0
        with self._lock, self._db() as conn:
            total = conn.execute("SELECT COALESCE(SUM(size),0) FROM tiles").fetchone()[0]
            if total <= cap_bytes:
                return 0
            rows = conn.execute(
                "SELECT source,z,x,y,ext,size FROM tiles ORDER BY last_access ASC"
            ).fetchall()
            for source, z, x, y, ext, size in rows:
                if total <= cap_bytes:
                    break
                self._path(source, z, x, y, ext).unlink(missing_ok=True)
                conn.execute("DELETE FROM tiles WHERE source=? AND z=? AND x=? AND y=?",
                             (source, z, x, y))
                total -= size
                freed += size
        return freed

    def _schedule_eviction(self, cap_bytes: int) -> None:
        # Batched/background: never stall tile serving on eviction.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._evict_task and not self._evict_task.done():
            return
        self._evict_task = loop.create_task(
            asyncio.to_thread(self.evict_to_cap, cap_bytes))

    # -- fetch --------------------------------------------------------------
    def _semaphore(self, source: TileSource) -> asyncio.Semaphore:
        sem = self._semaphores.get(source.name)
        if sem is None:
            sem = self._semaphores[source.name] = asyncio.Semaphore(source.concurrency)
        return sem

    async def get_tile(self, source_name: str, z: int, x: int, y: int, *,
                       enabled: bool, cap_bytes: int,
                       transport: httpx.AsyncBaseTransport | None = None,
                       ) -> tuple[int, bytes, str, str]:
        """Return (status, body, content_type, cache_state).

        cache_state: hit | miss | stale | revalidated | passthrough | error
        """
        source = TILE_SOURCES[source_name]
        now = time.time()
        entry = self._lookup(source_name, z, x, y) if enabled else None
        if entry and entry["expires_at"] > now:
            self._touch(source_name, z, x, y)
            return 200, entry["path"].read_bytes(), entry["content_type"], "hit"

        headers = {"User-Agent": USER_AGENT, "Accept": "image/png,image/*"}
        if entry:  # expired: conditional revalidation, never no-cache
            if entry["etag"]:
                headers["If-None-Match"] = entry["etag"]
            if entry["last_modified"]:
                headers["If-Modified-Since"] = entry["last_modified"]

        try:
            async with self._semaphore(source):
                async with httpx.AsyncClient(
                        transport=transport, timeout=15.0, trust_env=False,
                        follow_redirects=True) as client:
                    resp = await client.get(upstream_url(source, z, x, y),
                                            headers=headers)
        except Exception:
            if entry:  # offline grace: stale beats blank
                self._touch(source_name, z, x, y)
                return 200, entry["path"].read_bytes(), entry["content_type"], "stale"
            return 502, b"", "text/plain", "error"

        if resp.status_code == 304 and entry:
            self._refresh_expiry(source, z, x, y, resp.headers, now)
            return 200, entry["path"].read_bytes(), entry["content_type"], "revalidated"
        if resp.status_code == 404:
            if entry:
                self._drop(source_name, z, x, y)  # respect upstream deletion
            return 404, b"", "text/plain", "error"
        if resp.status_code != 200:
            if entry:
                self._touch(source_name, z, x, y)
                return 200, entry["path"].read_bytes(), entry["content_type"], "stale"
            return 502, b"", "text/plain", "error"

        data = resp.content
        ctype_header = (resp.headers.get("content-type") or "").split(";")[0].strip()
        detected = detect_image(data)
        if len(data) > MAX_TILE_BYTES or detected is None \
                or not ctype_header.startswith("image/"):
            # Never cache error bodies/HTML/oversized payloads. Serve a
            # valid image through uncached; reject non-images outright.
            if detected is not None and len(data) <= MAX_TILE_BYTES * 4:
                return 200, data, detected[0], "passthrough"
            if entry:
                return 200, entry["path"].read_bytes(), entry["content_type"], "stale"
            return 502, b"", "text/plain", "error"

        ctype, ext = detected
        if not enabled:
            return 200, data, ctype, "passthrough"
        self._store(source, z, x, y, data, ctype, ext, resp.headers, now)
        self._schedule_eviction(cap_bytes)
        return 200, data, ctype, "miss"


tile_cache = TileCache()
