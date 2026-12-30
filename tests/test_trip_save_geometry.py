"""Saved combined GPX must write the geometry the plan claims.

Regression tests for the two defects proven on the 2026-12-29
"superstition 5057 - Complete Plan" save:

1. Skipped geometry: a connector ended exactly at a trimmed member's
   intended start vertex, but the saved slice started ~56 m later —
   recorded points between the connector end and the slice start were
   never written.
2. Overshoot: a trimmed member's intended end vertex was the junction
   where the next member starts, but the saved slice ran ~52 m past it,
   backtracking over the next member's start.

Both came from ``_extract_member_gpx_points`` re-mapping trim indices
onto the full-resolution GPX through arc-length fractions measured on
the downsampled (<=350 pt/segment) stored geojson: the downsampled
polyline is shorter than the full-res one and shortens non-uniformly,
so the fraction lands on a different full-res point. The synthetic
trail below reproduces that drift deterministically: a dense zigzag
half (where downsampling cuts large corners) followed by a straight
half, 860 full-res points in one segment.
"""
from __future__ import annotations

from pathlib import Path

import gpxpy
import pytest

import app.database as database
import app.gpx_health as gpx_health
import app.organizer as organizer
import app.trips as trips
from app.config import AppSettings
from app.gpx_utils import haversine_m

LAT0 = 33.400000
LON0 = -111.400000
STEP = 0.00009  # ~10 m of latitude per point


def _long_trail_points() -> list[tuple[float, float, float]]:
    """860 points: zigzag for k < 400 (lon +-0.00008), straight after."""
    pts: list[tuple[float, float, float]] = []
    for k in range(860):
        lat = round(LAT0 + k * STEP, 6)
        lon = round(LON0 + (0.00008 if k % 2 else -0.00008), 6) if k < 400 else round(LON0, 6)
        pts.append((lat, lon, 1000.0 + k * 0.1))
    return pts


def _make_gpx(name: str, pts: list[tuple[float, float, float]]) -> bytes:
    trkpts = "\n".join(
        f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><ele>{ele:.1f}</ele></trkpt>'
        for lat, lon, ele in pts
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">\n'
        f"<trk><name>{name}</name><trkseg>\n{trkpts}\n</trkseg></trk></gpx>\n"
    ).encode("utf-8")


@pytest.fixture()
def save_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    trails_dir = tmp_path / "trails"
    trails_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()

    settings = AppSettings(trails_dir=str(trails_dir))
    monkeypatch.setattr("app.config.load_settings", lambda: settings)
    monkeypatch.setattr("app.trips.load_settings", lambda: settings)
    monkeypatch.setattr(gpx_health.gpx_health_checker, "schedule_check", lambda **_kw: None)
    monkeypatch.setattr(
        organizer,
        "enrich_gpx_elevation_detailed",
        lambda data: (data, False, 0, 0),
    )
    return tmp_path, settings


def _ingest(settings, name: str, pts: list[tuple[float, float, float]]) -> int:
    res = organizer.ingest_gpx_bytes(
        data=_make_gpx(name, pts),
        original_filename=f"{name}.gpx",
        source="file",
        source_id=None,
        source_url=None,
        override_name=name,
        allow_spatial_duplicate=True,
        settings=settings,
    )
    assert res.trail is not None, res.message
    return int(res.trail["id"])


def _ds_index_of(trip_id: int, trail_id: int, target: tuple[float, float]) -> int:
    """Index of a full-res point inside the member's stored (downsampled)
    geometry — the index space trim_start_idx / trim_end_idx live in."""
    geom = trips.get_trip_member_full_geometry(trip_id, trail_id)
    assert geom is not None
    for i, coord in enumerate(geom["coordinates"]):
        if abs(coord[1] - target[0]) < 1e-9 and abs(coord[0] - target[1]) < 1e-9:
            return i
    raise AssertionError(f"point {target} is not a vertex of the stored geometry")


def _segments(xml_bytes: bytes) -> list[list[tuple[float, float]]]:
    parsed = gpxpy.parse(xml_bytes.decode("utf-8"))
    return [
        [(float(p.latitude), float(p.longitude)) for p in seg.points]
        for trk in parsed.tracks
        for seg in trk.segments
        if seg.points
    ]


def _arc_m(pts: list[tuple[float, float]]) -> float:
    return sum(
        haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1])
        for i in range(1, len(pts))
    )


