from __future__ import annotations

import base64
import json
import os
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

_MTP_LOCK = threading.Lock()
_MTP_PREFIX = "mtp::"


def _run_mtp_ps(
    script: str,
    env_vars: dict[str, str] | None = None,
    timeout: float = 25.0,
) -> str:
    """Run a silent Windows PowerShell COM script against Shell.Application (MTP)."""
    if sys.platform != "win32":
        return ""
    env = os.environ.copy()
    if env_vars:
        env.update(env_vars)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    full_script = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n" + script
    encoded = base64.b64encode(full_script.encode("utf-16-le")).decode("ascii")
    with _MTP_LOCK:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            creationflags=creationflags,
        )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(err or f"MTP PowerShell failed (exit {proc.returncode})")
    return proc.stdout.strip()


def _detect_windows_mtp_garmin_devices() -> list[dict[str, Any]]:
    """Detect Garmin watches connected via Windows MTP (Fenix 6/7/8, Epix, Forerunner, etc.)."""
    if sys.platform != "win32":
        return []
    ps = r"""
$ErrorActionPreference = 'SilentlyContinue'
$sh = New-Object -ComObject Shell.Application
$pc = $sh.NameSpace(17)
$out = @()
foreach ($item in $pc.Items()) {
  $isGarmin = ($item.Path -match 'vid_091e') -or ($item.Name -match '(?i)garmin|fenix|fēnix|forerunner|epix|instinct|enduro|edge|etrex|gpsmap|tactix|marq|approach|inreach|venu|vivoactive')
  if (-not $isGarmin) { continue }
  $devFolder = $item.GetFolder
  if (-not $devFolder) { continue }
  foreach ($storage in $devFolder.Items()) {
    $sf = $storage.GetFolder
    if (-not $sf) { continue }
    foreach ($sub in $sf.Items()) {
      if ($sub.Name -ieq 'GARMIN' -and $sub.IsFolder) {
        $gf = $sub.GetFolder
        $hasNew = $false
        $hasGpx = $false
        if ($gf) {
          foreach ($g in $gf.Items()) {
            if ($g.Name -ieq 'NewFiles' -and $g.IsFolder) { $hasNew = $true }
            if ($g.Name -ieq 'GPX' -and $g.IsFolder) { $hasGpx = $true }
          }
        }
        $targetSub = if ($hasNew) { 'NewFiles' } elseif ($hasGpx) { 'GPX' } else { 'NewFiles' }
        $out += [PSCustomObject]@{
          name = [string]$item.Name
          storage = [string]$storage.Name
          garmin = [string]$sub.Name
          target = $targetSub
        }
        break
      }
    }
  }
}
if ($out.Count -eq 0) { Write-Output '[]' } else { Write-Output ($out | ConvertTo-Json -Compress -AsArray) }
"""
    # Note: Windows PowerShell 5.1 does not have ConvertTo-Json -AsArray, so handle single object too!
    ps = ps.replace("ConvertTo-Json -Compress -AsArray", "ConvertTo-Json -Compress")
    try:
        raw = _run_mtp_ps(ps, timeout=12.0)
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        devices: list[dict[str, Any]] = []
        for d in data:
            dev_name = str(d.get("name") or "Garmin Device")
            storage = str(d.get("storage") or "Primary")
            garmin = str(d.get("garmin") or "GARMIN")
            target_sub = str(d.get("target") or "NewFiles")
            target_id = f"{_MTP_PREFIX}{dev_name}|{storage}|{garmin}|{target_sub}"
            devices.append(
                {
                    "id": target_id,
                    "name": dev_name,
                    "drive": f"{_MTP_PREFIX}{dev_name}|{storage}",
                    "target_dir": target_id,
                    "mode": f"Garmin MTP ({target_sub})",
                    "transport": "mtp",
                }
            )
        return devices
    except Exception:
        return []


