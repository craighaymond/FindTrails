from __future__ import annotations

import re
import threading

import pycountry
import reverse_geocoder as rg

_LOCK = threading.Lock()
_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Windows reserved device names: invalid as a filename stem with ANY
# extension (e.g. "CON.gpx" cannot be created on Windows).
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def sanitize_fs_name(value: str, default: str = "Unknown") -> str:
    cleaned = _INVALID_FS_CHARS.sub(" ", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return default
    cleaned = cleaned[:120].strip(" .")
    if not cleaned:
        return default
    stem, dot, rest = cleaned.partition(".")
    if stem.upper() in _WINDOWS_RESERVED:
        cleaned = stem + "_" + dot + rest
    return cleaned


def _country_name_from_iso2(code: str) -> str:
    if not code:
        return "Unknown Country"
    code = code.upper().strip()
    overrides = {
        "US": "United States",
        "GB": "United Kingdom",
        "CZ": "Czechia",
        "KR": "South Korea",
        "TW": "Taiwan",
        "VN": "Vietnam",
        "RU": "Russia",
        "BO": "Bolivia",
        "TZ": "Tanzania",
        "VE": "Venezuela",
    }
    if code in overrides:
        return overrides[code]
    try:
        country = pycountry.countries.get(alpha_2=code)
        if country:
            return getattr(country, "common_name", None) or country.name
    except Exception:
        pass
    return code


def _format_rg_item(top: dict) -> tuple[str, str]:
    country = sanitize_fs_name(_country_name_from_iso2(top.get("cc", "")), "Unknown Country")
    admin1 = (top.get("admin1") or "").strip()
    if not admin1:
        admin1 = (top.get("name") or "").strip()
    state = sanitize_fs_name(admin1, "Unknown Region")
    return (country, state)


def reverse_geocode_offline(lat: float, lon: float) -> tuple[str, str]:
    """Offline reverse geocoding returning (Country, State/Region)."""
    with _LOCK:
        # mode=1 runs in single-process mode (safe for Windows + FastAPI/uvicorn)
        results = rg.search((lat, lon), mode=1)

    if not results:
        return ("Unknown Country", "Unknown Region")
    return _format_rg_item(results[0])


def reverse_geocode_batch(coords: list[tuple[float, float]]) -> list[tuple[str, str]]:
    """Vectorized offline KD-Tree batch lookup (15-30x faster than calling per-point in a loop)."""
    if not coords:
        return []
    with _LOCK:
        results = rg.search(coords, mode=1)
    if not results or len(results) != len(coords):
        return [("Unknown Country", "Unknown Region")] * len(coords)
    return [_format_rg_item(item) for item in results]


def warm_up_geocoder() -> None:
    """Pre-load the 150k-city KD-Tree in a background thread at server startup."""
    try:
        reverse_geocode_offline(33.46, -111.48)
    except Exception:
        pass
