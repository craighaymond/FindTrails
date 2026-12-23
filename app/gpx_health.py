from __future__ import annotations

import hashlib
import math
import sys
import threading
import time
from pathlib import Path
from typing import Any

import gpxpy

from app.database import (
    get_checked_health_hashes,
    get_db,
    get_trail_by_id,
    list_gpx_health_issues,
    list_trails,
    reset_gpx_health_cache,
    upsert_gpx_health,
)
from app.file_safety import atomic_replace_with_backup, restore_from_backup
from app.gpx_utils import haversine_m, parse_gpx_bytes

GPS_SPIKE_M = 2500.0  # > 2.5 km single-step jump within one segment
ELEV_SPIKE_M = 500.0  # > 500 m elevation jump over < 100 m horizontal distance


def _is_valid_coord(lat: float | None, lon: float | None) -> bool:
    if lat is None or lon is None:
        return False
    if math.isnan(lat) or math.isnan(lon) or math.isinf(lat) or math.isinf(lon):
        return False
    if abs(lat) > 90.0 or abs(lon) > 180.0:
        return False
    if abs(lat) < 1e-6 and abs(lon) < 1e-6:
        return False  # Null Island (0, 0)
    return True


def inspect_gpx_file(file_path: Path) -> tuple[str, list[dict[str, Any]], bool]:
    """
    Inspect a single GPX file for structural, coordinate, spike, and timestamp issues.
    Returns (status: 'ok'|'warning'|'error', issues: [...], auto_fixable: bool).
    Pure Python — works identically on Windows, macOS, and Linux.
    """
    issues: list[dict[str, Any]] = []
    if not file_path.exists() or not file_path.is_file():
        return (
            "error",
            [
                {
                    "code": "missing_file",
                    "severity": "error",
                    "message": "GPX file is missing from disk.",
                    "fixable": False,
                }
            ],
            False,
        )

    try:
        raw = file_path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        gpx = gpxpy.parse(text)
    except Exception as exc:
        return (
            "error",
            [
                {
                    "code": "corrupt_xml",
                    "severity": "error",
                    "message": f"Unreadable or corrupt GPX XML ({str(exc)[:100]}).",
                    "fixable": False,
                }
            ],
            False,
        )

    total_pts = 0
    invalid_coord_pts = 0
    gps_spikes = 0
    elev_spikes = 0
    bad_timestamps = 0
    total_dist_m = 0.0

    def _walk_points(pts: list[Any]) -> None:
        nonlocal total_pts, invalid_coord_pts, gps_spikes, elev_spikes, bad_timestamps, total_dist_m
        prev_pt = None
        prev_time = None
        for pt in pts:
            if not _is_valid_coord(pt.latitude, pt.longitude):
                invalid_coord_pts += 1
                continue
            total_pts += 1
            if prev_pt is not None:
                d_m = haversine_m(prev_pt.latitude, prev_pt.longitude, pt.latitude, pt.longitude)
                total_dist_m += d_m
                if d_m > GPS_SPIKE_M:
                    gps_spikes += 1
                if (
                    d_m < 100.0
                    and prev_pt.elevation is not None
                    and pt.elevation is not None
                    and abs(float(pt.elevation) - float(prev_pt.elevation)) > ELEV_SPIKE_M
                ):
                    elev_spikes += 1
            if pt.time is not None:
                if prev_time is not None and pt.time < prev_time:
                    bad_timestamps += 1
                prev_time = pt.time
            prev_pt = pt

    for trk in gpx.tracks:
        for seg in trk.segments:
            _walk_points(seg.points)
    if total_pts == 0 and gpx.routes:
        for rte in gpx.routes:
            _walk_points(rte.points)

    if total_pts < 2:
        issues.append(
            {
                "code": "too_few_points",
                "severity": "error",
                "message": f"Contains fewer than 2 valid GPS points ({total_pts} found).",
                "fixable": False,
            }
        )
    elif total_dist_m < 20.0:
        issues.append(
            {
                "code": "zero_distance",
                "severity": "error",
                "message": "Track has virtually zero length (all points are stacked in one spot).",
                "fixable": False,
            }
        )

    if invalid_coord_pts > 0:
        issues.append(
            {
                "code": "invalid_coords",
                "severity": "warning",
                "message": f"{invalid_coord_pts} point(s) have invalid or (0, 0) coordinates.",
                "fixable": True,
            }
        )
    if gps_spikes > 0:
        issues.append(
            {
                "code": "gps_spike",
                "severity": "warning",
                "message": f"{gps_spikes} GPS jump(s) over 2.5 km detected inside a segment.",
                "fixable": True,
            }
        )
    if elev_spikes > 0:
        issues.append(
            {
                "code": "elev_spike",
                "severity": "warning",
                "message": f"{elev_spikes} extreme elevation spike(s) (>500 m) detected.",
                "fixable": True,
            }
        )
    if bad_timestamps > 0:
        issues.append(
            {
                "code": "bad_timestamps",
                "severity": "warning",
                "message": f"{bad_timestamps} out-of-order timestamp(s) (can confuse Garmin ClimbPro/pace).",
                "fixable": True,
            }
        )

    if not issues:
        return "ok", [], False

    has_error = any(i["severity"] == "error" for i in issues)
    auto_fixable = (not has_error) and any(i["fixable"] for i in issues)
    return ("error" if has_error else "warning"), issues, auto_fixable


