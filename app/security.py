"""Local API trust boundary: per-install token, Host/Origin checks, secret redaction.

Threat model: FindTrails is a local app, but its HTTP API can delete trails,
read API keys / OAuth tokens, shut the app down, and trigger updates. Binding
to loopback alone does not stop a malicious web page (simple cross-origin
POSTs, DNS rebinding) or another local process/user from calling it.

Design:
- A random per-install token is persisted in the app data dir (mode 0600
  where the OS supports it). ``run.py`` opens the browser at
  ``/#ft_token=<token>``; the frontend exchanges it once via
  ``POST /api/auth/bootstrap`` for an HttpOnly, SameSite=Lax cookie and then
  strips the fragment from the URL. The token is never served to an
  unauthenticated requester, so merely fetching ``/`` does not grant access.
- Every ``/api/*`` route requires the cookie or an
  ``Authorization: Bearer`` / ``X-FindTrails-Token`` header, except
  ``GET /api/health`` (liveness only, used by the launcher to detect an
  already-running instance), the bootstrap endpoint itself, and the Strava
  OAuth callback (protected by a one-time ``state`` nonce instead, because
  Strava redirects the browser cross-site).
- Host must be a loopback name, an IP literal, or an explicitly allowlisted
  hostname (``FINDTRAILS_ALLOWED_HOSTS``). This blocks DNS-rebinding domains.
- State-changing requests with an Origin/Referer must be same-origin, and
  ``Sec-Fetch-Site: cross-site`` is rejected outright.
- Settings secrets are never returned by the API: they are replaced with a
  masked sentinel plus a ``<field>_set`` boolean. On update, the sentinel
  means "keep the stored value", an empty string means "clear it", and any
  other value replaces it.
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import re
import secrets
import threading
from typing import Any
from urllib.parse import urlparse

from app.config import DATA_DIR, AppSettings

TOKEN_COOKIE = "findtrails_token"
TOKEN_FILE = DATA_DIR / "api_token.txt"
MASKED_SECRET = "__FINDTRAILS_SAVED_SECRET__"

# Settings fields that must never leave the server.
SECRET_FIELDS = (
    "brave_api_key",
    "google_api_key",
    "youtube_api_key",
    "strava_client_secret",
    "strava_access_token",
    "strava_refresh_token",
)
# Secrets the user types into Settings (clearable/replaceable via the UI).
USER_SECRET_FIELDS = (
    "brave_api_key",
    "google_api_key",
    "youtube_api_key",
    "strava_client_secret",
)

_token_lock = threading.Lock()
_cached_token: str | None = None


def get_or_create_token() -> str:
    """Return the per-install API token, creating and persisting it once."""
    global _cached_token
    env_token = os.environ.get("FINDTRAILS_API_TOKEN", "").strip()
    if env_token:
        return env_token
    with _token_lock:
        if _cached_token:
            return _cached_token
        try:
            existing = TOKEN_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            existing = ""
        if len(existing) >= 32:
            _cached_token = existing
            return existing
        token = secrets.token_urlsafe(32)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = TOKEN_FILE.with_suffix(".tmp")
        tmp.write_text(token + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(TOKEN_FILE)
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except OSError:
            pass
        _cached_token = token
        return token


def token_matches(candidate: str | None) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate.strip(), get_or_create_token())


def public_settings(settings: AppSettings) -> dict[str, Any]:
    """Settings dict safe to return from the API (secrets masked)."""
    data = settings.model_dump()
    for field in SECRET_FIELDS:
        value = str(data.get(field) or "")
        data[field] = MASKED_SECRET if value else ""
        data[f"{field}_set"] = bool(value)
    return data


def merge_settings_update(current: AppSettings, incoming: AppSettings) -> AppSettings:
    """Resolve masked secrets in a settings update against stored values.

    Sentinel -> keep stored; empty -> clear (user-typed secrets);
    anything else -> replace. OAuth tokens are managed by the Strava flow,
    not the settings form, so they are always preserved unless the Strava
    client identity changed (then the old tokens are invalid and cleared).
    """
    merged = incoming.model_copy(deep=True)
    for field in USER_SECRET_FIELDS:
        if getattr(merged, field) == MASKED_SECRET:
            setattr(merged, field, getattr(current, field))
    client_changed = (
        merged.strava_client_id != current.strava_client_id
        or merged.strava_client_secret != current.strava_client_secret
    )
    if client_changed:
        merged.strava_access_token = ""
        merged.strava_refresh_token = ""
        merged.strava_token_expires_at = 0
        merged.strava_athlete_id = 0
        merged.strava_athlete_name = ""
    else:
        merged.strava_access_token = current.strava_access_token
        merged.strava_refresh_token = current.strava_refresh_token
        merged.strava_token_expires_at = current.strava_token_expires_at
        merged.strava_athlete_id = current.strava_athlete_id
        merged.strava_athlete_name = current.strava_athlete_name
    return merged


_LOOPBACK_NAMES = {"localhost", "ip6-localhost"}


def _allowed_hostnames() -> set[str]:
    raw = os.environ.get("FINDTRAILS_ALLOWED_HOSTS", "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def host_is_allowed(host_header: str | None) -> bool:
    """True for loopback names, IP literals, and allowlisted hostnames.

    An IP-literal Host cannot be a DNS-rebinding domain, so LAN access via
    ``http://192.168.1.20:8765`` (with the token) keeps working, while
    ``Host: evil.example`` is rejected.
    """
    if not host_header:
        return False
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:8765
        host = host[1:].split("]", 1)[0]
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    if host in _LOOPBACK_NAMES or host in _allowed_hostnames():
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def origin_is_same_site(origin: str | None, referer: str | None, host_header: str | None) -> bool:
    """For state-changing requests: Origin/Referer, if present, must match Host."""
    candidate = origin or referer
    if not candidate:
        return True  # Non-browser client; the token is the auth.
    if candidate.strip().lower() == "null":
        return False
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    return parsed.netloc.lower() == (host_header or "").strip().lower()


_XML_ENTITY_RE = re.compile(r"<!\s*ENTITY\b", re.IGNORECASE)
_XML_EXTERNAL_DTD_RE = re.compile(
    r"<!\s*DOCTYPE\b[^>\[]*\b(?:SYSTEM|PUBLIC)\b", re.IGNORECASE
)
_XML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_XML_CDATA_RE = re.compile(r"<!\[CDATA\[.*?\]\]>", re.DOTALL)
_XML_ENCODING_RE = re.compile(
    rb"<\?xml[^>]*?encoding\s*=\s*['\"]([A-Za-z0-9._-]+)['\"]", re.IGNORECASE
)


def _decode_xml_for_scan(payload: bytes | str) -> str:
    """Decode XML bytes per BOM / declaration so the entity scan sees the
    same text the parser will (a UTF-16 ENTITY payload must not slip past
    a byte regex, and benign UTF-8 DOCTYPEs must not false-positive)."""
    if isinstance(payload, str):
        return payload
    raw = payload
    for bom, codec in (
        (b"\xff\xfe\x00\x00", "utf-32"),
        (b"\x00\x00\xfe\xff", "utf-32"),
        (b"\xff\xfe", "utf-16"),
        (b"\xfe\xff", "utf-16"),
        (b"\xef\xbb\xbf", "utf-8-sig"),
    ):
        if raw.startswith(bom):
            return raw.decode(codec, errors="ignore")
    # No BOM: sniff UTF-16/32 by null-byte pattern of the "<" opener.
    if raw.startswith(b"<\x00\x00\x00"):
        return raw.decode("utf-32-le", errors="ignore")
    if raw.startswith(b"\x00\x00\x00<"):
        return raw.decode("utf-32-be", errors="ignore")
    if raw.startswith(b"<\x00"):
        return raw.decode("utf-16-le", errors="ignore")
    if raw.startswith(b"\x00<"):
        return raw.decode("utf-16-be", errors="ignore")
    m = _XML_ENCODING_RE.search(raw[:256])
    if m:
        try:
            return raw.decode(m.group(1).decode("ascii"), errors="ignore")
        except (LookupError, UnicodeDecodeError):
            pass
    return raw.decode("utf-8", errors="ignore")


def reject_xml_entities(payload: bytes | str) -> None:
    """Reject XML ENTITY / external-DTD declarations (XML bomb / XXE).

    A benign DOCTYPE with no entities and no external reference is fine —
    several GPX/KML exporters emit one — as is the literal text inside
    comments/CDATA.
    """
    text = _decode_xml_for_scan(payload)
    text = _XML_COMMENT_RE.sub("", text)
    text = _XML_CDATA_RE.sub("", text)
    if _XML_ENTITY_RE.search(text) or _XML_EXTERNAL_DTD_RE.search(text):
        raise ValueError("XML ENTITY/external DTD declarations are not allowed.")
