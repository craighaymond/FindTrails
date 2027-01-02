import pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent
JS = (ROOT/"app/static/app.js").read_text(); HTML=(ROOT/"app/static/index.html").read_text(); CSS=(ROOT/"app/static/styles.css").read_text()

def test_resize_handle_keyboard_persist():
    assert 'id="trip-map-resize"' in HTML and 'role="separator"' in HTML
    assert "findtrails.tripMapHeight" in JS and "localStorage.setItem(TRIP_MAP_H_KEY" in JS
    for k in ("ArrowDown","ArrowUp","Home","End","pointerdown","dblclick"): assert k in JS
    assert "var(--trip-map-height, 390px)" in CSS

def test_planner_map_explore_features():
    assert 'attachMapContextMenu(tripsState.map, "trip")' in JS  # Street View etc.
    assert 'data-layer="osm"' in HTML and "trip-osm" in JS       # Streets basemap
    assert 'id="btn-trip-terrain"' in HTML and "trip-terrain-dem" in JS
    assert "ScaleControl" in JS and "FullscreenControl" in JS
    assert 'id="btn-trip-fit"' in HTML
    assert "attachCameraFloorGuard(tripsState.map" in JS
    # trail click popup: globe + elevation + street view
    assert "globeButtonHtml(member.name" in JS and "streetViewUrl(e.lngLat.lat" in JS


def test_planner_3d_terrain_performance_guards():
    # No unguarded 60fps setData() storm on trip-scan-tiles during 3D pitch/pan moves.
    assert "if (tripScanActiveTiles.size > 0) renderTripScanActiveTiles();" in JS
    assert "if (tripScanActiveTiles.size === 0 && !_tripScanTilesHadFeatures) return;" in JS
    # Hover raycast skips active drags/animations and throttles under 3D terrain.
    assert "e.originalEvent?.buttons || tripsState.map.isMoving()" in JS
    assert "tripsState.terrain3d ? 120 : 60" in JS
    # Planner DEM stays at maxzoom 13 (~16x fewer tiles/triangles than z15) and reuses initial mercator DEM.
    dem_block = JS.split('addSource("trip-terrain-dem"', 1)[1].split("});", 1)[0]
    assert "maxzoom: 13" in dem_block
    assert "canReuseInitial" in JS


def test_explore_filter_overlay_moveable_and_persisted():
    assert 'id="explore-top-bar"' in HTML
    assert 'id="explore-filter-drag-handle"' in HTML
    assert 'id="btn-explore-filter-reset-pos"' in HTML
    assert ".explore-filter-drag-bar" in CSS and ".explore-top-bar.dragging" in CSS
    assert "findtrails.exploreFilterPos" in JS
    assert "localStorage.setItem(EXPLORE_FILTER_POS_KEY" in JS
    assert "filterPos:" in JS and "saved.explore.filterPos" in JS
    assert "_clampExploreFilterPos" in JS and "setPointerCapture" in JS


def test_explore_sidebar_three_sections():
    # Explore left sidebar splits visible trails into My Trips, My Trails, and Other Trails in View.
    assert "function _exploreTripNamesForFeature" in JS
    assert 'renderSection("trips", "My Routes"' in JS
    assert 'renderSection("library", "My Trails"' in JS
    assert 'renderSection("other", "Other Trails in View"' in JS
    assert ".explore-section-trips" in CSS
    assert ".explore-section-library" in CSS
    assert ".explore-section-other" in CSS
    # Delete (trash) button on My Trips & My Trails rows in Explore + resizable Explore left sidebar.
    assert 'data-action="delete-explore-trail"' in JS
    assert "window.deleteExploreTrail" in JS
    assert 'id="explore-sidebar-resizer"' in HTML and 'role="separator"' in HTML
    assert "findtrails.exploreSidebarWidth" in JS and "_applyExploreSidebarWidth" in JS
    assert ".explore-sidebar-resizer" in CSS


