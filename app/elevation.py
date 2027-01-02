from __future__ import annotations

import math

import gpxpy

from app.http_client import get_sync_client
from app.security import reject_xml_entities

_ELEVATION_API = "https://api.open-meteo.com/v1/elevation"
# Same Terrarium DEM tiles that render the 3D terrain: if the
# mountains draw in 3D, their heights are available as a fallback
# when the elevation API is down/rate-limited.
_TERRARIUM_TILE = (
    "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
)
_TERRARIUM_ZOOM = 13


def _terrarium_elevations(coords: list[tuple[float, float]]) -> list[float] | None:
    """Sample Terrarium DEM tiles at (lat, lon) points.

    Encoding: elevation_m = R*256 + G + B/256 - 32768. Returns None
    if any needed tile cannot be fetched/decoded (caller keeps the
    original GPX rather than inventing partial heights).
    """
    from app.tile_placeholder import _decode_png

    z = _TERRARIUM_ZOOM
    n = 2 ** z
    tiles: dict[tuple[int, int], tuple[int, int, bytes] | None] = {}
    out: list[float] = []
    try:
        client = get_sync_client()
        for lat, lon in coords:
            lat_c = max(-85.0511, min(85.0511, lat))
            x_f = (lon + 180.0) / 360.0 * n
            y_f = (
                1.0
                - math.log(math.tan(math.radians(lat_c))
                           + 1.0 / math.cos(math.radians(lat_c))) / math.pi
            ) / 2.0 * n
            tx, ty = int(x_f), int(y_f)
            if (tx, ty) not in tiles:
                resp = client.get(
                    _TERRARIUM_TILE.format(z=z, x=tx, y=ty), timeout=12.0)
                tiles[(tx, ty)] = (
                    _decode_png(resp.content)
                    if resp.status_code == 200 else None
                )
            decoded = tiles[(tx, ty)]
            if not decoded:
                return None
            width, height, rgba = decoded
            px = min(width - 1, max(0, int((x_f - tx) * width)))
            py = min(height - 1, max(0, int((y_f - ty) * height)))
            i = (py * width + px) * 4
            r, g, b = rgba[i], rgba[i + 1], rgba[i + 2]
            out.append(r * 256.0 + g + b / 256.0 - 32768.0)
    except Exception:
        return None
    return out


def _finite_float(val: object) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def enrich_gpx_elevation(data: bytes) -> tuple[bytes, bool]:
    """Back-compat wrapper: (gpx_bytes, was_enriched). See detailed variant."""
    out, enriched, _holes, _total = enrich_gpx_elevation_detailed(data)
    return out, enriched


def enrich_gpx_elevation_detailed(data: bytes) -> tuple[bytes, bool, int, int]:
    """
    If a GPX file lacks elevation (<ele>) data, enrich it using Open-Meteo's free
    Copernicus DEM elevation API so Garmin Fenix gets real elevation gain & ClimbPro.
    Returns (gpx_bytes, was_enriched, holes_remaining, total_points) — holes
    are points still without elevation after enrichment (dropped tiny
    segments / segment ends past the sample cap), so callers can report
    partial success honestly instead of a blanket "enriched".
    """
    reject_xml_entities(data)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")

    gpx = gpxpy.parse(text)

    segments: list[list] = []
    for track in gpx.tracks:
        for seg in track.segments:
            if seg.points:
                segments.append(list(seg.points))
    if not segments:
        for route in gpx.routes:
            if route.points:
                segments.append(list(route.points))

    total_points = sum(len(s) for s in segments)
    if total_points < 2:
        return data, False, total_points, total_points

    has_ele = sum(1 for seg in segments for p in seg if p.elevation is not None)
    if has_ele >= total_points * 0.5:
        return data, False, total_points - has_ele, total_points

    # Sample up to 90 points total across all segments (Open-Meteo allows up to 100 per call),
    # keeping track of (seg_idx, pt_idx) so interpolation never bridges disconnected segments.
    max_samples = 90
    seg_sample_indices: list[list[int]] = []
    if total_points <= max_samples:
        for seg in segments:
            seg_sample_indices.append(list(range(len(seg))))
    else:
        remaining_budget = max_samples
        for idx, seg in enumerate(segments):
            m = len(seg)
            if m <= 2:
                idxs = list(range(m))
            else:
                segs_left = len(segments) - idx
                share = max(2, round(max_samples * (m / total_points)))
                share = min(share, m, max(2, remaining_budget - (segs_left - 1) * 2))
                step = (m - 1) / (share - 1)
                idxs = sorted(set([round(i * step) for i in range(share - 1)] + [m - 1]))
            seg_sample_indices.append(idxs)
            remaining_budget = max(0, remaining_budget - len(idxs))

    flat_refs: list[tuple[int, int]] = [
        (seg_idx, pt_idx)
        for seg_idx, idxs in enumerate(seg_sample_indices)
        for pt_idx in idxs
    ]
    if len(flat_refs) > 100:
        # Safety cap if many tiny segments exceeded Open-Meteo's 100-point limit
        step = (len(flat_refs) - 1) / 99.0
        keep = sorted(set([round(i * step) for i in range(99)] + [len(flat_refs) - 1]))
        flat_refs = [flat_refs[i] for i in keep]

    lats = ",".join(f"{segments[si][pi].latitude:.5f}" for si, pi in flat_refs)
    lons = ",".join(f"{segments[si][pi].longitude:.5f}" for si, pi in flat_refs)

    elevations = None
    try:
        client = get_sync_client()
        resp = client.get(
            _ELEVATION_API,
            params={"latitude": lats, "longitude": lons},
            timeout=12.0,
        )
        if resp.status_code == 200:
            got = resp.json().get("elevation")
            if isinstance(got, list) and len(got) == len(flat_refs):
                elevations = got
    except Exception:
        elevations = None
    if elevations is None:
        # DEM fallback: sample the Terrarium tiles behind the 3D view.
        elevations = _terrarium_elevations(
            [(segments[si][pi].latitude, segments[si][pi].longitude)
             for si, pi in flat_refs]
        )
    if elevations is None:
        return data, False, total_points - has_ele, total_points

    # Validate all returned values before mutating any point
    per_seg_samples: dict[int, list[tuple[int, float]]] = {}
    for (seg_idx, pt_idx), raw_ele in zip(flat_refs, elevations):
        val = _finite_float(raw_ele)
        if val is not None:
            per_seg_samples.setdefault(seg_idx, []).append((pt_idx, val))

    if not per_seg_samples:
        return data, False, total_points - has_ele, total_points

    # Assign sampled elevations and linearly interpolate strictly within each segment
    for seg_idx, samples in per_seg_samples.items():
        seg = segments[seg_idx]
        for pt_idx, val in samples:
            seg[pt_idx].elevation = round(val, 1)
        for s in range(len(samples) - 1):
            i0, e0 = samples[s]
            i1, e1 = samples[s + 1]
            if i1 <= i0 + 1:
                continue
            span = i1 - i0
            for k in range(i0 + 1, i1):
                frac = (k - i0) / span
                seg[k].elevation = round(e0 + frac * (e1 - e0), 1)

    holes = sum(1 for seg in segments for p in seg if p.elevation is None)
    return gpx.to_xml().encode("utf-8"), True, holes, total_points
