"""Editor backend: HR/waypoint/track carry-through, monotonic restamp,
shape-aware downsampling, enrich_elevation flag, dropped-data warnings.

All offline: DEM enrichment is mocked at app.main.enrich_gpx_elevation
(the save-edit call site) and organizer's ingest auto-enrich is mocked
to prove the editor never triggers it.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gpxpy
import pytest
from fastapi.testclient import TestClient

import app.database as database
import app.organizer as organizer
from app.config import AppSettings

TOKEN = "editor-backend-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE_TIME = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def ingest_env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    monkeypatch.setattr(
        organizer, "reverse_geocode_offline", lambda lat, lon: ("United States", "Arizona")
    )
    import app.gpx_health as gpx_health

    monkeypatch.setattr(gpx_health.gpx_health_checker, "schedule_check", lambda **_kw: None)
    # Ingesting originals must never hit the DEM in tests.
    monkeypatch.setattr(organizer, "enrich_gpx_elevation_detailed", lambda data: (data, False, 0, 0))
    return AppSettings(trails_dir=str(tmp_path / "trails"))


@pytest.fixture()
def client(monkeypatch, ingest_env):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app import main

    monkeypatch.setattr(main, "load_settings", lambda: ingest_env)
    return TestClient(main.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def _ingest(data: bytes, name: str, settings) -> int:
    res = organizer.ingest_gpx_bytes(data, name, settings=settings)
    assert res.status == "imported", res.message
    return res.trail["id"]


def _saved_gpx(client, trail_id: int, payload: dict):
    resp = client.post(f"/api/trails/{trail_id}/save-edit", headers=AUTH, json=payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "imported", body
    return body, gpxpy.parse(Path(body["trail"]["file_path"]).read_text())


MULTI_TRACK_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1"
     xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">
  <wpt lat="33.4010" lon="-111.9000"><ele>305.5</ele><name>Water</name>
    <desc>Spring by the trail</desc><sym>Water Source</sym></wpt>
  <trk><name>Morning Loop</name><desc>First track desc</desc>
    <trkseg>
      <trkpt lat="33.4000" lon="-111.9000"><ele>300</ele>
        <time>2026-06-01T15:00:00Z</time>
        <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>120</gpxtpx:hr>
        <gpxtpx:cad>80</gpxtpx:cad></gpxtpx:TrackPointExtension></extensions></trkpt>
      <trkpt lat="33.4010" lon="-111.9000"><ele>310</ele>
        <time>2026-06-01T15:01:00Z</time>
        <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>135</gpxtpx:hr>
        </gpxtpx:TrackPointExtension></extensions></trkpt>
      <trkpt lat="33.4020" lon="-111.8990"><ele>320</ele>
        <time>2026-06-01T15:02:00Z</time></trkpt>
    </trkseg>
    <trkseg>
      <trkpt lat="33.4030" lon="-111.8990"><ele>330</ele>
        <time>2026-06-01T15:03:00Z</time>
        <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>140</gpxtpx:hr>
        </gpxtpx:TrackPointExtension></extensions></trkpt>
      <trkpt lat="33.4040" lon="-111.8980"><ele>340</ele>
        <time>2026-06-01T15:04:00Z</time></trkpt>
    </trkseg>
  </trk>
  <trk><name>Evening Spur</name><desc>Second track desc</desc>
    <trkseg>
      <trkpt lat="33.4100" lon="-111.8900"><ele>400</ele>
        <time>2026-06-01T23:00:00Z</time>
        <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>99</gpxtpx:hr>
        </gpxtpx:TrackPointExtension></extensions></trkpt>
      <trkpt lat="33.4110" lon="-111.8890"><ele>420</ele>
        <time>2026-06-01T23:02:00Z</time></trkpt>
    </trkseg>
  </trk>
  <rte><name>Planned</name>
    <rtept lat="33.4000" lon="-111.9000"/><rtept lat="33.4050" lon="-111.8950"/>
  </rte>
</gpx>
"""


def _point_hr(pt) -> float | None:
    for ext in pt.extensions or []:
        for el in ext.iter():
            if el.tag.split("}")[-1].lower() == "hr" and el.text:
                return float(el.text)
    return None


