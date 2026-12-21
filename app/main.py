from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import AppSettings, load_settings, save_settings
from app.database import (
    get_existing_source_ids,
    get_library_summary,
    get_trail_by_id,
    init_db,
    list_trails,
    update_trail_meta,
)
from app.devices import copy_gpx_to_device, detect_usb_gps_devices
from app.downloader import download_manager
from app.organizer import delete_trail, enrich_library_trails, ingest_gpx_bytes, scan_library_folder
from app.sources import get_source, list_sources
from app.threading_pool import MAX_WORKERS, get_worker_pool, shutdown_worker_pool
from app.watcher import downloads_watcher

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    settings = load_settings()
    downloads_watcher.sync_with_settings(settings)
    yield
    downloads_watcher.stop()
    shutdown_worker_pool()


app = FastAPI(title="GPS Trail Manager", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class EnqueueItem(BaseModel):
    source: str
    source_id: str
    name: str
    url: str = ""


class EnqueueRequest(BaseModel):
    items: list[EnqueueItem]


class SendToDeviceRequest(BaseModel):
    target_dir: str | None = None


class ImportUrlRequest(BaseModel):
    url: str
    allow_spatial_duplicate: bool = False


class TrailMetaRequest(BaseModel):
    user_rating: int | None = None
    notes: str | None = None


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
def api_health() -> dict[str, str]:
    return {"app": "gps-trail-manager", "status": "ok"}


@app.post("/api/shutdown")
def api_shutdown() -> dict[str, str]:
    import signal
    import threading
    import time
    from app.config import DATA_DIR

    def _stop_soon() -> None:
        time.sleep(0.35)
        downloads_watcher.stop()
        runtime_file = DATA_DIR / "runtime.json"
        try:
            if runtime_file.exists():
                runtime_file.unlink()
        except Exception:
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_stop_soon, daemon=True).start()
    return {"status": "shutting_down"}


@app.get("/api/summary")
def api_summary() -> dict[str, Any]:
    summary = get_library_summary()
    summary["watcher"] = downloads_watcher.get_status()
    summary["settings"] = load_settings().model_dump()
    return summary


@app.get("/api/trails")
def api_list_trails(
    q: str | None = Query(default=None),
    country: str | None = Query(default=None),
    state: str | None = Query(default=None),
    source: str | None = Query(default=None),
) -> dict[str, Any]:
    trails = list_trails(q=q, country=country, state=state, source=source, include_geojson=False)
    return {"count": len(trails), "trails": trails}


@app.get("/api/trails/geojson")
def api_trails_geojson(
    q: str | None = Query(default=None),
    country: str | None = Query(default=None),
    state: str | None = Query(default=None),
    source: str | None = Query(default=None),
) -> dict[str, Any]:
    trails = list_trails(q=q, country=country, state=state, source=source, include_geojson=True)
    point_features: list[dict[str, Any]] = []
    line_features: list[dict[str, Any]] = []

    for t in trails:
        props = {
            "id": t["id"],
            "name": t["name"],
            "country": t["country"],
            "state": t["state"],
            "source": t["source"],
            "distance_km": t["distance_km"],
            "elevation_gain_m": t["elevation_gain_m"],
            "route_type": t.get("route_type") or "One-Way",
            "user_rating": t.get("user_rating"),
            "filename": t["filename"],
            "file_path": t["file_path"],
            "min_lat": t["min_lat"],
            "max_lat": t["max_lat"],
            "min_lon": t["min_lon"],
            "max_lon": t["max_lon"],
            "start_lat": t["start_lat"],
            "start_lon": t["start_lon"],
        }
        point_features.append(
            {
                "type": "Feature",
                "id": t["id"],
                "geometry": {
                    "type": "Point",
                    "coordinates": [t["center_lon"], t["center_lat"]],
                },
                "properties": props,
            }
        )
        line_features.append(
            {
                "type": "Feature",
                "id": t["id"],
                "geometry": t["geojson"],
                "properties": props,
            }
        )

    return {
        "points": {"type": "FeatureCollection", "features": point_features},
        "lines": {"type": "FeatureCollection", "features": line_features},
    }


