"""Snap-to candidates for the GPX editor Optimize panel.

Architecture hook for a future full "Optimize trail": the unit of work is
one contiguous range (`snap_candidates_for_range` / `rank_snap_candidates`).
`plan_full_trail_optimize` already enumerates those ranges for every
segment of a trail, so a whole-trail optimize can iterate the same
range pipeline (geometry optimize + optional snap) segment by segment
without forking geometry logic.
"""
from __future__ import annotations

import math
from typing import Any

TRAIL_HIGHWAYS = {"path", "track", "bridleway", "footway", "cycleway", "steps"}
ROAD_HIGHWAYS = {"residential", "unclassified", "tertiary", "living_street",
                 "service", "pedestrian"}
HIGHWAY_HIGHWAYS = {"primary", "secondary", "primary_link", "secondary_link",
                    "tertiary_link"}
EXCLUDED_HIGHWAYS = {"motorway", "trunk", "motorway_link", "trunk_link",
                     "construction", "proposed", "raceway", "busway"}


def _xy(lat: float, lon: float, kx: float) -> tuple[float, float]:
    return lon * kx, lat * 111132.0


def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    len2 = dx * dx + dy * dy
    t = 0.0 if len2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy)), t


def _line_length_m(pts, kx):
    total = 0.0
    for a, b in zip(pts, pts[1:]):
        ax, ay = _xy(a[0], a[1], kx)
        bx, by = _xy(b[0], b[1], kx)
        total += math.hypot(bx - ax, by - ay)
    return total


def _project(pts, lat, lon, kx):
    """Nearest point on polyline: (distance_m, arc_m, lat, lon)."""
    px, py = _xy(lat, lon, kx)
    best = (float("inf"), 0.0, lat, lon)
    arc = 0.0
    for a, b in zip(pts, pts[1:]):
        ax, ay = _xy(a[0], a[1], kx)
        bx, by = _xy(b[0], b[1], kx)
        seg_len = math.hypot(bx - ax, by - ay)
        d, t = _seg_dist(px, py, ax, ay, bx, by)
        if d < best[0]:
            best = (d, arc + t * seg_len,
                    a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))
        arc += seg_len
    return best


def _slice_between(pts, arc_a, arc_b, kx):
    """Candidate vertices between two arc positions (either direction)."""
    lo, hi = min(arc_a, arc_b), max(arc_a, arc_b)
    out, arc = [], 0.0
    for a, b in zip(pts, pts[1:]):
        ax, ay = _xy(a[0], a[1], kx)
        bx, by = _xy(b[0], b[1], kx)
        seg_len = math.hypot(bx - ax, by - ay)
        if lo < arc + seg_len and hi > arc:
            for target in (lo, hi):
                if arc < target < arc + seg_len and seg_len > 0:
                    t = (target - arc) / seg_len
                    out.append((a[0] + t * (b[0] - a[0]),
                                a[1] + t * (b[1] - a[1]),
                                a[2] if len(a) > 2 else None))
            if lo <= arc + seg_len <= hi:
                out.append(b)
        arc += seg_len
    # Dedupe consecutive near-identical points, keep order along candidate.
    deduped = []
    for p in out:
        if not deduped or abs(p[0] - deduped[-1][0]) > 1e-7 or abs(p[1] - deduped[-1][1]) > 1e-7:
            deduped.append(p)
    if arc_a > arc_b:
        deduped.reverse()
    return deduped


def _simplify(pts, tol_m, kx, cap=500):
    if len(pts) <= 2:
        return list(pts)
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = _xy(pts[a][0], pts[a][1], kx)
        bx, by = _xy(pts[b][0], pts[b][1], kx)
        worst, worst_d = -1, tol_m
        for i in range(a + 1, b):
            px, py = _xy(pts[i][0], pts[i][1], kx)
            d, _ = _seg_dist(px, py, ax, ay, bx, by)
            if d > worst_d:
                worst, worst_d = i, d
        if worst > 0:
            keep[worst] = True
            stack.extend([(a, worst), (worst, b)])
    out = [p for p, k in zip(pts, keep) if k]
    if len(out) > cap:  # stride down, endpoints preserved
        step = (len(out) - 1) / (cap - 1)
        out = [out[round(i * step)] for i in range(cap)]
    return out


