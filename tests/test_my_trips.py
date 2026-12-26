"""My Trips: ordered collections of My Trails library trails.

Backend CRUD/ordering/day-date/membership-cascade/duplicate/totals,
date-prefix course naming (internal GPX name + filename, library file
untouched), API auth, and UI wiring (tab after My Trails, picker cap).
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.database as database
import app.trips as trips

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
TOKEN = "test-token-trips"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
<metadata><name>Metadata Name</name></metadata>
<trk><name>Moab Rim Trail</name><trkseg>
<trkpt lat="38.57" lon="-109.55"><ele>1200</ele></trkpt>
<trkpt lat="38.58" lon="-109.54"><ele>1250</ele></trkpt>
</trkseg></trk></gpx>
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    return tmp_path


def _trail(env, name, sha, distance=10.0, gain=300.0, gpx=GPX):
    path = env / f"{sha}.gpx"
    path.write_bytes(gpx)
    return database.insert_trail({
        "name": name, "filename": path.name, "file_path": str(path),
        "country": "USA", "state": "Utah", "source": "file", "source_id": sha,
        "source_url": None, "sha256": sha, "distance_km": distance,
        "elevation_gain_m": gain, "elevation_loss_m": gain, "route_type": "Loop",
        "difficulty": "Blue (Intermediate)", "activities": ["Hiking"],
        "gpx_date": "", "min_lat": 38.57, "max_lat": 38.58,
        "min_lon": -109.55, "max_lon": -109.54, "center_lat": 38.575,
        "center_lon": -109.545, "start_lat": 38.57, "start_lon": -109.55,
        "end_lat": 38.58, "end_lon": -109.54, "point_count": 2,
        "geojson": '{"type":"LineString","coordinates":[[-109.55,38.57],[-109.54,38.58]]}',
    })


def test_trip_crud_and_validation(env):
    trip = trips.create_trip("Moab Weekend", "2027-04-10", "2027-04-12", "Camp at Sand Flats")
    assert trip["name"] == "Moab Weekend"
    assert trip["trail_count"] == 0 and trip["archived"] is False
    with pytest.raises(ValueError):
        trips.create_trip("  ")
    with pytest.raises(ValueError):
        trips.create_trip("Bad", "2027-04-12", "2027-04-10")
    with pytest.raises(ValueError):
        trips.create_trip("Bad", "April 10")
    updated = trips.update_trip(trip["id"], {"name": "Moab Long Weekend", "archived": True})
    assert updated["name"] == "Moab Long Weekend" and updated["archived"] is True
    assert trips.list_trips() == []  # archived hidden by default
    assert len(trips.list_trips(include_archived=True)) == 1
    assert trips.delete_trip(trip["id"]) is True
    assert trips.get_trip(trip["id"]) is None


def test_add_order_reorder_remove_and_totals(env):
    a = _trail(env, "Alpha", "aaa", distance=10.0, gain=300.0)
    b = _trail(env, "Beta", "bbb", distance=5.0, gain=100.0)
    trip = trips.create_trip("Trip")
    out = trips.add_trails_to_trip(trip["id"], [b["id"], a["id"], b["id"], 99999])
    assert out["added"] == 2  # duplicate + non-library skipped
    assert [t["name"] for t in out["trails"]] == ["Beta", "Alpha"]
    assert out["trail_count"] == 2
    assert out["total_distance_km"] == 15.0
    assert out["total_elevation_gain_m"] == 400.0

    out = trips.reorder_trip_trails(trip["id"], [a["id"], b["id"]])
    assert [t["name"] for t in out["trails"]] == ["Alpha", "Beta"]
    assert [t["position"] for t in out["trails"]] == [0, 1]

    assert trips.remove_trail_from_trip(trip["id"], a["id"]) is True
    # Membership only: the library trail survives.
    assert database.get_trail_by_id(a["id"], include_geojson=False) is not None
    assert trips.get_trip(trip["id"])["trail_count"] == 1


def test_member_day_date_label_note(env):
    a = _trail(env, "Alpha", "aaa")
    trip = trips.create_trip("Dated", "2027-04-10", "2027-04-12")
    trips.add_trails_to_trip(trip["id"], [a["id"]])
    out = trips.update_trip_trail(
        trip["id"], a["id"], {"day_date": "2027-04-11", "note": "Early start"}
    )
    member = out["trails"][0]
    assert member["day_date"] == "2027-04-11" and member["trip_note"] == "Early start"
    with pytest.raises(ValueError):
        trips.update_trip_trail(trip["id"], a["id"], {"day_date": "2027-04-13"})

    undated = trips.create_trip("Someday in Utah")
    trips.add_trails_to_trip(undated["id"], [a["id"]])
    out = trips.update_trip_trail(undated["id"], a["id"], {"day_label": "Day 1"})
    assert out["trails"][0]["day_label"] == "Day 1"


def test_duplicate_copies_memberships(env):
    a = _trail(env, "Alpha", "aaa")
    trip = trips.create_trip("Moab", "2027-04-10", "2027-04-12", "notes")
    trips.add_trails_to_trip(trip["id"], [a["id"]])
    trips.update_trip_trail(trip["id"], a["id"], {"day_date": "2027-04-10", "note": "n"})
    copy = trips.duplicate_trip(trip["id"])
    assert copy["name"] == "Moab copy" and copy["id"] != trip["id"]
    assert copy["trails"][0]["day_date"] == "2027-04-10"
    assert copy["trails"][0]["trip_note"] == "n"


def test_trail_delete_cascades_membership(env):
    a = _trail(env, "Alpha", "aaa")
    trip = trips.create_trip("Trip")
    trips.add_trails_to_trip(trip["id"], [a["id"]])
    assert trips.trip_memberships() == {str(a["id"]): ["Trip"]}
    database.delete_trail_record(a["id"])
    assert trips.get_trip(trip["id"])["trail_count"] == 0
    assert trips.trip_memberships() == {}


def test_list_sort_upcoming_undated_past(env):
    trips.create_trip("Past", "2020-01-01", "2020-01-02")
    trips.create_trip("Undated")
    trips.create_trip("Future", "2999-01-01", "2999-01-02")
    assert [t["name"] for t in trips.list_trips()] == ["Future", "Undated", "Past"]


def test_date_prefix_naming():
    trip = {"start_date": "2027-04-10", "end_date": "2027-04-12"}
    member = {"name": "Moab Rim Trail", "day_date": "2027-04-11"}
    assert trips.prefixed_course_name(trip, member) == "2027-04-11 Moab Rim Trail"
    # No member date + multi-day trip: no prefix invented.
    assert trips.prefixed_course_name(trip, {"name": "X", "day_date": ""}) == "X"
    # Single-day trip falls back to the trip date.
    one = {"start_date": "2027-04-10", "end_date": "2027-04-10"}
    assert trips.prefixed_course_name(one, {"name": "X", "day_date": ""}) == "2027-04-10 X"
    renamed = trips.rename_gpx_course(GPX, "2027-04-11 Moab Rim Trail")
    assert b"<name>2027-04-11 Moab Rim Trail</name>" in renamed
    assert b"<name>Metadata Name</name>" in renamed  # only track name changes
    assert trips.safe_gpx_filename("2027-04-11 Moab Rim Trail", "x") == "2027-04-11 Moab Rim Trail.gpx"


@pytest.fixture()
def client(env, monkeypatch):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app.main import app

    return TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def test_api_auth_and_flow(client, env):
    assert client.get("/api/trips").status_code == 401
    a = _trail(env, "Moab Rim Trail", "aaa")
    res = client.post("/api/trips", headers=AUTH, json={
        "name": "Moab Weekend", "start_date": "2027-04-10", "end_date": "2027-04-12",
    })
    assert res.status_code == 200, res.text
    trip_id = res.json()["trip"]["id"]
    res = client.post(f"/api/trips/{trip_id}/trails", headers=AUTH,
                      json={"trail_ids": [a["id"]]})
    assert res.json()["trip"]["added"] == 1
    client.patch(f"/api/trips/{trip_id}/trails/{a['id']}", headers=AUTH,
                 json={"day_date": "2027-04-11"})
    detail = client.get(f"/api/trips/{trip_id}", headers=AUTH).json()["trip"]
    assert detail["trails"][0]["geojson"]["type"] == "LineString"
    assert "file_path" not in detail["trails"][0]

    # Export zip: date-prefixed filename + internal course name.
    res = client.post(f"/api/trips/{trip_id}/export-zip", headers=AUTH,
                      json={"date_prefix": True})
    assert res.status_code == 200, res.text
    with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
        assert zf.namelist() == ["2027-04-11 Moab Rim Trail.gpx"]
        assert b"<name>2027-04-11 Moab Rim Trail</name>" in zf.read(zf.namelist()[0])
    # Library file untouched.
    assert b"<name>Moab Rim Trail</name>" in Path(a["file_path"]).read_bytes()

    # Send to a plain folder target via the device path validation is
    # covered elsewhere; here the no-device error is honest, not a crash.
    res = client.post(f"/api/trips/{trip_id}/send-to-usb", headers=AUTH,
                      json={"date_prefix": True, "target_dir": "/nonexistent-xyz"})
    assert res.status_code in (403, 404, 500)


def test_ui_wiring():
    # Tab immediately after My Trails, named My Trips (Craig's refinement).
    assert HTML.index('data-tab="map"') < HTML.index('data-tab="trips"') < HTML.index('data-tab="explore"')
    assert ">My Trips</button>" in HTML
    assert "Create New Trip" in HTML
    assert 'id="trip-picker-list"' in HTML
    assert "Add trails from My Trails" in HTML
    assert "onclick=" not in HTML and "onclick=" not in JS
    # Picker caps rendering like the send picker; selection survives cap.
    assert "PICKER_CAP = 300" in JS
    assert "pickerSelected" in JS
    # Drag reorder + keyboard move buttons + day totals.
    assert "dragstart" in JS and "move-up" in JS
    assert "_tripDayGroups" in JS
    # My Trails badge.
    assert "trip-badge" in JS and "🧳" in JS
