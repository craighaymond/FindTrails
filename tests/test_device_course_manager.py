"""Device course manager: limits, capacity warning, offload ordering."""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import device_courses as dc
from app import devices
from app.main import app


def gpx(name: str, lat: float = 40.0, lon: float = -105.0) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">
<trk><name>{name}</name><trkseg>
<trkpt lat="{lat}" lon="{lon}"><ele>1600</ele><time>2025-06-01T10:00:00Z</time></trkpt>
<trkpt lat="{lat + 0.01}" lon="{lon}"><ele>1650</ele></trkpt>
<trkpt lat="{lat + 0.02}" lon="{lon}"><ele>1600</ele></trkpt>
</trkseg></trk></gpx>""".encode()


def make_device(tmp_path: Path, courses: dict[str, bytes]) -> Path:
    root = tmp_path / "fenix6pro"
    for folder in ("Courses", "NewFiles", "Activity"):
        (root / "GARMIN" / folder).mkdir(parents=True)
    for filename, data in courses.items():
        (root / "GARMIN" / "Courses" / filename).write_bytes(data)
    (root / "GARMIN" / "Activity" / "run.fit").write_bytes(b"activity")
    devices.confirm_device_root(str(root))
    return root


# ------------------------------------------------------------- limits

def test_limit_table_known_and_unknown_models():
    assert dc.course_limit_for_model("fenix 6 Pro")[0] == 100
    assert dc.course_limit_for_model("Fenix 7X Sapphire")[0] == 100
    assert dc.course_limit_for_model("Edge 1040")[0] == 100
    assert dc.course_limit_for_model("Edge 130 Plus")[0] == 30
    assert dc.course_limit_for_model("Edge 130")[0] == 15
    assert dc.course_limit_for_model("fenix 5 Plus")[0] == 50
    limit, source = dc.course_limit_for_model("Mystery Watch 9000")
    assert limit is None and "Unknown" in source
    # User override always wins.
    assert dc.course_limit_for_model("fenix 6 Pro", override=42) == (42, "Your setting")


def test_capacity_warning_thresholds():
    ok = dc.capacity_status(50, 100, adding=1)
    assert ok["state"] == "ok" and not ok["warn"] and not ok["would_exceed"]
    near = dc.capacity_status(96, 100, adding=1)
    assert near["state"] == "near" and near["warn"] and not near["would_exceed"]
    full = dc.capacity_status(100, 100, adding=1)
    assert full["state"] == "full" and full["would_exceed"] and full["warn"]
    over = dc.capacity_status(101, 100)
    assert over["state"] == "over"
    # A trip that pushes past the limit warns even from below it.
    trip = dc.capacity_status(98, 100, adding=5)
    assert trip["would_exceed"]
    unknown = dc.capacity_status(500, None, adding=1)
    assert unknown["state"] == "unknown" and not unknown["would_exceed"]


# ------------------------------------------------------------- listing

def test_list_courses_parses_matches_and_suggests_stale(tmp_path, monkeypatch):
    root = make_device(tmp_path, {
        "Alpha.gpx": gpx("Alpha Loop"),
        "AlphaCopy.gpx": gpx("Alpha Loop"),
        "Beta.gpx": gpx("Beta Ridge", lat=41.0),
    })
    old = time.time() - 200 * 86400
    os.utime(root / "GARMIN" / "Courses" / "Beta.gpx", (old, old))
    # Library has Alpha's exact geometry (start/end/distance).
    info = dc.parse_course_bytes(gpx("Alpha Loop"), "Alpha.gpx")
    assert info["name"] == "Alpha Loop" and info["distance_km"] > 2
    identity = info["_identity"]
    library = [{
        "id": 7, "name": "Alpha Loop",
        "start_lat": identity[0][0][0], "start_lon": identity[0][0][1],
        "end_lat": identity[0][1][0], "end_lon": identity[0][1][1],
        "distance_km": identity[1],
    }]
    out = dc.list_device_courses(root_dir=str(root), library_trails=library)
    # Activity files never count as courses.
    assert out["count"] == 3
    by_name = {c["filename"]: c for c in out["courses"]}
    alpha = by_name["Alpha.gpx"]
    assert alpha["in_library"] and alpha["library_trail_id"] == 7
    assert alpha["duplicate_on_device"]
    assert "Already in My Trails" in alpha["stale_reasons"]
    beta = by_name["Beta.gpx"]
    assert not beta["in_library"] and not beta["duplicate_on_device"]
    assert "Over 6 months old" in beta["stale_reasons"]
    assert beta["date"] == "2025-06-01"


def test_count_at_target_excludes_activities_and_backups(tmp_path):
    root = make_device(tmp_path, {"A.gpx": gpx("A"), "B.fit": b"x"})
    (root / "GARMIN" / "Courses" / "A.gpx.bak").write_bytes(b"bak")
    count, names, _device = dc.count_courses_at_target(
        str(root / "GARMIN" / "NewFiles"))
    assert count == 2 and names == {"a.gpx", "b.fit"}


# ------------------------------------------------------------- offload

def test_offload_backup_import_then_delete_order(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "BACKUPS_DIR", tmp_path / "backups")
    root = make_device(tmp_path, {"Alpha.gpx": gpx("Alpha Loop")})
    target = root / "GARMIN" / "Courses" / "Alpha.gpx"
    order: list[str] = []

    def fake_ingest(**kw):
        order.append("import")
        # Backup must already exist (and verify) before import runs.
        backups = list((tmp_path / "backups").rglob("*.bak"))
        assert backups, "backup missing at import time"
        assert hashlib.sha256(backups[0].read_bytes()).hexdigest() == \
            hashlib.sha256(gpx("Alpha Loop")).hexdigest()
        assert target.exists(), "device file deleted before import"
        return SimpleNamespace(status="imported", message="")

    def fake_delete(path):
        order.append("delete")
        Path(path).unlink()

    results = dc.offload_courses(
        [str(target)], confirm=True, _ingest=fake_ingest, _delete=fake_delete)
    assert order == ["import", "delete"]
    assert results[0]["deleted"] and results[0]["library_status"] == "imported"
    assert Path(results[0]["backup_path"]).exists()
    assert not target.exists()


def test_offload_never_deletes_without_verified_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "BACKUPS_DIR", tmp_path / "backups")
    root = make_device(tmp_path, {"Alpha.gpx": gpx("Alpha Loop")})
    target = root / "GARMIN" / "Courses" / "Alpha.gpx"
    deleted: list[str] = []

    def bad_ingest(**kw):
        return SimpleNamespace(status="error", message="parse failed")

    results = dc.offload_courses(
        [str(target)], confirm=True, _ingest=bad_ingest,
        _delete=lambda p: deleted.append(p))
    assert not results[0]["deleted"] and deleted == []
    assert target.exists(), "device file must survive a failed import"
    # Duplicate in library DOES verify a computer copy -> delete allowed.
    results = dc.offload_courses(
        [str(target)], confirm=True,
        _ingest=lambda **kw: SimpleNamespace(status="duplicate_spatial", message=""),
        _delete=lambda p: Path(p).unlink())
    assert results[0]["deleted"] and not target.exists()
    # No explicit confirm -> refused outright.
    with pytest.raises(ValueError):
        dc.offload_courses([str(target)], confirm=False)


def test_offload_real_usb_folder_roundtrip(tmp_path, monkeypatch):
    """Real FS device folder + real ingest into a temp library."""
    monkeypatch.setattr(dc, "BACKUPS_DIR", tmp_path / "backups")
    root = make_device(tmp_path, {"Alpha.gpx": gpx("Alpha Loop")})
    target = root / "GARMIN" / "Courses" / "Alpha.gpx"
    seen = {}

    def ingest(**kw):
        seen.update(kw)
        return SimpleNamespace(status="imported", message="")

    results = dc.offload_courses([str(target)], confirm=True, _ingest=ingest)
    assert results[0]["deleted"] and not target.exists()
    assert seen["source"] == "device-offload"


def test_mtp_delete_is_validated_and_env_passed(monkeypatch):
    calls = {}
    monkeypatch.setattr(
        devices, "detect_usb_gps_devices",
        lambda force_refresh=False: [{
            "name": "fenix 6 Pro", "drive": "mtp::fenix 6 Pro|Internal Storage",
            "target_dir": "mtp::fenix 6 Pro|Internal Storage|GARMIN|NewFiles",
        }])
    monkeypatch.setattr(
        devices, "_run_mtp_ps",
        lambda ps, env_vars, timeout, op="": calls.update(
            ps=ps, env=env_vars, timeout=timeout, op=op) or "deleted")
    devices.delete_device_file(
        "mtp::fenix 6 Pro|Internal Storage|GARMIN|Courses|Alpha.gpx")
    assert calls["env"]["FT_MTP_FILE"] == "Alpha.gpx"
    assert "Alpha.gpx" not in calls["ps"]  # names via env, never script text
    # WPD delete, not Shell: Explorer InvokeVerb('delete') prompts
    # for confirmation on every file (100 courses = 100 popups).
    assert "InvokeVerb" not in calls["ps"]
    assert "IPortableDeviceContent" in calls["ps"]
    assert "WpdDelete" in calls["ps"]
    # Undetected device / wrong folder fail closed before any script runs.
    calls.clear()
    with pytest.raises(PermissionError):
        devices.delete_device_file(
            "mtp::Other Watch|Internal Storage|GARMIN|Courses|Alpha.gpx")
    with pytest.raises(ValueError):
        devices.delete_device_file(
            "mtp::fenix 6 Pro|Internal Storage|GARMIN|Music|Alpha.gpx")
    assert calls == {}


# ------------------------------------------------------------- API/UI

def test_courses_api_auth_and_capacity_guard(tmp_path, monkeypatch):
    root = make_device(tmp_path, {
        f"Course {i}.gpx": gpx(f"Course {i}", lat=40.0 + i * 0.1)
        for i in range(3)
    })
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", "test-token-123")
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    assert client.get("/api/devices/courses").status_code == 401
    from app import main as main_mod

    monkeypatch.setattr(main_mod, "load_settings", lambda: SimpleNamespace(
        device_course_limit_override=3))
    # At the (overridden) limit, a send is blocked with 409 + choices
    # until explicitly confirmed.
    with pytest.raises(Exception) as excinfo:
        main_mod._check_course_capacity(
            str(root / "GARMIN" / "NewFiles"), None,
            ["New Course.gpx"], confirm_over_limit=False)
    assert excinfo.value.status_code == 409
    assert "would exceed the limit" in excinfo.value.detail["message"]
    capacity = main_mod._check_course_capacity(
        str(root / "GARMIN" / "NewFiles"), None,
        ["New Course.gpx"], confirm_over_limit=True)
    assert capacity["would_exceed"]
    # Overwriting an existing course name does not add a course.
    capacity = main_mod._check_course_capacity(
        str(root / "GARMIN" / "NewFiles"), None,
        ["Course 0.gpx"], confirm_over_limit=False)
    assert not capacity["would_exceed"]


def test_offload_api_requires_confirm(monkeypatch):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", "test-token-123")
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    res = client.post(
        "/api/devices/courses/offload",
        json={"file_paths": ["/nope.gpx"], "confirm": False},
        headers={"Authorization": "Bearer test-token-123"})
    assert res.status_code == 400
    assert "confirmation" in res.json()["detail"]


def test_manager_ui_wiring():
    html = Path("app/static/index.html").read_text(encoding="utf-8")
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    for marker in ("device-courses-modal", "btn-device-courses",
                   "device-courses-capacity", "device-course-limit-input",
                   "btn-device-courses-offload", "device-courses-sort"):
        assert marker in html, marker
    for marker in ("openDeviceCourses", "apiSendWithCapacityConfirm",
                   "/api/devices/courses/offload", "confirm_over_limit",
                   "device_course_limit_override"):
        assert marker in js, marker
    assert "onclick" not in js and "onclick" not in html
