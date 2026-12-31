from __future__ import annotations

import asyncio
import email.utils
import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx

from app.config import AppSettings
from app.regions import detect_region_from_query, regional_idea_domains
from app.sources.base import USER_AGENT

# Patterns that commonly capture named trails, peaks, canyons, loops, falls, parks, etc.
_TRAIL_PHRASE_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9'&-]+(?:\s+[A-Z][A-Za-z0-9'&-]+){0,4}\s+"
    r"(?:Trail|Trails|Track|Trek|Circuit|Way|Loop|Canyon|Peak|Mountain|Falls|Waterfall|Waterfalls|Creek|Ridge|Butte|Pass|Col|Gorge|Park|Wilderness|Summit|Draw|Mesa|Lake|Basin|Gulch|Glacier|Valley|Volcano))\b"
)

_GENERIC_EXACT = {
    "arizona hike",
    "arizona trail",
    "hiking trail",
    "mountain bike trail",
    "bike trail",
    "best trail",
    "state park",
    "national park",
    "national forest",
    "trail system",
    "the trail",
}


_LEADING_NOISE_RE = re.compile(
    r"^(?:Hiking|Hike|Biking|Riding|Running|Climbing|Exploring|Exploring The|Best|Top|Epic|Amazing|Beautiful|Trail Report|Trip Report|Guide To|The)\s+",
    re.IGNORECASE,
)


def extract_trail_candidates(title: str, snippet: str = "", fallback_query: str = "") -> list[str]:
    """Extract likely trail/place names from a video/post title and snippet."""
    clean_title = html.unescape(title or "")
    clean_snip = html.unescape(snippet or "")
    found: list[str] = []
    seen: set[str] = set()

    for text in (clean_title, clean_snip):
        for match in _TRAIL_PHRASE_RE.findall(text):
            cand = re.sub(r"\s+", " ", match).strip(" -:|,.")
            cand = _LEADING_NOISE_RE.sub("", cand).strip()
            low = cand.lower()
            if len(cand) < 5 or low in _GENERIC_EXACT or low in seen:
                continue
            seen.add(low)
            found.append(cand)
            if len(found) >= 5:
                return found

    if not found and clean_title:
        # Fallback: first clause of title before '-', '|', ':', '('
        head = re.split(r"\s*[-|:(]\s*", clean_title)[0].strip()
        if 4 <= len(head) <= 60:
            found.append(head)
    if not found and fallback_query:
        found.append(fallback_query.strip())
    return found[:5]


def _platform_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")

    def _is(domain: str) -> bool:
        return host == domain or host.endswith("." + domain)
    if _is("youtube.com") or _is("youtu.be"):
        return "YouTube"
    if _is("reddit.com"):
        return "Reddit"
    if _is("strava.com"):
        return "Strava"
    if _is("trailforks.com"):
        return "Trailforks"
    if _is("instagram.com"):
        return "Instagram"
    if _is("alltrails.com"):
        return "AllTrails"
    if _is("komoot.com"):
        return "Komoot"
    if _is("wikiloc.com"):
        return "Wikiloc"
    if _is("outdooractive.com"):
        return "Outdooractive"
    if _is("summitpost.org"):
        return "SummitPost"
    if _is("walkhighlands.co.uk"):
        return "Walkhighlands"
    if _is("doc.govt.nz"):
        return "NZ DOC"
    if _is("pc.gc.ca"):
        return "Parks Canada"
    if _is("trailpeak.com"):
        return "TrailPeak"
    if _is("hikearizona.com"):
        return "HikeArizona"
    if _is("peakbagger.com"):
        return "Peakbagger"
    if _is("wikipedia.org"):
        return "Wikipedia"
    return host or "Web"


