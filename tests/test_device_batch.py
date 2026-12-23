"""Device performance batch: detection TTL/snapshot + confirmed-roots-first,
lightweight cached parallel identity, .bak cap. Security semantics unchanged.
"""
import time

import pytest


def _gpx(points, name="T"):
    pts = "".join(
        f'<trkpt lat="{lat}" lon="{lon}"><ele>300</ele></trkpt>' for lat, lon in points
    )
    return (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>{name}</name><trkseg>{pts}</trkseg></trk></gpx>"
    ).encode()


def _full_parse_identity(data: bytes):
    from app.devices import trail_identity_key
    from app.gpx_utils import parse_gpx_bytes

    parsed = parse_gpx_bytes(data)
    return trail_identity_key(
        parsed.start_lat, parsed.start_lon, parsed.end_lat, parsed.end_lon,
        parsed.distance_km,
    )


# ------------------------------------------------------------ detection ----

def test_detection_cached_within_ttl_and_force_refresh(monkeypatch):
    from app import devices

    calls = {"n": 0}

    def fake_uncached():
        calls["n"] += 1
        return [{"name": "Garmin", "drive": "/Volumes/GARMIN",
                 "target_dir": "/Volumes/GARMIN/GARMIN/NewFiles"}]

    monkeypatch.setattr(devices, "_detect_usb_gps_devices_uncached", fake_uncached)
    devices.clear_detection_cache()
    try:
        for _ in range(5):
            assert devices.detect_usb_gps_devices()[0]["name"] == "Garmin"
        assert calls["n"] == 1  # one detection serves the whole operation
        devices.detect_usb_gps_devices(force_refresh=True)
        assert calls["n"] == 2  # dialog open / rescan re-detects
        devices.detect_usb_gps_devices()
        assert calls["n"] == 2
    finally:
        devices.clear_detection_cache()


def test_detection_cache_expires(monkeypatch):
    from app import devices

    calls = {"n": 0}
    monkeypatch.setattr(
        devices, "_detect_usb_gps_devices_uncached",
        lambda: calls.__setitem__("n", calls["n"] + 1) or [],
    )
    monkeypatch.setattr(devices, "DETECTION_TTL_SECONDS", 0.05)
    devices.clear_detection_cache()
    try:
        devices.detect_usb_gps_devices()
        devices.detect_usb_gps_devices()
        assert calls["n"] == 1
        time.sleep(0.07)
        devices.detect_usb_gps_devices()
        assert calls["n"] == 2  # expiry re-detects; cache never widens access
    finally:
        devices.clear_detection_cache()


def test_confirmed_root_flows_never_detect(tmp_path, monkeypatch):
    from app import devices

    def boom():
        raise AssertionError("detection must not run for confirmed-root flows")

    monkeypatch.setattr(devices, "_detect_usb_gps_devices_uncached", boom)
    devices.clear_detection_cache()
    root = tmp_path / "typed-folder"
    (root / "GARMIN" / "Courses").mkdir(parents=True)
    fp = root / "GARMIN" / "Courses" / "a.gpx"
    fp.write_bytes(_gpx([(33.4, -111.9), (33.401, -111.9)]))
    devices.confirm_device_root(str(root))
    try:
        data, name = devices.read_device_file_bytes(str(fp))
        assert name == "a.gpx" and b"trkpt" in data
        assert devices.device_trail_identity({"file_path": str(fp)}) is not None
        scan = devices.scan_device_trails(root_dir=str(root))
        assert scan["count"] == 1 and scan["usb_devices"] == []
        src = tmp_path / "send.gpx"
        src.write_bytes(_gpx([(33.4, -111.9), (33.402, -111.9)]))
        out = devices.copy_gpx_to_device(src, str(root / "GARMIN" / "NewFiles"))
        assert out.exists()
    finally:
        devices.clear_detection_cache()
        devices.clear_identity_cache()


def test_security_rejections_unchanged_with_snapshot(tmp_path):
    from app import devices

    outside = tmp_path / "elsewhere"
    outside.mkdir()
    secret = outside / "trail.gpx"
    secret.write_bytes(_gpx([(33.4, -111.9), (33.401, -111.9)]))
    # Empty snapshot = nothing detected: outside paths still rejected.
    with pytest.raises(PermissionError):
        devices.read_device_file_bytes(str(secret), devices=[])
    with pytest.raises(PermissionError):
        devices.copy_gpx_to_device(secret, str(outside), devices=[])
    # Traversal out of a confirmed root still rejected.
    root = tmp_path / "confirmed2"
    root.mkdir()
    devices.confirm_device_root(str(root))
    with pytest.raises(PermissionError):
        devices.read_device_file_bytes(
            str(root / ".." / "elsewhere" / "trail.gpx"), devices=[]
        )
    # Bad extension still rejected before any root check.
    bad = root / "notes.txt"
    bad.write_bytes(b"x")
    with pytest.raises(ValueError):
        devices.read_device_file_bytes(str(bad), devices=[])
    # MTP target must match a detected device.
    with pytest.raises(PermissionError):
        devices.validate_device_target_dir(
            "mtp::Fenix|Primary|GARMIN|NewFiles", devices=[]
        )
    with pytest.raises(ValueError):
        devices.validate_device_target_dir(
            "mtp::Fenix|Primary|GARMIN|Secrets", devices=[]
        )
    # MTP file from a different device than detected is rejected.
    other = [{"name": "Edge", "drive": "mtp::Edge|Primary",
              "target_dir": "mtp::Edge|Primary|GARMIN|NewFiles"}]
    with pytest.raises(PermissionError):
        devices._validate_mtp_file_ref(
            "mtp::Fenix|Primary|GARMIN|Courses|a.gpx", devices=other
        )


