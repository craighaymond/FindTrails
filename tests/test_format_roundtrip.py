"""Golden conversion / round-trip tests for app.formats.

The same four golden points are stored as GPX, KML, and GeoJSON
fixtures; every import path must land on identical coordinates, and
export-then-reimport must preserve coordinates and elevation.
"""
import io
import json
import zipfile

import pytest

from app.formats import convert_any_to_gpx, export_gpx_as_geojson, export_gpx_as_kml
from app.gpx_utils import parse_gpx_bytes
from tests.conftest import GOLDEN_LONLAT


def _geometry(gpx_bytes: bytes) -> dict:
    return json.loads(parse_gpx_bytes(gpx_bytes).geojson_str)


@pytest.mark.parametrize(
    "fixture_name,filename",
    [
        ("golden_gpx_bytes", "golden_trail.gpx"),
        ("golden_kml_bytes", "golden_trail.kml"),
        ("golden_geojson_bytes", "golden_trail.geojson"),
    ],
)
def test_import_formats_match_golden(request, fixture_name, filename):
    data = request.getfixturevalue(fixture_name)
    gpx_bytes, out_name = convert_any_to_gpx(data, filename)
    parsed = parse_gpx_bytes(gpx_bytes)

    assert out_name.endswith(".gpx")
    assert parsed.name == "Golden Trail"
    assert parsed.point_count == 4
    assert parsed.elevation_gain_m == 40.0
    assert parsed.elevation_loss_m == 0.0
    assert json.loads(parsed.geojson_str) == {
        "type": "LineString",
        "coordinates": GOLDEN_LONLAT,
    }


def test_gpx_kml_gpx_roundtrip_preserves_points(golden_gpx_bytes):
    kml_bytes = export_gpx_as_kml(golden_gpx_bytes, "Golden Trail")
    back_bytes, _name = convert_any_to_gpx(kml_bytes, "golden_trail.kml")
    parsed = parse_gpx_bytes(back_bytes)

    assert _geometry(back_bytes)["coordinates"] == GOLDEN_LONLAT
    assert parsed.elevation_gain_m == pytest.approx(40.0, abs=0.1)
    assert parsed.elevation_loss_m == pytest.approx(0.0, abs=0.1)


def test_gpx_geojson_gpx_roundtrip_preserves_points(golden_gpx_bytes):
    geojson_bytes = export_gpx_as_geojson(golden_gpx_bytes, "Golden Trail")
    exported = json.loads(geojson_bytes)
    assert exported["features"][0]["geometry"]["coordinates"] == [
        [-111.9, 33.4, 300.0],
        [-111.9, 33.401, 310.0],
        [-111.899, 33.402, 320.0],
        [-111.899, 33.403, 340.0],
    ]

    back_bytes, _name = convert_any_to_gpx(geojson_bytes, "golden_trail.geojson")
    parsed = parse_gpx_bytes(back_bytes)
    assert _geometry(back_bytes)["coordinates"] == GOLDEN_LONLAT
    assert parsed.elevation_gain_m == pytest.approx(40.0, abs=0.1)


def test_kmz_import_reads_embedded_kml(golden_kml_bytes):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("doc.kml", golden_kml_bytes)
    gpx_bytes, _name = convert_any_to_gpx(buf.getvalue(), "golden_trail.kmz")
    assert _geometry(gpx_bytes)["coordinates"] == GOLDEN_LONLAT


def test_tcx_import():
    tcx = (
        '<?xml version="1.0"?>'
        '<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">'
        "<Activities><Activity><Lap><Track>"
        "<Trackpoint><Position><LatitudeDegrees>33.4</LatitudeDegrees>"
        "<LongitudeDegrees>-111.9</LongitudeDegrees></Position>"
        "<AltitudeMeters>300</AltitudeMeters></Trackpoint>"
        "<Trackpoint><Position><LatitudeDegrees>33.403</LatitudeDegrees>"
        "<LongitudeDegrees>-111.899</LongitudeDegrees></Position>"
        "<AltitudeMeters>340</AltitudeMeters></Trackpoint>"
        "</Track></Lap></Activity></Activities></TrainingCenterDatabase>"
    ).encode()
    gpx_bytes, _name = convert_any_to_gpx(tcx, "golden.tcx")
    parsed = parse_gpx_bytes(gpx_bytes)
    assert parsed.point_count == 2
    assert (parsed.start_lat, parsed.end_lat) == (33.4, 33.403)


def test_unsupported_format_raises():
    with pytest.raises(ValueError, match="Unsupported trail format"):
        convert_any_to_gpx(b"not a trail", "trail.xyz")
