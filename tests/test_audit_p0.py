"""Regression tests for the P0 security & runtime-crash audit fixes.

Covers:
- MTP device validation failing closed when no MTP device is detected (and requiring GARMIN folder).
- Secret redaction in outbound HTTP errors for YouTube / Google / Brave searches.
- Strict ID validation preventing URL path traversal in Strava, RideWithGPS, Waymarked, OSM, Swisstopo, and Federal adapters.
- Host-anchored RideWithGPS / CalTopo URL matching in /api/import-url.
- Frontend P0 fixes: exploreSearchResult no longer throws ReferenceError, previewSearchResult checks _previewGuard on success, renderQueueStatus updates bgTask without leaking refs and passes res (not res.status) on cancel, and Explore singleton bgTask clears superseded refs.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

TOKEN = "audit-p0-test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


# ----------------------------------------------------------- MTP fail-closed --

def test_mtp_validate_fails_closed_when_no_devices_detected():
    from app import devices

    with pytest.raises(PermissionError):
        devices._validate_mtp_file_ref(
            "mtp::FakePhone|Internal|GARMIN|Courses|evil.gpx", devices=[]
        )


def test_mtp_validate_rejects_non_garmin_root():
    from app import devices

    detected = [
        {
            "name": "Fenix",
            "drive": "mtp::Fenix|Primary",
            "target_dir": "mtp::Fenix|Primary|GARMIN|NewFiles",
        }
    ]
    with pytest.raises(ValueError, match="GARMIN"):
        devices._validate_mtp_file_ref(
            "mtp::Fenix|Primary|DCIM|Courses|evil.gpx", devices=detected
        )
    # Valid MTP reference on detected device still succeeds.
    assert devices._validate_mtp_file_ref(
        "mtp::Fenix|Primary|GARMIN|Courses|ok.gpx", devices=detected
    ) == ("Fenix", "Primary", "GARMIN", "Courses", "ok.gpx")


# ----------------------------------------------------------- Secret redaction -

def test_ideas_and_web_search_do_not_leak_api_keys_on_http_error(monkeypatch):
    from app import ideas, web_search
    from app.config import AppSettings

    yt_secret = "AIzaSySUPER_SECRET_YOUTUBE_KEY_999"
    google_secret = "AIzaSySUPER_SECRET_GOOGLE_KEY_888"

    def _boom_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, request=request, text="Forbidden")

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(_boom_transport)

    def _fake_client(**kw):
        return real_client(
            transport=transport, **{k: v for k, v in kw.items() if k != "transport"}
        )

    monkeypatch.setattr(ideas.httpx, "AsyncClient", _fake_client)
    monkeypatch.setattr(web_search.httpx, "AsyncClient", _fake_client)

    _, yt_err = asyncio.run(ideas._search_youtube("Sedona", "year", yt_secret))
    assert yt_err is not None
    assert "403" in yt_err
    assert yt_secret not in yt_err

    cfg = AppSettings(google_api_key=google_secret, google_cx="cx123")
    _, g_err = asyncio.run(ideas._search_social_web("Sedona", "year", cfg))
    assert g_err is not None
    assert "403" in g_err
    assert google_secret not in g_err

    ws = asyncio.run(web_search.search_web_trails("Sedona", cfg))
    assert ws["error"] is not None
    assert "403" in ws["error"]
    assert google_secret not in ws["error"]


# ----------------------------------------------------------- ID validation ----

@pytest.mark.parametrize(
    "bad_id",
    ["../athlete", "123/../../etc", "123?foo=bar", "abc", "", "123#frag"],
)
def test_external_adapters_reject_malicious_ids(bad_id):
    from app.config import AppSettings
    from app.sources.federal_trails import (
        BLMTrailsAdapter,
        NPSTrailsAdapter,
        USFSTrailsAdapter,
        USGSTrailsAdapter,
    )
    from app.sources.osm_park import OSMParkTrailsAdapter
    from app.sources.regional_trails import SwissMobilTrailsAdapter
    from app.sources.ridewithgps import RideWithGPSAdapter
    from app.sources.waymarked import WaymarkedAdapter
    from app.strava import download_strava_item_gpx

    settings = AppSettings(
        strava_client_id="1",
        strava_client_secret="sec",
        strava_refresh_token="ref",
    )

    with pytest.raises(ValueError):
        asyncio.run(download_strava_item_gpx("Routes", bad_id, "X", settings))
    with pytest.raises(ValueError):
        asyncio.run(RideWithGPSAdapter().download_gpx(bad_id))
    with pytest.raises(ValueError):
        asyncio.run(WaymarkedAdapter("hiking", "Hiking").download_gpx(bad_id))
    with pytest.raises(ValueError):
        asyncio.run(OSMParkTrailsAdapter().download_gpx(f"osm_{bad_id}"))
    with pytest.raises(ValueError):
        asyncio.run(NPSTrailsAdapter().download_gpx(f"nps_{bad_id}"))
    with pytest.raises(ValueError):
        asyncio.run(USFSTrailsAdapter().download_gpx(f"usfs_{bad_id}"))
    with pytest.raises(ValueError):
        asyncio.run(USGSTrailsAdapter().download_gpx(f"usgs_{bad_id}"))
    with pytest.raises(ValueError):
        asyncio.run(BLMTrailsAdapter().download_gpx(f"blm_{bad_id}"))


@pytest.mark.parametrize(
    "bad_fid",
    ["../athlete", "123/../../etc", "123?foo=bar", "", "123#frag", "..123"],
)
def test_swisstopo_rejects_traversal_and_special_chars_in_feature_id(bad_fid):
    from app.sources.regional_trails import SwissMobilTrailsAdapter

    with pytest.raises(ValueError):
        asyncio.run(
            SwissMobilTrailsAdapter().download_gpx(f"ch_wanderland_{bad_fid}")
        )


# ----------------------------------------------------------- URL anchoring ----

def test_import_url_does_not_hijack_non_ridewithgps_or_caltopo_hosts(monkeypatch):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app import main
    from app.config import AppSettings

    fetched_urls: list[str] = []

    async def fake_validate(url: str) -> str:
        return url

    async def fake_fetch(url: str, **kw):
        fetched_urls.append(url)
        raise main.ResponseTooLargeError("stop-here")

    monkeypatch.setattr(main, "validate_public_url", fake_validate)
    monkeypatch.setattr(main, "fetch_public_url_capped", fake_fetch)
    monkeypatch.setattr(main, "load_settings", lambda: AppSettings())

    def boom_source(*a, **kw):
        raise AssertionError("RideWithGPS adapter must not be called for non-RWGPS host")

    monkeypatch.setattr(main, "get_source", boom_source)

    client = TestClient(main.app, base_url="http://127.0.0.1:8765")
    for sneaky in (
        "https://example.org/mirror/caltopo.com/m/ABCD",
        "https://example.org/?ref=ridewithgps.com/routes/12345",
        "https://evil-caltopo.com/m/ABCD",
    ):
        fetched_urls.clear()
        res = client.post("/api/import-url", headers=AUTH, json={"url": sneaky})
        assert res.status_code == 400
        assert fetched_urls == [sneaky]


# ----------------------------------------------------------- Frontend P0 ------

def test_frontend_p0_fixes_present_in_app_js():
    js = (
        Path(__file__).resolve().parent.parent / "app" / "static" / "app.js"
    ).read_text(encoding="utf-8")

    # 1. exploreSearchResult must not reference undefined `token`.
    start = js.index("window.exploreSearchResult = async")
    end = js.index("window.previewSearchResult = async")
    explore_fn = js[start:end]
    assert "_previewGuard.isCurrent(token)" not in explore_fn

    # 2. previewSearchResult must check _previewGuard.isCurrent(token) in try path.
    p_end = js.index("function closePreviewModal")
    preview_fn = js[end:p_end]
    try_block = preview_fn[preview_fn.index("try {"):preview_fn.index("} catch")]
    assert "if (!_previewGuard.isCurrent(token)) return;" in try_block

    # 3. renderQueueStatus must not pass res.status on cancel and must update existing downloads bgTask.
    q_start = js.index("function renderQueueStatus")
    q_end = js.index("document.getElementById(\"btn-queue-pause\")")
    q_fn = js[q_start:q_end]
    assert "renderQueueStatus(res.status)" not in q_fn
    assert "renderQueueStatus(res);" in q_fn
    assert 'if (bgTasks.has("downloads"))' in q_fn
    assert 'bgTaskUpdate("downloads", dlLabel)' in q_fn

    # 4. Explore singleton bgTask clears superseded refs before bgTaskStart.
    assert 'bgTasks.delete("explore");' in js
