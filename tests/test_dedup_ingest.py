"""Dedup tests for app.organizer.ingest_gpx_bytes.

Runs fully offline against a tmp SQLite DB and tmp trails folder.
Reverse geocoding and the background health checker are stubbed out:
this suite tests dedup/ingest behavior, not the geocoder dataset.
The golden fixture has elevation, so ingest never calls the network
elevation-enrichment path.
"""
import pytest

import app.database as database
import app.organizer as organizer
from app.config import AppSettings


@pytest.fixture()
def ingest_env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()

    monkeypatch.setattr(
        organizer,
        "reverse_geocode_offline",
        lambda lat, lon: ("United States", "Arizona"),
    )
    import app.gpx_health as gpx_health

    monkeypatch.setattr(
        gpx_health.gpx_health_checker, "schedule_check", lambda **_kw: None
    )
    settings = AppSettings(trails_dir=str(tmp_path / "trails"))
    return settings


def _renamed(gpx_bytes: bytes, name: str) -> bytes:
    return gpx_bytes.replace(b"Golden Trail", name.encode())


def _reversed_gpx() -> bytes:
    points = [
        (33.403, -111.899, 340.0),
        (33.402, -111.899, 320.0),
        (33.401, -111.900, 310.0),
        (33.400, -111.900, 300.0),
    ]
    seg = "".join(
        f'<trkpt lat="{lat}" lon="{lon}"><ele>{ele}</ele></trkpt>'
        for lat, lon, ele in points
    )
    return (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>Golden Trail Reversed</name><trkseg>{seg}</trkseg></trk></gpx>"
    ).encode()


def test_first_ingest_imports(ingest_env, golden_gpx_bytes, tmp_path):
    result = organizer.ingest_gpx_bytes(
        golden_gpx_bytes, "golden_trail.gpx", settings=ingest_env
    )
    assert result.status == "imported"
    assert result.trail is not None
    assert result.trail["name"] == "Golden Trail"
    saved = list((tmp_path / "trails").rglob("*.gpx"))
    assert len(saved) == 1
    assert saved[0].read_bytes() == golden_gpx_bytes


def test_exact_duplicate_rejected(ingest_env, golden_gpx_bytes):
    first = organizer.ingest_gpx_bytes(
        golden_gpx_bytes, "golden_trail.gpx", settings=ingest_env
    )
    assert first.status == "imported"

    second = organizer.ingest_gpx_bytes(
        golden_gpx_bytes, "golden_trail_copy.gpx", settings=ingest_env
    )
    assert second.status == "duplicate_exact"
    assert second.duplicate_of is not None
    assert second.duplicate_of["name"] == "Golden Trail"


def test_spatial_duplicate_same_route_new_name(ingest_env, golden_gpx_bytes):
    organizer.ingest_gpx_bytes(golden_gpx_bytes, "golden_trail.gpx", settings=ingest_env)

    renamed = _renamed(golden_gpx_bytes, "Same Route Different Source")
    result = organizer.ingest_gpx_bytes(
        renamed, "other_source.gpx", source="waymarked", settings=ingest_env
    )
    assert result.status == "duplicate_spatial"


def test_spatial_duplicate_reversed_route(ingest_env, golden_gpx_bytes):
    organizer.ingest_gpx_bytes(golden_gpx_bytes, "golden_trail.gpx", settings=ingest_env)

    result = organizer.ingest_gpx_bytes(
        _reversed_gpx(), "reversed.gpx", settings=ingest_env
    )
    assert result.status == "duplicate_spatial"


def test_distinct_trail_imports(ingest_env, golden_gpx_bytes):
    organizer.ingest_gpx_bytes(golden_gpx_bytes, "golden_trail.gpx", settings=ingest_env)

    # Same shape, ~11 km north: must not be treated as a duplicate.
    far = golden_gpx_bytes.replace(b"33.40", b"33.50").replace(
        b"Golden Trail", b"Far Away Trail"
    )
    result = organizer.ingest_gpx_bytes(far, "far.gpx", settings=ingest_env)
    assert result.status == "imported"
    assert result.trail is not None
    assert result.trail["name"] == "Far Away Trail"
