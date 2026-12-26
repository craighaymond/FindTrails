"""In-app snapshot gallery storage.

Snapshots live under ``data/snapshots/`` as an image file plus a JSON
sidecar with the metadata collected at capture time. IDs are server
generated UUIDs; client input never becomes a filesystem path. Images
are sniffed (PNG/JPEG magic), size-capped, and written atomically.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import DATA_DIR

SNAPSHOTS_DIR = DATA_DIR / "snapshots"
MAX_SNAPSHOT_BYTES = 20 * 1024 * 1024
_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_LOCK = threading.Lock()

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"

_META_STR_LIMITS = {
    "title": 300,
    "locationLine": 300,
    "statsLine": 500,
    "overlaysText": 500,
    "satNote": 200,
    "dateStr": 60,
    "fileBase": 120,
    "mode": 20,
    "trailName": 300,
}


class SnapshotError(ValueError):
    """Client-facing snapshot validation failure."""


def snapshots_dir() -> Path:
    # Module attribute lookup so tests can monkeypatch SNAPSHOTS_DIR.
    return SNAPSHOTS_DIR


def sniff_image_format(data: bytes) -> str | None:
    if data.startswith(_PNG_MAGIC):
        return "png"
    if data.startswith(_JPEG_MAGIC):
        return "jpeg"
    return None


def _clean_meta(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raw = {}
    meta: dict[str, Any] = {}
    for key, limit in _META_STR_LIMITS.items():
        value = raw.get(key)
        meta[key] = value.strip()[:limit] if isinstance(value, str) else ""
    for key, lo, hi in (("coordLat", -90.0, 90.0), ("coordLon", -180.0, 180.0)):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and lo <= float(value) <= hi:
            meta[key] = float(value)
        else:
            meta[key] = None
    ele = raw.get("coordEle")
    meta["coordEle"] = (
        float(ele)
        if isinstance(ele, (int, float)) and not isinstance(ele, bool) and -500.0 <= float(ele) <= 10000.0
        else None
    )
    trail_id = raw.get("trailId")
    meta["trailId"] = (
        int(trail_id)
        if isinstance(trail_id, (int, float)) and not isinstance(trail_id, bool) and int(trail_id) > 0
        else None
    )
    meta["includeGps"] = raw.get("includeGps") is not False
    return meta


def _paths(snapshot_id: str, fmt: str) -> tuple[Path, Path]:
    ext = "jpg" if fmt == "jpeg" else "png"
    base = snapshots_dir() / snapshot_id
    return base.with_suffix(f".{ext}"), base.with_suffix(".json")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_snapshot(image: bytes, raw_meta: Any) -> dict[str, Any]:
    if not image:
        raise SnapshotError("Empty image")
    if len(image) > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("Snapshot image too large (20 MB max)")
    fmt = sniff_image_format(image)
    if fmt is None:
        raise SnapshotError("Snapshot must be a PNG or JPEG image")
    meta = _clean_meta(raw_meta)
    snapshot_id = uuid.uuid4().hex
    record = {
        "id": snapshot_id,
        "format": fmt,
        "size": len(image),
        "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **meta,
    }
    image_path, meta_path = _paths(snapshot_id, fmt)
    with _LOCK:
        _atomic_write(image_path, image)
        try:
            _atomic_write(meta_path, json.dumps(record, ensure_ascii=False).encode("utf-8"))
        except BaseException:
            image_path.unlink(missing_ok=True)
            raise
    return record


def _read_record(meta_path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(record, dict):
        return None
    snapshot_id = record.get("id")
    fmt = record.get("format")
    if not isinstance(snapshot_id, str) or not _ID_RE.match(snapshot_id):
        return None
    if fmt not in ("png", "jpeg"):
        return None
    image_path, _ = _paths(snapshot_id, fmt)
    if not image_path.is_file():
        return None
    record["size"] = image_path.stat().st_size
    return record


def list_snapshots(limit: int = 60, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    directory = snapshots_dir()
    records: list[dict[str, Any]] = []
    if directory.is_dir():
        for meta_path in directory.glob("*.json"):
            if not _ID_RE.match(meta_path.stem):
                continue
            record = _read_record(meta_path)
            if record is not None:
                records.append(record)
    records.sort(key=lambda r: (r.get("createdAt") or "", r["id"]), reverse=True)
    return {
        "items": records[offset : offset + limit],
        "total": len(records),
        "totalBytes": sum(int(r.get("size") or 0) for r in records),
        "limit": limit,
        "offset": offset,
    }


def get_snapshot(snapshot_id: str) -> tuple[dict[str, Any], Path] | None:
    if not isinstance(snapshot_id, str) or not _ID_RE.match(snapshot_id):
        return None
    _, meta_path = _paths(snapshot_id, "png")
    if not meta_path.is_file():
        return None
    record = _read_record(meta_path)
    if record is None:
        return None
    image_path, _ = _paths(snapshot_id, record["format"])
    return record, image_path


def delete_snapshot(snapshot_id: str) -> bool:
    found = get_snapshot(snapshot_id)
    if found is None:
        return False
    record, image_path = found
    _, meta_path = _paths(snapshot_id, record["format"])
    with _LOCK:
        image_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
    return True
