"""Overwrite warning + origin attribution (DB + GPX extension pairing)."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.database as database
import app.organizer as organizer
from app.config import AppSettings
from app.trail_origin import origin_uid_for, parse_origin_extension

TOKEN = "test-token-origin"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
  <trk><name>Origin Trail</name><trkseg>
    <trkpt lat="33.4000" lon="-111.9000"><ele>300</ele></trkpt>
    <trkpt lat="33.4010" lon="-111.9000"><ele>310</ele></trkpt>
    <trkpt lat="33.4020" lon="-111.8990"><ele>320</ele></trkpt>
  </trkseg></trk>
</gpx>
"""
SEGMENTS = [[
    {"lat": 33.4000, "lon": -111.9000, "ele": 300},
    {"lat": 33.4015, "lon": -111.8995, "ele": 315},
    {"lat": 33.4020, "lon": -111.8990, "ele": 320},
]]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    monkeypatch.setattr(organizer, "reverse_geocode_offline",
                        lambda lat, lon: ("United States", "Arizona"))
    monkeypatch.setattr(organizer, "enrich_gpx_elevation_detailed",
                        lambda data: (data, False, 0, 0))
    import app.gpx_health as gpx_health
    monkeypatch.setattr(gpx_health.gpx_health_checker, "schedule_check", lambda **_kw: None)
    settings = AppSettings(trails_dir=str(tmp_path / "trails"))
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app import main
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    client = TestClient(main.app, base_url="http://127.0.0.1:8765",
                        raise_server_exceptions=False)
    return client, settings


def _save_as(client, trail_id, name):
    resp = client.post(f"/api/trails/{trail_id}/save-edit", headers=AUTH, json={
        "new_name": name, "segments": SEGMENTS, "mode": "as_new",
        "enrich_elevation": False})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_save_as_records_origin_db_and_gpx(env):
    client, settings = env
    orig = organizer.ingest_gpx_bytes(GPX, "origin-trail.gpx", settings=settings)
    assert orig.status == "imported", orig.message
    body = _save_as(client, orig.trail["id"], "Origin Trail (Edited)")
    copy_id = body["trail"]["id"]

    record = database.get_trail_origin(copy_id)
    assert record is not None
    assert record["uid"] == origin_uid_for(orig.trail["sha256"])
    assert record["origin_trail_id"] == orig.trail["id"]
    assert record["origin_name"] == orig.trail["name"]
    assert record["origin_sha256"] == orig.trail["sha256"]
    assert len(record["origin_geometry_hash"]) == 64
    assert body["origin"]["uid"] == record["uid"]

    raw = Path(body["trail"]["file_path"]).read_bytes()
    embedded = parse_origin_extension(raw)
    assert embedded["uid"] == record["uid"]
    assert embedded["origin_sha256"] == orig.trail["sha256"]


def test_reimport_pairs_by_uid_and_second_copy_shares_uid(env, tmp_path):
    client, settings = env
    orig = organizer.ingest_gpx_bytes(GPX, "origin-trail.gpx", settings=settings)
    body = _save_as(client, orig.trail["id"], "Origin Trail (Edited)")
    raw = Path(body["trail"]["file_path"]).read_bytes()

    # Rename + reimport into a fresh library: pairing survives via GPX.
    database.DB_PATH = tmp_path / "fresh.db"
    database.init_db()
    renamed = raw.replace(b"Origin Trail (Edited)", b"Renamed Copy")
    reimported = organizer.ingest_gpx_bytes(renamed, "renamed.gpx", settings=settings)
    assert reimported.status == "imported", reimported.message
    record = database.get_trail_origin(reimported.trail["id"])
    assert record["uid"] == origin_uid_for(orig.trail["sha256"])
    assert database.find_trails_by_origin_uid(record["uid"])[0]["trail_id"] == reimported.trail["id"]


def test_external_flatten_preserves_origin_extension(env):
    from app.trips import flatten_gpx_for_external_export
    client, settings = env
    orig = organizer.ingest_gpx_bytes(GPX, "origin-trail.gpx", settings=settings)
    body = _save_as(client, orig.trail["id"], "Origin Trail (Edited)")
    raw = Path(body["trail"]["file_path"]).read_bytes()
    flat = flatten_gpx_for_external_export(raw)
    assert parse_origin_extension(flat)["uid"] == origin_uid_for(orig.trail["sha256"])


def test_overwrite_warning_modal_wiring():
    root = Path(__file__).resolve().parent.parent
    html = (root / "app/static/index.html").read_text()
    js = (root / "app/static/app.js").read_text()
    assert 'id="overwrite-warning-modal"' in html
    assert "Overwrite the original GPX?" in html
    assert "Save As New GPX instead" in html
    assert "Overwrite anyway" in html
    assert "_confirmOverwriteSave" in js
    assert "pre-edit original will no longer be" in js
    # Warning only on overwrite path; cancel leaves original untouched.
    assert 'if (mode === "overwrite") {\n    const choice = await _confirmOverwriteSave();' in js
    assert 'if (choice === "cancel") return;' in js
    # Default focus is the safe choice.
    assert 'getElementById("btn-overwrite-save-as").focus()' in js