def _sync_trail_row_from_disk(trail_id: int, fp: Path, name: str) -> str | None:
    """Re-parse a GPX file from disk and sync its stats/bounds/geojson into SQLite."""
    if not fp.exists() or not fp.is_file():
        return None
    raw = fp.read_bytes()
    parsed = parse_gpx_bytes(raw, fallback_name=fp.name, override_name=name)
    new_sha = hashlib.sha256(raw).hexdigest()
    gj_str = parsed.geojson_str
    with get_db() as conn:
        conn.execute(
            """
            UPDATE trails
            SET sha256 = ?, distance_km = ?, elevation_gain_m = ?, elevation_loss_m = ?,
                route_type = ?, min_lat = ?, max_lat = ?, min_lon = ?, max_lon = ?,
                center_lat = ?, center_lon = ?, start_lat = ?, start_lon = ?,
                end_lat = ?, end_lon = ?, point_count = ?, geojson = ?
            WHERE id = ?
            """,
            (
                new_sha,
                parsed.distance_km,
                parsed.elevation_gain_m,
                parsed.elevation_loss_m,
                parsed.route_type,
                parsed.min_lat,
                parsed.max_lat,
                parsed.min_lon,
                parsed.max_lon,
                parsed.center_lat,
                parsed.center_lon,
                parsed.start_lat,
                parsed.start_lon,
                parsed.end_lat,
                parsed.end_lon,
                parsed.point_count,
                gj_str,
                trail_id,
            ),
        )
    return new_sha


