from __future__ import annotations

import re
from typing import Any

import gpxpy.gpx
import httpx

from app.geocoder import reverse_geocode_offline
from app.gpx_utils import haversine_m
from app.sources.base import USER_AGENT, SearchResult, SourceAdapter, meaningful_terms

_NZ_DOC_QUERY_URL = (
    "https://services1.arcgis.com/3JjYDyG3oajxU6HO/arcgis/rest/services/"
    "DOC_Tracks_EAM/FeatureServer/0/query"
)

_BC_WFS_URL = (
    "https://openmaps.gov.bc.ca/geo/pub/"
    "WHSE_FOREST_TENURE.FTEN_RECREATION_LINES_SVW/ows"
)

_SWISSTOPO_IDENTIFY_URL = "https://api3.geo.admin.ch/rest/services/api/MapServer/identify"
_SWISSTOPO_FIND_URL = "https://api3.geo.admin.ch/rest/services/api/MapServer/find"

_PARKS_CANADA_QUERY_URL = (
    "https://services2.arcgis.com/wCOMu5IS7YdSyPNx/arcgis/rest/services/"
    "Trails_Sentiers_APCA_Temporary_Temporaire_APCA_OpenOuvert/FeatureServer/0/query"
)
_QLD_PARKS_QUERY_URL = (
    "https://spatial-gis.information.qld.gov.au/arcgis/rest/services/"
    "Environment/ParksTerrestrialProtectedAreas/MapServer/5/query"
)
_UK_NATIONAL_TRAILS_QUERY_URL = (
    "https://services.arcgis.com/JJzESW51TqeY9uat/arcgis/rest/services/"
    "National_Trails_England/FeatureServer/0/query"
)
_NORWAY_WFS_URL = "https://wfs.geonorge.no/skwms1/wfs.turogfriluftsruter"


def _paths_to_gpx(paths: list[list[list[float]]], name: str, creator: str) -> bytes:
    gpx = gpxpy.gpx.GPX()
    gpx.creator = creator
    gpx.name = name
    track = gpxpy.gpx.GPXTrack(name=name)
    gpx.tracks.append(track)
    for path in paths:
        seg = gpxpy.gpx.GPXTrackSegment()
        for pt in path:
            if len(pt) >= 2:
                seg.points.append(gpxpy.gpx.GPXTrackPoint(latitude=float(pt[1]), longitude=float(pt[0])))
        if len(seg.points) >= 2:
            track.segments.append(seg)
    return gpx.to_xml().encode("utf-8")


def _paths_distance_km(paths: list[list[list[float]]]) -> float:
    total_m = 0.0
    for path in paths:
        for i in range(1, len(path)):
            p0, p1 = path[i - 1], path[i]
            if len(p0) >= 2 and len(p1) >= 2:
                total_m += haversine_m(float(p0[1]), float(p0[0]), float(p1[1]), float(p1[0]))
    return total_m / 1000.0


