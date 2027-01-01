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

Stale-while-revalidate: an expired tile is served immediately while one
background conditional revalidation runs -- but only when the stored
upstream Cache-Control permits it (absent, or stale-while-revalidate);
must-revalidate/no-cache/no-store entries revalidate synchronously, and
legacy entries with unknown directives do too. Open-data sources
(OpenTopoMap/Terrarium/BLM) use long default TTLs; upstream headers
still cap them. Cache writes are write-behind: a miss returns as soon
as upstream bytes arrive, with a pending overlay serving re-requests
until the disk store lands.

Storage: files under data/tile_cache/{source}/{z}/{x}/{y}.<ext> plus a
small SQLite index (metadata, expiry, last-access) so TTL/LRU/stats queries
never scan the tree. Writes are atomic (temp file + rename). One
persistent index connection (lock-serialized); LRU eviction selects in
SQL via an index on last_access; upstream 404s are negative-cached for
a short TTL (ext='' rows, never counted as tiles).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import contextmanager
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterator

import httpx

from app.config import DATA_DIR
from app.tile_placeholder import ancestor_crop
from app.version import APP_VERSION

USER_AGENT = f"FindTrails/{APP_VERSION} (+https://github.com/craighaymond/FindTrails)"
MAX_TILE_BYTES = 2 * 1024 * 1024
_DAY = 86400
# LRU last-access writes are throttled: a hit only rewrites last_access if
# it is at least this old, so serving tiles is not a SQLite write per tile.
TOUCH_THROTTLE_SECONDS = 3600
# With a cached ancestor available, wait this long for the real tile
# before serving a cropped parent/grandparent placeholder instead.
PLACEHOLDER_WAIT_SECONDS = 0.25
# Negative caching (issue #13 item 3): an upstream 404 is remembered
# briefly so map edges/ocean zooms do not re-fetch on every view. Short
# TTL (a tile can appear upstream), capped by upstream max-age, never
# stored when upstream says no-store/no-cache.
NEGATIVE_TTL_SECONDS = 3600


@dataclass(frozen=True)
class TileSource:
    name: str
    template: str  # fixed upstream template; never user-supplied
    max_zoom: int
    default_ttl: int  # seconds, used when upstream sends no cache headers
    min_ttl: int = 0  # policy floor (OSM: 7 days)
    concurrency: int = 12  # parallel upstream fetches (OSM policy: 2)


