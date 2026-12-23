"""Shared golden-fixture helpers.

The golden trail is four synthetic points near Phoenix, AZ:
  (33.400, -111.900, 300 m) -> (33.401, -111.900, 310 m)
  -> (33.402, -111.899, 320 m) -> (33.403, -111.899, 340 m)
Elevation is monotonic, so expected gain (40 m) / loss (0 m) can be
derived by hand without depending on gpxpy's elevation smoothing.
"""
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"

# (lat, lon, elevation_m), in track order.
GOLDEN_POINTS = [
    (33.400, -111.900, 300.0),
    (33.401, -111.900, 310.0),
    (33.402, -111.899, 320.0),
    (33.403, -111.899, 340.0),
]
# GeoJSON/KML coordinate order is [lon, lat].
GOLDEN_LONLAT = [[lon, lat] for lat, lon, _ele in GOLDEN_POINTS]


@pytest.fixture(scope="session")
def golden_gpx_bytes() -> bytes:
    return (FIXTURES / "golden_trail.gpx").read_bytes()


@pytest.fixture(scope="session")
def golden_kml_bytes() -> bytes:
    return (FIXTURES / "golden_trail.kml").read_bytes()


@pytest.fixture(scope="session")
def golden_geojson_bytes() -> bytes:
    return (FIXTURES / "golden_trail.geojson").read_bytes()
