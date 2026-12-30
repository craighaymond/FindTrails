"""Reusable invariant checker for GPX-editor property tests (issue #11).

The cnzdev #12 lesson: assert the exact point sequence written to disk,
not summary stats -- a skipped slice start and a junction overshoot
roughly cancel in distance totals.  This module is the shared checker
every editor operation test (deterministic or random-sequence) runs
against the *reparsed saved GPX*, so a regression in any operation
fails on the same contract:

* saved GPX reparses; every segment has >= 2 points;
* coordinates finite / in range, elevation & HR finite when present;
* timestamps strictly increasing within each segment (all-or-none);
* saved sequence equals the expected sequence exactly (lat/lon/ele/hr),
  segment by segment -- nothing skipped, nothing extra, no silent
  bridging of disconnected gaps (segment boundaries are part of the
  expected sequence);
* HR/elevation carried per surviving point (part of exact equality);
* displayed stats == saved arc: stored distance/gain equal the
  within-segment haversine / gain recomputed from the saved file
  (gap distance between segments is never counted).
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Sequence

import gpxpy

Point = dict[str, Any]          # {lat, lon, ele, time, hr} editable shape
Segment = list[Point]


def point_hr(pt: Any) -> float | None:
    for ext in getattr(pt, "extensions", []) or []:
        for el in ext.iter() if hasattr(ext, "iter") else [ext]:
            if el.tag.split("}")[-1].lower() in ("hr", "heartrate") and el.text:
                return float(el.text)
    return None


def saved_segments(gpx_bytes: bytes) -> list[Segment]:
    """Reparse saved GPX bytes into editable-shape segments."""
    gpx = gpxpy.parse(gpx_bytes.decode("utf-8-sig"))
    out: list[Segment] = []
    for trk in gpx.tracks:
        for seg in trk.segments:
            out.append([
                {
                    "lat": round(p.latitude, 6),
                    "lon": round(p.longitude, 6),
                    "ele": round(p.elevation, 1) if p.elevation is not None else None,
                    "time": p.time.isoformat() if p.time is not None else None,
                    "hr": point_hr(p),
                }
                for p in seg.points
            ])
    return out


def _norm(seg: Iterable[Point]) -> list[tuple]:
    return [
        (
            round(float(p["lat"]), 6),
            round(float(p["lon"]), 6),
            round(float(p["ele"]), 1) if p.get("ele") is not None else None,
            float(p["hr"]) if p.get("hr") is not None else None,
        )
        for p in seg
    ]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6378137.0  # gpxpy EARTH_RADIUS: displayed distance uses length_2d()
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def within_segment_distance_m(segments: Sequence[Segment]) -> float:
    """Arc length counting only inside segments -- never across gaps."""
    return sum(
        haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        for seg in segments
        for a, b in zip(seg, seg[1:])
    )


def assert_segment_invariants(segments: Sequence[Segment], *, context: str = "") -> None:
    """Structural invariants that must hold for any editor state/saved file."""
    assert segments, f"{context}: no segments"
    for si, seg in enumerate(segments):
        assert len(seg) >= 2, f"{context}: segment {si} has {len(seg)} point(s)"
        times = []
        for pi, p in enumerate(seg):
            lat, lon = float(p["lat"]), float(p["lon"])
            assert math.isfinite(lat) and math.isfinite(lon), (
                f"{context}: non-finite coord seg {si} pt {pi}: {lat}, {lon}")
            assert abs(lat) <= 90.0 and abs(lon) <= 180.0, (
                f"{context}: coord out of range seg {si} pt {pi}: {lat}, {lon}")
            assert not (lat == 0.0 and lon == 0.0), (
                f"{context}: Null Island coord seg {si} pt {pi}")
            for field in ("ele", "hr"):
                v = p.get(field)
                assert v is None or math.isfinite(float(v)), (
                    f"{context}: non-finite {field} seg {si} pt {pi}: {v!r}")
            times.append(p.get("time"))
        present = [t for t in times if t is not None]
        assert not present or len(present) == len(times), (
            f"{context}: segment {si} mixes timed and untimed points")
        assert all(b > a for a, b in zip(present, present[1:])), (
            f"{context}: segment {si} timestamps not strictly increasing")


def assert_exact_sequence(
    expected: Sequence[Segment], actual: Sequence[Segment], *, context: str = ""
) -> None:
    """Exact point-sequence equality, segment boundaries included.

    This is the assertion that catches skipped slice starts, junction
    overshoot/backtrack, dropped HR/elevation, and silent gap bridging
    (a bridged gap changes the segment structure)."""
    assert len(actual) == len(expected), (
        f"{context}: segment count {len(actual)} != expected {len(expected)} "
        f"(gap bridged or segment lost/added?)")
    for si, (exp, act) in enumerate(zip(expected, actual)):
        e, a = _norm(exp), _norm(act)
        assert a == e, (
            f"{context}: segment {si} sequence mismatch "
            f"(len {len(a)} vs {len(e)}); "
            f"first diff at index "
            f"{next((i for i, (x, y) in enumerate(zip(a, e)) if x != y), min(len(a), len(e)))}")


def assert_subsequence(
    needle: Sequence[Point], haystack: Sequence[Point], *, context: str = ""
) -> None:
    """``needle`` points appear in ``haystack`` in order (downsampling /
    trim-only operations must never invent or reorder points)."""
    it = iter(_norm(haystack))
    for pt in _norm(needle):
        for cand in it:
            if cand == pt:
                break
        else:
            raise AssertionError(f"{context}: point {pt} not a subsequence member")


def assert_displayed_stats_match_saved(
    trail: dict[str, Any], segments: Sequence[Segment], *, context: str = ""
) -> None:
    """Stored (displayed) distance/gain == recomputed from saved segments.

    Distance is within-segment only, so bridging a disconnected gap in
    the stats -- or in the file -- fails here even if totals look sane.
    Gain uses the app's single gain/loss path on the saved elevations."""
    from app.gpx_utils import elevation_gain_loss

    dist_km = within_segment_distance_m(segments) / 1000.0
    assert abs(float(trail["distance_km"]) - dist_km) <= 0.011, (
        f"{context}: displayed distance {trail['distance_km']} km != "
        f"saved within-segment arc {dist_km:.3f} km")
    gain = sum(
        elevation_gain_loss([p.get("ele") for p in seg])[0] for seg in segments
    )
    assert abs(float(trail["elevation_gain_m"]) - gain) <= 0.2, (
        f"{context}: displayed gain {trail['elevation_gain_m']} m != "
        f"saved gain {gain:.1f} m")


def assert_saved_editor_invariants(
    expected: Sequence[Segment],
    gpx_bytes: bytes,
    trail: dict[str, Any] | None = None,
    *,
    context: str = "",
) -> list[Segment]:
    """Full contract: reparse + structural + exact sequence + stats."""
    actual = saved_segments(gpx_bytes)
    assert_segment_invariants(actual, context=context)
    assert_exact_sequence(expected, actual, context=context)
    if trail is not None:
        assert_displayed_stats_match_saved(trail, actual, context=context)
    return actual
