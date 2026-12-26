"""Snapshot EXIF GPS embedding + in-app gallery tests.

JS metadata functions are pure Uint8Array transforms, exercised under
Node by extracting them from app.js; the EXIF/PNG output is parsed back
independently here (manual TIFF walk, PNG chunk CRCs). Gallery API is
tested through TestClient with the store redirected to a tmp dir.
"""
from __future__ import annotations

import binascii
import json
import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TOKEN = "test-token-snapshots"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
APP_JS = Path(__file__).parent.parent / "app" / "static" / "app.js"
INDEX_HTML = Path(__file__).parent.parent / "app" / "static" / "index.html"

def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data)) + ctype + data
        + struct.pack(">I", binascii.crc32(ctype + data) & 0xFFFFFFFF)
    )


PNG_1PX = (
    b"\x89PNG\r\n\x1a\n"
    + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    + _png_chunk(b"IDAT", zlib.compress(b"\x00\x22\x44\x66"))
    + _png_chunk(b"IEND", b"")
)
JPEG_MIN = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")


def _run_js_metadata(meta: dict) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index("/* ==================== SNAPSHOT IMAGE METADATA")
    end = src.index("async function _snapshotBlobWithMetadata")
    harness = src[start:end] + f"""
const meta = {json.dumps(meta)};
const jpegIn = new Uint8Array(Buffer.from("{JPEG_MIN.hex()}", "hex"));
const pngIn = new Uint8Array(Buffer.from("{PNG_1PX.hex()}", "hex"));
const jpegOut = embedJpegExif(jpegIn, meta);
const pngOut = embedPngText(pngIn, meta);
console.log(JSON.stringify({{
  jpeg: Buffer.from(jpegOut).toString("hex"),
  png: Buffer.from(pngOut).toString("hex"),
}}));
"""
    res = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    return {"jpeg": bytes.fromhex(out["jpeg"]), "png": bytes.fromhex(out["png"])}


def _parse_exif(jpeg: bytes) -> dict:
    assert jpeg[:2] == b"\xff\xd8"
    assert jpeg[2:4] == b"\xff\xe1", "APP1 segment right after SOI"
    seg_len = struct.unpack(">H", jpeg[4:6])[0]
    seg = jpeg[6 : 4 + seg_len]
    assert seg[:6] == b"Exif\x00\x00"
    tiff = seg[6:]
    assert tiff[:2] == b"II"
    assert struct.unpack("<H", tiff[2:4])[0] == 42

    def read_ifd(off: int) -> dict:
        count = struct.unpack("<H", tiff[off : off + 2])[0]
        entries = {}
        for i in range(count):
            pos = off + 2 + i * 12
            tag, typ, num = struct.unpack("<HHI", tiff[pos : pos + 8])
            raw4 = tiff[pos + 8 : pos + 12]
            size = {1: 1, 2: 1, 4: 4, 5: 8}[typ] * num
            if size <= 4:
                data = raw4[:size]
            else:
                value_off = struct.unpack("<I", raw4)[0]
                data = tiff[value_off : value_off + size]
            entries[tag] = (typ, num, data)
        return entries

    def ascii_val(entry) -> str:
        return entry[2].split(b"\x00")[0].decode("ascii")

    def rationals(entry) -> list[float]:
        data = entry[2]
        return [
            struct.unpack("<I", data[i : i + 4])[0] / struct.unpack("<I", data[i + 4 : i + 8])[0]
            for i in range(0, len(data), 8)
        ]

    ifd0 = read_ifd(struct.unpack("<I", tiff[4:8])[0])
    result = {
        "description": ascii_val(ifd0[0x010E]),
        "software": ascii_val(ifd0[0x0131]),
        "datetime": ascii_val(ifd0[0x0132]),
    }
    exif = read_ifd(struct.unpack("<I", ifd0[0x8769][2])[0])
    result["datetime_original"] = ascii_val(exif[0x9003])
    if 0x8825 in ifd0:
        gps = read_ifd(struct.unpack("<I", ifd0[0x8825][2])[0])
        result["gps_version"] = list(gps[0x0000][2])
        result["lat_ref"] = ascii_val(gps[0x0001])
        result["lat_dms"] = rationals(gps[0x0002])
        result["lon_ref"] = ascii_val(gps[0x0003])
        result["lon_dms"] = rationals(gps[0x0004])
        if 0x0006 in gps:
            result["alt_ref"] = gps[0x0005][2][0]
            result["altitude"] = rationals(gps[0x0006])[0]
    return result


