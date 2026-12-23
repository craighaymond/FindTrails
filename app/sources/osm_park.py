from __future__ import annotations

from typing import Any

import gpxpy.gpx
import httpx

from app.geocoder import reverse_geocode_offline
from app.gpx_utils import chain_segments, haversine_m
from app.http_client import fetch_overpass_trail_elements
from app.sources.base import USER_AGENT, SearchResult, SourceAdapter

_TRAIL_HIGHWAYS = {"path", "footway", "track", "bridleway"}

_SAC_LABELS = {
    "hiking": "Easy (Hiking)",
    "mountain_hiking": "Moderate (Mountain)",
    "demanding_mountain_hiking": "Hard (Demanding)",
    "alpine_hiking": "Hard (Alpine)",
    "demanding_alpine_hiking": "Very Hard (Alpine)",
    "difficult_alpine_hiking": "Expert (Alpine)",
}

_PARK_CLASSES = {"leisure", "boundary", "natural", "tourism"}
_PARK_TYPES = {
    "park",
    "nature_reserve",
    "national_park",
    "protected_area",
    "state_park",
    "forest",
    "peak",
    "wilderness",
    "camp_site",
    "attraction",
}


def _clamp_bbox(
    south: float, north: float, west: float, east: float, max_span_deg: float = 0.14
) -> tuple[float, float, float, float]:
    """Keep bbox within OSM Map API's 0.25 sq deg limit while padding small points."""
    if (north - south) < 0.025:
        mid_lat = (south + north) / 2.0
        south, north = mid_lat - 0.03, mid_lat + 0.03
    if (east - west) < 0.025:
        mid_lon = (west + east) / 2.0
        west, east = mid_lon - 0.03, mid_lon + 0.03

    if (north - south) > max_span_deg:
        mid_lat = (south + north) / 2.0
        south, north = mid_lat - max_span_deg / 2.0, mid_lat + max_span_deg / 2.0
    if (east - west) > max_span_deg:
        mid_lon = (west + east) / 2.0
        west, east = mid_lon - max_span_deg / 2.0, mid_lon + max_span_deg / 2.0

    return (round(south, 5), round(north, 5), round(west, 5), round(east, 5))


def _way_length_km(points: list[tuple[float, float]]) -> float:
    total_m = 0.0
    for i in range(1, len(points)):
        total_m += haversine_m(points[i - 1][0], points[i - 1][1], points[i][0], points[i][1])
    return total_m / 1000.0


def _score_place(place: dict[str, Any]) -> int:
    score = 0
    cls = (place.get("class") or place.get("category") or "").lower()
    typ = (place.get("type") or "").lower()
    name = (place.get("display_name") or "").lower()
    if cls in _PARK_CLASSES:
        score += 40
    if typ in _PARK_TYPES:
        score += 50
    for kw in ("state park", "national park", "wilderness", "forest", "trail", "park", "preserve"):
        if kw in name:
            score += 25
    if typ in ("residential", "house", "service", "unclassified"):
        score -= 40
    return score


