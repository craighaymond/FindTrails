# FindTrails

**FindTrails** is a free, open-source local web app for finding, organizing, editing, and loading GPS hiking, mountain biking, 4WD/off-road, horseback, skiing, and backcountry trails (`.gpx`, `.fit`, `.kml`, `.geojson`) onto your Garmin watch, bike computer, handheld GPS, or phone—no subscriptions or paywalls required.

> *Human-conceived, AI-coded — built for the outdoor community.*

> **Worried about running an unsigned app? Fair enough.** I would be too.
> GitHub scans the code with [CodeQL](https://github.com/craighaymond/FindTrails/security),
> Dependabot watches the dependencies for known problems, and secret
> scanning is turned on. Each [release](https://github.com/craighaymond/FindTrails/releases)
> lists a SHA-256 hash for every file, and [SECURITY.md](SECURITY.md)
> has VirusTotal links for the downloads. The source code is all here
> if you want to look it over yourself first.

![FindTrails — Fat Man's Pass (Topo & Elevation Profile)](docs/screenshot.png)

![FindTrails — Flatiron / Siphon Draw, Superstition Mountains (3D Satellite Terrain)](docs/screenshot-3d-satellite.png)

## What You Can Do

- **Search Open Trail Sources:** Search OpenStreetMap, USGS, USFS, NPS, BLM, RideWithGPS, and Waymarked Trails from one search bar.
- **Explore:** Zoom into any region on a 3D globe or Topo/Satellite map to discover public trails, filter by trail type and difficulty (● Green/Easy, ■ Blue/Moderate, ◆ Black/Hard, ◆◆ Double Black, plus Unknown for untagged trails — also in Trail Search), and cache areas locally. A 🌐 button on trail rows, popups, previews, and elevation drawers opens a Google search for that trail in a new tab.
- **Interactive 2D/3D Maps & Overlays:** Switch between Topo and Satellite terrain, toggle live weather radar, U.S. Public Lands boundaries, campsites & water sources, view elevation profiles, get driving directions, and take map snapshots.
- **Auto-Organized Library:** Trails are automatically filed into `trails/<Country>/<State>/`, deduplicated, and enriched with elevation data. Difficulty and activity type from Explore/Trail Search are kept when a trail is saved and shown in My Trails (rows, map popup, elevation drawer) and filterable there with the same difficulty chips as Explore/Trail Search; trails imported from files or a device have no difficulty source and stay blank.
- **Non-Destructive GPX Editor:** Undo/redo, drag/insert/delete vertices (snap to line), segment split/merge/reverse/close-loop/reorder, per-segment + global trim with distance/time readouts, freehand draw with simplify tolerance, waypoint popover editing, live distance/elevation/delta stats—always saved as a new copy so your original file stays untouched. Heart rate, waypoint elevation/description, track name/description, and multi-track structure are preserved; anything that cannot be carried over is disclosed in the editor. Reverse/Out & Back re-stamp timestamps monotonically.
- **Share Menu:** From a trail, trip, or snapshot, use **Share…** for the system share sheet (where the browser supports file sharing), **Copy file(s)** to put real file references on the clipboard for pasting into Messages/Mail (macOS/Windows), **Reveal in Finder/Explorer**, or **Download**. Trip shares copy every trail file (date-prefixed) at once. **Share link + QR…** uploads the GPX (trips as one .zip) to a free no-account host (Litterbox, 1–72 hour expiry; Gofile fallback) after an explicit consent prompt, and shows a download link + locally generated QR code with Copy link / Copy QR image / Text it (Messages on macOS, Phone Link on Windows). Anyone with the link can download until it expires.
- **Strava Starred → Garmin:** The Strava dialog lists saved Routes (★ when starred), **★ Starred Segments** with PR/effort info, and Activities. **→ Garmin** on a segment/route sends it straight to a plugged-in watch as a course with turn cues rebuilt from the geometry (Left/Right/Summit/Valley/Water course points) — no library import required. The same **Include turn cues** option (on by default) applies to any My Trails trail or trip sent to a Garmin.
- **Device Courses & Capacity:** **⌚ Device Courses…** (in Garmin Watch Sync) lists the courses actually on your watch with name/date/distance, matched against My Trails, with a capacity meter against its course limit — most Garmin watches (incl. fēnix 6 Pro) store **100 courses** ([Garmin Support](https://support.garmin.com/en-US?faq=nX12YoAcTe3riUNJU2GBP8)); smaller known limits (fēnix 5: 50 routes, Edge 130: 15, Edge 130 Plus: 30) are built in, unknown models say so, and you can set your own limit. Sends warn *before* they would exceed the limit (offload first, or explicitly send anyway). Select courses — or one-click the suggested stale ones (already in My Trails, duplicates on the device, over 6 months old) — and **Offload** backs each up on this computer (`data/device-backups/…/*.bak`), imports it into My Trails deduped, verifies that copy, and only then deletes it from the watch, after your confirmation. Turn cues are capped at 50 course points, the watch limit ([Garmin Support](https://support.garmin.com/en-MY/?faq=aisqGZTLwH5LvbExSdO6L6)).
- **Multi-Format & Garmin Sync:** Import/export `.gpx`, `.kml`, `.kmz`, `.geojson`, `.fit`, and `.tcx`, send routes straight to a USB Garmin watch, or auto-import GPX downloads from your browser.

---

## Quick Start

### Option 1: Standalone App Installer (Windows & macOS — No Python Required)
Download the latest release from the GitHub [**Releases**](https://github.com/craighaymond/FindTrails/releases/latest) page. Your trails and settings are saved in `Documents/FindTrails/`.

Because FindTrails is a free, open-source app without a paid Apple/Microsoft developer certificate, your computer will show a one-time security warning on first launch:

- **Windows:** Download **`FindTrails-Setup.exe`** (installer) or **`FindTrails-Windows-Portable.zip`** (portable). If Windows SmartScreen appears, click **More info → Run anyway**.
- **macOS:** Download **`FindTrails-macOS.dmg`**, open it, and drag **FindTrails** into your **Applications** folder. Then allow it once:
  1. Open **FindTrails** from **Applications** once — macOS will block it with a warning. Click **Done** *(avoid clicking the blue **Move to Trash** button)*.
  2. Open **Apple menu () → System Settings → Privacy & Security**.
  3. **Scroll down to the Security section** (under *Allow applications from*). You'll see `"FindTrails" was blocked to protect your Mac` — click **Open Anyway**.
     > **Tip:** Do **not** use *System & App Protection Override* higher up in Privacy & Security — FindTrails never needs full-Mac/data override permissions.
  4. In the confirmation popup (`Open "FindTrails"?`), click **Open Anyway** *(not Move to Trash)* and enter your Mac password or Touch ID.
  5. That's it! macOS remembers your choice, so FindTrails will open normally from now on.
  *(Terminal alternative for advanced users: run `xattr -cr /Applications/FindTrails.app` once.)*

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

## Security Notes

FindTrails runs a local web server. Its API requires a per-install access
token: the launcher opens your browser with a one-time token link, which is
exchanged for a cookie and removed from the address bar. If a browser tab
ever says "Unauthorized", just relaunch FindTrails to get a fresh link.
API keys and Strava tokens saved in Settings are never sent back to the
browser (fields show as "Saved"; type to replace, clear to remove).
Binding with `--host 0.0.0.0` still requires the token, but only open the
token link on devices you trust. If you use FindTrails that way over a
slow network/LAN from another device, Settings has an optional
"Compress responses (gzip)" toggle; it is off by default because on
this computer compression just costs CPU. Map geometry is viewport-scoped
at street zoom (nearest 1,000 trails in view, with a notice if more exist),
so large libraries stay fast to pan and zoom.

Trail-file safety: GPX auto-fix and elevation enrichment validate the new
file before replacing anything and keep a `.bak` copy of the original next
to it; the background health checker only reports issues, it never rewrites
files on its own. Device sync only reads/writes detected Garmin devices or
a custom folder you typed and scanned in the device dialog, and a
same-named file on the device is backed up instead of silently overwritten
(the newest 3 backups per file are kept on the device).
Import-from-URL only fetches public internet addresses (no loopback/LAN
links) and trail imports are capped at 50 MB per file. In-app updates are
verified against GitHub's published SHA-256 checksum before anything runs;
if no checksum is published, FindTrails asks you to download manually.

## Accessibility & Keyboard

Dialogs behave like real dialogs (focus moves in, Tab stays inside,
Escape closes, focus returns to the button that opened them). Trail lists
are keyboard-operable: Tab to a row, use ↑/↓ to move between rows, and
Enter/Space to select. If the bundled map library can't load,
the library, search, and downloads still work and the map area explains
what happened instead of hanging. A brief server hiccup shows a
"Reconnecting…" banner rather than declaring the app closed.

## Trail Data Notes

Trail distance is horizontal (2D) distance, matching other trail tools;
elevation gain/loss uses one smoothed computation everywhere, so the
library and the elevation profile always agree. Duplicate detection
compares the actual route shape, not just endpoints — two different
trails sharing a trailhead both import, and when in doubt FindTrails
imports rather than silently swallowing a trail. Invalid coordinates
(out of range, or the (0, 0) GPS-dropout marker) are rejected with an
explanation instead of being imported.

The Downloads watcher waits for a file to finish copying before importing
it. In "move" mode the source file is removed only after a verified
import; duplicates and errors leave the source untouched.

Format round-trips preserve routes, timestamps, and waypoint elevation
across GPX/KML/GeoJSON, and TCX imports keep timestamps and heart rate.
Heart rate has no KML/GeoJSON representation, so it is omitted on those
exports (the download response notes this in a header).

## Support

FindTrails is an open-source side project built for fun and shared freely—zero expectation of sponsorship. If it saved you some time or made planning a trip a little easier, feel free to star the repo or leave a note in the optional **[digital tip jar on GitHub Sponsors](https://github.com/sponsors/craighaymond)**. Thanks for checking it out!

---

## License

Licensed under the [MIT License](LICENSE).

The map rendering engine (MapLibre GL JS, BSD-3-Clause) and map label
fonts (Noto Sans, SIL OFL 1.1) are bundled with the app — see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) — so the map works
offline and no CDN code runs at startup. Basemap *tiles* still come
from online tile servers, but tiles you actually view (topo, streets,
terrain elevation, public lands) are cached locally — passively, as you
browse, never pre-downloaded — so areas you have looked at keep their
basemap offline. The cache honours each provider's cache headers
(OpenStreetMap tiles are kept at least 7 days, per OSM tile policy),
is capped (500 MB by default, adjustable in Settings), and can be
cleared any time in Settings; satellite imagery (Esri) and weather
radar are never stored, per their terms. MapLibre
updates ship with tested FindTrails releases, never as runtime
downloads: before cutting a release, check for a newer MapLibre and
bump the bundled copy with `python tools/update_maplibre.py <version>`
(it verifies the npm integrity hash and fails closed on mismatch),
then run the tests and a map smoke test.

## Disclaimer

Trail routes, distances, elevations, and access information come from third-party public sources and are **not guaranteed** to be accurate, current, or safe. Always verify official park/forest conditions, carry backup navigation, and recreate at your own risk.

---

<p align="center">
  <a href="https://muse.ai"><img src="docs/images/muse-logo.svg" alt="Muse" height="48"></a>
  &nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://gemini.google.com"><img src="docs/images/gemini-logo.svg" alt="Google Gemini" height="48"></a>
</p>
<p align="center"><sub>Built with Muse and Gemini. Muse and Gemini logos are trademarks of their respective owners; no endorsement implied.</sub></p>
