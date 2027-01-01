from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import math
import os
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from app.bounded_cache import BoundedTTLCache

# One MTP session at a time, across every operation (detect, scan,
# read, copy, delete): a Garmin watch tolerates a single MTP session,
# and interleaved Shell/WPD operations from concurrent API requests
# can hang the watch. RLock so a whole operation (e.g. .bak rotation
# + copy) can hold the session while its steps re-enter.
_MTP_LOCK = threading.RLock()
_MTP_PREFIX = "mtp::"
# A queued operation waits at most this long for the session instead
# of piling up behind a hung one forever.
MTP_SESSION_TIMEOUT_SECONDS = 90.0
# After a timed-out operation the watch gets a brief settle period
# inside the lock before the next operation touches it.
MTP_TIMEOUT_SETTLE_SECONDS = 2.0

# Device detection is expensive on Windows (a PowerShell COM subprocess for
# MTP, serialized by _MTP_LOCK), so results are cached briefly. Validation
# of many files in one operation must never re-detect per file: callers
# either pass one snapshot or hit this TTL cache. Explicit dialog
# open/rescan passes force_refresh=True. The cache only ever returns what
# a fresh detection returned moments ago, so it cannot widen access;
# after expiry the next call re-detects, and a device unplugged mid-op
# fails on the actual file operation.
DETECTION_TTL_SECONDS = 15.0
_DETECTION_CACHE: dict[str, Any] = {"at": 0.0, "devices": None}
_DETECTION_LOCK = threading.Lock()

# Geometry-identity cache for sync-plan, keyed by (path, mtime_ns, size):
# a changed file is a different key, so stale identity is impossible.
_IDENTITY_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=2000, ttl_seconds=None)
MAX_DEVICE_BACKUPS = 3


@contextmanager
def _mtp_session(op: str):
    """Hold the single MTP session for a whole operation.

    No concurrent device operations: a second caller queues, but only
    up to MTP_SESSION_TIMEOUT_SECONDS — then it fails with a clear
    reason instead of hanging behind a stuck session.
    """
    if not _MTP_LOCK.acquire(timeout=MTP_SESSION_TIMEOUT_SECONDS):
        raise RuntimeError(
            f"MTP {op} not started: another device operation has held "
            f"the watch session for over "
            f"{int(MTP_SESSION_TIMEOUT_SECONDS)}s. Wait for it to finish, "
            "or unplug/replug the watch if it is stuck.")
    try:
        yield
    finally:
        _MTP_LOCK.release()


# COM handles are released explicitly in a finally: a lingering
# Shell.Application reference keeps the MTP session open on the watch.
_MTP_PS_CLEANUP = r"""
} finally {
  if ($sh) {
    try { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($sh) } catch {}
    $sh = $null
  }
  [GC]::Collect()
  [GC]::WaitForPendingFinalizers()
}
"""


