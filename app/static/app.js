/* GPS Trail Manager Frontend */
const state = {
  trails: [],
  locations: [],
  sources: [],
  prefetchResults: [],
  sourceSummary: [],
  webResults: null,
  webLinksOpen: false,
  activeSourceChip: "all",
  expandedGroups: new Set(),
  selectedIds: new Set(),
  currentBasemap: "topo",
  isGlobe: true,
  isTerrain3D: false,
  isBoxZoom: false,
  map: null,
  mapLoaded: false,
  selectedTrailId: null,
  libChip: "all",
  discoverChip: "all",
  discoverMapOpen: false,
  lastImportedCount: 0,
  lastWatcherEventTs: null,
  currentSettings: null,
  sortCol: "name",
  sortAsc: true,
};

function toast(msg, type = "ok") {
  const container = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast ${type === "warn" ? "warn" : type === "err" ? "err" : ""}`;
  el.textContent = msg;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

function escapeHtml(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmtDist(km) {
  if (km == null || Number.isNaN(Number(km))) return "—";
  const mi = km * 0.621371;
  return `${Number(km).toFixed(1)} km / ${mi.toFixed(1)} mi`;
}

function fmtElev(m) {
  if (m == null || Number.isNaN(Number(m))) return "—";
  const ft = m * 3.28084;
  return `${Math.round(m)} m / ${Math.round(ft)} ft`;
}

function fmtDuration(mins) {
  if (!mins || mins <= 0) return "";
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h > 0 ? `~${h}h ${m}m hike` : `~${m}m hike`;
}

async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail || JSON.stringify(body);
    } catch {}
    throw new Error(detail);
  }
  return res.json();
}

/* ==================== TABS ==================== */
document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "map" && state.map) {
      setTimeout(() => state.map.resize(), 50);
    }
  });
});

/* ==================== MAP (MAPLIBRE 3D GLOBE + TOPO/SATELLITE) ==================== */
function initMap() {
  const style = {
    version: 8,
    projection: { type: "globe" },
    sources: {
      topo: {
        type: "raster",
        tiles: ["https://tile.opentopomap.org/{z}/{x}/{y}.png"],
        tileSize: 256,
        maxzoom: 17,
        attribution: "© OpenTopoMap (CC-BY-SA) • © OpenStreetMap contributors",
      },
      satellite: {
        type: "raster",
        tiles: [
          "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        ],
        tileSize: 256,
        maxzoom: 18,
        attribution: "Tiles © Esri — World Imagery",
      },
      osm: {
        type: "raster",
        tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
        tileSize: 256,
        maxzoom: 19,
        attribution: "© OpenStreetMap contributors",
      },
    },
    layers: [
      { id: "layer-topo", type: "raster", source: "topo", layout: { visibility: "visible" } },
      { id: "layer-satellite", type: "raster", source: "satellite", layout: { visibility: "none" } },
      { id: "layer-osm", type: "raster", source: "osm", layout: { visibility: "none" } },
    ],
  };

  const map = new maplibregl.Map({
    container: "map",
    style,
    center: [-98.5, 39.5],
    zoom: 2.4,
    attributionControl: true,
  });

  map.addControl(new maplibregl.NavigationControl(), "top-right");

  map.on("load", () => {
    state.mapLoaded = true;
    try {
      map.setProjection({ type: "globe" });
    } catch {}

    // Clustered points source (for globe & zoomed-out view)
    map.addSource("trail-points", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
      cluster: true,
      clusterMaxZoom: 9,
      clusterRadius: 42,
    });

    // Actual GPX route lines (appear as you zoom in!)
    map.addSource("trail-lines", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });

    // Free open AWS Terrarium DEM source for 3D Terrain
    map.addSource("terrain-dem", {
      type: "raster-dem",
      tiles: ["https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"],
      tileSize: 256,
      maxzoom: 15,
      encoding: "terrarium",
    });

    // Start (S) / End (E) pins for selected trail + live elevation hover dot
    map.addSource("selected-endpoints", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    map.addSource("elev-hover-dot", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });

    map.addLayer({
      id: "trail-lines-casing",
      type: "line",
      source: "trail-lines",
      minzoom: 6,
      layout: { "line-join": "round", "line-cap": "round" },
      paint: {
        "line-color": "#0b1116",
        "line-width": ["interpolate", ["linear"], ["zoom"], 6, 3.5, 13, 6.5],
        "line-opacity": 0.75,
      },
    });

    map.addLayer({
      id: "trail-lines-layer",
      type: "line",
      source: "trail-lines",
      minzoom: 6,
      layout: { "line-join": "round", "line-cap": "round" },
      paint: {
        "line-color": "#ff6b2b",
        "line-width": ["interpolate", ["linear"], ["zoom"], 6, 2, 13, 4],
        "line-opacity": 0.95,
      },
    });

    map.addLayer({
      id: "clusters",
      type: "circle",
      source: "trail-points",
      filter: ["has", "point_count"],
      paint: {
        "circle-color": [
          "step",
          ["get", "point_count"],
          "#22c55e",
          10,
          "#38bdf8",
          50,
          "#f59e0b",
        ],
        "circle-radius": ["step", ["get", "point_count"], 16, 10, 21, 50, 27],
        "circle-stroke-width": 2,
        "circle-stroke-color": "#0f1419",
      },
    });

    map.addLayer({
      id: "cluster-count",
      type: "symbol",
      source: "trail-points",
      filter: ["has", "point_count"],
      layout: {
        "text-field": "{point_count_abbreviated}",
        "text-size": 12,
      },
      paint: { "text-color": "#06120b" },
    });

    map.addLayer({
      id: "unclustered-point",
      type: "circle",
      source: "trail-points",
      filter: ["!", ["has", "point_count"]],
      paint: {
        "circle-color": "#22c55e",
        "circle-radius": 6.5,
        "circle-stroke-width": 2,
        "circle-stroke-color": "#0f1419",
      },
    });

    map.addLayer({
      id: "selected-endpoints-circle",
      type: "circle",
      source: "selected-endpoints",
      paint: {
        "circle-color": ["match", ["get", "kind"], "S", "#22c55e", "#ef4444"],
        "circle-radius": 10,
        "circle-stroke-width": 2.5,
        "circle-stroke-color": "#ffffff",
      },
    });

    map.addLayer({
      id: "selected-endpoints-label",
      type: "symbol",
      source: "selected-endpoints",
      layout: {
        "text-field": ["get", "kind"],
        "text-size": 11,
      },
      paint: { "text-color": "#ffffff" },
    });

    map.addLayer({
      id: "elev-hover-dot-layer",
      type: "circle",
      source: "elev-hover-dot",
      paint: {
        "circle-color": "#38bdf8",
        "circle-radius": 8,
        "circle-stroke-width": 3,
        "circle-stroke-color": "#ffffff",
      },
    });

    // Click cluster to zoom in
    map.on("click", "clusters", async (e) => {
      const features = map.queryRenderedFeatures(e.point, { layers: ["clusters"] });
      if (!features.length) return;
      const clusterId = features[0].properties.cluster_id;
      const zoom = await map.getSource("trail-points").getClusterExpansionZoom(clusterId);
      map.easeTo({ center: features[0].geometry.coordinates, zoom: Math.min(zoom + 1, 14) });
    });

    const hoverPopup = new maplibregl.Popup({
      closeButton: false,
      closeOnClick: false,
      offset: 12,
      maxWidth: "300px",
    });

    const showHoverTooltip = (e) => {
      const f = e.features?.[0];
      if (!f) return;
      const p = f.properties;
      const rt = p.route_type || "One-Way";
      const elev =
        Number(p.elevation_gain_m) > 0
          ? `↗ ${fmtElev(p.elevation_gain_m)}`
          : "↗ —";
      hoverPopup
        .setLngLat(e.lngLat)
        .setHTML(
          `
          <div class="popup-title" style="font-size:13px;margin-bottom:2px;">${escapeHtml(p.name)}</div>
          <div class="popup-loc" style="margin-bottom:4px;">${escapeHtml(p.country)} / ${escapeHtml(p.state)} • ${escapeHtml(rt)}</div>
          <div class="popup-stats" style="margin-bottom:2px;">
            <b>${fmtDistWithType(p.distance_km, rt)}</b><br/>
            Elev Gain: <b>${elev}</b>
          </div>
          <div class="muted" style="font-size:11px;">Click for GPX, Send to Device &amp; Directions</div>
        `
        )
        .addTo(map);
    };

    const openPopupForFeature = (e) => {
      hoverPopup.remove();
      const f = e.features?.[0];
      if (!f) return;
      showTrailPopup(f.properties, e.lngLat);
    };
    map.on("click", "unclustered-point", openPopupForFeature);
    map.on("click", "trail-lines-layer", openPopupForFeature);

    map.on("mousemove", "unclustered-point", showHoverTooltip);
    map.on("mousemove", "trail-lines-layer", showHoverTooltip);
    map.on("mouseleave", "unclustered-point", () => hoverPopup.remove());
    map.on("mouseleave", "trail-lines-layer", () => hoverPopup.remove());

    ["clusters", "unclustered-point", "trail-lines-layer"].forEach((layer) => {
      map.on("mouseenter", layer, () => (map.getCanvas().style.cursor = "pointer"));
      map.on("mouseleave", layer, () => (map.getCanvas().style.cursor = ""));
    });

    refreshLibrary();
  });

  attachBoxZoomHandlers(map);
  state.map = map;
}

function fmtDistWithType(km, routeType) {
  if (km == null || Number.isNaN(Number(km))) return "—";
  const val = Number(km);
  const mi = val * 0.621371;
  const rt = routeType || "One-Way";
  if (rt === "One-Way") {
    const rtKm = val * 2;
    const rtMi = mi * 2;
    return `${val.toFixed(1)} km / ${mi.toFixed(1)} mi one-way (~${rtKm.toFixed(1)} km / ${rtMi.toFixed(1)} mi RT)`;
  }
  return `${val.toFixed(1)} km / ${mi.toFixed(1)} mi ${rt.toLowerCase()}`;
}

function renderStarsHtml(trailId, rating) {
  const r = Number(rating || 0);
  return `<span class="star-bar" title="Your rating (click to set)">${[1, 2, 3, 4, 5]
    .map(
      (n) =>
        `<button type="button" class="star-btn ${n <= r ? "lit" : ""}" onclick="event.stopPropagation(); window.rateTrail(${trailId}, ${
          n === r ? 0 : n
        })">★</button>`
    )
    .join("")}</span>`;
}

function reviewsUrlFor(name, stateVal) {
  const q = encodeURIComponent(`${name} ${stateVal || ""} trail reviews rating`);
  return `https://www.google.com/search?q=${q}`;
}

