from __future__ import annotations

import asyncio
import re
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import gpxpy.gpx

from app.config import AppSettings, load_settings, save_settings
from app.http_client import get_async_client

_STRAVA_AUTH_URL = "https://www.strava.com/oauth/authorize"
_STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
_STRAVA_API_BASE = "https://www.strava.com/api/v3"


def is_strava_connected(settings: AppSettings) -> bool:
    return bool(
        settings.strava_client_id
        and settings.strava_client_secret
        and settings.strava_refresh_token
    )


_PENDING_STATES: dict[str, float] = {}
_STATES_LOCK = threading.Lock()
_STATE_TTL_S = 600.0


def _issue_oauth_state() -> str:
    state = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _STATES_LOCK:
        for key in [k for k, exp in _PENDING_STATES.items() if exp < now]:
            del _PENDING_STATES[key]
        _PENDING_STATES[state] = now + _STATE_TTL_S
    return state


def consume_oauth_state(state: str | None) -> bool:
    """One-time check: the callback must present a state we issued recently."""
    if not state:
        return False
    now = time.monotonic()
    with _STATES_LOCK:
        expiry = _PENDING_STATES.pop(state, None)
    return expiry is not None and expiry >= now


def build_strava_auth_url(settings: AppSettings, redirect_uri: str) -> str:
    if not settings.strava_client_id or not settings.strava_client_secret:
        raise ValueError("Enter your Strava Client ID and Client Secret in Settings first.")
    params = {
        "client_id": settings.strava_client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "approval_prompt": "auto",
        "scope": "read,activity:read_all,activity:write",
        "state": _issue_oauth_state(),
    }
    return f"{_STRAVA_AUTH_URL}?{urlencode(params)}"


async def exchange_strava_code(code: str, settings: AppSettings) -> AppSettings:
    client = get_async_client()
    resp = await client.post(
        _STRAVA_TOKEN_URL,
        data={
            "client_id": settings.strava_client_id.strip(),
            "client_secret": settings.strava_client_secret.strip(),
            "code": code,
            "grant_type": "authorization_code",
        },
        timeout=20.0,
    )
    resp.raise_for_status()
    data = resp.json()
    athlete = data.get("athlete") or {}
    full_name = f"{athlete.get('firstname') or ''} {athlete.get('lastname') or ''}".strip()

    settings.strava_access_token = str(data.get("access_token") or "")
    settings.strava_refresh_token = str(data.get("refresh_token") or "")
    settings.strava_token_expires_at = int(data.get("expires_at") or 0)
    settings.strava_athlete_id = int(athlete.get("id") or 0)
    settings.strava_athlete_name = full_name or str(athlete.get("username") or "Strava Athlete")
    return save_settings(settings)


_STRAVA_REFRESH_LOCKS: dict[int, asyncio.Lock] = {}


def _get_strava_refresh_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    key = id(loop)
    lock = _STRAVA_REFRESH_LOCKS.get(key)
    if lock is None:
        if len(_STRAVA_REFRESH_LOCKS) > 16:
            _STRAVA_REFRESH_LOCKS.clear()
        lock = asyncio.Lock()
        _STRAVA_REFRESH_LOCKS[key] = lock
    return lock


