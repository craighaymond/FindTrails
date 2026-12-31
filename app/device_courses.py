"""Device course manager: what's on the watch, capacity, offload.

Course-count limits (researched 2026-12-25):
- Garmin Support: "Most Garmin watches can store up to 100 courses"
  and "Most compatible Garmin devices have a limit of 100 courses.
  Some models have a smaller limit."
  https://support.garmin.com/en-US?faq=nX12YoAcTe3riUNJU2GBP8
  https://support.garmin.com/en-US?faq=C4mcn2I4cGAL7vkq3qTCMA
  The fēnix 6 series (incl. 6 Pro) has no smaller published spec, so
  it takes the 100-course watch limit — matching the "maximum
  supported courses reached" notice at ~100.
- Edge 530/1040 specs list "Navigation Routes: 100 courses".
  https://www.garmin.com/en-ZA/p/621224/pn/010-02060-13/
  https://www.garmin.com/en-US/p/731139
- fēnix 5 series device limitations list 50 routes / 100 saved
  tracks (Garmin forum quoting the device-limits doc).
  https://forums.garmin.com/outdoor-recreation/outdoor-recreation-archive/f/fenix-5-series/154765/course-point-limit-down-from-250-to-50-with-12-0
- Edge 130: 15 courses, Edge 130 Plus: 30 (Ride with GPS FAQ, via
  secondary summary; treat as best-known, user-editable).
  https://ridekit.pro/guides/ways-to-get-a-route-onto-a-garmin-edge/

Unknown model -> limit None and the UI says so honestly; the user
can set an override in the manager (settings
``device_course_limit_override``), which always wins.

Offload safety order, per file, never reordered:
1. read + hash the device bytes,
2. write a verified computer backup (data/device-backups/.../*.bak,
   hash re-checked after write),
3. import to the library (dedup decides; imported OR duplicate
   both prove a library copy exists),
4. only then delete from the device.
Any failure before step 4 leaves the device file untouched.
"""
from __future__ import annotations

import hashlib
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import DATA_DIR

BACKUPS_DIR = DATA_DIR / "device-backups"
COURSE_FOLDERS = {"courses", "newfiles", "gpx"}
COURSE_EXTS = {".gpx", ".fit", ".tcx"}
NEAR_LIMIT_REMAINING = 5

# (model regex, limit, source note) — first match wins, specific first.
COURSE_LIMITS: list[tuple[str, int, str]] = [
    (r"edge\s*130\s*plus", 30, "Ride with GPS FAQ (secondary)"),
    (r"edge\s*130\b", 15, "Ride with GPS FAQ (secondary)"),
    (r"fenix\s*5|fēnix\s*5", 50, "Garmin device-limits doc (50 routes)"),
    (r"fenix\s*[678]|fēnix\s*[678]|epix|enduro|forerunner\s*9(45|55|65|70)"
     r"|tactix|descent|marq|quatix", 100,
     "Garmin Support: most watches store up to 100 courses"),
    (r"edge\s*(530|540|830|840|1030|1040|1050)", 100,
     "Garmin specs: Navigation Routes 100 courses"),
]

LIMIT_SOURCES = [
    "https://support.garmin.com/en-US?faq=nX12YoAcTe3riUNJU2GBP8",
    "https://support.garmin.com/en-US?faq=C4mcn2I4cGAL7vkq3qTCMA",
]


def backups_dir() -> Path:
    return BACKUPS_DIR


def course_limit_for_model(
    device_name: str, override: int = 0
) -> tuple[int | None, str]:
    """(limit, source). Override > table > unknown (None)."""
    if override and int(override) > 0:
        return int(override), "Your setting"
    name = (device_name or "").lower()
    for pattern, limit, source in COURSE_LIMITS:
        if re.search(pattern, name):
            return limit, source
    return None, "Unknown for this model — set a limit if you know it"