def test_library_sidebar_groups_moveable_popups_and_local_server_badge():
    import gpxpy
    from app.trips import flatten_gpx_for_external_export

    # 1) Local Server badge rename
    assert "● Local Server: Online" in HTML
    assert "● Local Server: Online" in JS
    assert "● Local Server: Reconnecting…" in JS
    assert "● Local Server: Offline" in JS
    assert "● Server:" not in HTML and "● Server:" not in JS

    # 2) My Trails left sidebar split into My Trips & My Trails sections
    assert "function _isLibraryTripTrail" in JS
    assert 'renderLibSection("trips", "Built Routes"' in JS
    assert 'renderLibSection("library", "Saved Trails"' in JS
    assert "data-lib-section-toggle" in JS
    # Only actual saved Trip plans (source === "planned_trip") belong under My Trips,
    # not individual component trail segments merely referenced by a trip.
    fn_start = JS.index("function _isLibraryTripTrail(")
    fn_body = JS[fn_start : JS.index("function _renderLibraryTrailItemHtml(", fn_start)]
    assert "memberships" not in fn_body
    assert '=== "planned_trip"' in fn_body
    assert ".lib-list-section" in CSS

    # 3) Moveable map popups across all maps
    assert "function _initDraggableMapPopups" in JS
    assert ".maplibregl-popup.popup-moved .maplibregl-popup-tip" in CSS
    assert ".maplibregl-popup.popup-dragging .maplibregl-popup-content" in CSS

    # 3b) Drone Chase elevation graph sync, "Used in:" trip badges, icon-only trash button, clean Edit
    assert "function _syncDroneElevationChart" in JS and "_syncDroneElevationChart(pose)" in JS
    assert "Used in: " in JS
    assert "const TRASH_ICON_SVG" in JS and "btn-icon-trash" in CSS
    # View in Explore was removed from the Save & Share menu (2027-01-01).
    assert "View in Explore tab" not in JS

    # 4) Flattening a custom multi-segment GPX without waypoints injects <wpt> transition markers
    multi_custom = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        b"<trk><name>Custom Linkup</name>"
        b"<trkseg><extensions><trail_origin>original</trail_origin></extensions>"
        b'<trkpt lat="33.500" lon="-112.000"><ele>400</ele></trkpt>'
        b'<trkpt lat="33.505" lon="-111.995"><ele>450</ele></trkpt></trkseg>'
        b"<trkseg><extensions><trail_origin>connector</trail_origin></extensions>"
        b'<trkpt lat="33.505" lon="-111.995"><ele>450</ele></trkpt>'
        b'<trkpt lat="33.510" lon="-111.990"><ele>495</ele></trkpt></trkseg>'
        b"</trk></gpx>"
    )
    flat = flatten_gpx_for_external_export(multi_custom)
    parsed = gpxpy.parse(flat.decode("utf-8"))
    assert len(parsed.tracks[0].segments) == 1
    assert len(parsed.tracks[0].segments[0].points) == 3
    wpt_names = [w.name for w in parsed.waypoints]
    assert "Start: Custom Linkup" in wpt_names
    assert "Segment #2: Connector" in wpt_names
    assert "Finish: Custom Linkup" in wpt_names