@app.get("/api/trails/{trail_id}")
def api_get_trail(trail_id: int) -> dict[str, Any]:
    trail = get_trail_by_id(trail_id, include_geojson=True)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    return trail


@app.get("/api/trails/{trail_id}/profile")
def api_get_trail_profile(trail_id: int) -> dict[str, Any]:
    from app.gpx_utils import extract_elevation_profile

    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")
    prof = extract_elevation_profile(path.read_bytes())
    return {"trail_id": trail_id, "name": trail["name"], **prof}


@app.get("/api/trails/{trail_id}/download")
def api_download_trail(trail_id: int) -> FileResponse:
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")
    return FileResponse(
        path=str(path),
        media_type="application/gpx+xml",
        filename=trail["filename"],
    )


@app.post("/api/trails/{trail_id}/reveal")
def api_reveal_trail(trail_id: int) -> dict[str, str]:
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")

    if sys.platform == "win32":
        norm_path = os.path.normpath(str(path.resolve()))
        subprocess.Popen(f'explorer /select,"{norm_path}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])
    return {"status": "ok", "path": str(path)}


@app.delete("/api/trails/{trail_id}")
def api_delete_trail(trail_id: int, delete_file: bool = Query(default=True)) -> dict[str, Any]:
    ok = delete_trail(trail_id, delete_file=delete_file)
    if not ok:
        raise HTTPException(status_code=404, detail="Trail not found")
    return {"deleted": True, "id": trail_id}


@app.get("/api/devices")
def api_list_devices() -> dict[str, Any]:
    return {"usb_devices": detect_usb_gps_devices()}


@app.post("/api/trails/{trail_id}/send-to-usb")
def api_send_to_usb(trail_id: int, req: SendToDeviceRequest) -> dict[str, Any]:
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    src_path = Path(trail["file_path"])
    if not src_path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")

    target_dir = (req.target_dir or "").strip()
    if not target_dir:
        devices = detect_usb_gps_devices()
        if not devices:
            raise HTTPException(
                status_code=404,
                detail="No Garmin USB drive detected. Plug in your watch or use Garmin Connect / Explore.",
            )
        target_dir = devices[0]["target_dir"]

    try:
        dest = copy_gpx_to_device(src_path, target_dir)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to copy GPX to device: {exc}")

    return {"status": "sent", "destination": str(dest), "filename": dest.name}


@app.post("/api/import")
async def api_import_files(
    files: list[UploadFile] = File(...),
    allow_spatial_duplicate: bool = Form(default=False),
) -> dict[str, Any]:
    import asyncio

    settings = load_settings()
    raw_items = [(upload.filename or "upload.gpx", await upload.read()) for upload in files]

    loop = asyncio.get_running_loop()
    pool = get_worker_pool()

    def _ingest_one(item: tuple[str, bytes]) -> dict[str, Any]:
        fname, content = item
        res = ingest_gpx_bytes(
            data=content,
            original_filename=fname,
            source="upload",
            allow_spatial_duplicate=allow_spatial_duplicate,
            settings=settings,
        )
        return {"filename": fname, **res.to_dict()}

    results = await asyncio.gather(
        *(loop.run_in_executor(pool, _ingest_one, item) for item in raw_items)
    )
    return {"results": list(results), "worker_threads": MAX_WORKERS}


@app.post("/api/import-url")
async def api_import_url(req: ImportUrlRequest) -> dict[str, Any]:
    import re
    import httpx
    from app.sources.base import USER_AGENT

    raw_url = req.url.strip()
    if not raw_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Please enter a valid http(s) URL.")

    settings = load_settings()

    # Handle RideWithGPS route URLs directly via our adapter
    rw_match = re.search(r"ridewithgps\.com/routes/(\d+)", raw_url)
    if rw_match:
        rid = rw_match.group(1)
        adapter = get_source("ridewithgps")
        try:
            gpx_bytes, fname = await adapter.download_gpx(rid, f"RideWithGPS {rid}")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to fetch RideWithGPS route: {exc}")
        res = ingest_gpx_bytes(
            data=gpx_bytes,
            original_filename=fname,
            source="ridewithgps",
            source_id=rid,
            source_url=raw_url,
            allow_spatial_duplicate=req.allow_spatial_duplicate,
            settings=settings,
        )
        return res.to_dict()

    # Handle CalTopo shared map URLs (https://caltopo.com/m/XXXX -> /m/XXXX.gpx)
    fetch_url = raw_url
    source_tag = "url_import"
    source_id = None
    ct_match = re.search(r"caltopo\.com/m/([A-Za-z0-9]+)", raw_url)
    if ct_match:
        map_id = ct_match.group(1)
        fetch_url = f"https://caltopo.com/m/{map_id}.gpx"
        source_tag = "caltopo"
        source_id = map_id

    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=25.0,
            follow_redirects=True,
        ) as client:
            resp = await client.get(fetch_url)
            resp.raise_for_status()
            data = resp.content
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to download GPX from URL: {exc}")

    fname = Path(fetch_url.split("?")[0]).name or "imported.gpx"
    if not fname.lower().endswith(".gpx"):
        fname += ".gpx"

    res = ingest_gpx_bytes(
        data=data,
        original_filename=fname,
        source=source_tag,
        source_id=source_id,
        source_url=raw_url,
        allow_spatial_duplicate=req.allow_spatial_duplicate,
        settings=settings,
    )
    return res.to_dict()


