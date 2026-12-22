from __future__ import annotations

import asyncio
import math
import random

import gpxpy.gpx
import httpx

from app.sources.base import USER_AGENT, SearchResult, SourceAdapter, strip_stopwords


class RideWithGPSAdapter(SourceAdapter):
    source_id = "ridewithgps"
    label = "RideWithGPS — Public Routes"
    website = "https://ridewithgps.com"
    description = "Public gravel, cycling, bikepacking, and trail routes with elevation data."

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        q = query.strip()
        if not q:
            return []

        results = await self._search_once(q, max_results=max_results)
        if not results:
            simplified = strip_stopwords(q)
            if simplified and simplified.lower() != q.lower():
                results = await self._search_once(simplified, max_results=max_results)
        return results

    async def _search_once(self, q: str, max_results: int = 250) -> list[SearchResult]:

        results: list[SearchResult] = []
        seen_ids: set[str] = set()
        page_size = 50
        offset = 0
        max_pages = max(1, math.ceil(max_results / page_size))

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            for _ in range(max_pages):
                if len(results) >= max_results:
                    break
                resp = await client.get(
                    f"{self.website}/find/search.json",
                    params={
                        "search[keywords]": q,
                        "search[offset]": offset,
                        "search[limit]": page_size,
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                batch = payload.get("results") or []
                if not batch:
                    break

                new_count = 0
                for entry in batch:
                    route = entry.get("route")
                    if not isinstance(route, dict):
                        continue
                    rid = str(route.get("id", "")).strip()
                    if not rid or rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                    new_count += 1

                    name = (route.get("name") or f"RideWithGPS {rid}").strip()
                    locality = (route.get("locality") or "").strip()
                    admin = (route.get("administrative_area") or "").strip()
                    cc = (route.get("country_code") or "").strip()
                    loc_parts = [p for p in (locality, admin, cc) if p]
                    dist_m = route.get("distance")
                    elev_m = route.get("elevation_gain")
                    raw_desc = " ".join(str(route.get("description") or "").split())
                    if len(raw_desc) > 160:
                        raw_desc = raw_desc[:157] + "..."
                    surface = (route.get("unpaved_pct") and f"{route.get('unpaved_pct')}% unpaved") or ""
                    terrain = (route.get("terrain") or "").replace("_", " ").title()

                    results.append(
                        SearchResult(
                            source=self.source_id,
                            source_id=rid,
                            name=name,
                            region=", ".join(loc_parts),
                            country=cc,
                            state=admin,
                            distance_km=round(float(dist_m) / 1000.0, 2) if dist_m else None,
                            elevation_gain_m=round(float(elev_m), 0) if elev_m else None,
                            category=terrain or "Route",
                            surface=surface,
                            description=raw_desc,
                            lat=route.get("first_lat"),
                            lon=route.get("first_lng"),
                            url=f"{self.website}/routes/{rid}",
                        )
                    )
                    if len(results) >= max_results:
                        break

                if len(batch) < page_size or new_count == 0:
                    break

                offset += page_size
                await asyncio.sleep(random.uniform(0.4, 0.85))

        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "Route") -> tuple[bytes, str]:
        url = f"{self.website}/routes/{item_id}.json"
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=30.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()

        name = (data.get("name") or fallback_name or f"RideWithGPS {item_id}").strip()
        track_points = data.get("track_points") or []
        if not track_points:
            raise ValueError(f"RideWithGPS route {item_id} has no public track points.")

        gpx = gpxpy.gpx.GPX()
        gpx.creator = "OpenTrails (RideWithGPS)"
        gpx.name = name
        raw_dt = data.get("updated_at") or data.get("created_at")
        if isinstance(raw_dt, str) and len(raw_dt) >= 10:
            try:
                from datetime import datetime
                gpx.time = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
            except Exception:
                pass

        track = gpxpy.gpx.GPXTrack(name=name)
        gpx.tracks.append(track)
        seg = gpxpy.gpx.GPXTrackSegment()
        track.segments.append(seg)

        for pt in track_points:
            lat = pt.get("y")
            lon = pt.get("x")
            if lat is None or lon is None:
                continue
            ele = pt.get("e")
            seg.points.append(
                gpxpy.gpx.GPXTrackPoint(
                    latitude=float(lat),
                    longitude=float(lon),
                    elevation=float(ele) if ele is not None else None,
                )
            )

        if not seg.points:
            raise ValueError(f"RideWithGPS route {item_id} contained no valid coordinates.")

        xml_bytes = gpx.to_xml().encode("utf-8")
        return xml_bytes, f"{name}.gpx"