# ------------------------------------------------------------- identity ----

_MULTI_SEG = (
    '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk>'
    "<trkseg>"
    '<trkpt lat="33.400" lon="-111.900"/><trkpt lat="33.401" lon="-111.900"/>'
    "</trkseg><trkseg>"
    '<trkpt lat="33.410" lon="-111.900"/><trkpt lat="33.411" lon="-111.899"/>'
    "</trkseg></trk></gpx>"
).encode()

_ROUTE_ONLY = (
    '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
    '<wpt lat="33.405" lon="-111.905"><name>Summit</name></wpt>'
    "<rte>"
    '<rtept lat="33.400" lon="-111.900"/><rtept lat="33.404" lon="-111.902"/>'
    '<rtept lat="33.408" lon="-111.900"/>'
    "</rte></gpx>"
).encode()

_WPT_ONLY = (
    '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
    '<wpt lat="33.400" lon="-111.900"/><wpt lat="33.408" lon="-111.900"/>'
    "</gpx>"
).encode()


@pytest.mark.parametrize("data", [_MULTI_SEG, _ROUTE_ONLY, _WPT_ONLY])
def test_lightweight_identity_matches_full_parse(data):
    from app.devices import _gpx_identity_from_bytes

    assert _gpx_identity_from_bytes(data) == _full_parse_identity(data)


def test_identity_reversed_same_and_corrupt_none(tmp_path):
    from app import devices

    pts = [(33.4, -111.9), (33.401, -111.9), (33.402, -111.899)]
    assert devices._gpx_identity_from_bytes(_gpx(pts)) == \
        devices._gpx_identity_from_bytes(_gpx(list(reversed(pts))))
    root = tmp_path / "dev-id"
    root.mkdir()
    devices.confirm_device_root(str(root))
    corrupt = root / "corrupt.gpx"
    corrupt.write_bytes(b"<gpx><trk><trkseg><trkpt lat='x'")
    assert devices.device_trail_identity({"file_path": str(corrupt)}, devices=[]) is None
    invalid = root / "invalid.gpx"
    invalid.write_bytes(_gpx([(999.0, -111.9), (33.401, -111.9)]))
    assert devices.device_trail_identity({"file_path": str(invalid)}, devices=[]) is None
    empty = root / "empty.gpx"
    empty.write_bytes(b'<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"></gpx>')
    assert devices.device_trail_identity({"file_path": str(empty)}, devices=[]) is None
    # MTP never downloaded to identify.
    assert devices.device_trail_identity(
        {"file_path": "mtp::Fenix|Primary|GARMIN|Courses|a.gpx"}, devices=[]
    ) is None
    devices.clear_identity_cache()


def test_identity_cache_and_invalidation(tmp_path):
    from app import devices

    root = tmp_path / "dev-cache"
    root.mkdir()
    devices.confirm_device_root(str(root))
    fp = root / "a.gpx"
    fp.write_bytes(_gpx([(33.4, -111.9), (33.401, -111.9)]))
    devices.clear_identity_cache()
    first = devices.device_trail_identity({"file_path": str(fp)}, devices=[])
    assert first is not None
    assert devices.device_trail_identity({"file_path": str(fp)}, devices=[]) == first
    # Changed file (different size + mtime) is a different cache key.
    fp.write_bytes(_gpx([(34.4, -111.9), (34.401, -111.9), (34.402, -111.9)]))
    changed = devices.device_trail_identity({"file_path": str(fp)}, devices=[])
    assert changed is not None and changed != first
    devices.clear_identity_cache()


def test_parallel_identities_match_sequential(tmp_path):
    from app import devices

    root = tmp_path / "dev-parallel"
    root.mkdir()
    devices.confirm_device_root(str(root))
    dts = []
    for i in range(20):
        fp = root / f"c{i}.gpx"
        fp.write_bytes(_gpx([(33.4 + i * 0.01, -111.9), (33.401 + i * 0.01, -111.9)]))
        dts.append({"file_path": str(fp)})
    devices.clear_identity_cache()
    sequential = [devices.device_trail_identity(dt, devices=[]) for dt in dts]
    devices.clear_identity_cache()
    parallel = devices.device_trail_identities(dts, devices=[], max_workers=4)
    assert parallel == sequential  # order preserved, results identical
    devices.clear_identity_cache()


# ------------------------------------------------------------------ bak ----

def test_device_backups_capped_at_three(tmp_path):
    from app import devices

    root = tmp_path / "dev-bak"
    root.mkdir()
    devices.confirm_device_root(str(root))
    dest = root / "course.gpx"
    dest.write_bytes(b"V0")
    (root / "course.gpx.bak7").write_bytes(b"LEGACY")  # unbounded-era leftover
    for i in range(1, 7):
        src_dir = tmp_path / f"src{i}"
        src_dir.mkdir()
        src = src_dir / "course.gpx"
        src.write_bytes(f"V{i}".encode())
        devices.copy_gpx_to_device(src, str(root), devices=[])
    assert dest.read_bytes() == b"V6"
    assert (root / "course.gpx.bak").read_bytes() == b"V5"   # newest
    assert (root / "course.gpx.bak2").read_bytes() == b"V4"
    assert (root / "course.gpx.bak3").read_bytes() == b"V3"  # oldest kept
    assert not (root / "course.gpx.bak4").exists()
    assert not (root / "course.gpx.bak7").exists()  # legacy pruned
    # Identical re-send creates no backup churn.
    devices.copy_gpx_to_device(tmp_path / "src6" / "course.gpx", str(root), devices=[])
    assert (root / "course.gpx.bak").read_bytes() == b"V5"
