from __future__ import annotations

from typing import Any


def tolerance_for_zoom(zoom: float | None) -> float:
    """Douglas-Peucker tolerance in degrees for a map zoom level.

    At overview zooms a pixel spans a large ground distance, so coarse
    simplification is invisible; at street zoom we return full geometry.
    """
    if zoom is None:
        return 0.0
    # ~1.5 px at 256px tiles: deg/px = 360 / (256 * 2**zoom)
    if zoom >= 14:
        return 0.0
    return 1.5 * 360.0 / (256.0 * (2.0 ** max(0.0, float(zoom))))


def _perp_dist_sq(p, a, b) -> float:
    ax, ay = a[0], a[1]
    bx, by = b[0], b[1]
    px, py = p[0], p[1]
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return (px - ax) ** 2 + (py - ay) ** 2
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    cx, cy = ax + t * dx, ay + t * dy
    return (px - cx) ** 2 + (py - cy) ** 2


def simplify_line(coords: list, tolerance: float) -> list:
    """Radial-distance prefilter + iterative Douglas-Peucker.

    Endpoints always preserved. The radial pass (drop points within
    tolerance of the last kept point) cuts dense GPS tracks down before
    DP's quadratic scan — without it, decimating hundreds of Explore
    trails cost more CPU than shipping full geometry. Combined error
    stays within ~2x tolerance (~3px), invisible at map zooms.
    """
    if tolerance <= 0 or len(coords) <= 2:
        return coords
    tol_sq = tolerance * tolerance
    # Radial prefilter.
    filtered = [coords[0]]
    lx, ly = coords[0][0], coords[0][1]
    for c in coords[1:-1]:
        dx, dy = c[0] - lx, c[1] - ly
        if dx * dx + dy * dy > tol_sq:
            filtered.append(c)
            lx, ly = c[0], c[1]
    filtered.append(coords[-1])
    coords = filtered
    xs = [c[0] for c in coords]
    ys = [c[1] for c in coords]
    if len(coords) <= 2:
        return coords
    keep = [False] * len(coords)
    keep[0] = keep[-1] = True
    stack = [(0, len(coords) - 1)]
    while stack:
        lo, hi = stack.pop()
        if hi <= lo + 1:
            continue
        ax, ay = xs[lo], ys[lo]
        bx, by = xs[hi], ys[hi]
        dx, dy = bx - ax, by - ay
        seg_len_sq = dx * dx + dy * dy
        best_i, best_d = -1, tol_sq
        for i in range(lo + 1, hi):
            px, py = xs[i], ys[i]
            if seg_len_sq == 0:
                d = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / seg_len_sq
                t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                cx, cy = ax + t * dx, ay + t * dy
                d = (px - cx) ** 2 + (py - cy) ** 2
            if d > best_d:
                best_d, best_i = d, i
        if best_i >= 0:
            keep[best_i] = True
            stack.append((lo, best_i))
            stack.append((best_i, hi))
    out = [c for c, k in zip(coords, keep) if k]
    return out if len(out) >= 2 else [coords[0], coords[-1]]


def simplify_geojson(geometry: Any, tolerance: float) -> Any:
    if tolerance <= 0 or not isinstance(geometry, dict):
        return geometry
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if gtype == "LineString" and isinstance(coords, list):
        return {**geometry, "coordinates": simplify_line(coords, tolerance)}
    if gtype == "MultiLineString" and isinstance(coords, list):
        return {
            **geometry,
            "coordinates": [simplify_line(seg, tolerance) for seg in coords if isinstance(seg, list)],
        }
    return geometry


def count_points(geometry: Any) -> int:
    if not isinstance(geometry, dict):
        return 0
    coords = geometry.get("coordinates")
    if geometry.get("type") == "LineString" and isinstance(coords, list):
        return len(coords)
    if geometry.get("type") == "MultiLineString" and isinstance(coords, list):
        return sum(len(s) for s in coords if isinstance(s, list))
    return 0
