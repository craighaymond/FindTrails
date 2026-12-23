"""Golden parsing tests for app.gpx_utils.

Expected values are derived from the fixture coordinates by hand /
independent math, not snapshotted from current output, except where
noted. Note: gpxpy smooths elevations (0.3/0.4/0.3) before computing
uphill/downhill, so the golden fixture uses monotonic elevation where
smoothed and raw gain agree exactly (340 - 300 = 40 m).
"""
import json
import math

import pytest

from app.gpx_utils import extract_elevation_profile, haversine_m, parse_gpx_bytes
from tests.conftest import GOLDEN_LONLAT, GOLDEN_POINTS


def _independent_distance_km(points) -> float:
    """Haversine sum re-derived here so the test does not just mirror app code."""
    radius_m = 6_371_000.0
    total_m = 0.0
    for (lat1, lon1, _e1), (lat2, lon2, _e2) in zip(points, points[1:]):
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp = math.radians(lat2 - lat1)
        dl = math.radians(lon2 - lon1)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        total_m += 2 * radius_m * math.asin(math.sqrt(a))
    return total_m / 1000.0


def test_haversine_one_degree_latitude():
    # 1 degree of latitude on a 6,371 km sphere: pi/180 * R = 111,194.9 m.
    assert haversine_m(33.0, -111.9, 34.0, -111.9) == pytest.approx(111_194.9, abs=1.0)
    assert haversine_m(33.4, -111.9, 33.4, -111.9) == 0.0


def test_parse_golden_gpx(golden_gpx_bytes):
    parsed = parse_gpx_bytes(golden_gpx_bytes, fallback_name="golden_trail.gpx")

    assert parsed.name == "Golden Trail"
    assert parsed.gpx_date == "2026-01-02"
    assert parsed.point_count == 4
    assert (parsed.start_lat, parsed.start_lon) == (33.400, -111.900)
    assert (parsed.end_lat, parsed.end_lon) == (33.403, -111.899)
    assert (parsed.min_lat, parsed.max_lat) == (33.400, 33.403)
    assert (parsed.min_lon, parsed.max_lon) == (-111.900, -111.899)
    # Monotonic elevation 300 -> 340 m.
    assert parsed.elevation_gain_m == 40.0
    assert parsed.elevation_loss_m == 0.0
    assert parsed.route_type == "One-Way"
    # App distance is gpxpy length_3d (includes elevation), rounded to
    # 2 dp; it must agree with the independent 2D haversine sum (~0.367 km)
    # to within rounding.
    assert parsed.distance_km == pytest.approx(
        _independent_distance_km(GOLDEN_POINTS), abs=0.01
    )
    geometry = json.loads(parsed.geojson_str)
    assert geometry == {"type": "LineString", "coordinates": GOLDEN_LONLAT}


def test_parse_descending_elevation_loss():
    gpx = (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        "<trk><name>Downhill</name><trkseg>"
        '<trkpt lat="33.403" lon="-111.899"><ele>340</ele></trkpt>'
        '<trkpt lat="33.402" lon="-111.899"><ele>320</ele></trkpt>'
        '<trkpt lat="33.401" lon="-111.900"><ele>310</ele></trkpt>'
        '<trkpt lat="33.400" lon="-111.900"><ele>300</ele></trkpt>'
        "</trkseg></trk></gpx>"
    ).encode()
    parsed = parse_gpx_bytes(gpx)
    assert parsed.elevation_gain_m == 0.0
    assert parsed.elevation_loss_m == 40.0


def test_parse_gpx_without_coordinates_raises():
    empty = b'<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"></gpx>'
    with pytest.raises(ValueError, match="no track, route, or waypoint"):
        parse_gpx_bytes(empty)


def test_elevation_profile_golden(golden_gpx_bytes):
    profile = extract_elevation_profile(golden_gpx_bytes)

    assert profile["has_elevation"] is True
    assert profile["min_ele_m"] == 300.0
    assert profile["max_ele_m"] == 340.0
    assert profile["start"] == {"lat": 33.400, "lon": -111.900}
    assert profile["end"] == {"lat": 33.403, "lon": -111.899}
    distances = [p["d_km"] for p in profile["profile"]]
    assert distances == sorted(distances)
    assert distances[0] == 0.0
    assert distances[-1] == pytest.approx(
        _independent_distance_km(GOLDEN_POINTS), abs=0.01
    )
    assert [p["ele_m"] for p in profile["profile"]] == [300.0, 310.0, 320.0, 340.0]