class NZDOCTrailsAdapter(SourceAdapter):
    source_id = "nz_doc"
    label = "NZ DOC Tracks (New Zealand)"
    description = "Official New Zealand Department of Conservation tramping & walking tracks (CC BY 4.0)."
    website = "https://www.doc.govt.nz"

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        terms = [t.replace("'", "''") for t in meaningful_terms(query) if len(t) >= 3]
        # Strip generic country name if other more specific words exist
        filtered = [t for t in terms if t.lower() not in ("new", "zealand", "doc")]
        use_terms = filtered or terms
        if not use_terms:
            return []

        clauses = [f"UPPER(TechObjectName) LIKE UPPER('%{t}%')" for t in use_terms[:3]]
        where = " AND ".join(clauses)

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _NZ_DOC_QUERY_URL,
                params={
                    "where": where,
                    "outFields": "OBJECTID,TechObjectName,SubObjectType,CharValue2,CharValue3,CharValue5,CharValue6",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "resultRecordCount": str(min(max_results * 2, 400)),
                    "f": "json",
                },
            )
            resp.raise_for_status()
            data = resp.json()

        grouped: dict[str, dict[str, Any]] = {}
        for feat in data.get("features") or []:
            attrs = feat.get("attributes") or {}
            geom = feat.get("geometry") or {}
            paths = geom.get("paths") or []
            name = str(attrs.get("TechObjectName") or "").strip()
            if not name or not paths:
                continue
            key = name.lower()
            entry = grouped.get(key)
            if entry is None:
                acts = ["Hiking"]
                perm = str(attrs.get("CharValue5") or "").lower()
                if "bike" in perm or "mtb" in perm or "cycl" in perm:
                    acts.append("Bike")
                if "horse" in perm:
                    acts.append("Horse")
                dogs = str(attrs.get("CharValue6") or "").lower()
                if "yes" in dogs or "leash" in dogs or "permit" in dogs:
                    acts.append("Dogs OK")
                entry = {
                    "name": name,
                    "oid": str(attrs.get("OBJECTID") or ""),
                    "paths": [],
                    "category": str(attrs.get("CharValue3") or attrs.get("SubObjectType") or "DOC Track").strip(),
                    "status": str(attrs.get("CharValue2") or "").strip(),
                    "activities": acts,
                }
                grouped[key] = entry
            entry["paths"].extend(paths)

        results: list[SearchResult] = []
        for entry in grouped.values():
            paths = entry["paths"]
            first_pt = paths[0][0]
            lat, lon = float(first_pt[1]), float(first_pt[0])
            country, state = reverse_geocode_offline(lat, lon)
            sid = f"nzdoc_{entry['oid']}"
            self._cache[sid] = {"name": entry["name"], "paths": paths}
            dist_km = _paths_distance_km(paths)
            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=entry["name"],
                    region=entry["category"],
                    country=country or "New Zealand",
                    state=state or "",
                    distance_km=round(dist_km, 2) if dist_km > 0 else None,
                    category=entry["category"],
                    route_type="Trail",
                    activities=entry["activities"],
                    description=f"DOC Status: {entry['status']}" if entry["status"] else "NZ DOC Track",
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url=self.website,
                )
            )
            if len(results) >= max_results:
                break
        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "DOC Track") -> tuple[bytes, str]:
        cached = self._cache.get(item_id)
        if cached and cached.get("paths"):
            name = cached.get("name") or fallback_name
            return _paths_to_gpx(cached["paths"], name, "FindTrails (NZ DOC)"), f"{name}.gpx"

        oid = re.sub(r"^nzdoc_", "", str(item_id))
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _NZ_DOC_QUERY_URL,
                params={
                    "where": f"OBJECTID={int(oid)}" if oid.isdigit() else "1=0",
                    "outFields": "OBJECTID,TechObjectName",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "json",
                },
            )
            resp.raise_for_status()
            feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"NZ DOC track {item_id} not found.")
        attrs = feats[0].get("attributes") or {}
        paths = (feats[0].get("geometry") or {}).get("paths") or []
        name = str(attrs.get("TechObjectName") or fallback_name).strip()
        return _paths_to_gpx(paths, name, "FindTrails (NZ DOC)"), f"{name}.gpx"


