from __future__ import annotations

import shutil
import string
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def _read_garmin_device_name(garmin_dir: Path) -> str:
    xml_path = garmin_dir / "GarminDevice.xml"
    if not xml_path.exists():
        return "Garmin Device"
    try:
        tree = ET.parse(str(xml_path))
        root = tree.getroot()
        for elem in root.iter():
            tag = elem.tag.split("}")[-1]
            if tag == "Description" and elem.text and elem.text.strip():
                return elem.text.strip()
    except Exception:
        pass
    return "Garmin Device"


def detect_usb_gps_devices() -> list[dict[str, Any]]:
    """Detect mounted USB GPS devices (Garmin Fenix / Forerunner / Edge / eTrex / etc.)."""
    devices: list[dict[str, Any]] = []
    candidate_roots: list[Path] = []

    if sys.platform == "win32":
        import ctypes

        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        DRIVE_REMOVABLE = 2
        for idx, letter in enumerate(string.ascii_uppercase):
            if not (bitmask & (1 << idx)):
                continue
            if letter in ("A", "B", "C"):
                continue
            drive_str = f"{letter}:\\"
            # Only probe removable USB drives (avoids hanging on disconnected network shares)
            dtype = ctypes.windll.kernel32.GetDriveTypeW(drive_str)
            if dtype == DRIVE_REMOVABLE:
                candidate_roots.append(Path(drive_str))
    elif sys.platform == "darwin":
        vols = Path("/Volumes")
        if vols.exists():
            try:
                for p in vols.iterdir():
                    try:
                        if p.is_dir():
                            candidate_roots.append(p)
                    except OSError:
                        continue
            except OSError:
                pass
    else:
        for base in (Path("/media"), Path("/run/media"), Path("/mnt")):
            if base.exists():
                try:
                    for child in base.rglob("*"):
                        try:
                            if child.is_dir() and (child / "GARMIN").exists():
                                candidate_roots.append(child)
                        except OSError:
                            continue
                except OSError:
                    pass

    for root in candidate_roots:
        for garmin_name in ("GARMIN", "Garmin"):
            garmin_dir = root / garmin_name
            try:
                if not garmin_dir.exists() or not garmin_dir.is_dir():
                    continue
            except OSError:
                continue

            new_files = garmin_dir / "NewFiles"
            gpx_dir = garmin_dir / "GPX"
            if new_files.exists():
                target = new_files
                mode = "Garmin Courses (NewFiles)"
            elif gpx_dir.exists():
                target = gpx_dir
                mode = "Garmin GPX"
            else:
                target = new_files
                mode = "Garmin Courses (NewFiles)"

            name = _read_garmin_device_name(garmin_dir)
            devices.append(
                {
                    "id": str(target),
                    "name": name,
                    "drive": str(root),
                    "target_dir": str(target),
                    "mode": mode,
                }
            )
            break

    return devices


