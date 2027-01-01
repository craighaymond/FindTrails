"""Issue #13 items 1-4: persistent connections, SQL eviction/stats,
negative caching, tile DB pragma parity.

Tests decided before implementing (Craig, 2027-01-01):
1. Tile index + main DB reuse one connection (tile: single, lock-guarded;
   main: thread-local keyed by DB_PATH) -- connect count pinned, concurrent
   tile ops exact, main-DB path switch isolated, nested savepoint rollback,
   exception rollback leaves connection reusable.
2. Eviction selects in SQL via INDEX(last_access) (query plan pinned),
   still honours the in-memory recent-touch overlay exactly; stats counts
   pending write-behind entries without double-counting stored ones and
   never counts negative entries.
3. 404s negative-cached short-TTL: second view no upstream, expiry
   re-fetches, 200 replaces, no-store never stored, upstream max-age caps
   TTL, disabled cache stores nothing, positive-expired 404 -> negative.
4. Tile DB pragmas match main DB (synchronous/cache/temp/mmap).
Perf budgets at 20k-tile scale for lookup/stats/evict (hot-path rule).
"""
from __future__ import annotations

import asyncio
import sqlite3
import statistics
import threading
import time

import httpx
import pytest

import app.database as database
import app.tile_cache as tile_cache_mod
from app.tile_cache import TileCache

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def run(coro):
    return asyncio.run(coro)


def transport(handler):
    calls = []

    def _h(request):
        calls.append(request)
        return handler(request, len(calls))

    return httpx.MockTransport(_h), calls


def ok(req, n):
    return httpx.Response(200, content=PNG,
                          headers={"content-type": "image/png"})


KW = dict(enabled=True, cap_bytes=10_000_000)


async def seed(cache, x=100, y=200, tr=None):
    tr = tr or transport(ok)[0]
    await cache.get_tile("osm", 10, x, y, transport=tr, **KW)
    await cache.flush_background()


# ------------------------------------------------- 1. persistent conns ----

def test_tile_index_reuses_one_connection(tmp_path, monkeypatch):
    real_connect = sqlite3.connect
    connects = []

    def counting(*a, **kw):
        connects.append(a)
        return real_connect(*a, **kw)

    monkeypatch.setattr(tile_cache_mod.sqlite3, "connect", counting)
    cache = TileCache(tmp_path)
    run(seed(cache))
    for _ in range(5):
        assert cache._lookup("osm", 10, 100, 200) is not None
        cache.stats()
    cache.evict_to_cap(10_000_000)
    assert len(connects) == 1


def test_tile_concurrent_ops_exact(tmp_path):
    cache = TileCache(tmp_path)
    tr, _ = transport(ok)

    def work(tid):
        for i in range(25):
            run(seed(cache, x=tid * 25 + i, y=1, tr=tr))
            cache._lookup("osm", 10, tid * 25 + i, 1)
            cache.stats()

    threads = [threading.Thread(target=work, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert cache.stats() == {"tiles": 200, "bytes": 200 * len(PNG)}


def test_tile_connection_survives_exception_and_clear(tmp_path):
    cache = TileCache(tmp_path)
    run(seed(cache))
    with pytest.raises(RuntimeError):
        with cache._lock, cache._db() as conn:
            conn.execute("DELETE FROM tiles")
            raise RuntimeError("boom")
    assert cache.stats()["tiles"] == 1  # rolled back, conn reusable
    cache.clear()
    run(seed(cache, x=101))
    assert cache.stats()["tiles"] == 1


def test_main_db_thread_local_reuse_and_path_switch(tmp_path, monkeypatch):
    real_connect = sqlite3.connect
    connects = []

    def counting(*a, **kw):
        connects.append(a)
        return real_connect(*a, **kw)

    monkeypatch.setattr(database.sqlite3, "connect", counting)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "a.db")
    database.init_db()
    for _ in range(5):
        with database.get_db() as conn:
            conn.execute("SELECT COUNT(*) FROM trails").fetchone()
    assert len(connects) == 1
    # Path switch (tests monkeypatch DB_PATH) must not serve the old DB.
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "b.db")
    database.init_db()
    with database.get_db() as conn:
        conn.execute("CREATE TABLE probe(v TEXT)")
        conn.execute("INSERT INTO probe VALUES('b')")
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "a.db")
    with database.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trails").fetchone()[0] == 0


