"""Device groups / trip packs (#24)."""
from __future__ import annotations

from pathlib import Path

import pytest

from app import database, device_groups as dg


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    ids = []
    with database.get_db() as conn:
        for i, name in enumerate(("Alpha", "Beta", "Gamma")):
            cur = conn.execute(
                "INSERT INTO trails (name, filename, file_path, country, "
                "state, source, sha256, distance_km, min_lat, max_lat, "
                "min_lon, max_lon, center_lat, center_lon, start_lat, "
                "start_lon, end_lat, end_lon, geojson, created_at) VALUES "
                "(?, ?, ?, 'US', 'AZ', 'created', ?, 2.0, 0, 1, 0, 1, "
                "0, 0, ?, -105.0, ?, -105.0, '{}', '2026-01-01')",
                (name, f"{name}.gpx", str(tmp_path / f"{name}.gpx"),
                 f"sha{i}", 40.0 + i, 40.02 + i))
            ids.append(int(cur.lastrowid))
    return ids


def test_create_add_memberships_multi_group(db):
    a, b, c = db
    g1 = dg.create_group("Moab April", [a, b])
    g2 = dg.create_group("Weekend", [b, c])
    assert g1["trail_ids"] == [a, b]
    assert dg.memberships()[str(b)] == [
        {"id": g2["id"], "name": "Weekend"},
        {"id": g1["id"], "name": "Moab April"}] or len(
            dg.memberships()[str(b)]) == 2
    dg.remove_trail(g1["id"], b)
    assert dg.get_group(g1["id"])["trail_ids"] == [a]
    # Deleting a group never deletes library trails.
    assert dg.delete_group(g2["id"]) is True
    assert database.get_trail_by_id(b, include_geojson=False) is not None


def test_reoffload_exact_group_recognized_no_prompt(db):
    a, b, _ = db
    group = dg.record_offload([a, b], name="Moab April")
    assert group["name"] == "Moab April"
    assert group["last_offloaded_at"]
    match = dg.match_groups([b, a])  # order does not matter
    assert match["exact"]["id"] == group["id"]
    assert match["prompt_needed"] is False
    # Re-offload with no name updates the same group, creates nothing.
    again = dg.record_offload([a, b])
    assert again["id"] == group["id"]
    assert len(dg.list_groups()) == 1
    # Changed set prompts (partial overlap reported).
    changed = dg.match_groups([a])
    assert changed["exact"] is None
    assert changed["prompt_needed"] is True
    assert changed["partial"][0]["name"] == "Moab April"
    # No-group choice records nothing.
    assert dg.record_offload([a], no_group=True) is None
    assert len(dg.list_groups()) == 1


def test_group_created_before_offload_survives_interruption(db):
    """Regression: a 100-course MTP offload was refreshed/interrupted
    before the post-batch record ran, so 96 courses were deleted but
    no group existed. The group is now created empty before the first
    delete and each trail added as it offloads, so a partial/interrupted
    offload still leaves a visible group with what was removed."""
    a, b, c = db
    group = dg.create_group("fenix 6 Pro Solar 2026-12-31", [])
    assert group["trail_count"] == 0
    assert [g["id"] for g in dg.list_groups()] == [group["id"]]
    # Incremental adds as items succeed (batch never finishes).
    dg.add_trails(group["id"], [a])
    dg.add_trails(group["id"], [b])
    partial = dg.list_groups()[0]
    assert partial["trail_ids"] == [a, b]
    # Final record replaces with the full offloaded set + timestamp.
    done = dg.record_offload([a, b, c], group_id=group["id"])
    assert done["trail_ids"] == [a, b, c]
    assert done["last_offloaded_at"]
    assert len(dg.list_groups()) == 1


def test_missing_member_survives_trail_delete(db):
    a, b, _ = db
    group = dg.create_group("Pack", [a, b])
    with database.get_db() as conn:
        conn.execute("DELETE FROM trails WHERE id = ?", (a,))
    after = dg.get_group(group["id"])
    assert after["trail_count"] == 2
    assert after["missing_count"] == 1
    assert after["trails"][0]["name"] == "Alpha"  # snapshot kept
    preview = dg.load_preview(group["id"], device_count=98,
                              device_limit=100, on_device_trail_ids=[b])
    assert preview["missing"] == ["Alpha"]
    assert preview["already_on_device"] == ["Beta"]
    assert preview["to_send_ids"] == []
    assert preview["would_exceed"] is False


def test_load_preview_capacity(db):
    a, b, c = db
    group = dg.create_group("Big", [a, b, c])
    preview = dg.load_preview(group["id"], device_count=99,
                              device_limit=100, on_device_trail_ids=[a])
    assert preview["to_send_ids"] == [b, c]
    assert preview["would_be"] == 101
    assert preview["would_exceed"] is True
    assert "99/100" in preview["capacity_text"]


def test_trip_group_round_trip_dates(db):
    a, b, _ = db
    from app.trips import add_trails_to_trip, create_trip

    trip = create_trip("Moab", "2027-04-01", "2027-04-05", "notes")
    add_trails_to_trip(trip["id"], [a, b])
    group = dg.group_from_trip(trip["id"])
    assert group["name"] == "Moab"
    assert group["start_date"] == "2027-04-01"
    assert group["trail_ids"] == [a, b]
    trip2 = dg.trip_from_group(group["id"])
    assert trip2["name"] == "Moab"
    assert trip2["start_date"] == "2027-04-01"