def capacity_status(
    count: int, limit: int | None, adding: int = 0
) -> dict[str, Any]:
    """Capacity + whether a send of ``adding`` courses must warn/block."""
    if limit is None:
        return {
            "count": count, "limit": None, "remaining": None,
            "state": "unknown", "warn": False, "would_exceed": False,
            "message": f"{count} course(s) on device; limit unknown "
                       "for this model.",
        }
    remaining = limit - count
    would_exceed = count + adding > limit
    if count > limit:
        state = "over"
    elif count >= limit:
        state = "full"
    elif remaining <= NEAR_LIMIT_REMAINING:
        state = "near"
    else:
        state = "ok"
    if would_exceed:
        message = (
            f"Device already has {count} of {limit} courses; sending "
            f"{adding} more would exceed the limit and the watch may "
            "silently drop it. Offload courses first, or send anyway."
        )
    elif state == "near":
        message = (f"Device has {count} of {limit} courses "
                   f"({remaining} slot(s) left).")
    elif state in ("full", "over"):
        message = f"Device is at its course limit ({count} of {limit})."
    else:
        message = f"{count} of {limit} courses on device."
    return {
        "count": count, "limit": limit, "remaining": remaining,
        "state": state, "warn": would_exceed or state != "ok",
        "would_exceed": would_exceed, "message": message,
    }


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_course_bytes(data: bytes, filename: str) -> dict[str, Any]:
    """Name/distance/date from GPX (or FIT/TCX converted to GPX)."""
    info: dict[str, Any] = {"name": Path(filename).stem,
                            "distance_km": None, "date": ""}
    suffix = Path(filename).suffix.lower()
    gpx_bytes = data
    try:
        if suffix == ".fit":
            from app.devices import fit_bytes_to_gpx

            gpx_bytes, _ = fit_bytes_to_gpx(data, fallback_name=filename)
        elif suffix == ".tcx":
            from app.formats import convert_any_to_gpx

            gpx_bytes, _ = convert_any_to_gpx(data, filename)
        from app.devices import _gpx_identity_from_bytes
        from app.security import reject_xml_entities

        reject_xml_entities(gpx_bytes)
        identity = _gpx_identity_from_bytes(gpx_bytes)
        if identity is not None:
            info["distance_km"] = identity[1]
            info["_identity"] = identity
        root = ET.fromstring(gpx_bytes)
        # Course name: track/route name wins over metadata.
        for wanted in ("trk", "rte", "metadata"):
            found = ""
            for elem in root.iter():
                if _local(elem.tag) != wanted:
                    continue
                for child in elem:
                    if _local(child.tag) == "name" and child.text and child.text.strip():
                        found = child.text.strip()
                        break
                if found:
                    break
            if found:
                info["name"] = found
                break
        for elem in root.iter():
            if _local(elem.tag) == "time" and elem.text:
                info["date"] = elem.text.strip()[:10]
                break
    except Exception:
        info["parse_error"] = True
    return info