def test_hr_waypoint_track_multitrack_round_trip(client, ingest_env):
    trail_id = _ingest(MULTI_TRACK_GPX, "multi.gpx", ingest_env)
    resp = client.get(f"/api/trails/{trail_id}/editable", headers=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # Multi-track structure + per-track metadata.
    assert body["segment_track_indexes"] == [0, 0, 1]
    assert [t["name"] for t in body["tracks"]] == ["Morning Loop", "Evening Spur"]
    assert [t["desc"] for t in body["tracks"]] == ["First track desc", "Second track desc"]
    # HR carried per point (None where absent).
    assert [p["hr"] for p in body["segments"][0]] == [120, 135, None]
    assert body["segments"][2][0]["hr"] == 99
    # Waypoint ele/desc/sym carried.
    (wp,) = body["waypoints"]
    assert wp["ele"] == 305.5
    assert wp["desc"] == "Spring by the trail"
    assert wp["sym"] == "Water Source"
    # Cadence + route-alongside-tracks are disclosed, not silently dropped.
    warnings = " ".join(body["dropped_data_warnings"])
    assert "cad" in warnings
    assert "route" in warnings.lower()

    saved_body, gpx = _saved_gpx(
        client,
        trail_id,
        {
            "new_name": "Multi Edited",
            "segments": body["segments"],
            "segment_origins": body["segment_origins"],
            "segment_track_indexes": body["segment_track_indexes"],
            "tracks": body["tracks"],
            "waypoints": body["waypoints"],
            "enrich_elevation": False,
        },
    )
    assert saved_body["elevation_missing"] == 0
    assert saved_body["elevation_warning"] == ""
    assert [t.name for t in gpx.tracks] == ["Morning Loop", "Evening Spur"]
    assert [t.description for t in gpx.tracks] == ["First track desc", "Second track desc"]
    assert [len(t.segments) for t in gpx.tracks] == [2, 1]
    assert [_point_hr(p) for p in gpx.tracks[0].segments[0].points] == [120.0, 135.0, None]
    assert _point_hr(gpx.tracks[1].segments[0].points[0]) == 99.0
    (saved_wp,) = gpx.waypoints
    assert saved_wp.elevation == 305.5
    assert saved_wp.description == "Spring by the trail"
    assert saved_wp.symbol == "Water Source"
    assert saved_wp.name == "Water"


def test_save_backward_compatible_without_track_fields(client, ingest_env):
    trail_id = _ingest(MULTI_TRACK_GPX, "multi.gpx", ingest_env)
    _body, gpx = _saved_gpx(
        client,
        trail_id,
        {
            "new_name": "Legacy Edit",
            "segments": [
                [
                    {"lat": 33.400, "lon": -111.900, "ele": 300.0},
                    {"lat": 33.401, "lon": -111.900, "ele": 310.0},
                ],
                [
                    {"lat": 33.402, "lon": -111.899, "ele": 320.0},
                    {"lat": 33.403, "lon": -111.899, "ele": 330.0},
                ],
            ],
            "waypoints": [{"lat": 33.401, "lon": -111.900, "name": "WP", "sym": "Flag"}],
        },
    )
    assert len(gpx.tracks) == 1
    assert gpx.tracks[0].name == "Legacy Edit"
    assert len(gpx.tracks[0].segments) == 2
    assert gpx.waypoints[0].symbol == "Flag"


def _seg_with_offsets(offsets, lat0=33.400):
    return [
        {
            "lat": lat0 + i * 0.001,
            "lon": -111.900,
            "ele": 300.0 + i * 10,
            "time": (BASE_TIME + timedelta(seconds=s)).isoformat() if s is not None else None,
        }
        for i, s in enumerate(offsets)
    ]


def test_monotonic_restamp_reversed_preserves_duration_and_spacing(client, ingest_env):
    trail_id = _ingest(MULTI_TRACK_GPX, "multi.gpx", ingest_env)
    # Points reversed: timestamps travelled with them (60, 30, 10, 0).
    # Original legs took 10s, 20s, 30s; traversed in reverse they take
    # 30s, 20s, 10s, total still 60s, strictly increasing.
    _body, gpx = _saved_gpx(
        client,
        trail_id,
        {"new_name": "Reversed Edit", "segments": [_seg_with_offsets([60, 30, 10, 0])]},
    )
    times = [p.time for p in gpx.tracks[0].segments[0].points]
    assert all(b > a for a, b in zip(times, times[1:]))
    assert (times[-1] - times[0]).total_seconds() == 60
    assert [(b - a).total_seconds() for a, b in zip(times, times[1:])] == [30, 20, 10]
    assert times[0] == BASE_TIME


def test_monotonic_restamp_out_and_back_splice(client, ingest_env):
    trail_id = _ingest(MULTI_TRACK_GPX, "multi.gpx", ingest_env)
    # Out 0->60 then spliced return carrying 60->0: traversal is 120s.
    _body, gpx = _saved_gpx(
        client,
        trail_id,
        {
            "new_name": "Splice Edit",
            "segments": [_seg_with_offsets([0, 30, 60, 30, 0])],
        },
    )
    times = [p.time for p in gpx.tracks[0].segments[0].points]
    assert all(b > a for a, b in zip(times, times[1:]))
    assert (times[-1] - times[0]).total_seconds() == 120


def test_monotonic_missing_and_absent_times(client, ingest_env):
    trail_id = _ingest(MULTI_TRACK_GPX, "multi.gpx", ingest_env)
    _body, gpx = _saved_gpx(
        client,
        trail_id,
        {
            "new_name": "Gap Edit",
            "segments": [
                _seg_with_offsets([0, None, 60]),          # interpolated midpoint
                _seg_with_offsets([None, None, None], lat0=33.410),  # stays timeless
                _seg_with_offsets([0, None, None], lat0=33.420),     # single stamp dropped
            ],
            "segment_track_indexes": [0, 0, 0],
        },
    )
    segs = gpx.tracks[0].segments
    gap_times = [p.time for p in segs[0].points]
    assert gap_times[1] == BASE_TIME + timedelta(seconds=30)
    assert all(p.time is None for p in segs[1].points)
    assert all(p.time is None for p in segs[2].points)


def _switchback_gpx(n_leg: int = 1000, route: bool = False) -> bytes:
    # Two straight legs meeting at a sharp apex far from the start-end
    # chord; Douglas-Peucker must keep the apex vertex.
    apex = (33.4100, -111.8900)
    start, end = (33.4000, -111.9000), (33.4000, -111.8800)
    pts = []
    for i in range(n_leg):
        f = i / n_leg
        pts.append((start[0] + f * (apex[0] - start[0]), start[1] + f * (apex[1] - start[1])))
    pts.append(apex)
    for i in range(1, n_leg + 1):
        f = i / n_leg
        pts.append((apex[0] + f * (end[0] - apex[0]), apex[1] + f * (end[1] - apex[1])))
    body = "".join(
        f'<{"rtept" if route else "trkpt"} lat="{lat:.6f}" lon="{lon:.6f}">'
        f"<ele>{300 + i % 50}</ele></{'rtept' if route else 'trkpt'}>"
        for i, (lat, lon) in enumerate(pts)
    )
    inner = (
        f"<rte><name>Switchback Route</name>{body}</rte>"
        if route
        else f"<trk><name>Switchback</name><trkseg>{body}</trkseg></trk>"
    )
    return (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f"{inner}</gpx>"
    ).encode()


def test_downsample_dp_keeps_switchback_apex_and_cap_500(client, ingest_env):
    trail_id = _ingest(_switchback_gpx(), "switch.gpx", ingest_env)
    body = client.get(f"/api/trails/{trail_id}/editable", headers=AUTH).json()
    seg = body["segments"][0]
    assert body["downsampled"] is True
    assert body["original_point_count"] == 2001
    assert len(seg) <= 500
    assert body["editable_point_count"] == len(seg)
    assert "2001" in body["downsample_notice"]
    assert str(len(seg)) in body["downsample_notice"]
    assert "500" in body["downsample_notice"]
    # Apex vertex survived shape-aware simplification.
    assert any(abs(p["lat"] - 33.4100) < 1e-9 and abs(p["lon"] + 111.8900) < 1e-9 for p in seg)
    # Endpoints preserved.
    assert seg[0]["lat"] == 33.4000 and seg[-1]["lon"] == -111.8800


def test_downsample_applies_to_routes(client, ingest_env):
    trail_id = _ingest(_switchback_gpx(route=True), "route.gpx", ingest_env)
    body = client.get(f"/api/trails/{trail_id}/editable", headers=AUTH).json()
    assert body["downsampled"] is True
    assert len(body["segments"][0]) <= 500
    assert body["tracks"][0]["name"] == "Switchback Route"
    assert any(abs(p["lat"] - 33.4100) < 1e-9 for p in body["segments"][0])


def test_downsample_cap_boundary_500_kept_501_reduced(client, ingest_env):
    def straight(n: int, lon: float = -111.900) -> bytes:
        pts = "".join(
            f'<trkpt lat="{33.400 + i * 0.0001:.6f}" lon="{lon}"><ele>{300 + i}</ele></trkpt>'
            for i in range(n)
        )
        return (
            '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
            f"<trk><name>Straight {n}</name><trkseg>{pts}</trkseg></trk></gpx>"
        ).encode()

    at_cap = _ingest(straight(500), "s500.gpx", ingest_env)
    body = client.get(f"/api/trails/{at_cap}/editable", headers=AUTH).json()
    assert body["downsampled"] is False
    assert len(body["segments"][0]) == 500

    over_cap = _ingest(straight(501, lon=-111.850), "s501.gpx", ingest_env)
    body = client.get(f"/api/trails/{over_cap}/editable", headers=AUTH).json()
    assert body["downsampled"] is True
    assert len(body["segments"][0]) == 500


class _FakeDem:
    """Mock DEM enrich: fills every point's elevation, records calls."""

    def __init__(self, fail: bool = False):
        self.calls = 0
        self.thread_ids: list[int] = []
        self.fail = fail

    def __call__(self, data: bytes):
        self.calls += 1
        self.thread_ids.append(threading.get_ident())
        if self.fail:
            return data, False
        gpx = gpxpy.parse(data.decode("utf-8-sig"))
        i = 0
        for trk in gpx.tracks:
            for seg in trk.segments:
                for p in seg.points:
                    p.elevation = 900.0 + i
                    i += 1
        return gpx.to_xml().encode("utf-8"), True


def _no_ele_segment(n: int = 4, lat0: float = 33.400):
    return [
        {"lat": lat0 + i * 0.001, "lon": -111.900, "ele": None} for i in range(n)
    ]


def test_enrich_flag_off_makes_no_dem_call_and_warns(client, ingest_env, monkeypatch):
    from app import main

    dem = _FakeDem()
    organizer_calls = []
    monkeypatch.setattr(main, "enrich_gpx_elevation", dem)
    monkeypatch.setattr(
        organizer,
        "enrich_gpx_elevation_detailed",
        lambda data: organizer_calls.append(1) or (data, False, 0, 0),
    )
    trail_id = _ingest(MULTI_TRACK_GPX, "multi.gpx", ingest_env)
    body, gpx = _saved_gpx(
        client,
        trail_id,
        {
            "new_name": "No Ele Edit",
            "segments": [_no_ele_segment()],
            "enrich_elevation": False,
        },
    )
    assert dem.calls == 0
    assert organizer_calls == []  # ingest auto-enrich must not override the flag
    assert body["elevation_filled"] == 0
    assert body["elevation_missing"] == 4
    assert "missing for 4 of 4" in body["elevation_warning"]
    assert all(p.elevation is None for p in gpx.tracks[0].segments[0].points)


def test_enrich_flag_on_fills_holes_in_executor(client, ingest_env, monkeypatch):
    from app import main

    dem = _FakeDem()
    monkeypatch.setattr(main, "enrich_gpx_elevation", dem)
    trail_id = _ingest(MULTI_TRACK_GPX, "multi.gpx", ingest_env)
    seg = _no_ele_segment()
    seg[1]["ele"] = 123.0  # existing elevation must not be overwritten
    body, gpx = _saved_gpx(
        client,
        trail_id,
        {"new_name": "Filled Edit", "segments": [seg], "enrich_elevation": True},
    )
    assert dem.calls == 1
    # XML build/enrich ran off the request (event-loop/test) thread.
    assert dem.thread_ids and dem.thread_ids[0] != threading.get_ident()
    assert body["elevation_filled"] == 3
    assert body["elevation_missing"] == 0
    assert body["elevation_warning"] == ""
    eles = [p.elevation for p in gpx.tracks[0].segments[0].points]
    assert eles[1] == 123.0
    assert all(e is not None for e in eles)


def test_enrich_flag_on_dem_failure_reports_holes(client, ingest_env, monkeypatch):
    from app import main

    dem = _FakeDem(fail=True)
    monkeypatch.setattr(main, "enrich_gpx_elevation", dem)
    trail_id = _ingest(MULTI_TRACK_GPX, "multi.gpx", ingest_env)
    body, _gpx = _saved_gpx(
        client,
        trail_id,
        {
            "new_name": "Unfilled Edit",
            "segments": [_no_ele_segment()],
            "enrich_elevation": True,
        },
    )
    assert dem.calls == 1
    assert body["elevation_filled"] == 0
    assert body["elevation_missing"] == 4
    assert "missing for 4 of 4" in body["elevation_warning"]