def _scan_windows_mtp_trails(dev_name: str, storage_name: str) -> list[dict[str, Any]]:
    """List .fit / .gpx / .tcx files on a Windows MTP Garmin watch."""
    if sys.platform != "win32":
        return []
    ps = r"""
$ErrorActionPreference = 'SilentlyContinue'
$targetDev = $env:FT_MTP_DEV
$targetStorage = $env:FT_MTP_STORAGE
$sh = New-Object -ComObject Shell.Application
$pc = $sh.NameSpace(17)
$dev = $pc.Items() | Where-Object { $_.Name -eq $targetDev } | Select-Object -First 1
if (-not $dev -or -not $dev.GetFolder) { Write-Output '[]'; exit 0 }
$st = $dev.GetFolder.Items() | Where-Object { $_.Name -eq $targetStorage } | Select-Object -First 1
if (-not $st -or -not $st.GetFolder) { Write-Output '[]'; exit 0 }
$garmin = $st.GetFolder.Items() | Where-Object { $_.Name -ieq 'GARMIN' -and $_.IsFolder } | Select-Object -First 1
if (-not $garmin -or -not $garmin.GetFolder) { Write-Output '[]'; exit 0 }

$wanted = @('Activity', 'Activities', 'Courses', 'GPX', 'NewFiles')
$out = @()
foreach ($sub in $garmin.GetFolder.Items()) {
  if (-not $sub.IsFolder) { continue }
  $matchedLabel = $wanted | Where-Object { $_ -ieq $sub.Name } | Select-Object -First 1
  if (-not $matchedLabel) { continue }
  $sf = $sub.GetFolder
  if (-not $sf) { continue }
  foreach ($f in $sf.Items()) {
    if ($f.IsFolder) { continue }
    $fname = [string]$f.Name
    if ($fname -notmatch '\.(fit|gpx|tcx)$') { continue }
    $sz = 0
    try {
      $epSz = $f.ExtendedProperty('System.Size')
      if ($null -ne $epSz) { $sz = [int64]$epSz } else { $sz = [int64]$f.Size }
    } catch {}
    $mstr = ''
    try {
      $epDm = $f.ExtendedProperty('System.DateModified')
      if ($null -ne $epDm) {
        $mstr = ([datetime]$epDm).ToString('o')
      } elseif ($f.ModifyDate) {
        $mstr = ([datetime]$f.ModifyDate).ToString('o')
      }
    } catch {}
    $out += [PSCustomObject]@{
      folder = [string]$sub.Name
      filename = $fname
      size = $sz
      mtime = $mstr
    }
  }
}
if ($out.Count -eq 0) { Write-Output '[]' } else { Write-Output ($out | ConvertTo-Json -Compress) }
"""
    raw = _run_mtp_ps(
        ps,
        env_vars={"FT_MTP_DEV": dev_name, "FT_MTP_STORAGE": storage_name},
        timeout=30.0,
    )
    if not raw:
        return []
    data = json.loads(raw)
    if isinstance(data, dict):
        data = [data]
    items: list[dict[str, Any]] = []
    for row in data:
        fname = str(row.get("filename") or "")
        folder = str(row.get("folder") or "")
        if not fname or not folder:
            continue
        p = Path(fname)
        mtime = 0.0
        mstr = str(row.get("mtime") or "")
        if mstr:
            try:
                mtime = datetime.fromisoformat(mstr.replace("Z", "+00:00")).timestamp()
            except Exception:
                mtime = 0.0
        size_b = float(row.get("size") or 0)
        items.append(
            {
                "device_name": dev_name,
                "folder": folder,
                "filename": fname,
                "name": p.stem,
                "ext": p.suffix.lower().lstrip("."),
                "size_kb": round(size_b / 1024.0, 1),
                "mtime": mtime,
                "file_path": f"{_MTP_PREFIX}{dev_name}|{storage_name}|GARMIN|{folder}|{fname}",
            }
        )
    return items