class BCRecTrailsAdapter(SourceAdapter):
    source_id = "bc_trails"
    label = "BC Recreation Trails (Canada)"
    description = "Official British Columbia Recreation Sites & Trails open GIS dataset (Canada)."
    website = "https://www.sitesandtrailsbc.ca"

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        terms = [t.replace("'", "''") for t in meaningful_terms(query) if len(t) >= 3]
        filtered = [t for t in terms if t.lower() not in ("canada", "british", "columbia", "bc")]
        use_terms = filtered or terms
        if not use_terms:
            return []

        clauses = [
            f"(PROJECT_NAME ILIKE '%{t}%' OR SITE_LOCATION ILIKE '%{t}%' OR DISTRICT_NAME ILIKE '%{t}%')"
            for t in use_terms[:3]
        ]
        cql = " AND ".join(clauses)

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _BC_WFS_URL,
                params={
                    "service": "WFS",
                    "version": "1.1.0",
                    "request": "GetFeature",
                    "typeName": "pub:WHSE_FOREST_TENURE.FTEN_RECREATION_LINES_SVW",
                    "outputFormat": "json",
                    "srsName": "EPSG:4326",
                    "maxFeatures": str(min(max_results * 2, 300)),
                    "CQL_FILTER": cql,
                },
            )
            resp.raise_for_status()
            data = resp.json()

        grouped: dict[str, dict[str, Any]] = {}
        for feat in data.get("features") or []:
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            gtype = geom.get("type")
            coords = geom.get("coordinates") or []
            if gtype == "LineString" and len(coords) >= 2:
                paths = [coords]
            elif gtype == "MultiLineString" and coords:
                paths = [c for c in coords if len(c) >= 2]
            else:
                continue
            name = str(props.get("PROJECT_NAME") or props.get("MAP_LABEL") or "").strip()
            if not name or not paths:
                continue
            key = name.lower()
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "name": name,
                    "oid": str(props.get("OBJECTID") or props.get("RMF_SKEY") or ""),
                    "paths": [],
                    "location": str(props.get("SITE_LOCATION") or props.get("DISTRICT_NAME") or "British Columbia").strip(),
                }
                grouped[key] = entry
            entry["paths"].extend(paths)

        results: list[SearchResult] = []
        for entry in grouped.values():
            paths = entry["paths"]
            first_pt = paths[0][0]
            lat, lon = float(first_pt[1]), float(first_pt[0])
            sid = f"bc_{entry['oid']}"
            self._cache[sid] = {"name": entry["name"], "paths": paths}
            dist_km = _paths_distance_km(paths)
            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=entry["name"],
                    region=entry["location"],
                    country="Canada",
                    state="British Columbia",
                    distance_km=round(dist_km, 2) if dist_km > 0 else None,
                    category="BC Rec Trail",
                    route_type="Trail",
                    activities=["Hiking"],
                    description=f"Recreation Sites & Trails BC • {entry['location']}",
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url=self.website,
                )
            )
            if len(results) >= max_results:
                break
        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "BC Trail") -> tuple[bytes, str]:
        cached = self._cache.get(item_id)
        if cached and cached.get("paths"):
            name = cached.get("name") or fallback_name
            return _paths_to_gpx(cached["paths"], name, "FindTrails (BC Rec Trails)"), f"{name}.gpx"

        oid = re.sub(r"^bc_", "", str(item_id))
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _BC_WFS_URL,
                params={
                    "service": "WFS",
                    "version": "1.1.0",
                    "request": "GetFeature",
                    "typeName": "pub:WHSE_FOREST_TENURE.FTEN_RECREATION_LINES_SVW",
                    "outputFormat": "json",
                    "srsName": "EPSG:4326",
                    "maxFeatures": "5",
                    "CQL_FILTER": f"OBJECTID={int(oid)}" if oid.isdigit() else "1=0",
                },
            )
            resp.raise_for_status()
            feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"BC trail {item_id} not found.")
        props = feats[0].get("properties") or {}
        geom = feats[0].get("geometry") or {}
        coords = geom.get("coordinates") or []
        paths = [coords] if geom.get("type") == "LineString" else coords
        name = str(props.get("PROJECT_NAME") or fallback_name).strip()
        return _paths_to_gpx(paths, name, "FindTrails (BC Rec Trails)"), f"{name}.gpx"