const STEERING_WHEEL_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="2.2"/><path d="M12 14.2V21"/><path d="M9.9 11.2L3.5 9.2"/><path d="M14.1 11.2L20.5 9.2"/></svg>`;

const DOWNLOAD_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>`;

function drivingDirectionsUrl(lat, lon) {
  return `https://www.google.com/maps/dir/?api=1&destination=${encodeURIComponent(`${lat},${lon}`)}`;
}

function showTrailPopup(props, lngLat) {
  const rt = props.route_type || "One-Way";
  const dirLat = props.start_lat ?? lngLat.lat;
  const dirLon = props.start_lon ?? lngLat.lng;
  const html = `
    <div class="popup-title">${escapeHtml(props.name)}</div>
    <div class="popup-loc">${escapeHtml(props.country)} / ${escapeHtml(props.state)} • <b>${escapeHtml(rt)}</b></div>
    <div class="popup-stats">
      Distance: <b>${fmtDistWithType(props.distance_km, rt)}</b><br/>
      Elev Gain: <b>${props.elevation_gain_m > 0 ? "↗ " + fmtElev(props.elevation_gain_m) : "— (click Enrich Elev)"}</b><br/>
      Source: ${escapeHtml(props.source)}
    </div>
    <div class="popup-actions">
      <button class="btn btn-sm btn-primary" onclick="window.zoomToTrail(${props.id})">Zoom Route</button>
      <a class="btn btn-sm" href="/api/trails/${props.id}/download" style="text-decoration:none;">↓ GPX</a>
      <button class="btn btn-sm" onclick="window.openSendModal(${props.id})">Send to Device</button>
      <a class="btn btn-sm" href="${drivingDirectionsUrl(dirLat, dirLon)}" target="_blank" rel="noopener" title="Driving directions to trailhead in Google Maps" style="text-decoration:none;">${STEERING_WHEEL_SVG} Drive</a>
      <a class="btn btn-sm" href="${reviewsUrlFor(props.name, props.state)}" target="_blank" rel="noopener" style="text-decoration:none;">Reviews ↗</a>
      <button class="btn btn-sm" onclick="window.revealTrail(${props.id})">Folder</button>
      <button class="btn btn-sm btn-danger" onclick="window.deleteTrail(${props.id})">Delete</button>
    </div>
  `;
  new maplibregl.Popup({ maxWidth: "360px" }).setLngLat(lngLat).setHTML(html).addTo(state.map);
}

// Basemap switcher
document.querySelectorAll("#basemap-switcher .map-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#basemap-switcher .map-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const chosen = btn.dataset.layer;
    state.currentBasemap = chosen;
    ["topo", "satellite", "osm"].forEach((name) => {
      if (state.map && state.mapLoaded) {
        state.map.setLayoutProperty(`layer-${name}`, "visibility", name === chosen ? "visible" : "none");
      }
    });
  });
});

// 3D Globe / Flat toggle
document.getElementById("btn-projection").addEventListener("click", (e) => {
  state.isGlobe = !state.isGlobe;
  e.target.textContent = state.isGlobe ? "3D Globe" : "Flat Map";
  if (state.map && state.mapLoaded) {
    try {
      state.map.setProjection({ type: state.isGlobe ? "globe" : "mercator" });
    } catch {}
  }
});

// Box Zoom mode (drag a rectangle to zoom in)
const boxZoomBtn = document.getElementById("btn-box-zoom");
let boxStart = null;
let boxEl = null;

function setBoxZoomMode(enabled) {
  state.isBoxZoom = enabled;
  boxZoomBtn.classList.toggle("active", enabled);
  if (!state.map) return;
  const canvas = state.map.getCanvas();
  canvas.style.cursor = enabled ? "crosshair" : "";
  if (enabled) state.map.dragPan.disable();
  else state.map.dragPan.enable();
}

boxZoomBtn.addEventListener("click", () => {
  setBoxZoomMode(!state.isBoxZoom);
  if (state.isBoxZoom) {
    toast("Drag a rectangle over any region on the globe/map to zoom in.");
  }
});

function attachBoxZoomHandlers(map) {
  const container = map.getContainer();

  container.addEventListener("mousedown", (e) => {
    if (!state.isBoxZoom || e.button !== 0) return;
    e.preventDefault();
    const rect = container.getBoundingClientRect();
    boxStart = { x: e.clientX - rect.left, y: e.clientY - rect.top };
    if (boxEl) boxEl.remove();
    boxEl = document.createElement("div");
    boxEl.className = "box-zoom-rect";
    boxEl.style.left = `${boxStart.x}px`;
    boxEl.style.top = `${boxStart.y}px`;
    boxEl.style.width = "0px";
    boxEl.style.height = "0px";
    container.appendChild(boxEl);
  });

  window.addEventListener("mousemove", (e) => {
    if (!boxStart || !boxEl) return;
    const rect = container.getBoundingClientRect();
    const curX = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
    const curY = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
    const left = Math.min(boxStart.x, curX);
    const top = Math.min(boxStart.y, curY);
    const width = Math.abs(curX - boxStart.x);
    const height = Math.abs(curY - boxStart.y);
    boxEl.style.left = `${left}px`;
    boxEl.style.top = `${top}px`;
    boxEl.style.width = `${width}px`;
    boxEl.style.height = `${height}px`;
  });

  window.addEventListener("mouseup", (e) => {
    if (!boxStart || !boxEl) return;
    const rect = container.getBoundingClientRect();
    const endX = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
    const endY = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
    const dx = Math.abs(endX - boxStart.x);
    const dy = Math.abs(endY - boxStart.y);

    const p1 = [Math.min(boxStart.x, endX), Math.min(boxStart.y, endY)];
    const p2 = [Math.max(boxStart.x, endX), Math.max(boxStart.y, endY)];

    boxEl.remove();
    boxEl = null;
    boxStart = null;

    if (dx > 12 && dy > 12) {
      const nw = map.unproject(p1);
      const se = map.unproject(p2);
      if (nw && se) {
        map.fitBounds(
          [
            [Math.min(nw.lng, se.lng), Math.min(nw.lat, se.lat)],
            [Math.max(nw.lng, se.lng), Math.max(nw.lat, se.lat)],
          ],
          { padding: 24, duration: 700 }
        );
      }
    }
    setBoxZoomMode(false);
  });
}
document.getElementById("btn-terrain").addEventListener("click", (e) => {
  state.isTerrain3D = !state.isTerrain3D;
  e.target.classList.toggle("active", state.isTerrain3D);
  if (state.map && state.mapLoaded) {
    try {
      if (state.isTerrain3D) {
        state.map.setTerrain({ source: "terrain-dem", exaggeration: 1.35 });
        if (state.map.getZoom() >= 8) {
          state.map.easeTo({ pitch: 58, duration: 700 });
        } else {
          toast("3D Terrain enabled! Zoom into any trail to see mountains in 3D (right-click + drag to tilt).");
        }
      } else {
        state.map.setTerrain(null);
        state.map.easeTo({ pitch: 0, duration: 500 });
      }
    } catch (err) {
      toast(`3D Terrain error: ${err.message}`, "warn");
    }
  }
});

/* ==================== LIBRARY & FILTERS ==================== */
function getLibraryParams() {
  const params = new URLSearchParams();
  const q = document.getElementById("lib-search").value.trim();
  const country = document.getElementById("filter-country").value;
  const stateVal = document.getElementById("filter-state").value;
  if (q) params.set("q", q);
  if (country) params.set("country", country);
  if (stateVal) params.set("state", stateVal);
  return params;
}

async function refreshLibrary() {
  try {
    const summary = await api("/api/summary");
    const totalMi = (Number(summary.total_distance_km || 0) * 0.621371).toFixed(1);
    document.getElementById("header-stats").textContent =
      `${summary.total_trails} trails • ${summary.total_countries} countries • ${summary.total_states} states • ${summary.total_distance_km} km / ${totalMi} mi`;

    updateWatcherUI(summary.watcher);
    populateLocationFilters(summary.locations);

    const params = getLibraryParams();
    const [listRes, geoRes] = await Promise.all([
      api(`/api/trails?${params.toString()}`),
      api(`/api/trails/geojson?${params.toString()}`),
    ]);

    state.trails = listRes.trails;
    renderTrailList();

    if (state.map && state.mapLoaded) {
      state.map.getSource("trail-points").setData(geoRes.points);
      state.map.getSource("trail-lines").setData(geoRes.lines);
    }
  } catch (err) {
    toast(`Failed to load library: ${err.message}`, "err");
  }
}

function populateLocationFilters(locations) {
  state.locations = locations;
  const countrySel = document.getElementById("filter-country");
  const stateSel = document.getElementById("filter-state");
  const prevCountry = countrySel.value;
  const prevState = stateSel.value;

  const countries = [...new Set(locations.map((l) => l.country))];
  countrySel.innerHTML =
    `<option value="">All Countries</option>` +
    countries.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
  if (countries.includes(prevCountry)) countrySel.value = prevCountry;

  const states = locations
    .filter((l) => !countrySel.value || l.country === countrySel.value)
    .map((l) => l.state);
  const uniqueStates = [...new Set(states)];
  stateSel.innerHTML =
    `<option value="">All States / Regions</option>` +
    uniqueStates.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
  if (uniqueStates.includes(prevState)) stateSel.value = prevState;
}

function getFilteredLibraryTrails() {
  const chip = state.libChip;
  return state.trails.filter((t) => {
    const mi = Number(t.distance_km || 0) * 0.621371;
    const rt = (t.route_type || "One-Way").toLowerCase();
    if (chip === "loop") return rt === "loop";
    if (chip === "oneway") return rt === "one-way";
    if (chip === "short") return mi < 5;
    if (chip === "long") return mi >= 5;
    if (chip === "rated") return Number(t.user_rating || 0) > 0;
    return true;
  });
}

