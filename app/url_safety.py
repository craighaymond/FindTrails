"""SSRF guard + size caps for user-supplied URL fetches (import-from-URL).

Only public http(s) destinations may be fetched: loopback, private,
link-local, multicast, reserved, and otherwise non-global addresses are
rejected, hostnames are resolved and *every* resulting address is checked,
and redirects are followed manually so each hop is re-validated. Bodies are
streamed with a hard byte cap.

Residual risk: DNS is resolved once for validation and again by httpx when
connecting, so a hostile authoritative server with a near-zero TTL could in
theory rebind between the two lookups (TOCTOU). Pinning the validated IP
would break TLS SNI/certificate validation for virtual-hosted trail files;
the check here stops the practical attacks (direct loopback/private URLs,
redirects into the LAN, metadata endpoints).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import httpx

# Generous caps: a 50 MB GPX is roughly half a million track points.
MAX_IMPORT_BYTES = 50 * 1024 * 1024
MAX_UPLOAD_FILE_BYTES = 50 * 1024 * 1024
MAX_UPLOAD_TOTAL_BYTES = 200 * 1024 * 1024
MAX_UPLOAD_FILES = 50
MAX_KMZ_DECOMPRESSED_BYTES = 50 * 1024 * 1024


class UnsafeUrlError(ValueError):
    """User-supplied URL points somewhere FindTrails must not fetch."""


class ResponseTooLargeError(ValueError):
    """Downloaded/uploaded body exceeded its byte cap."""


def _ip_is_public(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return bool(ip.is_global)


def validate_public_url_sync(url: str) -> str:
    """Validate scheme/host and that all resolved addresses are public."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError("Please enter a valid http(s) URL.")
    host = parsed.hostname
    if not host:
        raise UnsafeUrlError("URL has no host name.")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("URLs with embedded credentials are not allowed.")
    host_l = host.lower().rstrip(".")
    if host_l in ("localhost",) or host_l.endswith(".local") or host_l.endswith(".internal"):
        raise UnsafeUrlError(f"Refusing to fetch a local address ({host}).")
    # IP literal: check directly, no DNS.
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if not ip.is_global:
            raise UnsafeUrlError(
                f"Refusing to fetch a non-public address ({host}). "
                "Import-from-URL only works with public internet links."
            )
        return url.strip()
    # Hostname: resolve and require every address to be public.
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise UnsafeUrlError(f"Could not resolve host '{host}': {exc}") from exc
    addrs = {info[4][0] for info in infos}
    if not addrs:
        raise UnsafeUrlError(f"Could not resolve host '{host}'.")
    for addr in addrs:
        if not _ip_is_public(addr):
            raise UnsafeUrlError(
                f"Refusing to fetch '{host}' because it resolves to a non-public "
                f"address ({addr}). Import-from-URL only works with public internet links."
            )
    return url.strip()


async def validate_public_url(url: str) -> str:
    return await asyncio.to_thread(validate_public_url_sync, url)


async def fetch_public_url_capped(
    url: str,
    *,
    max_bytes: int = MAX_IMPORT_BYTES,
    headers: dict[str, str] | None = None,
    timeout: float = 25.0,
    max_redirects: int = 5,
) -> tuple[bytes, str]:
    """GET a public URL with per-redirect SSRF checks and a streamed cap.

    Returns (body, final_url).
    """
    current = await validate_public_url(url)
    async with httpx.AsyncClient(
        headers=headers or {}, timeout=timeout, follow_redirects=False
    ) as client:
        for _ in range(max_redirects + 1):
            async with client.stream("GET", current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        resp.raise_for_status()
                    current = await validate_public_url(urljoin(current, location))
                    continue
                resp.raise_for_status()
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise ResponseTooLargeError(
                        f"Download is too large ({int(declared) / 1e6:.0f} MB; "
                        f"limit is {max_bytes // (1024 * 1024)} MB)."
                    )
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ResponseTooLargeError(
                            f"Download exceeded the {max_bytes // (1024 * 1024)} MB limit "
                            "for imported trail files."
                        )
                    chunks.append(chunk)
                return b"".join(chunks), current
    raise UnsafeUrlError("Too many redirects while downloading that URL.")
