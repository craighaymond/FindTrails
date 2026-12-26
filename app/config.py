from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

_SETTINGS_LOCK = threading.Lock()

IS_FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
PROJECT_ROOT = Path(__file__).resolve().parent.parent

if IS_FROZEN:
    # Store user trails and DB in writable Documents\FindTrails when installed in Program Files
    USER_APP_ROOT = Path.home() / "Documents" / "FindTrails"
else:
    USER_APP_ROOT = PROJECT_ROOT

DATA_DIR = USER_APP_ROOT / "data"
DEFAULT_TRAILS_DIR = USER_APP_ROOT / "trails"
SETTINGS_FILE = DATA_DIR / "settings.json"
DB_PATH = DATA_DIR / "library.db"


class AppSettings(BaseModel):
    trails_dir: str = Field(default_factory=lambda: str(DEFAULT_TRAILS_DIR))
    watch_enabled: bool = False
    watch_dir: str = Field(default_factory=lambda: str(Path.home() / "Downloads"))
    watch_action: Literal["copy", "move"] = "copy"
    polite_min_delay: float = Field(default=2.5, ge=0.5, le=60.0)
    polite_max_delay: float = Field(default=6.0, ge=1.0, le=120.0)
    spatial_dedup_distance_m: float = Field(default=150.0, ge=10.0, le=5000.0)
    spatial_dedup_length_pct: float = Field(default=0.08, ge=0.01, le=0.5)
    max_prefetch_results: int = Field(default=250, ge=10, le=1000)
    # Passive basemap tile cache (permitted sources only; Esri satellite
    # and RainViewer radar are never persistently cached)
    tile_cache_enabled: bool = True
    tile_cache_max_mb: int = Field(default=500, ge=10, le=10240)
    # Gzip response compression. Off by default: on this computer
    # (localhost) bytes are free and compression is pure CPU cost. Turn
    # on only when accessing FindTrails over a slow network/LAN from
    # another device (e.g. --host 0.0.0.0).
    gzip_enabled: bool = False
    brave_api_key: str = ""
    google_api_key: str = ""
    google_cx: str = ""
    youtube_api_key: str = ""
    # Sticky user preferences persisted across runs
    preferred_export_format: Literal["gpx", "kml", "geojson"] = "gpx"
    # Device course-count limit override (0 = auto-detect by model;
    # see app/device_courses.py for the researched table).
    device_course_limit_override: int = Field(default=0, ge=0, le=10000)
    default_basemap: Literal["topo", "satellite", "osm"] = "topo"
    default_group_by: Literal["location", "source", "none"] = "location"
    hide_downloaded_default: bool = True
    # Activity-aware trail duration estimates (Hiking defaults to Naismith's Rule)
    hike_pace_mph: float = Field(default=3.0, ge=0.5, le=10.0)
    hike_climb_ft_per_hr: float = Field(default=2000.0, ge=200.0, le=10000.0)
    bike_pace_mph: float = Field(default=8.0, ge=1.0, le=30.0)
    bike_climb_ft_per_hr: float = Field(default=3000.0, ge=300.0, le=20000.0)
    horse_pace_mph: float = Field(default=4.0, ge=1.0, le=15.0)
    ohv_pace_mph: float = Field(default=12.0, ge=1.0, le=50.0)
    ski_pace_mph: float = Field(default=4.5, ge=0.5, le=20.0)
    # Optional Strava OAuth (personal API app from strava.com/settings/api)
    strava_client_id: str = ""
    strava_client_secret: str = ""
    strava_access_token: str = ""
    strava_refresh_token: str = ""
    strava_token_expires_at: int = 0
    strava_athlete_id: int = 0
    strava_athlete_name: str = ""


def ensure_directories(settings: AppSettings | None = None) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    trails_path = Path(settings.trails_dir) if settings else DEFAULT_TRAILS_DIR
    trails_path.mkdir(parents=True, exist_ok=True)


_SETTINGS_LOAD_WARNING = ""
# Parsed-settings cache keyed by (path, mtime_ns, size): load_settings()
# is called on hot paths (every /api/summary refresh) and re-reading +
# re-validating the file each time is pure overhead. Only successful
# parses are cached (corrupt files keep warning/backing up per load,
# exactly as before); callers get a deep copy so mutating a returned
# settings object can never poison the cache. save_settings refreshes
# the entry; an external edit changes mtime/size and reloads.
_SETTINGS_CACHE: tuple[tuple[str, int, int], AppSettings] | None = None


def _settings_cache_key() -> tuple[str, int, int] | None:
    try:
        st = SETTINGS_FILE.stat()
    except OSError:
        return None
    return (str(SETTINGS_FILE), st.st_mtime_ns, st.st_size)

def settings_load_warning() -> str:
    """Non-empty when the last load fell back to defaults (corrupt file)."""
    return _SETTINGS_LOAD_WARNING


def load_settings() -> AppSettings:
    global _SETTINGS_LOAD_WARNING, _SETTINGS_CACHE
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _SETTINGS_LOCK:
        cache_key = _settings_cache_key()
        if cache_key is not None and _SETTINGS_CACHE is not None \
                and _SETTINGS_CACHE[0] == cache_key:
            settings = _SETTINGS_CACHE[1].model_copy(deep=True)
            _SETTINGS_LOAD_WARNING = ""
            ensure_directories(settings)
            return settings
        if SETTINGS_FILE.exists():
            try:
                raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                settings = AppSettings(**raw)
                _SETTINGS_LOAD_WARNING = ""
                if cache_key is not None:
                    _SETTINGS_CACHE = (cache_key, settings.model_copy(deep=True))
            except Exception:
                # Keep the LATEST corrupt copy (rotate: overwrite), and
                # surface a warning — silently loading defaults makes
                # saved secrets/keys look vanished with no explanation.
                corrupt_bak = SETTINGS_FILE.with_suffix(".json.corrupt")
                try:
                    shutil.copy2(SETTINGS_FILE, corrupt_bak)
                except OSError:
                    pass
                _SETTINGS_LOAD_WARNING = (
                    "Settings file was corrupt and defaults were loaded. "
                    f"Your previous settings are backed up at {corrupt_bak} — "
                    "re-enter any API keys/tokens, or restore that file."
                )
                settings = AppSettings()
        else:
            settings = AppSettings()
            _write_settings_atomic(settings)
            written_key = _settings_cache_key()
            if written_key is not None:
                _SETTINGS_CACHE = (written_key, settings.model_copy(deep=True))
    ensure_directories(settings)
    return settings


def _write_settings_atomic(settings: AppSettings) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = settings.model_dump_json(indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(DATA_DIR), prefix="settings.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, SETTINGS_FILE)
        try:
            os.chmod(SETTINGS_FILE, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_settings(settings: AppSettings) -> AppSettings:
    if settings.polite_max_delay < settings.polite_min_delay:
        settings.polite_max_delay = settings.polite_min_delay + 1.0
    global _SETTINGS_LOAD_WARNING, _SETTINGS_CACHE
    with _SETTINGS_LOCK:
        _write_settings_atomic(settings)
        written_key = _settings_cache_key()
        _SETTINGS_CACHE = (
            (written_key, settings.model_copy(deep=True))
            if written_key is not None else None
        )
    _SETTINGS_LOAD_WARNING = ""
    ensure_directories(settings)
    return settings
