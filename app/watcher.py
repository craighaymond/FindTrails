from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from app.config import AppSettings, load_settings
from app.formats import SUPPORTED_IMPORT_EXTS, convert_any_to_gpx
from app.organizer import ingest_gpx_bytes


class _GPXHandler(FileSystemEventHandler):
    def __init__(self, watcher: "DownloadsWatcher") -> None:
        self._watcher = watcher

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._watcher.schedule_file(Path(str(event.src_path)))

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._watcher.schedule_file(Path(str(event.dest_path)))


class DownloadsWatcher:
    def __init__(self) -> None:
        self._observer: Observer | None = None
        self._lock = threading.Lock()
        self._active_dir: str | None = None
        self._running = False
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=40)
        self._in_flight: set[str] = set()

    def sync_with_settings(self, settings: AppSettings | None = None) -> None:
        cfg = settings or load_settings()
        with self._lock:
            if not cfg.watch_enabled:
                self._stop_locked()
                return

            watch_path = Path(cfg.watch_dir)
            if not watch_path.exists() or not watch_path.is_dir():
                self._stop_locked()
                return

            if self._running and self._active_dir == str(watch_path):
                return

            self._stop_locked()
            observer = Observer()
            observer.schedule(_GPXHandler(self), str(watch_path), recursive=False)
            observer.daemon = True
            observer.start()
            self._observer = observer
            self._active_dir = str(watch_path)
            self._running = True

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=3)
            except Exception:
                pass
            self._observer = None
        self._running = False
        self._active_dir = None

    def schedule_file(self, path: Path) -> None:
        if path.suffix.lower() not in SUPPORTED_IMPORT_EXTS:
            return
        key = str(path.resolve()) if path.exists() else str(path)
        with self._lock:
            if key in self._in_flight:
                return
            self._in_flight.add(key)

        t = threading.Thread(target=self._process_file, args=(path, key), daemon=True)
        t.start()

    def _process_file(self, path: Path, key: str) -> None:
        try:
            # Wait briefly for browser to finish writing the GPX file
            time.sleep(0.9)
            if not path.exists() or not path.is_file():
                return

            settings = load_settings()
            # Never re-ingest files inside our own trails library
            try:
                path.resolve().relative_to(Path(settings.trails_dir).resolve())
                return
            except ValueError:
                pass

            data = path.read_bytes()
            if not data:
                return

            gpx_bytes, gpx_name = convert_any_to_gpx(data, path.name)
            is_recorded_activity = path.suffix.lower() in (".fit", ".tcx")
            res = ingest_gpx_bytes(
                data=gpx_bytes,
                original_filename=gpx_name,
                source="watcher",
                allow_spatial_duplicate=is_recorded_activity,
                settings=settings,
            )

            if settings.watch_action == "move" and res.status in ("imported", "duplicate_exact"):
                try:
                    path.unlink()
                except Exception:
                    pass

            self._recent_events.appendleft(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "filename": path.name,
                    "status": res.status,
                    "message": res.message,
                }
            )
        except Exception as exc:
            self._recent_events.appendleft(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "filename": path.name,
                    "status": "error",
                    "message": str(exc),
                }
            )
        finally:
            with self._lock:
                self._in_flight.discard(key)

    def get_status(self) -> dict[str, Any]:
        return {
            "running": self._running,
            "watch_dir": self._active_dir,
            "recent_events": list(self._recent_events),
        }


downloads_watcher = DownloadsWatcher()