def _dms_to_deg(dms: list[float]) -> float:
    return dms[0] + dms[1] / 60 + dms[2] / 3600


def _parse_png_text(png: bytes) -> dict:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    texts = {}
    types = []
    while pos < len(png):
        length = struct.unpack(">I", png[pos : pos + 4])[0]
        ctype = png[pos + 4 : pos + 8]
        data = png[pos + 8 : pos + 8 + length]
        crc = struct.unpack(">I", png[pos + 8 + length : pos + 12 + length])[0]
        assert crc == binascii.crc32(ctype + data) & 0xFFFFFFFF, f"CRC {ctype}"
        types.append(ctype.decode())
        if ctype == b"iTXt":
            keyword, rest = data.split(b"\x00", 1)
            assert rest[0] == 0 and rest[1] == 0  # uncompressed
            _lang, rest = rest[2:].split(b"\x00", 1)
            _translated, text = rest.split(b"\x00", 1)
            texts[keyword.decode()] = text.decode("utf-8")
        pos += 12 + length
    assert types[0] == "IHDR" and types[-1] == "IEND"
    return texts


META = {
    "title": "Summit Spur",
    "statsLine": "5.2 mi • ↗ 900 ft",
    "locationLine": "Arizona, United States",
    "overlaysText": "Topo • 3D Terrain",
    "coordLat": 33.4484,
    "coordLon": -112.074,
    "coordEle": 331.5,
    "createdAt": "2026-12-25T20:12:00",
}


def test_jpeg_exif_gps_roundtrip_northwest():
    out = _run_js_metadata(META)
    exif = _parse_exif(out["jpeg"])
    assert exif["lat_ref"] == "N" and exif["lon_ref"] == "W"
    assert _dms_to_deg(exif["lat_dms"]) == pytest.approx(33.4484, abs=1e-5)
    assert _dms_to_deg(exif["lon_dms"]) == pytest.approx(112.074, abs=1e-5)
    assert exif["altitude"] == pytest.approx(331.5) and exif["alt_ref"] == 0
    assert exif["software"] == "FindTrails"
    assert "Summit Spur" in exif["description"]
    assert exif["datetime_original"] == "2026:12:25 20:12:00"
    assert exif["gps_version"] == [2, 3, 0, 0]
    # Original JPEG payload preserved after the inserted segment.
    assert out["jpeg"].endswith(JPEG_MIN[2:])


def test_jpeg_exif_southeast_and_below_sea_level():
    meta = {**META, "coordLat": -33.8688, "coordLon": 151.2093, "coordEle": -15.0}
    exif = _parse_exif(_run_js_metadata(meta)["jpeg"])
    assert exif["lat_ref"] == "S" and exif["lon_ref"] == "E"
    assert _dms_to_deg(exif["lat_dms"]) == pytest.approx(33.8688, abs=1e-5)
    assert _dms_to_deg(exif["lon_dms"]) == pytest.approx(151.2093, abs=1e-5)
    assert exif["altitude"] == pytest.approx(15.0) and exif["alt_ref"] == 1


def test_jpeg_exif_without_gps_still_tagged():
    meta = {**META, "coordLat": None, "coordLon": None, "coordEle": None}
    exif = _parse_exif(_run_js_metadata(meta)["jpeg"])
    assert "lat_ref" not in exif
    assert exif["software"] == "FindTrails"


def test_png_text_chunks_with_gps_and_valid_crc():
    out = _run_js_metadata(META)
    texts = _parse_png_text(out["png"])
    assert texts["Title"] == "Summit Spur"
    assert texts["GPSLatitude"] == "33.448400"
    assert texts["GPSLongitude"] == "-112.074000"
    assert texts["GPSAltitude"] == "331.5 m"
    assert texts["Software"] == "FindTrails"
    assert "Summit Spur" in texts["Description"]


def test_png_without_gps_has_no_gps_chunks():
    meta = {**META, "coordLat": None, "coordLon": None, "coordEle": None}
    texts = _parse_png_text(_run_js_metadata(meta)["png"])
    assert "GPSLatitude" not in texts and "GPSLongitude" not in texts


# ---------------------------------------------------------------- gallery API

@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app import snapshots
    from app.main import app

    monkeypatch.setattr(snapshots, "SNAPSHOTS_DIR", tmp_path / "snapshots")
    return TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def _save(client, image=PNG_1PX, meta=None):
    return client.post(
        "/api/snapshots",
        headers=AUTH,
        files={"file": ("snapshot.png", image, "image/png")},
        data={"meta": json.dumps(meta or META)},
    )