def _run_mtp_ps(
    script: str,
    env_vars: dict[str, str] | None = None,
    timeout: float = 25.0,
    op: str = "device operation",
) -> str:
    """Run a silent Windows PowerShell COM script against Shell.Application (MTP).

    Serialized on the single MTP session; on timeout the PowerShell
    process is killed (closing its COM handles/session), the watch
    gets a settle period, and a clear error surfaces.
    """
    if sys.platform != "win32":
        return ""
    env = os.environ.copy()
    if env_vars:
        env.update(env_vars)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    full_script = ("[Console]::OutputEncoding = "
                   "[System.Text.Encoding]::UTF8\n$sh = $null\ntry {\n"
                   + script.replace("exit 0", "return")
                   + _MTP_PS_CLEANUP)
    encoded = base64.b64encode(full_script.encode("utf-16-le")).decode("ascii")
    with _mtp_session(op):
        proc = subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creationflags,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            time.sleep(MTP_TIMEOUT_SETTLE_SECONDS)
            raise RuntimeError(
                f"MTP {op} timed out after {int(timeout)}s and was "
                "stopped so the watch session could close. If the "
                "watch stays busy, unplug and replug it, then retry.")
    if proc.returncode != 0:
        err = (stderr or stdout or "").strip()
        raise RuntimeError(err or f"MTP PowerShell failed (exit {proc.returncode})")
    return (stdout or "").strip()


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
        raw = _run_mtp_ps(ps, timeout=12.0, op="device detection")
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
        timeout=30.0, op="device scan",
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
                "size_bytes": int(size_b),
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
$fname0 = [System.IO.Path]::GetFileName($env:FT_MTP_SRC)
$existing = $dest.GetFolder.Items() | Where-Object { $_.Name -ieq $fname0 } | Select-Object -First 1
if ($existing) {
  # Rotate backups, keeping the newest 3 (.bak, .bak2, .bak3); never
  # silently overwrite the device copy itself.
  $items = $dest.GetFolder.Items()
  $bak3 = $items | Where-Object { $_.Name -ieq ($fname0 + '.bak3') } | Select-Object -First 1
  $bak2 = $items | Where-Object { $_.Name -ieq ($fname0 + '.bak2') } | Select-Object -First 1
  if ($bak2) { $bak2.Name = $fname0 + '.bak3' }
  $bak1 = $items | Where-Object { $_.Name -ieq ($fname0 + '.bak') } | Select-Object -First 1
  if ($bak1) { $bak1.Name = $fname0 + '.bak2' }
  $existing.Name = $fname0 + '.bak'
}
$dest.GetFolder.CopyHere($env:FT_MTP_SRC, 0x14)
$fname = [System.IO.Path]::GetFileName($env:FT_MTP_SRC)
for ($i = 0; $i -lt 30; $i++) {
  Start-Sleep -Milliseconds 200
  $found = $dest.GetFolder.Items() | Where-Object { $_.Name -ieq $fname } | Select-Object -First 1
  if ($found) { break }
}
if (-not $found) { throw "Copy did not appear on device as '$fname' in '$($env:FT_MTP_SUB)' — the device may have rejected or renamed it." }
Write-Output 'OK'
"""
    # One session for .bak rotation + copy: no scan/send/delete may
    # interleave mid-copy and hang the watch.
    with _mtp_session("copy to device"):
        # Rotate .bak3 away via WPD (no Explorer confirmation popup);
        # a missing .bak3 is fine, other failures surface.
        try:
            _wpd_delete_mtp(dev_name, storage_name, garmin_name, sub_name,
                            gpx_path.name + ".bak3")
        except RuntimeError as exc:
            if "not found" not in str(exc).lower():
                raise
        _run_mtp_ps(
            ps,
            env_vars={
                "FT_MTP_DEV": dev_name,
                "FT_MTP_STORAGE": storage_name,
                "FT_MTP_GARMIN": garmin_name,
                "FT_MTP_SUB": sub_name,
                "FT_MTP_SRC": str(gpx_path.resolve()),
            },
            timeout=25.0, op="copy to device",
        )
    return Path(f"{dev_name}/{storage_name}/{garmin_name}/{sub_name}/{gpx_path.name}")



# ---------------------------------------------------------------------------
# Device path trust boundary.
#
# Filesystem device access is restricted to (a) detected Garmin device
# mounts and (b) folders the user explicitly typed into the device-sync
# dialog and scanned ("confirmed" roots, remembered for this server run).
# Arbitrary paths in import/send requests are rejected, as is traversal
# outside those roots. Overwrites never happen silently: an identical file
# is left as-is and a differing same-named file is backed up first.
# ---------------------------------------------------------------------------

_CONFIRMED_ROOTS: set[Path] = set()
_CONFIRMED_LOCK = threading.Lock()
_DEVICE_FILE_EXTS = {".gpx", ".fit", ".tcx"}
_MTP_FOLDERS = {"activity", "activities", "courses", "gpx", "newfiles"}
MAX_DEVICE_FILE_BYTES = 50 * 1024 * 1024


def confirm_device_root(root_dir: str) -> Path:
    """Register a user-typed custom device folder after sanity checks."""
    root = Path(root_dir.strip()).expanduser()
    if not root.exists() or not root.is_dir():
        raise ValueError(f"Folder not found: {root_dir}")
    resolved = root.resolve()
    if resolved.parent == resolved:
        raise ValueError("Please choose a specific Garmin/GPX folder, not a whole drive root.")
    if resolved == Path.home().resolve():
        raise ValueError("Please choose a specific Garmin/GPX folder, not your home folder.")
    with _CONFIRMED_LOCK:
        _CONFIRMED_ROOTS.add(resolved)
    return resolved


def _confirmed_roots() -> list[Path]:
    with _CONFIRMED_LOCK:
        return sorted(_CONFIRMED_ROOTS)


def _detected_fs_roots(devices: list[dict[str, Any]] | None = None) -> list[Path]:
    roots: list[Path] = []
    for d in detect_usb_gps_devices() if devices is None else devices:
        drive = str(d.get("drive") or "")
        if drive and not drive.startswith(_MTP_PREFIX):
            try:
                roots.append(Path(drive).resolve())
            except OSError:
                pass
    return roots


def _allowed_fs_roots(devices: list[dict[str, Any]] | None = None) -> list[Path]:
    return _detected_fs_roots(devices) + _confirmed_roots()


def _is_within(path: Path, roots: list[Path]) -> bool:
    for root in roots:
        try:
            path.resolve().relative_to(root)
            return True
        except (ValueError, OSError):
            continue
    return False


def validate_device_file_path(
    file_path_str: str, devices: list[dict[str, Any]] | None = None
) -> Path:
    """A filesystem device-import path must live under an allowed root.

    User-confirmed custom roots are checked first so a typed-folder flow
    never triggers device detection (a PowerShell subprocess on Windows);
    detected mounts are the fallback. The allowed set is unchanged.
    """
    fp = Path(file_path_str)
    if fp.suffix.lower() not in _DEVICE_FILE_EXTS:
        raise ValueError(f"Only .gpx/.fit/.tcx device files can be imported: {fp.name}")
    if not fp.exists() or not fp.is_file():
        raise FileNotFoundError(f"File not found on device: {fp.name}")
    if not _is_within(fp, _confirmed_roots()) and not _is_within(
        fp, _detected_fs_roots(devices)
    ):
        raise PermissionError(
            "That file is not on a detected Garmin device or in a folder you "
            "scanned in the device dialog. Scan the folder first, then import."
        )
    if fp.stat().st_size > MAX_DEVICE_FILE_BYTES:
        raise ValueError(f"Device file is too large to import: {fp.name}")
    return fp


def validate_device_target_dir(
    target_dir: str, devices: list[dict[str, Any]] | None = None
) -> str:
    """A send target must be a detected device target or inside a confirmed root.

    Confirmed custom roots are checked before detection so typed-folder
    sends never spawn device detection; the allowed set is unchanged.
    """
    if target_dir.startswith(_MTP_PREFIX):
        parts = target_dir[len(_MTP_PREFIX):].split("|")
        if len(parts) < 4 or parts[3].lower() not in _MTP_FOLDERS:
            raise ValueError("Invalid Garmin MTP target folder.")
        detected = {
            str(d.get("target_dir"))
            for d in (detect_usb_gps_devices() if devices is None else devices)
            if str(d.get("target_dir", "")).startswith(_MTP_PREFIX)
        }
        if target_dir not in detected:
            raise PermissionError(
                "That MTP target is not a currently detected Garmin device."
            )
        return target_dir
    dest = Path(target_dir)
    try:
        resolved = dest.resolve()
    except OSError:
        resolved = dest
    # Inside a confirmed custom folder (e.g. its GARMIN/NewFiles subfolder).
    # The folder itself may not exist yet (NewFiles creation), so check the
    # resolved path against confirmed roots without requiring existence.
    for root in _confirmed_roots():
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        if len(rel.parts) <= 2:  # root, root/NewFiles, root/GARMIN/NewFiles
            return str(dest)
    detected_targets = {
        str(Path(str(d["target_dir"])).resolve())
        for d in (detect_usb_gps_devices() if devices is None else devices)
        if d.get("target_dir") and not str(d["target_dir"]).startswith(_MTP_PREFIX)
    }
    if str(resolved) in detected_targets:
        return str(dest)
    raise PermissionError(
        "That destination is not a detected Garmin device or a folder you "
        "scanned in the device dialog. Scan the device/folder first, then send."
    )


def _validate_mtp_file_ref(
    file_path_str: str, devices: list[dict[str, Any]] | None = None
) -> tuple[str, str, str, str, str]:
    parts = file_path_str[len(_MTP_PREFIX):].split("|")
    if len(parts) < 5:
        raise ValueError("Invalid MTP file reference.")
    dev_name, storage_name, garmin_name, folder_name, filename = parts[:5]
    if garmin_name.lower() != "garmin":
        raise ValueError("MTP imports are limited to the GARMIN folder.")
    if folder_name.lower() not in _MTP_FOLDERS:
        raise ValueError("MTP imports are limited to Garmin Activity/Courses/GPX/NewFiles folders.")
    if Path(filename).suffix.lower() not in _DEVICE_FILE_EXTS or Path(filename).name != filename:
        raise ValueError(f"Only .gpx/.fit/.tcx device files can be imported: {filename}")
    detected = {
        (str(d.get("name")), str(d.get("drive", "")).split("|")[-1])
        for d in (detect_usb_gps_devices() if devices is None else devices)
        if str(d.get("drive", "")).startswith(_MTP_PREFIX)
    }
    if (dev_name, storage_name) not in detected:
        raise PermissionError("That MTP device is not currently detected.")
    return dev_name, storage_name, garmin_name, folder_name, filename

def read_device_file_bytes(
    file_path_str: str, devices: list[dict[str, Any]] | None = None
) -> tuple[bytes, str]:
    """Read a trail file from either a standard filesystem path or a Windows MTP device."""
    if not file_path_str.startswith(_MTP_PREFIX):
        fp = validate_device_file_path(file_path_str, devices=devices)
        return fp.read_bytes(), fp.name

    dev_name, storage_name, garmin_name, folder_name, filename = _validate_mtp_file_ref(
        file_path_str, devices=devices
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
            timeout=25.0, op="read from device",
        )
        out_fp = Path(tmpdir) / filename
        if not out_fp.exists():
            # Fallback: pick first file in tmpdir if MTP normalized extension casing
            cands = [p for p in Path(tmpdir).iterdir() if p.is_file()]
            if not cands:
                raise FileNotFoundError(f"Could not read '{filename}' from {dev_name}")
            out_fp = cands[0]
        size = out_fp.stat().st_size
        if size > MAX_DEVICE_FILE_BYTES:
            raise ValueError(
                f"Device file '{filename}' is too large ({size // (1024 * 1024)} MB; max {MAX_DEVICE_FILE_BYTES // (1024 * 1024)} MB)"
            )
        return out_fp.read_bytes(), filename


def _wpd_delete_mtp(dev_name: str, storage_name: str, garmin_name: str,
                    folder_name: str, filename: str) -> None:
    """Delete via WPD COM API — no Explorer per-file confirmation.

    Fail-closed: any WPD error propagates; there is no silent Shell
    fallback (that would reintroduce a popup per file).
    """
    from app.wpd_delete import wpd_delete_script

    _run_mtp_ps(
        wpd_delete_script(),
        env_vars={
            "FT_MTP_DEV": dev_name,
            "FT_MTP_STORAGE": storage_name,
            "FT_MTP_GARMIN": garmin_name,
            "FT_MTP_SUB": folder_name,
            "FT_MTP_FILE": filename,
        },
        timeout=60.0, op="delete from device",
    )


def delete_device_file(
    file_path_str: str, devices: list[dict[str, Any]] | None = None
) -> None:
    """Delete one course file from a device, fail-closed.

    Filesystem: the same validated-root check as import, and only
    .gpx/.fit/.tcx under a detected/confirmed root. MTP: the same
    validated reference + currently-detected check as import, then
    a WPD (IPortableDeviceContent::Delete) delete with every name
    passed via env (never interpolated) — no Explorer confirmation
    popup per file, and no silent Shell fallback on failure. Callers (offload) must already
    hold a verified computer copy — this only deletes.
    """
    if not file_path_str.startswith(_MTP_PREFIX):
        fp = validate_device_file_path(file_path_str, devices=devices)
        fp.unlink()
        return
    dev_name, storage_name, garmin_name, folder_name, filename = (
        _validate_mtp_file_ref(file_path_str, devices=devices))
    _wpd_delete_mtp(dev_name, storage_name, garmin_name, folder_name,
                    filename)

def _read_garmin_device_name(garmin_dir: Path) -> str:
    xml_path = garmin_dir / "GarminDevice.xml"
    if not xml_path.exists():
        return "Garmin Device"
    try:
        from app.security import reject_xml_entities

        raw = xml_path.read_bytes()
        if len(raw) > 2 * 1024 * 1024:
            return "Garmin Device"
        reject_xml_entities(raw)
        root = ET.fromstring(raw)
        for elem in root.iter():
            tag = elem.tag.split("}")[-1]
            if tag == "Description" and elem.text and elem.text.strip():
                return elem.text.strip()
    except Exception:
        pass
    return "Garmin Device"


def clear_detection_cache() -> None:
    with _DETECTION_LOCK:
        _DETECTION_CACHE["at"] = 0.0
        _DETECTION_CACHE["devices"] = None


def detect_usb_gps_devices(force_refresh: bool = False) -> list[dict[str, Any]]:
    """Detected Garmin devices, cached for DETECTION_TTL_SECONDS.

    Dialog open / rescan passes force_refresh=True so a just-plugged-in
    device appears immediately; per-file validation inside one operation
    reuses the snapshot instead of re-running detection (on Windows MTP
    that is a serialized PowerShell subprocess per call).
    """
    now = time.monotonic()
    with _DETECTION_LOCK:
        cached = _DETECTION_CACHE["devices"]
        if (
            not force_refresh
            and cached is not None
            and (now - float(_DETECTION_CACHE["at"])) < DETECTION_TTL_SECONDS
        ):
            return [dict(d) for d in cached]
    devices = _detect_usb_gps_devices_uncached()
    with _DETECTION_LOCK:
        _DETECTION_CACHE["at"] = time.monotonic()
        _DETECTION_CACHE["devices"] = [dict(d) for d in devices]
    return devices


def _detect_usb_gps_devices_uncached() -> list[dict[str, Any]]:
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
                    # Limit scan depth to 1-2 levels (/mnt/<dev> or /media/<user>/<dev>)
                    # so we never recursively crawl external drives, NAS mounts, or WSL /mnt/c/.
                    for child in base.iterdir():
                        try:
                            if not child.is_dir():
                                continue
                            if (child / "GARMIN").exists() or (child / "Garmin").exists():
                                candidate_roots.append(child)
                                continue
                            for grandchild in child.iterdir():
                                try:
                                    if grandchild.is_dir() and (
                                        (grandchild / "GARMIN").exists()
                                        or (grandchild / "Garmin").exists()
                                    ):
                                        candidate_roots.append(grandchild)
                                except OSError:
                                    continue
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


def _rotate_device_backups(dest_file: Path) -> None:
    """Move dest_file to .bak, shifting older backups, keeping newest 3.

    .bak is newest, then .bak2, .bak3; anything older (including legacy
    .bak4+ from unbounded accumulation) is pruned. The file being backed
    up and the incoming file are never deleted.
    """
    def bak(n: int) -> Path:
        suffix = ".bak" if n == 1 else f".bak{n}"
        return dest_file.with_name(dest_file.name + suffix)

    # Prune legacy backups beyond the cap first.
    for old in dest_file.parent.glob(dest_file.name + ".bak*"):
        tail = old.name[len(dest_file.name) + 4:]
        if tail.isdigit() and int(tail) > MAX_DEVICE_BACKUPS:
            old.unlink(missing_ok=True)
    bak(MAX_DEVICE_BACKUPS).unlink(missing_ok=True)
    for n in range(MAX_DEVICE_BACKUPS - 1, 0, -1):
        if bak(n).exists():
            bak(n).replace(bak(n + 1))
    dest_file.replace(bak(1))


def copy_gpx_to_device(
    gpx_path: Path,
    target_dir: str,
    devices: list[dict[str, Any]] | None = None,
) -> Path:
    target_dir = validate_device_target_dir(target_dir, devices=devices)
    if target_dir.startswith(_MTP_PREFIX):
        return _copy_to_windows_mtp(gpx_path, target_dir)
    dest_dir = Path(target_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / Path(gpx_path.name).name
    if dest_file.exists():
        same = hashlib.sha256(dest_file.read_bytes()).digest() == hashlib.sha256(
            Path(gpx_path).read_bytes()
        ).digest()
        if same:
            return dest_file  # already on device; nothing to do
        # Never silently overwrite: keep the existing file as a backup.
        _rotate_device_backups(dest_file)
    shutil.copy2(str(gpx_path), str(dest_file))
    return dest_file


def trail_identity_key(
    start_lat: float, start_lon: float, end_lat: float, end_lon: float,
    distance_km: float,
) -> tuple:
    """Geometry identity for device sync matching (name is never identity).

    Start/end rounded to ~11 m grid (4 dp, jitter-tolerant) plus distance
    to 10 m. Direction-insensitive: a course recorded either way is the
    same trail.
    """
    a = (round(float(start_lat), 4), round(float(start_lon), 4))
    b = (round(float(end_lat), 4), round(float(end_lon), 4))
    ends = tuple(sorted([a, b]))
    return (ends, round(float(distance_km or 0.0), 2))


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float, radius: float) -> float:
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def _gpx_identity_from_bytes(data: bytes) -> tuple | None:
    """Lightweight geometry identity from GPX bytes (no gpxpy object graph,
    elevation smoothing, or GeoJSON; one ElementTree pass over one file).

    Semantics match parse_gpx_bytes exactly for identity purposes: track
    points win, then route points, then waypoints; start/end are the
    first/last point of the winning category; track distance uses
    gpxpy's earth radius (6378137 m, as track.length_2d does) and route
    distance the app haversine radius (6371000 m), rounded to 0.01 km
    in the key. Invalid coordinates raise, as the full parse does.
    """
    from app.gpx_utils import validate_coordinate
    from app.security import reject_xml_entities

    reject_xml_entities(data)

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    def points_of(parent: Any, child_name: str) -> list[tuple[float, float]]:
        pts = []
        for elem in parent:
            if local(elem.tag) == child_name:
                pts.append((float(elem.get("lat")), float(elem.get("lon"))))  # type: ignore[arg-type]
        return pts

    root = ET.fromstring(data)

    # Tracks: distance accumulates within segments only.
    first = last = None
    distance_m = 0.0
    count = 0
    for trk in root.iter():
        if local(trk.tag) != "trk":
            continue
        for seg in trk:
            if local(seg.tag) != "trkseg":
                continue
            prev = None
            for lat, lon in points_of(seg, "trkpt"):
                validate_coordinate(lat, lon, f"track point {count}")
                if first is None:
                    first = (lat, lon)
                last = (lat, lon)
                count += 1
                if prev is not None:
                    distance_m += _haversine_m(prev[0], prev[1], lat, lon, 6378137.0)
                prev = (lat, lon)
    if count:
        return trail_identity_key(first[0], first[1], last[0], last[1],  # type: ignore[index]
                                  round(distance_m / 1000.0, 2))

    # Routes.
    first = last = None
    distance_m = 0.0
    count = 0
    for rte in root.iter():
        if local(rte.tag) != "rte":
            continue
        prev = None
        for lat, lon in points_of(rte, "rtept"):
            validate_coordinate(lat, lon, f"route point {count}")
            if first is None:
                first = (lat, lon)
            last = (lat, lon)
            count += 1
            if prev is not None:
                distance_m += _haversine_m(prev[0], prev[1], lat, lon, 6371000.0)
            prev = (lat, lon)
    if count:
        return trail_identity_key(first[0], first[1], last[0], last[1],  # type: ignore[index]
                                  round(distance_m / 1000.0, 2))

    # Waypoints (direct children, as gpxpy collects them); distance 0.
    wpts = points_of(root, "wpt")
    if wpts:
        for idx, (lat, lon) in enumerate(wpts):
            validate_coordinate(lat, lon, f"waypoint {idx}")
        return trail_identity_key(wpts[0][0], wpts[0][1], wpts[-1][0], wpts[-1][1], 0.0)
    return None


def clear_identity_cache() -> None:
    _IDENTITY_CACHE.clear()


def device_trail_identity(
    dt: dict[str, Any], devices: list[dict[str, Any]] | None = None
) -> tuple | None:
    """Geometry identity of a device trail file, or None.

    MTP files are not downloaded just to identify them; unparseable or
    oversized files return None and fall back to ambiguous handling.
    Results are cached by (path, mtime_ns, size), bounded at 2000.
    """
    fp_str = str(dt.get("file_path") or "")
    if not fp_str or fp_str.startswith(_MTP_PREFIX):
        return None
    try:
        fp = validate_device_file_path(fp_str, devices=devices)
        st = fp.stat()
        cache_key = (str(fp.resolve()), st.st_mtime_ns, st.st_size)
        sentinel = object()
        cached = _IDENTITY_CACHE.get(cache_key, sentinel)
        if cached is not sentinel:
            return cached
        raw = fp.read_bytes()
        suffix = fp.suffix.lower()
        if suffix == ".fit":
            gpx_bytes, _ = fit_bytes_to_gpx(raw, fallback_name=fp.name)
        elif suffix == ".gpx":
            gpx_bytes = raw
        else:
            from app.formats import convert_any_to_gpx

            gpx_bytes, _ = convert_any_to_gpx(raw, fp.name)
        identity = _gpx_identity_from_bytes(gpx_bytes)
    except Exception:
        # Failures are not cached: a device unplugged mid-read must not
        # poison identity for the rest of the session.
        return None
    _IDENTITY_CACHE[cache_key] = identity
    return identity


def device_trail_identities(
    dts: list[dict[str, Any]],
    devices: list[dict[str, Any]] | None = None,
    max_workers: int = 4,
) -> list[tuple | None]:
    """Identities for many device trails, parallel, order preserved."""
    if len(dts) <= 1:
        return [device_trail_identity(dt, devices=devices) for dt in dts]
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="device-identity"
    ) as pool:
        return list(pool.map(lambda dt: device_trail_identity(dt, devices=devices), dts))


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
    roots_to_scan: list[tuple[str, Path]] = []
    items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    if root_dir and root_dir.strip():
        # Explicitly typed by the user in the device dialog: confirm + remember
        # it so subsequent import/send calls may use paths under it. Scanning
        # a typed folder needs no device detection at all (on Windows that
        # would spawn the MTP PowerShell probe for nothing).
        devices: list[dict[str, Any]] = []
        custom = confirm_device_root(root_dir)
        roots_to_scan.append(("Custom Folder", custom))
    else:
        # Rescan / dialog open: always re-detect so a just-plugged-in
        # device shows up; the result then serves as the TTL snapshot for
        # the sync-plan/import validation that follows.
        devices = detect_usb_gps_devices(force_refresh=True)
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
                            "size_bytes": st.st_size,
                            "mtime": st.st_mtime,
                            "file_path": key,
                        }
                    )

    items.sort(key=lambda x: (x["device_name"].lower(), x["folder"].lower(), -(x.get("mtime") or 0), x["name"].lower()))
    return {"usb_devices": devices, "count": len(items), "trails": items}