class OSMParkTrailsAdapter(SourceAdapter):
    source_id = "osm_park"
    label = "OpenStreetMap — Park & Area Trails"
    website = "https://www.openstreetmap.org"
    description = (
        "Search any park, wilderness, or area name (e.g. 'Lost Dutchman' or 'Lost Dutchman State Park') "
        "to pre-fetch every named hiking trail inside its boundary via OpenStreetMap."
    )

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def _geocode_area(self, client: httpx.AsyncClient, query: str) -> dict[str, Any]:
        candidates: list[dict[str, Any]] = []

        resp = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "jsonv2", "limit": 10},
        )
        resp.raise_for_status()
        candidates.extend(resp.json() or [])

        # If the top candidates don't include a park/natural area, also check "<query> park"
        best_initial = max((_score_place(p) for p in candidates), default=-999)
        if best_initial < 30 and "park" not in query.lower():
            resp2 = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": f"{query} park", "format": "jsonv2", "limit": 6},
            )
            if resp2.status_code == 200:
                candidates.extend(resp2.json() or [])

        candidates = [c for c in candidates if c.get("boundingbox")]
        if not candidates:
            raise ValueError(f"Could not find a park or area matching '{query}' on OpenStreetMap.")

        candidates.sort(key=_score_place, reverse=True)
        return candidates[0]

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        q = query.strip()
        if not q:
            return []

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=30.0,
            follow_redirects=True,
        ) as client:
            place = await self._geocode_area(client, q)
            bb = place["boundingbox"]
            south, north, west, east = _clamp_bbox(
                float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
            )
            area_label = place.get("display_name", q)
            short_area = ", ".join(p.strip() for p in area_label.split(",")[:3])

            try:
                elements = await fetch_overpass_trail_elements(south, north, west, east)
            except Exception:
                resp = await client.get(
                    "https://api.openstreetmap.org/api/0.6/map.json",
                    params={"bbox": f"{west},{south},{east},{north}"},
                )
                resp.raise_for_status()
                elements = resp.json().get("elements") or []

        nodes: dict[int, tuple[float, float]] = {}
        for el in elements:
            if el.get("type") == "node" and "lat" in el and "lon" in el:
                nodes[int(el["id"])] = (float(el["lat"]), float(el["lon"]))

        # Reverse geocode park center once (offline, instant)
        park_country, park_state = reverse_geocode_offline((south + north) / 2.0, (west + east) / 2.0)

        grouped: dict[str, dict[str, Any]] = {}
        for el in elements:
            if el.get("type") != "way":
                continue
            tags = el.get("tags") or {}
            hw = tags.get("highway")
            if hw not in _TRAIL_HIGHWAYS:
                continue
            # Skip closed/private service roads
            if tags.get("access") in ("no", "private"):
                continue
            raw_name = (tags.get("name") or "").strip()
            if not raw_name:
                continue

            pts = [nodes[nid] for nid in (el.get("nodes") or []) if nid in nodes]
            if len(pts) < 2:
                continue

            key = raw_name.lower()
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "name": raw_name,
                    "segments": [],
                    "way_ids": [],
                    "distance_km": 0.0,
                    "highway": hw,
                    "surface": "",
                    "sac_scale": "",
                    "ref": "",
                    "informal": False,
                    "foot": "",
                    "bicycle": "",
                    "horse": "",
                    "dog": "",
                    "description": "",
                    "area": short_area,
                }
                grouped[key] = entry

            entry["segments"].append(pts)
            entry["way_ids"].append(str(el.get("id", "")))
            entry["distance_km"] += _way_length_km(pts)

            if not entry["surface"] and tags.get("surface"):
                entry["surface"] = tags["surface"]
            if not entry["sac_scale"] and tags.get("sac_scale"):
                entry["sac_scale"] = tags["sac_scale"]
            if not entry["ref"] and tags.get("ref"):
                entry["ref"] = tags["ref"]
            if tags.get("informal") == "yes":
                entry["informal"] = True
            for k in ("foot", "bicycle", "horse", "dog", "description"):
                if not entry[k] and tags.get(k):
                    entry[k] = tags[k]

        results: list[SearchResult] = []
        for entry in sorted(grouped.values(), key=lambda x: x["name"].lower()):
            if entry["distance_km"] < 0.08:
                continue
            first_way = entry["way_ids"][0]
            sid = f"osm_{first_way}"
            self._cache[sid] = entry

            first_pt = entry["segments"][0][0]
            last_pt = entry["segments"][-1][-1]
            is_loop = (
                "loop" in entry["name"].lower()
                or (
                    entry["distance_km"] > 0.3
                    and haversine_m(first_pt[0], first_pt[1], last_pt[0], last_pt[1]) <= 180.0
                )
            )
            route_type = "Loop" if is_loop else "Trail"

            activities: list[str] = []
            if entry["foot"] != "no":
                activities.append("Hiking")
            if entry["bicycle"] in ("yes", "designated"):
                activities.append("Bike")
            if entry["horse"] in ("yes", "designated"):
                activities.append("Horse")
            if entry["dog"] in ("yes", "leashed"):
                activities.append("Dogs OK")
            if entry["informal"]:
                activities.append("Informal")

            difficulty = _SAC_LABELS.get(entry["sac_scale"], "")
            surface = entry["surface"].replace("_", " ").title() if entry["surface"] else ""

            desc_parts = []
            if entry["description"]:
                desc_parts.append(entry["description"])
            if entry["ref"]:
                desc_parts.append(f"Trail #{entry['ref']}")
            desc_parts.append(f"{len(entry['segments'])} segment{'s' if len(entry['segments']) != 1 else ''}")
            desc_parts.append(f"Start: {first_pt[0]:.4f}, {first_pt[1]:.4f}")

            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=entry["name"],
                    region=entry["area"],
                    country=park_country,
                    state=park_state,
                    distance_km=round(entry["distance_km"], 2),
                    elevation_gain_m=None,
                    category=entry["highway"].title(),
                    difficulty=difficulty,
                    route_type=route_type,
                    surface=surface,
                    activities=activities,
                    description=" • ".join(desc_parts),
                    lat=round(first_pt[0], 5),
                    lon=round(first_pt[1], 5),
                    url=f"https://www.openstreetmap.org/way/{first_way}",
                )
            )
            if len(results) >= max_results:
                break

        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "Trail") -> tuple[bytes, str]:
        entry = self._cache.get(item_id)

        if entry is None:
            way_id = item_id.replace("osm_", "").strip()
            async with httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT},
                timeout=25.0,
                follow_redirects=True,
            ) as client:
                resp = await client.get(
                    f"https://api.openstreetmap.org/api/0.6/way/{way_id}/full.json"
                )
                resp.raise_for_status()
                elements = resp.json().get("elements") or []
            nodes = {
                int(el["id"]): (float(el["lat"]), float(el["lon"]))
                for el in elements
                if el.get("type") == "node" and "lat" in el and "lon" in el
            }
            way = next((el for el in elements if el.get("type") == "way"), None)
            if not way:
                raise ValueError(f"OSM trail {item_id} not found.")
            pts = [nodes[nid] for nid in (way.get("nodes") or []) if nid in nodes]
            if not pts:
                raise ValueError(f"OSM trail {item_id} has no coordinates.")
            name = (way.get("tags", {}).get("name") or fallback_name).strip()
            segments = [pts]
        else:
            name = entry["name"] or fallback_name
            segments = entry["segments"]

        gpx = gpxpy.gpx.GPX()
        gpx.creator = "FindTrails (OpenStreetMap Park Trails)"
        gpx.name = name

        track = gpxpy.gpx.GPXTrack(name=name)
        gpx.tracks.append(track)
        for seg_pts in chain_segments(segments):
            gpx_seg = gpxpy.gpx.GPXTrackSegment()
            for lat, lon in seg_pts:
                gpx_seg.points.append(gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon))
            if gpx_seg.points:
                track.segments.append(gpx_seg)

        return gpx.to_xml().encode("utf-8"), f"{name}.gpx"