class SwissMobilTrailsAdapter(SourceAdapter):
    source_id = "ch_swisstopo"
    label = "SwitzerlandMobility (swisstopo)"
    description = "Official Swiss federal hiking (Wanderland) and mountain bike (Mountainbikeland) routes."
    website = "https://schweizmobil.ch"

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        terms = [t for t in meaningful_terms(query) if len(t) >= 3]
        filtered = [t for t in terms if t.lower() not in ("switzerland", "swiss", "alps", "alpine")]
        search_text = " ".join((filtered or terms)[:2]).strip()
        if not search_text:
            return []

        layers = [
            ("ch.astra.wanderland", "Hiking", "Wanderland"),
            ("ch.astra.mountainbikeland", "Bike", "Mountainbikeland"),
        ]
        results: list[SearchResult] = []
        seen: set[str] = set()

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=15.0,
            follow_redirects=True,
        ) as client:
            for layer_id, activity, cat_label in layers:
                try:
                    resp = await client.get(
                        _SWISSTOPO_FIND_URL,
                        params={
                            "layer": layer_id,
                            "searchText": search_text,
                            "searchField": "chmobil_title",
                            "returnGeometry": "true",
                            "sr": "4326",
                            "geometryFormat": "geojson",
                        },
                    )
                    if resp.status_code != 200:
                        continue
                    items = resp.json().get("results") or []
                except Exception:
                    continue

                for feat in items:
                    fid = str(feat.get("featureId") or feat.get("id") or "").strip()
                    if not fid:
                        continue
                    sid = f"ch_{layer_id.split('.')[-1]}_{fid}"
                    if sid in seen:
                        continue
                    seen.add(sid)

                    props = feat.get("properties") or {}
                    geom = feat.get("geometry") or {}
                    gtype = geom.get("type")
                    coords = geom.get("coordinates") or []
                    if gtype == "LineString" and len(coords) >= 2:
                        paths = [coords]
                    elif gtype == "MultiLineString" and coords:
                        paths = [c for c in coords if len(c) >= 2]
                    else:
                        continue
                    if not paths:
                        continue

                    name = str(props.get("chmobil_title") or props.get("label") or f"Swiss Route {fid}").strip()
                    rnum = props.get("chmobil_route_number")
                    first_pt = paths[0][0]
                    lat, lon = float(first_pt[1]), float(first_pt[0])
                    country, state = reverse_geocode_offline(lat, lon)
                    self._cache[sid] = {"name": name, "paths": paths, "layer": layer_id, "fid": fid}
                    dist_km = _paths_distance_km(paths)

                    results.append(
                        SearchResult(
                            source=self.source_id,
                            source_id=sid,
                            name=name,
                            region=f"{cat_label} #{rnum}" if rnum else cat_label,
                            country=country or "Switzerland",
                            state=state or "",
                            distance_km=round(dist_km, 2) if dist_km > 0 else None,
                            category=cat_label,
                            route_type="Trail",
                            activities=[activity],
                            description=f"Official SwitzerlandMobility {cat_label} route",
                            lat=round(lat, 5),
                            lon=round(lon, 5),
                            url=self.website,
                        )
                    )
                    if len(results) >= max_results:
                        return results
        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "Swiss Trail") -> tuple[bytes, str]:
        cached = self._cache.get(item_id)
        if cached and cached.get("paths"):
            name = cached.get("name") or fallback_name
            return _paths_to_gpx(cached["paths"], name, "FindTrails (SwitzerlandMobility)"), f"{name}.gpx"

        m = re.match(r"^ch_(wanderland|mountainbikeland)_(.+)$", str(item_id))
        if not m:
            raise ValueError(f"Unknown SwitzerlandMobility route ID: {item_id}")
        layer_id = f"ch.astra.{m.group(1)}"
        fid = m.group(2)
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=15.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                f"https://api3.geo.admin.ch/rest/services/api/MapServer/{layer_id}/{fid}",
                params={"sr": "4326", "geometryFormat": "geojson"},
            )
            resp.raise_for_status()
            feat = resp.json().get("feature") or {}
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        paths = [coords] if geom.get("type") == "LineString" else coords
        if not paths:
            raise ValueError(f"No geometry for SwitzerlandMobility route {item_id}")
        name = str(props.get("chmobil_title") or props.get("label") or fallback_name).strip()
        return _paths_to_gpx(paths, name, "FindTrails (SwitzerlandMobility)"), f"{name}.gpx"


