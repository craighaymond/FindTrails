"""Invariant / property tests for the GPX editor (issue #11).

Extends the cnzdev #12 pattern -- exact saved point sequence, fail-before
proven -- across editor operations: deterministic seeded random op
sequences (trim / extract-center / delete-middle / reverse / split /
merge / segment delete+reorder / vertex insert+move+delete / undo+redo)
are applied to persona fixtures, saved through the real save-edit API,
reparsed, and checked against the shared invariants in
``tests/editor_invariants.py``.  A Python model tracks the expected
sequence; undo must restore it exactly.

Fixtures: drift trail (860 pt zigzag+straight, downsampling shortens
non-uniformly), out-and-back with duplicate coordinates, MTB
170-segment auto-pause file, disconnected segments with real gaps.
Every point carries ele + HR + time so carry-through is pinned.
"""
from __future__ import annotations

import copy
import math
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.database as database
import app.organizer as organizer
from app.config import AppSettings
from tests.editor_invariants import (
    assert_exact_sequence,
    assert_saved_editor_invariants,
    assert_segment_invariants,
    assert_subsequence,
)

TOKEN = "invariant-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = datetime(2026, 6, 1, 15, 0, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ fixtures
def _gpx(name: str, segments: list[list[tuple[float, float]]]) -> bytes:
    """Segments of (lat, lon); ele/HR/time derived from global index so
    every point is uniquely identifiable in exact-sequence checks."""
    segs, idx = [], 0
    for seg in segments:
        pts = []
        for lat, lon in seg:
            t = BASE + timedelta(seconds=30 * idx)
            pts.append(
                f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}">'
                f"<ele>{300.0 + idx:.1f}</ele>"
                f"<time>{t.strftime('%Y-%m-%dT%H:%M:%SZ')}</time>"
                f"<extensions><gpxtpx:TrackPointExtension>"
                f"<gpxtpx:hr>{100 + idx % 60}</gpxtpx:hr>"
                f"</gpxtpx:TrackPointExtension></extensions></trkpt>"
            )
            idx += 1
        segs.append("<trkseg>" + "".join(pts) + "</trkseg>")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" creator="invariants" '
        'xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
        f"<trk><name>{name}</name>{''.join(segs)}</trk></gpx>"
    ).encode()


def _drift() -> bytes:
    # Dense zigzag half (downsampling cuts corners) + straight half:
    # arc-length drift between resolutions is non-uniform, #12-style.
    pts = [(33.40 + i * 0.0002, -111.90 + (0.001 if i % 2 else 0.0))
           for i in range(430)]
    pts += [(33.486 + i * 0.001, -111.90) for i in range(430)]
    return _gpx("Drift", [pts])


def _oab() -> bytes:
    out = [(33.40 + i * 0.001, -111.90 + i * 0.0005) for i in range(40)]
    return _gpx("OutAndBack", [out + list(reversed(out))])