function renderTrailList() {
  const visible = getFilteredLibraryTrails();
  const el = document.getElementById("trail-list");
  document.getElementById("lib-count").textContent = `${visible.length} trail${visible.length === 1 ? "" : "s"}`;

  if (!visible.length) {
    el.innerHTML = `<div class="empty-state">No trails match the current filter. Drop a <b>.gpx</b> file above or use <b>Discover &amp; Bulk Download</b>!</div>`;
    return;
  }

  el.innerHTML = visible
    .map((t) => {
      const rt = t.route_type || "One-Way";
      const rtCls = rt === "Loop" ? "loop" : rt === "Out & Back" ? "act" : "";
      const km = Number(t.distance_km || 0);
      const mi = km * 0.621371;
      const distLabel =
        rt === "One-Way"
          ? `${km.toFixed(1)} km / ${mi.toFixed(1)} mi 1-way (${(km * 2).toFixed(1)} km / ${(mi * 2).toFixed(1)} mi RT)`
          : `${km.toFixed(1)} km / ${mi.toFixed(1)} mi`;
      const elevLabel =
        t.elevation_gain_m > 0
          ? `↗ ${Math.round(t.elevation_gain_m)} m / ${Math.round(t.elevation_gain_m * 3.28084)} ft`
          : "↗ —";
      return `
      <div class="trail-item ${state.selectedTrailId === t.id ? "selected" : ""}" data-id="${t.id}">
        <div class="trail-item-title">${escapeHtml(t.name)}</div>
        <div class="trail-item-meta">
          <span>${escapeHtml(t.country)} / ${escapeHtml(t.state)}</span>
          ${renderStarsHtml(t.id, t.user_rating)}
        </div>
        <div class="trail-item-stats">
          <span class="mini-tag ${rtCls}">${escapeHtml(rt)}</span>
          <span>${distLabel}</span>
          <span class="muted">${elevLabel}</span>
        </div>
        <div class="trail-item-actions">
          <a class="btn btn-sm" href="/api/trails/${t.id}/download" style="text-decoration:none;" onclick="event.stopPropagation()">↓ GPX</a>
          <button class="btn btn-sm btn-primary" type="button" onclick="event.stopPropagation(); window.openSendModal(${t.id})">Send</button>
          <a class="btn btn-sm btn-ghost" href="${drivingDirectionsUrl(t.start_lat, t.start_lon)}" target="_blank" rel="noopener" title="Driving directions to trailhead in Google Maps" style="text-decoration:none;" onclick="event.stopPropagation()">${STEERING_WHEEL_SVG}</a>
          <a class="btn btn-sm btn-ghost" href="${reviewsUrlFor(t.name, t.state)}" target="_blank" rel="noopener" style="text-decoration:none;" onclick="event.stopPropagation()">Reviews ↗</a>
          <button class="btn btn-sm btn-ghost" type="button" onclick="event.stopPropagation(); window.revealTrail(${t.id})">Folder</button>
        </div>
      </div>
    `;
    })
    .join("");

  el.querySelectorAll(".trail-item").forEach((node) => {
    node.addEventListener("click", () => {
      const id = Number(node.dataset.id);
      window.zoomToTrail(id);
    });
  });
}

window.zoomToTrail = (id) => {
  const t = state.trails.find((x) => x.id === id);
  if (!t || !state.map) return;
  state.selectedTrailId = id;
  renderTrailList();
  const bounds = [
    [t.min_lon, t.min_lat],
    [t.max_lon, t.max_lat],
  ];
  state.map.fitBounds(bounds, {
    padding: { top: 60, left: 60, right: 60, bottom: 185 },
    maxZoom: 14,
    pitch: state.isTerrain3D ? 58 : 0,
    duration: 900,
  });
  openMainElevationDrawer(t);
};

document.querySelectorAll("#lib-chips .filter-chip").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#lib-chips .filter-chip").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.libChip = btn.dataset.chip;
    renderTrailList();
  });
});

/* ==================== INTERACTIVE ELEVATION PROFILE CHART ==================== */
function setMapEndpoints(targetMap, loaded, sourceName, start, end) {
  if (!targetMap || !loaded || !targetMap.getSource(sourceName)) return;
  const feats = [];
  if (start) {
    feats.push({
      type: "Feature",
      geometry: { type: "Point", coordinates: [start.lon, start.lat] },
      properties: { kind: "S" },
    });
  }
  if (end) {
    feats.push({
      type: "Feature",
      geometry: { type: "Point", coordinates: [end.lon, end.lat] },
      properties: { kind: "E" },
    });
  }
  targetMap.getSource(sourceName).setData({ type: "FeatureCollection", features: feats });
}

function setMapHoverDot(targetMap, loaded, sourceName, pt) {
  if (!targetMap || !loaded || !targetMap.getSource(sourceName)) return;
  const feats = pt
    ? [{ type: "Feature", geometry: { type: "Point", coordinates: [pt.lon, pt.lat] }, properties: {} }]
    : [];
  targetMap.getSource(sourceName).setData({ type: "FeatureCollection", features: feats });
}

function renderElevationChart(containerEl, profData, onHoverPoint) {
  const pts = (profData.profile || []).filter((p) => p.ele_m != null);
  if (!profData.has_elevation || pts.length < 2) {
    containerEl.innerHTML = `<div class="muted small" style="padding:36px 0;text-align:center;">No elevation data in this GPX. Click <b>Enrich Elev</b> in My Trails to add DEM elevation.</div>`;
    return;
  }

  const W = 720;
  const H = 104;
  const padL = 44;
  const padR = 12;
  const padT = 10;
  const padB = 20;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const maxD = Math.max(0.01, pts[pts.length - 1].d_km);
  const minE = profData.min_ele_m;
  const maxE = profData.max_ele_m;
  const spanE = Math.max(10, maxE - minE);

  const xOf = (d) => padL + (d / maxD) * plotW;
  const yOf = (e) => padT + plotH - ((e - minE) / spanE) * plotH;

  const lineCoords = pts.map((p) => `${xOf(p.d_km).toFixed(1)},${yOf(p.ele_m).toFixed(1)}`).join(" ");
  const areaCoords = `${padL},${padT + plotH} ${lineCoords} ${xOf(maxD).toFixed(1)},${padT + plotH}`;
  const gradId = `elevGrad_${Math.random().toString(36).slice(2, 7)}`;

  const maxFt = Math.round(maxE * 3.28084);
  const minFt = Math.round(minE * 3.28084);
  const totalMi = (maxD * 0.621371).toFixed(1);

  containerEl.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
      <defs>
        <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#ff6b2b" stop-opacity="0.45"/>
          <stop offset="100%" stop-color="#ff6b2b" stop-opacity="0.04"/>
        </linearGradient>
      </defs>
      <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="#2a3642" stroke-dasharray="3,3"/>
      <line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="#2a3642"/>
      <polygon points="${areaCoords}" fill="url(#${gradId})"/>
      <polyline points="${lineCoords}" fill="none" stroke="#ff6b2b" stroke-width="2.2" stroke-linejoin="round"/>
      <text x="${padL - 5}" y="${padT + 8}" fill="#8fa1b3" font-size="10" text-anchor="end">${maxFt}ft</text>
      <text x="${padL - 5}" y="${padT + plotH}" fill="#8fa1b3" font-size="10" text-anchor="end">${minFt}ft</text>
      <text x="${padL}" y="${H - 4}" fill="#8fa1b3" font-size="10">0</text>
      <text x="${W - padR}" y="${H - 4}" fill="#8fa1b3" font-size="10" text-anchor="end">${maxD.toFixed(1)} km / ${totalMi} mi</text>
      <line class="elev-crosshair" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#38bdf8" stroke-width="1.5" visibility="hidden"/>
      <circle class="elev-dot" cx="0" cy="0" r="4.5" fill="#38bdf8" stroke="#fff" stroke-width="1.5" visibility="hidden"/>
    </svg>
    <div class="elev-tooltip hidden"></div>
  `;

  const svg = containerEl.querySelector("svg");
  const crosshair = svg.querySelector(".elev-crosshair");
  const dot = svg.querySelector(".elev-dot");
  const tip = containerEl.querySelector(".elev-tooltip");

  svg.addEventListener("mousemove", (ev) => {
    const rect = svg.getBoundingClientRect();
    const relX = ((ev.clientX - rect.left) / rect.width) * W;
    const frac = Math.max(0, Math.min(1, (relX - padL) / plotW));
    const targetD = frac * maxD;

    // Nearest point by cumulative distance
    let best = pts[0];
    let bestDiff = Infinity;
    for (const p of pts) {
      const diff = Math.abs(p.d_km - targetD);
      if (diff < bestDiff) {
        bestDiff = diff;
        best = p;
      }
    }

    const cx = xOf(best.d_km);
    const cy = yOf(best.ele_m);
    crosshair.setAttribute("x1", cx);
    crosshair.setAttribute("x2", cx);
    crosshair.setAttribute("visibility", "visible");
    dot.setAttribute("cx", cx);
    dot.setAttribute("cy", cy);
    dot.setAttribute("visibility", "visible");

    const mi = (best.d_km * 0.621371).toFixed(2);
    const ft = Math.round(best.ele_m * 3.28084);
    const gSign = best.grade_pct > 0 ? "+" : "";
    tip.textContent = `${best.d_km.toFixed(2)} km / ${mi} mi • ${Math.round(best.ele_m)} m / ${ft} ft • Grade ${gSign}${best.grade_pct}%`;
    tip.classList.remove("hidden");
    const tipX = Math.min(rect.width - tip.offsetWidth - 8, Math.max(8, ev.clientX - rect.left + 10));
    tip.style.left = `${tipX}px`;

    if (onHoverPoint) onHoverPoint(best);
  });

  svg.addEventListener("mouseleave", () => {
    crosshair.setAttribute("visibility", "hidden");
    dot.setAttribute("visibility", "hidden");
    tip.classList.add("hidden");
    if (onHoverPoint) onHoverPoint(null);
  });
}

async function openMainElevationDrawer(trail) {
  const drawer = document.getElementById("elev-drawer");
  document.getElementById("elev-trail-name").textContent = trail.name;
  document.getElementById("elev-stats").textContent = "Loading elevation profile...";
  document.getElementById("elev-chart-container").innerHTML = "";
  drawer.classList.remove("hidden");

  try {
    const prof = await api(`/api/trails/${trail.id}/profile`);
    const parts = [];
    if (prof.est_hike_min) parts.push(fmtDuration(prof.est_hike_min));
    if (prof.min_ele_m != null && prof.max_ele_m != null) {
      parts.push(`Range: ${fmtElev(prof.min_ele_m)} → ${fmtElev(prof.max_ele_m)}`);
    }
    if (prof.avg_grade_pct != null) {
      parts.push(`Grade: ${prof.avg_grade_pct}% avg / ${prof.max_grade_pct}% max`);
    }
    document.getElementById("elev-stats").textContent = parts.join(" • ");

    setMapEndpoints(state.map, state.mapLoaded, "selected-endpoints", prof.start, prof.end);
    renderElevationChart(document.getElementById("elev-chart-container"), prof, (pt) => {
      setMapHoverDot(state.map, state.mapLoaded, "elev-hover-dot", pt);
    });
  } catch (err) {
    document.getElementById("elev-stats").textContent = `Could not load profile: ${err.message}`;
  }
}

document.getElementById("btn-close-elev").addEventListener("click", () => {
  document.getElementById("elev-drawer").classList.add("hidden");
  setMapEndpoints(state.map, state.mapLoaded, "selected-endpoints", null, null);
  setMapHoverDot(state.map, state.mapLoaded, "elev-hover-dot", null);
});

window.revealTrail = async (id) => {
  try {
    await api(`/api/trails/${id}/reveal`, { method: "POST" });
  } catch (err) {
    toast(err.message, "err");
  }
};

window.deleteTrail = async (id) => {
  if (!confirm("Delete this trail from the library and remove its .gpx file?")) return;
  try {
    await api(`/api/trails/${id}`, { method: "DELETE" });
    toast("Trail deleted");
    refreshLibrary();
  } catch (err) {
    toast(err.message, "err");
  }
};

window.rateTrail = async (id, rating) => {
  try {
    await api(`/api/trails/${id}/meta`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user_rating: rating }),
    });
    const t = state.trails.find((x) => x.id === id);
    if (t) t.user_rating = rating || null;
    renderTrailList();
  } catch (err) {
    toast(err.message, "err");
  }
};

document.getElementById("btn-enrich-all").addEventListener("click", async (e) => {
  const btn = e.target;
  btn.disabled = true;
  btn.textContent = "Enriching...";
  try {
    const res = await api("/api/library/enrich", { method: "POST" });
    const c = res.counts;
    toast(`Enriched elevation for ${c.enriched_elevation} trail(s), updated ${c.updated_route_type} route type(s)`);
    refreshLibrary();
  } catch (err) {
    toast(`Enrich failed: ${err.message}`, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "Enrich Elev";
  }
});

document.getElementById("btn-fit-all").addEventListener("click", () => {
  if (!state.trails.length || !state.map) return;
  let minLon = 180, maxLon = -180, minLat = 90, maxLat = -90;
  for (const t of state.trails) {
    minLon = Math.min(minLon, t.min_lon);
    maxLon = Math.max(maxLon, t.max_lon);
    minLat = Math.min(minLat, t.min_lat);
    maxLat = Math.max(maxLat, t.max_lat);
  }
  state.map.fitBounds([[minLon, minLat], [maxLon, maxLat]], { padding: 60, maxZoom: 13 });
});

let searchTimer = null;
document.getElementById("lib-search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(refreshLibrary, 220);
});
document.getElementById("filter-country").addEventListener("change", () => {
  document.getElementById("filter-state").value = "";
  refreshLibrary();
});
document.getElementById("filter-state").addEventListener("change", refreshLibrary);

/* ==================== DRAG & DROP GPX UPLOAD ==================== */
const dropzone = document.getElementById("dropzone");
const fileInput = document.getElementById("file-input");

document.getElementById("browse-btn").addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", (e) => {
  if (e.target.files?.length) uploadFiles(e.target.files);
  fileInput.value = "";
});

dropzone.addEventListener("dragover", (e) => {
  e.preventDefault();
  dropzone.classList.add("dragover");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  if (e.dataTransfer.files?.length) uploadFiles(e.dataTransfer.files);
});

async function uploadFiles(fileList) {
  const form = new FormData();
  for (const f of fileList) form.append("files", f);
  try {
    const res = await api("/api/import", { method: "POST", body: form });
    let imported = 0, dups = 0, errs = 0;
    for (const r of res.results) {
      if (r.status === "imported") imported++;
      else if (r.status.startsWith("duplicate")) dups++;
      else errs++;
    }
    toast(`Upload complete: ${imported} imported, ${dups} duplicate(s), ${errs} error(s)`, errs ? "warn" : "ok");
    refreshLibrary();
  } catch (err) {
    toast(`Upload failed: ${err.message}`, "err");
  }
}

document.getElementById("btn-import-url").addEventListener("click", async () => {
  const input = document.getElementById("import-url-input");
  const url = input.value.trim();
  if (!url) return;
  const btn = document.getElementById("btn-import-url");
  btn.disabled = true;
  btn.textContent = "...";
  try {
    const res = await api("/api/import-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    toast(res.message, res.status === "imported" ? "ok" : "warn");
    if (res.status === "imported") {
      input.value = "";
      refreshLibrary();
    }
  } catch (err) {
    toast(`URL import failed: ${err.message}`, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "Import";
  }
});

/* ==================== DISCOVER / PRE-FETCHER ==================== */
function itemKey(item) {
  return `${item.source}::${item.source_id}`;
}

async function loadSources() {
  const res = await api("/api/sources");
  state.sources = res.sources;
  const sel = document.getElementById("discover-source");
  sel.innerHTML =
    `<option value="all" selected>Search All Sources (Recommended)</option>` +
    state.sources
      .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.label)}</option>`)
      .join("");
  updateSourceDescription();
}