class ParksCanadaTrailsAdapter(SourceAdapter):
    source_id = "parks_canada"
    label = "Parks Canada Trails"
    description = "Official Parks Canada federal trail network across Canadian National Parks (Banff, Jasper, Yoho, Gros Morne, etc.)."
    website = "https://parks.canada.ca"

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        terms = [t.replace("'", "''") for t in meaningful_terms(query) if len(t) >= 3]
        filtered = [t for t in terms if t.lower() not in ("canada", "canadian", "parks", "national", "park")]
        use_terms = filtered or terms
        if not use_terms:
            return []

        clauses = [
            f"(UPPER(Name_Official_e) LIKE UPPER('%{t}%') OR UPPER(Nom_Officiel_f) LIKE UPPER('%{t}%') OR UPPER(URL_e) LIKE UPPER('%{t}%'))"
            for t in use_terms[:3]
        ]
        where = " AND ".join(clauses)

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _PARKS_CANADA_QUERY_URL,
                params={
                    "where": where,
                    "outFields": "OBJECTID,Name_Official_e,Nom_Officiel_f,URL_e,General_Activity",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "resultRecordCount": str(min(max_results * 2, 400)),
                    "f": "json",
                },
            )
            resp.raise_for_status()
            data = resp.json()

        grouped: dict[str, dict[str, Any]] = {}
        for feat in data.get("features") or []:
            attrs = feat.get("attributes") or {}
            paths = (feat.get("geometry") or {}).get("paths") or []
            name = str(attrs.get("Name_Official_e") or attrs.get("Nom_Officiel_f") or "").strip()
            if not name or not paths:
                continue
            key = name.lower()
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "name": name,
                    "oid": str(attrs.get("OBJECTID") or ""),
                    "paths": [],
                    "url": str(attrs.get("URL_e") or self.website).strip(),
                }
                grouped[key] = entry
            entry["paths"].extend(paths)

        results: list[SearchResult] = []
        for entry in grouped.values():
            paths = entry["paths"]
            first_pt = paths[0][0]
            lat, lon = float(first_pt[1]), float(first_pt[0])
            country, state = reverse_geocode_offline(lat, lon)
            sid = f"pc_{entry['oid']}"
            self._cache[sid] = {"name": entry["name"], "paths": paths}
            dist_km = _paths_distance_km(paths)
            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=entry["name"],
                    region="Parks Canada",
                    country=country or "Canada",
                    state=state or "",
                    distance_km=round(dist_km, 2) if dist_km > 0 else None,
                    category="National Park Trail",
                    route_type="Trail",
                    activities=["Hiking"],
                    description="Official Parks Canada Trail",
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url=entry["url"] or self.website,
                )
            )
            if len(results) >= max_results:
                break
        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "Parks Canada Trail") -> tuple[bytes, str]:
        cached = self._cache.get(item_id)
        if cached and cached.get("paths"):
            name = cached.get("name") or fallback_name
            return _paths_to_gpx(cached["paths"], name, "FindTrails (Parks Canada)"), f"{name}.gpx"

        oid = re.sub(r"^pc_", "", str(item_id))
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _PARKS_CANADA_QUERY_URL,
                params={
                    "where": f"OBJECTID={int(oid)}" if oid.isdigit() else "1=0",
                    "outFields": "OBJECTID,Name_Official_e,Nom_Officiel_f",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "json",
                },
            )
            resp.raise_for_status()
            feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"Parks Canada trail {item_id} not found.")
        attrs = feats[0].get("attributes") or {}
        paths = (feats[0].get("geometry") or {}).get("paths") or []
        name = str(attrs.get("Name_Official_e") or attrs.get("Nom_Officiel_f") or fallback_name).strip()
        return _paths_to_gpx(paths, name, "FindTrails (Parks Canada)"), f"{name}.gpx"