def test_groups_wiring():
    root = Path(__file__).resolve().parent.parent
    index = (root / "app/static/index.html").read_text()
    app_js = (root / "app/static/app.js").read_text()
    main = (root / "app/main.py").read_text()
    for needle in ('id="devnav-groups-list"', 'id="filter-device-group"',
                   'id="btn-lib-add-to-group"',
                   'id="btn-trip-device-group"',
                   'id="devnav-add-to-group"',
                   "Device groups"):
        assert needle in index, needle
    assert "trip pack" not in index.lower()
    assert "trip pack" not in app_js.lower()
    for needle in ("/api/device-groups", "record-offload",
                   "recognized, no new name needed",
                   "addTrailsToDeviceGroupPrompt",
                   "Load to device", "capacity_text",
                   "Add this saved trail to a device group",
                   # Group created before first delete + incremental adds,
                   # so an interrupted offload cannot lose the group.
                   "Create the group BEFORE deleting anything",
                   "trail_ids: []",
                   "/trails`, {",
                   "_highlightDeviceGroup",
                   "no group saved",
                   "A device transfer is still running"):
        assert needle in app_js, needle
    # Group creation must precede the per-item delete loop.
    handler = app_js.index('getElementById("devnav-offload")?.addEventListener')
    assert handler < app_js.index(
        "Create the group BEFORE deleting anything") < app_js.index(
        'api("/api/devices/navigator/delete"', handler)
    for needle in ('@app.get("/api/device-groups")',
                   '@app.post("/api/device-groups/match")',
                   '@app.post("/api/device-groups/record-offload")',
                   "load-preview", "from-trip", "to-trip"):
        assert needle in main, needle


def test_edit_group_replaces_members(db):
    a, b, c = db
    group = dg.create_group("Ski weekend", [a, b])
    edited = dg.set_members(group["id"], [b, c])
    assert edited["trail_ids"] == [b, c]
    assert dg.set_members(group["id"], [])["trail_count"] == 0
    assert dg.set_members(99999, [a]) is None
    # Editing never deletes library trails.
    assert database.get_trail_by_id(a, include_geojson=False) is not None


def test_merge_groups_dedupes_and_deletes_sources(db):
    a, b, c = db
    target = dg.create_group("Moab", [a, b])
    source = dg.create_group("Moab extra", [b, c])  # b duplicates
    merged = dg.merge_groups(target["id"], [source["id"]],
                             name="Moab all")
    assert merged["name"] == "Moab all"
    assert merged["trail_ids"] == [a, b, c]
    assert dg.get_group(source["id"]) is None
    # Keep-sources variant + error cases.
    other = dg.create_group("Other", [c])
    kept = dg.merge_groups(target["id"], [other["id"]],
                           delete_sources=False)
    assert kept["trail_ids"] == [a, b, c]
    assert dg.get_group(other["id"]) is not None
    with pytest.raises(ValueError):
        dg.merge_groups(target["id"], [target["id"]])
    with pytest.raises(ValueError):
        dg.merge_groups(target["id"], [99999])
    assert dg.merge_groups(99999, [other["id"]]) is None


def test_group_edit_merge_and_my_trails_section_wiring():
    root = Path(__file__).resolve().parent.parent
    index = (root / "app/static/index.html").read_text()
    app_js = (root / "app/static/app.js").read_text()
    main = (root / "app/main.py").read_text()
    assert 'id="lib-groups-list"' in index
    assert 'id="lib-groups-title"' in index
    # My Trails groups: collapsible section below Open Folder / Fit
    # Trails, above Built Routes / Saved Trails, collapsed by default.
    assert index.index('id="lib-sort"') < index.index('id="btn-open-library-folder"')
    assert index.index('id="btn-fit-all"') < index.index('id="lib-groups"')
    assert index.index('id="lib-groups"') < index.index('id="trail-list"')
    assert 'id="btn-toggle-lib-groups"' in index
    assert 'aria-expanded="false"' in index
    assert 'class="hidden" id="lib-groups-body"' in index
    assert "btn-toggle-lib-groups" in app_js
    assert "lib-groups-caret" in app_js
    for needle in ('data-group-action="edit"',
                   'data-group-action="merge"',
                   "_editDeviceGroup", "_mergeDeviceGroup",
                   "/api/device-groups/merge",
                   'method: "PUT"',
                   "group-edit-overlay", "group-edit-map",
                   "group-edit-highlight", "highlightTrail",
                   "Click a trail on the left to highlight its route"):
        assert needle in app_js, needle
    assert '@app.put("/api/device-groups/{group_id}/trails")' in main
    assert '@app.post("/api/device-groups/merge")' in main


def test_group_on_device_badge_full_partial_and_missing():
    from app.device_groups import annotate_on_device
    groups = [
        {"trail_count": 2, "trails": [{"trail_id": 1}, {"trail_id": 2}]},
        {"trail_count": 3, "trails": [{"trail_id": 1}, {"trail_id": 9},
                                      {"trail_id": None}]},
        {"trail_count": 0, "trails": []},
        {"trail_count": 1, "trails": [{"trail_id": 9}]},
    ]
    annotate_on_device(groups, {1, 2})
    assert groups[0]["on_device"] is True
    assert (groups[0]["on_device_count"],
            groups[0]["on_device_total"]) == (2, 2)
    assert groups[1]["on_device"] is False  # partial incl. missing
    assert (groups[1]["on_device_count"],
            groups[1]["on_device_total"]) == (1, 3)
    assert groups[2]["on_device"] is False  # empty never "on device"
    assert groups[3]["on_device_count"] == 0
    root = Path(__file__).resolve().parent.parent
    app_js = (root / "app/static/app.js").read_text()
    assert "✓ On device" in app_js
    assert "on device</span>" in app_js  # partial n/m badge
    assert "annotate_on_device" in (
        root / "app/device_navigator.py").read_text()