function updateSourceDescription() {
  const id = document.getElementById("discover-source").value;
  if (id === "all") {
    document.getElementById("source-description").textContent =
      "Searches OpenStreetMap Park Trails, USGS National Digital Trails, U.S. Forest Service, National Park Service, BLM Public Lands, RideWithGPS, and Waymarked Trails simultaneously (plus Web Search API if configured in Settings).";
    return;
  }
  const src = state.sources.find((s) => s.id === id);
  document.getElementById("source-description").textContent = src ? src.description : "";
}

document.getElementById("discover-source").addEventListener("change", updateSourceDescription);

function getVisiblePrefetchResults() {
  const q = document.getElementById("results-filter").value.trim().toLowerCase();
  const hideDownloaded = document.getElementById("filter-hide-downloaded").checked;
  const chip = state.discoverChip;
  const filtered = state.prefetchResults.filter((item) => {
    if (state.activeSourceChip !== "all" && item.source !== state.activeSourceChip) return false;
    if (hideDownloaded && item.already_downloaded) return false;

    const mi = item.distance_km != null ? Number(item.distance_km) * 0.621371 : null;
    const diffStr = (item.difficulty || "").toLowerCase();
    const acts = (item.activities || []).map((a) => a.toLowerCase());
    if (chip === "loop" && (item.route_type || "").toLowerCase() !== "loop") return false;
    if (chip === "short" && (mi == null || mi >= 5)) return false;
    if (chip === "medium" && (mi == null || mi < 5 || mi > 10)) return false;
    if (chip === "long" && (mi == null || mi <= 10)) return false;
    if (chip === "easy" && !(diffStr.includes("easy") || diffStr.includes("mod") || diffStr.includes("class 2") || diffStr.includes("class 3"))) return false;
    if (chip === "hard" && !(diffStr.includes("hard") || diffStr.includes("alpine") || diffStr.includes("expert") || diffStr.includes("class 1"))) return false;
    if (chip === "bike" && !(acts.some((a) => a.includes("bike")) || (item.source || "").includes("mtb") || (item.source || "").includes("cycling") || item.source === "ridewithgps")) return false;
    if (chip === "dogs" && !acts.some((a) => a.includes("dog"))) return false;

    if (!q) return true;
    const hay = [
      item.name,
      item.source_label,
      item.region,
      item.country,
      item.state,
      item.category,
      item.difficulty,
      item.route_type,
      item.surface,
      item.description,
      ...(item.activities || []),
      item.source_id,
    ]
      .join(" ")
      .toLowerCase();
    return hay.includes(q);
  });

  const col = state.sortCol;
  const dir = state.sortAsc ? 1 : -1;
  filtered.sort((a, b) => {
    if (col === "distance_km" || col === "elevation_gain_m") {
      const av = a[col] != null ? Number(a[col]) : -1;
      const bv = b[col] != null ? Number(b[col]) : -1;
      return (av - bv) * dir;
    }
    if (col === "location") {
      const la = `${a.state || ""} ${a.country || ""} ${a.region || ""}`.toLowerCase();
      const lb = `${b.state || ""} ${b.country || ""} ${b.region || ""}`.toLowerCase();
      return la.localeCompare(lb) * dir;
    }
    if (col === "tags") {
      const ta = `${a.route_type || ""} ${a.difficulty || ""} ${a.surface || ""} ${a.category || ""}`.toLowerCase();
      const tb = `${b.route_type || ""} ${b.difficulty || ""} ${b.surface || ""} ${b.category || ""}`.toLowerCase();
      return ta.localeCompare(tb) * dir;
    }
    return String(a.name || "").localeCompare(String(b.name || "")) * dir;
  });
  return filtered;
}