def _copy_to_windows_mtp(gpx_path: Path, mtp_target: str) -> Path:
    parts = mtp_target[len(_MTP_PREFIX):].split("|")
    if len(parts) < 4:
        raise ValueError(f"Invalid MTP target: {mtp_target}")
    dev_name, storage_name, garmin_name, sub_name = parts[0], parts[1], parts[2], parts[3]
    ps = r"""
$ErrorActionPreference = 'Stop'
$sh = New-Object -ComObject Shell.Application
$pc = $sh.NameSpace(17)
$dev = $pc.Items() | Where-Object { $_.Name -eq $env:FT_MTP_DEV } | Select-Object -First 1
if (-not $dev) { throw "Garmin MTP device '$($env:FT_MTP_DEV)' not found." }
$st = $dev.GetFolder.Items() | Where-Object { $_.Name -eq $env:FT_MTP_STORAGE } | Select-Object -First 1
if (-not $st) { throw "Storage '$($env:FT_MTP_STORAGE)' not found on device." }
$garmin = $st.GetFolder.Items() | Where-Object { $_.Name -ieq $env:FT_MTP_GARMIN -and $_.IsFolder } | Select-Object -First 1
if (-not $garmin) { throw "GARMIN folder not found on device." }
$dest = $garmin.GetFolder.Items() | Where-Object { $_.Name -ieq $env:FT_MTP_SUB -and $_.IsFolder } | Select-Object -First 1
if (-not $dest) { throw "Target folder '$($env:FT_MTP_SUB)' not found on device." }
$dest.GetFolder.CopyHere($env:FT_MTP_SRC, 0x14)
$fname = [System.IO.Path]::GetFileName($env:FT_MTP_SRC)
for ($i = 0; $i -lt 30; $i++) {
  Start-Sleep -Milliseconds 200
  $found = $dest.GetFolder.Items() | Where-Object { $_.Name -ieq $fname } | Select-Object -First 1
  if ($found) { break }
}
Write-Output 'OK'
"""
    _run_mtp_ps(
        ps,
        env_vars={
            "FT_MTP_DEV": dev_name,
            "FT_MTP_STORAGE": storage_name,
            "FT_MTP_GARMIN": garmin_name,
            "FT_MTP_SUB": sub_name,
            "FT_MTP_SRC": str(gpx_path.resolve()),
        },
        timeout=25.0,
    )
    return Path(f"{dev_name}/{storage_name}/{garmin_name}/{sub_name}/{gpx_path.name}")


def read_device_file_bytes(file_path_str: str) -> tuple[bytes, str]:
    """Read a trail file from either a standard filesystem path or a Windows MTP device."""
    if not file_path_str.startswith(_MTP_PREFIX):
        fp = Path(file_path_str)
        if not fp.exists() or not fp.is_file():
            raise FileNotFoundError(f"File not found on device: {fp.name}")
        return fp.read_bytes(), fp.name

    parts = file_path_str[len(_MTP_PREFIX):].split("|")
    if len(parts) < 5:
        raise ValueError(f"Invalid MTP file reference: {file_path_str}")
    dev_name, storage_name, garmin_name, folder_name, filename = (
        parts[0],
        parts[1],
        parts[2],
        parts[3],
        parts[4],
    )
    with tempfile.TemporaryDirectory(prefix="findtrails_mtp_") as tmpdir:
        ps = r"""
$ErrorActionPreference = 'Stop'
$sh = New-Object -ComObject Shell.Application
$pc = $sh.NameSpace(17)
$dev = $pc.Items() | Where-Object { $_.Name -eq $env:FT_MTP_DEV } | Select-Object -First 1
if (-not $dev) { throw "Device not found" }
$st = $dev.GetFolder.Items() | Where-Object { $_.Name -eq $env:FT_MTP_STORAGE } | Select-Object -First 1
if (-not $st) { throw "Storage not found" }
$garmin = $st.GetFolder.Items() | Where-Object { $_.Name -ieq $env:FT_MTP_GARMIN -and $_.IsFolder } | Select-Object -First 1
if (-not $garmin) { throw "GARMIN folder not found" }
$sub = $garmin.GetFolder.Items() | Where-Object { $_.Name -ieq $env:FT_MTP_SUB -and $_.IsFolder } | Select-Object -First 1
if (-not $sub) { throw "Subfolder not found" }
$fileItem = $sub.GetFolder.Items() | Where-Object { $_.Name -eq $env:FT_MTP_FILE } | Select-Object -First 1
if (-not $fileItem) { throw "File not found on device" }
$dst = $sh.NameSpace($env:FT_MTP_TMP)
$dst.CopyHere($fileItem, 0x14)
$outPath = Join-Path $env:FT_MTP_TMP $env:FT_MTP_FILE
for ($i = 0; $i -lt 75; $i++) {
  if (Test-Path -LiteralPath $outPath) {
    $sz1 = (Get-Item -LiteralPath $outPath).Length
    Start-Sleep -Milliseconds 150
    $sz2 = (Get-Item -LiteralPath $outPath).Length
    if ($sz1 -gt 0 -and $sz1 -eq $sz2) { break }
  } else {
    Start-Sleep -Milliseconds 150
  }
}
Write-Output 'OK'
"""
        _run_mtp_ps(
            ps,
            env_vars={
                "FT_MTP_DEV": dev_name,
                "FT_MTP_STORAGE": storage_name,
                "FT_MTP_GARMIN": garmin_name,
                "FT_MTP_SUB": folder_name,
                "FT_MTP_FILE": filename,
                "FT_MTP_TMP": tmpdir,
            },
            timeout=25.0,
        )
        out_fp = Path(tmpdir) / filename
        if not out_fp.exists():
            # Fallback: pick first file in tmpdir if MTP normalized extension casing
            cands = [p for p in Path(tmpdir).iterdir() if p.is_file()]
            if not cands:
                raise FileNotFoundError(f"Could not read '{filename}' from {dev_name}")
            out_fp = cands[0]
        return out_fp.read_bytes(), filename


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

    if sys.platform == "win32":
        devices.extend(_detect_windows_mtp_garmin_devices())

    return devices


