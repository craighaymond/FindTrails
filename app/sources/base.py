from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any

import re

USER_AGENT = "GPS-Trail-Manager/1.0 (+local-personal-archive)"

_STOPWORDS = {
    "the",
    "a",
    "an",
    "of",
    "in",
    "at",
    "on",
    "to",
    "for",
    "by",
    "near",
    "and",
    "or",
    "trail",
    "trails",
    "hike",
    "hiking",
    "route",
    "routes",
    "path",
}


def meaningful_terms(query: str) -> list[str]:
    words = re.findall(r"[A-Za-z0-9']+", query or "")
    kept = [w for w in words if w.lower() not in _STOPWORDS and len(w) >= 2]
    return kept or words


def strip_stopwords(query: str) -> str:
    return " ".join(meaningful_terms(query)).strip()


@dataclass
class SearchResult:
    source: str
    source_id: str
    name: str
    region: str = ""
    country: str = ""
    state: str = ""
    distance_km: float | None = None
    elevation_gain_m: float | None = None
    category: str = ""
    difficulty: str = ""
    route_type: str = ""
    surface: str = ""
    activities: list[str] = field(default_factory=list)
    description: str = ""
    lat: float | None = None
    lon: float | None = None
    url: str = ""
    already_downloaded: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SourceAdapter(ABC):
    source_id: str
    label: str
    description: str
    website: str

    @abstractmethod
    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        """Pre-fetch all matching trail options for the given keywords (up to max_results)."""

    @abstractmethod
    async def download_gpx(self, item_id: str, fallback_name: str = "Trail") -> tuple[bytes, str]:
        """Download or build a valid GPX file bytes + suggested filename."""