function renderResultRowHtml(item) {
  const key = itemKey(item);
  const checked = state.selectedIds.has(key);
  const statusHtml = item.already_downloaded
    ? `<span class="status-tag tag-saved">In Library</span>`
    : `<span class="status-tag tag-new">Available</span>`;

  const locPrimary = [item.state, item.country].filter(Boolean).join(", ");
  const locHtml = locPrimary
    ? `<div><b>${escapeHtml(locPrimary)}</b></div><div class="trail-desc">${escapeHtml(item.region || "")}</div>`
    : `<span class="muted">${escapeHtml(item.region || "—")}</span>`;

  const tags = [];
  if (item.route_type === "Loop") tags.push(`<span class="mini-tag loop">Loop</span>`);
  if (item.difficulty) tags.push(`<span class="mini-tag diff">${escapeHtml(item.difficulty)}</span>`);
  if (item.surface) tags.push(`<span class="mini-tag">${escapeHtml(item.surface)}</span>`);
  if (item.category) tags.push(`<span class="mini-tag">${escapeHtml(item.category)}</span>`);
  for (const act of item.activities || []) {
    tags.push(`<span class="mini-tag act">${escapeHtml(act)}</span>`);
  }

  return `
    <tr data-key="${escapeHtml(key)}" class="${checked ? "selected-row" : ""}">
      <td class="col-check">
        <input type="checkbox" ${checked ? "checked" : ""} />
      </td>
      <td>
        <div class="status-cell-wrap">
          <button
            type="button"
            class="btn btn-sm icon-btn"
            title="Preview this route on Topo/Satellite map"
            onclick="event.stopPropagation(); window.previewSearchResult('${escapeHtml(key)}')"
          >🗺 Map</button>
          ${
            item.lat != null && item.lon != null
              ? `<a class="btn btn-sm btn-ghost icon-btn" href="${drivingDirectionsUrl(item.lat, item.lon)}" target="_blank" rel="noopener" title="Driving directions to trailhead in Google Maps" style="text-decoration:none;" onclick="event.stopPropagation()">${STEERING_WHEEL_SVG}</a>`
              : ""
          }
          <button
            type="button"
            class="btn btn-sm btn-primary icon-btn"
            title="Download this GPX trail to your library"
            onclick="event.stopPropagation(); window.downloadSingleResult('${escapeHtml(key)}')"
          >${DOWNLOAD_SVG}</button>
          ${statusHtml}
        </div>
      </td>
      <td>
        <div>
          <b>${escapeHtml(item.name)}</b>
          ${
            item.url
              ? ` <a href="${escapeHtml(item.url)}" target="_blank" rel="noopener" class="muted small" title="View on source site" onclick="event.stopPropagation()">↗</a>`
              : ""
          }
        </div>
        ${item.description ? `<div class="trail-desc">${escapeHtml(item.description)}</div>` : ""}
      </td>
      <td>${locHtml}</td>
      <td><div class="tag-row">${tags.join("") || '<span class="muted">—</span>'}</div></td>
      <td class="num">${fmtDist(item.distance_km)}</td>
      <td class="num">${fmtElev(item.elevation_gain_m)}</td>
    </tr>
  `;
}

function renderSourceChips() {
  const banner = document.getElementById("results-banner");
  if (!state.sourceSummary.length) {
    banner.classList.add("hidden");
    return;
  }
  const total = state.prefetchResults.length;
  const chips = [
    `<button type="button" class="source-chip ${state.activeSourceChip === "all" ? "active" : ""}" data-chip="all">All (${total})</button>`,
    ...state.sourceSummary.map((s) => {
      const active = state.activeSourceChip === s.source ? "active" : "";
      const empty = s.count === 0 ? "empty" : "";
      const title = s.error ? `Error: ${s.error}` : `${s.label}: ${s.count} trail(s)`;
      return `<button type="button" class="source-chip ${active} ${empty}" data-chip="${escapeHtml(s.source)}" title="${escapeHtml(title)}">${escapeHtml(s.label.split(" — ")[0])} (${s.count})</button>`;
    }),
  ];
  banner.innerHTML = chips.join("");
  banner.classList.remove("hidden");

  banner.querySelectorAll(".source-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeSourceChip = btn.dataset.chip;
      renderPrefetchResults();
    });
  });
}

function renderWebLinksPanel() {
  const panel = document.getElementById("web-links-panel");
  const wr = state.webResults;
  if (!wr || !wr.configured) {
    panel.classList.add("hidden");
    return;
  }
  const items = wr.results || [];
  const label = wr.error
    ? `Web Trail Links (${wr.provider}) — Error: ${wr.error}`
    : `Web Trail Links via ${wr.provider} (${items.length})`;
  const chev = state.webLinksOpen ? "▾" : "▸";

  panel.classList.remove("hidden");
  panel.innerHTML = `
    <div class="web-links-header" id="web-links-toggle">
      <span><span class="group-chevron">${chev}</span>${escapeHtml(label)}</span>
      <span class="muted small">Direct links — Downloads Watcher auto-files any .gpx you export</span>
    </div>
    ${
      state.webLinksOpen && items.length
        ? `<div class="web-links-list">
            ${items
              .map(
                (it) => `
              <div class="web-link-row">
                <div>
                  <a href="${escapeHtml(it.url)}" target="_blank" rel="noopener">${escapeHtml(it.title)} ↗</a>
                  <span class="mini-tag" style="margin-left:6px;">${escapeHtml(it.domain)}</span>
                  ${it.snippet ? `<div class="trail-desc">${escapeHtml(it.snippet)}</div>` : ""}
                </div>
                ${
                  it.direct_importable
                    ? `<button type="button" class="btn btn-sm btn-primary" onclick="window.importDirectWebUrl('${escapeHtml(it.url)}')">${DOWNLOAD_SVG} Import</button>`
                    : ""
                }
              </div>
            `
              )
              .join("")}
          </div>`
        : ""
    }
  `;

  document.getElementById("web-links-toggle").addEventListener("click", () => {
    state.webLinksOpen = !state.webLinksOpen;
    renderWebLinksPanel();
  });
}