def score_candidate(selection, raw, kx):
    """Score one raw candidate against the selected range, or None."""
    pts = [(float(p[0]), float(p[1]), p[2] if len(p) > 2 else None)
           for p in raw.get("points") or [] if p and len(p) >= 2]
    if len(pts) < 2 or len(selection) < 2:
        return None
    # Deviation of every selected point from the candidate line.
    sample = selection
    if len(sample) > 400:
        step = (len(sample) - 1) / 399
        sample = [selection[round(i * step)] for i in range(400)]
    devs = [_project(pts, p[0], p[1], kx)[0] for p in sample]
    mean_dev = sum(devs) / len(devs)
    max_dev = max(devs)
    coverage = sum(1 for d in devs if d <= 30.0) / len(devs)
    if coverage < 0.5 or mean_dev > 60.0 or max_dev > 200.0:
        return None
    _, arc_a, _, _ = _project(pts, selection[0][0], selection[0][1], kx)
    _, arc_b, _, _ = _project(pts, selection[-1][0], selection[-1][1], kx)
    interior = _slice_between(pts, arc_a, arc_b, kx)
    # Snapped range: selection endpoints preserved exactly (so it joins
    # the untouched geometry), interior follows the mapped line.
    snapped = [(selection[0][0], selection[0][1], selection[0][2] if len(selection[0]) > 2 else None)]
    for p in interior:
        if _project([snapped[-1], snapped[-1]], p[0], p[1], kx)[0] > 1.0:
            snapped.append(p)
    end = (selection[-1][0], selection[-1][1], selection[-1][2] if len(selection[-1]) > 2 else None)
    if len(snapped) < 2 or abs(snapped[-1][0] - end[0]) > 1e-7 or abs(snapped[-1][1] - end[1]) > 1e-7:
        snapped.append(end)
    snapped = _simplify(snapped, 2.0, kx)
    sel_len = _line_length_m(selection, kx)
    snap_len = _line_length_m(snapped, kx)
    warnings = list(raw.get("warnings") or [])
    if max_dev > 30:
        warnings.append(f"up to {round(max_dev)} m from your selected points")
    if sel_len > 0 and abs(snap_len - sel_len) / sel_len > 0.2:
        warnings.append("length changes by more than 20%")
    legality = int(raw.get("legality_rank", 0))  # 0 legal, 1 caution, 2 restricted
    confidence = float(raw.get("confidence", 0.7))
    score = (legality * 1000 + mean_dev * 2 + max_dev * 0.5
             + (1 - coverage) * 200 + (1 - confidence) * 50)
    return {
        "name": raw.get("name") or "Unnamed trail",
        "kind": raw.get("kind") or "trail",
        "sources": list(raw.get("sources") or [raw.get("source_label") or "Mapped data"]),
        "points": [{"lat": round(p[0], 6), "lon": round(p[1], 6),
                    "ele": p[2]} for p in snapped],
        "point_count": len(snapped),
        "mean_deviation_m": round(mean_dev, 1),
        "max_deviation_m": round(max_dev, 1),
        "coverage_pct": round(coverage * 100),
        "distance_delta_m": round(snap_len - sel_len),
        "fit_score": round(max(0.0, 100.0 - (mean_dev * 1.5 + max_dev * 0.3 + (1 - coverage) * 40))),
        "legality_rank": legality,
        "confidence": confidence,
        "warnings": warnings,
        "_score": score,
    }


def _resampled(pts, n=20):
    if len(pts) <= 2:
        return [(p["lat"], p["lon"]) for p in pts]
    step = (len(pts) - 1) / (n - 1)
    return [(pts[round(i * step)]["lat"], pts[round(i * step)]["lon"]) for i in range(n)]