def copy_gpx_to_device(gpx_path: Path, target_dir: str) -> Path:
    if target_dir.startswith(_MTP_PREFIX):
        return _copy_to_windows_mtp(gpx_path, target_dir)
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
    has_course = False
    has_session = False
    points: list[tuple[float, float, float | None, Any]] = []

    with fitdecode.FitReader(io.BytesIO(fit_bytes)) as reader:
        for frame in reader:
            if not isinstance(frame, fitdecode.FitDataMessage):
                continue
            if frame.name == "course":
                has_course = True
                if frame.has_field("name"):
                    val = frame.get_value("name")
                    if val and str(val).strip():
                        course_name = str(val).strip()
            elif frame.name == "session":
                has_session = True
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

    is_planned_course = has_course and not has_session

    ts_for_name = session_start or points[0][3]
    if course_name:
        final_name = course_name
    elif sport_name and ts_for_name is not None and hasattr(ts_for_name, "strftime"):
        final_name = f"{sport_name} {ts_for_name.strftime('%Y-%m-%d')}"
    else:
        final_name = Path(fallback_name).stem
    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (Garmin Course)" if is_planned_course else "FindTrails (Garmin Device Import)"
    gpx.name = final_name
    if not is_planned_course and points[0][3] is not None:
        gpx.time = points[0][3]

    trk = gpxpy.gpx.GPXTrack(name=final_name)
    if sport_name:
        trk.type = sport_name
    gpx.tracks.append(trk)
    seg = gpxpy.gpx.GPXTrackSegment()
    trk.segments.append(seg)
    for lat, lon, ele, ts in points:
        # Strip synthetic Virtual Partner timestamps from Garmin planned Courses
        seg.points.append(
            gpxpy.gpx.GPXTrackPoint(
                latitude=lat,
                longitude=lon,
                elevation=ele,
                time=None if is_planned_course else ts,
            )
        )

    return gpx.to_xml().encode("utf-8"), f"{final_name}.gpx"


def scan_device_trails(root_dir: str | None = None) -> dict[str, Any]:
    """
    Scan connected Garmin USB device(s) (or a custom folder) for existing .gpx and .fit trails.
    """
    devices = detect_usb_gps_devices()
    roots_to_scan: list[tuple[str, Path]] = []
    items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    if root_dir and root_dir.strip():
        custom = Path(root_dir.strip())
        if custom.exists() and custom.is_dir():
            roots_to_scan.append(("Custom Folder", custom))
    else:
        for d in devices:
            if str(d.get("drive", "")).startswith(_MTP_PREFIX):
                parts = d["drive"][len(_MTP_PREFIX):].split("|")
                if len(parts) >= 2:
                    items.extend(_scan_windows_mtp_trails(parts[0], parts[1]))
            else:
                roots_to_scan.append((d["name"], Path(d["drive"])))

    for dev_name, root in roots_to_scan:
        # Look in standard Garmin folders first, else scan custom folder directly
        subfolders: list[tuple[str, Path]] = []
        garmin_dir = (
            root / "GARMIN"
            if (root / "GARMIN").exists()
            else (
                root / "Garmin"
                if (root / "Garmin").exists()
                else (root if (root.name.lower() == "garmin" or (root / "Courses").is_dir() or (root / "NewFiles").is_dir()) else None)
            )
        )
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