def autofix_trail_gpx(trail_id: int) -> dict[str, Any]:
    """
    Safely auto-fix fixable GPX warnings (invalid coords, GPS jumps, elevation spikes,
    out-of-order timestamps), update the GPX file & SQLite record, and re-verify health.
    """
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise FileNotFoundError("Trail not found")
    fp = Path(trail["file_path"])
    if not fp.exists():
        raise FileNotFoundError("GPX file is missing from disk")

    raw = fp.read_bytes()
    gpx = gpxpy.parse(raw.decode("utf-8", errors="replace"))
    if not gpx.tracks and gpx.routes:
        # Rewriting would drop route points; refuse rather than destroy data.
        raise ValueError(
            "Auto-fix does not support route-only GPX files; the file was left unchanged."
        )
    original_points = sum(len(seg.points) for trk in gpx.tracks for seg in trk.segments)

    changes: list[str] = []
    removed_bad = 0
    split_spikes = 0
    fixed_elev = 0
    cleared_ts = 0

    for trk in gpx.tracks:
        new_segments = []
        for seg in trk.segments:
            # 1. Strip invalid / (0,0) coordinates
            valid_pts = []
            for pt in seg.points:
                if _is_valid_coord(pt.latitude, pt.longitude):
                    valid_pts.append(pt)
                else:
                    removed_bad += 1
            if len(valid_pts) < 2:
                continue

            # 2. Split segment cleanly on >2.5 km GPS jumps (and drop single-point outliers)
            sub_segs: list[list[Any]] = [[valid_pts[0]]]
            for pt in valid_pts[1:]:
                prev = sub_segs[-1][-1]
                if haversine_m(prev.latitude, prev.longitude, pt.latitude, pt.longitude) > GPS_SPIKE_M:
                    split_spikes += 1
                    sub_segs.append([pt])
                else:
                    sub_segs[-1].append(pt)

            for spts in sub_segs:
                if len(spts) < 2:
                    continue
                # 3. Smooth extreme barometer elevation spikes (>500m over <100m)
                for idx in range(1, len(spts)):
                    prev = spts[idx - 1]
                    cur = spts[idx]
                    d_m = haversine_m(prev.latitude, prev.longitude, cur.latitude, cur.longitude)
                    if (
                        d_m < 100.0
                        and prev.elevation is not None
                        and cur.elevation is not None
                        and abs(float(cur.elevation) - float(prev.elevation)) > ELEV_SPIKE_M
                    ):
                        cur.elevation = prev.elevation
                        fixed_elev += 1

                # 4. Clear out-of-order timestamps
                has_bad_ts = False
                prev_t = None
                for pt in spts:
                    if pt.time is not None:
                        if prev_t is not None and pt.time < prev_t:
                            has_bad_ts = True
                            break
                        prev_t = pt.time
                if has_bad_ts:
                    for pt in spts:
                        if pt.time is not None:
                            pt.time = None
                            cleared_ts += 1

                new_seg = gpxpy.gpx.GPXTrackSegment(points=spts)
                new_segments.append(new_seg)
        trk.segments = new_segments

    if removed_bad:
        changes.append(f"removed {removed_bad} invalid point(s)")
    if split_spikes:
        changes.append(f"split {split_spikes} GPS jump(s)")
    if fixed_elev:
        changes.append(f"smoothed {fixed_elev} elevation spike(s)")
    if cleared_ts:
        changes.append("cleared out-of-order timestamps")

    if not changes:
        status, issues, fixable = inspect_gpx_file(fp)
        return {
            "trail_id": trail_id,
            "status": status,
            "changes": [],
            "remaining_issues": issues,
            "backup_path": None,
        }

    new_bytes = gpx.to_xml().encode("utf-8")
    # Validate BEFORE touching disk: the fixed file must parse and still
    # contain a non-trivial track. Any failure leaves the original intact.
    try:
        parsed = parse_gpx_bytes(new_bytes, fallback_name=fp.name, override_name=trail["name"])
    except Exception as exc:
        raise ValueError(f"Auto-fix produced an invalid GPX ({exc}); original left unchanged.") from exc
    if parsed.point_count < 2:
        raise ValueError(
            "Auto-fix would leave fewer than 2 GPS points "
            f"(original had {original_points}); original left unchanged."
        )

    backup = atomic_replace_with_backup(fp, new_bytes)
    try:
        new_sha = _sync_trail_row_from_disk(trail_id, fp, trail["name"]) or hashlib.sha256(
            new_bytes
        ).hexdigest()
    except Exception:
        # DB sync failed: roll the file back so disk and DB stay consistent.
        restore_from_backup(fp)
        raise

    status, issues, fixable = inspect_gpx_file(fp)
    upsert_gpx_health(trail_id, new_sha, status, issues, fixable)
    return {
        "trail_id": trail_id,
        "status": status,
        "changes": changes,
        "remaining_issues": issues,
        "backup_path": str(backup),
    }


