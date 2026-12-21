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
            candidate_roots.extend(p for p in vols.iterdir() if p.is_dir())
    else:
        for base in (Path("/media"), Path("/run/media"), Path("/mnt")):
            if base.exists():
                for child in base.rglob("*"):
                    if child.is_dir() and (child / "GARMIN").exists():
                        candidate_roots.append(child)

    for root in candidate_roots:
        for garmin_name in ("GARMIN", "Garmin"):
            garmin_dir = root / garmin_name
            if not garmin_dir.exists() or not garmin_dir.is_dir():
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
