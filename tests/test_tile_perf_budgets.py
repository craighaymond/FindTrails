"""Tile performance budgets: hit/miss/stale latency, queue
cancellation, viewport fetch waves.

Budgets are generous medians/walls against a synthetic upstream so
they pin the mechanism (cache hit avoids network, SWR avoids waiting
on revalidation, write-behind avoids disk latency, cancelled queued
tiles never reach upstream, viewport waves respect per-source
concurrency) without flaking on a loaded CI box. Hot-path rule:
before this change an expired tile waited the full upstream latency
(300 ms synthetic below) and a miss waited the disk store; both are
now off the response path.
"""
from __future__ import annotations

import asyncio
import statistics
import time

import httpx
import pytest

from app.tile_cache import TileCache

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def run(coro):
    return asyncio.run(coro)


def delayed_transport(delay, tracker=None):
    async def handler(request):
        if tracker is not None:
            tracker["cur"] += 1
            tracker["max"] = max(tracker["max"], tracker["cur"])
            tracker["calls"] += 1
            tracker["urls"].append(str(request.url))
        try:
            await asyncio.sleep(delay)
            return httpx.Response(200, content=PNG, headers={
                "content-type": "image/png", "etag": '"abc"'})
        finally:
            if tracker is not None:
                tracker["cur"] -= 1
    return httpx.MockTransport(handler)


def test_hit_latency_budget(tmp_path):
    cache = TileCache(tmp_path)
    transport = delayed_transport(0.05)
    kw = dict(enabled=True, cap_bytes=10**9, transport=transport)

    async def go():
        await cache.get_tile("opentopo", 12, 100, 200, **kw)
        await cache.flush_background()
        times = []
        for _ in range(15):
            t0 = time.perf_counter()
            r = await cache.get_tile("opentopo", 12, 100, 200, **kw)
            times.append(time.perf_counter() - t0)
            assert r[3] == "hit"
        return statistics.median(times)
    # Hit = local disk read only; upstream 50 ms must not appear.
    assert run(go()) < 0.02


def test_miss_latency_budget_no_disk_wait(tmp_path, monkeypatch):
    cache = TileCache(tmp_path)
    real_store = cache._store

    def slow_store(*a, **k):
        time.sleep(0.3)  # disk write far slower than upstream
        return real_store(*a, **k)
    monkeypatch.setattr(cache, "_store", slow_store)
    transport = delayed_transport(0.05)

    async def go():
        t0 = time.perf_counter()
        r = await cache.get_tile("opentopo", 12, 100, 200, enabled=True,
                                 cap_bytes=10**9, transport=transport)
        elapsed = time.perf_counter() - t0
        await cache.flush_background()
        return r, elapsed
    r, elapsed = run(go())
    assert r[3] == "miss"
    # ~upstream 50 ms, not upstream + 300 ms disk store.
    assert elapsed < 0.2


def test_stale_latency_budget_swr(tmp_path):
    cache = TileCache(tmp_path)
    transport = delayed_transport(0.0)
    kw = dict(enabled=True, cap_bytes=10**9, transport=transport)

    async def seed():
        await cache.get_tile("osm", 12, 100, 200, **kw)
        await cache.flush_background()
    run(seed())
    import sqlite3
    with sqlite3.connect(cache.root / "index.db") as conn:
        conn.execute("UPDATE tiles SET expires_at=?", (time.time() - 1,))
    slow = delayed_transport(0.3)

    async def go():
        t0 = time.perf_counter()
        r = await cache.get_tile("osm", 12, 100, 200, enabled=True,
                                 cap_bytes=10**9, transport=slow)
        elapsed = time.perf_counter() - t0
        await cache.flush_background()
        return r, elapsed
    r, elapsed = run(go())
    assert r[3] == "stale"
    # Served from disk while 300 ms revalidation runs in background.
    assert elapsed < 0.1