class QLDParksTrailsAdapter(SourceAdapter):
    source_id = "au_qld_parks"
    label = "Queensland Parks Tracks (Australia)"
    description = "Official Queensland Parks and Wildlife Service (QPWS) walking, MTB, horse, and 4WD tracks."
    website = "https://parks.desi.qld.gov.au"

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        terms = [t.replace("'", "''") for t in meaningful_terms(query) if len(t) >= 3]
        filtered = [t for t in terms if t.lower() not in ("australia", "australian", "queensland", "qld")]
        use_terms = filtered or terms
        if not use_terms:
            return []

        clauses = [f"UPPER(name) LIKE UPPER('%{t}%')" for t in use_terms[:3]]
        where = " AND ".join(clauses)

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _QLD_PARKS_QUERY_URL,
                params={
                    "where": where,
                    "outFields": "objectid,name,subcat,material,status,ped,mtb,horse,traffic",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "resultRecordCount": str(min(max_results * 2, 300)),
                    "f": "json",
                },
            )
            resp.raise_for_status()
            data = resp.json()

        grouped: dict[str, dict[str, Any]] = {}
        for feat in data.get("features") or []:
            attrs = feat.get("attributes") or {}
            paths = (feat.get("geometry") or {}).get("paths") or []
            name = str(attrs.get("name") or "").strip()
            if not name or not paths:
                continue
            key = name.lower()
            entry = grouped.get(key)
            if entry is None:
                acts: list[str] = []
                if str(attrs.get("ped") or "").lower() not in ("no", "prohibited"):
                    acts.append("Hiking")
                if str(attrs.get("mtb") or "").lower() in ("yes", "y", "permitted"):
                    acts.append("Bike")
                if str(attrs.get("horse") or "").lower() in ("yes", "y", "permitted"):
                    acts.append("Horse")
                if "4wd" in str(attrs.get("traffic") or "").lower():
                    acts.append("4WD")
                entry = {
                    "name": name,
                    "oid": str(attrs.get("objectid") or ""),
                    "paths": [],
                    "surf": str(attrs.get("material") or "").strip(),
                    "cat": str(attrs.get("subcat") or "QPWS Track").strip(),
                    "acts": acts or ["Hiking"],
                }
                grouped[key] = entry
            entry["paths"].extend(paths)

        results: list[SearchResult] = []
        for entry in grouped.values():
            paths = entry["paths"]
            first_pt = paths[0][0]
            lat, lon = float(first_pt[1]), float(first_pt[0])
            sid = f"qld_{entry['oid']}"
            self._cache[sid] = {"name": entry["name"], "paths": paths}
            dist_km = _paths_distance_km(paths)
            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=entry["name"],
                    region="Queensland Parks",
                    country="Australia",
                    state="Queensland",
                    distance_km=round(dist_km, 2) if dist_km > 0 else None,
                    category=entry["cat"],
                    route_type="Trail",
                    surface=entry["surf"],
                    activities=entry["acts"],
                    description="Queensland Parks and Wildlife Service",
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url=self.website,
                )
            )
            if len(results) >= max_results:
                break
        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "QLD Track") -> tuple[bytes, str]:
        cached = self._cache.get(item_id)
        if cached and cached.get("paths"):
            name = cached.get("name") or fallback_name
            return _paths_to_gpx(cached["paths"], name, "FindTrails (QLD Parks)"), f"{name}.gpx"

        oid = re.sub(r"^qld_", "", str(item_id))
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _QLD_PARKS_QUERY_URL,
                params={
                    "where": f"objectid={int(oid)}" if oid.isdigit() else "1=0",
                    "outFields": "objectid,name",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "json",
                },
            )
            resp.raise_for_status()
            feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"QLD track {item_id} not found.")
        attrs = feats[0].get("attributes") or {}
        paths = (feats[0].get("geometry") or {}).get("paths") or []
        name = str(attrs.get("name") or fallback_name).strip()
        return _paths_to_gpx(paths, name, "FindTrails (QLD Parks)"), f"{name}.gpx"