def test_main_db_nested_savepoint_rollback(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "lib.db")
    database.init_db()
    with database.get_db() as conn:
        conn.execute("CREATE TABLE probe(v TEXT)")
    with database.get_db() as conn:
        conn.execute("INSERT INTO probe VALUES('outer')")
        with pytest.raises(RuntimeError):
            with database.get_db() as inner:
                inner.execute("INSERT INTO probe VALUES('inner')")
                raise RuntimeError("boom")
    with database.get_db() as conn:
        names = [r[0] for r in conn.execute("SELECT v FROM probe")]
    assert names == ["outer"]  # inner rolled back, outer committed


# ------------------------------------------- 2. SQL eviction / stats ------

def test_eviction_index_and_query_plan(tmp_path):
    cache = TileCache(tmp_path)
    run(seed(cache))
    with cache._lock, cache._db() as conn:
        idx = {r[1] for r in conn.execute("PRAGMA index_list(tiles)")}
        assert "idx_tiles_last_access" in idx
        plan = " ".join(
            str(r) for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT source,z,x,y,ext,size FROM tiles "
                "WHERE ext<>'' ORDER BY last_access ASC LIMIT 256"))
    assert "idx_tiles_last_access" in plan
    assert "TEMP B-TREE" not in plan


def test_eviction_honours_recent_touch_overlay(tmp_path):
    cache = TileCache(tmp_path)
    tr, _ = transport(ok)
    for x in range(5):
        run(seed(cache, x=x, y=0, tr=tr))
    # Age every DB last_access, then touch tile 0 through the overlay
    # only (touch throttle keeps the DB row old).
    with cache._lock, cache._db() as conn:
        conn.execute("UPDATE tiles SET last_access=?", (time.time() - 7200,))
    entry = cache._lookup("osm", 10, 0, 0)
    cache._touch("osm", 10, 0, 0, entry["last_access"] - 7200 + 3600)
    # _touch above writes DB if throttle allows; force overlay-only state:
    with cache._lock, cache._db() as conn:
        conn.execute("UPDATE tiles SET last_access=? WHERE x=0",
                     (time.time() - 7200,))
    cache._recent[("osm", 10, 0, 0)] = time.time()
    freed = cache.evict_to_cap(len(PNG) * 2)
    assert freed == len(PNG) * 3
    assert cache._lookup("osm", 10, 0, 0) is not None  # overlay MRU survives
    assert cache._lookup("osm", 10, 1, 0) is None


def test_stats_pending_no_double_count(tmp_path):
    cache = TileCache(tmp_path)
    run(seed(cache))
    with cache._lock:
        # Pending copy of an already-stored tile: not double-counted.
        cache._pending[("osm", 10, 100, 200)] = {"size": len(PNG)}
        # Pending not-yet-stored tile: counted once.
        cache._pending[("osm", 10, 101, 200)] = {"size": 10}
    assert cache.stats() == {"tiles": 2, "bytes": len(PNG) + 10}


# ------------------------------------------------ 3. negative caching -----

def test_negative_cache_404_second_view_no_upstream(tmp_path):
    cache = TileCache(tmp_path)
    tr, calls = transport(lambda req, n: httpx.Response(404))
    r1 = run(cache.get_tile("osm", 10, 1, 2, transport=tr, **KW))
    r2 = run(cache.get_tile("osm", 10, 1, 2, transport=tr, **KW))
    assert r1[0] == r2[0] == 404
    assert r2[3] == "negative"
    assert len(calls) == 1
    assert cache.stats() == {"tiles": 0, "bytes": 0}