TILE_SOURCES: dict[str, TileSource] = {
    "osm": TileSource(
        "osm", "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        max_zoom=19, default_ttl=7 * _DAY, min_ttl=7 * _DAY, concurrency=2,
    ),
    "opentopo": TileSource(
        "opentopo", "https://tile.opentopomap.org/{z}/{x}/{y}.png",
        max_zoom=17, default_ttl=90 * _DAY,
    ),
    "terrarium": TileSource(
        "terrarium",
        "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png",
        max_zoom=15, default_ttl=180 * _DAY,
    ),
    "blm": TileSource(
        "blm",
        "https://gis.blm.gov/arcgis/rest/services/lands/"
        "BLM_Natl_SMA_Cached_with_PriUnk/MapServer/tile/{z}/{y}/{x}",
        max_zoom=13, default_ttl=180 * _DAY,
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


def swr_allowed(cache_control: str | None) -> bool:
    """May an expired entry be served while revalidating in background?

    Only when we know the upstream directives and they do not forbid
    it: must-revalidate/no-cache/no-store require synchronous
    revalidation (honouring headers is OSM policy), and legacy entries
    stored before directives were recorded (None) are treated the
    same until refreshed once."""
    if cache_control is None:
        return False
    cc = cache_control.lower()
    return not any(d in cc for d in ("must-revalidate", "no-cache", "no-store"))


def browser_cache_headers(
    source_name: str, z: int, x: int, y: int,
    *, expires_at: float, size: int, upstream_etag: str | None, now: float,
) -> tuple[int, str]:
    """(max-age, ETag) for the browser, mirroring the server entry.

    The browser may keep the tile until the server entry itself
    expires (source TTLs run 7-90 days; the old flat 1-day header
    forced a revalidation round-trip per tile per day). The ETag is
    the upstream one when known, else synthesized from coordinates +
    expiry + size so a refreshed tile never matches a stale copy."""
    max_age = max(0, int(expires_at - now))
    if upstream_etag:
        etag = upstream_etag if upstream_etag.startswith(('"', "W/")) else f'"{upstream_etag}"'
    else:
        etag = f'"ft-{source_name}-{z}-{x}-{y}-{int(expires_at)}-{size}"'
    return max_age, etag


class TileCache:
    def __init__(self, root: Path | None = None):
        self.root = root or cache_dir()
        self._lock = threading.Lock()
        self._semaphores: dict[str, tuple[asyncio.AbstractEventLoop,
                                          asyncio.Semaphore]] = {}
        self._evict_task: asyncio.Task | None = None
        # Shared pooled upstream client: one keep-alive connection pool for
        # all tile fetches instead of a DNS+TCP+TLS handshake per tile.
        # Keyed by transport (None = real network; tests inject a mock) and
        # recreated when the event loop changes (tests use asyncio.run).
        self._clients: dict[int, tuple[asyncio.AbstractEventLoop,
                                       httpx.AsyncClient]] = {}
        # key -> [task, waiter count]; see get_tile cancellation note.
        self._inflight: dict[tuple, list] = {}
        # In-memory last-access overlay: hits update this (no SQLite write);
        # DB writes are throttled, eviction consults both so LRU stays exact.
        self._recent: dict[tuple, float] = {}
        # Single persistent index connection (issue #13 item 1): every
        # _db() use is already serialized by self._lock, so one
        # check_same_thread=False connection removes connect+mkdir+
        # pragma overhead from the tile hot path.
        self._conn: sqlite3.Connection | None = None
        # Write-behind store: key -> pending entry served until disk lands.
        self._pending: dict[tuple, dict] = {}
        self._background: set[asyncio.Task] = set()
        self._write_threads: set[threading.Thread] = set()
        self._revalidating: set[tuple] = set()
        self._fetching: dict[tuple, asyncio.Task] = {}

    # -- index ------------------------------------------------------------
    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """Persistent index connection; caller must hold self._lock.

        Commit on success, rollback on exception; the connection stays
        open for the next operation (issue #13 item 1)."""
        if self._conn is None:
            self.root.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.root / "index.db", timeout=5.0,
                                   check_same_thread=False)
            # Pragma parity with the main DB (issue #13 item 4).
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA cache_size=-16000")
            conn.execute("PRAGMA mmap_size=67108864")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS tiles(
                     source TEXT, z INT, x INT, y INT, ext TEXT, size INT,
                     content_type TEXT, etag TEXT, last_modified TEXT,
                     fetched_at REAL, expires_at REAL, last_access REAL,
                     cache_control TEXT,
                     PRIMARY KEY(source, z, x, y))"""
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tiles)")}
            if "cache_control" not in cols:
                conn.execute(
                    "ALTER TABLE tiles ADD COLUMN cache_control TEXT")
            # SQL LRU eviction (issue #13 item 2): ORDER BY last_access
            # LIMIT instead of loading/sorting every row in Python.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tiles_last_access "
                "ON tiles(last_access)")
            conn.commit()
            self._conn = conn
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def _path(self, source: str, z: int, x: int, y: int, ext: str) -> Path:
        return self.root / source / str(z) / str(x) / f"{y}.{ext}"

    def _lookup(self, source: str, z: int, x: int, y: int) -> dict | None:
        with self._lock, self._db() as conn:
            row = conn.execute(
                "SELECT ext,size,content_type,etag,last_modified,expires_at,last_access,cache_control "
                "FROM tiles WHERE source=? AND z=? AND x=? AND y=?",
                (source, z, x, y),
            ).fetchone()
        if not row:
            return None
        ext, size, ctype, etag, lm, expires, last_access, cc = row
        if not ext:
            # Negative entry (upstream 404, no file stored).
            return {"path": None, "negative": True, "size": 0,
                    "content_type": ctype, "etag": None,
                    "last_modified": None, "expires_at": expires,
                    "cache_control": cc, "last_access": last_access or 0}
        path = self._path(source, z, x, y, ext)
        if not path.exists():
            return None
        return {"path": path, "size": size, "content_type": ctype,
                "etag": etag, "last_modified": lm, "expires_at": expires,
                "cache_control": cc,
                "last_access": max(
                    last_access or 0,
                    self._recent.get((source, z, x, y), 0))}

    def _touch(self, source: str, z: int, x: int, y: int,
               last_access: float | None = None) -> None:
        now = time.time()
        with self._lock:
            self._recent[(source, z, x, y)] = now
            if len(self._recent) > 20000:
                # Bound overlay size by keeping the most recent half
                keep = sorted(self._recent.items(), key=lambda kv: kv[1], reverse=True)[:10000]
                self._recent = dict(keep)
            if last_access is not None and now - last_access < TOUCH_THROTTLE_SECONDS:
                return  # recent enough in DB; in-memory overlay has it
            with self._db() as conn:
                conn.execute(
                    "UPDATE tiles SET last_access=? WHERE source=? AND z=? AND x=? AND y=?",
                    (now, source, z, x, y),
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
                "INSERT OR REPLACE INTO tiles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source.name, z, x, y, ext, len(data), ctype,
                 headers.get("etag"), headers.get("last-modified"),
                 now, expires, now, headers.get("cache-control") or ""),
            )
        if old and old[0] and old[0] != ext:
            self._path(source.name, z, x, y, old[0]).unlink(missing_ok=True)
        return path

    def _store_negative(self, source: TileSource, z: int, x: int, y: int,
                        headers: httpx.Headers, now: float) -> bool:
        """Remember an upstream 404 briefly (issue #13 item 3).

        Replaces any positive entry (upstream deletion respected).
        Honours no-store/no-cache; upstream max-age caps the TTL."""
        cc = (headers.get("cache-control") or "").lower()
        if "no-store" in cc or "no-cache" in cc:
            self._drop(source.name, z, x, y)
            return False
        ttl = NEGATIVE_TTL_SECONDS
        m = re.search(r"max-age=(\d+)", cc)
        if m:
            ttl = min(ttl, int(m.group(1)))
        with self._lock, self._db() as conn:
            old = conn.execute(
                "SELECT ext FROM tiles WHERE source=? AND z=? AND x=? AND y=?",
                (source.name, z, x, y)).fetchone()
            conn.execute(
                "INSERT OR REPLACE INTO tiles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source.name, z, x, y, "", 0, "text/plain", None, None,
                 now, now + ttl, now, headers.get("cache-control") or ""),
            )
        if old and old[0]:
            self._path(source.name, z, x, y, old[0]).unlink(missing_ok=True)
        return True

    def _refresh_expiry(self, source: TileSource, z: int, x: int, y: int,
                        headers: httpx.Headers, now: float) -> None:
        with self._lock, self._db() as conn:
            conn.execute(
                "UPDATE tiles SET expires_at=?, last_access=?, "
                "etag=COALESCE(?,etag), last_modified=COALESCE(?,last_modified), "
                "cache_control=COALESCE(?,cache_control) "
                "WHERE source=? AND z=? AND x=? AND y=?",
                (now + compute_ttl(source, headers, now), now,
                 headers.get("etag"), headers.get("last-modified"),
                 headers.get("cache-control"),
                 source.name, z, x, y),
            )

    def _drop(self, source: str, z: int, x: int, y: int) -> None:
        entry = self._lookup(source, z, x, y)
        if entry and entry["path"] is not None:
            entry["path"].unlink(missing_ok=True)
        with self._lock, self._db() as conn:
            conn.execute("DELETE FROM tiles WHERE source=? AND z=? AND x=? AND y=?",
                         (source, z, x, y))

    # -- stats / clear / evict ---------------------------------------------
    def stats(self) -> dict:
        # Aggregate in SQL; pending write-behind entries are checked
        # with point queries instead of loading every stored key into
        # a Python set (issue #13 item 2). Negative entries (ext='')
        # are not tiles and never counted.
        count = total = 0
        pending: list[dict] = []
        if (self.root / "index.db").exists() or self._conn is not None:
            with self._lock, self._db() as conn:
                count, total = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(size),0) FROM tiles "
                    "WHERE ext<>''").fetchone()
                for key, e in self._pending.items():
                    stored = conn.execute(
                        "SELECT 1 FROM tiles WHERE source=? AND z=? "
                        "AND x=? AND y=? AND ext<>''", key).fetchone()
                    if not stored:
                        pending.append(e)
        return {"tiles": int(count) + len(pending),
                "bytes": int(total) + sum(e["size"] for e in pending)}

    def clear(self) -> dict:
        with self._lock:
            if not (self.root / "index.db").exists():
                before = {"tiles": 0, "bytes": 0}
            else:
                with self._db() as conn:
                    count, total = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(size),0) FROM tiles "
                        "WHERE ext<>''"
                    ).fetchone()
                before = {"tiles": int(count), "bytes": int(total)}
            self._recent.clear()
            self._pending.clear()
            if self.root.exists():
                for src in TILE_SOURCES:
                    d = self.root / src
                    if d.exists():
                        for p in sorted(d.rglob("*"), reverse=True):
                            try:
                                p.unlink() if p.is_file() else p.rmdir()
                            except OSError:
                                pass
                        try:
                            d.rmdir()
                        except OSError:
                            pass
                if (self.root / "index.db").exists():
                    with self._db() as conn:
                        conn.execute("DELETE FROM tiles")
        return before

    async def aclose(self) -> None:
        """Close pooled upstream HTTP clients + index conn on shutdown."""
        await self.flush_background()
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
        clients = list(self._clients.values())
        self._clients.clear()
        for _loop, client in clients:
            try:
                if not client.is_closed:
                    await client.aclose()
            except Exception:
                pass

    def evict_to_cap(self, cap_bytes: int) -> int:
        """LRU eviction by last_access until under cap. Returns bytes freed.

        Selection happens in SQL via idx_tiles_last_access in batches
        (issue #13 item 2) instead of loading/sorting every row in
        Python. The in-memory recent-touch overlay is flushed first
        so SQL ordering stays exactly LRU."""
        freed = 0
        with self._lock, self._db() as conn:
            if self._recent:
                conn.executemany(
                    "UPDATE tiles SET last_access=? WHERE source=? AND z=? "
                    "AND x=? AND y=? AND last_access<?",
                    [(ts, s, z, x, y, ts)
                     for (s, z, x, y), ts in self._recent.items()])
                self._recent.clear()
            conn.execute(
                "DELETE FROM tiles WHERE ext='' AND expires_at<?",
                (time.time(),))
            total = conn.execute(
                "SELECT COALESCE(SUM(size),0) FROM tiles WHERE ext<>''"
            ).fetchone()[0]
            while total > cap_bytes:
                rows = conn.execute(
                    "SELECT source,z,x,y,ext,size FROM tiles WHERE ext<>'' "
                    "ORDER BY last_access ASC, source, z, x, y LIMIT 256"
                ).fetchall()
                if not rows:
                    break
                batch = []
                for source, z, x, y, ext, size in rows:
                    if total <= cap_bytes:
                        break
                    self._path(source, z, x, y, ext).unlink(missing_ok=True)
                    batch.append((source, z, x, y))
                    total -= size
                    freed += size
                conn.executemany(
                    "DELETE FROM tiles WHERE source=? AND z=? AND x=? AND y=?",
                    batch)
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
        loop = asyncio.get_running_loop()
        cached = self._semaphores.get(source.name)
        if cached is None or cached[0] is not loop:
            sem = asyncio.Semaphore(source.concurrency)
            self._semaphores[source.name] = (loop, sem)
            return sem
        return cached[1]

    def _client(self, transport: httpx.AsyncBaseTransport | None
                ) -> httpx.AsyncClient:
        """Shared pooled client (keep-alive), recreated per event loop."""
        loop = asyncio.get_running_loop()
        key = id(transport)
        cached = self._clients.get(key)
        if cached is not None and cached[0] is loop and not cached[1].is_closed:
            return cached[1]
        client = httpx.AsyncClient(
            transport=transport, timeout=15.0, trust_env=False,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=32,
                                max_keepalive_connections=32,
                                keepalive_expiry=60.0))
        self._clients[key] = (loop, client)
        return client

    def _spawn_background(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def flush_background(self) -> None:
        """Await write-behind stores and SWR revalidations (tests/shutdown)."""
        while self._background or self._write_threads:
            if self._background:
                await asyncio.gather(*list(self._background),
                                     return_exceptions=True)
            with self._lock:
                threads = list(self._write_threads)
            if threads:
                await asyncio.to_thread(
                    lambda: [t.join() for t in threads])

    async def get_tile(self, source_name: str, z: int, x: int, y: int, *,
                       enabled: bool, cap_bytes: int,
                       transport: httpx.AsyncBaseTransport | None = None,
                       ) -> tuple[int, bytes, str, str, int, str]:
        """Return (status, body, content_type, cache_state, max_age, etag).

        cache_state: hit | miss | stale | revalidated | passthrough | error
        Concurrent requests for the same tile share one upstream fetch.
        """
        key = (source_name, z, x, y, enabled)
        entry = self._inflight.get(key)
        if entry is None or entry[0].done() or entry[0].cancelling():
            task = asyncio.ensure_future(self._get_tile(
                source_name, z, x, y, enabled=enabled,
                cap_bytes=cap_bytes, transport=transport))
            entry = [task, 0]
            self._inflight[key] = entry
            task.add_done_callback(
                lambda _t, k=key, e=entry:
                self._inflight.pop(k, None)
                if self._inflight.get(k) is e else None)
        entry[1] += 1
        try:
            return await asyncio.shield(entry[0])
        except asyncio.CancelledError:
            # The map cancelled this tile (panned/zoomed away) and the
            # browser dropped the localhost request. If nobody else is
            # waiting, cancel the fetch too: otherwise obsolete tiles
            # stay queued behind the per-source semaphore (OSM: 2) and
            # the tiles now on screen wait behind tiles nobody wants,
            # which is exactly the black-tile lag while panning. A
            # shared fetch with other waiters is left running.
            if entry[1] <= 1:
                entry[0].cancel()
            raise
        finally:
            entry[1] -= 1

    def _placeholder(self, source_name: str, z: int, x: int, y: int):
        """Cropped/scaled cached parent/grandparent tile, or None.

        Cached ancestors only (fresh or expired -- it is a temporary
        placeholder, replaced by the real tile); never fetches."""
        for levels_up in (1, 2):
            az = z - levels_up
            if az < 0:
                continue
            entry = self._lookup(source_name, az, x >> levels_up,
                                 y >> levels_up)
            if not entry or entry["path"] is None:
                continue
            try:
                data = entry["path"].read_bytes()
            except OSError:
                continue
            cropped = ancestor_crop(data, levels_up, x, y)
            if cropped is not None:
                return cropped
        return None

    async def _get_tile(self, source_name: str, z: int, x: int, y: int, *,
                        enabled: bool, cap_bytes: int,
                        transport: httpx.AsyncBaseTransport | None = None,
                        ) -> tuple[int, bytes, str, str, int, str]:
        source = TILE_SOURCES[source_name]
        now = time.time()
        key = (source_name, z, x, y)
        if enabled:
            with self._lock:
                pending = self._pending.get(key)
            if pending and pending["expires_at"] > now:
                # Write-behind store not on disk yet: still a hit, and
                # no duplicate upstream fetch.
                max_age, etag = browser_cache_headers(
                    source_name, z, x, y, expires_at=pending["expires_at"],
                    size=pending["size"], upstream_etag=pending["etag"],
                    now=now)
                return (200, pending["data"], pending["content_type"],
                        "hit", max_age, etag)
        # All cache disk/SQLite work runs off the event loop.
        entry = await asyncio.to_thread(
            self._lookup, source_name, z, x, y) if enabled else None
        if entry and entry.get("negative"):
            if entry["expires_at"] > now:
                # Remembered upstream 404: answer without re-fetching.
                return 404, b"", "text/plain", "negative", 0, ""
            entry = None  # expired negative: fetch again below
        if entry and entry["expires_at"] > now:
            await asyncio.to_thread(
                self._touch, source_name, z, x, y, entry["last_access"])
            data = await asyncio.to_thread(entry["path"].read_bytes)
            max_age, etag = browser_cache_headers(
                source_name, z, x, y, expires_at=entry["expires_at"],
                size=entry["size"], upstream_etag=entry["etag"], now=now)
            return 200, data, entry["content_type"], "hit", max_age, etag
        if entry and swr_allowed(entry.get("cache_control")):
            # Expired but upstream permits stale serving: answer now,
            # revalidate once in the background (conditional request;
            # 404 still drops the entry, errors keep it). Short browser
            # max-age so the next view picks up the refreshed tile.
            if key not in self._revalidating:
                self._revalidating.add(key)
                async def _revalidate():
                    try:
                        await self._fetch(source, z, x, y, entry=entry,
                                          enabled=enabled,
                                          cap_bytes=cap_bytes,
                                          transport=transport)
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "tile SWR revalidation failed for %s", key)
                    finally:
                        self._revalidating.discard(key)
                self._spawn_background(_revalidate())
            await asyncio.to_thread(
                self._touch, source_name, z, x, y, entry["last_access"])
            data = await asyncio.to_thread(entry["path"].read_bytes)
            _ma, etag = browser_cache_headers(
                source_name, z, x, y, expires_at=entry["expires_at"],
                size=entry["size"], upstream_etag=entry["etag"], now=now)
            return 200, data, entry["content_type"], "stale", 60, etag
        if not enabled or entry is not None or z < 1:
            return await self._fetch(source, z, x, y, entry=entry,
                                     enabled=enabled, cap_bytes=cap_bytes,
                                     transport=transport)
        # Miss with no stale copy: if a cached ancestor can cover this
        # tile, give upstream a short grace period, then serve the
        # precisely cropped placeholder while the fetch continues in
        # the background (next view is a real hit). Placeholder gets
        # max-age 0 so the browser never pins it as the real tile.
        fetch_task = self._fetching.get(key)
        if fetch_task is None or fetch_task.done():
            fetch_task = asyncio.ensure_future(self._fetch(
                source, z, x, y, entry=None, enabled=enabled,
                cap_bytes=cap_bytes, transport=transport))
            self._fetching[key] = fetch_task
            fetch_task.add_done_callback(
                lambda _t, k=key: self._fetching.pop(k, None))
        placeholder = await asyncio.to_thread(
            self._placeholder, source_name, z, x, y)
        if placeholder is None:
            try:
                return await asyncio.shield(fetch_task)
            except asyncio.CancelledError:
                fetch_task.cancel()
                raise
        try:
            return await asyncio.wait_for(
                asyncio.shield(fetch_task), PLACEHOLDER_WAIT_SECONDS)
        except asyncio.TimeoutError:
            self._background.add(fetch_task)
            fetch_task.add_done_callback(self._background.discard)
            etag = '"' + hashlib.sha1(placeholder).hexdigest()[:20] + '"'
            return 200, placeholder, "image/png", "placeholder", 0, etag
        except asyncio.CancelledError:
            fetch_task.cancel()
            raise

    async def _fetch(self, source: TileSource, z: int, x: int, y: int, *,
                     entry: dict | None, enabled: bool, cap_bytes: int,
                     transport: httpx.AsyncBaseTransport | None = None,
                     ) -> tuple[int, bytes, str, str, int, str]:
        source_name = source.name
        now = time.time()
        headers = {"User-Agent": USER_AGENT, "Accept": "image/png,image/*"}
        if entry:  # expired: conditional revalidation, never no-cache
            if entry["etag"]:
                headers["If-None-Match"] = entry["etag"]
            if entry["last_modified"]:
                headers["If-Modified-Since"] = entry["last_modified"]

        async def stale() -> tuple[int, bytes, str, str, int, str]:
            await asyncio.to_thread(
                self._touch, source_name, z, x, y, entry["last_access"])
            data = await asyncio.to_thread(entry["path"].read_bytes)
            # Offline grace only: short browser max-age so the map
            # retries upstream soon instead of pinning a stale tile.
            _ma, etag = browser_cache_headers(
                source_name, z, x, y, expires_at=entry["expires_at"],
                size=entry["size"], upstream_etag=entry["etag"], now=now)
            return 200, data, entry["content_type"], "stale", 300, etag

        try:
            async with self._semaphore(source):
                resp = await self._client(transport).get(
                    upstream_url(source, z, x, y), headers=headers)
        except Exception:
            if entry:  # offline grace: stale beats blank
                return await stale()
            return 502, b"", "text/plain", "error", 0, ""

        if resp.status_code == 304 and entry:
            await asyncio.to_thread(
                self._refresh_expiry, source, z, x, y, resp.headers, now)
            data = await asyncio.to_thread(entry["path"].read_bytes)
            ttl = compute_ttl(source, resp.headers, now)
            max_age, etag = browser_cache_headers(
                source_name, z, x, y, expires_at=now + ttl,
                size=entry["size"],
                upstream_etag=resp.headers.get("etag") or entry["etag"], now=now)
            return 200, data, entry["content_type"], "revalidated", max_age, etag
        if resp.status_code == 404:
            if enabled:
                # Respect upstream deletion and remember the 404
                # briefly (negative caching, issue #13 item 3).
                await asyncio.to_thread(
                    self._store_negative, source, z, x, y, resp.headers, now)
            elif entry:
                await asyncio.to_thread(self._drop, source_name, z, x, y)
            return 404, b"", "text/plain", "error", 0, ""
        if resp.status_code != 200:
            if entry:
                return await stale()
            return 502, b"", "text/plain", "error", 0, ""

        data = resp.content
        ctype_header = (resp.headers.get("content-type") or "").split(";")[0].strip()
        detected = detect_image(data)
        if len(data) > MAX_TILE_BYTES or detected is None \
                or not ctype_header.startswith("image/"):
            # Never cache error bodies/HTML/oversized payloads. Serve a
            # valid image through uncached; reject non-images outright.
            if detected is not None and len(data) <= MAX_TILE_BYTES * 4:
                etag = '"' + hashlib.sha1(data).hexdigest()[:20] + '"'
                return 200, data, detected[0], "passthrough", 86400, etag
            if entry:
                return await stale()
            return 502, b"", "text/plain", "error", 0, ""

        ctype, ext = detected
        if not enabled:
            etag = '"' + hashlib.sha1(data).hexdigest()[:20] + '"'
            return 200, data, ctype, "passthrough", 86400, etag
        ttl = compute_ttl(source, resp.headers, now)
        # Write-behind: return the tile now; disk store + eviction run
        # in the background. The pending overlay serves re-requests
        # (and stats) until the store lands, so no duplicate fetch.
        key = (source_name, z, x, y)
        with self._lock:
            self._pending[key] = {
                "data": data, "content_type": ctype, "size": len(data),
                "etag": resp.headers.get("etag"), "expires_at": now + ttl}
        # A thread, not an asyncio task: the store must land even if
        # the requesting loop/task goes away right after responding.
        def _write_behind():
            try:
                self._store(source, z, x, y, data, ctype, ext,
                            resp.headers, now)
                self._schedule_eviction(cap_bytes)
            except Exception:
                logging.getLogger(__name__).exception(
                    "tile cache write-behind store failed for %s", key)
            finally:
                with self._lock:
                    self._pending.pop(key, None)
                    self._write_threads.discard(threading.current_thread())
        thread = threading.Thread(target=_write_behind, daemon=True,
                                  name=f"tile-store-{source_name}")
        with self._lock:
            self._write_threads.add(thread)
            # Start under the lock: flush_background snapshots the set
            # under the same lock, so it can never join an unstarted
            # thread ("cannot join thread before it is started").
            thread.start()
        max_age, etag = browser_cache_headers(
            source_name, z, x, y, expires_at=now + ttl, size=len(data),
            upstream_etag=resp.headers.get("etag"), now=now)
        return 200, data, ctype, "miss", max_age, etag


tile_cache = TileCache()
