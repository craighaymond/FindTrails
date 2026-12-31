import pytest
from app.ideas import _platform_from_url
from app.main import _parse_direct_coordinates
from app.snapshots import _paths, _thumb_path

def test_platform_host_suffix_not_substring():
    assert _platform_from_url("https://www.youtube.com/watch?v=x") == "YouTube"
    assert _platform_from_url("https://m.youtube.com/watch?v=x") == "YouTube"
    assert _platform_from_url("https://youtube.com.evil.example/") != "YouTube"
    assert _platform_from_url("https://notyoutube.com/") != "YouTube"

def test_coordinate_whitespace_collapsed_and_bounded():
    assert _parse_direct_coordinates("33.5142,    -112.0123") == (33.5142, -112.0123)
    assert _parse_direct_coordinates("33" + " "*100 + "x") is None

def test_snapshot_paths_reject_traversal():
    with pytest.raises(ValueError): _paths("../etc/passwd", "png")
    with pytest.raises(ValueError): _thumb_path("../../x")
