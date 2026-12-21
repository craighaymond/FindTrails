from __future__ import annotations

import re
import threading

import pycountry
import reverse_geocoder as rg

_LOCK = threading.Lock()
_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_fs_name(value: str, default: str = "Unknown") -> str:
    cleaned = _INVALID_FS_CHARS.sub(" ", value or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return default
    return cleaned[:120]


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


def reverse_geocode_offline(lat: float, lon: float) -> tuple[str, str]:
    """Offline reverse geocoding returning (Country, State/Region)."""
    with _LOCK:
        # mode=1 runs in single-process mode (safe for Windows + FastAPI/uvicorn)
        results = rg.search((lat, lon), mode=1)

    if not results:
        return ("Unknown Country", "Unknown Region")

    top = results[0]
    country = sanitize_fs_name(_country_name_from_iso2(top.get("cc", "")), "Unknown Country")
    admin1 = (top.get("admin1") or "").strip()
    if not admin1:
        admin1 = (top.get("name") or "").strip()
    state = sanitize_fs_name(admin1, "Unknown Region")
    return (country, state)