@app.post("/api/library/scan")
def api_scan_library() -> dict[str, Any]:
    counts = scan_library_folder()
    return {"status": "ok", "counts": counts}


@app.post("/api/library/enrich")
def api_enrich_library() -> dict[str, Any]:
    counts = enrich_library_trails()
    return {"status": "ok", "counts": counts}


@app.patch("/api/trails/{trail_id}/meta")
def api_update_trail_meta(trail_id: int, req: TrailMetaRequest) -> dict[str, Any]:
    updated = update_trail_meta(trail_id, user_rating=req.user_rating, notes=req.notes)
    if not updated:
        raise HTTPException(status_code=404, detail="Trail not found")
    return updated


@app.get("/api/sources")
def api_sources() -> dict[str, Any]:
    return {"sources": list_sources()}


@app.get("/api/discover/search")
async def api_discover_search(
    source: str = Query(default="all"),
    query: str = Query(..., min_length=1),
    max_results: int | None = Query(default=None, ge=10, le=1000),
) -> dict[str, Any]:
    import asyncio
    from app.sources import SOURCES

    settings = load_settings()
    limit = max_results or settings.max_prefetch_results

    if source == "all":
        from app.web_search import search_web_trails

        per_source_limit = max(25, min(100, limit))

        async def _run_one(sid: str):
            adapter = SOURCES[sid]
            try:
                items = await adapter.search(query=query, max_results=per_source_limit)
                return sid, adapter.label, items, None
            except Exception as exc:
                return sid, adapter.label, [], str(exc)

        source_tasks = [_run_one(sid) for sid in SOURCES]
        web_task = search_web_trails(query, settings)
        all_done = await asyncio.gather(*source_tasks, web_task)
        outcomes = all_done[:-1]
        web_results = all_done[-1]

        payload: list[dict[str, Any]] = []
        source_summary: list[dict[str, Any]] = []

        for sid, label, items, err in outcomes:
            existing_ids = get_existing_source_ids(sid)
            for item in items:
                item.already_downloaded = item.source_id in existing_ids
                row = item.to_dict()
                row["source_label"] = label
                payload.append(row)
            source_summary.append(
                {"source": sid, "label": label, "count": len(items), "error": err}
            )

        return {
            "source": "all",
            "query": query,
            "count": len(payload),
            "source_summary": source_summary,
            "web_results": web_results,
            "results": payload,
        }

    try:
        adapter = get_source(source)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"Unknown source: {source}")

    try:
        items = await adapter.search(query=query, max_results=limit)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Search failed for {adapter.label}: {exc}")

    existing_ids = get_existing_source_ids(source)
    payload = []
    for item in items:
        item.already_downloaded = item.source_id in existing_ids
        row = item.to_dict()
        row["source_label"] = adapter.label
        payload.append(row)

    return {
        "source": source,
        "query": query,
        "count": len(payload),
        "source_summary": [
            {"source": source, "label": adapter.label, "count": len(payload), "error": None}
        ],
        "results": payload,
    }