async def ensure_valid_strava_token(settings: AppSettings) -> str:
    if not is_strava_connected(settings):
        raise ValueError("Strava is not connected. Connect your Strava account in Settings first.")
    now = int(time.time())
    if settings.strava_access_token and settings.strava_token_expires_at > now + 120:
        return settings.strava_access_token

    async with _get_strava_refresh_lock():
        # Re-check after acquiring lock in case a concurrent caller already refreshed.
        now = int(time.time())
        if settings.strava_access_token and settings.strava_token_expires_at > now + 120:
            return settings.strava_access_token
        fresh = load_settings()
        if fresh.strava_access_token and fresh.strava_token_expires_at > now + 120:
            settings.strava_access_token = fresh.strava_access_token
            settings.strava_refresh_token = fresh.strava_refresh_token
            settings.strava_token_expires_at = fresh.strava_token_expires_at
            return settings.strava_access_token
        if fresh.strava_refresh_token:
            settings.strava_refresh_token = fresh.strava_refresh_token

        client = get_async_client()
        resp = await client.post(
            _STRAVA_TOKEN_URL,
            data={
                "client_id": settings.strava_client_id.strip(),
                "client_secret": settings.strava_client_secret.strip(),
                "grant_type": "refresh_token",
                "refresh_token": settings.strava_refresh_token,
            },
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json()
        settings.strava_access_token = str(data.get("access_token") or "")
        if data.get("refresh_token"):
            settings.strava_refresh_token = str(data["refresh_token"])
        settings.strava_token_expires_at = int(data.get("expires_at") or 0)
        save_settings(settings)
        return settings.strava_access_token


async def list_strava_items(settings: AppSettings, per_page: int = 60) -> list[dict[str, Any]]:
    """Fetch both Saved Routes and recent GPS Activities from the connected Strava account."""
    token = await ensure_valid_strava_token(settings)
    headers = {"Authorization": f"Bearer {token}"}
    client = get_async_client()

    items: list[dict[str, Any]] = []

    # 1. Saved Routes
    if settings.strava_athlete_id:
        try:
            r_resp = await client.get(
                f"{_STRAVA_API_BASE}/athletes/{settings.strava_athlete_id}/routes",
                headers=headers,
                params={"per_page": per_page, "page": 1},
                timeout=20.0,
            )
            if r_resp.status_code == 200:
                for rt in r_resp.json() or []:
                    rid = str(rt.get("id_str") or rt.get("id") or "")
                    if not rid:
                        continue
                    ts_str = str(rt.get("updated_at") or rt.get("created_at") or "")
                    mtime = 0.0
                    if ts_str:
                        try:
                            mtime = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
                        except Exception:
                            mtime = 0.0
                    sport_map = {1: "Bike", 2: "Hike / Run"}
                    items.append(
                        {
                            "item_key": f"route:{rid}",
                            "kind": "Routes",
                            "strava_id": rid,
                            "name": str(rt.get("name") or f"Strava Route {rid}").strip(),
                            "sport": sport_map.get(rt.get("type"), "Route"),
                            "distance_km": round(float(rt.get("distance") or 0.0) / 1000.0, 2),
                            "elevation_gain_m": round(float(rt.get("elevation_gain") or 0.0), 1),
                            "mtime": mtime,
                            "date": ts_str[:10] if len(ts_str) >= 10 else "",
                        }
                    )
        except Exception:
            pass

    # 2. Recent Recorded Activities (with GPS coordinates)
    a_resp = await client.get(
        f"{_STRAVA_API_BASE}/athlete/activities",
        headers=headers,
        params={"per_page": per_page, "page": 1},
        timeout=20.0,
    )
    a_resp.raise_for_status()
    for act in a_resp.json() or []:
        if not act.get("start_latlng"):
            continue
        aid = str(act.get("id") or "")
        if not aid:
            continue
        ts_str = str(act.get("start_date_local") or act.get("start_date") or "")
        utc_str = str(act.get("start_date") or "")
        mtime = 0.0
        if utc_str:
            try:
                mtime = datetime.fromisoformat(utc_str.replace("Z", "+00:00")).timestamp()
            except Exception:
                mtime = 0.0
        sport = str(act.get("sport_type") or act.get("type") or "Activity")
        items.append(
            {
                "item_key": f"activity:{aid}",
                "kind": "Activities",
                "strava_id": aid,
                "name": str(act.get("name") or f"Strava {sport}").strip(),
                "sport": sport,
                "distance_km": round(float(act.get("distance") or 0.0) / 1000.0, 2),
                "elevation_gain_m": round(float(act.get("total_elevation_gain") or 0.0), 1),
                "mtime": mtime,
                "date": ts_str[:10] if len(ts_str) >= 10 else "",
            }
        )

    items.sort(key=lambda x: -(x.get("mtime") or 0.0))
    return items


def build_gpx_from_strava_streams(
    name: str,
    sport: str,
    start_date_iso: str,
    latlng: list[list[float]],
    altitude: list[float] | None = None,
    time_offsets: list[int] | None = None,
) -> tuple[bytes, str]:
    """Build valid GPX 1.1 bytes from Strava activity streams."""
    if len(latlng) < 2:
        raise ValueError("Strava activity has fewer than 2 GPS points.")

    start_dt: datetime | None = None
    if start_date_iso:
        try:
            start_dt = datetime.fromisoformat(start_date_iso.replace("Z", "+00:00"))
        except Exception:
            start_dt = None

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (Strava Import)"
    gpx.name = name
    if start_dt:
        gpx.time = start_dt

    trk = gpxpy.gpx.GPXTrack(name=name)
    if sport:
        trk.type = sport
    gpx.tracks.append(trk)
    seg = gpxpy.gpx.GPXTrackSegment()
    trk.segments.append(seg)

    for idx, pair in enumerate(latlng):
        if len(pair) < 2:
            continue
        ele = float(altitude[idx]) if altitude and idx < len(altitude) and altitude[idx] is not None else None
        pt_time = None
        if start_dt and time_offsets and idx < len(time_offsets) and time_offsets[idx] is not None:
            pt_time = start_dt + timedelta(seconds=int(time_offsets[idx]))
        seg.points.append(
            gpxpy.gpx.GPXTrackPoint(
                latitude=float(pair[0]),
                longitude=float(pair[1]),
                elevation=ele,
                time=pt_time,
            )
        )

    safe_name = "".join(ch for ch in name if ch not in '\\/:*?"<>|').strip() or "strava_activity"
    return gpx.to_xml().encode("utf-8"), f"{safe_name}.gpx"


async def download_strava_item_gpx(
    kind: str, strava_id: str, name: str, settings: AppSettings
) -> tuple[bytes, str]:
    clean_id = str(strava_id or "").strip()
    if not re.fullmatch(r"\d+", clean_id):
        raise ValueError(f"Invalid Strava ID: {strava_id!r}")
    token = await ensure_valid_strava_token(settings)
    headers = {"Authorization": f"Bearer {token}"}
    client = get_async_client()

    if kind.lower().startswith("route"):
        resp = await client.get(
            f"{_STRAVA_API_BASE}/routes/{clean_id}/export_gpx",
            headers=headers,
            timeout=25.0,
        )
        resp.raise_for_status()
        safe_name = "".join(ch for ch in name if ch not in '\\/:*?"<>|').strip() or f"strava_route_{clean_id}"
        return resp.content, f"{safe_name}.gpx"

    # Recorded activity -> fetch metadata + GPS/altitude/time streams
    act_resp = await client.get(
        f"{_STRAVA_API_BASE}/activities/{clean_id}",
        headers=headers,
        timeout=20.0,
    )
    act_resp.raise_for_status()
    act = act_resp.json()

    st_resp = await client.get(
        f"{_STRAVA_API_BASE}/activities/{clean_id}/streams",
        headers=headers,
        params={"keys": "latlng,altitude,time", "key_by_type": "true"},
        timeout=25.0,
    )
    st_resp.raise_for_status()
    streams = st_resp.json() or {}
    latlng = (streams.get("latlng") or {}).get("data") or []
    altitude = (streams.get("altitude") or {}).get("data") or None
    time_offsets = (streams.get("time") or {}).get("data") or None
    return build_gpx_from_strava_streams(
        name=str(act.get("name") or name),
        sport=str(act.get("sport_type") or act.get("type") or ""),
        start_date_iso=str(act.get("start_date") or ""),
        latlng=latlng,
        altitude=altitude,
        time_offsets=time_offsets,
    )


async def upload_gpx_to_strava(
    gpx_path: Path, trail_name: str, settings: AppSettings
) -> dict[str, Any]:
    token = await ensure_valid_strava_token(settings)
    headers = {"Authorization": f"Bearer {token}"}
    client = get_async_client()
    raw = gpx_path.read_bytes()
    resp = await client.post(
        f"{_STRAVA_API_BASE}/uploads",
        headers=headers,
        data={"data_type": "gpx", "name": trail_name},
        files={"file": (gpx_path.name, raw, "application/gpx+xml")},
        timeout=30.0,
    )
    if resp.status_code >= 400:
        detail = resp.text[:200]
        raise ValueError(
            f"Strava rejected the upload (HTTP {resp.status_code}). Note: Strava's upload API only accepts activities with timestamps; for planned routes, use Strava Route Builder. ({detail})"
        )
    data = resp.json()
    return {
        "upload_id": data.get("id"),
        "status": data.get("status") or "Uploaded to Strava",
        "activity_id": data.get("activity_id"),
    }