def copy_gpx_to_device(gpx_path: Path, target_dir: str) -> Path:
    dest_dir = Path(target_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / gpx_path.name
    shutil.copy2(str(gpx_path), str(dest_file))
    return dest_file


_SEMICIRCLE_TO_DEG = 180.0 / (2**31)


def fit_bytes_to_gpx(fit_bytes: bytes, fallback_name: str = "Garmin Course") -> tuple[bytes, str]:
    """Convert a Garmin .fit Course or Activity file into valid GPX 1.1 bytes."""
    import io
    import fitdecode
    import gpxpy.gpx

    course_name = ""
    sport_name = ""
    session_start = None
    points: list[tuple[float, float, float | None, Any]] = []

    with fitdecode.FitReader(io.BytesIO(fit_bytes)) as reader:
        for frame in reader:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            if frame.name == "course" and frame.has_field("name"):
                val = frame.get_value("name")
                if val and str(val).strip():
                    course_name = str(val).strip()
            elif frame.name == "session":
                if not sport_name and frame.has_field("sport"):
                    sp = frame.get_value("sport")
                    if sp and str(sp).strip().lower() not in ("generic", "none"):
                        sport_name = str(sp).replace("_", " ").strip().title()
                if session_start is None and frame.has_field("start_time"):
                    session_start = frame.get_value("start_time")
            elif frame.name == "record":
                lat_raw = frame.get_value("position_lat") if frame.has_field("position_lat") else None
                lon_raw = frame.get_value("position_long") if frame.has_field("position_long") else None
                if lat_raw is None or lon_raw is None:
                    continue
                lat = float(lat_raw) * _SEMICIRCLE_TO_DEG
                lon = float(lon_raw) * _SEMICIRCLE_TO_DEG
                ele = None
                if frame.has_field("enhanced_altitude") and frame.get_value("enhanced_altitude") is not None:
                    ele = float(frame.get_value("enhanced_altitude"))
                elif frame.has_field("altitude") and frame.get_value("altitude") is not None:
                    ele = float(frame.get_value("altitude"))
                ts = frame.get_value("timestamp") if frame.has_field("timestamp") else None
                points.append((lat, lon, ele, ts))

    if len(points) < 2:
        raise ValueError("FIT file contains fewer than 2 GPS track points.")

    ts_for_name = session_start or points[0][3]
    if course_name:
        final_name = course_name
    elif sport_name and ts_for_name is not None and hasattr(ts_for_name, "strftime"):
        final_name = f"{sport_name} {ts_for_name.strftime('%Y-%m-%d')}"
    else:
        final_name = Path(fallback_name).stem
    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (Garmin Device Import)"
    gpx.name = final_name
    if points[0][3] is not None:
        gpx.time = points[0][3]

    trk = gpxpy.gpx.GPXTrack(name=final_name)
    gpx.tracks.append(trk)
    seg = gpxpy.gpx.GPXTrackSegment()
    trk.segments.append(seg)
    for lat, lon, ele, ts in points:
        seg.points.append(
            gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon, elevation=ele, time=ts)
        )

    return gpx.to_xml().encode("utf-8"), f"{final_name}.gpx"


def scan_device_trails(root_dir: str | None = None) -> dict[str, Any]:
    """
    Scan connected Garmin USB device(s) (or a custom folder) for existing .gpx and .fit trails.
    """
    devices = detect_usb_gps_devices()
    roots_to_scan: list[tuple[str, Path]] = []

    if root_dir and root_dir.strip():
        custom = Path(root_dir.strip())
        if custom.exists() and custom.is_dir():
            roots_to_scan.append(("Custom Folder", custom))
    else:
        for d in devices:
            roots_to_scan.append((d["name"], Path(d["drive"])))

    items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    for dev_name, root in roots_to_scan:
        # Look in standard Garmin folders first, else scan custom folder directly
        subfolders: list[tuple[str, Path]] = []
        garmin_dir = root / "GARMIN" if (root / "GARMIN").exists() else (root / "Garmin" if (root / "Garmin").exists() else None)
        if garmin_dir and garmin_dir.is_dir():
            for label, sub in (
                ("Activity", garmin_dir / "Activity"),
                ("Activities", garmin_dir / "Activities"),
                ("Courses", garmin_dir / "Courses"),
                ("GPX", garmin_dir / "GPX"),
                ("NewFiles", garmin_dir / "NewFiles"),
            ):
                if sub.exists() and sub.is_dir():
                    subfolders.append((label, sub))
        else:
            subfolders.append(("Folder", root))

        for folder_label, folder in subfolders:
            for ext in ("*.gpx", "*.fit", "*.tcx"):
                for fp in folder.glob(ext):
                    if not fp.is_file():
                        continue
                    key = str(fp.resolve())
                    if key in seen_paths:
                        continue
                    seen_paths.add(key)
                    st = fp.stat()
                    items.append(
                        {
                            "device_name": dev_name,
                            "folder": folder_label,
                            "filename": fp.name,
                            "name": fp.stem,
                            "ext": fp.suffix.lower().lstrip("."),
                            "size_kb": round(st.st_size / 1024.0, 1),
                            "mtime": st.st_mtime,
                            "file_path": key,
                        }
                    )

    items.sort(key=lambda x: (x["device_name"].lower(), x["folder"].lower(), -(x.get("mtime") or 0), x["name"].lower()))
    return {"usb_devices": devices, "count": len(items), "trails": items}
