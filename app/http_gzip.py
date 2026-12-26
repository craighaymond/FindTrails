"""Optional gzip response compression (off on localhost, on for LAN).

FindTrails normally serves its UI on localhost, where bandwidth is free
and gzip is pure CPU cost (level 9 on a multi-MB Explore payload cost
over a second), so loopback clients are never compressed unless the
Settings toggle forces it on. A non-loopback client (the app bound
``--host 0.0.0.0`` and reached from another device) auto-enables it:
that is exactly the slow-network case compression pays for, and the
-70% shell/list payload is worth the level-1 CPU there. We never touch
already-compressed payloads: map tile images, archives, media, or the
NDJSON explore stream (flushing compressed chunks would add latency
to a stream whose point is immediacy). Glyph PBFs are the exception:
protobuf text compresses ~39% and the browser decompresses
transparently for MapLibre.

The enabled flag is read through a cheap in-memory getter supplied by
the caller (cached in app.main, invalidated on settings save) — never
a settings-file read per request. When disabled this middleware is a
straight pass-through with no compression cost at all.
"""

from __future__ import annotations

import asyncio
import ipaddress
import zlib
from typing import Any, Callable

# Content types that are already compressed or must stream unbuffered.
_EXCLUDED_PREFIXES = ("image/", "audio/", "video/", "font/")
_EXCLUDED_TYPES = {
    "application/octet-stream",  # glyph .pbf and other binary blobs
    "application/x-protobuf",
    "application/vnd.mapbox-vector-tile",
    "application/zip",
    "application/gzip",
    "application/x-gzip",
    "application/x-ndjson",  # explore stream: immediacy over bytes
    "text/event-stream",
}

# Bodies at least this large compress in a worker thread so a multi-MB
# JSON payload never blocks the event loop. 32 KB (not 128 KB):
# FileResponse streams in 64 KB chunks, so app.js used to compress
# chunk-by-chunk ON the event loop.
_THREAD_MINIMUM = 32 * 1024


def _is_excluded(content_type: str, path: str = "") -> bool:
    media = content_type.partition(";")[0].strip().lower()
    if media == "application/octet-stream" and path.endswith(".pbf"):
        return False  # glyph protobuf: compressible, see module docstring
    return media in _EXCLUDED_TYPES or media.startswith(_EXCLUDED_PREFIXES)


def _client_is_loopback(scope: dict) -> bool:
    """True for same-machine clients (and unknown/test clients, where
    the safe default is the historical gzip-off behavior)."""
    client = scope.get("client")
    host = client[0] if client else None
    if not host or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


class ConditionalGZipMiddleware:
    """ASGI gzip middleware gated by a cheap in-memory enabled check."""

    def __init__(
        self,
        app: Any,
        enabled_getter: Callable[[], bool],
        minimum_size: int = 1024,
        compresslevel: int = 1,
    ) -> None:
        self.app = app
        self.enabled_getter = enabled_getter
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or not (
            self.enabled_getter() or not _client_is_loopback(scope)
        ):
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        if "gzip" not in headers.get("accept-encoding", ""):
            await self.app(scope, receive, send)
            return

        state: dict[str, Any] = {
            "start": None,       # buffered http.response.start message
            "compressor": None,  # zlib compressor once we commit to gzip
            "passthrough": False,
            "started": False,    # start message already sent downstream
        }

        async def send_with_gzip(message: dict) -> None:
            mtype = message.get("type")
            if mtype == "http.response.start":
                resp_headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in message.get("headers", [])
                }
                if (
                    "content-encoding" in resp_headers
                    or message.get("status") == 206
                    or _is_excluded(resp_headers.get("content-type", ""), scope.get("path", ""))
                ):
                    state["passthrough"] = True
                    state["started"] = True
                    await send(message)
                else:
                    # Hold the start message until the first body chunk
                    # tells us whether the payload clears minimum_size.
                    state["start"] = message
                return
            if mtype != "http.response.body" or state["passthrough"]:
                if state["start"] is not None and not state["started"]:
                    state["started"] = True
                    await send(state["start"])
                await send(message)
                return

            body = message.get("body", b"")
            more = bool(message.get("more_body", False))
            if state["compressor"] is None and not more and len(body) < self.minimum_size:
                # Small single-chunk response: not worth compressing.
                state["started"] = True
                await send(state["start"])
                await send(message)
                return

            if state["compressor"] is None:
                state["compressor"] = zlib.compressobj(
                    self.compresslevel, zlib.DEFLATED, 16 + zlib.MAX_WBITS
                )
            compressor = state["compressor"]

            def _compress() -> bytes:
                out = compressor.compress(body)
                out += compressor.flush(
                    zlib.Z_SYNC_FLUSH if more else zlib.Z_FINISH
                )
                return out

            if len(body) >= _THREAD_MINIMUM:
                compressed = await asyncio.to_thread(_compress)
            else:
                compressed = _compress()

            if not state["started"]:
                start = state["start"]
                new_headers = [
                    (k, v)
                    for k, v in start.get("headers", [])
                    if k.decode("latin-1").lower() != "content-length"
                ]
                new_headers.append((b"content-encoding", b"gzip"))
                new_headers.append((b"vary", b"Accept-Encoding"))
                if not more:
                    new_headers.append(
                        (b"content-length", str(len(compressed)).encode())
                    )
                start = {**start, "headers": new_headers}
                state["started"] = True
                await send(start)
            await send({**message, "body": compressed})

        await self.app(scope, receive, send_with_gzip)
