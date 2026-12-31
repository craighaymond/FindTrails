"""Device Navigator (#17): stats, exact check, copy-first delete."""
from __future__ import annotations

from pathlib import Path

from app import device_courses as dc
from app import device_navigator as dn
from app import devices


def gpx(name: str, lat: float = 40.0, lon: float = -105.0) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">
<trk><name>{name}</name><trkseg>
<trkpt lat="{lat}" lon="{lon}"><ele>1600</ele><time>2025-06-01T10:00:00Z</time></trkpt>
<trkpt lat="{lat + 0.01}" lon="{lon}"><ele>1650</ele></trkpt>
<trkpt lat="{lat + 0.02}" lon="{lon}"><ele>1600</ele></trkpt>
</trkseg></trk></gpx>""".encode()


def make_device(tmp_path: Path) -> Path:
    root = tmp_path / "fenix6pro"
    for folder in ("Courses", "NewFiles", "Activity"):
        (root / "GARMIN" / folder).mkdir(parents=True)
    (root / "GARMIN" / "Courses" / "Alpha.gpx").write_bytes(gpx("Alpha Loop"))
    (root / "GARMIN" / "Courses" / "Beta.gpx").write_bytes(
        gpx("Beta Ridge", lat=41.0))
    (root / "GARMIN" / "Activity" / "run.gpx").write_bytes(
        gpx("Morning Run", lat=42.0))
    (root / "GARMIN" / "GarminDevice.xml").write_text(
        "<Device><Description>fenix 6 Pro</Description>"
        "<SoftwareVersion>27.00</SoftwareVersion>"
        "<UnitId>12345</UnitId></Device>")
    devices.confirm_device_root(str(root))
    return root


def library_with_alpha(tmp_path: Path) -> list[dict]:
    lib_file = tmp_path / "library" / "Alpha.gpx"
    lib_file.parent.mkdir(parents=True, exist_ok=True)
    lib_file.write_bytes(gpx("Alpha Loop"))  # byte-identical to device
    info = dc.parse_course_bytes(gpx("Alpha Loop"), "Alpha.gpx")
    identity = info["_identity"]
    return [{
        "id": 7, "name": "Alpha Loop", "file_path": str(lib_file),
        "start_lat": identity[0][0][0], "start_lon": identity[0][0][1],
        "end_lat": identity[0][1][0], "end_lon": identity[0][1][1],
        "distance_km": identity[1], "source": "created",
    }]


def test_navigator_state_stats_capacity_storage_versions(tmp_path):
    root = make_device(tmp_path)
    out = dn.navigator_state(
        root_dir=str(root), library_trails=library_with_alpha(tmp_path))
    stats = out["stats"]
    assert stats["connected"] is True
    assert stats["trail_count"] == 2
    assert stats["trail_limit"] == 100  # fenix 6 Pro table limit
    assert stats["trail_percent"] == 2.0
    assert stats["activity_count"] == 1
    # Activity storage: total size always, percent of device storage
    # when the total is known (mounted/custom folder here).
    run_size = (root / "GARMIN" / "Activity" / "run.gpx").stat().st_size
    assert stats["activity_bytes"] == run_size
    assert stats["activity_storage_percent"] == round(
        100.0 * run_size / stats["storage"]["total_bytes"], 3)
    assert stats["versions"]["software"] == "27.00"
    assert stats["versions"]["model"] == "fenix 6 Pro"
    assert stats["storage"]["free_bytes"] > 0
    assert stats["storage"]["total_bytes"] >= stats["storage"]["free_bytes"]
    assert stats["refreshed_at"]
    assert out["guidance"] is None
    assert [c["kind"] for c in out["courses"]] == ["course", "course"]
    assert out["activities"][0]["kind"] == "activity"
    assert out["library"][0]["on_device"] is True


def test_activity_storage_percent_unknown_when_total_unknown(
        tmp_path, monkeypatch):
    """Over MTP the device total is unknown: show activity size, never
    a guessed percent."""
    root = make_device(tmp_path)
    monkeypatch.setattr(dn, "_storage", lambda _root: {
        "free_bytes": None, "total_bytes": None, "used_bytes": None})
    out = dn.navigator_state(root_dir=str(root), library_trails=[])
    stats = out["stats"]
    assert stats["activity_bytes"] > 0
    assert stats["activity_storage_percent"] is None
    app_js = (Path(__file__).resolve().parent.parent
              / "app/static/app.js").read_text()
    assert "activity_storage_percent" in app_js
    assert "% of device storage" in app_js
    assert "no separate activity" in app_js


def test_navigator_limit_override_percent(tmp_path):
    root = make_device(tmp_path)
    out = dn.navigator_state(root_dir=str(root), limit_override=4,
                             library_trails=[])
    assert out["stats"]["trail_limit"] == 4
    assert out["stats"]["trail_percent"] == 50.0


def test_delete_check_exact_file_and_missing(tmp_path):
    root = make_device(tmp_path)
    alpha = str(root / "GARMIN" / "Courses" / "Alpha.gpx")
    beta = str(root / "GARMIN" / "Courses" / "Beta.gpx")
    results = dn.delete_check(
        [alpha, beta], library_trails=library_with_alpha(tmp_path))
    by_path = {r["file_path"]: r for r in results}
    assert by_path[alpha]["exact"] is True
    assert by_path[alpha]["kind"] == "file"
    assert by_path[beta]["exact"] is False
    # Check deletes nothing.
    assert Path(alpha).exists() and Path(beta).exists()


def test_delete_exact_local_copy_deletes(tmp_path):
    root = make_device(tmp_path)
    alpha = root / "GARMIN" / "Courses" / "Alpha.gpx"
    results = dn.delete_device_items(
        [str(alpha)], confirm=True, copy_first_if_missing=False,
        library_trails=library_with_alpha(tmp_path))
    assert results[0]["deleted"] is True
    assert results[0]["status"] == "deleted_exact_local_copy_exists"
    assert not alpha.exists()


def test_delete_missing_without_copy_first_keeps_device_file(tmp_path):
    root = make_device(tmp_path)
    beta = root / "GARMIN" / "Courses" / "Beta.gpx"
    results = dn.delete_device_items(
        [str(beta)], confirm=True, copy_first_if_missing=False,
        library_trails=library_with_alpha(tmp_path))
    assert results[0]["deleted"] is False
    assert results[0]["status"] == "needs_copy"
    assert beta.exists()


def test_delete_missing_copy_first_verified_then_deletes(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "BACKUPS_DIR", tmp_path / "backups")
    root = make_device(tmp_path)
    beta = root / "GARMIN" / "Courses" / "Beta.gpx"
    order: list[str] = []

    def fake_offload(paths):
        order.append("offload")
        Path(paths[0]).unlink()
        return [{"deleted": True, "library_status": "imported",
                 "backup_path": str(tmp_path / "backups" / "Beta.gpx.bak")}]

    results = dn.delete_device_items(
        [str(beta)], confirm=True, copy_first_if_missing=True,
        library_trails=library_with_alpha(tmp_path), _offload=fake_offload)
    assert order == ["offload"]
    assert results[0]["deleted"] is True
    assert results[0]["status"] == "copied_then_deleted"
    assert not beta.exists()


def test_delete_copy_failure_keeps_device_file(tmp_path):
    root = make_device(tmp_path)
    beta = root / "GARMIN" / "Courses" / "Beta.gpx"

    def failing_offload(paths):
        return [{"deleted": False, "error": "import not verified"}]

    results = dn.delete_device_items(
        [str(beta)], confirm=True, copy_first_if_missing=True,
        library_trails=[], _offload=failing_offload)
    assert results[0]["deleted"] is False
    assert results[0]["status"] == "error"
    assert beta.exists()


def test_delete_requires_confirm():
    try:
        dn.delete_device_items(["x.gpx"], confirm=False,
                               copy_first_if_missing=True)
    except ValueError as exc:
        assert "confirmation" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_platform_guidance_plain_language():
    mac = dn.platform_guidance("darwin")
    assert mac["show_openmtp"] is True
    assert "won't show up on a Mac by itself" in mac["text"]
    assert "OpenMTP" in mac["text"]
    win = dn.platform_guidance("win32")
    assert win["show_openmtp"] is False
    assert "Refresh" in win["text"]


def test_navigator_wiring():
    root = Path(__file__).resolve().parent.parent
    index = (root / "app/static/index.html").read_text()
    app_js = (root / "app/static/app.js").read_text()
    main = (root / "app/main.py").read_text()
    assert 'data-tab="devices"' in index
    assert 'id="tab-devices"' in index
    assert "Device Navigator" in index
    assert "/api/devices/navigator" in app_js
    assert "delete-check" in app_js
    assert "copy_first_if_missing" in app_js
    assert "application/x-findtrails-devnav" in app_js
    assert "Get OpenMTP (free)" in app_js
    assert "loadDeviceNavigator" in app_js
    assert '@app.get("/api/devices/navigator")' in main
    assert '@app.post("/api/devices/navigator/delete")' in main


def test_navigator_library_payload_has_filter_sort_fields(tmp_path):
    """Left-pane standard filters/sort need difficulty/type/sort fields."""
    root = make_device(tmp_path)
    lib = library_with_alpha(tmp_path)
    lib[0].update({
        "difficulty": "Blue", "activities": ["hiking"],
        "route_type": "Loop", "elevation_gain_m": 320,
        "user_rating": 5, "is_custom": True, "notes": "scramble",
        "country": "United States", "state": "Arizona",
        "created_at": "2026-12-01T00:00:00Z",
    })
    out = dn.navigator_state(root_dir=str(root), library_trails=lib)
    row = out["library"][0]
    assert row["difficulty"] == "Blue"
    assert row["activities"] == ["hiking"]
    assert row["route_type"] == "Loop"
    assert row["elevation_gain_m"] == 320
    assert row["user_rating"] == 5
    assert row["is_custom"] is True
    assert row["country"] == "United States"
    assert row["state"] == "Arizona"
    assert row["created_at"] == "2026-12-01T00:00:00Z"


def test_navigator_left_pane_reuses_my_trails_filters_and_sort():
    import re
    root = Path(__file__).resolve().parent.parent
    index = (root / "app/static/index.html").read_text()
    app_js = (root / "app/static/app.js").read_text()
    # Same trail-type + difficulty chips and sort options as My Trails.
    for chip in ("all", "custom", "device", "hiking", "bike", "horse",
                 "ohv", "ski", "loop", "oneway", "short", "long", "rated"):
        assert f'data-chip="{chip}"' in index
    assert 'id="devnav-chips"' in index
    assert 'id="devnav-diff-chips"' in index
    for tier in ("green", "blue", "black", "double", "unknown"):
        assert f'data-diff-tier="{tier}"' in index
        assert f'data-diff-count="{tier}"' in index

    def sort_options(select_id):
        block = re.search(
            rf'<select id="{select_id}".*?</select>', index, re.S).group(0)
        return re.findall(r'<option value="([^"]+)"', block)

    assert sort_options("devnav-sort") == sort_options("lib-sort")
    # Reused My Trails machinery, not a parallel implementation.
    assert "_wireTriStateChipBar(\"#devnav-chips\", devnavFilterState" in app_js
    assert "_wireDifficultyChipBar(\"#devnav-diff-chips\", devnavFilterState" in app_js
    assert "_updateDifficultyCounts(\"#devnav-diff-chips\"" in app_js
    assert "_matchesDifficulty(devnavFilterState, t.difficulty)" in app_js
    assert "_sortLibraryTrails(filtered," in app_js
    assert 'document.getElementById("devnav-sort")' in app_js
    assert "showing ${lib.length} of" in app_js


def test_navigator_right_pane_filters_sort_color_and_select_all():
    root = Path(__file__).resolve().parent.parent
    index = (root / "app/static/index.html").read_text()
    app_js = (root / "app/static/app.js").read_text()
    css = (root / "app/static/styles.css").read_text()
    for needle in ('id="devnav-device-search"', 'id="devnav-device-chips"',
                   'data-dev-show="courses"', 'data-dev-show="activities"',
                   'data-dev-library="in"', 'data-dev-library="not"',
                   'id="devnav-device-sort"',
                   'id="devnav-lib-select-all"', 'id="devnav-lib-deselect-all"',
                   'id="devnav-dev-select-all"', 'id="devnav-dev-deselect-all"'):
        assert needle in index, needle
    for needle in ("devnavDeviceFilter", "_devnavFilteredDevice",
                   "_devnavVisibleDevicePaths",
                   "Select all / Deselect all respect current filters",
                   "_devnavFilteredLibrary()) devnavState.libSel.add",
                   "_devnavVisibleDevicePaths()) devnavState.devSel.add"):
        assert needle in app_js, needle
    # Right pane slightly different color than left.
    assert "#devnav-device-pane" in css and "rgba(34,211,238" in css
    assert "#devnav-library-pane" in css


def test_navigator_transfer_progress_bar_per_item():
    """Offload/copy/delete/send show a progress bar with count + current
    name, looping one item per request so progress is honest."""
    root = Path(__file__).resolve().parent.parent
    index = (root / "app/static/index.html").read_text()
    app_js = (root / "app/static/app.js").read_text()
    css = (root / "app/static/styles.css").read_text()
    for needle in ('id="devnav-progress"', 'role="progressbar"',
                   'id="devnav-progress-label"', 'id="devnav-progress-fill"'):
        assert needle in index, needle
    for needle in ('_devnavProgress("Offloading"',
                   '_devnavProgress("Copying to FindTrails"',
                   '_devnavProgress("Deleting from device"',
                   '_devnavProgress("Sending to device"',
                   "_devnavProgressDone()", "_devnavItemName(fp)"):
        assert needle in app_js, needle
    assert ".devnav-progress-fill" in css