def test_viewport_waves_opentopo_parallel(tmp_path):
    cache = TileCache(tmp_path)
    tracker = {"cur": 0, "max": 0, "calls": 0, "urls": []}
    transport = delayed_transport(0.05, tracker)

    async def go():
        tiles = [(12, 1000 + i, 1500) for i in range(24)]
        return await asyncio.gather(*[
            cache.get_tile("opentopo", z, x, y, enabled=True,
                           cap_bytes=10**9, transport=transport)
            for z, x, y in tiles])
    t0 = time.perf_counter()
    results = run(go())
    elapsed = time.perf_counter() - t0
    assert all(r[0] == 200 for r in results)
    assert tracker["calls"] == 24
    assert tracker["max"] <= 12  # per-source concurrency cap
    assert tracker["max"] > 4   # genuinely parallel waves
    # 2 waves of 12 x 50 ms, not 24 sequential fetches (1.2 s).
    assert elapsed < 0.45


def test_viewport_waves_osm_policy_concurrency(tmp_path):
    cache = TileCache(tmp_path)
    tracker = {"cur": 0, "max": 0, "calls": 0, "urls": []}
    transport = delayed_transport(0.05, tracker)

    async def go():
        tiles = [(12, 1000 + i, 1500) for i in range(6)]
        return await asyncio.gather(*[
            cache.get_tile("osm", z, x, y, enabled=True,
                           cap_bytes=10**9, transport=transport)
            for z, x, y in tiles])
    t0 = time.perf_counter()
    results = run(go())
    elapsed = time.perf_counter() - t0
    assert all(r[0] == 200 for r in results)
    assert tracker["max"] == 2  # OSM tile policy: never exceed 2
    # 3 waves of 2 x 50 ms.
    assert elapsed < 0.4


def test_queue_cancellation_budget(tmp_path):
    """Panning away: queued obsolete tile never reaches upstream and
    does not delay the tiles now on screen."""
    cache = TileCache(tmp_path)
    tracker = {"cur": 0, "max": 0, "calls": 0, "urls": []}
    transport = delayed_transport(0.2, tracker)
    kw = dict(enabled=True, cap_bytes=10**9, transport=transport)

    async def go():
        keep = [asyncio.ensure_future(
            cache.get_tile("osm", 12, 100 + i, 200, **kw)) for i in range(2)]
        await asyncio.sleep(0.05)
        dropped = asyncio.ensure_future(
            cache.get_tile("osm", 12, 999, 200, **kw))
        await asyncio.sleep(0.05)
        t0 = time.perf_counter()
        dropped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dropped
        results = await asyncio.gather(*keep)
        return results, time.perf_counter() - t0
    results, elapsed = run(go())
    assert all(r[0] == 200 for r in results)
    assert tracker["calls"] == 2
    assert not any("/999/" in u for u in tracker["urls"])
    # On-screen tiles finish on their own schedule (~0.1 s left),
    # not behind a leaked queued fetch (+0.2 s).
    assert elapsed < 0.3


# --------------------------------------- parent-tile placeholder ----

def _coord_tile():
    """256x256 RGBA tile where each pixel encodes its coordinates."""
    from app.tile_placeholder import encode_png_rgba
    rgba = bytearray(256 * 256 * 4)
    for row in range(256):
        for col in range(256):
            i = (row * 256 + col) * 4
            rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3] = col, row, 7, 255
    return encode_png_rgba(256, 256, bytes(rgba))


def _pixels(png):
    from app.tile_placeholder import _decode_png
    w, h, rgba = _decode_png(png)
    assert (w, h) == (256, 256)
    return rgba


def test_placeholder_parent_exact_alignment():
    from app.tile_placeholder import ancestor_crop
    parent = _coord_tile()
    # Child (x odd, y even): parent quadrant cols 128..255, rows 0..127.
    out = _pixels(ancestor_crop(parent, 1, x=101, y=200))
    for row in (0, 1, 127, 128, 255):
        for col in (0, 1, 127, 128, 255):
            i = (row * 256 + col) * 4
            assert out[i] == 128 + col // 2      # exact source column
            assert out[i + 1] == row // 2        # exact source row
            assert out[i + 2] == 7 and out[i + 3] == 255


