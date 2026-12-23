# FindTrails

**FindTrails** is a free, open-source local web app for finding, organizing, editing, and loading GPS hiking, biking, and backcountry trails (`.gpx`) onto your Garmin watch or phone—no subscriptions or paywalls required.

> *Human-conceived, AI-coded — built for the outdoor community.*

![FindTrails — Fat Man's Pass (Topo & Elevation Profile)](docs/screenshot.png)

![FindTrails — Flatiron / Siphon Draw, Superstition Mountains (3D Satellite Terrain)](docs/screenshot-3d-satellite.png)

## What You Can Do

- **Search 9 Open Trail Sources at Once:** Search OpenStreetMap, USGS, U.S. Forest Service (USFS), National Park Service (NPS), BLM Public Lands, RideWithGPS, and Waymarked Trails from one search bar.
- **Explore:** Zoom into any region on a 3D globe or Topo/Satellite map (with clickable trail-count cluster circles when zoomed out) and discover public trails via fast parallel grid scanning—each color-coded, numbered, filterable by trail type, and cached locally so revisiting areas is instant.
- **Interactive Maps, Weather, Public Lands & Backcountry POIs:** View trails in 2D/3D Topo and 2D/3D Satellite (with live satellite imagery dates), overlay live storm radar + 3-day trailhead weather forecast, U.S. **Public Lands boundaries** (BLM, USFS, NPS, State), and **public/free campsites & water sources** (springs, drinking water, waterfalls), plus real-time elevation & grade, Google Maps driving directions, and 1-click **Map Snapshots** (copy to clipboard, download PNG/JPG, share, or print/PDF).
- **Auto-Organized Library:** Every trail is automatically filed into `trails/<Country>/<State>/`, deduplicated, and enriched with elevation data so your Garmin gets real elevation charts and ClimbPro.
- **Non-Destructive GPX Editor:** Move points, draw new segments, trim start/end, reverse direction, convert to out-and-back, or drop waypoints—always saving as a new copy so your original download is never overwritten.
- **Multi-Format Import & Export:** Import `.gpx`, `.kml`, `.kmz`, `.geojson`, `.fit`, and `.tcx` files, and export in your preferred format (`.gpx`, `.kml`, or `.geojson`).
- **Garmin Watch Sync:** Send GPX trails straight to a plugged-in Garmin USB watch (`GARMIN/NewFiles`), import existing `.gpx`/`.fit` courses and recorded hikes (`GARMIN/Activity`) off your watch to compare or edit alongside saved routes, or use Garmin Connect / Explore wireless sync.
- **Downloads Auto-Import:** Turn on Auto-Import to automatically organize GPX files you export in your browser from any other trail site.

---

## Quick Start (Windows)

### Option 1: Standalone App Installer (Windows & macOS — No Python Required)
Download **`FindTrails-Setup.exe`** (Windows installer), **`FindTrails-Windows-Portable.zip`** (Windows portable), or **`FindTrails-macOS.dmg`** (macOS) from the GitHub **Releases** page and run it.
*(Because open-source releases aren't commercially code-signed, Windows SmartScreen may ask you to click **More info → Run anyway**, or on macOS Right-Click → Open on first launch. Your trails and settings are saved in `Documents/FindTrails/`.)*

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