def test_drone_flyover_wiring_and_pose_math():
    import json
    import shutil
    import subprocess

    for el_id in (
        "btn-map-drone",
        "btn-explore-drone",
        "btn-trip-drone",
        "drone-hud",
        "btn-drone-play",
        "btn-drone-overview",
        "btn-drone-follow",
        "btn-drone-speed",
        "drone-hud-scrubber",
        "btn-drone-exit",
    ):
        assert f'id="{el_id}"' in HTML
    assert ".drone-hud" in CSS and ".map-btn.drone-btn" in CSS
    assert ".drone-active .maplibregl-popup" in CSS
    assert "🚁 Drone Chase" in HTML and "Drone Fly" not in HTML and "Drone Fly" not in JS
    assert "function startDroneFlight" in JS and "function stopDroneFlight" in JS
    assert "drone-active" in JS and "smoothedCenter" in JS
    # Switching trails mid-drone must restore pre-drone state without flying back to the old trail.
    assert "function _droneYieldToSelection" in JS
    assert JS.count("_droneYieldToSelection(") >= 5
    assert "_droneIsRunningFor(" in JS and "sourceKey" in JS
    # Flight auto-restores the pre-drone map view on completion.
    assert "finishTimer" in JS and "restoring your previous map view" in JS
    # Flown route is always drawn via a dedicated overlay (not dependent on other layers).
    assert '"drone-route"' in JS and "_setDroneRoute(map, path)" in JS
    assert "if (sameMode) return;" not in JS
    # High-elevation / RTT black-tile guards:
    # 1) Planner raster layers disable fade so MapLibre v5 RTT never bakes opacity-0 black tiles.
    assert 'id: "trip-satellite", type: "raster", source: "satellite"' in JS
    trip_sat_line = next(ln for ln in JS.splitlines() if 'id: "trip-satellite"' in ln)
    assert '"raster-fade-duration": 0' in trip_sat_line
    # 2) Explore Drone Chase uses actual Explore basemap layer IDs (e-topo / e-satellite / e-osm).
    assert 'setLayoutProperty("e-satellite", "visibility", "visible")' in JS
    assert 'setLayoutProperty("explore-satellite"' not in JS
    # 3) No double-exaggeration of queryTerrainElevation() in Drone Chase.
    assert "Math.max(...samples) * exag" not in JS
    # 4) RTT self-healing on satellite sourcedata + topo fallback kept under satellite.
    assert "satLoadHandler" in JS and "tile.rttFingerprint?.satellite" in JS
    assert "m.queryTerrainElevation" in JS and "minAglM" in JS

    node = shutil.which("node")
    if not node:
        return
    start = JS.index("/* Pure flight-math helpers")
    end = JS.index("const _droneState = {")
    harness = JS[start:end] + """
const raw = _droneFlattenGeojson({
  type: "LineString",
  coordinates: [
    [-112.000, 33.500, 420],
    [-111.995, 33.504, 480],
    [-111.990, 33.508, 560],
    [-111.984, 33.510, 650],
  ],
});
const path = _droneBuildPath(raw);
const poses = [0.0, 0.09, 0.18, 0.22, 0.26, 0.50, 0.75, 0.98, 1.0].map((u) => _dronePoseAt(path, u));

// Build a zig-zagging trail (northward + alternating +/-18m lateral wiggles every ~22m)
// to verify the Gaussian wiggle filter damps camera jitter while keeping start/end pinned.
const zigCoords = [];
for (let i = 0; i <= 80; i++) {
  const lat = 33.500 + i * 0.0002;
  const wiggle = (i === 0 || i === 80) ? 0 : (i % 2 === 0 ? 0.00018 : -0.00018);
  zigCoords.push([-112.000 + wiggle, lat, 500 + i * 2]);
}
const zigPath = _droneBuildPath(_droneFlattenGeojson({ type: "LineString", coordinates: zigCoords }));
const midSlice = (arr) => arr.slice(Math.floor(arr.length * 0.15), Math.floor(arr.length * 0.85));
const lateralRms = (arr) => {
  const s = midSlice(arr);
  return Math.sqrt(s.reduce((acc, p) => acc + Math.pow(p.lon - (-112.000), 2), 0) / s.length);
};
console.log(JSON.stringify({
  totalM: path.totalM,
  nPts: path.pts.length,
  poses,
  rawZigRms: lateralRms(zigPath.pts),
  camZigRms: lateralRms(zigPath.camPts),
  startPinned: zigPath.camPts[0].lon === zigPath.pts[0].lon && zigPath.camPts[0].lat === zigPath.pts[0].lat,
  endPinned: zigPath.camPts[zigPath.camPts.length - 1].lon === zigPath.pts[zigPath.pts.length - 1].lon,
}));
"""
    proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=20, check=False)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["totalM"] > 1500
    assert out["nPts"] >= 20
    assert out["startPinned"] and out["endPinned"]
    # Gaussian wiggle filter should damp rapid 18m zig-zags by >75% on camera guide path.
    assert out["camZigRms"] < out["rawZigRms"] * 0.25
    phases = [p["phase"] for p in out["poses"]]
    # Craig 2027-01-01: arc high with the dot parked at the start,
    # then zoom in and follow the dot once -- no wide pan / end arc
    # where the dot pre-traverses the trail.
    assert "Overview • High Arc" in phases
    assert "Zoom to Start" in phases
    assert "Overview • Wide Pan" not in phases
    assert "Overview • End Arc" not in phases
    assert "Returning to Start" not in phases
    assert "Following Trail" in phases
    assert "Finish Reveal" in phases
    # Dot does not move during the high arc or the zoom-in.
    for pose in out["poses"][:5]:
        assert pose["trailDistM"] == 0, pose
        assert pose["marker"]["lat"] == out["poses"][0]["marker"]["lat"]
        assert pose["marker"]["lon"] == out["poses"][0]["marker"]["lon"]
    # High arc is wider than the chase; follow phase moves the dot.
    assert out["poses"][1]["zoom"] < out["poses"][5]["zoom"]
    assert out["poses"][5]["trailDistM"] > 0
    assert out["poses"][6]["trailDistM"] > out["poses"][5]["trailDistM"]
    for p in out["poses"]:
        assert 10.0 <= p["zoom"] <= 17.0
        assert 45.0 <= p["pitch"] <= 65.0
        assert 0.0 <= p["bearing"] < 360.0
        assert p["minAglM"] >= 90.0
        assert len(p["center"]) == 2 and p["marker"] is not None