window.importDirectWebUrl = async (url) => {
  try {
    const res = await api("/api/import-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    toast(res.message, res.status === "imported" ? "ok" : "warn");
    if (res.status === "imported") refreshLibrary();
  } catch (err) {
    toast(`Import failed: ${err.message}`, "err");
  }
};

function updateSortIndicators() {
  document.querySelectorAll(".results-table th.sortable").forEach((th) => {
    const ind = th.querySelector(".sort-ind");
    if (th.dataset.sort === state.sortCol) {
      th.classList.add("sorted");
      if (ind) ind.textContent = state.sortAsc ? "▲" : "▼";
    } else {
      th.classList.remove("sorted");
      if (ind) ind.textContent = "";
    }
  });
}

function renderPrefetchResults() {
  updateSortIndicators();
  renderSourceChips();
  renderWebLinksPanel();
  const visible = getVisiblePrefetchResults();
  const tbody = document.getElementById("results-tbody");
  const total = state.prefetchResults.length;

  document.getElementById("results-counter").textContent =
    total ? `Showing ${visible.length} of ${total} • ${state.selectedIds.size} selected` : "No results";

  document.getElementById("results-filter").disabled = total === 0;
  document.getElementById("btn-select-all").disabled = visible.length === 0;
  document.getElementById("btn-unselect-all").disabled = state.selectedIds.size === 0;

  const dlBtn = document.getElementById("btn-download-selected");
  dlBtn.disabled = state.selectedIds.size === 0;
  dlBtn.textContent = `Download Selected (${state.selectedIds.size})`;

  if (!visible.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">${
      total ? "No pre-fetched trails match your current filter." : "No trails found for that search."
    }</td></tr>`;
    return;
  }

  const groupBy = document.getElementById("results-group-by").value;
  if (groupBy === "none") {
    tbody.innerHTML = visible.map(renderResultRowHtml).join("");
  } else {
    const groups = new Map();
    for (const item of visible) {
      let gLabel;
      if (groupBy === "source") {
        gLabel = item.source_label || item.source;
      } else {
        const loc = [item.state, item.country].filter(Boolean).join(", ");
        gLabel = loc || item.region || "Unknown Location";
      }
      if (!groups.has(gLabel)) groups.set(gLabel, []);
      groups.get(gLabel).push(item);
    }

    const htmlParts = [];
    let gIdx = 0;
    for (const [gLabel, items] of groups.entries()) {
      const keys = items.map(itemKey);
      const allSelected = keys.every((k) => state.selectedIds.has(k));
      const isOpen = state.expandedGroups.has(gLabel);
      htmlParts.push(`
        <tr class="group-header-row" data-glabel="${escapeHtml(gLabel)}">
          <td colspan="7">
            <div class="group-header-inner">
              <span><span class="group-chevron">${isOpen ? "▾" : "▸"}</span>${escapeHtml(gLabel)} (${items.length})</span>
              <button type="button" class="btn btn-sm btn-ghost group-toggle-btn" data-gidx="${gIdx}">
                ${allSelected ? "Unselect group" : "Select group"}
              </button>
            </div>
          </td>
        </tr>
      `);
      if (isOpen) {
        for (const it of items) htmlParts.push(renderResultRowHtml(it));
      }
      gIdx++;
    }
    tbody.innerHTML = htmlParts.join("");

    tbody.querySelectorAll(".group-header-row").forEach((hdr) => {
      hdr.addEventListener("click", () => {
        const lbl = hdr.dataset.glabel;
        if (state.expandedGroups.has(lbl)) state.expandedGroups.delete(lbl);
        else state.expandedGroups.add(lbl);
        renderPrefetchResults();
      });
    });

    const groupArrays = [...groups.values()];
    tbody.querySelectorAll(".group-toggle-btn").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const items = groupArrays[Number(btn.dataset.gidx)] || [];
        const keys = items.map(itemKey);
        const allSelected = keys.every((k) => state.selectedIds.has(k));
        for (const k of keys) {
          if (allSelected) state.selectedIds.delete(k);
          else state.selectedIds.add(k);
        }
        renderPrefetchResults();
      });
    });
  }

  tbody.querySelectorAll("tr[data-key]").forEach((row) => {
    row.addEventListener("click", () => {
      const k = row.dataset.key;
      if (state.selectedIds.has(k)) state.selectedIds.delete(k);
      else state.selectedIds.add(k);
      renderPrefetchResults();
    });
    row.addEventListener("mouseenter", () => highlightDiscoverPin(row.dataset.key));
    row.addEventListener("mouseleave", () => highlightDiscoverPin(null));
  });

  syncDiscoverMap(visible);
}

document.querySelectorAll("#discover-chips .filter-chip").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#discover-chips .filter-chip").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.discoverChip = btn.dataset.chip;
    renderPrefetchResults();
  });
});

/* ==================== DISCOVER SPLIT-SCREEN RESULTS MAP ==================== */
let discoverMap = null;
let discoverMapLoaded = false;

function ensureDiscoverMap() {
  if (discoverMap) return;
  discoverMap = new maplibregl.Map({
    container: "discover-map",
    style: {
      version: 8,
      sources: {
        topo: {
          type: "raster",
          tiles: ["https://tile.opentopomap.org/{z}/{x}/{y}.png"],
          tileSize: 256,
          maxzoom: 17,
          attribution: "© OpenTopoMap • © OpenStreetMap",
        },
        satellite: {
          type: "raster",
          tiles: [
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          ],
          tileSize: 256,
          maxzoom: 18,
          attribution: "Tiles © Esri",
        },
      },
      layers: [
        { id: "d-topo", type: "raster", source: "topo", layout: { visibility: "visible" } },
        { id: "d-satellite", type: "raster", source: "satellite", layout: { visibility: "none" } },
      ],
    },
    center: [-111.48, 33.46],
    zoom: 9,
  });
  discoverMap.addControl(new maplibregl.NavigationControl(), "top-right");
  discoverMap.on("load", () => {
    discoverMapLoaded = true;
    discoverMap.addSource("discover-pins", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    discoverMap.addLayer({
      id: "discover-pins-layer",
      type: "circle",
      source: "discover-pins",
      paint: {
        "circle-color": ["case", ["get", "selected"], "#f59e0b", "#22c55e"],
        "circle-radius": ["case", ["get", "hovered"], 10, 6.5],
        "circle-stroke-width": ["case", ["get", "hovered"], 3, 2],
        "circle-stroke-color": "#0f1419",
      },
    });

    discoverMap.on("mouseenter", "discover-pins-layer", () => (discoverMap.getCanvas().style.cursor = "pointer"));
    discoverMap.on("mouseleave", "discover-pins-layer", () => (discoverMap.getCanvas().style.cursor = ""));
    discoverMap.on("click", "discover-pins-layer", (e) => {
      const f = e.features?.[0];
      if (!f) return;
      const p = f.properties;
      new maplibregl.Popup({ maxWidth: "280px" })
        .setLngLat(e.lngLat)
        .setHTML(
          `
          <div class="popup-title">${escapeHtml(p.name)}</div>
          <div class="popup-loc">${escapeHtml(p.source_label)}</div>
          <div class="popup-stats">${fmtDist(p.distance_km)}</div>
          <div class="popup-actions">
            <button class="btn btn-sm" onclick="window.previewSearchResult('${escapeHtml(p.key)}')">🗺 Preview Route</button>
            <button class="btn btn-sm btn-primary" onclick="window.downloadSingleResult('${escapeHtml(p.key)}')">↓ Download</button>
          </div>
        `
        )
        .addTo(discoverMap);
    });

    syncDiscoverMap(getVisiblePrefetchResults());
  });
}

let currentDiscoverVisible = [];

function syncDiscoverMap(visible, hoveredKey = null) {
  currentDiscoverVisible = visible;
  if (!state.discoverMapOpen || !discoverMap || !discoverMapLoaded) return;
  const pts = visible.filter((it) => it.lat != null && it.lon != null);
  const feats = pts.map((it) => {
    const k = itemKey(it);
    return {
      type: "Feature",
      geometry: { type: "Point", coordinates: [Number(it.lon), Number(it.lat)] },
      properties: {
        key: k,
        name: it.name,
        source_label: it.source_label || it.source,
        distance_km: it.distance_km,
        selected: state.selectedIds.has(k),
        hovered: hoveredKey === k,
      },
    };
  });
  discoverMap.getSource("discover-pins").setData({ type: "FeatureCollection", features: feats });

  if (hoveredKey === null && pts.length) {
    let minLon = 180, maxLon = -180, minLat = 90, maxLat = -90;
    for (const p of pts) {
      minLon = Math.min(minLon, Number(p.lon));
      maxLon = Math.max(maxLon, Number(p.lon));
      minLat = Math.min(minLat, Number(p.lat));
      maxLat = Math.max(maxLat, Number(p.lat));
    }
    if (minLon === maxLon && minLat === maxLat) {
      discoverMap.easeTo({ center: [minLon, minLat], zoom: 12, duration: 500 });
    } else {
      discoverMap.fitBounds([[minLon, minLat], [maxLon, maxLat]], { padding: 45, maxZoom: 13, duration: 500 });
    }
  }
}

function highlightDiscoverPin(hoveredKey) {
  if (!state.discoverMapOpen || !discoverMap || !discoverMapLoaded) return;
  syncDiscoverMap(currentDiscoverVisible, hoveredKey);
}

document.getElementById("btn-toggle-discover-map").addEventListener("click", (e) => {
  state.discoverMapOpen = !state.discoverMapOpen;
  e.target.classList.toggle("btn-primary", state.discoverMapOpen);
  const pane = document.getElementById("discover-map-pane");
  pane.classList.toggle("hidden", !state.discoverMapOpen);
  if (state.discoverMapOpen) {
    ensureDiscoverMap();
    setTimeout(() => {
      discoverMap && discoverMap.resize();
      syncDiscoverMap(getVisiblePrefetchResults());
    }, 60);
  }
});

document.querySelectorAll("#discover-basemap-switcher .map-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#discover-basemap-switcher .map-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const chosen = btn.dataset.layer;
    if (discoverMap && discoverMapLoaded) {
      discoverMap.setLayoutProperty("d-topo", "visibility", chosen === "topo" ? "visible" : "none");
      discoverMap.setLayoutProperty("d-satellite", "visibility", chosen === "satellite" ? "visible" : "none");
    }
  });
});

document.querySelectorAll(".results-table th.sortable").forEach((th) => {
  th.addEventListener("click", () => {
    const col = th.dataset.sort;
    if (state.sortCol === col) {
      state.sortAsc = !state.sortAsc;
    } else {
      state.sortCol = col;
      // Default to descending (long -> short / high -> low) for numeric columns, ascending for text
      state.sortAsc = !(col === "distance_km" || col === "elevation_gain_m");
    }
    renderPrefetchResults();
  });
});

async function runPrefetch() {
  const source = document.getElementById("discover-source").value;
  const query = document.getElementById("discover-query").value.trim();
  const maxResults = Number(document.getElementById("discover-max").value) || 250;
  if (!query) {
    toast("Enter a keyword or state name first", "warn");
    return;
  }

  const btn = document.getElementById("btn-prefetch");
  btn.disabled = true;
  btn.textContent = "Searching...";
  document.getElementById("results-tbody").innerHTML =
    `<tr><td colspan="7" class="empty-cell">Searching trail sources...</td></tr>`;

  try {
    const res = await api(
      `/api/discover/search?source=${encodeURIComponent(source)}&query=${encodeURIComponent(query)}&max_results=${maxResults}`
    );
    state.prefetchResults = res.results;
    state.sourceSummary = res.source_summary || [];
    state.webResults = res.web_results || null;
    state.webLinksOpen = false;
    state.activeSourceChip = "all";
    state.expandedGroups.clear();
    state.selectedIds.clear();
    document.getElementById("results-filter").value = "";
    renderPrefetchResults();
    toast(`Pre-fetched ${res.count} trail option(s)`);
  } catch (err) {
    toast(`Pre-fetch failed: ${err.message}`, "err");
    document.getElementById("results-tbody").innerHTML =
      `<tr><td colspan="7" class="empty-cell">Search failed: ${escapeHtml(err.message)}</td></tr>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Search Trails";
  }
}

document.getElementById("btn-prefetch").addEventListener("click", runPrefetch);
document.querySelectorAll(".quick-open-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const q = document.getElementById("discover-query").value.trim();
    const enc = encodeURIComponent(q);
    const urls = {
      alltrails: q ? `https://www.alltrails.com/search?q=${enc}` : "https://www.alltrails.com/explore",
      caltopo: "https://caltopo.com/map.html",
      peakbagger: q ? `https://www.peakbagger.com/search.aspx?tid=M&ss=${enc}` : "https://www.peakbagger.com/",
      wikiloc: q ? `https://www.wikiloc.com/wikiloc/map.do?q=${enc}` : "https://www.wikiloc.com/",
      mapycz: q ? `https://en.mapy.cz/turisticka?q=${enc}` : "https://en.mapy.cz/turisticka",
      hikearizona: q ? `https://hikearizona.com/dex2/search.php?q=${enc}` : "https://hikearizona.com/",
      gpxstudio: "https://gpx.studio/app",
      webgpx: q ? `https://www.google.com/search?q=${encodeURIComponent(`"${q}" gpx trail download`)}` : "https://www.google.com/search?q=hiking+trail+gpx+download",
    };
    if (state.currentSettings && !state.currentSettings.watch_enabled) {
      toast("Tip: Click 'Watcher: Off' in the top-right to auto-organize GPX files you export!", "warn");
    }
    window.open(urls[btn.dataset.site] || urls.alltrails, "_blank", "noopener");
  });
});
document.getElementById("discover-query").addEventListener("keydown", (e) => {
  if (e.key === "Enter") runPrefetch();
});
document.getElementById("results-filter").addEventListener("input", renderPrefetchResults);
document.getElementById("results-group-by").addEventListener("change", () => {
  state.expandedGroups.clear();
  renderPrefetchResults();
});
document.getElementById("filter-hide-downloaded").addEventListener("change", renderPrefetchResults);

document.getElementById("btn-select-all").addEventListener("click", () => {
  for (const item of getVisiblePrefetchResults()) {
    state.selectedIds.add(itemKey(item));
  }
  renderPrefetchResults();
});

document.getElementById("btn-unselect-all").addEventListener("click", () => {
  for (const item of getVisiblePrefetchResults()) {
    state.selectedIds.delete(itemKey(item));
  }
  renderPrefetchResults();
});

window.downloadSingleResult = async (key) => {
  const item = state.prefetchResults.find((r) => itemKey(r) === key);
  if (!item) return;
  try {
    const res = await api("/api/downloads/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: [
          {
            source: item.source,
            source_id: item.source_id,
            name: item.name,
            url: item.url,
          },
        ],
      }),
    });
    toast(`Queued '${item.name}' for download`);
    renderQueueStatus(res.status);
  } catch (err) {
    toast(`Failed to queue download: ${err.message}`, "err");
  }
};

document.getElementById("btn-download-selected").addEventListener("click", async () => {
  const chosen = state.prefetchResults.filter((r) => state.selectedIds.has(itemKey(r)));
  if (!chosen.length) return;
  try {
    const res = await api("/api/downloads/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: chosen.map((c) => ({
          source: c.source,
          source_id: c.source_id,
          name: c.name,
          url: c.url,
        })),
      }),
    });
    toast(`Queued ${res.added} trail(s) for download`);
    state.selectedIds.clear();
    renderPrefetchResults();
    renderQueueStatus(res.status);
  } catch (err) {
    toast(`Failed to queue downloads: ${err.message}`, "err");
  }
});

