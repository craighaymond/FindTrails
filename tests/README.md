# FindTrails tests

Small, offline golden/regression suite. No network, no Garmin
hardware, and no reliance on your real trail library — filesystem and
database tests use tmp directories.

## Run

From the repo root, in a virtual environment:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
```

## What's covered

- `test_gpx_parsing.py` — golden GPX parsing (points, bounds,
  distance, elevation gain/loss), elevation profile, haversine.
- `test_format_roundtrip.py` — the same golden trail as GPX/KML/
  GeoJSON imports identically; GPX→KML→GPX and GPX→GeoJSON→GPX
  round-trips preserve coordinates/elevation; KMZ and TCX import.
- `test_chain_segments.py` — segment ordering/orientation/merging,
  plus the >180-segment cap that fixed the v1.0.30 CPU freeze on
  long Waymarked routes.
- `test_dedup_ingest.py` — exact and spatial duplicate detection
  (including reversed routes) and distinct-trail import, against a
  tmp library.
- `test_gpx_health.py` — GPX health inspection (ok, missing,
  corrupt, GPS spike, Null Island point).
- `test_version.py` — version parsing for the update check.

Golden fixtures live in `tests/fixtures/`: four synthetic points near
Phoenix, AZ with monotonic elevation, so expected distance/gain can
be derived by hand. Note that gpxpy smooths elevations before
computing uphill/downhill; the monotonic fixture keeps smoothed and
raw gain in exact agreement.

Not covered yet: FIT binary import (needs a real device fixture),
network trail sources, Garmin USB/MTP sync, and the web UI.
