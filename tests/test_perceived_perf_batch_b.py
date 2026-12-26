"""Perceived-perf Batch B: gallery thumbnails + immutable cache headers,
immediate loading states, and the snapshot dialog pipeline.

Backend is exercised through TestClient with the snapshot store in a
tmp dir; frontend behavior is pinned by wiring assertions on app.js /
index.html / styles.css (the repo's established pattern for UI code
that needs a real canvas/WebGL to run).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TOKEN = "test-token-batch-b"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROOT = Path(__file__).parent.parent
APP_JS = ROOT / "app" / "static" / "app.js"
INDEX_HTML = ROOT / "app" / "static" / "index.html"
STYLES = ROOT / "app" / "static" / "styles.css"

PNG_IMG = b"\x89PNG\r\n\x1a\n" + b"P" * 4000
JPEG_IMG = b"\xff\xd8\xff\xe0" + b"J" * 3000
THUMB = b"\xff\xd8\xff\xe0" + b"T" * 500
META = {"title": "Batch B", "coordLat": 33.4, "coordLon": -112.0}
CACHE_CONTROL = "private, max-age=31536000, immutable"


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app import snapshots
    from app.main import app

    monkeypatch.setattr(snapshots, "SNAPSHOTS_DIR", tmp_path / "snapshots")
    return TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def _save(client, image=PNG_IMG, thumb=None, meta=None):
    files = {"file": ("snapshot.png", image, "image/png")}
    if thumb is not None:
        files["thumb"] = ("thumb.jpg", thumb, "image/jpeg")
    return client.post(
        "/api/snapshots", headers=AUTH, files=files,
        data={"meta": json.dumps(meta or META)},
    )


# ------------------------------------------------------------ thumbnails

def test_save_with_thumb_stores_and_serves_it(client, tmp_path):
    res = _save(client, thumb=THUMB)
    assert res.status_code == 200, res.text
    record = res.json()["snapshot"]
    sid = record["id"]
    assert record["hasThumb"] is True
    assert record["thumbSize"] == len(THUMB)
    files = sorted(p.name for p in (tmp_path / "snapshots").iterdir())
    assert files == sorted([f"{sid}.png", f"{sid}.json", f"{sid}.thumb.jpg"])

    listing = client.get("/api/snapshots", headers=AUTH).json()
    assert listing["items"][0]["hasThumb"] is True
    assert listing["items"][0]["thumbSize"] == len(THUMB)
    assert listing["totalBytes"] == len(PNG_IMG) + len(THUMB)

    thumb = client.get(f"/api/snapshots/{sid}/thumb", headers=AUTH)
    assert thumb.status_code == 200
    assert thumb.content == THUMB
    assert thumb.headers["content-type"].startswith("image/jpeg")

    # Delete removes image + sidecar + thumb.
    assert client.delete(f"/api/snapshots/{sid}", headers=AUTH).status_code == 200
    assert list((tmp_path / "snapshots").iterdir()) == []


def test_legacy_snapshot_thumb_falls_back_then_backfills(client):
    record = _save(client).json()["snapshot"]  # no thumb: legacy item
    sid = record["id"]
    assert record["hasThumb"] is False and record["thumbSize"] == 0

    fallback = client.get(f"/api/snapshots/{sid}/thumb", headers=AUTH)
    assert fallback.status_code == 200
    assert fallback.content == PNG_IMG  # original, so the grid renders
    assert fallback.headers["content-type"].startswith("image/png")
    image = client.get(f"/api/snapshots/{sid}/image", headers=AUTH)
    assert fallback.headers["etag"] == image.headers["etag"]

    backfill = client.post(
        f"/api/snapshots/{sid}/thumb", headers=AUTH,
        files={"file": ("thumb.jpg", THUMB, "image/jpeg")},
    )
    assert backfill.status_code == 200, backfill.text
    assert backfill.json()["snapshot"]["hasThumb"] is True
    assert backfill.json()["snapshot"]["thumbSize"] == len(THUMB)

    thumb = client.get(f"/api/snapshots/{sid}/thumb?v=1", headers=AUTH)
    assert thumb.content == THUMB
    assert thumb.headers["etag"] != fallback.headers["etag"]
    listing = client.get("/api/snapshots", headers=AUTH).json()
    assert listing["items"][0]["hasThumb"] is True


def test_invalid_thumb_at_save_is_ignored_not_fatal(client):
    # Non-JPEG thumb and oversize thumb: snapshot still saves, no thumb.
    for bad in (PNG_IMG, b"\xff\xd8\xff" + b"X" * (512 * 1024)):
        res = _save(client, thumb=bad)
        assert res.status_code == 200, res.text
        assert res.json()["snapshot"]["hasThumb"] is False


def test_backfill_rejects_bad_thumb_and_unknown_id(client):
    sid = _save(client).json()["snapshot"]["id"]
    res = client.post(
        f"/api/snapshots/{sid}/thumb", headers=AUTH,
        files={"file": ("thumb.png", PNG_IMG, "image/png")},
    )
    assert res.status_code == 400
    res = client.post(
        f"/api/snapshots/{sid}/thumb", headers=AUTH,
        files={"file": ("thumb.jpg", b"\xff\xd8\xff" + b"X" * (512 * 1024), "image/jpeg")},
    )
    assert res.status_code == 413
    for bad_id in ("0" * 32, "not-a-uuid", "..%2F..%2Fsettings"):
        assert client.get(f"/api/snapshots/{bad_id}/thumb", headers=AUTH).status_code == 404
        assert client.post(
            f"/api/snapshots/{bad_id}/thumb", headers=AUTH,
            files={"file": ("thumb.jpg", THUMB, "image/jpeg")},
        ).status_code == 404


def test_thumb_endpoints_require_auth(client):
    sid = _save(client, thumb=THUMB).json()["snapshot"]["id"]
    assert client.get(f"/api/snapshots/{sid}/thumb").status_code == 401
    assert client.post(
        f"/api/snapshots/{sid}/thumb",
        files={"file": ("thumb.jpg", THUMB, "image/jpeg")},
    ).status_code == 401


# ------------------------------------------------- immutable cache / ETag

@pytest.mark.parametrize("kind", ["image", "thumb"])
def test_snapshot_bytes_are_immutable_with_etag_304(client, kind):
    sid = _save(client, thumb=THUMB).json()["snapshot"]["id"]
    res = client.get(f"/api/snapshots/{sid}/{kind}", headers=AUTH)
    assert res.status_code == 200
    assert res.headers["cache-control"] == CACHE_CONTROL
    etag = res.headers["etag"]
    assert etag.startswith('"') and sid in etag and kind in etag

    for header in (etag, f"W/{etag}", f'"other", {etag}', "*"):
        reval = client.get(
            f"/api/snapshots/{sid}/{kind}",
            headers={**AUTH, "If-None-Match": header},
        )
        assert reval.status_code == 304, header
        assert reval.content == b""
        assert reval.headers["cache-control"] == CACHE_CONTROL
        assert reval.headers["etag"] == etag

    stale = client.get(
        f"/api/snapshots/{sid}/{kind}",
        headers={**AUTH, "If-None-Match": '"stale-etag"'},
    )
    assert stale.status_code == 200 and stale.content


def test_image_and_thumb_etags_differ(client):
    sid = _save(client, image=JPEG_IMG, thumb=THUMB).json()["snapshot"]["id"]
    image = client.get(f"/api/snapshots/{sid}/image", headers=AUTH)
    thumb = client.get(f"/api/snapshots/{sid}/thumb", headers=AUTH)
    assert image.headers["etag"] != thumb.headers["etag"]
    assert image.content == JPEG_IMG and thumb.content == THUMB


# ------------------------------------------------------- frontend wiring

@pytest.fixture(scope="module")
def js() -> str:
    return APP_JS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


def test_gallery_grid_uses_thumbs_with_legacy_backfill(js):
    assert "SNAPSHOT_THUMB_MAX_PX = 400" in js
    assert "/thumb${item.hasThumb ? \"?v=1\" : \"\"}" in js
    assert 'data-legacy-thumb' in js
    assert "_wireLegacyThumbBackfill" in js
    assert "api(`/api/snapshots/${item.id}/thumb`" in js
    assert 'form.append("thumb", thumb, "thumb.jpg")' in js
    assert "_makeThumbBlob" in js and '"image/jpeg", 0.8' in js
    # The grid must not point at full-size originals any more.
    card = js[js.index("function _galleryCardHtml"):js.index("/* Legacy backfill")]
    assert "/image" not in card


def test_snapshot_pipeline_no_base64_and_cached_tagged_blob(js):
    section = js[js.index("/* ==================== MAP SNAPSHOT"):
                 js.index("/* ==================== MAP RIGHT-CLICK")]
    assert "rawMapDataUrl" not in section
    assert "toDataURL" not in section
    assert "rawCanvas" in section
    assert "URL.createObjectURL" in section
    assert "taggedCache" in section
    # Cache key covers footer state + format + GPS toggle.
    assert '${snapshotState.compositeKey}|${fmt}|${includeGps ? "gps" : "nogps"}' in section
    # Format/GPS toggles only pre-encode the cached combo; they do not
    # rebuild the composite or re-encode the preview.
    assert 'snapshot-format").addEventListener("change", _preencodeSnapshotBlob)' in section
    assert "_preencodeSnapshotBlob(); // cached per GPS combo" in section
    # Modal shell shows before the WebGL capture resolves.
    open_fn = section[section.index("async function openMapSnapshot"):]
    assert open_fn.index('snapshot-modal").classList.remove("hidden")') < \
        open_fn.index("targetMap.once(\"render\"")
    assert open_fn.index("_showSnapshotLoading(\"Capturing map…\")") < \
        open_fn.index("targetMap.once(\"render\"")
    # Raw capture preview precedes the async composite.
    assert open_fn.index("_setSnapshotPreview(rawBlob, null)") < \
        open_fn.index("await _renderSnapshotComposite()")


def test_immediate_loading_states(js, html):
    # Shared busy/skeleton helpers with a11y.
    assert "function _setBtnBusy" in js
    assert 'btn.setAttribute("aria-busy", "true")' in js
    assert "function _loadingShellHtml" in js
    assert js.count("_setAriaBusy(") >= 10
    # Initial library list is a loading shell, not "No trails yet".
    assert 'id="trail-list" class="trail-list" aria-busy="true"' in html
    assert "Loading your trails…" in html
    assert '<span id="lib-count">Loading trails…</span>' in html
    assert "libraryLoaded" in js and "initialLoading" in js
    # Editor opens immediately with a loading overlay + stale guard.
    assert 'id="editor-loading"' in html
    editor_open = js[js.index("window.openGpxEditor"):]
    assert editor_open.index('editor-modal").classList.remove("hidden")') < \
        editor_open.index("/editable`")
    assert "_editorOpenSeq" in js
    # Trips first load skeleton + retry; trip open shell.
    assert 'Loading your trips…' in js
    assert 'data-trip-action="retry-trips"' in js
    assert "Loading trip trails…" in js
    # Gallery grid skeleton + Load-more busy.
    assert "Loading snapshots…" in js
    assert "skeleton-gallery-card" in js
    # Save/send buttons disable with spinner labels.
    for label in ("Saving…", "Sending…", "Exporting…", "Uploading…",
                  "Downloading…", "Copying…", "Deleting…", "Adding…"):
        assert label in js, label
    assert "_runSendAction" in js


def test_loading_css_and_no_inline_onclick(js, html):
    css = STYLES.read_text(encoding="utf-8")
    for cls in (".btn-spinner", ".loading-shell", ".skeleton",
                ".skeleton-row", ".skeleton-card", ".skeleton-gallery-card",
                ".map-loading-overlay"):
        assert cls in css, cls
    assert "onclick=" not in js
    assert "onclick=" not in html