def test_negative_expiry_refetches_and_200_replaces(tmp_path):
    cache = TileCache(tmp_path)
    tr, calls = transport(
        lambda req, n: httpx.Response(404) if n == 1 else ok(req, n))
    assert run(cache.get_tile("osm", 10, 1, 2, transport=tr, **KW))[0] == 404
    with cache._lock, cache._db() as conn:
        conn.execute("UPDATE tiles SET expires_at=?", (time.time() - 1,))
    async def go():
        r = await cache.get_tile("osm", 10, 1, 2, transport=tr, **KW)
        await cache.flush_background()
        return r
    r = run(go())
    assert (r[0], r[3]) == (200, "miss")
    assert len(calls) == 2
    assert cache.stats() == {"tiles": 1, "bytes": len(PNG)}


def test_negative_no_store_and_max_age_cap_and_disabled(tmp_path):
    cache = TileCache(tmp_path)
    tr, calls = transport(lambda req, n: httpx.Response(
        404, headers={"cache-control": "no-store"}))
    for _ in range(2):
        assert run(cache.get_tile("osm", 10, 1, 2, transport=tr, **KW))[0] == 404
    assert len(calls) == 2  # no-store: never negative-cached

    tr2, calls2 = transport(lambda req, n: httpx.Response(
        404, headers={"cache-control": "max-age=60"}))
    run(cache.get_tile("osm", 10, 3, 4, transport=tr2, **KW))
    with cache._lock, cache._db() as conn:
        exp = conn.execute(
            "SELECT expires_at FROM tiles WHERE x=3").fetchone()[0]
    assert exp - time.time() <= 61  # upstream max-age caps negative TTL

    tr3, calls3 = transport(lambda req, n: httpx.Response(404))
    for _ in range(2):
        run(cache.get_tile("osm", 10, 5, 6, transport=tr3,
                           enabled=False, cap_bytes=10_000_000))
    assert len(calls3) == 2  # disabled: nothing stored


def test_positive_expired_404_becomes_negative(tmp_path):
    cache = TileCache(tmp_path)
    run(seed(cache))
    with cache._lock, cache._db() as conn:
        conn.execute(
            "UPDATE tiles SET expires_at=?, cache_control='must-revalidate'",
            (time.time() - 1,))
    tr, calls = transport(lambda req, n: httpx.Response(404))
    r = run(cache.get_tile("osm", 10, 100, 200, transport=tr, **KW))
    assert r[0] == 404
    r2 = run(cache.get_tile("osm", 10, 100, 200, transport=tr, **KW))
    assert (r2[0], r2[3]) == (404, "negative")
    assert len(calls) == 1
    assert cache.stats() == {"tiles": 0, "bytes": 0}


# ------------------------------------------------------ 4. pragmas --------

def test_tile_db_pragma_parity(tmp_path):
    cache = TileCache(tmp_path)
    run(seed(cache))
    with cache._lock, cache._db() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -16000
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] >= 64 * 1024 * 1024
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


# ------------------------------------------------------ perf budgets ------

def _seed_rows(cache, n=20000):
    now = time.time()
    with cache._lock, cache._db() as conn:
        rows = []
        for i in range(n):
            x, y = i % 256, i // 256
            p = cache._path("opentopo", 8, x, y, "png")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(PNG)
            rows.append(("opentopo", 8, x, y, "png", len(PNG), "image/png",
                         None, None, now, now + 86400, now - n + i, ""))
        conn.executemany(
            "INSERT INTO tiles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)


def test_perf_budgets_20k(tmp_path):
    cache = TileCache(tmp_path)
    _seed_rows(cache)

    def median_ms(fn, n=100):
        ts = []
        for _ in range(n):
            t0 = time.perf_counter()
            fn()
            ts.append((time.perf_counter() - t0) * 1000)
        return statistics.median(ts)

    assert median_ms(lambda: cache._lookup("opentopo", 8, 100, 50)) < 2.0
    assert median_ms(lambda: cache.stats(), 30) < 10.0
    t0 = time.perf_counter()
    cache.evict_to_cap(len(PNG) * 10000)
    assert time.perf_counter() - t0 < 3.0
    assert cache.stats()["tiles"] == 10000