/* ==================== POLITE DOWNLOAD QUEUE POLLING ==================== */
function renderQueueStatus(q) {
  const c = q.counts;
  const done = c.imported + c.duplicates + c.failed + c.cancelled;
  const pct = c.total ? Math.round((done / c.total) * 100) : 0;

  document.getElementById("queue-progress").style.width = `${pct}%`;
  document.getElementById("queue-stats").innerHTML = `
    <span>Imported: <b>${c.imported}</b></span>
    <span>Duplicates: <b>${c.duplicates}</b></span>
    <span>Failed: <b>${c.failed}</b></span>
    <span>Pending: <b>${c.pending + c.downloading}</b></span>
  `;

  const badge = document.getElementById("queue-badge");
  const activeCount = c.pending + c.downloading;
  if (activeCount > 0) {
    badge.textContent = activeCount;
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  let statusText = "Idle";
  if (q.paused) statusText = "Paused";
  else if (q.waiting_seconds) statusText = `Waiting ${q.waiting_seconds}s before next trail...`;
  else if (q.current_name) statusText = `Downloading: ${q.current_name}`;
  else if (c.total > 0 && activeCount === 0) statusText = `Finished (${done}/${c.total})`;
  document.getElementById("queue-status-text").textContent = statusText;

  const pauseBtn = document.getElementById("btn-queue-pause");
  pauseBtn.disabled = !q.running && !q.paused;
  pauseBtn.textContent = q.paused ? "Resume" : "Pause";
  document.getElementById("btn-queue-cancel").disabled = activeCount === 0;

  const listEl = document.getElementById("queue-list");
  if (!q.items.length) {
    listEl.innerHTML = `<div class="empty-state small">Selected trails will appear here with automatic pauses between downloads.</div>`;
  } else {
    listEl.innerHTML = [...q.items]
      .reverse()
      .map((it) => {
        let cls = "tag-new";
        if (it.status === "imported") cls = "tag-saved";
        else if (it.status.startsWith("duplicate")) cls = "tag-dup";
        else if (it.status === "error" || it.status === "cancelled") cls = "tag-err";
        return `
          <div class="queue-item">
            <div class="queue-item-top">
              <span>${escapeHtml(it.name)}</span>
              <span class="status-tag ${cls}">${escapeHtml(it.status)}</span>
            </div>
            <div class="queue-item-msg">${escapeHtml(it.message || "Waiting in queue...")}</div>
          </div>
        `;
      })
      .join("");
  }

  // Refresh library + map automatically whenever new trails finish importing
  if (c.imported > state.lastImportedCount) {
    state.lastImportedCount = c.imported;
    refreshLibrary();
    // Mark newly imported items in pre-fetch table
    const importedKeys = new Set(q.items.filter((i) => i.status === "imported").map((i) => `${i.source}::${i.source_id}`));
    let changed = false;
    for (const r of state.prefetchResults) {
      if (importedKeys.has(itemKey(r)) && !r.already_downloaded) {
        r.already_downloaded = true;
        changed = true;
      }
    }
    if (changed) renderPrefetchResults();
  }
}

document.getElementById("btn-queue-pause").addEventListener("click", async (e) => {
  const paused = e.target.textContent === "Resume";
  const res = await api(paused ? "/api/downloads/resume" : "/api/downloads/pause", { method: "POST" });
  renderQueueStatus(res);
});
document.getElementById("btn-queue-cancel").addEventListener("click", async () => {
  const res = await api("/api/downloads/cancel", { method: "POST" });
  renderQueueStatus(res);
});
document.getElementById("btn-queue-clear").addEventListener("click", async () => {
  const res = await api("/api/downloads/clear", { method: "POST" });
  state.lastImportedCount = res.counts.imported;
  renderQueueStatus(res);
});

function setServerStatus(online) {
  const pill = document.getElementById("server-pill");
  const exitBtn = document.getElementById("btn-shutdown");
  if (!pill) return;
  if (online) {
    pill.textContent = "● Server: Online";
    pill.classList.add("online");
    pill.classList.remove("offline");
    if (exitBtn) exitBtn.disabled = false;
  } else {
    pill.textContent = "● Server: Offline";
    pill.classList.remove("online");
    pill.classList.add("offline");
    if (exitBtn) exitBtn.disabled = true;
  }
}

document.getElementById("btn-shutdown").addEventListener("click", async () => {
  if (!confirm("Shut down the GPS Trail Manager local server?")) return;
  try {
    await api("/api/shutdown", { method: "POST" });
    setServerStatus(false);
    toast("Server is shutting down. You can close this browser tab.", "warn");
  } catch (err) {
    setServerStatus(false);
    toast("Server stopped.", "warn");
  }
});

async function pollQueue() {
  try {
    const [q, settingsRes] = await Promise.all([
      api("/api/downloads/status"),
      api("/api/settings"),
    ]);
    setServerStatus(true);
    renderQueueStatus(q);
    state.currentSettings = settingsRes.settings;
    updateWatcherUI(settingsRes.watcher);

    const events = settingsRes.watcher?.recent_events || [];
    if (events.length) {
      const latest = events[0];
      if (state.lastWatcherEventTs && latest.timestamp !== state.lastWatcherEventTs) {
        toast(
          `Watcher: ${latest.filename} — ${latest.message}`,
          latest.status === "imported" ? "ok" : latest.status.startsWith("duplicate") ? "warn" : "err"
        );
        if (latest.status === "imported") {
          refreshLibrary();
        }
      }
      state.lastWatcherEventTs = latest.timestamp;
    }
  } catch {
    setServerStatus(false);
  }
}

/* ==================== SETTINGS & WATCHER ==================== */
document.getElementById("watcher-pill").addEventListener("click", async () => {
  if (!state.currentSettings) return;
  const next = { ...state.currentSettings, watch_enabled: !state.currentSettings.watch_enabled };
  try {
    const res = await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(next),
    });
    state.currentSettings = res.settings;
    document.getElementById("set-watch-enabled").checked = res.settings.watch_enabled;
    updateWatcherUI(res.watcher);
    toast(
      res.watcher.running
        ? `Downloads Watcher enabled (${res.watcher.watch_dir})`
        : "Downloads Watcher disabled"
    );
  } catch (err) {
    toast(`Failed to toggle watcher: ${err.message}`, "err");
  }
});
function updateWatcherUI(watcher) {
  const pill = document.getElementById("watcher-pill");
  if (watcher?.running) {
    pill.textContent = "Watcher: Active";
    pill.classList.add("active");
    pill.title = `Watching ${watcher.watch_dir}`;
  } else {
    pill.textContent = "Watcher: Off";
    pill.classList.remove("active");
    pill.title = "Enable in Settings & Watcher";
  }

  const log = document.getElementById("watcher-log");
  const events = watcher?.recent_events || [];
  if (!events.length) {
    log.innerHTML = `<div class="muted small">No auto-imported files yet.</div>`;
  } else {
    log.innerHTML = events
      .map(
        (ev) => `
        <div class="watcher-row">
          <span><b>${escapeHtml(ev.filename)}</b> — ${escapeHtml(ev.message)}</span>
          <span class="muted small">${escapeHtml(ev.status)}</span>
        </div>
      `
      )
      .join("");
  }
}

async function loadSettingsUI() {
  const res = await api("/api/settings");
  const s = res.settings;
  state.currentSettings = s;
  const events = res.watcher?.recent_events || [];
  if (events.length) state.lastWatcherEventTs = events[0].timestamp;
  document.getElementById("set-trails-dir").value = s.trails_dir;
  document.getElementById("set-watch-enabled").checked = s.watch_enabled;
  document.getElementById("set-watch-dir").value = s.watch_dir;
  document.getElementById("set-watch-action").value = s.watch_action;
  document.getElementById("set-min-delay").value = s.polite_min_delay;
  document.getElementById("set-max-delay").value = s.polite_max_delay;
  document.getElementById("set-max-prefetch").value = s.max_prefetch_results;
  document.getElementById("discover-max").value = s.max_prefetch_results;
  document.getElementById("set-dedup-dist").value = s.spatial_dedup_distance_m;
  document.getElementById("set-dedup-len").value = Math.round(s.spatial_dedup_length_pct * 100);
  document.getElementById("set-brave-key").value = s.brave_api_key || "";
  document.getElementById("set-google-key").value = s.google_api_key || "";
  document.getElementById("set-google-cx").value = s.google_cx || "";
  updateWatcherUI(res.watcher);
}

document.getElementById("btn-save-settings").addEventListener("click", async () => {
  const payload = {
    trails_dir: document.getElementById("set-trails-dir").value.trim(),
    watch_enabled: document.getElementById("set-watch-enabled").checked,
    watch_dir: document.getElementById("set-watch-dir").value.trim(),
    watch_action: document.getElementById("set-watch-action").value,
    polite_min_delay: Number(document.getElementById("set-min-delay").value),
    polite_max_delay: Number(document.getElementById("set-max-delay").value),
    max_prefetch_results: Number(document.getElementById("set-max-prefetch").value),
    spatial_dedup_distance_m: Number(document.getElementById("set-dedup-dist").value),
    spatial_dedup_length_pct: Number(document.getElementById("set-dedup-len").value) / 100.0,
    brave_api_key: document.getElementById("set-brave-key").value.trim(),
    google_api_key: document.getElementById("set-google-key").value.trim(),
    google_cx: document.getElementById("set-google-cx").value.trim(),
  };
  try {
    const res = await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    updateWatcherUI(res.watcher);
    document.getElementById("discover-max").value = res.settings.max_prefetch_results;
    toast("Settings saved");
  } catch (err) {
    toast(`Save failed: ${err.message}`, "err");
  }
});

document.getElementById("btn-rescan").addEventListener("click", async () => {
  try {
    const res = await api("/api/library/scan", { method: "POST" });
    const c = res.counts;
    toast(`Rescan complete: ${c.imported} newly indexed, ${c.duplicate_exact} already in DB`);
    refreshLibrary();
  } catch (err) {
    toast(`Rescan failed: ${err.message}`, "err");
  }
});

/* ==================== SEND TO DEVICE MODAL ==================== */
let sendModalTrail = null;

