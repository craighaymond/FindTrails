from __future__ import annotations

import asyncio
import math
import random
from typing import Any

import gpxpy.gpx
import httpx

from app.sources.base import USER_AGENT, SearchResult, SourceAdapter, meaningful_terms, strip_stopwords

_ORIGIN_SHIFT = 20037508.342789244


def _mercator_to_wgs84(x: float, y: float) -> tuple[float, float]:
    lon = (x / _ORIGIN_SHIFT) * 180.0
    lat = (math.atan(math.exp((y / _ORIGIN_SHIFT) * math.pi)) * 360.0 / math.pi) - 90.0
    return lat, lon


def _extract_linestrings(node: Any, segments: list[list[tuple[float, float]]]) -> None:
    if isinstance(node, dict):
        geom = node.get("geometry")
        if isinstance(geom, dict):
            gtype = geom.get("type")
            coords = geom.get("coordinates")
            if gtype == "LineString" and isinstance(coords, list) and coords:
                pts = [_mercator_to_wgs84(float(c[0]), float(c[1])) for c in coords if len(c) >= 2]
                if pts:
                    segments.append(pts)
            elif gtype == "MultiLineString" and isinstance(coords, list):
                for line in coords:
                    pts = [_mercator_to_wgs84(float(c[0]), float(c[1])) for c in line if len(c) >= 2]
                    if pts:
                        segments.append(pts)
        for key in ("main", "ways", "subroutes", "route", "appendices"):
            if key in node:
                _extract_linestrings(node[key], segments)
    elif isinstance(node, list):
        for item in node:
            _extract_linestrings(item, segments)


class WaymarkedAdapter(SourceAdapter):
    def __init__(self, theme: str, label: str) -> None:
        self.theme = theme
        self.source_id = f"waymarked_{theme}"
        self.label = label
        self.website = f"https://{theme}.waymarkedtrails.org"
        self.description = (
            f"OpenStreetMap {theme} routes worldwide via Waymarked Trails (open data, no login)."
        )

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        q = strip_stopwords(query)
        if not q:
            return []

        terms = [t.lower() for t in meaningful_terms(query) if len(t) >= 3]

        results: list[SearchResult] = []
        seen_ids: set[str] = set()
        page = 1
        page_size = 50
        max_pages = max(1, math.ceil(max_results / page_size))

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            while page <= max_pages and len(results) < max_results:
                resp = await client.get(
                    f"{self.website}/api/v1/list/search",
                    params={"query": q, "limit": page_size, "page": page},
                )
                resp.raise_for_status()
                payload = resp.json()
                batch = payload.get("results") or []
                if not batch:
                    break

                new_in_page = 0
                for item in batch:
                    if item.get("type") != "relation":
                        continue
                    rid = str(item.get("id", "")).strip()
                    if not rid or rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                    new_in_page += 1

                    name = (item.get("name") or item.get("ref") or f"OSM Route {rid}").strip()
                    itinerary = (item.get("itinerary") or "").strip()

                    # Drop noisy Waymarked prefix hits that don't actually match any meaningful keyword
                    if terms:
                        hay = f"{name} {itinerary}".lower()
                        if not any(t in hay for t in terms):
                            continue

                    ref = (item.get("ref") or "").strip()
                    group = (item.get("group") or "").strip()
                    category_parts = [p for p in (group, f"Ref {ref}" if ref else "") if p]

                    results.append(
                        SearchResult(
                            source=self.source_id,
                            source_id=rid,
                            name=name,
                            region=itinerary,
                            distance_km=None,
                            elevation_gain_m=None,
                            category=" • ".join(category_parts) or self.theme.upper(),
                            url=f"{self.website}/#route?id={rid}",
                        )
                    )
                    if len(results) >= max_results:
                        break

                if len(batch) < page_size or new_in_page == 0:
                    break

                page += 1
                # Polite pause between pagination pages
                await asyncio.sleep(random.uniform(0.35, 0.75))

        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "Trail") -> tuple[bytes, str]:
        url = f"{self.website}/api/v1/details/relation/{item_id}"
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=30.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()

        name = (data.get("name") or fallback_name or f"OSM Route {item_id}").strip()
        segments: list[list[tuple[float, float]]] = []
        _extract_linestrings(data.get("route") or {}, segments)

        # Some super-relations only list subroutes; fetch subroute geometries if main had none
        if not segments:
            subroutes = data.get("subroutes") or []
            if subroutes:
                async with httpx.AsyncClient(
                    headers={"User-Agent": USER_AGENT},
                    timeout=30.0,
                    follow_redirects=True,
                ) as client:
                    for sub in subroutes[:15]:
                        sub_id = sub.get("id")
                        if not sub_id:
                            continue
                        await asyncio.sleep(random.uniform(0.4, 0.9))
                        sresp = await client.get(
                            f"{self.website}/api/v1/details/relation/{sub_id}"
                        )
                        if sresp.status_code == 200:
                            _extract_linestrings(sresp.json().get("route") or {}, segments)

        if not segments:
            raise ValueError(f"No route geometry available for Waymarked relation {item_id}.")

        gpx = gpxpy.gpx.GPX()
        gpx.creator = "GPS Trail Manager (Waymarked Trails / OpenStreetMap)"
        gpx.name = name

        track = gpxpy.gpx.GPXTrack(name=name)
        gpx.tracks.append(track)

        for seg_pts in segments:
            gpx_seg = gpxpy.gpx.GPXTrackSegment()
            for lat, lon in seg_pts:
                gpx_seg.points.append(gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon))
            if gpx_seg.points:
                track.segments.append(gpx_seg)

        xml_bytes = gpx.to_xml().encode("utf-8")
        return xml_bytes, f"{name}.gpx"
