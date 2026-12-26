"""Tests for top-bar Import/Sync Send access and bulk ZIP export."""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).parent.parent
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")

SAMPLE_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test">
  <trk>
    <name>Sample Trail</name>
    <trkseg>
      <trkpt lat="33.45" lon="-111.48"><ele>600</ele></trkpt>
      <trkpt lat="33.46" lon="-111.47"><ele>650</ele></trkpt>
    </trkseg>
  </trk>
</gpx>
"""


def test_import_sync_header_and_send_modal_markup():
    imp = HTML[HTML.index('id="import-subwindow"') : HTML.index('class="filters"')]
    assert ">SYNC<" in imp
    assert 'id="btn-open-bulk-send"' in imp
    assert 'id="btn-open-device-sync"' in imp
    assert 'id="btn-open-strava-sync"' in imp

    # Top-level library Folder button sits next to Fit All
    lh = HTML[HTML.index('class="list-header"') : HTML.index('id="trail-list"')]
    assert 'id="btn-open-library-folder"' in lh
    assert 'id="btn-fit-all"' in lh

    # Watch Sync modal highlights both USB Cable and Garmin Connect / Wireless
    watch = HTML[HTML.index('id="device-sync-modal"') : HTML.index('id="delete-trail-modal"')]
    assert "Garmin Watch Sync" in watch
    assert 'id="btn-watch-mode-usb"' in watch
    assert 'id="btn-watch-mode-wireless"' in watch
    assert 'id="watch-panel-usb"' in watch
    assert 'id="watch-panel-wireless"' in watch
    assert 'id="btn-watch-garmin-connect"' in watch
    assert 'id="btn-watch-garmin-explore"' in watch

    send = HTML[HTML.index('id="send-modal"') : HTML.index('id="preview-modal"')]
    assert 'id="send-bulk-picker"' in send
    assert 'id="send-trails-list"' in send
    assert 'id="btn-send-select-filtered"' in send
    assert 'id="btn-send-select-all"' in send
    assert 'id="btn-send-clear"' in send
    assert 'id="btn-send-open-device-sync"' in send
    assert 'id="btn-send-export-files"' in send
    assert 'id="btn-send-strava"' not in send
    assert "onclick=" not in imp and "onclick=" not in send and "onclick=" not in watch


def test_send_modal_bulk_js_wiring():
    assert 'document.getElementById("btn-open-bulk-send")' in JS
    assert 'document.getElementById("btn-open-library-folder")' in JS
    assert "/api/library/reveal" in JS
    assert "/api/trails/export-zip" in JS
    assert 'bgTaskStart("bulk-send-usb"' in JS
    assert 'bgTaskStart("bulk-send-strava"' in JS
    assert 'window.location.href = `/api/trails/' not in JS
    assert "function setWatchSyncMode(" in JS

    # Per-trail sidebar card no longer duplicates a Folder button
    rtl_start = JS.index("function renderTrailList(")
    rtl_end = JS.index("function updateSelectedTrailStyle(")
    rtl_body = JS[rtl_start:rtl_end]
    assert 'data-action="reveal"' not in rtl_body


def test_reveal_library_folder_endpoint(tmp_path: Path):
    from app.config import AppSettings
    from app.main import app

    lib_dir = tmp_path / "my_trails_lib"
    token = "test-reveal-lib-token"
    headers = {"X-FindTrails-Token": token, "Origin": "http://127.0.0.1:8765"}
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    with (
        patch.dict(os.environ, {"FINDTRAILS_API_TOKEN": token}),
        patch("app.main.load_settings", return_value=AppSettings(trails_dir=str(lib_dir))),
        patch("app.main.subprocess.Popen") as popen_mock,
    ):
        resp = client.post("/api/library/reveal", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "ok"
        assert Path(body["path"]).resolve() == lib_dir.resolve()
        assert lib_dir.is_dir()
        assert popen_mock.call_count == 1


def test_export_trails_zip_endpoint(tmp_path: Path):
    from app.main import app

    f1 = tmp_path / "ridge_loop.gpx"
    f2 = tmp_path / "canyon_out_back.gpx"
    f3 = tmp_path / "sub" / "ridge_loop.gpx"
    f3.parent.mkdir(parents=True, exist_ok=True)
    f1.write_bytes(SAMPLE_GPX)
    f2.write_bytes(SAMPLE_GPX)
    f3.write_bytes(SAMPLE_GPX)

    trails = {
        1: {"id": 1, "name": "Ridge Loop", "filename": "ridge_loop.gpx", "file_path": str(f1)},
        2: {"id": 2, "name": "Canyon Trail", "filename": "canyon_out_back.gpx", "file_path": str(f2)},
        3: {"id": 3, "name": "Ridge Loop Alt", "filename": "ridge_loop.gpx", "file_path": str(f3)},
    }

    token = "test-send-sync-token"
    headers = {"X-FindTrails-Token": token, "Origin": "http://127.0.0.1:8765"}
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    with (
        patch.dict(os.environ, {"FINDTRAILS_API_TOKEN": token}),
        patch("app.main.get_trails_by_ids", side_effect=lambda ids, include_geojson=False: {i: trails[i] for i in ids if i in trails}),
    ):
        # Bulk GPX export with duplicate stem collision + duplicate ID dedup
        resp = client.post("/api/trails/export-zip", headers=headers, json={"trail_ids": [1, 2, 3, 1], "fmt": "gpx"})
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "application/zip"
        assert resp.headers["x-findtrails-export-count"] == "3"
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = sorted(zf.namelist())
            assert names == ["canyon_out_back.gpx", "ridge_loop (2).gpx", "ridge_loop.gpx"]
            assert b"<trk>" in zf.read("ridge_loop.gpx")

        # Format conversion to GeoJSON & KML
        resp_geo = client.post("/api/trails/export-zip", headers=headers, json={"trail_ids": [1], "fmt": "geojson"})
        assert resp_geo.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp_geo.content)) as zf:
            assert zf.namelist() == ["ridge_loop.geojson"]
            assert b"FeatureCollection" in zf.read("ridge_loop.geojson")

        resp_kml = client.post("/api/trails/export-zip", headers=headers, json={"trail_ids": [1], "fmt": "kml"})
        assert resp_kml.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp_kml.content)) as zf:
            assert zf.namelist() == ["ridge_loop.kml"]
            assert b"<kml" in zf.read("ridge_loop.kml")

        # Invalid format rejected
        resp_bad = client.post("/api/trails/export-zip", headers=headers, json={"trail_ids": [1], "fmt": "exe"})
        assert resp_bad.status_code == 400

        # Nonexistent trails -> 404
        resp_404 = client.post("/api/trails/export-zip", headers=headers, json={"trail_ids": [999]})
        assert resp_404.status_code == 404

        # Empty list -> 422
        resp_422 = client.post("/api/trails/export-zip", headers=headers, json={"trail_ids": []})
        assert resp_422.status_code == 422


def test_unified_compass_icons():
    import struct

    # Browser favicon + top-left brand header both use favicon.svg
    # Versioned with the asset token (substituted at serve time).
    assert 'href="/static/favicon.svg?v=__FT_ASSET_TOKEN__"' in HTML
    assert 'class="brand-icon" src="/static/favicon.svg?v=__FT_ASSET_TOKEN__"' in HTML

    # Windows .ico & macOS .icns binaries exist and have valid headers
    ico_path = ROOT / "packaging" / "findtrails.ico"
    icns_path = ROOT / "packaging" / "findtrails.icns"
    assert ico_path.is_file() and icns_path.is_file()

    reserved, ico_type, count = struct.unpack("<HHH", ico_path.read_bytes()[:6])
    assert (reserved, ico_type) == (0, 1)
    assert count >= 6

    icns_bytes = icns_path.read_bytes()
    magic, declared_len = struct.unpack(">4sI", icns_bytes[:8])
    assert magic == b"icns"
    assert declared_len == len(icns_bytes)

    # Specs & Inno Setup reference the generated icons
    win_spec = (ROOT / "packaging" / "findtrails.spec").read_text(encoding="utf-8")
    mac_spec = (ROOT / "packaging" / "findtrails_macos.spec").read_text(encoding="utf-8")
    iss = (ROOT / "packaging" / "findtrails.iss").read_text(encoding="utf-8")
    assert 'icon="findtrails.ico"' in win_spec
    assert mac_spec.count('icon="findtrails.icns"') == 2
    assert "SetupIconFile=findtrails.ico" in iss
    assert r"UninstallDisplayIcon={app}\{#MyAppExeName}" in iss