class UKNationalTrailsAdapter(SourceAdapter):
    source_id = "uk_national_trails"
    label = "UK National Trails (Natural England)"
    description = "Official Natural England National Trails (Pennine Way, South Downs Way, Cotswold Way, etc.)."
    website = "https://www.nationaltrail.co.uk"

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        terms = [t.replace("'", "''") for t in meaningful_terms(query) if len(t) >= 3]
        filtered = [t for t in terms if t.lower() not in ("uk", "england", "united", "kingdom", "britain", "national")]
        use_terms = filtered or terms
        if not use_terms:
            return []

        clauses = [f"(UPPER(Name) LIKE UPPER('%{t}%') OR UPPER(Start) LIKE UPPER('%{t}%') OR UPPER(End_) LIKE UPPER('%{t}%'))" for t in use_terms[:3]]
        where = " AND ".join(clauses)

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _UK_NATIONAL_TRAILS_QUERY_URL,
                params={
                    "where": where,
                    "outFields": "OBJECTID,Name,Start,End_,Length_Km",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "json",
                },
            )
            resp.raise_for_status()
            data = resp.json()

        results: list[SearchResult] = []
        for feat in data.get("features") or []:
            attrs = feat.get("attributes") or {}
            paths = (feat.get("geometry") or {}).get("paths") or []
            name = str(attrs.get("Name") or "").strip()
            if not name or not paths:
                continue
            first_pt = paths[0][0]
            lat, lon = float(first_pt[1]), float(first_pt[0])
            oid = str(attrs.get("OBJECTID") or "")
            sid = f"uknt_{oid}"
            self._cache[sid] = {"name": name, "paths": paths}
            start_s = str(attrs.get("Start") or "").strip()
            end_s = str(attrs.get("End_") or "").strip()
            desc = f"{start_s} → {end_s}" if start_s and end_s else "UK National Trail"
            lkm = attrs.get("Length_Km")
            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=name,
                    region="National Trails (UK)",
                    country="United Kingdom",
                    state="England",
                    distance_km=round(float(lkm), 2) if lkm else round(_paths_distance_km(paths), 2),
                    category="National Trail",
                    route_type="Trail",
                    activities=["Hiking"],
                    description=desc,
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url=self.website,
                )
            )
            if len(results) >= max_results:
                break
        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "UK National Trail") -> tuple[bytes, str]:
        cached = self._cache.get(item_id)
        if cached and cached.get("paths"):
            name = cached.get("name") or fallback_name
            return _paths_to_gpx(cached["paths"], name, "FindTrails (Natural England)"), f"{name}.gpx"

        oid = re.sub(r"^uknt_", "", str(item_id))
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=20.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                _UK_NATIONAL_TRAILS_QUERY_URL,
                params={
                    "where": f"OBJECTID={int(oid)}" if oid.isdigit() else "1=0",
                    "outFields": "OBJECTID,Name",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "json",
                },
            )
            resp.raise_for_status()
            feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"UK National Trail {item_id} not found.")
        attrs = feats[0].get("attributes") or {}
        paths = (feats[0].get("geometry") or {}).get("paths") or []
        name = str(attrs.get("Name") or fallback_name).strip()
        return _paths_to_gpx(paths, name, "FindTrails (Natural England)"), f"{name}.gpx"


class NorwayKartverketAdapter(SourceAdapter):
    source_id = "no_kartverket"
    label = "Norway Turrutebasen (Kartverket)"
    description = "Official Norwegian national hiking trail network (Kartverket / Geonorge Turrutebasen)."
    website = "https://www.geonorge.no"

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        # Turrutebasen WFS is spatial-first (best used in Explore); keyword search is covered by OSM + Waymarked.
        return []

    async def download_gpx(self, item_id: str, fallback_name: str = "Norway Trail") -> tuple[bytes, str]:
        cached = self._cache.get(item_id)
        if cached and cached.get("paths"):
            name = cached.get("name") or fallback_name
            return _paths_to_gpx(cached["paths"], name, "FindTrails (Kartverket Norway)"), f"{name}.gpx"
        raise ValueError(f"Norway Kartverket route {item_id} not in session cache; re-scan area in Explore.")