function triggerDownload(trailId) {
  const a = document.createElement("a");
  a.href = `/api/trails/${trailId}/download`;
  a.download = "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function refreshUsbDevices() {
  const container = document.getElementById("usb-devices-list");
  container.innerHTML = `<div class="muted small">Scanning USB drives for Garmin devices...</div>`;
  try {
    const res = await api("/api/devices");
    const devs = res.usb_devices || [];
    if (!devs.length) {
      container.innerHTML = `
        <div class="muted small" style="padding:8px 10px; background:var(--bg); border-radius:6px; border:1px solid var(--border);">
          No Garmin USB mass-storage drive detected. If your Fenix is plugged in via MTP or not connected, use <b>Garmin Connect Web</b> or <b>Garmin Explore</b> below for wireless sync.
        </div>
      `;
      return;
    }
    container.innerHTML = devs
      .map(
        (d) => `
        <button class="device-btn device-btn-primary" type="button" data-target="${escapeHtml(d.target_dir)}">
          <strong>⌚ ${escapeHtml(d.name)} (${escapeHtml(d.drive)})</strong>
          <span class="muted small">Copy GPX directly to ${escapeHtml(d.target_dir)}</span>
        </button>
      `
      )
      .join("");

    container.querySelectorAll("button[data-target]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!sendModalTrail) return;
        try {
          const out = await api(`/api/trails/${sendModalTrail.id}/send-to-usb`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ target_dir: btn.dataset.target }),
          });
          toast(`Sent to Garmin! Copied to ${out.destination}`);
          closeSendModal();
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });
  } catch (err) {
    container.innerHTML = `<div class="muted small">Could not scan USB devices: ${escapeHtml(err.message)}</div>`;
  }
}

window.openSendModal = (trailId) => {
  const t = state.trails.find((x) => x.id === trailId);
  if (!t) return;
  sendModalTrail = t;
  document.getElementById("send-modal-trail-name").textContent = `${t.name} (${t.country} / ${t.state})`;
  document.getElementById("send-modal").classList.remove("hidden");
  refreshUsbDevices();
};

function closeSendModal() {
  document.getElementById("send-modal").classList.add("hidden");
  sendModalTrail = null;
}

document.getElementById("btn-close-send-modal").addEventListener("click", closeSendModal);
document.getElementById("send-modal").addEventListener("click", (e) => {
  if (e.target.id === "send-modal") closeSendModal();
});
document.getElementById("btn-refresh-usb").addEventListener("click", refreshUsbDevices);

document.getElementById("btn-send-garmin-connect").addEventListener("click", () => {
  if (!sendModalTrail) return;
  triggerDownload(sendModalTrail.id);
  window.open("https://connect.garmin.com/modern/courses", "_blank", "noopener");
  toast("GPX downloaded! Click 'Import' in Garmin Connect Courses to sync wirelessly to your Fenix.");
  closeSendModal();
});

document.getElementById("btn-send-garmin-explore").addEventListener("click", () => {
  if (!sendModalTrail) return;
  triggerDownload(sendModalTrail.id);
  window.open("https://explore.garmin.com/Map", "_blank", "noopener");
  toast("GPX downloaded! Import it into Garmin Explore to sync to your Fenix.");
  closeSendModal();
});

document.getElementById("btn-send-apple-phone").addEventListener("click", () => {
  if (!sendModalTrail) return;
  triggerDownload(sendModalTrail.id);
  toast("GPX downloaded! Transfer to your phone (AirDrop, iCloud/Drive, or email) to open in WorkOutDoors, Gaia GPS, or Garmin Connect.");
  closeSendModal();
});

document.getElementById("btn-send-strava").addEventListener("click", () => {
  if (!sendModalTrail) return;
  triggerDownload(sendModalTrail.id);
  window.open("https://www.strava.com/routes/new", "_blank", "noopener");
  toast("GPX downloaded! Upload it in Strava Routes.");
  closeSendModal();
});

/* ==================== TRAIL PREVIEW MODAL ==================== */
let previewMap = null;
let previewMapLoaded = false;
let previewItem = null;
let pendingPreviewData = null;

function ensurePreviewMap() {
  if (previewMap) return;
  previewMap = new maplibregl.Map({
    container: "preview-map",
    style: {
      version: 8,
      sources: {
        topo: {
          type: "raster",
          tiles: ["https://tile.opentopomap.org/{z}/{x}/{y}.png"],
          tileSize: 256,
          maxzoom: 17,
          attribution: "© OpenTopoMap • © OpenStreetMap",
        },
        satellite: {
          type: "raster",
          tiles: [
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          ],
          tileSize: 256,
          maxzoom: 18,
          attribution: "Tiles © Esri",
        },
      },
      layers: [
        { id: "p-topo", type: "raster", source: "topo", layout: { visibility: "visible" } },
        { id: "p-satellite", type: "raster", source: "satellite", layout: { visibility: "none" } },
      ],
    },
    center: [-111.48, 33.46],
    zoom: 11,
  });
  previewMap.addControl(new maplibregl.NavigationControl(), "top-right");
  previewMap.on("load", () => {
    previewMapLoaded = true;
    previewMap.addSource("preview-line", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    previewMap.addSource("preview-endpoints", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    previewMap.addSource("preview-hover-dot", {
      type: "geojson",
      data: { type: "FeatureCollection", features: [] },
    });
    previewMap.addLayer({
      id: "preview-line-casing",
      type: "line",
      source: "preview-line",
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": "#0b1116", "line-width": 7, "line-opacity": 0.8 },
    });
    previewMap.addLayer({
      id: "preview-line-main",
      type: "line",
      source: "preview-line",
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": "#ff6b2b", "line-width": 4 },
    });
    previewMap.addLayer({
      id: "preview-endpoints-circle",
      type: "circle",
      source: "preview-endpoints",
      paint: {
        "circle-color": ["match", ["get", "kind"], "S", "#22c55e", "#ef4444"],
        "circle-radius": 9.5,
        "circle-stroke-width": 2,
        "circle-stroke-color": "#ffffff",
      },
    });
    previewMap.addLayer({
      id: "preview-endpoints-label",
      type: "symbol",
      source: "preview-endpoints",
      layout: { "text-field": ["get", "kind"], "text-size": 10.5 },
      paint: { "text-color": "#ffffff" },
    });
    previewMap.addLayer({
      id: "preview-hover-dot-layer",
      type: "circle",
      source: "preview-hover-dot",
      paint: {
        "circle-color": "#38bdf8",
        "circle-radius": 7.5,
        "circle-stroke-width": 2.5,
        "circle-stroke-color": "#ffffff",
      },
    });
    if (pendingPreviewData) {
      applyPreviewData(pendingPreviewData);
      pendingPreviewData = null;
    }
  });
}

function applyPreviewData(data) {
  if (!previewMap || !previewMapLoaded) {
    pendingPreviewData = data;
    return;
  }
  previewMap.getSource("preview-line").setData({
    type: "Feature",
    geometry: data.geojson,
    properties: { name: data.name },
  });
  setMapEndpoints(previewMap, previewMapLoaded, "preview-endpoints", data.start, data.end);
  setMapHoverDot(previewMap, previewMapLoaded, "preview-hover-dot", null);
  previewMap.fitBounds(
    [
      [data.min_lon, data.min_lat],
      [data.max_lon, data.max_lat],
    ],
    { padding: 55, maxZoom: 15, duration: 500 }
  );
}

window.previewSearchResult = async (key) => {
  const item = state.prefetchResults.find((r) => itemKey(r) === key);
  if (!item) return;
  previewItem = item;

  document.getElementById("preview-title").textContent = item.name;
  document.getElementById("preview-meta").textContent = "Loading route geometry & elevation profile...";
  document.getElementById("btn-preview-download").disabled = true;
  document.getElementById("preview-elev-wrap").classList.add("hidden");
  document.getElementById("preview-modal").classList.remove("hidden");

  ensurePreviewMap();
  setTimeout(() => previewMap && previewMap.resize(), 60);

  try {
    const data = await api(
      `/api/discover/preview?source=${encodeURIComponent(item.source)}&source_id=${encodeURIComponent(item.source_id)}&name=${encodeURIComponent(item.name)}`
    );
    const metaParts = [
      `${data.state}, ${data.country}`,
      data.route_type || "One-Way",
      fmtDistWithType(data.distance_km, data.route_type),
      `Elev Gain: ${fmtElev(data.elevation_gain_m)}`,
    ];
    if (data.est_hike_min) metaParts.push(fmtDuration(data.est_hike_min));
    document.getElementById("preview-meta").textContent = metaParts.join(" • ");
    document.getElementById("btn-preview-download").disabled = false;
    applyPreviewData(data);

    const elevWrap = document.getElementById("preview-elev-wrap");
    elevWrap.classList.remove("hidden");
    const eStats = [];
    if (data.min_ele_m != null && data.max_ele_m != null) {
      eStats.push(`Elevation: ${fmtElev(data.min_ele_m)} → ${fmtElev(data.max_ele_m)}`);
    }
    if (data.avg_grade_pct != null) {
      eStats.push(`Grade: ${data.avg_grade_pct}% avg / ${data.max_grade_pct}% max`);
    }
    document.getElementById("preview-elev-stats").textContent = eStats.join(" • ");
    renderElevationChart(document.getElementById("preview-elev-chart"), data, (pt) => {
      setMapHoverDot(previewMap, previewMapLoaded, "preview-hover-dot", pt);
    });
  } catch (err) {
    document.getElementById("preview-meta").textContent = `Preview failed: ${err.message}`;
    toast(err.message, "err");
  }
};

function closePreviewModal() {
  document.getElementById("preview-modal").classList.add("hidden");
  previewItem = null;
}

document.getElementById("btn-close-preview-modal").addEventListener("click", closePreviewModal);
document.getElementById("preview-modal").addEventListener("click", (e) => {
  if (e.target.id === "preview-modal") closePreviewModal();
});

document.querySelectorAll("#preview-basemap-switcher .map-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#preview-basemap-switcher .map-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const chosen = btn.dataset.layer;
    if (previewMap && previewMapLoaded) {
      previewMap.setLayoutProperty("p-topo", "visibility", chosen === "topo" ? "visible" : "none");
      previewMap.setLayoutProperty("p-satellite", "visibility", chosen === "satellite" ? "visible" : "none");
    }
  });
});

document.getElementById("btn-preview-download").addEventListener("click", async () => {
  if (!previewItem) return;
  try {
    const res = await api("/api/downloads/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: [
          {
            source: previewItem.source,
            source_id: previewItem.source_id,
            name: previewItem.name,
            url: previewItem.url,
          },
        ],
      }),
    });
    toast(`Queued '${previewItem.name}' for download`);
    renderQueueStatus(res.status);
    closePreviewModal();
  } catch (err) {
    toast(err.message, "err");
  }
});

/* ==================== BOOT ==================== */
(async function boot() {
  initMap();
  await Promise.all([loadSources(), loadSettingsUI()]);
  setInterval(pollQueue, 1500);
})();
