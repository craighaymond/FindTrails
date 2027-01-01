"""Strava starred segments -> Garmin course with turn cues.

Cue detection on synthetic geometry, course GPX golden structure,
starred pagination/429 with a mocked Strava client, send-to-Garmin
with a mocked device copy, and the non-Strava library-trail path.
"""
from __future__ import annotations

import asyncio
import math
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.course as course
import app.database as database
import app.strava as strava
from app.config import AppSettings

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
TOKEN = "test-token-strava-garmin"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NS = {"g": "http://www.topografix.com/GPX/1/1"}


def _path(legs, step_m=25.0, ele=None):
    """Points from (bearing_deg, length_m) legs starting near Phoenix."""
    lat, lon = 33.40, -111.90
    pts = [(lat, lon, ele(0) if ele else None)]
    dist = 0.0
    for bearing, length in legs:
        steps = max(1, round(length / step_m))
        for _ in range(steps):
            dist += length / steps
            dlat = math.cos(math.radians(bearing)) * (length / steps) / 111320.0
            dlon = (math.sin(math.radians(bearing)) * (length / steps)
                    / (111320.0 * math.cos(math.radians(lat))))
            lat, lon = lat + dlat, lon + dlon
            pts.append((lat, lon, ele(dist) if ele else None))
    return pts


def _gpx(points, name="Synthetic", wpts=""):
    trkpts = "".join(
        f'<trkpt lat="{lat:.7f}" lon="{lon:.7f}">'
        + (f"<ele>{ele:.1f}</ele>" if ele is not None else "")
        + "</trkpt>"
        for lat, lon, ele in points)
    return (f'<?xml version="1.0"?><gpx version="1.1" '
            f'xmlns="http://www.topografix.com/GPX/1/1">{wpts}'
            f"<trk><name>{name}</name><trkseg>{trkpts}</trkseg></trk></gpx>"
            ).encode()


# ------------------------------------------------------------- cue detection

def test_cue_left_right_hairpin_straight():
    left = course.detect_turn_cues(_path([(90, 400), (0, 400)]))   # E then N
    assert [c["kind"] for c in left] == ["Left"]
    assert 300 < left[0]["distance_m"] < 500
    assert left[0]["name"].startswith("Left · ")

    right = course.detect_turn_cues(_path([(90, 400), (180, 400)]))  # E then S
    assert [c["kind"] for c in right] == ["Right"]

    hairpin = course.detect_turn_cues(_path([(90, 400), (270, 400)]))
    assert len(hairpin) == 1 and hairpin[0]["kind"].startswith("Sharp")

    straight = course.detect_turn_cues(_path([(90, 1000)]))
    assert straight == []
    gentle = course.detect_turn_cues(_path([(90, 400), (105, 400)]))
    assert gentle == []  # 15-degree bend is not a turn


def test_cue_switchback_noise_collapses():
    # Tight zigzag: alternating +-20-degree wiggles every 60 m on an
    # eastbound line must not spam cues; one real corner at the end.
    legs = [(80, 60), (100, 60)] * 6 + [(90, 200), (0, 400)]
    cues = course.detect_turn_cues(_path(legs, step_m=15.0))
    assert [c["kind"] for c in cues] == ["Left"]


def test_cue_summit_valley_and_water():
    pts = _path([(90, 2000)],
                ele=lambda d: 1000 + 120 * math.exp(-((d - 1000) / 250) ** 2))
    cues = course.detect_summit_valley_cues(pts, [])
    assert [c["kind"] for c in cues] == ["Summit"]
    assert 800 < cues[0]["distance_m"] < 1200

    flat = _path([(90, 800)])
    wpt = ('<wpt lat="33.4000000" lon="-111.8960000"><name>Spring</name>'
           "<sym>Water Source</sym></wpt>")
    _pts, water = course.extract_course_points(_gpx(flat, wpts=wpt))
    assert len(water) == 1 and water[0]["kind"] == "Water"


