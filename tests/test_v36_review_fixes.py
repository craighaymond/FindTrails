"""Regression tests for the v1.0.36 review findings (Muse review)."""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
MAIN = (ROOT / "app" / "main.py").read_text(encoding="utf-8")

GPX = b'<gpx version="1.1"><trk><trkseg><trkpt lat="1" lon="2"/></trkseg></trk></gpx>'


# 1. Antimeridian explore plan -------------------------------------------

def test_explore_plan_antimeridian_crossing_has_tiles():
    from app.explore import plan_explore_tiles

    plan = plan_explore_tiles(-16, -15, 179.5, -179.5, refresh=True)
    assert plan["total_tiles"] > 0
    for t in plan["tiles"]:
        assert -180 <= t["west"] < 180
        assert t["east"] <= 180.0
        # tile_key tx must match the wrapped west bound
        tx = int(t["tile_key"].split(":")[1])
        assert abs(tx * 0.08 - t["west"]) < 1e-6
    # Both sides of the dateline represented
    assert any(t["west"] > 179 for t in plan["tiles"])
    assert any(t["west"] < -179 for t in plan["tiles"])


def test_explore_plan_world_bounds_still_capped():
    from app.explore import MAX_PLAN_TILES, plan_explore_tiles

    plan = plan_explore_tiles(-85, 85, -180, 180, refresh=True)
    assert 0 < plan["total_tiles"] <= MAX_PLAN_TILES


def test_explore_plan_normal_viewport_unchanged():
    from app.explore import plan_explore_tiles

    plan = plan_explore_tiles(33.4, 33.5, -111.95, -111.85, refresh=True)
    assert plan["total_tiles"] > 0
    assert all(-112.01 < t["west"] < -111.8 for t in plan["tiles"])


# 2. Bulk export > 500, streamed ------------------------------------------

def test_export_zip_over_500_trails(tmp_path: Path):
    from app.main import app

    trails = {}
    for i in range(1, 602):
        f = tmp_path / f"t{i}.gpx"
        f.write_bytes(GPX)
        trails[i] = {"id": i, "name": f"T{i}", "filename": f"t{i}.gpx",
                     "file_path": str(f)}
    token = "test-token-36"
    headers = {"X-FindTrails-Token": token, "Origin": "http://127.0.0.1:8765"}
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    with (
        patch.dict(os.environ, {"FINDTRAILS_API_TOKEN": token}),
        patch("app.main.get_trails_by_ids",
              side_effect=lambda ids, include_geojson=False: {i: trails[i] for i in ids if i in trails}),
    ):
        resp = client.post("/api/trails/export-zip", headers=headers,
                           json={"trail_ids": list(range(1, 602)), "fmt": "gpx"})
    assert resp.status_code == 200, resp.text[:200]
    assert resp.headers["x-findtrails-export-count"] == "601"
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert len(zf.namelist()) == 601


def test_export_zip_streams_temp_file_level1():
    body = MAIN[MAIN.index("def api_export_trails_zip"):]
    body = body[: body.index('@app.post("/api/library/reveal")')]
    assert "BytesIO" not in body
    assert "compresslevel=1" in body
    assert "mkstemp" in body and "FileResponse" in body
    assert "zf.write(path, arc_name)" in body
    assert "max_length=100_000" in MAIN


# 3. Send picker cap / delegation / debounce -------------------------------

def test_send_picker_capped_delegated_debounced():
    body = JS[JS.index("function renderSendTrailsList()"):]
    body = body[: body.index("async function sendTrailsToUsb")]
    assert "SEND_LIST_CAP = 300" in body
    assert "shown.slice(0, SEND_LIST_CAP)" in body
    assert "narrow the filter" in body
    assert "querySelectorAll(\".send-trail-check\")" not in body
    assert 'document.addEventListener("change"' in JS
    assert "send-trail-check" in JS
    filt = JS[JS.index('const _sendTrailFilter'):]
    assert "setTimeout(renderSendTrailsList, 120)" in filt[:600]


# 4. XML entity guard -------------------------------------------------------

def test_xml_guard_benign_doctype_and_comment_pass():
    from app.security import reject_xml_entities

    reject_xml_entities(b'<?xml version="1.0"?><!DOCTYPE gpx><gpx/>')
    reject_xml_entities(b'<!-- <!DOCTYPE x> <!ENTITY y> --><gpx/>')
    reject_xml_entities(b'<gpx><![CDATA[<!ENTITY x>]]></gpx>')
    reject_xml_entities(
        b'<!DOCTYPE gpx [<!ELEMENT gpx ANY>]><gpx/>')