def list_device_courses(
    root_dir: str | None = None,
    limit_override: int = 0,
    library_trails: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Courses actually on the device + capacity + library match.

    Reuses scan_device_trails (detection snapshot, confirmed roots,
    MTP fail-closed). Activity folders are excluded — courses live
    in Courses/NewFiles/GPX. MTP files are listed by name/size only
    (not downloaded just to parse); identity match needs USB/custom.
    """
    from app.devices import scan_device_trails, trail_identity_key

    scan = scan_device_trails(root_dir=root_dir)
    devices = scan.get("usb_devices") or []
    device_name = (devices[0].get("name") if devices else None) or (
        Path(root_dir).name if root_dir else "Garmin Device")
    target_dir = devices[0].get("target_dir", "") if devices else ""

    library_identities: dict[tuple, dict[str, Any]] = {}
    library_names: dict[str, dict[str, Any]] = {}
    for trail in library_trails or []:
        try:
            key = trail_identity_key(
                trail["start_lat"], trail["start_lon"],
                trail["end_lat"], trail["end_lon"],
                trail.get("distance_km") or 0.0)
            library_identities[key] = trail
        except Exception:
            pass
        norm = re.sub(r"[^a-z0-9]+", " ", (trail.get("name") or "").lower()).strip()
        if norm:
            library_names[norm] = trail

    courses: list[dict[str, Any]] = []
    for item in scan.get("trails") or []:
        folder = str(item.get("folder") or "")
        if folder.lower() not in COURSE_FOLDERS and folder != "Folder":
            continue
        if Path(item.get("filename") or "").suffix.lower() not in COURSE_EXTS:
            continue
        course = {
            "file_path": item.get("file_path"),
            "filename": item.get("filename"),
            "name": item.get("name") or Path(item.get("filename") or "").stem,
            "folder": folder,
            "device_name": item.get("device_name") or device_name,
            "size_kb": item.get("size_kb"),
            "mtime": item.get("mtime") or 0,
            "date": "",
            "distance_km": None,
            "in_library": False,
            "library_trail_id": None,
            "name_in_library": False,
            "duplicate_on_device": False,
            "stale_reasons": [],
            "_identity": None,
        }
        fp = str(item.get("file_path") or "")
        if fp and not fp.startswith("mtp::"):
            try:
                info = parse_course_bytes(Path(fp).read_bytes(),
                                          course["filename"])
                course["name"] = info["name"]
                course["distance_km"] = info["distance_km"]
                course["date"] = info["date"]
                course["_identity"] = info.get("_identity")
            except Exception:
                pass
        if course["mtime"]:
            course["date"] = course["date"] or datetime.fromtimestamp(
                course["mtime"], tz=timezone.utc).date().isoformat()
        identity = course["_identity"]
        if identity is not None and identity in library_identities:
            match = library_identities[identity]
            course["in_library"] = True
            course["library_trail_id"] = match.get("id")
        norm = re.sub(r"[^a-z0-9]+", " ", course["name"].lower()).strip()
        if norm and norm in library_names:
            course["name_in_library"] = True
            if course["library_trail_id"] is None:
                course["library_trail_id"] = library_names[norm].get("id")
        courses.append(course)

    # Duplicates on device: same geometry identity (or same name +
    # distance when identity is unavailable, e.g. MTP listings).
    seen: dict[Any, int] = {}
    for idx, course in enumerate(courses):
        key = course["_identity"] or (
            re.sub(r"[^a-z0-9]+", " ", course["name"].lower()).strip(),
            course["distance_km"],
        )
        if key in seen:
            course["duplicate_on_device"] = True
            courses[seen[key]]["duplicate_on_device"] = True
        else:
            seen[key] = idx

    now = time.time()
    for course in courses:
        reasons = []
        if course["in_library"]:
            reasons.append("Already in My Trails")
        elif course["name_in_library"]:
            reasons.append("Name matches a My Trails trail")
        if course["duplicate_on_device"]:
            reasons.append("Duplicate on device")
        if course["mtime"] and now - course["mtime"] > 180 * 86400:
            reasons.append("Over 6 months old")
        course["stale_reasons"] = reasons
        course["stale_score"] = (
            (2 if course["in_library"] else 0)
            + (2 if course["duplicate_on_device"] else 0)
            + (1 if "Over 6 months old" in reasons else 0)
        )
        course.pop("_identity", None)

    limit, limit_source = course_limit_for_model(device_name, limit_override)
    return {
        "device_name": device_name,
        "target_dir": target_dir,
        "usb_devices": devices,
        "courses": courses,
        "count": len(courses),
        "capacity": capacity_status(len(courses), limit),
        "limit_source": limit_source,
        "limit_sources": LIMIT_SOURCES,
    }


def count_courses_at_target(
    target_dir: str, devices: list[dict[str, Any]] | None = None
) -> tuple[int, set[str], str]:
    """(course count, filenames, device name) for a send target.

    Best-effort: any failure returns count -1 (unknown) so a send is
    never blocked by the capacity check itself failing.
    """
    try:
        from app.devices import (
            _MTP_PREFIX,
            _scan_windows_mtp_trails,
            validate_device_target_dir,
        )

        target_dir = validate_device_target_dir(target_dir, devices=devices)

        if target_dir.startswith(_MTP_PREFIX):
            parts = target_dir[len(_MTP_PREFIX):].split("|")
            items = _scan_windows_mtp_trails(parts[0], parts[1])
            names = {str(i["filename"]).lower() for i in items
                     if str(i.get("folder") or "").lower() in COURSE_FOLDERS}
            return len(names), names, parts[0]
        target = Path(target_dir)
        # target is .../GARMIN/NewFiles (or GPX); courses also live
        # in the sibling Courses folder once the watch converts them.
        garmin_dir = target.parent if target.name.lower() in COURSE_FOLDERS else target
        names: set[str] = set()
        for folder in ("Courses", "NewFiles", "GPX"):
            directory = garmin_dir / folder
            if directory.is_dir():
                for fp in directory.iterdir():
                    if fp.is_file() and fp.suffix.lower() in COURSE_EXTS:
                        names.add(fp.name.lower())
        device_name = ""
        for device in devices or []:
            if str(device.get("target_dir") or "") == target_dir:
                device_name = str(device.get("name") or "")
        if not device_name:
            device_name = garmin_dir.parent.name or garmin_dir.name
        return len(names), names, device_name
    except Exception:
        return -1, set(), ""


def offload_courses(
    file_paths: list[str],
    *,
    confirm: bool,
    import_to_library: bool = True,
    settings: Any = None,
    _read_bytes=None,
    _ingest=None,
    _delete=None,
) -> list[dict[str, Any]]:
    """Backup -> import/verify -> delete, per file. See module doc.

    The underscore seams exist for tests (ordering + failure modes);
    production uses the validated device read/delete paths.
    """
    if not confirm:
        raise ValueError("Offload requires explicit confirmation")
    if not file_paths:
        raise ValueError("No courses selected")
    if len(file_paths) > 500:
        raise ValueError("Offload is limited to 500 courses at a time")

    from app.devices import delete_device_file, read_device_file_bytes
    from app.organizer import ingest_gpx_bytes
    from app.share import sanitize_share_filename

    read_bytes = _read_bytes or read_device_file_bytes
    delete_file = _delete or delete_device_file
    results: list[dict[str, Any]] = []
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    for file_path in file_paths:
        result: dict[str, Any] = {"file_path": file_path, "deleted": False}
        try:
            raw, orig_name = read_bytes(file_path)
            result["filename"] = orig_name
            digest = hashlib.sha256(raw).hexdigest()
            # 1-2. Verified computer backup before anything else.
            backup_path = (backups_dir() / stamp
                           / (sanitize_share_filename(orig_name) + ".bak"))
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            n = 2
            while backup_path.exists():
                backup_path = backup_path.with_name(
                    f"{sanitize_share_filename(orig_name)} ({n}).bak")
                n += 1
            backup_path.write_bytes(raw)
            if hashlib.sha256(backup_path.read_bytes()).hexdigest() != digest:
                raise ValueError("Backup verification failed; device file kept")
            result["backup_path"] = str(backup_path)
            # 3. Import to library (dedup = verified copy exists).
            if import_to_library:
                suffix = Path(orig_name).suffix.lower()
                if suffix == ".fit":
                    from app.devices import fit_bytes_to_gpx

                    gpx_bytes, fname = fit_bytes_to_gpx(
                        raw, fallback_name=orig_name)
                elif suffix == ".gpx":
                    gpx_bytes, fname = raw, orig_name
                else:
                    from app.formats import convert_any_to_gpx

                    gpx_bytes, fname = convert_any_to_gpx(raw, orig_name)
                ingest = _ingest or (
                    lambda **kw: ingest_gpx_bytes(settings=settings, **kw))
                res = ingest(
                    data=gpx_bytes,
                    original_filename=fname,
                    source="device-offload",
                    source_id=f"offload:{orig_name}:{digest[:12]}",
                    allow_spatial_duplicate=False,
                )
                status = res.status if hasattr(res, "status") else res.get("status")
                result["library_status"] = status
                _trail = (getattr(res, "trail", None)
                          or getattr(res, "duplicate_of", None)
                          or (res.get("trail") or res.get("duplicate_of")
                              if isinstance(res, dict) else None))
                if _trail and _trail.get("id"):
                    result["library_trail_id"] = _trail["id"]
                if not (status == "imported"
                        or str(status).startswith("duplicate")):
                    message = (res.message if hasattr(res, "message")
                               else res.get("message", ""))
                    raise ValueError(
                        f"Library import not verified ({status}: {message}); "
                        "device file kept")
            # 4. Only now delete from the device.
            delete_file(file_path)
            result["deleted"] = True
            result["status"] = "offloaded"
        except Exception as exc:
            result["status"] = "error"
            result["error"] = str(exc)
        results.append(result)
    return results
