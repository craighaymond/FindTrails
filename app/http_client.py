from __future__ import annotations

import httpx

USER_AGENT = "OpenTrails/1.0 (+open-source-local-gpx)"

_ASYNC_CLIENT: httpx.AsyncClient | None = None
_SYNC_CLIENT: httpx.Client | None = None


def get_async_client() -> httpx.AsyncClient:
    """Shared keep-alive AsyncClient so repeat API/GIS calls reuse TLS connections."""
    global _ASYNC_CLIENT
    if _ASYNC_CLIENT is None or _ASYNC_CLIENT.is_closed:
        _ASYNC_CLIENT = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=25.0,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
        )
    return _ASYNC_CLIENT


def get_sync_client() -> httpx.Client:
    """Shared keep-alive sync Client for worker-thread tasks (e.g. DEM elevation)."""
    global _SYNC_CLIENT
    if _SYNC_CLIENT is None or _SYNC_CLIENT.is_closed:
        _SYNC_CLIENT = httpx.Client(
            headers={"User-Agent": USER_AGENT},
            timeout=15.0,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
        )
    return _SYNC_CLIENT


async def close_http_clients() -> None:
    global _ASYNC_CLIENT, _SYNC_CLIENT
    if _ASYNC_CLIENT is not None and not _ASYNC_CLIENT.is_closed:
        await _ASYNC_CLIENT.aclose()
        _ASYNC_CLIENT = None
    if _SYNC_CLIENT is not None and not _SYNC_CLIENT.is_closed:
        _SYNC_CLIENT.close()
        _SYNC_CLIENT = None