def rank_snap_candidates(selection, raw_candidates, limit=8):
    """Dedupe identical geometry (merging sources), rank best-fit first."""
    if len(selection) < 2:
        return []
    kx = 111320.0 * max(0.15, math.cos(math.radians(selection[0][0])))
    scored = []
    for raw in raw_candidates:
        c = score_candidate(selection, raw, kx)
        if c:
            scored.append(c)
    scored.sort(key=lambda c: c["_score"])
    merged: list[dict[str, Any]] = []
    for cand in scored:
        dup = None
        for kept in merged:
            a, b = _resampled(kept["points"]), _resampled(cand["points"])
            mean = sum(_project([(p[0], p[1]) for p in b], p[0], p[1], kx)[0]
                       for p in a) / len(a)
            if mean < 4.0:
                dup = kept
                break
        if dup is None:
            merged.append(cand)
        else:
            for s in cand["sources"]:
                if s not in dup["sources"]:
                    dup["sources"].append(s)
            if dup["name"].startswith("Unnamed") and not cand["name"].startswith("Unnamed"):
                dup["name"] = cand["name"]
            dup["confidence"] = max(dup["confidence"], cand["confidence"])
            for w in cand["warnings"]:
                if w not in dup["warnings"]:
                    dup["warnings"].append(w)
    # Parallel-trail ambiguity: a near-tied but geometrically distinct
    # runner-up means the user must look carefully before applying.
    if len(merged) >= 2 and merged[1]["_score"] - merged[0]["_score"] < 25:
        merged[0]["warnings"].append(
            "another mapped line fits almost as well — check the preview")
    out = merged[:limit]
    for i, c in enumerate(out):
        c["id"] = f"snap-{i + 1}"
        c["rank"] = i + 1
        c.pop("_score", None)
    return out


def plan_full_trail_optimize(segments):
    """Hook for a future full "Optimize trail": enumerate the contiguous
    ranges a whole-trail pass would process, one per segment, reusing the
    same range pipeline (geometry optimize + optional snap candidates)."""
    return [
        {"segment_index": i, "start": 0, "end": len(seg) - 1,
         "point_count": len(seg)}
        for i, seg in enumerate(segments or []) if len(seg) > 2
    ]


def osm_raw_candidates(elements, activity="hiking", allow_highways=False):
    out = []
    for el in elements or []:
        if el.get("type") != "way":
            continue
        tags = el.get("tags") or {}
        hw = tags.get("highway") or ""
        if hw in EXCLUDED_HIGHWAYS:
            continue
        if hw in HIGHWAY_HIGHWAYS and not allow_highways:
            continue
        if hw not in TRAIL_HIGHWAYS | ROAD_HIGHWAYS | HIGHWAY_HIGHWAYS:
            continue
        access = (tags.get("access") or "").lower()
        if access in ("private", "no"):
            continue
        mode_key = {"hiking": "foot", "mtb": "bicycle", "bike": "bicycle",
                    "horse": "horse"}.get(activity, "foot")
        if (tags.get(mode_key) or "").lower() in ("no", "private"):
            continue
        geom = el.get("geometry") or []
        pts = [(g["lat"], g["lon"], None) for g in geom
               if g.get("lat") is not None and g.get("lon") is not None]
        if len(pts) < 2:
            continue
        name = tags.get("name") or tags.get("ref") or ""
        warnings, legality, confidence = [], 0, 0.85
        if hw in TRAIL_HIGHWAYS:
            kind = "trail" if name else "unnamed_trail"
            if not name:
                warnings.append("unnamed trail — lower confidence")
                confidence = 0.6
                legality = 1
        elif hw in HIGHWAY_HIGHWAYS:
            kind = "highway"
            warnings.append("larger road — check traffic and legality")
            legality, confidence = 2, 0.8
        else:
            kind = "road"
            warnings.append("road/street, not a trail")
            legality, confidence = 1, 0.8
        if access in ("permissive", "customers", "destination"):
            warnings.append(f"access: {access}")
            legality = max(legality, 1)
        out.append({
            "name": name or ("Unnamed trail" if kind == "unnamed_trail" else "Unnamed road"),
            "kind": kind, "sources": ["OpenStreetMap"], "points": pts,
            "warnings": warnings, "legality_rank": legality,
            "confidence": confidence,
        })
    return out


def geojson_raw_candidates(records, source_fallback, kind="trail", confidence=0.9):
    out = []
    for rec in records or []:
        gj = rec.get("geojson") or {}
        lines = ([gj.get("coordinates") or []] if gj.get("type") == "LineString"
                 else gj.get("coordinates") or [] if gj.get("type") == "MultiLineString"
                 else [])
        for line in lines:
            pts = [(float(c[1]), float(c[0]),
                    float(c[2]) if len(c) > 2 and c[2] is not None else None)
                   for c in line if c and len(c) >= 2]
            if len(pts) >= 2:
                out.append({
                    "name": rec.get("name") or "Unnamed trail",
                    "kind": kind,
                    "sources": [rec.get("source_label") or source_fallback],
                    "points": pts, "warnings": [],
                    "legality_rank": 0, "confidence": confidence,
                })
    return out
