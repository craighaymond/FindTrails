from __future__ import annotations

import gpxpy
import httpx

from app.sources.base import USER_AGENT

_ELEVATION_API = "https://api.open-meteo.com/v1/elevation"


def enrich_gpx_elevation(data: bytes) -> tuple[bytes, bool]:
    """
    If a GPX file lacks elevation (<ele>) data, enrich it using Open-Meteo's free
    Copernicus DEM elevation API so Garmin Fenix gets real elevation gain & ClimbPro.
    Returns (gpx_bytes, was_enriched).
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")

    gpx = gpxpy.parse(text)

    points = []
    for track in gpx.tracks:
        for seg in track.segments:
            points.extend(seg.points)
    if not points:
        for route in gpx.routes:
            points.extend(route.points)

    if len(points) < 2:
        return data, False

    has_ele = sum(1 for p in points if p.elevation is not None)
    if has_ele >= len(points) * 0.5:
        return data, False

    # Sample up to 90 evenly spaced points (Open-Meteo allows up to 100 per call)
    n = len(points)
    max_samples = 90
    if n <= max_samples:
        sample_indices = list(range(n))
    else:
        step = (n - 1) / (max_samples - 1)
        sample_indices = [round(i * step) for i in range(max_samples - 1)]
        sample_indices.append(n - 1)
        # Ensure strictly increasing unique indices
        sample_indices = sorted(set(sample_indices))

    lats = ",".join(f"{points[i].latitude:.5f}" for i in sample_indices)
    lons = ",".join(f"{points[i].longitude:.5f}" for i in sample_indices)

    try:
        resp = httpx.get(
            _ELEVATION_API,
            params={"latitude": lats, "longitude": lons},
            headers={"User-Agent": USER_AGENT},
            timeout=12.0,
        )
        if resp.status_code != 200:
            return data, False
        elevations = resp.json().get("elevation")
        if not elevations or len(elevations) != len(sample_indices):
            return data, False
    except Exception:
        return data, False

    # Assign sampled elevations and linearly interpolate intermediate points
    for s_idx, pt_idx in enumerate(sample_indices):
        points[pt_idx].elevation = round(float(elevations[s_idx]), 1)

    for s in range(len(sample_indices) - 1):
        i0 = sample_indices[s]
        i1 = sample_indices[s + 1]
        if i1 <= i0 + 1:
            continue
        e0 = float(elevations[s])
        e1 = float(elevations[s + 1])
        span = i1 - i0
        for k in range(i0 + 1, i1):
            frac = (k - i0) / span
            points[k].elevation = round(e0 + frac * (e1 - e0), 1)

    return gpx.to_xml().encode("utf-8"), True
