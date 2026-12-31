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

def test_count_courses_unvalidated_target_unknown(tmp_path):
    from app.device_courses import count_courses_at_target
    courses = tmp_path / "GARMIN" / "Courses"; courses.mkdir(parents=True)
    (courses / "secret.gpx").write_text("<gpx/>")
    assert count_courses_at_target(str(tmp_path / "GARMIN" / "NewFiles"), devices=[]) == (-1, set(), "")

def test_navigator_rejects_drive_root():
    from app.device_navigator import navigator_state
    with pytest.raises(ValueError):
        navigator_state(root_dir="/")