def test_save_combined_starts_trimmed_member_at_its_intended_vertex(save_env) -> None:
    _tmp, settings = save_env
    full = _long_trail_points()
    start_k = 500
    start_pt = (full[start_k][0], full[start_k][1])

    long_id = _ingest(settings, "Long Way", full)
    # Predecessor trail ending exactly at the long trail's intended start
    # vertex — the "connector ends here" position from the defective save.
    approach_id = _ingest(
        settings,
        "Approach",
        [
            (start_pt[0] - 0.001, start_pt[1], 900.0),
            (start_pt[0] - 0.0005, start_pt[1], 950.0),
            (start_pt[0], start_pt[1], 1000.0),
        ],
    )
    trip = trips.create_trip("Geometry Integrity Start")
    trips.add_trails_to_trip(trip["id"], [approach_id, long_id])
    ds_start = _ds_index_of(trip["id"], long_id, start_pt)
    trips.update_trip_trail(trip["id"], long_id, {"trim_start_idx": ds_start})

    xml_bytes, _title, _meta = trips.build_trip_combined_gpx_bytes(trip["id"])
    segs = _segments(xml_bytes)
    assert len(segs) == 2
    approach_seg, long_seg = segs

    # No skipped geometry: the slice starts at the intended vertex, which is
    # exactly where the preceding piece ends, and every recorded point from
    # that vertex onward is written.
    assert approach_seg[-1] == start_pt
    assert long_seg[0] == start_pt
    assert long_seg == [(lat, lon) for lat, lon, _ele in full[start_k:]]

    # The member's displayed distance is the arc between the same vertices.
    member = next(m for m in trips.get_trip(trip["id"])["trails"] if m["id"] == long_id)
    expected_km = _arc_m([(lat, lon) for lat, lon, _e in full[start_k:]]) / 1000.0
    assert abs(float(member["distance_km"]) - expected_km) < 0.002


def test_save_combined_ends_trimmed_member_at_the_junction(save_env) -> None:
    _tmp, settings = save_env
    full = _long_trail_points()
    junction_k = 650
    junction_pt = (full[junction_k][0], full[junction_k][1])

    long_id = _ingest(settings, "Long Way", full)
    # Next member starts at a recorded point of the long trail — the
    # junction the plan claims a direct connection at.
    peak_id = _ingest(
        settings,
        "Peak Trail",
        [
            (junction_pt[0], junction_pt[1], 1100.0),
            (junction_pt[0] + 0.001, junction_pt[1] + 0.001, 1150.0),
            (junction_pt[0] + 0.002, junction_pt[1] + 0.001, 1200.0),
        ],
    )
    trip = trips.create_trip("Geometry Integrity End")
    trips.add_trails_to_trip(trip["id"], [long_id, peak_id])
    # Trim the long trail's end at the stored-geometry vertex nearest the
    # junction (the best the Cut UI can express) — in this geometry the
    # junction point itself is a stored vertex.
    ds_end = _ds_index_of(trip["id"], long_id, junction_pt)
    trips.update_trip_trail(trip["id"], long_id, {"trim_end_idx": ds_end})

    xml_bytes, _title, _meta = trips.build_trip_combined_gpx_bytes(trip["id"])
    segs = _segments(xml_bytes)
    assert len(segs) == 2
    long_seg, peak_seg = segs

    # No overshoot: the slice ends at the junction, where the next member
    # starts, and writes every recorded point up to it — nothing past it.
    assert peak_seg[0] == junction_pt
    assert long_seg[-1] == junction_pt
    assert long_seg == [(lat, lon) for lat, lon, _ele in full[: junction_k + 1]]


def test_save_combined_trims_tail_past_an_interior_junction(save_env) -> None:
    """If a member's slice still runs past the next member's start point
    (a recorded point of the slice, strictly inside it) and no routed
    connector leaves from the member's end, the combined save trims the
    unreachable tail at the junction instead of writing a backtrack."""
    _tmp, settings = save_env
    full = _long_trail_points()
    junction_k = 650
    junction_pt = (full[junction_k][0], full[junction_k][1])

    long_id = _ingest(settings, "Long Way", full)
    peak_id = _ingest(
        settings,
        "Peak Trail",
        [
            (junction_pt[0], junction_pt[1], 1100.0),
            (junction_pt[0] + 0.001, junction_pt[1] + 0.001, 1150.0),
            (junction_pt[0] + 0.002, junction_pt[1] + 0.001, 1200.0),
        ],
    )
    trip = trips.create_trip("Geometry Integrity Interior Junction")
    trips.add_trails_to_trip(trip["id"], [long_id, peak_id])
    # Trim end at a stored-geometry vertex ~20 vertices past the junction.
    geom = trips.get_trip_member_full_geometry(trip["id"], long_id)
    assert geom is not None
    ds_junction = _ds_index_of(trip["id"], long_id, junction_pt)
    ds_end = ds_junction + 20
    assert ds_end < len(geom["coordinates"])
    trips.update_trip_trail(trip["id"], long_id, {"trim_end_idx": ds_end})

    xml_bytes, _title, _meta = trips.build_trip_combined_gpx_bytes(trip["id"])
    segs = _segments(xml_bytes)
    assert len(segs) == 2
    long_seg, peak_seg = segs
    assert peak_seg[0] == junction_pt
    assert long_seg[-1] == junction_pt
    assert long_seg == [(lat, lon) for lat, lon, _ele in full[: junction_k + 1]]