def test_xml_guard_entities_rejected_all_encodings():
    from app.security import reject_xml_entities

    payloads = [
        b'<!DOCTYPE gpx [<!ENTITY x "y">]><gpx>&x;</gpx>',
        b'<!DOCTYPE gpx SYSTEM "http://evil.example/x.dtd"><gpx/>',
        b'<!DOCTYPE gpx PUBLIC "-//X//DTD//EN" "http://evil.example/x.dtd"><gpx/>',
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE gpx [<!ENTITY x "y">]><gpx>&x;</gpx>'.encode("utf-16"),
        '<!DOCTYPE gpx [<!ENTITY x "y">]><gpx/>'.encode("utf-16-le"),
        '<!DOCTYPE gpx [<!ENTITY x "y">]><gpx/>'.encode("utf-32"),
    ]
    for p in payloads:
        with pytest.raises(ValueError):
            reject_xml_entities(p)


# 5. Watcher pool isolation --------------------------------------------------

def test_watcher_uses_dedicated_executor(tmp_path: Path):
    import threading

    from app import watcher as watcher_mod
    from app.threading_pool import get_worker_pool

    w = watcher_mod.DownloadsWatcher()
    try:
        assert w._executor is not get_worker_pool()
        done = threading.Event()
        seen = {}

        def fake_process(path, key):
            seen["thread"] = threading.current_thread().name
            done.set()

        w._process_file = fake_process  # type: ignore[method-assign]
        f = tmp_path / "a.gpx"
        f.write_bytes(GPX)
        w.schedule_file(f)
        assert done.wait(timeout=5)
        assert seen["thread"].startswith("findtrails-watcher")
    finally:
        w.stop()


# 6/7. Strava pacing + bfcache (source) --------------------------------------

def test_strava_bulk_pacing_and_backoff():
    body = JS[JS.index('bgTaskStart("bulk-send-strava"'):]
    body = body[:3000]
    assert "await sleep(1000)" in body
    assert "429|rate" in body
    assert "5000, 15000, 45000" in body


def test_ui_state_bfcache_reset():
    assert 'addEventListener("pageshow"' in JS
    assert "e.persisted) _uiStateFlushedOnUnload = false" in JS


# 8. Enrich holes + corrupt settings -----------------------------------------

def test_enrich_detailed_reports_holes(monkeypatch):
    from app import elevation

    # 60 tiny 2-point segments = 120 points, no elevation; sample cap
    # drops some segments entirely -> holes must be reported, not hidden.
    segs = "".join(
        f'<trkseg><trkpt lat="{30 + i * 0.01}" lon="-111"/>'
        f'<trkpt lat="{30 + i * 0.01 + 0.001}" lon="-111"/></trkseg>'
        for i in range(60)
    )
    gpx = f'<gpx version="1.1"><trk>{segs}</trk></gpx>'.encode()

    class Resp:
        status_code = 200

        def __init__(self, n):
            self._n = n

        def json(self):
            return {"elevation": [100.0] * self._n}

    class Client:
        def get(self, url, params, timeout):
            return Resp(len(params["latitude"].split(",")))

    monkeypatch.setattr(elevation, "get_sync_client", lambda: Client())
    out, enriched, holes, total = elevation.enrich_gpx_elevation_detailed(gpx)
    assert total == 120
    assert enriched is True
    assert holes > 0  # dropped segments stay null — reported honestly
    assert out != gpx


def test_corrupt_settings_backup_rotates_and_warns(tmp_path, monkeypatch):
    from app import config

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_file)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    settings_file.write_text("{corrupt one", encoding="utf-8")
    config.load_settings()
    bak = settings_file.with_suffix(".json.corrupt")
    assert bak.read_text(encoding="utf-8") == "{corrupt one"
    assert "corrupt" in config.settings_load_warning()

    settings_file.write_text("{corrupt two", encoding="utf-8")
    config.load_settings()
    assert bak.read_text(encoding="utf-8") == "{corrupt two"  # latest kept

    config.save_settings(config.AppSettings())
    assert config.settings_load_warning() == ""