def test_drone_chase_auto_opens_and_syncs_elevation_chart() -> None:
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")

    # All 3 map tabs have an elevation drawer (including My Trips)
    assert 'id="elev-drawer"' in html
    assert 'id="explore-elev-drawer"' in html
    assert 'id="trip-elev-drawer"' in html
    assert 'id="trip-elev-chart-container"' in html
    # Drone HUD lifts cleanly above the elevation drawer when open
    assert "body.drone-elev-open .drone-hud" in css
    # Each Drone Chase launcher opens its elevation drawer & syncs the blue dot
    assert "function openTripElevationDrawer(" in js
    assert "function _syncDroneHudElevationOffset(" in js
    assert 'else if (_droneState.mode === "trip")' in js
    assert "openMainElevationDrawer(trail);" in js
    assert "openExploreElevationDrawer(feat);" in js
    assert "openTripElevationDrawer({" in js
    # Drone Chase must suppress map moveend storms (no "Failed to load library" flood)
    assert "if (map._droneFlightActive) return;" in js
    assert "if (exploreMap._droneFlightActive) return;" in js
    assert "if (tripsState.map._droneFlightActive) return;" in js
    # Checkpoint flags render on the elevation chart SVG
    assert 'class="elev-checkpoint-flag"' in js


def test_planned_trip_elevation_profile_order_zero_stub_and_checkpoints() -> None:
    from app.gpx_utils import extract_elevation_profile

    gpx_xml = """<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="FindTrails (Trip Planner)" xmlns="http://www.topografix.com/GPX/1/1">
  <wpt lat="33.511372" lon="-111.943538"><ele>421.0</ele><name>Start #1: Cholla Spur</name></wpt>
  <wpt lat="33.511817" lon="-111.944962"><ele>425.0</ele><name>Connector 1-&gt;2 Start (Cholla Spur -&gt; Cholla)</name></wpt>
  <wpt lat="33.511817" lon="-111.944962"><ele>425.0</ele><name>Trail #2 Start: Cholla</name></wpt>
  <wpt lat="33.520476" lon="-111.972035"><ele>785.0</ele><name>Finish: Cholla</name></wpt>
  <trk><name>Complete Plan</name>
    <trkseg>
      <trkpt lat="33.511372" lon="-111.943538"><ele>421.0</ele></trkpt>
      <trkpt lat="33.511817" lon="-111.944962"><ele>425.0</ele></trkpt>
    </trkseg>
    <trkseg>
      <trkpt lat="33.511817" lon="-111.944962"><ele>0.0</ele></trkpt>
      <trkpt lat="33.511817" lon="-111.944962"><ele>0.0</ele></trkpt>
    </trkseg>
    <trkseg>
      <trkpt lat="33.511817" lon="-111.944962"><ele>425.0</ele></trkpt>
      <trkpt lat="33.514734" lon="-111.961701"><ele>620.0</ele></trkpt>
      <trkpt lat="33.520476" lon="-111.972035"><ele>785.0</ele></trkpt>
    </trkseg>
  </trk>
</gpx>""".encode("utf-8")

    prof = extract_elevation_profile(gpx_xml, source="planned_trip")
    assert prof["has_elevation"] is True
    # Must preserve start->finish direction (never flipped backwards by chain_segments)
    assert prof["profile"][0]["ele_m"] == 421.0
    assert prof["profile"][-1]["ele_m"] == 785.0
    # Must drop the degenerate 0.0m sea-level stub
    assert prof["min_ele_m"] == 421.0
    assert prof["max_ele_m"] == 785.0
    # Must project checkpoints & deduplicate co-located Connector 1->2 Start against Trail #2 Start
    cp_names = [c["name"] for c in prof["checkpoints"]]
    assert "Start #1: Cholla Spur" in cp_names
    assert "Trail #2 Start: Cholla" in cp_names
    assert "Finish: Cholla" in cp_names
    assert not any("Connector 1->2" in n for n in cp_names)