def test_placeholder_grandparent_exact_alignment():
    from app.tile_placeholder import ancestor_crop
    grand = _coord_tile()
    # x%4=3, y%4=2: region cols 192..255, rows 128..191, scaled 4x.
    out = _pixels(ancestor_crop(grand, 2, x=103, y=202))
    for row in (0, 3, 4, 255):
        for col in (0, 3, 4, 255):
            i = (row * 256 + col) * 4
            assert out[i] == 192 + col // 4
            assert out[i + 1] == 128 + row // 4


def test_placeholder_served_while_upstream_slow(tmp_path):
    cache = TileCache(tmp_path)
    parent = _coord_tile()
    # Seed cached parent (z=11) for child (12, 201, 400): parent (11,100,200).
    seed = httpx.MockTransport(lambda r: httpx.Response(
        200, content=parent, headers={"content-type": "image/png"}))

    async def seed_go():
        await cache.get_tile("opentopo", 11, 100, 200, enabled=True,
                             cap_bytes=10**9, transport=seed)
        await cache.flush_background()
    run(seed_go())
    slow = delayed_transport(0.6)

    async def go():
        t0 = time.perf_counter()
        r = await cache.get_tile("opentopo", 12, 201, 400, enabled=True,
                                 cap_bytes=10**9, transport=slow)
        elapsed = time.perf_counter() - t0
        await cache.flush_background()
        r2 = await cache.get_tile("opentopo", 12, 201, 400, enabled=True,
                                  cap_bytes=10**9, transport=slow)
        return r, elapsed, r2
    r, elapsed, r2 = run(go())
    assert r[3] == "placeholder" and r[4] == 0  # never pinned by browser
    assert elapsed < 0.45  # grace wait, not full 600 ms upstream
    out = _pixels(r[1])
    i = 0
    assert out[i] == 128 and out[i + 1] == 0  # quadrant x odd, y even
    assert r2[3] == "hit" and r2[1] == PNG    # real tile landed behind it


def test_no_ancestor_no_placeholder(tmp_path):
    cache = TileCache(tmp_path)
    transport = delayed_transport(0.05)
    r = run(cache.get_tile("opentopo", 12, 201, 400, enabled=True,
                           cap_bytes=10**9, transport=transport))
    assert r[3] == "miss" and r[1] == PNG


def test_placeholder_generation_perf_budget():
    from app.tile_placeholder import ancestor_crop
    parent = _coord_tile()
    times = []
    for _ in range(10):
        t0 = time.perf_counter()
        assert ancestor_crop(parent, 1, 101, 200) is not None
        times.append(time.perf_counter() - t0)
    assert statistics.median(times) < 0.05


# --------------------------------------- navigation scenarios ----
# A 6x4-tile viewport (1400x900-ish) driven through the retrieval
# patterns a user actually produces: pan, big zoom out/in, and a jump
# to a different area. Synthetic upstream: 50 ms/tile, OpenTopo
# concurrency 12 unless noted. Assertions pin upstream call counts
# (what the cache saves) and wall budgets (what the user feels).

async def _viewport(cache, transport, z, x0, y0, cols=6, rows=4,
                    source="opentopo"):
    tiles = [(z, x0 + dx, y0 + dy) for dy in range(rows) for dx in range(cols)]
    t0 = time.perf_counter()
    results = await asyncio.gather(*[
        cache.get_tile(source, zz, x, y, enabled=True,
                       cap_bytes=10**9, transport=transport)
        for zz, x, y in tiles])
    return results, time.perf_counter() - t0


def _states(results):
    from collections import Counter
    return Counter(r[3] for r in results)


