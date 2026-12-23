"""Tests for app.gpx_health.inspect_gpx_file (pure file inspection)."""
from app.gpx_health import inspect_gpx_file


def _write(tmp_path, name: str, text: str):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _gpx(points) -> str:
    seg = "".join(
        f'<trkpt lat="{lat}" lon="{lon}"><ele>{ele}</ele></trkpt>'
        for lat, lon, ele in points
    )
    return (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>Health</name><trkseg>{seg}</trkseg></trk></gpx>"
    )


def test_golden_file_is_ok(tmp_path, golden_gpx_bytes):
    path = tmp_path / "golden_trail.gpx"
    path.write_bytes(golden_gpx_bytes)
    status, issues, auto_fixable = inspect_gpx_file(path)
    assert status == "ok"
    assert issues == []
    assert auto_fixable is False


def test_missing_file_is_error(tmp_path):
    status, issues, _fixable = inspect_gpx_file(tmp_path / "nope.gpx")
    assert status == "error"
    assert [i["code"] for i in issues] == ["missing_file"]


def test_corrupt_xml_is_error(tmp_path):
    path = _write(tmp_path, "bad.gpx", "this is not xml <<<")
    status, issues, _fixable = inspect_gpx_file(path)
    assert status == "error"
    assert "corrupt_xml" in [i["code"] for i in issues]


def test_gps_spike_is_warning_and_fixable(tmp_path):
    # ~11 km jump inside one segment (> 2.5 km spike threshold).
    path = _write(
        tmp_path,
        "spike.gpx",
        _gpx([(33.400, -111.900, 300), (33.401, -111.900, 310), (33.500, -111.900, 320)]),
    )
    status, issues, auto_fixable = inspect_gpx_file(path)
    assert status == "warning"
    assert "gps_spike" in [i["code"] for i in issues]
    assert auto_fixable is True


def test_null_island_point_flagged(tmp_path):
    path = _write(
        tmp_path,
        "null_island.gpx",
        _gpx([(33.400, -111.900, 300), (0.0, 0.0, 0), (33.403, -111.899, 340)]),
    )
    status, issues, _fixable = inspect_gpx_file(path)
    assert status == "warning"
    assert "invalid_coords" in [i["code"] for i in issues]
