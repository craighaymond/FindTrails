"""Regression tests for v1.0.37 code review fixes (My Trips + Snapshot EXIF/Gallery)."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "app" / "static" / "app.js"

UNNAMED_TRK_WITH_WPT = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test">
  <trk>
    <trkseg>
      <trkpt lat="38.57" lon="-109.55"><name>Summit Pt</name></trkpt>
      <trkpt lat="38.58" lon="-109.54"></trkpt>
    </trkseg>
  </trk>
  <wpt lat="38.57" lon="-109.55"><name>Trailhead Parking</name></wpt>
</gpx>
"""


def test_rename_gpx_course_never_clobbers_trkpt_or_wpt_name():
    from app.trips import rename_gpx_course

    out = rename_gpx_course(UNNAMED_TRK_WITH_WPT, "2027-04-12 Moab Rim")
    assert b"<trk><name>2027-04-12 Moab Rim</name>" in out
    assert b"<name>Summit Pt</name>" in out
    assert b"<name>Trailhead Parking</name>" in out


def test_update_trip_clears_out_of_range_member_dates_and_undated_newest_first(tmp_path: Path):
    from app import database, trips

    with (
        patch.object(database, "DATA_DIR", tmp_path),
        patch.object(database, "DB_PATH", tmp_path / "library.db"),
    ):
        database.init_db()
        gpx_path = tmp_path / "a.gpx"
        gpx_path.write_bytes(UNNAMED_TRK_WITH_WPT)
        trail = database.insert_trail({
            "name": "Moab Rim", "filename": "a.gpx", "file_path": str(gpx_path),
            "country": "USA", "state": "Utah", "source": "file", "source_id": "a",
            "source_url": None, "sha256": "sha_a", "distance_km": 5.0,
            "elevation_gain_m": 100.0, "elevation_loss_m": 100.0, "route_type": "Loop",
            "difficulty": "", "activities": ["Hiking"], "gpx_date": "",
            "min_lat": 38.57, "max_lat": 38.58, "min_lon": -109.55, "max_lon": -109.54,
            "center_lat": 38.575, "center_lon": -109.545,
            "start_lat": 38.57, "start_lon": -109.55, "end_lat": 38.58, "end_lon": -109.54,
            "point_count": 2,
            "geojson": '{"type":"LineString","coordinates":[[-109.55,38.57],[-109.54,38.58]]}',
        })

        trip = trips.create_trip("Moab", "2027-04-10", "2027-04-15")
        trips.add_trails_to_trip(trip["id"], [trail["id"]])
        trips.update_trip_trail(trip["id"], trail["id"], {"day_date": "2027-04-14"})

        # Shrink trip dates -> member date 2027-04-14 is now out of range and cleared
        updated = trips.update_trip(trip["id"], {"start_date": "2027-04-10", "end_date": "2027-04-12"})
        assert updated is not None
        assert updated.get("cleared_dates") == 1
        assert updated["trails"][0]["day_date"] == ""

        # Undated trips sort newest updated first
        u1 = trips.create_trip("Older Undated")
        time.sleep(0.02)
        u2 = trips.create_trip("Newer Undated")
        undated_names = [t["name"] for t in trips.list_trips() if not t["start_date"]]
        assert undated_names == [u2["name"], u1["name"]]


def test_send_trip_to_usb_deduplicates_colliding_filenames(tmp_path: Path):
    from app import database, main, trips

    token = "test-v37-trip-usb"
    headers = {"X-FindTrails-Token": token, "Origin": "http://127.0.0.1:8765"}
    client = TestClient(main.app, base_url="http://127.0.0.1:8765")

    f1 = tmp_path / "one.gpx"
    f2 = tmp_path / "two.gpx"
    f1.write_bytes(UNNAMED_TRK_WITH_WPT)
    f2.write_bytes(UNNAMED_TRK_WITH_WPT + b"\n")

    copied_names: list[str] = []

    def fake_copy(src: Path, target_dir: str, devices=None) -> Path:
        copied_names.append(src.name)
        return Path(target_dir) / src.name

    with (
        patch.dict(os.environ, {"FINDTRAILS_API_TOKEN": token}),
        patch.object(database, "DATA_DIR", tmp_path),
        patch.object(database, "DB_PATH", tmp_path / "library.db"),
        patch.object(main, "copy_gpx_to_device", side_effect=fake_copy),
    ):
        database.init_db()
        base = {
            "name": "Same Trail", "country": "USA", "state": "Utah", "source": "file",
            "source_url": None, "distance_km": 5.0, "elevation_gain_m": 100.0,
            "elevation_loss_m": 100.0, "route_type": "Loop", "difficulty": "",
            "activities": ["Hiking"], "gpx_date": "",
            "min_lat": 38.57, "max_lat": 38.58, "min_lon": -109.55, "max_lon": -109.54,
            "center_lat": 38.575, "center_lon": -109.545,
            "start_lat": 38.57, "start_lon": -109.55, "end_lat": 38.58, "end_lon": -109.54,
            "point_count": 2,
            "geojson": '{"type":"LineString","coordinates":[[-109.55,38.57],[-109.54,38.58]]}',
        }
        t1 = database.insert_trail({**base, "filename": "one.gpx", "file_path": str(f1), "source_id": "1", "sha256": "s1"})
        t2 = database.insert_trail({**base, "filename": "two.gpx", "file_path": str(f2), "source_id": "2", "sha256": "s2"})
        trip = trips.create_trip("Dup Names", "2027-04-12", "2027-04-12")
        trips.add_trails_to_trip(trip["id"], [t1["id"], t2["id"]])

        res = client.post(
            f"/api/trips/{trip['id']}/send-to-usb",
            headers=headers,
            json={"target_dir": str(tmp_path / "GARMIN" / "NewFiles"), "date_prefix": True},
        )
        assert res.status_code == 200, res.text
        assert copied_names == ["2027-04-12 Same Trail.gpx", "2027-04-12 Same Trail (2).gpx"]


def test_exif_dms_carry_and_frontend_v37_fixes():
    js = APP_JS.read_text(encoding="utf-8")

    # 1. _snapDmsRationals carries 60.0000" into min/deg (never outputs 60s)
    start = js.index("function _snapDmsRationals(")
    end = js.index("function _snapHasGps(")
    probe = js[start:end] + """
const r1 = _snapDmsRationals(33.99999999);
const r2 = _snapDmsRationals(33.5 + 59.99999 / 3600);
console.log(JSON.stringify({ r1, r2 }));
"""
    proc = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["r1"] == [[34, 1], [0, 1], [0, 10000]]
    assert out["r2"][2][0] < 600000

    # 2. _collectSnapshotMeta resolves trail start coords BEFORE querying terrain elevation
    c_start = js.index("function _collectSnapshotMeta(")
    c_end = js.index("const satBadge =", c_start)
    c_fn = js[c_start:c_end]
    assert c_fn.index("trail.start_lat != null") < c_fn.index("queryTerrainElevation")

    # 3. copyGalleryItem revokes its temporary blob URL
    g_start = js.index("async function copyGalleryItem(")
    g_end = js.index("async function deleteGalleryItem(")
    assert "URL.revokeObjectURL(tmpUrl)" in js[g_start:g_end]

    # 4. sendTripToDevice prevents double-click re-entry and exportTripZip sanitizes filename
    assert "let _tripSendInFlight = false;" in js
    assert "const safeSlug = String(trip.name" in js
