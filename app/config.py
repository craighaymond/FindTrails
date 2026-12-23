from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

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


def load_settings() -> AppSettings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if SETTINGS_FILE.exists():
        try:
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            settings = AppSettings(**raw)
        except Exception:
            settings = AppSettings()
    else:
        settings = AppSettings()
        save_settings(settings)
    ensure_directories(settings)
    return settings


def save_settings(settings: AppSettings) -> AppSettings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if settings.polite_max_delay < settings.polite_min_delay:
        settings.polite_max_delay = settings.polite_min_delay + 1.0
    SETTINGS_FILE.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
    ensure_directories(settings)
    return settings
