"""In-app snapshot gallery storage.

Snapshots live under ``data/snapshots/`` as an image file plus a JSON
sidecar with the metadata collected at capture time. IDs are server
generated UUIDs; client input never becomes a filesystem path. Images
are sniffed (PNG/JPEG magic), size-capped, and written atomically.

Each snapshot may also carry a client-generated 400px JPEG thumbnail
(``<id>.thumb.jpg``) so the gallery grid never downloads full-size
originals. Legacy snapshots saved before thumbnails existed have no
thumb file; the thumb endpoint falls back to the original for them and
the client lazily backfills a thumb when it views one. Image/thumb
content for a given ID never changes once written (a backfilled thumb
is a new file, and the client versions its URL by ``hasThumb``), so
both are served with immutable cache headers.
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
# A 400px JPEG thumb is ~20-40 KB; the cap is generous headroom, not a
# target. Anything bigger is not a thumbnail and is refused/ignored.
MAX_THUMB_BYTES = 512 * 1024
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
    if not _ID_RE.match(snapshot_id):
        raise ValueError("Invalid snapshot id")
    ext = "jpg" if fmt == "jpeg" else "png"
    root = snapshots_dir().resolve()
    base = (root / snapshot_id).resolve()
    if base.parent != root:
        raise ValueError("Invalid snapshot id")
    return base.with_suffix(f".{ext}"), base.with_suffix(".json")


def _thumb_path(snapshot_id: str) -> Path:
    if not _ID_RE.match(snapshot_id):
        raise ValueError("Invalid snapshot id")
    root = snapshots_dir().resolve()
    path = (root / f"{snapshot_id}.thumb.jpg").resolve()
    if path.parent != root:
        raise ValueError("Invalid snapshot id")
    return path


def _valid_thumb(thumb: bytes | None) -> bool:
    return bool(thumb) and len(thumb) <= MAX_THUMB_BYTES and sniff_image_format(thumb) == "jpeg"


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


def save_snapshot(image: bytes, raw_meta: Any, thumb: bytes | None = None) -> dict[str, Any]:
    if not image:
        raise SnapshotError("Empty image")
    if len(image) > MAX_SNAPSHOT_BYTES:
        raise SnapshotError("Snapshot image too large (20 MB max)")
    fmt = sniff_image_format(image)
    if fmt is None:
        raise SnapshotError("Snapshot must be a PNG or JPEG image")
    # A bad/oversize thumb never fails the save: the snapshot is stored
    # without one and the grid falls back to the original (the client
    # can backfill later). The thumb is an optimization, not the data.
    has_thumb = _valid_thumb(thumb)
    meta = _clean_meta(raw_meta)
    snapshot_id = uuid.uuid4().hex
    record = {
        "id": snapshot_id,
        "format": fmt,
        "size": len(image),
        "hasThumb": has_thumb,
        "thumbSize": len(thumb) if has_thumb and thumb else 0,
        "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **meta,
    }
    image_path, meta_path = _paths(snapshot_id, fmt)
    thumb_path = _thumb_path(snapshot_id)
    with _LOCK:
        _atomic_write(image_path, image)
        try:
            if has_thumb and thumb:
                _atomic_write(thumb_path, thumb)
            _atomic_write(meta_path, json.dumps(record, ensure_ascii=False).encode("utf-8"))
        except BaseException:
            image_path.unlink(missing_ok=True)
            thumb_path.unlink(missing_ok=True)
            raise
    _invalidate_list_cache()
    return record


def save_snapshot_thumb(snapshot_id: str, thumb: bytes) -> dict[str, Any] | None:
    """Store a backfilled thumbnail for an existing (legacy) snapshot.

    Returns the updated record, or None if the snapshot does not exist.
    Raises SnapshotError for a non-JPEG/oversize thumb. Presence of the
    thumb file is the source of truth for ``hasThumb`` (see
    ``_read_record``), so the sidecar is not rewritten here.
    """
    found = get_snapshot(snapshot_id)
    if found is None:
        return None
    if not thumb:
        raise SnapshotError("Empty thumbnail")
    if len(thumb) > MAX_THUMB_BYTES:
        raise SnapshotError("Thumbnail too large (512 KB max)")
    if sniff_image_format(thumb) != "jpeg":
        raise SnapshotError("Thumbnail must be a JPEG image")
    with _LOCK:
        _atomic_write(_thumb_path(snapshot_id), thumb)
    refreshed = get_snapshot(snapshot_id)
    return refreshed[0] if refreshed else None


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
    # Thumb presence is derived from disk, not the sidecar, so legacy
    # records (no hasThumb key) and backfilled thumbs both read true.
    thumb_path = _thumb_path(snapshot_id)
    record["hasThumb"] = thumb_path.is_file()
    record["thumbSize"] = thumb_path.stat().st_size if record["hasThumb"] else 0
    return record


# Full-scan cache for list_snapshots, keyed by (directory, dir mtime,
# sidecar count). Creating/deleting a snapshot file bumps the directory
# mtime on POSIX and NTFS, and save/delete also invalidate explicitly.
# Editing a sidecar in place (outside the app) is the one change this
# misses until the next add/remove — acceptable for an app-owned dir.
_LIST_CACHE: dict[str, Any] = {}


def _invalidate_list_cache() -> None:
    _LIST_CACHE.clear()


def _scan_snapshots(directory: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if directory.is_dir():
        for meta_path in directory.glob("*.json"):
            if not _ID_RE.match(meta_path.stem):
                continue
            record = _read_record(meta_path)
            if record is not None:
                records.append(record)
    records.sort(key=lambda r: (r.get("createdAt") or "", r["id"]), reverse=True)
    return records


def list_snapshots(limit: int = 60, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    directory = snapshots_dir()
    try:
        dir_mtime = directory.stat().st_mtime_ns
    except OSError:
        dir_mtime = None
    cache_key = (str(directory), dir_mtime)
    cached = _LIST_CACHE.get("entry")
    if cached is not None and cached[0] == cache_key and dir_mtime is not None:
        records = cached[1]
    else:
        records = _scan_snapshots(directory)
        if dir_mtime is not None:
            _LIST_CACHE["entry"] = (cache_key, records)
    return {
        # Copies: callers must not mutate the cached records.
        "items": [dict(r) for r in records[offset : offset + limit]],
        "total": len(records),
        "totalBytes": sum(
            int(r.get("size") or 0) + int(r.get("thumbSize") or 0) for r in records
        ),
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


def get_snapshot_thumb(snapshot_id: str) -> tuple[dict[str, Any], Path, bool] | None:
    """(record, path, is_thumb) for the grid thumbnail.

    Falls back to the original image for legacy snapshots without a
    thumb file (``is_thumb`` False) so the grid always renders; the
    client backfills a real thumb when it views such an item.
    """
    found = get_snapshot(snapshot_id)
    if found is None:
        return None
    record, image_path = found
    thumb_path = _thumb_path(snapshot_id)
    if thumb_path.is_file():
        return record, thumb_path, True
    return record, image_path, False


def delete_snapshot(snapshot_id: str) -> bool:
    found = get_snapshot(snapshot_id)
    if found is None:
        return False
    record, image_path = found
    _, meta_path = _paths(snapshot_id, record["format"])
    with _LOCK:
        image_path.unlink(missing_ok=True)
        _thumb_path(snapshot_id).unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
    _invalidate_list_cache()
    return True
