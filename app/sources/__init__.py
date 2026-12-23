from __future__ import annotations

from app.sources.base import SearchResult, SourceAdapter
from app.sources.federal_trails import (
    BLMTrailsAdapter,
    NPSTrailsAdapter,
    USFSTrailsAdapter,
    USGSTrailsAdapter,
)
from app.sources.osm_park import OSMParkTrailsAdapter
from app.sources.regional_trails import (
    BCRecTrailsAdapter,
    NorwayKartverketAdapter,
    NZDOCTrailsAdapter,
    ParksCanadaTrailsAdapter,
    QLDParksTrailsAdapter,
    SwissMobilTrailsAdapter,
    UKNationalTrailsAdapter,
)
from app.sources.ridewithgps import RideWithGPSAdapter
from app.sources.waymarked import WaymarkedAdapter

SOURCES: dict[str, SourceAdapter] = {
    "osm_park": OSMParkTrailsAdapter(),
    "usgs_trails": USGSTrailsAdapter(),
    "usfs_trails": USFSTrailsAdapter(),
    "nps_trails": NPSTrailsAdapter(),
    "blm_trails": BLMTrailsAdapter(),
    "parks_canada": ParksCanadaTrailsAdapter(),
    "bc_trails": BCRecTrailsAdapter(),
    "nz_doc": NZDOCTrailsAdapter(),
    "au_qld_parks": QLDParksTrailsAdapter(),
    "ch_swisstopo": SwissMobilTrailsAdapter(),
    "no_kartverket": NorwayKartverketAdapter(),
    "uk_national_trails": UKNationalTrailsAdapter(),
    "ridewithgps": RideWithGPSAdapter(),
    "waymarked_hiking": WaymarkedAdapter(theme="hiking", label="Waymarked Trails — Hiking (OSM)"),
    "waymarked_mtb": WaymarkedAdapter(theme="mtb", label="Waymarked Trails — MTB (OSM)"),
    "waymarked_cycling": WaymarkedAdapter(theme="cycling", label="Waymarked Trails — Cycling (OSM)"),
}


def list_sources() -> list[dict[str, str]]:
    return [
        {
            "id": key,
            "label": adapter.label,
            "description": adapter.description,
            "website": adapter.website,
        }
        for key, adapter in SOURCES.items()
    ]


def get_source(source_id: str) -> SourceAdapter:
    if source_id not in SOURCES:
        raise KeyError(f"Unknown source: {source_id}")
    return SOURCES[source_id]


__all__ = ["SOURCES", "SearchResult", "SourceAdapter", "list_sources", "get_source"]