def _mtb170() -> bytes:
    segs, lat, lon = [], 33.40, -111.90
    for s in range(170):
        seg = []
        for _ in range(8):
            seg.append((lat, lon))
            lat += 0.0004
            lon += 0.0006 if (s // 10) % 2 == 0 else -0.0006
        segs.append(seg)
    return _gpx("MTB170", segs)


def _disconnected() -> bytes:
    # Three segments separated by ~5 km gaps that must never be bridged.
    segs = []
    for k in range(3):
        base_lat = 33.40 + k * 0.05
        segs.append([(base_lat + i * 0.001, -111.90 + i * 0.0005)
                     for i in range(20)])
    return _gpx("Disconnected", segs)


FIXTURES = {
    "drift": _drift,
    "oab": _oab,
    "mtb170": _mtb170,
    "disconnected": _disconnected,
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    monkeypatch.setattr(
        organizer, "reverse_geocode_offline",
        lambda lat, lon: ("United States", "Arizona"))
    import app.gpx_health as gpx_health
    monkeypatch.setattr(
        gpx_health.gpx_health_checker, "schedule_check", lambda **_kw: None)
    monkeypatch.setattr(
        organizer, "enrich_gpx_elevation_detailed",
        lambda data: (data, False, 0, 0))
    settings = AppSettings(trails_dir=str(tmp_path / "trails"))
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app import main
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    client = TestClient(main.app, base_url="http://127.0.0.1:8765",
                        raise_server_exceptions=False)
    return client, settings


def _editable(client, settings, name: str, data: bytes) -> tuple[int, dict]:
    res = organizer.ingest_gpx_bytes(data, f"{name}.gpx", settings=settings)
    assert res.status == "imported", res.message
    trail_id = res.trail["id"]
    resp = client.get(f"/api/trails/{trail_id}/editable", headers=AUTH)
    assert resp.status_code == 200, resp.text
    return trail_id, resp.json()


def _save_and_check(client, trail_id, payload, expected, context):
    resp = client.post(f"/api/trails/{trail_id}/save-edit",
                       headers=AUTH, json=payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] in ("imported", "updated"), body
    raw = Path(body["trail"]["file_path"]).read_bytes()
    assert_saved_editor_invariants(expected, raw, body["trail"],
                                   context=context)
    return body


def _payload(editable: dict, segments, name: str) -> dict:
    n = len(segments)
    return {
        "new_name": name,
        "segments": segments,
        "segment_origins": (editable["segment_origins"] + ["modified"] * n)[:n],
        "segment_track_indexes": [0] * n,
        "tracks": editable["tracks"][:1],
        "waypoints": editable["waypoints"],
        "enrich_elevation": False,
    }


# ------------------------------------------------------------- op model
def _random_ops(rng: random.Random, segments, steps: int):
    """Apply seeded random editor ops; return (segments, undo, redo).

    Mirrors editor semantics at the sequence level.  Every op keeps
    >= 2 points/segment; undo/redo snapshots must restore exactly."""
    segs = copy.deepcopy(segments)
    undo: list = []
    redo: list = []

    def snapshot():
        undo.append(copy.deepcopy(segs))
        redo.clear()

    for _ in range(steps):
        op = rng.choice([
            "trim_start", "trim_end", "extract_center", "delete_middle",
            "reverse", "split", "merge", "delete_segment", "reorder",
            "insert_vertex", "move_vertex", "delete_vertex",
            "undo", "redo",
        ])
        big = [i for i, s in enumerate(segs) if len(s) >= 6]
        if op == "undo":
            if undo:
                redo.append(copy.deepcopy(segs))
                segs = undo.pop()
            continue
        if op == "redo":
            if redo:
                undo.append(copy.deepcopy(segs))
                segs = redo.pop()
            continue
        if op in ("trim_start", "trim_end", "extract_center",
                  "delete_middle", "split", "insert_vertex",
                  "move_vertex", "delete_vertex") and not big:
            continue
        if op == "merge" and len(segs) < 2:
            continue
        if op == "delete_segment" and len(segs) < 2:
            continue
        if op == "reorder" and len(segs) < 2:
            continue

        snapshot()
        if op == "trim_start":
            i = rng.choice(big)
            segs[i] = segs[i][rng.randint(1, len(segs[i]) - 2):]
        elif op == "trim_end":
            i = rng.choice(big)
            segs[i] = segs[i][:rng.randint(2, len(segs[i]) - 1)]
        elif op == "extract_center":
            i = rng.choice(big)
            a = rng.randint(0, len(segs[i]) - 3)
            b = rng.randint(a + 2, len(segs[i]))
            segs[i] = segs[i][a:b]
        elif op == "delete_middle":
            i = rng.choice(big)
            a = rng.randint(1, len(segs[i]) - 4)
            b = rng.randint(a + 1, len(segs[i]) - 2)
            # Keep-separate stitch: two segments, gap never bridged.
            segs[i:i + 1] = [segs[i][:a + 1], segs[i][b:]]
        elif op == "reverse":
            i = rng.randrange(len(segs))
            segs[i] = list(reversed(segs[i]))
        elif op == "split":
            i = rng.choice(big)
            a = rng.randint(2, len(segs[i]) - 2)
            segs[i:i + 1] = [segs[i][:a], segs[i][a - 1:]]
        elif op == "merge":
            i = rng.randrange(len(segs) - 1)
            merged = segs[i] + segs[i + 1]
            # Drop exact duplicate junction point, as snap-join does.
            if (merged[len(segs[i]) - 1]["lat"], merged[len(segs[i]) - 1]["lon"]) == \
               (merged[len(segs[i])]["lat"], merged[len(segs[i])]["lon"]):
                del merged[len(segs[i])]
            segs[i:i + 2] = [merged]
        elif op == "delete_segment":
            del segs[rng.randrange(len(segs))]
        elif op == "reorder":
            i, j = rng.sample(range(len(segs)), 2)
            segs[i], segs[j] = segs[j], segs[i]
        elif op == "insert_vertex":
            i = rng.choice(big)
            a = rng.randrange(len(segs[i]) - 1)
            p, q = segs[i][a], segs[i][a + 1]
            mid = {
                "lat": round((p["lat"] + q["lat"]) / 2, 6),
                "lon": round((p["lon"] + q["lon"]) / 2, 6),
                "ele": round((p["ele"] + q["ele"]) / 2, 1)
                       if p.get("ele") is not None and q.get("ele") is not None else None,
                "time": p.get("time"),
                "hr": p.get("hr"),
            }
            segs[i].insert(a + 1, mid)
        elif op == "move_vertex":
            i = rng.choice(big)
            a = rng.randrange(len(segs[i]))
            segs[i][a] = {**segs[i][a],
                          "lat": round(segs[i][a]["lat"] + 0.0003, 6)}
        elif op == "delete_vertex":
            i = rng.choice(big)
            del segs[i][rng.randrange(len(segs[i]))]
        # Times may be non-monotonic mid-edit (reverse); the backend
        # restamps on save.  Structural checks here ignore time order.
        assert_segment_invariants(
            [[{**p, "time": None} for p in seg] for seg in segs])
    return segs, undo, redo


# ------------------------------------------------------------------- tests
@pytest.mark.parametrize("fixture", sorted(FIXTURES))
def test_untouched_round_trip_invariants(env, fixture):
    client, settings = env
    trail_id, editable = _editable(client, settings, fixture,
                                   FIXTURES[fixture]())
    assert_segment_invariants(editable["segments"], context=fixture)
    _save_and_check(client, trail_id,
                    _payload(editable, editable["segments"],
                             f"{fixture} untouched"),
                    editable["segments"], f"{fixture} untouched")


def test_drift_downsample_is_exact_subsequence(env):
    """860-pt drift trail: editable payload is a capped subsequence with
    endpoints kept and the loss disclosed -- never invented points."""
    client, settings = env
    _, editable = _editable(client, settings, "drift", _drift())
    (seg,) = editable["segments"]
    assert editable["downsampled"] is True
    assert editable["downsample_notice"]
    assert len(seg) <= 500
    assert editable["original_point_count"] == 860
    # Rebuild the full-res sequence independently and check subsequence.
    full = []
    pts = [(33.40 + i * 0.0002, -111.90 + (0.001 if i % 2 else 0.0))
           for i in range(430)]
    pts += [(33.486 + i * 0.001, -111.90) for i in range(430)]
    for idx, (lat, lon) in enumerate(pts):
        full.append({"lat": round(lat, 6), "lon": round(lon, 6),
                     "ele": 300.0 + idx, "hr": 100 + idx % 60})
    assert_subsequence(seg, full, context="drift downsample")
    assert (seg[0]["lat"], seg[0]["lon"]) == (full[0]["lat"], full[0]["lon"])
    assert (seg[-1]["lat"], seg[-1]["lon"]) == (full[-1]["lat"], full[-1]["lon"])


@pytest.mark.parametrize("fixture", sorted(FIXTURES))
@pytest.mark.parametrize("seed", [1, 7, 42])
def test_random_op_sequences_invariants(env, fixture, seed):
    client, settings = env
    trail_id, editable = _editable(client, settings, fixture,
                                   FIXTURES[fixture]())
    rng = random.Random(f"{fixture}-{seed}")
    segs, undo, _redo = _random_ops(rng, editable["segments"], steps=25)
    _save_and_check(client, trail_id,
                    _payload(editable, segs, f"{fixture} seed{seed}"),
                    segs, f"{fixture} seed={seed}")
    # Undo-all must restore the exact original editable sequence.
    while undo:
        segs = undo.pop()
    assert_exact_sequence(editable["segments"], segs,
                          context=f"{fixture} seed={seed} undo-all")


@pytest.mark.parametrize("fixture", ["oab", "disconnected", "mtb170"])
def test_reverse_twice_is_identity(env, fixture):
    client, settings = env
    trail_id, editable = _editable(client, settings, fixture,
                                   FIXTURES[fixture]())
    segs = [list(reversed(s)) for s in editable["segments"]]
    segs = [list(reversed(s)) for s in segs]
    assert_exact_sequence(editable["segments"], segs, context="reverse x2")
    _save_and_check(client, trail_id,
                    _payload(editable, segs, f"{fixture} rev2"),
                    segs, f"{fixture} reverse-twice")


def test_disconnected_gap_never_bridged_in_stats(env):
    """Displayed distance excludes the two ~5 km inter-segment gaps."""
    client, settings = env
    trail_id, editable = _editable(client, settings, "disconnected",
                                   _disconnected())
    body = _save_and_check(
        client, trail_id,
        _payload(editable, editable["segments"], "Disconnected check"),
        editable["segments"], "disconnected")
    # Within-segment arc is ~6.6 km; bridged would be ~16 km.
    assert body["trail"]["distance_km"] < 8.0


# ------------------------------------------- fail-before sanity (checker)
def _pt(lat, lon, ele=300.0, hr=120, time=None):
    return {"lat": lat, "lon": lon, "ele": ele, "hr": hr, "time": time}


def test_checker_catches_skipped_start_and_overshoot():
    expected = [[_pt(33.400 + i * 0.001, -111.90) for i in range(5)]]
    skipped = [expected[0][1:]]                       # #12 slice-start skip
    with pytest.raises(AssertionError):
        assert_exact_sequence(expected, skipped)
    overshoot = [expected[0] + [_pt(33.404, -111.90)]]  # backtrack tail
    with pytest.raises(AssertionError):
        assert_exact_sequence(expected, overshoot)


def test_checker_catches_gap_bridging_and_hr_loss():
    seg_a = [_pt(33.40, -111.90), _pt(33.401, -111.90)]
    seg_b = [_pt(33.45, -111.90), _pt(33.451, -111.90)]
    with pytest.raises(AssertionError):
        assert_exact_sequence([seg_a, seg_b], [seg_a + seg_b])
    hr_dropped = [[{**p, "hr": None} for p in seg_a]]
    with pytest.raises(AssertionError):
        assert_exact_sequence([seg_a], hr_dropped)


def test_checker_catches_nan_short_segment_and_time_disorder():
    with pytest.raises(AssertionError):
        assert_segment_invariants([[_pt(math.nan, -111.90), _pt(33.4, -111.9)]])
    with pytest.raises(AssertionError):
        assert_segment_invariants([[_pt(33.4, -111.9)]])
    t1 = "2026-06-01T15:01:00+00:00"
    t0 = "2026-06-01T15:00:00+00:00"
    with pytest.raises(AssertionError):
        assert_segment_invariants(
            [[_pt(33.4, -111.9, time=t1), _pt(33.401, -111.9, time=t0)]])