def test_course_gpx_golden_structure():
    pts = _path([(90, 400), (0, 400), (90, 400)])
    data, cues = course.build_course_gpx(_gpx(pts), "Golden Course")
    assert [c["kind"] for c in cues] == ["Left", "Right"]
    root = ET.fromstring(data)
    rte = root.find("g:rte", NS)
    assert rte is not None and rte.findtext("g:name", namespaces=NS) == "Golden Course"
    assert len(rte.findall("g:rtept", NS)) == len(pts)
    assert root.find("g:trk", NS) is None  # planned course, not a recording
    wpts = root.findall("g:wpt", NS)
    assert len(wpts) == 2
    assert wpts[0].findtext("g:sym", namespaces=NS) == "Left"
    assert wpts[0].findtext("g:type", namespaces=NS) == "Course Point"
    assert "km" in wpts[0].findtext("g:name", namespaces=NS)
    # Cues off: same route, no course points.
    data2, cues2 = course.build_course_gpx(_gpx(pts), "Golden", False)
    assert cues2 == [] and ET.fromstring(data2).findall("g:wpt", NS) == []


# ------------------------------------------------------------- Strava mocks

class _Resp:
    def __init__(self, status, payload, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.content = b""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeClient:
    def __init__(self, routes):
        self.routes = routes  # url-substring -> list[_Resp] (popped)
        self.calls = []

    async def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append((url, params))
        for key, queue in self.routes.items():
            if key in url:
                return queue.pop(0) if len(queue) > 1 else queue[0]
        return _Resp(404, {})


def _settings():
    return AppSettings(
        strava_client_id="1", strava_client_secret="s",
        strava_access_token="tok", strava_refresh_token="ref",
        strava_token_expires_at=9999999999, strava_athlete_id=42,
        strava_athlete_name="Craig")


def test_starred_pagination_and_429(monkeypatch):
    seg = lambda i: {"id": i, "name": f"Seg {i}", "activity_type": "Ride",
                     "distance": 1200, "total_elevation_gain": 80,
                     "average_grade": 6.5, "effort_count": 12,
                     "athlete_pr_effort": {"elapsed_time": 240,
                                           "start_date_local": "2026-11-01T08:00:00Z"}}
    client = _FakeClient({
        "/segments/starred": [
            _Resp(429, {}, {"retry-after": "0"}),   # retried
            _Resp(200, [seg(1), seg(2)]),           # page 1 (per_page=2)
            _Resp(200, [seg(3)]),                   # page 2, short -> stop
        ],
        "/routes": [_Resp(200, [{"id": 9, "name": "Starred Route", "type": 1,
                                 "distance": 10000, "elevation_gain": 200,
                                 "starred": True}])],
        "/athlete/activities": [_Resp(200, [])],
    })
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(strava, "get_async_client", lambda: client)
    monkeypatch.setattr(strava, "_STRAVA_SLEEP", fake_sleep)
    # Force small pages through the segment lister default seam.
    orig = strava.list_starred_segments

    async def small_pages(settings, headers, client_):
        return await orig(settings, headers, client_, per_page=2)

    monkeypatch.setattr(strava, "list_starred_segments", small_pages)
    items = asyncio.run(strava.list_strava_items(_settings()))
    segments = [i for i in items if i["kind"] == "Segments"]
    assert [s["strava_id"] for s in segments] == ["1", "2", "3"]
    assert segments[0]["starred"] is True
    assert segments[0]["pr_elapsed_s"] == 240
    assert segments[0]["effort_count"] == 12
    routes = [i for i in items if i["kind"] == "Routes"]
    assert routes[0]["starred"] is True  # starred routes distinguished
    starred_calls = [c for c in client.calls if "/segments/starred" in c[0]]
    assert len(starred_calls) == 3  # 429 + page1 + page2
    assert sleeps  # backoff + pacing happened


def test_segment_download_streams_and_polyline_fallback(monkeypatch):
    latlng = [[33.40 + i * 0.001, -111.90] for i in range(5)]
    client = _FakeClient({
        "/segments/7/streams": [_Resp(200, {
            "latlng": {"data": latlng}, "altitude": {"data": [300] * 5}})],
        "/segments/7": [_Resp(200, {"name": "Hill", "activity_type": "Run",
                                    "map": {"polyline": ""}})],
    })
    monkeypatch.setattr(strava, "get_async_client", lambda: client)
    data, fname = asyncio.run(
        strava.download_strava_item_gpx("Segments", "7", "Hill", _settings()))
    assert fname == "Hill.gpx" and b"Hill" in data

    # Streams unavailable -> encoded polyline geometry.
    client2 = _FakeClient({
        "/segments/8/streams": [_Resp(404, {})],
        "/segments/8": [_Resp(200, {"name": "Poly", "activity_type": "Ride",
                                    "map": {"polyline": "_p~iF~ps|U_ulLnnqC_mqNvxq`@"}})],
    })
    monkeypatch.setattr(strava, "get_async_client", lambda: client2)
    data, _ = asyncio.run(
        strava.download_strava_item_gpx("Segments", "8", "Poly", _settings()))
    assert b"38.5" in data


# ------------------------------------------------------------- send paths

@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    database.init_db()
    return tmp_path


def _client():
    from app.main import app
    return TestClient(app, base_url="http://127.0.0.1:8765",
                      raise_server_exceptions=False)


def test_strava_send_to_garmin_mock_device(env, monkeypatch):
    import app.main as main

    pts = _path([(90, 400), (0, 400)])
    gpx = _gpx(pts, name="Starred Hill")

    async def fake_download(kind, sid, name, settings):
        assert kind == "Segments" and sid == "7"
        return gpx, "Starred Hill.gpx"

    monkeypatch.setattr(strava, "download_strava_item_gpx", fake_download)
    sent = {}

    def fake_copy(staged, target_dir, devices=None):
        sent["name"] = staged.name
        sent["bytes"] = staged.read_bytes()
        sent["target"] = target_dir
        return Path(target_dir) / staged.name

    monkeypatch.setattr(main, "copy_gpx_to_device", fake_copy)
    res = _client().post("/api/strava/send-to-garmin", headers=AUTH, json={
        "kind": "Segments", "strava_id": "7", "name": "Starred Hill",
        "target_dir": "/device/GARMIN/NewFiles", "include_turn_cues": True})
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["turn_cues"] == 1 and out["imported_to_library"] is False
    assert sent["name"] == "Starred Hill.gpx"
    root = ET.fromstring(sent["bytes"])
    assert root.find("g:rte", NS) is not None
    assert root.find("g:wpt/g:sym", NS).text == "Left"
    # No library import happened.
    assert database.count_trails() == 0
    # Auth required.
    assert _client().post("/api/strava/send-to-garmin", json={
        "kind": "Segments", "strava_id": "7", "name": "x"}).status_code == 401


def test_library_trail_send_turn_cues_toggle(env, monkeypatch):
    import app.main as main

    pts = _path([(90, 400), (180, 400)])
    path = env / "trail.gpx"
    path.write_bytes(_gpx(pts, name="Library Trail"))
    trail = database.insert_trail({
        "name": "Library Trail", "filename": path.name,
        "file_path": str(path), "country": "USA", "state": "Arizona",
        "source": "file", "source_id": "lib1", "source_url": None,
        "sha256": "lib1", "distance_km": 0.8, "elevation_gain_m": 10,
        "elevation_loss_m": 10, "route_type": "One-Way", "difficulty": "",
        "activities": ["Hiking"], "gpx_date": "",
        "min_lat": 33.4, "max_lat": 33.41, "min_lon": -111.9,
        "max_lon": -111.89, "center_lat": 33.405, "center_lon": -111.895,
        "start_lat": pts[0][0], "start_lon": pts[0][1],
        "end_lat": pts[-1][0], "end_lon": pts[-1][1], "point_count": len(pts),
        "geojson": '{"type":"LineString","coordinates":[[-111.9,33.4]]}',
    })
    sent = {}

    def fake_copy(staged, target_dir, devices=None):
        sent.setdefault("files", []).append(
            (staged.name, staged.read_bytes()))
        return Path(target_dir) / staged.name

    monkeypatch.setattr(main, "copy_gpx_to_device", fake_copy)
    client = _client()
    res = client.post(f"/api/trails/{trail['id']}/send-to-usb", headers=AUTH,
                      json={"target_dir": "/device/NewFiles",
                            "include_turn_cues": True})
    assert res.status_code == 200 and res.json()["turn_cues"] == 1
    root = ET.fromstring(sent["files"][0][1])
    assert root.find("g:wpt/g:sym", NS).text == "Right"

    res = client.post(f"/api/trails/{trail['id']}/send-to-usb", headers=AUTH,
                      json={"target_dir": "/device/NewFiles",
                            "include_turn_cues": False})
    assert res.status_code == 200 and res.json()["turn_cues"] == 0
    # Original file copied untouched when cues are off.
    assert sent["files"][1][1] == path.read_bytes()


def test_device_source_send_failure_surfaces_reason(env, monkeypatch):
    """A device-imported trail that fails to send back must say why:
    trail name, source, and the underlying reason — never a bare count."""
    import app.main as main

    pts = _path([(90, 400), (180, 400)])
    path = env / "hidden-valley.gpx"
    path.write_bytes(_gpx(pts, name="Hidden Valley Via Mormon Fat Man"))
    trail = database.insert_trail({
        "name": "Hidden Valley Via Mormon Fat Man", "filename": path.name,
        "file_path": str(path), "country": "USA", "state": "Arizona",
        "source": "device:Fenix 6 Pro", "source_id": "Fenix 6 Pro:hidden.fit",
        "source_url": None, "sha256": "hv1", "distance_km": 0.8,
        "elevation_gain_m": 10, "elevation_loss_m": 10,
        "route_type": "One-Way", "difficulty": "",
        "activities": ["Hiking"], "gpx_date": "",
        "min_lat": 33.4, "max_lat": 33.41, "min_lon": -111.9,
        "max_lon": -111.89, "center_lat": 33.405, "center_lon": -111.895,
        "start_lat": pts[0][0], "start_lon": pts[0][1],
        "end_lat": pts[-1][0], "end_lon": pts[-1][1], "point_count": len(pts),
        "geojson": '{"type":"LineString","coordinates":[[-111.9,33.4]]}',
    })

    def failing_copy(staged, target_dir, devices=None):
        raise RuntimeError("Copy did not appear on device as "
                           "'Hidden Valley Via Mormon Fat Man.gpx'")

    monkeypatch.setattr(main, "copy_gpx_to_device", failing_copy)
    res = _client().post(f"/api/trails/{trail['id']}/send-to-usb",
                         headers=AUTH,
                         json={"target_dir": "/device/NewFiles",
                               "include_turn_cues": True})
    assert res.status_code == 500, res.text
    detail = res.json()["detail"]
    assert "Hidden Valley Via Mormon Fat Man" in detail
    assert "device:Fenix 6 Pro" in detail
    assert "Copy did not appear on device" in detail
    # Bulk/group/device sends surface the first failure reason too.
    assert "Failed: ${failures[0]}" in JS
    assert "failures.push" in JS


def test_strava_ui_wiring():
    assert "Starred Segments" in JS and "data-strava-garmin" in JS
    assert "sendStravaItemToGarmin" in JS
    assert 'id="strava-turn-cues"' in HTML
    assert 'id="send-turn-cues"' in HTML
    assert 'id="trip-turn-cues"' in HTML
    assert "pr_elapsed_s" in JS and "effort_count" in JS
    assert "onclick" not in JS