def test_ref_only_and_optional_unnamed_dirt_trails() -> None:
    from app.explore import _parse_osm_trail_elements

    elements = [
        {"type": "node", "id": 1, "lat": 33.5350, "lon": -112.0110},
        {"type": "node", "id": 2, "lat": 33.5370, "lon": -112.0110},  # ~222 m
        {"type": "node", "id": 3, "lat": 33.5350, "lon": -112.0120},
        {"type": "node", "id": 4, "lat": 33.5372, "lon": -112.0120},  # ~244 m
        {"type": "node", "id": 5, "lat": 33.5350, "lon": -112.0130},
        {"type": "node", "id": 6, "lat": 33.5370, "lon": -112.0130},
        # 1) ref-only numbered trail (no name tag) -> always included as osm_park
        {"type": "way", "id": 101, "nodes": [1, 2], "tags": {"highway": "path", "ref": "200B"}},
        # 2) unnamed dirt path -> only included when include_unnamed=True
        {"type": "way", "id": 102, "nodes": [3, 4], "tags": {"highway": "path", "surface": "dirt"}},
        # 3) unnamed paved sidewalk -> NEVER included even when include_unnamed=True
        {"type": "way", "id": 103, "nodes": [5, 6], "tags": {"highway": "path", "surface": "asphalt"}},
    ]

    default_recs = _parse_osm_trail_elements(elements, "United States", "Arizona", include_unnamed=False)
    assert [r["name"] for r in default_recs] == ["Trail 200B"]
    assert default_recs[0]["source"] == "osm_park"

    with_unnamed = _parse_osm_trail_elements(elements, "United States", "Arizona", include_unnamed=True)
    sources = {r["source"] for r in with_unnamed}
    assert sources == {"osm_park", "osm_unnamed"}
    assert len(with_unnamed) == 2
    unnamed_rec = next(r for r in with_unnamed if r["source"] == "osm_unnamed")
    assert unnamed_rec["name"].startswith("Unnamed Trail (")

    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'id="explore-include-unnamed"' in html
    assert 'id="trip-area-include-unnamed"' in html
    assert "function _exploreIncludeUnnamed(" in js
    # Re-saving / editing / autofixing a trail must invalidate the 5-min frontend profile cache
    assert "function invalidateTrailProfileCache(" in js
    assert "invalidateTrailProfileCache(res.trail.id);" in js
    assert "invalidateTrailProfileCache(trailId);" in js
    # Trails referenced by an active Trip have their delete trashcan disabled/greyed out
    css = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")
    assert ".btn-icon-trash-locked" in css
    assert "btn-icon-trash-locked" in js
    # Hybrid (Satellite + Topo overlay) basemap + blend slider available on all 3 maps
    assert html.count('data-layer="hybrid"') >= 3
    assert 'id="map-hybrid-blend"' in html
    assert 'id="trip-hybrid-blend"' in html
    assert 'id="explore-hybrid-blend"' in html
    assert "function _applyBasemapVisibility(" in js
    assert '"layer-hybrid-topo"' in js
    assert '"e-hybrid-topo"' in js
    assert '"trip-hybrid-topo"' in js
    assert "maplibre-contour.min.js" in html
    assert 'class="hybrid-contours-chk"' in html
    assert "_ensureHybridContoursLayers" in js
    assert (ROOT / "app" / "static" / "vendor" / "maplibre" / "maplibre-contour.min.js").is_file()
    # Unnamed trails inclusion & macOS bundling regressions
    assert "loadExploreCachedView(" not in js
    assert 'typeof _exploreIncludeUnnamed === "function" && _exploreIncludeUnnamed() ? 1 : 0' in js
    assert '["topo", "satellite", "hybrid", "osm"].includes(restoredExploreView.basemap)' in js
    mac_spec = (ROOT / "packaging" / "findtrails_macos.spec").read_text(encoding="utf-8")
    assert 'collect_data_files("certifi")' in mac_spec
    assert '"certifi"' in mac_spec


