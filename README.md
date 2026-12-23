# FindTrails

**FindTrails** is a free, open-source local web app for finding, organizing, editing, and loading GPS hiking, mountain biking, 4WD/off-road, horseback, skiing, and backcountry trails (`.gpx`, `.fit`, `.kml`, `.geojson`) onto your Garmin watch, bike computer, handheld GPS, or phone—no subscriptions or paywalls required.

> *Human-conceived, AI-coded — built for the outdoor community.*

![FindTrails — Fat Man's Pass (Topo & Elevation Profile)](docs/screenshot.png)

![FindTrails — Flatiron / Siphon Draw, Superstition Mountains (3D Satellite Terrain)](docs/screenshot-3d-satellite.png)

## What You Can Do

- **Search Open Trail Sources:** Search OpenStreetMap, USGS, USFS, NPS, BLM, RideWithGPS, and Waymarked Trails from one search bar.
- **Explore:** Zoom into any region on a 3D globe or Topo/Satellite map to discover public trails, filter by trail type, and cache areas locally.
- **Interactive 2D/3D Maps & Overlays:** Switch between Topo and Satellite terrain, toggle live weather radar, U.S. Public Lands boundaries, campsites & water sources, view elevation profiles, get driving directions, and take map snapshots.
- **Auto-Organized Library:** Trails are automatically filed into `trails/<Country>/<State>/`, deduplicated, and enriched with elevation data.
- **Non-Destructive GPX Editor:** Edit routes, draw segments, trim, reverse, or add waypoints—always saved as a new copy so your original file stays untouched.
- **Multi-Format & Garmin Sync:** Import/export `.gpx`, `.kml`, `.kmz`, `.geojson`, `.fit`, and `.tcx`, send routes straight to a USB Garmin watch, or auto-import GPX downloads from your browser.

---

## Quick Start

### Option 1: Standalone App Installer (Windows & macOS — No Python Required)
Download **`FindTrails-Setup.exe`** (Windows installer), **`FindTrails-Windows-Portable.zip`** (Windows portable), or **`FindTrails-macOS.dmg`** (macOS) from the GitHub [**Releases**](https://github.com/craighaymond/FindTrails/releases/latest) page and run it.
*(Because open-source releases aren't commercially code-signed, Windows SmartScreen may ask you to click **More info → Run anyway**. On macOS, after dragging `FindTrails.app` to Applications, open **System Settings → Privacy & Security → Open Anyway** or run `xattr -cr /Applications/FindTrails.app` in Terminal once. Your trails and settings are saved in `Documents/FindTrails/`.)*

### Option 2: Run from Source (Windows)
**Requirements:** Python 3.10+

1. **Clone the repository:**
   ```powershell
   git clone https://github.com/craighaymond/FindTrails.git
   cd FindTrails
   ```
2. **Create a virtual environment and install dependencies:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip install -r requirements.txt
   ```
3. **Launch FindTrails:**
   Double-click **`start_findtrails.bat`**, or run:
   ```powershell
   .\.venv\Scripts\python.exe run.py
   ```
   FindTrails will automatically pick a free local port and open in your web browser.

### macOS / Linux
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run.py
```

---

## Optional API Keys (Not Required)

FindTrails works out of the box with **zero API keys**. If you want to expand **Trail Ideas** or web trail links, you can optionally add free API keys in **Settings**:
- **Brave Search API** (free tier: 2,000 searches/month) or **Google Custom Search API**
- **YouTube Data API v3** (free tier for recent hike/MTB condition videos)

---

## Support

FindTrails is an open-source side project built for fun and shared freely—zero expectation of sponsorship. If it saved you some time or made planning a trip a little easier, feel free to star the repo or leave a note in the optional **[digital tip jar on GitHub Sponsors](https://github.com/sponsors/craighaymond)**. Thanks for checking it out!

---

## License

Licensed under the [MIT License](LICENSE).

## Disclaimer

Trail routes, distances, elevations, and access information come from third-party public sources and are **not guaranteed** to be accurate, current, or safe. Always verify official park/forest conditions, carry backup navigation, and recreate at your own risk.
