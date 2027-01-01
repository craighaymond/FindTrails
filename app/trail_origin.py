"""Origin attribution for editor Save-As copies.

A saved-as trail records where it came from twice: a local DB row
(``trail_origins``) and a device-harmless GPX ``<extensions>`` block,
so a future compare view can pair original <-> edited copy even after
rename or reimport. The stable ``uid`` is derived from the original
file's SHA-256 (or inherited from the original's own origin record),
so every copy edited from the same original shares one pairing key.
"""
from __future__ import annotations

import hashlib
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

_NS = uuid.UUID("6f1d2c3a-4b5e-4a6f-9c1d-2e3f4a5b6c7d")
_FIELDS = ("uid", "origin_name", "origin_filename", "origin_sha256",
           "origin_geometry_hash", "edited_at", "edit_summary")


def origin_uid_for(origin_sha256: str) -> str:
    return str(uuid.uuid5(_NS, f"findtrails-origin:{origin_sha256}"))


def geometry_hash(points: Any) -> str:
    """Hash of ordered (lat, lon) pairs, segment breaks included."""
    h = hashlib.sha256()
    for seg in points or []:
        h.update(b"|")
        for pt in seg:
            lat, lon = (pt[0], pt[1]) if isinstance(pt, (tuple, list)) else (pt.lat, pt.lon)
            h.update(f"{float(lat):.7f},{float(lon):.7f};".encode())
    return h.hexdigest()


def build_origin_extension(record: dict[str, Any]) -> ET.Element:
    root = ET.Element("findtrails_origin")
    for field in _FIELDS:
        value = str(record.get(field) or "").strip()
        if value:
            el = ET.SubElement(root, field)
            el.text = value
    return root


def make_origin_record(*, origin_name: str, origin_filename: str,
                       origin_sha256: str, origin_geometry_hash: str = "",
                       edit_summary: str = "", uid: str = "") -> dict[str, str]:
    return {
        "uid": uid or origin_uid_for(origin_sha256),
        "origin_name": origin_name,
        "origin_filename": origin_filename,
        "origin_sha256": origin_sha256,
        "origin_geometry_hash": origin_geometry_hash,
        "edited_at": datetime.now(timezone.utc).isoformat(),
        "edit_summary": edit_summary,
    }


def parse_origin_extension(data: bytes) -> dict[str, str] | None:
    """Extract the findtrails_origin block from GPX bytes, if present."""
    try:
        root = ET.fromstring(data)
    except Exception:
        return None
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] != "findtrails_origin":
            continue
        record = {}
        for child in el:
            key = child.tag.rsplit("}", 1)[-1]
            if key in _FIELDS and child.text and child.text.strip():
                record[key] = child.text.strip()
        if record.get("uid") or record.get("origin_sha256"):
            if not record.get("uid"):
                record["uid"] = origin_uid_for(record["origin_sha256"])
            return record
    return None