def test_macos_ssl_and_osm_unnamed_failure_does_not_poison_tile_cache(monkeypatch, tmp_path) -> None:
    import asyncio
    import ssl
    import app.config as cfg
    import app.database as db
    import app.explore as exp

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.init_db()

    # 1) When OpenSSL default cafile is missing (as on frozen macOS PyInstaller builds),
    # configure_ssl_certificates() populates SSL_CERT_FILE from bundled certifi.
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setattr(
        ssl,
        "get_default_verify_paths",
        lambda: ssl.DefaultVerifyPaths(None, None, "SSL_CERT_FILE", "/nonexistent/cert.pem", "SSL_CERT_DIR", "/nonexistent/certs"),
    )
    resolved_ca = cfg.configure_ssl_certificates()
    assert resolved_ca and pathlib.Path(resolved_ca).is_file()

    # 2) If both Overpass and fallback OSM map.json fail (e.g. timeout or TLS failure),
    # stream_explore_bbox must NOT mark `{tile_key}:unnamed` as scanned in SQLite.
    async def _fail_overpass(*_a, **_kw):
        raise RuntimeError("Overpass timeout")

    async def _fail_osm_map(*_a, **_kw):
        raise RuntimeError("OSM map.json 509")

    async def _fake_arcgis(*_a, **_kw):
        return []

    async def _fake_waymarked(*_a, **_kw):
        return []

    monkeypatch.setattr(exp, "fetch_overpass_trail_elements", _fail_overpass)
    monkeypatch.setattr(exp, "fetch_osm_bbox_elements", _fail_osm_map)
    monkeypatch.setattr(exp, "_scan_arcgis_bbox", _fake_arcgis)
    monkeypatch.setattr(exp, "_scan_waymarked_bbox", _fake_waymarked)

    tile_key = "g8:-1398:435"

    async def _collect():
        evts = []
        async for evt in exp.stream_explore_bbox(
            34.80, 34.88, -111.84, -111.76, refresh=True, tile_key=tile_key, zoom=12.0, include_unnamed=True
        ):
            evts.append(evt)
        return evts

    events = asyncio.run(_collect())
    done_evt = next(e for e in events if e["event"] == "done")
    assert any("OpenStreetMap" in f for f in done_evt.get("failed_sources", []))
    assert f"{tile_key}:unnamed" not in db.get_fresh_scanned_tiles([f"{tile_key}:unnamed"], ttl_days=30)

    # 3) Legacy pre-v1.0.63 DB migration purges poisoned empty `:unnamed` scanned_tiles
    # while keeping `:unnamed` tiles that actually have `osm_unnamed` rows.
    legacy_db = tmp_path / "legacy.db"
    monkeypatch.setattr(db, "DB_PATH", legacy_db)
    import sqlite3

    with sqlite3.connect(legacy_db) as raw_conn:
        raw_conn.execute(
            "CREATE TABLE scanned_tiles (tile_key TEXT PRIMARY KEY, south REAL NOT NULL, "
            "north REAL NOT NULL, west REAL NOT NULL, east REAL NOT NULL, "
            "trail_count INTEGER NOT NULL DEFAULT 0, scanned_at TEXT NOT NULL)"
        )
        raw_conn.execute(
            "CREATE TABLE discovered_cache (cache_key TEXT PRIMARY KEY, source TEXT NOT NULL, "
            "source_id TEXT NOT NULL, source_label TEXT NOT NULL, name TEXT NOT NULL, "
            "country TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT '', region TEXT NOT NULL DEFAULT '', "
            "distance_km REAL NOT NULL DEFAULT 0, route_type TEXT NOT NULL DEFAULT 'Trail', "
            "difficulty TEXT NOT NULL DEFAULT '', surface TEXT NOT NULL DEFAULT '', "
            "activities TEXT NOT NULL DEFAULT '[]', description TEXT NOT NULL DEFAULT '', "
            "url TEXT NOT NULL DEFAULT '', min_lat REAL NOT NULL, max_lat REAL NOT NULL, "
            "min_lon REAL NOT NULL, max_lon REAL NOT NULL, start_lat REAL NOT NULL, "
            "start_lon REAL NOT NULL, geojson TEXT NOT NULL, cached_at TEXT NOT NULL)"
        )
        raw_conn.execute(
            "INSERT INTO scanned_tiles VALUES ('g8:1:1:unnamed', 34.0, 34.08, -112.0, -111.92, 5, '2026-12-29T00:00:00+00:00')"
        )
        raw_conn.execute(
            "INSERT INTO scanned_tiles VALUES ('g8:2:2:unnamed', 35.0, 35.08, -112.0, -111.92, 5, '2026-12-29T00:00:00+00:00')"
        )
        raw_conn.execute(
            "INSERT INTO discovered_cache (cache_key, source, source_id, source_label, name, "
            "min_lat, max_lat, min_lon, max_lon, start_lat, start_lon, geojson, cached_at) "
            "VALUES ('osm_unnamed::999', 'osm_unnamed', '999', 'OpenStreetMap (Unnamed)', 'Unnamed Trail (0.50 mi)', "
            "35.01, 35.03, -111.98, -111.95, 35.01, -111.98, '{\"type\":\"LineString\",\"coordinates\":[[-111.98,35.01],[-111.95,35.03]]}', '2026-12-29T00:00:00+00:00')"
        )
    db.init_db()
    fresh_after = db.get_fresh_scanned_tiles(["g8:1:1:unnamed", "g8:2:2:unnamed"], ttl_days=30)
    assert "g8:1:1:unnamed" not in fresh_after
    assert "g8:2:2:unnamed" in fresh_after