@app.get("/api/discover/preview")
async def api_discover_preview(
    source: str = Query(...),
    source_id: str = Query(...),
    name: str = Query(default="Trail"),
) -> dict[str, Any]:
    from app.elevation import enrich_gpx_elevation
    from app.geocoder import reverse_geocode_offline
    from app.gpx_utils import extract_elevation_profile, parse_gpx_bytes

    try:
        adapter = get_source(source)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"Unknown source: {source}")

    try:
        gpx_bytes, fname = await adapter.download_gpx(source_id, fallback_name=name)
        parsed = parse_gpx_bytes(gpx_bytes, fallback_name=fname, override_name=name)
        if parsed.elevation_gain_m == 0.0 and parsed.elevation_loss_m == 0.0:
            enriched, did = enrich_gpx_elevation(gpx_bytes)
            if did:
                gpx_bytes = enriched
                parsed = parse_gpx_bytes(gpx_bytes, fallback_name=fname, override_name=name)
        country, state = reverse_geocode_offline(parsed.start_lat, parsed.start_lon)
        prof = extract_elevation_profile(gpx_bytes)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not preview trail: {exc}")

    return {
        "source": source,
        "source_id": source_id,
        "name": parsed.name,
        "country": country,
        "state": state,
        "route_type": parsed.route_type,
        "distance_km": parsed.distance_km,
        "elevation_gain_m": parsed.elevation_gain_m,
        "elevation_loss_m": parsed.elevation_loss_m,
        "min_lat": parsed.min_lat,
        "max_lat": parsed.max_lat,
        "min_lon": parsed.min_lon,
        "max_lon": parsed.max_lon,
        "geojson": json.loads(parsed.geojson_str),
        **prof,
    }


@app.post("/api/downloads/enqueue")
async def api_downloads_enqueue(req: EnqueueRequest) -> dict[str, Any]:
    if not req.items:
        raise HTTPException(status_code=400, detail="No items selected.")
    return await download_manager.enqueue([it.model_dump() for it in req.items])


@app.get("/api/downloads/status")
def api_downloads_status() -> dict[str, Any]:
    return download_manager.get_status()


@app.post("/api/downloads/pause")
def api_downloads_pause() -> dict[str, Any]:
    return download_manager.pause()


@app.post("/api/downloads/resume")
def api_downloads_resume() -> dict[str, Any]:
    return download_manager.resume()


@app.post("/api/downloads/cancel")
def api_downloads_cancel() -> dict[str, Any]:
    return download_manager.cancel()


@app.post("/api/downloads/clear")
def api_downloads_clear() -> dict[str, Any]:
    return download_manager.clear_finished()


@app.get("/api/settings")
def api_get_settings() -> dict[str, Any]:
    return {
        "settings": load_settings().model_dump(),
        "watcher": downloads_watcher.get_status(),
    }


@app.put("/api/settings")
def api_put_settings(new_settings: AppSettings) -> dict[str, Any]:
    saved = save_settings(new_settings)
    downloads_watcher.sync_with_settings(saved)
    return {
        "settings": saved.model_dump(),
        "watcher": downloads_watcher.get_status(),
    }