def _lower_current_thread_priority() -> None:
    """Best-effort low priority for the background health checker thread (Windows & Unix)."""
    try:
        if sys.platform == "win32":
            import ctypes

            THREAD_PRIORITY_BELOW_NORMAL = -1
            handle = ctypes.windll.kernel32.GetCurrentThread()
            ctypes.windll.kernel32.SetThreadPriority(handle, THREAD_PRIORITY_BELOW_NORMAL)
    except Exception:
        pass


class GpxHealthChecker:
    """
    Low-priority background GPX checker.
    Only checks new or modified trails (by sha256), yields between files,
    and automatically pauses while active downloads are running.
    """

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._checked_count = 0
        self._pending_count = 0
        self._delay_until = 0.0
        self._lock = threading.Lock()

    def start(self, initial_delay_sec: float = 5.0) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._delay_until = time.monotonic() + initial_delay_sec
            self._wake_event.set()
            self._thread = threading.Thread(
                target=self._loop, name="gpx-health-checker", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def schedule_check(self, delay_sec: float = 3.0, force_all: bool = False) -> None:
        if force_all:
            reset_gpx_health_cache()
        with self._lock:
            self._delay_until = time.monotonic() + delay_sec
        self._wake_event.set()

    def get_status(self) -> dict[str, Any]:
        issues = list_gpx_health_issues(include_dismissed=False)
        return {
            "scanning": self._running,
            "checked": self._checked_count,
            "pending": self._pending_count,
            "issue_count": len(issues),
            "issues": issues,
        }

    def _is_busy_elsewhere(self) -> bool:
        try:
            from app.downloader import download_manager

            st = download_manager.get_status()
            c = st.get("counts") or {}
            return (c.get("pending", 0) + c.get("downloading", 0)) > 0 and not st.get("paused")
        except Exception:
            return False

    def _loop(self) -> None:
        _lower_current_thread_priority()
        while not self._stop_event.is_set():
            self._wake_event.wait(timeout=30.0)
            if self._stop_event.is_set():
                break
            self._wake_event.clear()

            # Respect debounce delay
            while not self._stop_event.is_set():
                wait = self._delay_until - time.monotonic()
                if wait <= 0:
                    break
                self._stop_event.wait(timeout=min(wait, 1.0))

            if self._stop_event.is_set():
                break

            try:
                trails = list_trails(include_geojson=False)
                checked_map = get_checked_health_hashes()
                to_check = [
                    t for t in trails if checked_map.get(int(t["id"])) != str(t.get("sha256") or "")
                ]
                if not to_check:
                    self._running = False
                    self._pending_count = 0
                    continue

                self._running = True
                self._checked_count = 0
                self._pending_count = len(to_check)

                for t in to_check:
                    if self._stop_event.is_set():
                        break
                    # Yield if downloads are active so user work always takes priority
                    while self._is_busy_elsewhere() and not self._stop_event.is_set():
                        self._stop_event.wait(timeout=1.5)
                    if self._stop_event.is_set():
                        break

                    fp = Path(t["file_path"])
                    db_sha = str(t.get("sha256") or "")
                    # Self-heal if GPX file on disk was modified/fixed outside SQLite
                    if fp.exists() and fp.is_file():
                        disk_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
                        if disk_sha != db_sha:
                            try:
                                synced_sha = _sync_trail_row_from_disk(int(t["id"]), fp, t["name"])
                                if synced_sha:
                                    db_sha = synced_sha
                            except Exception:
                                pass

                    # Background pass is check-and-report only. It must never
                    # rewrite a user's file silently; fixable warnings surface
                    # in Needs Attention and the user clicks Auto-Fix (which
                    # validates first and keeps a .bak of the original).
                    status, issues, fixable = inspect_gpx_file(fp)
                    upsert_gpx_health(
                        int(t["id"]),
                        db_sha,
                        status,
                        issues,
                        fixable,
                    )
                    self._checked_count += 1
                    self._pending_count = max(0, len(to_check) - self._checked_count)
                    # Gentle low-priority pacing between files
                    self._stop_event.wait(timeout=0.12)
            except Exception:
                pass
            finally:
                self._running = False
                self._pending_count = 0


gpx_health_checker = GpxHealthChecker()
