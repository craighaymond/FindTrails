from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import AppSettings
from app.sources.base import USER_AGENT


def _is_direct_importable(url: str) -> bool:
    u = url.lower()
    path = u.split("?")[0]
    if path.endswith((".gpx", ".kml", ".kmz", ".geojson", ".tcx")):
        return True
    if re.search(r"caltopo\.com/m/[a-z0-9]+", u):
        return True
    if re.search(r"ridewithgps\.com/routes/\d+", u):
        return True
    return False


def _safe_http_error(exc: Exception) -> str:
    """Format an outbound HTTP error without leaking URL query secrets (e.g. API keys)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "Request timed out"
    if isinstance(exc, httpx.RequestError):
        return f"Network error ({type(exc).__name__})"
    return re.sub(r"([?&](?:key|api_key|token)=)[^&\s'\"]+", r"\1REDACTED", str(exc), flags=re.I)


def _domain_of(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        return host.removeprefix("www.")
    except Exception:
        return ""


async def search_web_trails(query: str, settings: AppSettings) -> dict[str, Any]:
    """
    Query an official Web Search API (Brave Search or Google Custom Search) if configured
    in Settings, returning direct clickable trail links and snippets.
    """
    q = query.strip()
    if not q:
        return {"provider": None, "configured": False, "results": [], "error": None}

    brave_key = (settings.brave_api_key or "").strip()
    google_key = (settings.google_api_key or "").strip()
    google_cx = (settings.google_cx or "").strip()

    if brave_key:
        try:
            async with httpx.AsyncClient(
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                    "X-Subscription-Token": brave_key,
                },
                timeout=15.0,
            ) as client:
                resp = await client.get(
                    "https://api.search.brave.com/res/v1/web/search",
                    params={"q": f"{q} trail (gpx OR kml OR kmz)", "count": 10},
                )
                resp.raise_for_status()
                raw = (resp.json().get("web") or {}).get("results") or []
            results = [
                {
                    "title": item.get("title") or item.get("url") or "Trail Link",
                    "url": item.get("url") or "",
                    "domain": _domain_of(item.get("url") or ""),
                    "snippet": (item.get("description") or "")[:220],
                    "direct_importable": _is_direct_importable(item.get("url") or ""),
                }
                for item in raw
                if item.get("url")
            ]
            return {"provider": "Brave Search", "configured": True, "results": results, "error": None}
        except Exception as exc:
            return {"provider": "Brave Search", "configured": True, "results": [], "error": _safe_http_error(exc)}

    if google_key and google_cx:
        try:
            async with httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT},
                timeout=15.0,
            ) as client:
                resp = await client.get(
                    "https://www.googleapis.com/customsearch/v1",
                    params={"q": f"{q} trail (gpx OR kml OR kmz)", "key": google_key, "cx": google_cx, "num": 10},
                )
                resp.raise_for_status()
                raw = resp.json().get("items") or []
            results = [
                {
                    "title": item.get("title") or item.get("link") or "Trail Link",
                    "url": item.get("link") or "",
                    "domain": _domain_of(item.get("link") or ""),
                    "snippet": (item.get("snippet") or "")[:220],
                    "direct_importable": _is_direct_importable(item.get("link") or ""),
                }
                for item in raw
                if item.get("link")
            ]
            return {"provider": "Google Search", "configured": True, "results": results, "error": None}
        except Exception as exc:
            return {"provider": "Google Search", "configured": True, "results": [], "error": _safe_http_error(exc)}

    return {"provider": None, "configured": False, "results": [], "error": None}