def test_unnamed_trails_excluded_count_hit_and_glow_ui(monkeypatch, tmp_path) -> None:
    import app.database as db
    import app.explore as exp

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "unnamed_hint.db")
    db.init_db()
    db.upsert_discovered_trails(
        [
            {
                "cache_key": "osm_park::10",
                "source": "osm_park",
                "source_id": "10",
                "source_label": "OpenStreetMap",
                "name": "Named Ridge Trail",
                "country": "United States",
                "state": "Arizona",
                "region": "OpenStreetMap",
                "distance_km": 2.4,
                "route_type": "Trail",
                "difficulty": "",
                "surface": "Dirt",
                "activities": '["Hiking"]',
                "description": "",
                "url": "",
                "min_lat": 33.50,
                "max_lat": 33.51,
                "min_lon": -111.90,
                "max_lon": -111.89,
                "start_lat": 33.50,
                "start_lon": -111.90,
                "geojson": '{"type":"LineString","coordinates":[[-111.90,33.50],[-111.89,33.51]]}',
            },
            {
                "cache_key": "osm_unnamed::20",
                "source": "osm_unnamed",
                "source_id": "20",
                "source_label": "OpenStreetMap (Unnamed)",
                "name": "Unnamed Trail (0.45 mi)",
                "country": "United States",
                "state": "Arizona",
                "region": "OpenStreetMap (Unnamed)",
                "distance_km": 0.72,
                "route_type": "Trail",
                "difficulty": "",
                "surface": "Dirt",
                "activities": '["Hiking"]',
                "description": "",
                "url": "",
                "min_lat": 33.502,
                "max_lat": 33.505,
                "min_lon": -111.896,
                "max_lon": -111.894,
                "start_lat": 33.502,
                "start_lon": -111.896,
                "geojson": '{"type":"LineString","coordinates":[[-111.896,33.502],[-111.894,33.505]]}',
            },
        ]
    )

    bundle_off = exp.get_cached_explore_bbox(33.49, 33.52, -111.91, -111.88, zoom=12, include_unnamed=False)
    assert bundle_off["excluded_unnamed_count"] == 1
    assert all(f["properties"]["source"] != "osm_unnamed" for f in bundle_off["geojson"]["features"])

    bundle_on = exp.get_cached_explore_bbox(33.49, 33.52, -111.91, -111.88, zoom=12, include_unnamed=True)
    assert bundle_on["excluded_unnamed_count"] == 0
    assert any(f["properties"]["source"] == "osm_unnamed" for f in bundle_on["geojson"]["features"])

    hit = db.find_nearby_unnamed_in_bbox(33.5035, -111.895, radius_m=85.0)
    assert hit is not None and hit["cache_key"] == "osm_unnamed::20"
    assert db.find_nearby_unnamed_in_bbox(33.60, -111.80, radius_m=85.0) is None

    # Default remains unchecked; glow, reduced-motion, badge, and click-hint are wired
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert '<input type="checkbox" id="explore-include-unnamed" />' in html
    assert '<input type="checkbox" id="trip-area-include-unnamed" />' in html
    assert 'id="explore-unnamed-count"' in html
    assert 'id="trip-area-unnamed-count"' in html
    assert ".unnamed-toggle-glow" in css
    assert "prefers-reduced-motion: reduce" in css
    assert "_maybeShowExploreUnnamedClickHint" in js
    assert "UNNAMED_HINT_DISMISS_KEY" in js


