"""Save vs Save As for editor/combined plan + per-trail endpoint markers."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.database as database
import app.gpx_health as gpx_health
import app.organizer as organizer
from app.config import AppSettings
from app.main import app

TOKEN = "test-plan-save-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _gpx(name, pts):
    trkpts = "\n".join(
        f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><ele>{ele:.1f}</ele></trkpt>'
        for lat, lon, ele in pts
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">\n'
        f"<trk><name>{name}</name><trkseg>\n{trkpts}\n</trkseg></trk></gpx>\n"
    ).encode()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    trails_dir = tmp_path / "trails"
    trails_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    database.init_db()
    settings = AppSettings(trails_dir=str(trails_dir))
    for mod in ("app.config", "app.trips", "app.main"):
        monkeypatch.setattr(f"{mod}.load_settings", lambda: settings)
    monkeypatch.setattr(gpx_health.gpx_health_checker, "schedule_check", lambda **_k: None)
    monkeypatch.setattr(
        organizer, "enrich_gpx_elevation_detailed", lambda data: (data, False, 0, 0)
    )
    return settings


def _ingest(settings, name, pts):
    res = organizer.ingest_gpx_bytes(
        _gpx(name, pts), f"{name}.gpx", "file", None, None, name, False, settings
    )
    assert res.trail is not None
    return res.trail


def _edit_payload(name, mode, pts):
    return {
        "new_name": name,
        "mode": mode,
        "enrich_elevation": False,
        "segments": [[{"lat": lat, "lon": lon, "ele": ele} for lat, lon, ele in pts]],
        "segment_origins": ["original"],
        "waypoints": [],
    }


def test_editor_save_overwrites_in_place_save_as_copies(env):
    settings = env
    trail = _ingest(settings, "Plan A", [(33.5, -112.0, 400), (33.51, -112.0, 450), (33.52, -112.0, 500)])
    client = TestClient(app, base_url="http://127.0.0.1")
    trimmed = [(33.505, -112.0, 425), (33.52, -112.0, 500)]

    # Save (overwrite): same name allowed, same id/path, .bak kept.
    r = client.post(
        f"/api/trails/{trail['id']}/save-edit", headers=AUTH,
        json=_edit_payload("Plan A", "overwrite", trimmed),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["save_mode"] == "updated"
    assert body["trail"]["id"] == trail["id"]
    row = database.get_trail_by_id(trail["id"], include_geojson=False)
    assert row["file_path"] == trail["file_path"]
    assert row["point_count"] == 2
    bak = Path(trail["file_path"] + ".bak")
    assert bak.exists() and b"33.5" in bak.read_bytes()
    assert b"33.505" in Path(trail["file_path"]).read_bytes()
    assert len(database.list_trails()) == 1

    # Save again (iterative improvement): still one trail.
    r = client.post(
        f"/api/trails/{trail['id']}/save-edit", headers=AUTH,
        json=_edit_payload("Plan A", "overwrite", [(33.51, -112.0, 450), (33.52, -112.0, 500)]),
    )
    assert r.status_code == 200, r.text
    assert len(database.list_trails()) == 1

    # Save As with same filename still rejected; new name creates copy.
    r = client.post(
        f"/api/trails/{trail['id']}/save-edit", headers=AUTH,
        json=_edit_payload("Plan A", "as_new", trimmed),
    )
    assert r.status_code == 400
    r = client.post(
        f"/api/trails/{trail['id']}/save-edit", headers=AUTH,
        json=_edit_payload("Plan A Copy", "as_new", trimmed),
    )
    assert r.status_code == 200, r.text
    assert r.json()["save_mode"] == "created"
    assert r.json()["trail"]["id"] != trail["id"]
    assert len(database.list_trails()) == 2


def test_combined_save_updates_same_trail_save_as_copies(env):
    settings = env
    t1 = _ingest(settings, "Echo", [(33.52, -111.97, 500), (33.525, -111.96, 700)])
    t2 = _ingest(settings, "Piestewa", [(33.55, -112.02, 600), (33.555, -112.015, 800)])
    client = TestClient(app, base_url="http://127.0.0.1")
    trip = client.post("/api/trips", headers=AUTH, json={"name": "Linkup"}).json()["trip"]
    r = client.post(
        f"/api/trips/{trip['id']}/trails", headers=AUTH,
        json={"trail_ids": [t1["id"], t2["id"]]},
    )
    assert r.status_code == 200, r.text

    r = client.post(
        f"/api/trips/{trip['id']}/save-combined-gpx", headers=AUTH,
        json={"new_name": "Linkup Plan", "mode": "update"},
    )
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["save_mode"] == "created"
    assert first["waypoints"] >= 3  # per-trail start/end markers in GPX
    saved_id = first["trail"]["id"]
    row = database.get_trail_by_id(saved_id, include_geojson=False)
    assert row["source"] == "planned_trip"
    assert row["source_id"] == f"trip:{trip['id']}"

    # Re-save (Save): updates same trail, no duplicate.
    r = client.post(
        f"/api/trips/{trip['id']}/save-combined-gpx", headers=AUTH,
        json={"new_name": "Linkup Plan", "mode": "update"},
    )
    assert r.status_code == 200, r.text
    # Identical content may dedupe to same trail; either way no new row.
    assert r.json()["trail"]["id"] == saved_id
    plans = [t for t in database.list_trails() if t["source"] == "planned_trip"]
    assert len(plans) == 1

    trip_body = client.get(f"/api/trips/{trip['id']}", headers=AUTH).json()["trip"]
    assert trip_body["combined_saved_trail"]["id"] == saved_id

    # Save As: separate copy.
    r = client.post(
        f"/api/trips/{trip['id']}/save-combined-gpx", headers=AUTH,
        json={"new_name": "Linkup Plan Alt", "mode": "as_new"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["trail"]["id"] != saved_id
    plans = [t for t in database.list_trails() if t["source"] == "planned_trip"]
    assert len(plans) == 2


def test_marker_and_save_wiring_frontend():
    root = Path(__file__).resolve().parent.parent
    html = (root / "app/static/index.html").read_text(encoding="utf-8")
    js = (root / "app/static/app.js").read_text(encoding="utf-8")
    assert 'id="btn-ed-save"' in html and 'id="btn-ed-save-as"' in html
    # Save As New GPX is the primary (green) action; overwriting the
    # original is muted/discouraged (Craig 2027-01-01).
    assert 'class="btn btn-primary" id="btn-ed-save-as"' in html
    assert 'class="btn btn-ghost" id="btn-ed-save"' in html
    assert "Save (overwrite)" in html
    assert 'id="btn-trip-save-gpx-as"' in html
    assert "_saveEditorTrail(\"overwrite\")" in js
    assert "_saveEditorTrail(\"as_new\")" in js
    assert "ed-seg-endpoint" in js  # per-segment start/end markers in editor
    assert "_syncPlanMarkerWaypoints" in js  # markers follow trimming on save
    assert "trip-endpoints-label" in js  # labeled trip-map endpoints
    assert "Start #${idx + 1}: ${m.name}" in js
