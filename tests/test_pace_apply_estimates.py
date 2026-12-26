"""Use my stats / Reset values + drawer & trip time estimates."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import app.database as database
import app.trips as trips
from app.config import AppSettings
from app.gpx_utils import (
    STANDARD_PACES,
    analyze_recorded_paces,
    estimate_activity_detail,
    estimate_activity_minutes,
    extract_elevation_profile,
    pace_basis,
)

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app/static/index.html").read_text(encoding="utf-8")


def test_standard_paces_match_settings_defaults_exactly():
    s = AppSettings()
    assert STANDARD_PACES["hike"] == {"flat_mph": s.hike_pace_mph,
                                      "climb_ft_per_hr": s.hike_climb_ft_per_hr} == {
        "flat_mph": 3.0, "climb_ft_per_hr": 2000.0}
    assert STANDARD_PACES["bike"]["flat_mph"] == s.bike_pace_mph == 8.0
    assert STANDARD_PACES["bike"]["climb_ft_per_hr"] == s.bike_climb_ft_per_hr == 3000.0
    assert STANDARD_PACES["horse"]["flat_mph"] == s.horse_pace_mph == 4.0
    assert STANDARD_PACES["ohv"]["flat_mph"] == s.ohv_pace_mph == 12.0
    assert STANDARD_PACES["ski"]["flat_mph"] == s.ski_pace_mph == 4.5
    # JS mirror carries the same constants + exact labels
    for token in ("flat: 3.0, climb: 2000", "flat: 8.0, climb: 3000",
                  "flat: 4.0", "flat: 12.0", "flat: 4.5"):
        assert token in JS
    assert ">Use my stats</button>" in HTML
    assert ">Reset values</button>" in HTML
    assert "Reset to standard" not in HTML and "Reset to standard" not in JS


def test_estimate_math_and_basis():
    s = AppSettings()
    # 10 mi + 2000 ft at Naismith 3 mph / 2000 ft/hr = 3h20 + 1h = 260
    d = estimate_activity_detail(16.0934, 609.6, "hike", s)
    assert d == {"minutes": 260, "activity": "hike", "flat_mph": 3.0,
                 "climb_ft_per_hr": 2000, "basis": "standard"}
    custom = AppSettings(hike_pace_mph=2.5)
    d2 = estimate_activity_detail(16.0934, 609.6, "hike", custom)
    assert d2["minutes"] == 300 and d2["basis"] == "your settings"
    assert estimate_activity_minutes(16.0934, 609.6, "hike", s) == 260
    # ohv: distance only
    assert estimate_activity_detail(19.3121, 3000, "ohv", s)["minutes"] == 60
    assert pace_basis("ohv", s)["climb_ft_per_hr"] is None
    # horse/ski climb derives from hike climb setting
    assert pace_basis("horse", s)["climb_ft_per_hr"] == 2300
    assert pace_basis("ski", AppSettings(hike_climb_ft_per_hr=1000))["basis"] == "your settings"
    assert estimate_activity_detail(0, 100, "hike", s)["minutes"] == 0


def _recorded_gpx(tmp_path, name="Recorded Hike", flat_pts=60, climb_pts=0):
    """GPX with timestamps: flat_pts x ~100m at 3 mph, then climb."""
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    pts, lat, ele, t = [], 33.4, 300.0, t0
    # 100 m in 74.6 s ~= 3.0 mph; lat step for 100 m
    for i in range(flat_pts + climb_pts + 1):
        pts.append((lat, ele, t))
        lat += 0.0009
        if i >= flat_pts:
            ele += 8.0  # 8% grade
        t += timedelta(seconds=(74.6 if i < flat_pts else 110) * (1 + ((i % 5) - 2) * 0.06))
    body = "".join(
        f'<trkpt lat="{la:.6f}" lon="-111.9"><ele>{e}</ele>'
        f"<time>{tt.strftime('%Y-%m-%dT%H:%M:%SZ')}</time></trkpt>"
        for la, e, tt in pts)
    path = tmp_path / "rec.gpx"
    path.write_text(
        f'<?xml version="1.0"?><gpx version="1.1" '
        f'xmlns="http://www.topografix.com/GPX/1/1"><trk><name>{name}</name>'
        f"<trkseg>{body}</trkseg></trk></gpx>", encoding="utf-8")
    dist_km = (flat_pts + climb_pts) * 0.1
    return path, dist_km, climb_pts * 8.0


def test_recorded_sufficiency_flags(tmp_path):
    path, dist, gain = _recorded_gpx(tmp_path, flat_pts=60, climb_pts=40)
    out = analyze_recorded_paces([{
        "file_path": str(path), "name": "Recorded Hike", "source": "file",
        "source_id": "x", "distance_km": dist, "elevation_gain_m": gain}])
    hike = out["activities"][0]
    assert hike["activity"] == "hike"
    assert hike["flat_sufficient"] is True
    assert hike["climb_sufficient"] is True
    assert 2.7 < hike["naismith_pace_mph"] < 3.3
    assert hike["standard_flat_mph"] == 3.0
    assert hike["standard_climb_ft_per_hr"] == 2000.0

    # Tiny flat-only recording: neither bucket sufficient for apply
    path2, dist2, gain2 = _recorded_gpx(tmp_path, flat_pts=5, climb_pts=0)
    out2 = analyze_recorded_paces([{
        "file_path": str(path2), "name": "Short Hike", "source": "file",
        "source_id": "y", "distance_km": max(dist2, 0.5),
        "elevation_gain_m": 0}])
    if out2["activities"]:
        assert out2["activities"][0]["climb_sufficient"] is False
        assert out2["activities"][0]["fit_climb_fph"] is None


def test_profile_payload_carries_estimate_basis(tmp_path):
    path, _, _ = _recorded_gpx(tmp_path)
    prof = extract_elevation_profile(path.read_bytes(), settings=AppSettings(),
                                     trail_name="Recorded Hike")
    assert prof["est_hike_min"] > 0
    assert prof["est_flat_mph"] == 3.0
    assert prof["est_climb_ft_per_hr"] == 2000
    assert prof["est_basis"] == "standard"


def test_trip_estimates_per_trail_and_total(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    ids = []
    for i, (dist, gain) in enumerate([(16.0934, 609.6), (8.0467, 0.0)]):
        p = tmp_path / f"t{i}.gpx"
        p.write_bytes(b"<gpx/>")
        ids.append(database.insert_trail({
            "name": f"Hike {i}", "filename": p.name, "file_path": str(p),
            "country": "USA", "state": "Utah", "source": "file",
            "source_id": str(i), "source_url": None, "sha256": f"s{i}",
            "distance_km": dist, "elevation_gain_m": gain,
            "elevation_loss_m": gain, "route_type": "Loop",
            "difficulty": "", "activities": ["Hiking"], "gpx_date": "",
            "min_lat": 38.5, "max_lat": 38.6, "min_lon": -109.6,
            "max_lon": -109.5, "center_lat": 38.55, "center_lon": -109.55,
            "start_lat": 38.5, "start_lon": -109.6, "end_lat": 38.6,
            "end_lon": -109.5, "point_count": 2,
            "geojson": '{"type":"LineString","coordinates":[]}'})["id"])
    trip = trips.create_trip("Moab")
    trips.add_trails_to_trip(trip["id"], ids)
    full = trips.get_trip(trip["id"])
    # 260 min (10mi+2000ft) + 100 min (5mi flat) at standard paces
    assert [m["est_minutes"] for m in full["trails"]] == [260, 100]
    assert full["total_est_minutes"] == 360
    assert full["trails"][0]["est_basis"] in ("standard", "your settings")
    listed = trips.list_trips()
    assert listed[0]["total_est_minutes"] == 360


def test_frontend_wiring():
    # apply/reset: per-activity + all, confirm material, skipped, undo
    assert 'id="btn-pace-use-my-stats"' in HTML
    assert 'id="btn-pace-reset-values"' in HTML
    assert "data-pace-apply" in JS and "data-pace-reset" in JS
    assert "_paceChanges" in JS and "flat_sufficient" in JS
    assert "climb_sufficient" in JS and "Skipped:" in JS
    assert "toastWithUndo" in JS and "Pace values restored" in JS
    assert "overwrite your custom pace" in JS
    # drawer + explore + preview basis, trip estimates
    assert JS.count("${_estSpanHtml(prof)}") == 2
    assert "_estBasisTitle" in JS
    assert "total_est_minutes" in JS and "dayEst" in JS
    assert "m.est_minutes" in JS
    assert "onclick=" not in JS and "onclick=" not in HTML
