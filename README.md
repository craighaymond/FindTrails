# OpenTrails

A free, open-source local web application for discovering, bulk-downloading, deduplicating, organizing, editing, visualizing, and transferring GPX trails for Garmin Fenix and other GPS devices.

## Key Features

- **Search All Sources (9 Built-In Open Trail Sources):**
  - OpenStreetMap — Park & Area Trails
  - USGS — National Digital Trails (Federal, State, and Local US trails)
  - U.S. Forest Service — National Forest Trails (US)
  - National Park Service — Official Trails (US)
  - BLM — Bureau of Land Management Public Lands (US)
  - RideWithGPS — Public Routes
  - Waymarked Trails — Hiking, MTB, and Cycling (OpenStreetMap)
- **Optional Web Trail Search API:** Add a free **Brave Search API** or **Google Custom Search API** key in Settings to get direct clickable links to HikeArizona, AllTrails, Peakbagger, CalTopo, and local hiking blogs right inside Discover (with one-click Import for `.gpx`, CalTopo, and RideWithGPS links).
- **Rich Discover & Bulk Download UI:**
  - Collapsible grouped results (**Group by Source / Location / Flat**), clickable source chips, **Search within results**, **Quick-Filter chips** (`Loop`, `< 5 mi`, `Hard`, `Bike`, `Dogs OK`, etc.), **Select All / Unselect All**, and **Download Selected** with automatic pacing delays.
  - **Pre-download `🗺 Map` Preview** with interactive **Elevation Profile Chart** + **Start/End pins** + **Est. Hike Time** + **Driving Directions** to the trailhead.
  - **Split-Screen Results Map** showing clickable pins for every search result.
- **Hybrid Browser Support:**
  - **Downloads Folder Watcher** (one-click toggle in header) automatically ingests `.gpx` files exported from AllTrails, CalTopo, Peakbagger, Wikiloc, Mapy.cz, HikeArizona, or gpx.studio.
  - **Import from URL** for direct `.gpx`, CalTopo shared maps (`caltopo.com/m/...`), and RideWithGPS URLs.
- **Automatic Organization, Hybrid Elevation & Deduplication:**
  - Offline reverse geocoding files every trail into `trails/<Country>/<State>/<Trail Name>.gpx`.
  - Automatic **Open-Meteo Copernicus DEM elevation enrichment** injects real `<ele>` data into 2D GPX files so Garmin Fenix gets accurate elevation charts and ClimbPro.
  - Exact SHA-256 + spatial route deduplication, and bounded multi-threaded batch scanning/enrichment.
- **My Trails & Interactive 3D Map:**
  - Spin/zoom **3D Globe** → **Topo / Satellite / Streets** with **3D Mountain Terrain**, **Box Zoom** (`⬚ Box Zoom` or `Shift+Drag`), hover tooltips, interactive elevation chart with live map dot, personal star ratings, and **Send to Device** (Garmin Fenix USB auto-detect + Garmin Connect / Explore / Phone / Apple Watch).

## Quick Start

Double-click **`start_opentrails.bat`** (automatically picks a free port and never collides with other apps), or run:

```powershell
.\.venv\Scripts\python.exe run.py
```