def _safe_http_error(exc: Exception) -> str:
    """Format an outbound HTTP error without leaking URL query secrets (e.g. API keys)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "Request timed out"
    if isinstance(exc, httpx.RequestError):
        return f"Network error ({type(exc).__name__})"
    return re.sub(r"([?&](?:key|api_key|token)=)[^&\s'\"]+", r"\1REDACTED", str(exc), flags=re.I)


def _published_after_iso(recency: str) -> str | None:
    now = datetime.now(timezone.utc)
    if recency == "month":
        return (now - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if recency == "year":
        return (now - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


async def _search_youtube(query: str, recency: str, api_key: str) -> tuple[list[dict[str, Any]], str | None]:
    if not api_key:
        return [], None
    params: dict[str, Any] = {
        "part": "snippet",
        "q": query,
        "type": "video",
        "maxResults": 10,
        "order": "date" if recency == "month" else "relevance",
        "key": api_key,
    }
    pub_after = _published_after_iso(recency)
    if pub_after:
        params["publishedAfter"] = pub_after

    try:
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=15.0) as client:
            resp = await client.get("https://www.googleapis.com/youtube/v3/search", params=params)
            resp.raise_for_status()
            items = resp.json().get("items") or []
    except Exception as exc:
        return [], f"YouTube API error: {_safe_http_error(exc)}"

    out: list[dict[str, Any]] = []
    for it in items:
        vid = (it.get("id") or {}).get("videoId")
        snip = it.get("snippet") or {}
        if not vid:
            continue
        title = html.unescape(snip.get("title") or "YouTube Video")
        desc = html.unescape(snip.get("description") or "")[:200]
        thumb = ((snip.get("thumbnails") or {}).get("medium") or {}).get("url") or ""
        pub = (snip.get("publishedAt") or "")[:10]
        url = f"https://www.youtube.com/watch?v={vid}"
        out.append(
            {
                "platform": "YouTube",
                "title": title,
                "url": url,
                "author": snip.get("channelTitle") or "",
                "published": pub,
                "snippet": desc,
                "thumbnail": thumb,
                "candidates": extract_trail_candidates(title, desc, query),
            }
        )
    return out, None


async def _search_social_web(
    query: str, recency: str, settings: AppSettings
) -> tuple[list[dict[str, Any]], str | None]:
    brave_key = (settings.brave_api_key or "").strip()
    google_key = (settings.google_api_key or "").strip()
    google_cx = (settings.google_cx or "").strip()

    region = detect_region_from_query(query)
    domains = regional_idea_domains(region)
    site_clause = " OR ".join(f"site:{d}" for d in domains)
    social_q = f"{query} ({site_clause} OR trail OR trek OR hike)"

    if brave_key:
        params: dict[str, Any] = {"q": social_q, "count": 12}
        if recency == "month":
            params["freshness"] = "pm"
        elif recency == "year":
            params["freshness"] = "py"
        try:
            async with httpx.AsyncClient(
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                    "X-Subscription-Token": brave_key,
                },
                timeout=15.0,
            ) as client:
                resp = await client.get("https://api.search.brave.com/res/v1/web/search", params=params)
                resp.raise_for_status()
                raw = (resp.json().get("web") or {}).get("results") or []
            out = []
            for item in raw:
                url = item.get("url") or ""
                if not url:
                    continue
                title = html.unescape(item.get("title") or url)
                desc = html.unescape(item.get("description") or "")[:220]
                out.append(
                    {
                        "platform": _platform_from_url(url),
                        "title": title,
                        "url": url,
                        "author": item.get("age") or "",
                        "published": item.get("page_age", "")[:10] if item.get("page_age") else "",
                        "snippet": desc,
                        "thumbnail": (item.get("thumbnail") or {}).get("src") or "",
                        "candidates": extract_trail_candidates(title, desc, query),
                    }
                )
            return out, None
        except Exception as exc:
            return [], f"Brave Search error: {_safe_http_error(exc)}"

    if google_key and google_cx:
        params = {"q": social_q, "key": google_key, "cx": google_cx, "num": 10}
        if recency == "month":
            params["dateRestrict"] = "m1"
        elif recency == "year":
            params["dateRestrict"] = "y1"
        try:
            async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=15.0) as client:
                resp = await client.get("https://www.googleapis.com/customsearch/v1", params=params)
                resp.raise_for_status()
                raw = resp.json().get("items") or []
            out = []
            for item in raw:
                url = item.get("link") or ""
                if not url:
                    continue
                title = html.unescape(item.get("title") or url)
                desc = html.unescape(item.get("snippet") or "")[:220]
                out.append(
                    {
                        "platform": _platform_from_url(url),
                        "title": title,
                        "url": url,
                        "author": "",
                        "published": "",
                        "snippet": desc,
                        "thumbnail": "",
                        "candidates": extract_trail_candidates(title, desc, query),
                    }
                )
            return out, None
        except Exception as exc:
            return [], f"Google Search error: {_safe_http_error(exc)}"

    return [], None


async def _search_google_news_rss(query: str, recency: str) -> tuple[list[dict[str, Any]], str | None]:
    """Official public Google News RSS feed (zero API key, supports native recency)."""
    q_str = query.strip()
    if recency == "month":
        q_str = f"{q_str} when:30d"
    elif recency == "year":
        q_str = f"{q_str} when:1y"

    url = f"https://news.google.com/rss/search?q={quote_plus(q_str)}&hl=en-US&gl=US&ceid=US:en"
    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": "GPSTrailManager/1.0 (https://github.com/local/gps-trail-manager)"},
            timeout=15.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            from app.security import reject_xml_entities

            reject_xml_entities(resp.content)
            root = ET.fromstring(resp.content)
    except Exception as exc:
        return [], f"Google News RSS error: {_safe_http_error(exc)}"

    out: list[dict[str, Any]] = []
    for item in root.findall(".//item")[:14]:
        raw_title = html.unescape(item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not raw_title or not link:
            continue

        # Google News titles usually end with " - Source Name"
        source_el = item.find("source")
        author = (source_el.text or "").strip() if source_el is not None else ""
        title = raw_title
        if author and title.endswith(f" - {author}"):
            title = title[: -(len(author) + 3)].strip()

        pub_raw = (item.findtext("pubDate") or "").strip()
        pub_date = ""
        if pub_raw:
            try:
                dt = email.utils.parsedate_to_datetime(pub_raw)
                pub_date = dt.strftime("%Y-%m-%d")
            except Exception:
                pub_date = pub_raw[:16]

        raw_desc = html.unescape(item.findtext("description") or "")
        clean_desc = re.sub(r"<[^>]+>", " ", raw_desc)
        clean_desc = re.sub(r"\s+", " ", clean_desc).strip()[:200]
        if clean_desc.lower().startswith(title.lower()[:30]):
            clean_desc = ""

        out.append(
            {
                "platform": "Google News",
                "title": title,
                "url": link,
                "author": author or "News / Outdoor",
                "published": pub_date,
                "snippet": clean_desc,
                "thumbnail": "",
                "candidates": extract_trail_candidates(title, clean_desc, query),
            }
        )
    return out, None


async def _search_wikipedia(query: str) -> tuple[list[dict[str, Any]], str | None]:
    try:
        wiki_ua = "GPSTrailManager/1.0 (https://github.com/local/gps-trail-manager)"
        async with httpx.AsyncClient(headers={"User-Agent": wiki_ua}, timeout=15.0) as client:
            resp = await client.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": f"{query} trail" if "trail" not in query.lower() else query,
                    "srlimit": 8,
                    "format": "json",
                },
            )
            resp.raise_for_status()
            hits = (resp.json().get("query") or {}).get("search") or []
    except Exception as exc:
        return [], f"Wikipedia error: {_safe_http_error(exc)}"

    out: list[dict[str, Any]] = []
    for h in hits:
        title = html.unescape(h.get("title") or "")
        if not title:
            continue
        raw_snip = re.sub(r"<[^>]+>", "", h.get("snippet") or "")
        snip = html.unescape(raw_snip)[:200]
        url = f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
        cands = extract_trail_candidates(title, snip, title)
        if title not in cands:
            cands.insert(0, title)
        out.append(
            {
                "platform": "Wikipedia",
                "title": title,
                "url": url,
                "author": "Wikipedia",
                "published": (h.get("timestamp") or "")[:10],
                "snippet": snip,
                "thumbnail": "",
                "candidates": cands[:4],
            }
        )
    return out, None


async def search_trail_ideas(
    query: str,
    recency: str = "year",
    settings: AppSettings | None = None,
) -> dict[str, Any]:
    from app.config import load_settings

    cfg = settings or load_settings()
    q = query.strip()
    if not q:
        return {"query": "", "ideas": [], "sources_active": [], "errors": []}

    yt_key = (cfg.youtube_api_key or "").strip()
    has_web = bool((cfg.brave_api_key or "").strip() or ((cfg.google_api_key or "").strip() and (cfg.google_cx or "").strip()))

    (yt_items, yt_err), (web_items, web_err), (news_items, news_err), (wiki_items, wiki_err) = await asyncio.gather(
        _search_youtube(q, recency, yt_key),
        _search_social_web(q, recency, cfg),
        _search_google_news_rss(q, recency),
        _search_wikipedia(q),
    )

    # Deduplicate by URL: YouTube & Social Web first, then Google News RSS, then Wikipedia
    combined: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in [*yt_items, *web_items, *news_items, *wiki_items]:
        u = item.get("url") or ""
        if u in seen_urls:
            continue
        seen_urls.add(u)
        combined.append(item)

    sources_active = ["Google News RSS", "Wikipedia"]
    if yt_key:
        sources_active.insert(0, "YouTube Data API")
    if has_web:
        sources_active.insert(0, "Brave/Google Social Web (Reddit, Strava, Trailforks, Instagram, Blogs)")

    errors = [e for e in (yt_err, web_err, news_err, wiki_err) if e]
    return {
        "query": q,
        "recency": recency,
        "count": len(combined),
        "sources_active": sources_active,
        "has_youtube_key": bool(yt_key),
        "has_web_key": has_web,
        "errors": errors,
        "ideas": combined,
    }