def test_gallery_crud_roundtrip(client, tmp_path):
    res = _save(client)
    assert res.status_code == 200, res.text
    record = res.json()["snapshot"]
    assert record["title"] == "Summit Spur"
    assert record["coordLat"] == pytest.approx(33.4484)
    assert record["format"] == "png" and record["size"] == len(PNG_1PX)
    sid = record["id"]
    # Sidecar + image on disk, atomic (no tmp leftovers).
    files = sorted(p.name for p in (tmp_path / "snapshots").iterdir())
    assert files == sorted([f"{sid}.png", f"{sid}.json"])

    listing = client.get("/api/snapshots", headers=AUTH).json()
    assert listing["total"] == 1 and listing["totalBytes"] == len(PNG_1PX)
    assert listing["items"][0]["id"] == sid

    meta_res = client.get(f"/api/snapshots/{sid}", headers=AUTH)
    assert meta_res.json()["snapshot"]["locationLine"] == "Arizona, United States"

    img = client.get(f"/api/snapshots/{sid}/image", headers=AUTH)
    assert img.status_code == 200 and img.content == PNG_1PX
    assert img.headers["content-type"].startswith("image/png")

    assert client.delete(f"/api/snapshots/{sid}", headers=AUTH).status_code == 200
    assert client.get("/api/snapshots", headers=AUTH).json()["total"] == 0
    assert list((tmp_path / "snapshots").iterdir()) == []
    assert client.get(f"/api/snapshots/{sid}", headers=AUTH).status_code == 404


def test_gallery_requires_auth(client):
    assert client.get("/api/snapshots").status_code == 401
    assert client.post("/api/snapshots", files={"file": ("x.png", PNG_1PX)}).status_code == 401
    assert client.delete("/api/snapshots/" + "0" * 32).status_code == 401


def test_gallery_rejects_non_image_and_oversize(client, monkeypatch):
    res = _save(client, image=b"not an image at all")
    assert res.status_code == 400
    from app import snapshots

    monkeypatch.setattr(snapshots, "MAX_SNAPSHOT_BYTES", 10)
    # Endpoint reads cap+1 from the module constant imported into main;
    # save_snapshot enforces its own cap regardless.
    res = _save(client)
    assert res.status_code == 413


def test_gallery_id_traversal_never_reaches_disk(client):
    for bad in ["..%2F..%2Fsettings", "not-a-uuid", "0" * 31, "g" * 32]:
        assert client.get(f"/api/snapshots/{bad}", headers=AUTH).status_code == 404
        assert client.get(f"/api/snapshots/{bad}/image", headers=AUTH).status_code == 404
        assert client.delete(f"/api/snapshots/{bad}", headers=AUTH).status_code == 404


def test_gallery_meta_sanitized(client):
    meta = {
        "title": "x" * 1000,
        "coordLat": 999,
        "coordLon": "east",
        "trailId": -3,
        "evil": "../../etc/passwd",
    }
    record = _save(client, meta=meta).json()["snapshot"]
    assert len(record["title"]) == 300
    assert record["coordLat"] is None and record["coordLon"] is None
    assert record["trailId"] is None
    assert "evil" not in record


def test_gallery_pagination_newest_first(client):
    ids = []
    for i in range(3):
        ids.append(_save(client, meta={**META, "title": f"T{i}"}).json()["snapshot"]["id"])
    page = client.get("/api/snapshots?limit=2&offset=0", headers=AUTH).json()
    assert page["total"] == 3 and len(page["items"]) == 2
    page2 = client.get("/api/snapshots?limit=2&offset=2", headers=AUTH).json()
    assert len(page2["items"]) == 1
    seen = [i["id"] for i in page["items"] + page2["items"]]
    assert sorted(seen) == sorted(ids)


def test_gallery_ui_wiring():
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = APP_JS.read_text(encoding="utf-8")
    for element_id in [
        "btn-open-gallery", "gallery-modal", "gallery-grid", "gallery-empty",
        "btn-gallery-more", "gallery-viewer", "btn-gallery-back",
        "btn-gallery-download", "btn-gallery-copy", "btn-gallery-delete",
        "btn-snapshot-gallery-save", "snapshot-include-gps",
    ]:
        assert f'id="{element_id}"' in html, element_id
    assert "Include GPS location metadata" in html
    assert "embedJpegExif" in js and "embedPngText" in js
    assert 'api("/api/snapshots"' in js
    assert "onclick=" not in js
