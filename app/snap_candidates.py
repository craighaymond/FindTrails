"""Snap-to candidates + whole-trail Optimize chunk planning.

The unit of work is one contiguous range (`rank_snap_candidates`).
`plan_optimize_trail_chunks` partitions every segment into chunks at
natural boundaries (segment/disconnected ends, waypoints, junctions,
sharp direction changes, snap-kind changes when supplied) with
point/length caps, mirroring the editor's JS planner so tests pin the
same contract on both sides. Neighbouring chunks share the boundary
point exactly; chunks never cross a segment.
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


def _resampled(pts, n=20, kx=111320.0):
    """Arc-length resample: index resampling dilutes parallel lines
    whose simplified geometry shares selection endpoints, merging
    distinct parallel candidates that must stay separate."""
    if len(pts) <= 2:
        return [(p["lat"], p["lon"]) for p in pts]
    xy = [_xy(p["lat"], p["lon"], kx) for p in pts]
    arc = [0.0]
    for a, b in zip(xy, xy[1:]):
        arc.append(arc[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    total = arc[-1]
    if total <= 0:
        return [(pts[0]["lat"], pts[0]["lon"])] * n
    out = []
    j = 1
    for i in range(n):
        target = total * i / (n - 1)
        while j < len(arc) - 1 and arc[j] < target:
            j += 1
        seg_len = arc[j] - arc[j - 1]
        t = 0.0 if seg_len <= 0 else (target - arc[j - 1]) / seg_len
        out.append((pts[j - 1]["lat"] + t * (pts[j]["lat"] - pts[j - 1]["lat"]),
                    pts[j - 1]["lon"] + t * (pts[j]["lon"] - pts[j - 1]["lon"])))
    return out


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
            a, b = _resampled(kept["points"], kx=kx), _resampled(cand["points"], kx=kx)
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


def _pt_latlon(p):
    if isinstance(p, dict):
        return float(p["lat"]), float(p["lon"])
    return float(p[0]), float(p[1])


def _fidelity_clamp(v):
    return max(0, min(100, round(float(v or 0))))


def _fidelity_grade(score):
    return ("Excellent" if score >= 90 else "Good" if score >= 75
            else "Fair" if score >= 55 else "Poor")


def optimization_fidelity(original, replacement, *, mode=None,
                          candidate=None, warnings=None):
    """Optimization fidelity for one range/chunk (JS mirror).

    Headline 0-100 with geometry/snap/preservation/reduction/risk
    breakdown; warnings are returned verbatim and serious warnings /
    poor fits cap the headline. Points are dicts or (lat, lon[, ele]).
    """
    orig = list(original or [])
    repl = list(replacement or [])
    mode = mode or ("snap" if candidate else "geometry")
    warns = list(dict.fromkeys(
        list((candidate or {}).get("warnings") or []) + list(warnings or [])))
    if len(orig) < 2 or len(repl) < 2:
        return {"score": 0, "grade": "Poor", "mode": mode,
                "geometry": {"score": 0, "mean_deviation_m": 0,
                             "max_deviation_m": 0, "within_3m_pct": 0,
                             "within_10m_pct": 0},
                "snap": None,
                "preservation": {"score": 0, "distance_delta_pct": 0,
                                 "gain_delta_m": 0,
                                 "endpoints_preserved": False,
                                 "data_preserved_pct": 0},
                "reduction": {"score": 0, "before": len(orig),
                              "after": len(repl), "removed": 0,
                              "removed_pct": 0},
                "risk": {"score": 0, "warnings": warns},
                "warnings": warns or ["not enough points to score"]}
    o_latlon = [_pt_latlon(p) for p in orig]
    r_latlon = [_pt_latlon(p) for p in repl]
    kx = 111320.0 * max(0.15, math.cos(math.radians(o_latlon[0][0])))
    devs = [_project(r_latlon, lat, lon, kx)[0] for lat, lon in o_latlon]
    mean_dev = sum(devs) / len(devs)
    max_dev = max(devs)
    within3 = sum(1 for d in devs if d <= 3) / len(devs) * 100
    within10 = sum(1 for d in devs if d <= 10) / len(devs) * 100
    geometry_score = _fidelity_clamp(
        100 - mean_dev * 2.2 - max_dev * 0.55 - (100 - within3) * 0.25)

    def ele_of(p):
        if isinstance(p, dict):
            return p.get("ele")
        return p[2] if len(p) > 2 else None

    def stats(pts, latlon):
        length = _line_length_m(latlon, kx)
        gain = 0.0
        for a, b in zip(pts, pts[1:]):
            ea, eb = ele_of(a), ele_of(b)
            if ea is not None and eb is not None and eb > ea:
                gain += eb - ea
        return length, gain

    before_len, before_gain = stats(orig, o_latlon)
    after_len, after_gain = stats(repl, r_latlon)
    distance_delta_pct = ((after_len - before_len) / before_len * 100
                          if before_len else 0.0)
    gain_delta = after_gain - before_gain
    endpoints = (abs(o_latlon[0][0] - r_latlon[0][0]) < 1e-9
                 and abs(o_latlon[0][1] - r_latlon[0][1]) < 1e-9
                 and abs(o_latlon[-1][0] - r_latlon[-1][0]) < 1e-9
                 and abs(o_latlon[-1][1] - r_latlon[-1][1]) < 1e-9)

    def data_ratio(field):
        def has(p):
            if isinstance(p, dict):
                return p.get(field) is not None
            return field == "ele" and len(p) > 2 and p[2] is not None
        had = sum(1 for p in orig if has(p))
        if not had:
            return 1.0
        kept = sum(1 for p in repl if has(p))
        return min(1.0, kept / min(had, len(repl)))

    data_pct = round(sum(data_ratio(f) for f in ("ele", "time", "hr")) / 3 * 100)
    preservation_score = _fidelity_clamp(
        100 - abs(distance_delta_pct) * 2.5
        - min(25, abs(gain_delta) * 0.15)
        - (0 if endpoints else 30) - (100 - data_pct) * 0.3)
    removed = max(0, len(orig) - len(repl))
    removed_pct = removed / len(orig) * 100 if orig else 0
    reduction_score = (0 if mode == "keep" else _fidelity_clamp(
        100 * (1 - math.exp(-removed_pct / 45))))
    snap = None
    if mode == "snap" and candidate:
        fit = float(candidate.get("fit_score", geometry_score))
        coverage = float(candidate.get("coverage_pct", within10))
        confidence = float(candidate.get("confidence", 0.7))
        snap = {"score": _fidelity_clamp(
                    fit * 0.55 + coverage * 0.3 + confidence * 15),
                "fit_score": round(fit), "coverage_pct": round(coverage),
                "confidence": round(confidence, 2)}
    severe = any(any(k in w.lower() for k in
                     ("access", "private", "closed", "almost as well",
                      "more than 20%")) for w in warns)
    risk_score = _fidelity_clamp(
        100 - len(warns) * 12 - (18 if severe else 0)
        - (20 if max_dev > 30 else 8 if max_dev > 15 else 0))
    if mode == "keep":
        score = 100
    elif snap:
        score = (geometry_score * 0.35 + snap["score"] * 0.25
                 + preservation_score * 0.25 + reduction_score * 0.05
                 + risk_score * 0.10)
    else:
        score = (geometry_score * 0.55 + preservation_score * 0.30
                 + reduction_score * 0.05 + risk_score * 0.10)
    if mode != "keep":
        if max_dev > 60 or mean_dev > 25:
            score = min(score, 49)
        elif max_dev > 30 or mean_dev > 12:
            score = min(score, 69)
        elif severe:
            score = min(score, 79)
    score = _fidelity_clamp(score)
    return {
        "score": score, "grade": _fidelity_grade(score), "mode": mode,
        "geometry": {"score": geometry_score,
                     "mean_deviation_m": round(mean_dev, 1),
                     "max_deviation_m": round(max_dev, 1),
                     "within_3m_pct": round(within3),
                     "within_10m_pct": round(within10)},
        "snap": snap,
        "preservation": {"score": preservation_score,
                         "distance_delta_pct": round(distance_delta_pct, 1),
                         "gain_delta_m": round(gain_delta),
                         "endpoints_preserved": endpoints,
                         "data_preserved_pct": data_pct},
        "reduction": {"score": reduction_score, "before": len(orig),
                      "after": len(repl), "removed": removed,
                      "removed_pct": round(removed_pct)},
        "risk": {"score": risk_score, "warnings": warns},
        "warnings": warns,
    }


def trail_optimization_fidelity(segments, chunks, decisions,
                                replacements=None):
    """Whole-trail fidelity from per-chunk replacements (JS mirror).

    ``replacements`` parallels chunks; None means kept original.
    """
    per_chunk, warnings = [], []
    weighted = weight = 0
    for i, chunk in enumerate(chunks or []):
        s_idx = chunk.get("segment_index", chunk.get("sIdx", 0))
        seg = (segments or [])[s_idx] if s_idx < len(segments or []) else []
        range_pts = seg[chunk["start"]:chunk["end"] + 1]
        decision = (decisions or [])[i] if i < len(decisions or []) else None
        repl = (replacements or [])[i] if replacements and i < len(replacements) else None
        if repl is None:
            fidelity = optimization_fidelity(range_pts, range_pts, mode="keep")
        else:
            fidelity = optimization_fidelity(
                range_pts, repl,
                mode=(decision or {}).get("type", "geometry")
                if isinstance(decision, dict) else "geometry",
                candidate=(decision or {}).get("candidate")
                if isinstance(decision, dict) else None)
        per_chunk.append({"index": i, "fidelity": fidelity})
        w = max(1, len(range_pts))
        weighted += fidelity["score"] * w
        weight += w
        warnings.extend(f"Chunk {i + 1}: {w_}" for w_ in fidelity["warnings"])
    score = _fidelity_clamp(weighted / weight) if weight else 0
    worst = min(per_chunk, key=lambda e: e["fidelity"]["score"], default=None)
    return {"score": score, "grade": _fidelity_grade(score),
            "per_chunk": per_chunk, "warnings": warnings,
            "worst_chunk": ({"index": worst["index"],
                             "score": worst["fidelity"]["score"]}
                            if worst else None)}


def plan_optimize_trail_chunks(segments, waypoints=None, *,
                               max_points=120, max_length_m=1600.0,
                               waypoint_radius_m=40.0,
                               junction_radius_m=18.0,
                               sharp_turn_deg=70.0, snap_kinds=None):
    """Partition segments into Optimize-trail chunks (see module doc).

    Points may be dicts ({lat, lon}) or (lat, lon[, ele]) tuples.
    Returns chunk dicts with segment_index/start/end/point_count/
    length_m/suggested/kind/similarity_key/boundary_reasons.
    """
    segs = []
    for seg in segments or []:
        pts = []
        for p in seg or []:
            try:
                pts.append(_pt_latlon(p))
            except Exception:
                pts = []
                break
        segs.append(pts)
    wpts = []
    for wp in waypoints or []:
        try:
            wpts.append((_pt_latlon(wp), wp.get("name") if isinstance(wp, dict) else None))
        except Exception:
            continue

    def angle(a, b):
        la, lb = math.hypot(*a), math.hypot(*b)
        if not la or not lb:
            return 0.0
        c = max(-1.0, min(1.0, (a[0] * b[0] + a[1] * b[1]) / (la * lb)))
        return math.degrees(math.acos(c))

    chunks = []
    for s_idx, seg in enumerate(segs):
        if len(seg) < 2:
            continue
        kx = 111320.0 * max(0.15, math.cos(math.radians(seg[0][0])))
        xy = [(lon * kx, lat * 111132.0) for lat, lon in seg]
        arc = [0.0]
        for a, b in zip(xy, xy[1:]):
            arc.append(arc[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
        bounds: dict[int, set] = {}

        def add(i, reason):
            if 0 <= i < len(seg):
                bounds.setdefault(i, set()).add(reason)

        add(0, "segment-start")
        add(len(seg) - 1, "segment-end")

        def gap_m(p, q):
            return math.hypot((p[1] - q[1]) * kx, (p[0] - q[0]) * 111132.0)

        if s_idx > 0 and segs[s_idx - 1] and gap_m(seg[0], segs[s_idx - 1][-1]) > 50:
            add(0, "disconnected")
        if (s_idx < len(segs) - 1 and segs[s_idx + 1]
                and gap_m(seg[-1], segs[s_idx + 1][0]) > 50):
            add(len(seg) - 1, "disconnected")
        wp_names: dict[int, list] = {}
        for (wlat, wlon), name in wpts:
            dists = [gap_m(pt, (wlat, wlon)) for pt in seg]
            best = min(range(len(seg)), key=lambda i: dists[i])
            if 0 < best < len(seg) - 1 and dists[best] <= waypoint_radius_m:
                add(best, "waypoint")
                wp_names.setdefault(best, []).append(name or "Waypoint")
        for o_idx, other in enumerate(segs):
            if o_idx == s_idx or not other:
                continue
            for end_pt in (other[0], other[-1]):
                dists = [gap_m(pt, end_pt) for pt in seg]
                best = min(range(len(seg)), key=lambda i: dists[i])
                if 0 < best < len(seg) - 1 and dists[best] <= junction_radius_m:
                    add(best, "junction")

        def turn_at(i):
            a = i
            while a > 0 and arc[i] - arc[a] < 25:
                a -= 1
            b = i
            while b < len(seg) - 1 and arc[b] - arc[i] < 25:
                b += 1
            if a == i or b == i:
                return 0.0
            return angle((xy[i][0] - xy[a][0], xy[i][1] - xy[a][1]),
                         (xy[b][0] - xy[i][0], xy[b][1] - xy[i][1]))

        last_arc = -1e18
        for i in range(2, len(seg) - 2):
            turn = turn_at(i)
            if turn < sharp_turn_deg:
                continue
            if turn < turn_at(i - 1) or turn < turn_at(i + 1):
                continue
            if arc[i] - last_arc < 120:
                continue
            add(i, "direction")
            last_arc = arc[i]
        kinds = (snap_kinds or [None] * len(segs))[s_idx] \
            if snap_kinds and s_idx < len(snap_kinds) else None
        if kinds:
            for i in range(1, min(len(kinds), len(seg) - 1)):
                if kinds[i] and kinds[i - 1] and kinds[i] != kinds[i - 1]:
                    add(i, "snap-change")
        cuts = sorted(bounds)
        capped = [cuts[0]]
        for end in cuts[1:]:
            start = capped[-1]
            while end - start + 1 > max_points or arc[end] - arc[start] > max_length_m:
                limit = start + max_points - 1
                j = start + 1
                while j < end and arc[j] - arc[start] <= max_length_m:
                    j += 1
                limit = min(limit, max(start + 2, j - 1), end - 1)
                lo = max(start + 2, int(limit - max_points * 0.2))
                best = max(range(lo, limit + 1), key=lambda i: (turn_at(i), i))
                add(best, "cap")
                capped.append(best)
                start = best
            capped.append(end)
        cuts = capped
        hard = {"waypoint", "junction", "snap-change", "segment-start",
                "segment-end", "disconnected"}
        merged = True
        while merged and len(cuts) > 2:
            merged = False
            for c in range(1, len(cuts) - 1):
                left = cuts[c] - cuts[c - 1] + 1
                right = cuts[c + 1] - cuts[c] + 1
                if ((left < 4 or right < 4)
                        and cuts[c + 1] - cuts[c - 1] + 1 <= max_points
                        and arc[cuts[c + 1]] - arc[cuts[c - 1]] <= max_length_m
                        and not (bounds.get(cuts[c], set()) & hard)):
                    cuts.pop(c)
                    merged = True
                    break
        for start, end in zip(cuts, cuts[1:]):
            pts = seg[start:end + 1]
            suggested = max(2, len(_simplify(
                [(lat, lon, None) for lat, lon in pts], 3.0, kx)))
            length_m = arc[end] - arc[start]
            chord = math.hypot(xy[end][0] - xy[start][0],
                               xy[end][1] - xy[start][1])
            sinuosity = length_m / chord if chord > 1 else 1.0
            turn_total, reversals, prev, last = 0.0, 0, None, start
            for i in range(start + 1, end + 1):
                if arc[i] - arc[last] < 20 and i < end:
                    continue
                vec = (xy[i][0] - xy[last][0], xy[i][1] - xy[last][1])
                if prev is not None:
                    t = angle(prev, vec)
                    turn_total += t
                    reversals += t >= 100
                prev, last = vec, i
            if len(pts) <= 3 or suggested >= len(pts) - 1:
                kind = "already-optimal"
            elif reversals >= 2 or turn_total >= 300 or (reversals >= 1 and sinuosity >= 1.3):
                kind = "switchback"
            elif suggested <= max(2, len(pts) * 0.15) and sinuosity < 1.05:
                kind = "straight"
            elif sinuosity >= 1.05 or suggested > len(pts) * 0.35:
                kind = "curve"
            else:
                kind = "mixed"
            chunks.append({
                "id": f"chunk-{len(chunks) + 1}",
                "segment_index": s_idx, "start": start, "end": end,
                "point_count": len(pts), "length_m": round(length_m),
                "suggested": suggested,
                "removable": max(0, len(pts) - suggested),
                "kind": kind,
                "similarity_key": f"{kind}:{round(suggested / len(pts) * 4) / 4}",
                "boundary_reasons": sorted(bounds.get(start, [])),
                "end_reasons": sorted(bounds.get(end, [])),
                "waypoint_names": wp_names.get(start, []) + wp_names.get(end, []),
            })
    return chunks


def plan_full_trail_optimize(segments, waypoints=None):
    """Whole-trail Optimize ranges. Coordinate segments get natural
    chunk boundaries; non-coordinate placeholders keep the legacy
    one-range-per-segment shape."""
    try:
        chunks = plan_optimize_trail_chunks(segments, waypoints)
    except Exception:
        chunks = []
    if chunks:
        return chunks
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