def test_nav_pan_reuses_overlap(tmp_path):
    """Pan one tile east: 20/24 viewport tiles are hits, only the new
    column (4 tiles) goes upstream, in one parallel wave."""
    cache = TileCache(tmp_path)
    tracker = {"cur": 0, "max": 0, "calls": 0, "urls": []}
    transport = delayed_transport(0.05, tracker)

    async def go():
        first, _ = await _viewport(cache, transport, 12, 1000, 1500)
        await cache.flush_background()
        calls_after_first = tracker["calls"]
        panned, elapsed = await _viewport(cache, transport, 12, 1001, 1500)
        await cache.flush_background()
        return first, panned, elapsed, calls_after_first
    first, panned, elapsed, calls_after_first = run(go())
    assert _states(first) == {"miss": 24}
    assert calls_after_first == 24
    assert _states(panned) == {"hit": 20, "miss": 4}
    assert tracker["calls"] == 28  # only the new column fetched
    # One 50 ms wave for the new column, not a full viewport refetch.
    assert elapsed < 0.25


def test_nav_big_zoom_out_and_in(tmp_path):
    """Zoom z12 -> z8 (few parent tiles, cold) -> back to z12 (all
    hits) -> deep z15 (children of cached z12 tiles: placeholder or
    miss, never a black hole, then hits on repeat)."""
    cache = TileCache(tmp_path)
    tracker = {"cur": 0, "max": 0, "calls": 0, "urls": []}
    transport = delayed_transport(0.05, tracker)

    async def go():
        await _viewport(cache, transport, 12, 1000, 1500)
        await cache.flush_background()
        out, out_elapsed = await _viewport(
            cache, transport, 8, 62, 93, cols=2, rows=2)
        await cache.flush_background()
        back, back_elapsed = await _viewport(cache, transport, 12, 1000, 1500)
        deep, deep_elapsed = await _viewport(
            cache, transport, 15, 8000, 12000, cols=4, rows=4)
        await cache.flush_background()
        deep_again, again_elapsed = await _viewport(
            cache, transport, 15, 8000, 12000, cols=4, rows=4)
        return out, out_elapsed, back, back_elapsed, deep, deep_elapsed, \
            deep_again, again_elapsed
    out, out_e, back, back_e, deep, deep_e, again, again_e = run(go())
    assert _states(out) == {"miss": 4} and out_e < 0.25
    # Returning to the original zoom/area is served entirely from disk.
    assert _states(back) == {"hit": 24} and back_e < 0.1
    # Deep zoom: every tile resolves (placeholder from cached ancestor
    # after the 250 ms grace, or a real miss) -- none error/black.
    assert all(r[0] == 200 for r in deep)
    assert set(_states(deep)) <= {"placeholder", "miss", "hit"}
    assert deep_e < 1.0
    # Repeat deep view is all hits once background fetches landed.
    assert _states(again) == {"hit": 16} and again_e < 0.1


def test_nav_jump_to_different_area(tmp_path):
    """Jump to a cold area: full viewport upstream in concurrency
    waves; jumping back is all hits with zero upstream calls."""
    cache = TileCache(tmp_path)
    tracker = {"cur": 0, "max": 0, "calls": 0, "urls": []}
    transport = delayed_transport(0.05, tracker)

    async def go():
        await _viewport(cache, transport, 12, 1000, 1500)
        await cache.flush_background()
        jumped, jump_elapsed = await _viewport(cache, transport, 12, 3000, 500)
        await cache.flush_background()
        calls_after_jump = tracker["calls"]
        back, back_elapsed = await _viewport(cache, transport, 12, 1000, 1500)
        return jumped, jump_elapsed, calls_after_jump, back, back_elapsed
    jumped, jump_e, calls_after_jump, back, back_e = run(go())
    assert _states(jumped) == {"miss": 24}
    assert calls_after_jump == 48
    assert tracker["max"] <= 12
    # 2 waves of 12 x 50 ms, not 24 sequential (1.2 s).
    assert jump_e < 0.45
    assert _states(back) == {"hit": 24}
    assert tracker["calls"] == 48  # return jump: no upstream at all
    assert back_e < 0.1
