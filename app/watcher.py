from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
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

    def on_modified(self, event: FileSystemEvent) -> None:
        # Slow copies emit modified events long after created; scheduling
        # here (deduped by the in-flight set) catches files whose created
        # event fired before any bytes landed.
        if not event.is_directory:
            self._watcher.schedule_file(Path(str(event.src_path)))


def _wait_for_stable_file(
    path: Path,
    timeout: float = 120.0,
    interval: float = 0.5,
    stable_polls: int = 3,
) -> bool:
    """Wait until a file's size+mtime stop changing (copy finished).

    A fixed 0.9 s sleep ingested half-written large files or silently
    missed them. Returns True once size>0 and (size, mtime_ns) are
    unchanged across `stable_polls` consecutive polls; False on timeout
    or if the file disappears.
    """
    deadline = time.monotonic() + timeout
    last: tuple[int, int] | None = None
    stable = 0
    while time.monotonic() < deadline:
        try:
            st = path.stat()
        except OSError:
            return False
        current = (st.st_size, st.st_mtime_ns)
        if current == last and st.st_size > 0:
            stable += 1
            if stable >= stable_polls:
                return True
        else:
            stable = 0
            last = current
        time.sleep(interval)
    return False


class DownloadsWatcher:
    def __init__(self) -> None:
        self._observer: Observer | None = None
        self._lock = threading.Lock()
        self._active_dir: str | None = None
        self._running = False
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=40)
        self._in_flight: set[str] = set()
        # Dedicated executor: _wait_for_stable_file can block up to 120 s
        # per file, which must never starve the shared worker pool that
        # serves editor save / enrich / explore parsing.
        self._executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="findtrails-watcher"
        )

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
        self._executor.shutdown(wait=False, cancel_futures=True)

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

        try:
            self._executor.submit(self._process_file, path, key)
        except RuntimeError:
            # Executor was shut down by stop(); recreate so a later
            # sync_with_settings() can revive the watcher.
            self._executor = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="findtrails-watcher"
            )
            try:
                self._executor.submit(self._process_file, path, key)
            except Exception:
                with self._lock:
                    self._in_flight.discard(key)
        except Exception:
            with self._lock:
                self._in_flight.discard(key)

    def _process_file(self, path: Path, key: str) -> None:
        try:
            # Wait for the copy/download to actually finish writing.
            if not _wait_for_stable_file(path):
                if path.exists():
                    self._recent_events.appendleft(
                        {
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "filename": path.name,
                            "status": "error",
                            "message": "File kept changing (still copying?); left in place, will retry on next change.",
                        }
                    )
                return
            if not path.exists() or not path.is_file():
                return

            settings = load_settings()
            # Never re-ingest files inside our own trails library
            try:
                path.resolve().relative_to(Path(settings.trails_dir).resolve())
                return
            except ValueError:
                pass

            from app.url_safety import MAX_UPLOAD_FILE_BYTES

            if path.stat().st_size > MAX_UPLOAD_FILE_BYTES:
                self._recent_events.appendleft(
                    {
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "filename": path.name,
                        "status": "error",
                        "message": f"File exceeds {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB import limit; left in place.",
                    }
                )
                return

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

            # Move semantics: the source file is removed ONLY after a
            # verified import (library copy present on disk). Duplicates
            # and errors leave the source untouched — it may be the user's
            # only copy, and a mis-set watch folder must never delete files.
            message = res.message
            if settings.watch_action == "move":
                if res.status == "imported":
                    raw_fp = str((res.trail or {}).get("file_path") or "").strip()
                    saved_path = Path(raw_fp) if raw_fp else None
                    if saved_path is not None and saved_path.is_file():
                        try:
                            path.unlink()
                            message = f"{res.message} (source removed: move mode)"
                        except Exception as exc:
                            message = f"{res.message} (source left in place: could not remove: {exc})"
                    else:
                        message = f"{res.message} (source left in place: saved copy not verified)"
                else:
                    message = f"{res.message} (source left in place: not imported)"

            self._recent_events.appendleft(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "filename": path.name,
                    "status": res.status,
                    "message": message,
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
