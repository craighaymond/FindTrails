from __future__ import annotations

import re
import threading
from typing import Any

# reverse_geocoder pulls in scipy/numpy (~0.6s of import time) and
# pycountry is only needed for non-override country codes, so both are
# imported lazily on first use. The startup warmup thread pays the cost
# off the boot path; sanitize_fs_name below stays importable for free.
_LOCK = threading.Lock()
_IMPORT_LOCK = threading.Lock()
_rg: Any = None
_pycountry: Any = None
_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# Windows reserved device names: invalid as a filename stem with ANY
# extension (e.g. "CON.gpx" cannot be created on Windows).
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _reverse_geocoder() -> Any:
    global _rg
    if _rg is None:
        with _IMPORT_LOCK:
            if _rg is None:
                import reverse_geocoder as rg

                _rg = rg
    return _rg


def _pycountry_module() -> Any:
    global _pycountry
    if _pycountry is None:
        with _IMPORT_LOCK:
            if _pycountry is None:
                import pycountry

                _pycountry = pycountry
    return _pycountry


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
        country = _pycountry_module().countries.get(alpha_2=code)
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
    rg = _reverse_geocoder()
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
    rg = _reverse_geocoder()
    with _LOCK:
        results = rg.search(coords, mode=1)
    if not results or len(results) != len(coords):
        return [("Unknown Country", "Unknown Region")] * len(coords)
    return [_format_rg_item(item) for item in results]


def warm_up_geocoder() -> None:
    """Pre-load the 150k-city KD-Tree in a background thread at server startup.

    Also pays the lazy reverse_geocoder/scipy import cost there instead
    of on the boot path or the first user search."""
    try:
        reverse_geocode_offline(33.46, -111.48)
    except Exception:
        pass