def test_selected_trail_directional_flow_ants_across_all_maps() -> None:
    import json
    import subprocess

    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    for layer_id in (
        "trail-selected-flow-layer",
        "explore-selected-flow-layer",
        "trip-selected-flow-layer",
    ):
        assert layer_id in js, layer_id
    assert "prefersReducedMotion()" in js
    assert "document.hidden" in js
    assert "_droneFlightActive" in js

    block = js.split("const TRAIL_FLOW_ANTS_FRAMES = ", 1)[1].split("];", 1)[0] + "]"
    proc = subprocess.run(
        ["node", "-e", f"const f = {block}; console.log(JSON.stringify(f.map(a => Number(a.reduce((s,v)=>s+v,0).toFixed(4)))));"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    periods = json.loads(proc.stdout)
    assert len(periods) == 10
    assert all(abs(p - 4.0) < 1e-6 for p in periods)
    # 3D Globe / Flat Map toggle auto-hides when zoomed in or 3D Terrain is active
    assert "const GLOBE_TOGGLE_MAX_ZOOM = 7.5;" in js
    assert '_syncProjectionToggleVisibility("btn-projection"' in js
    assert '_syncProjectionToggleVisibility("btn-explore-projection"' in js





def test_unnamed_glow_is_checkbox_text_only() -> None:
    """Craig clarification (#8): only the enable checkbox TEXT glows,
    never every unmarked trail line on the map."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    html = (root / "app/static/index.html").read_text()
    js = (root / "app/static/app.js").read_text()
    css = (root / "app/static/styles.css").read_text()
    assert html.count('class="unnamed-toggle-text"') == 2
    assert 'querySelector(".unnamed-toggle-text")?.classList.toggle("unnamed-toggle-glow"' in js
    assert "lbl.classList.toggle" not in js
    assert ".unnamed-toggle-text.unnamed-toggle-glow" in css
    glow_block = css.split(".unnamed-toggle-text.unnamed-toggle-glow {", 1)[1].split("}", 1)[0]
    assert "border" not in glow_block and "background" not in glow_block
