"""Device Navigator (#17): two-pane live device management.

Left pane = FindTrails library, right pane = live device contents
(courses + activities) with a stats header. This module is the
read model + the delete safety flow; transfers reuse the existing
validated send/import/offload paths.

Delete safety, per item, never reordered:
1. exact local check — SHA-256 of the device file vs library files,
   or geometry identity (start/end/distance) vs library trails;
2. if no exact local copy and the user did not agree to copy first,
   the item is reported ``needs_copy`` and NOT deleted;
3. if copy-first was agreed, the existing offload order runs
   (verified backup -> library import -> delete);
4. if an exact local copy already exists, delete from device.
Any failure leaves the device file untouched.
"""
from __future__ import annotations

import hashlib
import shutil
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OPENMTP_URL = "https://openmtp.ganeshrvel.com/"
ACTIVITY_FOLDERS = {"activity", "activities", "monitor", "sports", "workouts"}

# (path, mtime_ns, size) -> sha256, so repeated exact checks over a
# large library do not re-hash every file each time.
_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def _file_sha256(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _HASH_CACHE.get(key)
    if cached:
        return cached
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
    if len(_HASH_CACHE) > 5000:
        _HASH_CACHE.clear()
    _HASH_CACHE[key] = digest
    return digest


def platform_guidance(platform: str | None = None) -> dict[str, Any]:
    """Plain-language no-device guidance per OS (casual-user wording)."""
    plat = platform or sys.platform
    if plat == "darwin":
        return {
            "platform": "macos",
            "title": "No Garmin found",
            "text": (
                "Your watch won't show up on a Mac by itself. Install the "
                "free OpenMTP app, open it with the watch plugged in "
                "(quit Garmin Express first), then come back and choose "
                "the watch folder here. Or send wirelessly via Garmin "
                "Connect."
            ),
            "openmtp_url": OPENMTP_URL,
            "show_openmtp": True,
            "show_choose_folder": True,
        }
    if plat == "win32":
        return {
            "platform": "windows",
            "title": "No Garmin found",
            "text": (
                "Plug in your watch with its USB cable, unlock it if it "
                "asks, then click Refresh. If Garmin Express is open and "
                "grabbing the watch, quit it and refresh again."
            ),
            "openmtp_url": "",
            "show_openmtp": False,
            "show_choose_folder": True,
        }
    return {
        "platform": "other",
        "title": "No Garmin found",
        "text": (
            "Plug in your watch so it mounts as a drive, then click "
            "Refresh — or choose its Garmin folder here."
        ),
        "openmtp_url": "",
        "show_openmtp": False,
        "show_choose_folder": True,
    }


def _device_versions(root: Path | None) -> dict[str, str]:
    """Readable versions from GarminDevice.xml (best effort)."""
    versions: dict[str, str] = {}
    if root is None:
        return versions
    for garmin in (root / "GARMIN", root / "Garmin", root):
        xml_path = garmin / "GarminDevice.xml"
        if not xml_path.is_file():
            continue
        try:
            from app.security import reject_xml_entities

            raw = xml_path.read_bytes()
            if len(raw) > 2 * 1024 * 1024:
                return versions
            reject_xml_entities(raw)
            tree = ET.fromstring(raw)
        except Exception:
            return versions
        wanted = {
            "Description": "model",
            "SoftwareVersion": "software",
            "UnitId": "unit_id",
            "PartNumber": "part_number",
        }
        for elem in tree.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag in wanted and elem.text and elem.text.strip():
                versions.setdefault(wanted[tag], elem.text.strip())
        # Version elements often carry attributes instead of text.
        for elem in tree.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag.lower().endswith("version") and elem.attrib:
                label = tag[:-7].strip("_- ") or "Software"
                value = ".".join(
                    str(elem.attrib[k]) for k in sorted(elem.attrib)
                    if k.lower() in ("major", "minor", "build"))
                if value:
                    versions.setdefault(label.lower(), value)
        break
    return versions


def _storage(root: Path | None) -> dict[str, Any]:
    if root is None:
        return {"free_bytes": None, "total_bytes": None, "used_bytes": None}
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return {"free_bytes": None, "total_bytes": None, "used_bytes": None}
    return {
        "free_bytes": usage.free,
        "total_bytes": usage.total,
        "used_bytes": usage.used,
    }


def _library_index(library_trails: list[dict[str, Any]]) -> dict[str, Any]:
    from app.devices import trail_identity_key

    by_sha: dict[str, dict[str, Any]] = {}
    by_identity: dict[tuple, dict[str, Any]] = {}
    for trail in library_trails:
        fp = trail.get("file_path") or ""
        if fp:
            digest = _file_sha256(Path(fp))
            if digest:
                by_sha.setdefault(digest, trail)
        try:
            key = trail_identity_key(
                trail["start_lat"], trail["start_lon"],
                trail["end_lat"], trail["end_lon"],
                trail.get("distance_km") or 0.0)
            by_identity.setdefault(key, trail)
        except Exception:
            pass
    return {"by_sha": by_sha, "by_identity": by_identity}


def exact_local_match(
    raw: bytes,
    filename: str,
    index: dict[str, Any],
) -> dict[str, Any]:
    """Exact file (SHA) or exact trail (geometry identity) in library?"""
    digest = hashlib.sha256(raw).hexdigest()
    trail = index["by_sha"].get(digest)
    if trail is not None:
        return {"exact": True, "kind": "file", "sha256": digest,
                "library_trail_id": trail.get("id"),
                "library_name": trail.get("name")}
    try:
        from app.device_courses import parse_course_bytes

        info = parse_course_bytes(raw, filename)
        identity = info.get("_identity")
    except Exception:
        identity = None
    if identity is not None:
        trail = index["by_identity"].get(identity)
        if trail is not None:
            return {"exact": True, "kind": "trail", "sha256": digest,
                    "library_trail_id": trail.get("id"),
                    "library_name": trail.get("name")}
    return {"exact": False, "kind": None, "sha256": digest,
            "library_trail_id": None, "library_name": None}


def navigator_state(
    root_dir: str | None = None,
    limit_override: int = 0,
    library_trails: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Full two-pane state: library left, device right, stats header."""
    from app.device_courses import list_device_courses
    from app.devices import scan_device_trails

    library_trails = library_trails or []
    courses_out = list_device_courses(
        root_dir=root_dir, limit_override=limit_override,
        library_trails=library_trails)
    scan = scan_device_trails(root_dir=root_dir)
    devices = scan.get("usb_devices") or courses_out.get("usb_devices") or []

    activities = []
    for item in scan.get("trails") or []:
        if str(item.get("folder") or "").lower() in ACTIVITY_FOLDERS:
            act_name = item.get("name")
            fp = str(item.get("file_path") or "")
            if fp and not fp.startswith("mtp::"):
                try:
                    from app.device_courses import parse_course_bytes

                    act_name = parse_course_bytes(
                        Path(fp).read_bytes(),
                        item.get("filename") or "")["name"]
                except Exception:
                    pass
            activities.append({
                "file_path": item.get("file_path"),
                "filename": item.get("filename"),
                "name": act_name or Path(
                    item.get("filename") or "").stem,
                "folder": item.get("folder"),
                "size_kb": item.get("size_kb"),
                "size_bytes": item.get("size_bytes"),
                "mtime": item.get("mtime") or 0,
                "kind": "activity",
            })
    courses = [{**c, "kind": "course"}
               for c in courses_out.get("courses") or []]

    # Filesystem root for versions/storage (None for MTP: not readable
    # without downloading, reported honestly as unknown).
    root: Path | None = None
    if root_dir and root_dir.strip():
        from app.devices import confirm_device_root

        root = confirm_device_root(root_dir)
    elif devices and not str(devices[0].get("drive") or "").startswith("mtp::"):
        drive = devices[0].get("drive")
        if drive:
            root = Path(str(drive))
    if root is not None and not root.exists():
        root = None

    capacity = courses_out.get("capacity") or {}
    limit = capacity.get("limit")
    versions_for_limit = _device_versions(root)
    if limit is None and versions_for_limit.get("model"):
        from app.device_courses import capacity_status, course_limit_for_model

        limit, _src = course_limit_for_model(
            versions_for_limit["model"], limit_override)
        if limit is not None:
            capacity = capacity_status(len(courses), limit)
    count = len(courses)
    versions = _device_versions(root)
    storage = _storage(root)
    # Activities share the device storage pool (no separate activity
    # allocation on e.g. fenix 6 Pro). Report their total size always
    # (per-file sizes are known even over MTP) and their percent of
    # total device storage only when the total is actually known
    # (mounted/custom folder) — never guessed over MTP.
    def _act_bytes(a: dict[str, Any]) -> int | None:
        if a.get("size_bytes"):
            return int(a["size_bytes"])
        if a.get("size_kb"):
            return int(round(float(a["size_kb"]) * 1024))
        return None

    activity_sizes = [_act_bytes(a) for a in activities]
    activity_bytes = (
        sum(s for s in activity_sizes if s is not None)
        if activities and all(s is not None for s in activity_sizes)
        else (0 if not activities else None))
    total_bytes = storage.get("total_bytes")
    activity_percent = (
        round(100.0 * activity_bytes / total_bytes, 3)
        if activity_bytes is not None and total_bytes else None)
    stats = {
        "device_name": versions.get("model")
        or courses_out.get("device_name") or "Garmin Device",
        "connected": bool(devices) or bool(root_dir and root_dir.strip()),
        "versions": versions,
        "trail_count": count,
        "trail_limit": limit,
        "trail_percent": (round(100.0 * count / limit, 1)
                          if limit else None),
        "activity_count": len(activities),
        "activity_bytes": activity_bytes,
        "activity_storage_percent": activity_percent,
        "storage": storage,
        "capacity": capacity,
        "limit_source": courses_out.get("limit_source") or "",
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        from app.device_groups import list_groups, memberships
        groups = list_groups()
        group_map = memberships()
    except Exception:
        groups, group_map = [], {}
    on_device_ids = {c["library_trail_id"] for c in courses
                     if c.get("in_library") and c.get("library_trail_id")}
    try:
        from app.device_groups import annotate_on_device
        groups = annotate_on_device(groups, on_device_ids)
    except Exception:
        pass
    library = []
    for trail in library_trails:
        fp = trail.get("file_path") or ""
        library.append({
            "id": trail.get("id"),
            "name": trail.get("name") or Path(fp).stem,
            "filename": Path(fp).name if fp else "",
            "distance_km": trail.get("distance_km"),
            "elevation_gain_m": trail.get("elevation_gain_m"),
            "route_type": trail.get("route_type") or "",
            "difficulty": trail.get("difficulty") or "",
            "activities": trail.get("activities") or [],
            "user_rating": trail.get("user_rating"),
            "is_custom": bool(trail.get("is_custom")),
            "notes": trail.get("notes") or "",
            "country": trail.get("country") or "",
            "state": trail.get("state") or "",
            "created_at": trail.get("created_at"),
            "source": trail.get("source") or "",
            "on_device": trail.get("id") in on_device_ids,
            "groups": group_map.get(str(trail.get("id")), []),
        })
    library.sort(key=lambda t: str(t["name"]).lower())

    return {
        "stats": stats,
        "library": library,
        "courses": courses,
        "activities": activities,
        "target_dir": courses_out.get("target_dir") or "",
        "usb_devices": devices,
        "guidance": None if stats["connected"] else platform_guidance(),
        "groups": groups,
    }


def delete_check(
    file_paths: list[str],
    library_trails: list[dict[str, Any]] | None = None,
    _read_bytes=None,
) -> list[dict[str, Any]]:
    """Per-item exact-local verdict; deletes nothing."""
    from app.devices import read_device_file_bytes

    read_bytes = _read_bytes or read_device_file_bytes
    index = _library_index(library_trails or [])
    results = []
    for file_path in file_paths:
        result: dict[str, Any] = {"file_path": file_path, "exact": False}
        try:
            raw, orig_name = read_bytes(file_path)
            result["filename"] = orig_name
            result.update(exact_local_match(raw, orig_name, index))
        except Exception as exc:
            result["error"] = str(exc)
        results.append(result)
    return results


def delete_device_items(
    file_paths: list[str],
    *,
    confirm: bool,
    copy_first_if_missing: bool,
    library_trails: list[dict[str, Any]] | None = None,
    settings: Any = None,
    _read_bytes=None,
    _delete=None,
    _offload=None,
) -> list[dict[str, Any]]:
    """Copy-first delete. See module doc for the safety order."""
    if not confirm:
        raise ValueError("Delete requires explicit confirmation")
    if not file_paths:
        raise ValueError("No device items selected")
    if len(file_paths) > 500:
        raise ValueError("Delete is limited to 500 items at a time")

    from app.device_courses import offload_courses
    from app.devices import delete_device_file, read_device_file_bytes

    read_bytes = _read_bytes or read_device_file_bytes
    delete_file = _delete or delete_device_file
    index = _library_index(library_trails or [])
    results: list[dict[str, Any]] = []
    for file_path in file_paths:
        result: dict[str, Any] = {"file_path": file_path, "deleted": False}
        try:
            raw, orig_name = read_bytes(file_path)
            result["filename"] = orig_name
            match = exact_local_match(raw, orig_name, index)
            result["exact_local"] = match["exact"]
            result["exact_kind"] = match["kind"]
            result["library_trail_id"] = match.get("library_trail_id")
            if match["exact"]:
                delete_file(file_path)
                result["deleted"] = True
                result["status"] = "deleted_exact_local_copy_exists"
            elif not copy_first_if_missing:
                result["status"] = "needs_copy"
            else:
                offload = _offload or (
                    lambda paths: offload_courses(
                        paths, confirm=True, import_to_library=True,
                        settings=settings))
                out = offload([file_path])
                first = out[0] if out else {}
                result.update({k: first.get(k) for k in
                               ("backup_path", "library_status", "error",
                                "library_trail_id")
                               if first.get(k) is not None})
                result["deleted"] = bool(first.get("deleted"))
                result["status"] = ("copied_then_deleted"
                                    if result["deleted"] else "error")
                if not result["deleted"] and not result.get("error"):
                    result["error"] = "Copy to FindTrails was not verified; device file kept"
        except Exception as exc:
            result["status"] = "error"
            result["error"] = str(exc)
        results.append(result)
    return results
