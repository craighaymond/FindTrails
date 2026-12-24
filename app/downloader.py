from __future__ import annotations

import asyncio
import random
from dataclasses import asdict, dataclass
from typing import Any

from app.config import load_settings
from app.organizer import ingest_gpx_bytes
from app.sources import get_source


@dataclass
class QueueItem:
    source: str
    source_id: str
    name: str
    url: str = ""
    status: str = "pending"  # pending | downloading | imported | duplicate_exact | duplicate_spatial | error | cancelled
    message: str = ""
    trail_id: int | None = None
    country: str = ""
    state: str = ""


class PoliteDownloadManager:
    def __init__(self) -> None:
        self.items: list[QueueItem] = []
        self.running: bool = False
        self.paused: bool = False
        self.cancelled: bool = False
        self.waiting_seconds: float | None = None
        self.current_name: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        # Loop captured while async endpoints run, so sync-context callers
        # (pause/resume/cancel endpoints) can schedule the worker safely
        # instead of raising "no running event loop" exactly when resume
        # is needed (worker already exited).
        self._loop: asyncio.AbstractEventLoop | None = None

    def _ensure_worker(self) -> None:
        if self.running or self.cancelled or self.paused:
            return
        if not any(it.status == "pending" for it in self.items):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            loop.call_soon_threadsafe(self._ensure_worker)
            return
        self._loop = loop
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._worker())

    async def enqueue(self, new_items: list[dict[str, Any]]) -> dict[str, Any]:
        async with self._lock:
            existing_pending = {
                (it.source, it.source_id)
                for it in self.items
                if it.status in ("pending", "downloading")
            }
            added = 0
            for raw in new_items:
                key = (str(raw["source"]), str(raw["source_id"]))
                if key in existing_pending:
                    continue
                self.items.append(
                    QueueItem(
                        source=key[0],
                        source_id=key[1],
                        name=str(raw.get("name") or f"Route {key[1]}"),
                        url=str(raw.get("url") or ""),
                    )
                )
                existing_pending.add(key)
                added += 1

            self.cancelled = False
            self._loop = asyncio.get_running_loop()
        self._ensure_worker()

        return {"added": added, "status": self.get_status()}

    def pause(self) -> dict[str, Any]:
        self.paused = True
        return self.get_status()

    def resume(self) -> dict[str, Any]:
        self.paused = False
        self.cancelled = False
        self._ensure_worker()
        return self.get_status()

    def cancel(self) -> dict[str, Any]:
        self.cancelled = True
        self.paused = False
        for it in self.items:
            if it.status == "pending":
                it.status = "cancelled"
                it.message = "Cancelled by user"
            elif it.status == "downloading":
                # In-flight download cannot always be aborted mid-request;
                # it is marked now and the worker checks before ingest so
                # a cancelled trail never imports.
                it.message = "Cancelling…"
        return self.get_status()

    def clear_finished(self) -> dict[str, Any]:
        self.items = [it for it in self.items if it.status in ("pending", "downloading")]
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        counts = {
            "total": len(self.items),
            "pending": 0,
            "downloading": 0,
            "imported": 0,
            "duplicates": 0,
            "failed": 0,
            "cancelled": 0,
        }
        for it in self.items:
            if it.status == "pending":
                counts["pending"] += 1
            elif it.status == "downloading":
                counts["downloading"] += 1
            elif it.status == "imported":
                counts["imported"] += 1
            elif it.status in ("duplicate_exact", "duplicate_spatial"):
                counts["duplicates"] += 1
            elif it.status == "error":
                counts["failed"] += 1
            elif it.status == "cancelled":
                counts["cancelled"] += 1

        return {
            "running": self.running,
            "paused": self.paused,
            "waiting_seconds": round(self.waiting_seconds, 1) if self.waiting_seconds else None,
            "current_name": self.current_name,
            "counts": counts,
            "items": [asdict(it) for it in self.items[-200:]],
        }

    async def _polite_sleep(self, seconds: float) -> None:
        remaining = seconds
        while remaining > 0 and not self.cancelled:
            self.waiting_seconds = remaining
            step = min(0.25, remaining)
            await asyncio.sleep(step)
            remaining -= step
        self.waiting_seconds = None

    async def _worker(self) -> None:
        self.running = True
        first_request = True
        try:
            while not self.cancelled:
                while self.paused and not self.cancelled:
                    self.waiting_seconds = None
                    await asyncio.sleep(0.3)

                if self.cancelled:
                    break

                next_item = next((it for it in self.items if it.status == "pending"), None)
                if next_item is None:
                    break

                settings = load_settings()

                # Polite randomized breather between requests
                if not first_request:
                    delay = random.uniform(settings.polite_min_delay, settings.polite_max_delay)
                    # Occasional slightly longer human-like breather every ~7 items
                    if random.random() < 0.15:
                        delay += random.uniform(1.5, 4.0)
                    await self._polite_sleep(delay)
                    if self.cancelled:
                        break
                first_request = False

                next_item.status = "downloading"
                next_item.message = "Downloading GPX..."
                self.current_name = next_item.name

                try:
                    adapter = get_source(next_item.source)
                    try:
                        gpx_bytes, filename = await adapter.download_gpx(
                            next_item.source_id,
                            fallback_name=next_item.name,
                        )
                    except Exception:
                        # Fallback: if this trail was discovered in Explore, build GPX from cached GeoJSON
                        from app.database import get_discovered_trail_by_key
                        import json as _json
                        import gpxpy.gpx as _gpx

                        cached = get_discovered_trail_by_key(f"{next_item.source}::{next_item.source_id}")
                        if not cached or not cached.get("geojson"):
                            raise
                        geom = _json.loads(cached["geojson"]) if isinstance(cached["geojson"], str) else cached["geojson"]
                        gtype = (geom or {}).get("type")
                        coords = (geom or {}).get("coordinates") or []
                        lines = [coords] if gtype == "LineString" else (coords if gtype == "MultiLineString" else [])
                        if not lines:
                            raise
                        gpx = _gpx.GPX()
                        gpx.creator = f"FindTrails ({next_item.source})"
                        tname = cached.get("name") or next_item.name
                        gpx.name = tname
                        trk = _gpx.GPXTrack(name=tname)
                        gpx.tracks.append(trk)
                        for line in lines:
                            seg = _gpx.GPXTrackSegment()
                            for pt in line:
                                if len(pt) >= 2:
                                    seg.points.append(_gpx.GPXTrackPoint(latitude=float(pt[1]), longitude=float(pt[0])))
                            if len(seg.points) >= 2:
                                trk.segments.append(seg)
                        if not trk.segments:
                            raise
                        gpx_bytes = gpx.to_xml().encode("utf-8")
                        filename = f"{tname}.gpx"
                    if self.cancelled:
                        next_item.status = "cancelled"
                        next_item.message = "Cancelled by user"
                        continue
                    # Difficulty/activities live on the discovered-cache
                    # row; pass them through so My Trails keeps them.
                    from app.database import get_discovered_trail_by_key

                    try:
                        cached_meta = get_discovered_trail_by_key(
                            f"{next_item.source}::{next_item.source_id}"
                        ) or {}
                    except Exception:
                        cached_meta = {}  # metadata is a bonus, never block the save
                    result = await asyncio.to_thread(
                        ingest_gpx_bytes,
                        gpx_bytes,
                        filename,
                        next_item.source,
                        next_item.source_id,
                        next_item.url,
                        next_item.name,
                        False,
                        settings,
                        cached_meta.get("difficulty") or "",
                        cached_meta.get("activities") or [],
                    )
                    next_item.status = result.status
                    next_item.message = result.message
                    if result.trail:
                        next_item.trail_id = result.trail["id"]
                        next_item.country = result.trail["country"]
                        next_item.state = result.trail["state"]
                except Exception as exc:
                    next_item.status = "error"
                    next_item.message = str(exc)
                    # Extra polite backoff after an error/rate limit
                    await self._polite_sleep(random.uniform(4.0, 8.0))
                finally:
                    self.current_name = None
        finally:
            self.running = False
            self.waiting_seconds = None
            self.current_name = None
            self._task = None
            # Enqueue during worker shutdown must not strand pending items.
            self._ensure_worker()


download_manager = PoliteDownloadManager()
