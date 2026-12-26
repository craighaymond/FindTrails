"""Regression tests for the security/data fix batch (2026-12-23 review).

Covers: API token/Host/Origin boundary, secret masking + merge, XSS
delegation/safeUrl, GPX autofix/enrich non-destruction, device path
allowlist + overwrite backup, SSRF + size caps, updater checksum/traversal.
All offline; tmp dirs and monkeypatches only.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TOKEN = "test-token-0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app.main import app

    return TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


@pytest.fixture()
def fake_settings(monkeypatch):
    """In-memory settings store wired into app.main's namespace."""
    from app import main
    from app.config import AppSettings

    store = {
        "settings": AppSettings(
            brave_api_key="BRAVE-SECRET",
            google_api_key="GOOGLE-SECRET",
            youtube_api_key="YT-SECRET",
            strava_client_id="12345",
            strava_client_secret="STRAVA-SECRET",
            strava_access_token="ACCESS-TOKEN",
            strava_refresh_token="REFRESH-TOKEN",
            strava_athlete_name="Craig",
        )
    }
    monkeypatch.setattr(main, "load_settings", lambda: store["settings"].model_copy(deep=True))

    def _save(s):
        store["settings"] = s.model_copy(deep=True)
        return s

    monkeypatch.setattr(main, "save_settings", _save)
    monkeypatch.setattr(main.downloads_watcher, "get_status", lambda: {"running": False})
    monkeypatch.setattr(main.downloads_watcher, "sync_with_settings", lambda s: None)
    monkeypatch.setattr(main, "get_library_summary", lambda: {"trail_count": 0})
    return store


# ---------------------------------------------------------------- auth -----

def test_unauthenticated_api_rejected(client, fake_settings):
    for method, path in [
        ("GET", "/api/settings"),
        ("GET", "/api/summary"),
        ("POST", "/api/shutdown"),
        ("DELETE", "/api/trails/1"),
        ("POST", "/api/strava/disconnect"),
        ("POST", "/api/downloads/cancel"),
        ("POST", "/api/update/apply"),
    ]:
        res = client.request(method, path)
        assert res.status_code == 401, (method, path, res.status_code)


def test_health_is_public_but_minimal(client):
    res = client.get("/api/health")
    assert res.status_code == 200
    assert set(res.json()) == {"app", "status", "version"}


def test_evil_host_rejected_even_with_token(client, fake_settings):
    res = client.get("/api/settings", headers={**AUTH, "Host": "evil.example"})
    assert res.status_code == 400


def test_evil_origin_and_cross_site_rejected(client, fake_settings):
    res = client.post(
        "/api/downloads/cancel",
        headers={**AUTH, "Origin": "https://evil.example"},
    )
    assert res.status_code == 403
    res = client.post(
        "/api/downloads/cancel",
        headers={**AUTH, "Sec-Fetch-Site": "cross-site"},
    )
    assert res.status_code == 403
    # Same-origin POST with token works.
    res = client.post(
        "/api/downloads/cancel",
        headers={**AUTH, "Origin": "http://127.0.0.1:8765"},
    )
    assert res.status_code == 200


def test_bootstrap_cookie_flow(client, fake_settings):
    bad = client.post("/api/auth/bootstrap", json={"token": "wrong"})
    assert bad.status_code == 401
    ok = client.post("/api/auth/bootstrap", json={"token": TOKEN})
    assert ok.status_code == 200
    cookie = ok.headers.get("set-cookie", "")
    assert "findtrails_token=" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie.lower().replace("samesite=lax", "SameSite=lax")
    # Cookie now authenticates (TestClient persists it).
    res = client.get("/api/settings")
    assert res.status_code == 200


def test_strava_callback_requires_state(client, fake_settings):
    res = client.get("/api/strava/callback?code=abc", follow_redirects=False)
    assert res.status_code == 302
    assert "strava=error" in res.headers["location"]


# -------------------------------------------------------------- secrets ----

def test_secrets_masked_in_settings_and_summary(client, fake_settings):
    for path in ("/api/settings", "/api/summary"):
        res = client.get(path, headers=AUTH)
        assert res.status_code == 200
        body = res.text
        for secret in ("BRAVE-SECRET", "GOOGLE-SECRET", "YT-SECRET",
                       "STRAVA-SECRET", "ACCESS-TOKEN", "REFRESH-TOKEN"):
            assert secret not in body, (path, secret)
        settings = res.json()["settings"]
        assert settings["brave_api_key_set"] is True
        assert settings["strava_refresh_token_set"] is True


def test_settings_merge_keep_clear_replace(client, fake_settings):
    from app.security import MASKED_SECRET

    current = client.get("/api/settings", headers=AUTH).json()["settings"]
    # Sentinel = keep everything.
    res = client.put("/api/settings", headers=AUTH, json=current)
    assert res.status_code == 200
    assert fake_settings["settings"].brave_api_key == "BRAVE-SECRET"
    assert fake_settings["settings"].strava_refresh_token == "REFRESH-TOKEN"

    # Empty clears a user-typed secret; new value replaces; tokens preserved.
    payload = dict(current, brave_api_key="", google_api_key="NEW-GOOGLE")
    res = client.put("/api/settings", headers=AUTH, json=payload)
    assert res.status_code == 200
    saved = fake_settings["settings"]
    assert saved.brave_api_key == ""
    assert saved.google_api_key == "NEW-GOOGLE"
    assert saved.strava_access_token == "ACCESS-TOKEN"
    assert res.json()["settings"]["brave_api_key_set"] is False

    # Changing the Strava client clears OAuth tokens.
    payload = dict(current, strava_client_id="99999")
    res = client.put("/api/settings", headers=AUTH, json=payload)
    assert res.status_code == 200
    assert fake_settings["settings"].strava_refresh_token == ""
    assert MASKED_SECRET not in json.dumps(fake_settings["settings"].model_dump())


# ------------------------------------------------------------------ XSS ----

def test_no_inline_onclick_handlers():
    js = (Path(__file__).parent.parent / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert "onclick=" not in js
    assert 'data-action="import-web-url"' in js
    assert 'data-action="find-gpx-idea"' in js


def test_escape_html_and_safe_url_via_node():
    root = Path(__file__).parent.parent
    js = (root / "app" / "static" / "app.js").read_text(encoding="utf-8")
    start = js.index("function escapeHtml")
    end = js.index("/* ---- API access token")
    snippet = js[start:end]
    probe = (
        "global.window = { location: { href: 'http://127.0.0.1:8765/' } };\n"
        + snippet
        + """
const out = {
  apostrophe: escapeHtml("O'Brien"),
  payload: escapeHtml('");alert(1);//'),
  jsUrl: safeUrl("javascript:alert(1)"),
  dataUrl: safeUrl("data:text/html,<script>1</script>"),
  okUrl: safeUrl("https://example.com/trail.gpx?a=1&b=2"),
  imgData: safeUrl("data:image/png;base64,iVBORw0KGgo=", { image: true }),
  imgJs: safeUrl("javascript:alert(1)", { image: true }),
};
console.log(JSON.stringify(out));
"""
    )
    proc = subprocess.run(
        ["node", "-e", probe], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["apostrophe"] == "O&#39;Brien"  # attribute-safe; dataset returns O'Brien
    assert '"' not in out["payload"]
    assert out["jsUrl"] == "#"
    assert out["dataUrl"] == "#"
    assert out["okUrl"].startswith("https://example.com/trail.gpx")
    assert out["imgData"].startswith("data:image/png")
    assert out["imgJs"] == "#"


# ------------------------------------------------------- autofix/enrich ----

def _gpx(points: list[tuple[float, float]]) -> bytes:
    pts = "".join(
        f'<trkpt lat="{lat}" lon="{lon}"><ele>300</ele></trkpt>' for lat, lon in points
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>T</name><trkseg>{pts}</trkseg></trk></gpx>"
    ).encode()


@pytest.fixture()
def autofix_env(monkeypatch, tmp_path):
    from app import gpx_health

    state = {"path": None}
    monkeypatch.setattr(
        gpx_health,
        "get_trail_by_id",
        lambda tid, include_geojson=False: {"id": tid, "name": "T", "file_path": str(state["path"])},
    )
    monkeypatch.setattr(gpx_health, "upsert_gpx_health", lambda *a, **k: None)
    monkeypatch.setattr(
        gpx_health, "_sync_trail_row_from_disk", lambda tid, fp, name: "deadbeef"
    )
    return gpx_health, state, tmp_path


def test_autofix_failure_preserves_original(autofix_env):
    gpx_health, state, tmp_path = autofix_env
    # Two points ~11 km apart: splitting leaves singletons -> must refuse.
    original = _gpx([(33.400, -111.900), (33.500, -111.900)])
    fp = tmp_path / "spike.gpx"
    fp.write_bytes(original)
    state["path"] = fp
    with pytest.raises(ValueError):
        gpx_health.autofix_trail_gpx(1)
    assert fp.read_bytes() == original
    assert not (tmp_path / "spike.gpx.bak").exists()


def test_autofix_success_keeps_backup(autofix_env):
    gpx_health, state, tmp_path = autofix_env
    original = _gpx([(33.400, -111.900), (0.0, 0.0), (33.401, -111.900), (33.402, -111.899)])
    fp = tmp_path / "bad.gpx"
    fp.write_bytes(original)
    state["path"] = fp
    result = gpx_health.autofix_trail_gpx(1)
    assert result["changes"]
    assert (tmp_path / "bad.gpx.bak").read_bytes() == original
    assert b'lat="0' not in fp.read_bytes()


def test_autofix_db_failure_rolls_back(autofix_env, monkeypatch):
    gpx_health, state, tmp_path = autofix_env
    original = _gpx([(33.400, -111.900), (0.0, 0.0), (33.401, -111.900), (33.402, -111.899)])
    fp = tmp_path / "bad2.gpx"
    fp.write_bytes(original)
    state["path"] = fp

    def boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(gpx_health, "_sync_trail_row_from_disk", boom)
    with pytest.raises(RuntimeError):
        gpx_health.autofix_trail_gpx(1)
    assert fp.read_bytes() == original


def test_background_checker_never_auto_applies():
    src = (Path(__file__).parent.parent / "app" / "gpx_health.py").read_text(encoding="utf-8")
    loop = src[src.index("def _loop"):]
    assert "autofix_trail_gpx(" not in loop


def test_enrich_invalid_output_preserves_original(monkeypatch, tmp_path):
    from app import organizer

    original = _gpx([(33.400, -111.900), (33.401, -111.900)])
    # Strip elevation so enrich triggers (gain/loss == 0).
    original = original.replace(b"<ele>300</ele>", b"")
    fp = tmp_path / "flat.gpx"
    fp.write_bytes(original)
    monkeypatch.setattr(
        organizer, "enrich_gpx_elevation_detailed", lambda data: (b"not gpx at all", True, 0, 2)
    )
    result = organizer._enrich_single_trail({"id": 1, "name": "T", "file_path": str(fp)})
    assert result is None
    assert fp.read_bytes() == original
    assert not (tmp_path / "flat.gpx.bak").exists()


def test_enrich_success_keeps_backup(monkeypatch, tmp_path):
    from app import organizer

    original = _gpx([(33.400, -111.900), (33.401, -111.900)]).replace(b"<ele>300</ele>", b"")
    enriched = _gpx([(33.400, -111.900), (33.401, -111.900)])
    fp = tmp_path / "flat2.gpx"
    fp.write_bytes(original)
    monkeypatch.setattr(organizer, "enrich_gpx_elevation_detailed", lambda data: (enriched, True, 0, 2))
    result = organizer._enrich_single_trail({"id": 1, "name": "T", "file_path": str(fp)})
    assert result is not None and result[2] is True
    assert (tmp_path / "flat2.gpx.bak").read_bytes() == original
    assert fp.read_bytes() == enriched


# --------------------------------------------------------------- devices ---

def test_device_overwrite_backed_up_and_identical_skipped(tmp_path):
    from app import devices

    root = tmp_path / "garmin-exports"
    root.mkdir()
    devices.confirm_device_root(str(root))
    src = tmp_path / "course.gpx"
    src.write_bytes(b"NEW-CONTENT")
    dest = root / "course.gpx"
    dest.write_bytes(b"OLD-CONTENT")

    out = devices.copy_gpx_to_device(src, str(root))
    assert out.read_bytes() == b"NEW-CONTENT"
    assert (root / "course.gpx.bak").read_bytes() == b"OLD-CONTENT"

    # Identical re-send: no new backup, file untouched.
    out2 = devices.copy_gpx_to_device(src, str(root))
    assert out2.read_bytes() == b"NEW-CONTENT"
    assert not (root / "course.gpx.bak2").exists()


def test_device_paths_outside_allowed_roots_rejected(tmp_path):
    from app import devices

    outside = tmp_path / "elsewhere"
    outside.mkdir()
    secret = outside / "trail.gpx"
    secret.write_bytes(_gpx([(33.4, -111.9), (33.401, -111.9)]))
    with pytest.raises(PermissionError):
        devices.read_device_file_bytes(str(secret))
    src = tmp_path / "c.gpx"
    src.write_bytes(b"x")
    with pytest.raises(PermissionError):
        devices.copy_gpx_to_device(src, str(outside))
    # Traversal out of a confirmed root is rejected too.
    root = tmp_path / "confirmed"
    root.mkdir()
    devices.confirm_device_root(str(root))
    with pytest.raises(PermissionError):
        devices.read_device_file_bytes(str(root / ".." / "elsewhere" / "trail.gpx"))


def test_device_import_inside_confirmed_root_ok(tmp_path):
    from app import devices

    root = tmp_path / "exports2"
    (root / "Courses").mkdir(parents=True)
    fp = root / "Courses" / "a.gpx"
    fp.write_bytes(_gpx([(33.4, -111.9), (33.401, -111.9)]))
    devices.confirm_device_root(str(root))
    data, name = devices.read_device_file_bytes(str(fp))
    assert name == "a.gpx" and b"trkpt" in data


# ------------------------------------------------------------------ SSRF ---

@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8765/api/settings",
        "http://[::1]/x.gpx",
        "http://192.168.1.1/x.gpx",
        "http://10.0.0.5/x.gpx",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/x.gpx",
        "http://printer.local/x.gpx",
        "ftp://example.com/x.gpx",
        "javascript:alert(1)",
        "https://user:pass@example.com/x.gpx",
    ],
)
def test_ssrf_blocked_urls(url):
    from app.url_safety import UnsafeUrlError, validate_public_url_sync

    with pytest.raises(UnsafeUrlError):
        validate_public_url_sync(url)


def test_ssrf_public_ip_allowed():
    from app.url_safety import validate_public_url_sync

    assert validate_public_url_sync("https://8.8.8.8/trail.gpx")


def test_ssrf_hostname_resolving_private_blocked(monkeypatch):
    from app import url_safety

    monkeypatch.setattr(
        url_safety.socket,
        "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("192.168.0.10", 443))],
    )
    with pytest.raises(url_safety.UnsafeUrlError):
        url_safety.validate_public_url_sync("https://trails.example.com/x.gpx")


def test_import_url_endpoint_blocks_loopback(client, fake_settings):
    res = client.post(
        "/api/import-url", headers=AUTH, json={"url": "http://127.0.0.1:8765/x.gpx"}
    )
    assert res.status_code == 400
    assert "non-public" in res.json()["detail"] or "local" in res.json()["detail"]


def test_kmz_decompressed_cap(monkeypatch):
    from app import formats

    monkeypatch.setattr(formats, "MAX_KMZ_DECOMPRESSED_BYTES", 1024)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", "<kml>" + "x" * 5000 + "</kml>")
    with pytest.raises(ValueError, match="too large|exceeded"):
        formats.convert_any_to_gpx(buf.getvalue(), "big.kmz")


def test_upload_size_cap(client, fake_settings, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "MAX_UPLOAD_FILE_BYTES", 100)
    res = client.post(
        "/api/import",
        headers=AUTH,
        files=[("files", ("big.gpx", b"x" * 500, "application/gpx+xml"))],
    )
    assert res.status_code == 413


def test_upload_count_cap(client, fake_settings, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "MAX_UPLOAD_FILES", 1)
    res = client.post(
        "/api/import",
        headers=AUTH,
        files=[
            ("files", ("a.gpx", b"x", "application/gpx+xml")),
            ("files", ("b.gpx", b"y", "application/gpx+xml")),
        ],
    )
    assert res.status_code == 413


# --------------------------------------------------------------- updater ---

def test_updater_asset_name_traversal_rejected():
    from app.updater import _expected_sha256, _safe_asset_filename

    for bad in ("../../evil.exe", "sub/dir/setup.exe", "..\\evil.exe", ""):
        with pytest.raises(ValueError):
            _safe_asset_filename(bad)
    assert _safe_asset_filename("FindTrails-Setup-1.0.31.exe") == "FindTrails-Setup-1.0.31.exe"
    assert _expected_sha256("sha256:" + "a" * 64) == "a" * 64
    assert _expected_sha256("") is None
    assert _expected_sha256("md5:abc") is None


def _mock_update(monkeypatch, payload: bytes, digest: str):
    import httpx

    from app import updater

    info = {
        "error": None,
        "update_available": True,
        "latest_version": "9.9.9",
        "asset_url": "https://example.com/FindTrails-Setup-9.9.9.exe",
        "asset_name": "FindTrails-Setup-9.9.9.exe",
        "asset_digest": digest,
        "asset_size": len(payload),
        "release_url": "https://example.com/releases",
    }

    async def fake_check(force=False):
        return info

    monkeypatch.setattr(updater, "check_for_update", fake_check)
    monkeypatch.setattr(updater, "IS_FROZEN", True)
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=payload))
    monkeypatch.setattr(
        updater.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )
    return updater


def test_updater_checksum_mismatch_rejected(monkeypatch):
    import asyncio

    payload = b"installer-bytes"
    wrong = "sha256:" + hashlib.sha256(b"other").hexdigest()
    updater = _mock_update(monkeypatch, payload, wrong)
    result = asyncio.run(updater.apply_update())
    assert result["status"] == "error"
    assert "checksum mismatch" in result["message"]


def test_updater_no_digest_fails_closed(monkeypatch):
    import asyncio

    updater = _mock_update(monkeypatch, b"installer-bytes", "")
    result = asyncio.run(updater.apply_update())
    assert result["status"] == "manual"
    assert "checksum" in result["message"]


def test_updater_checksum_match_downloads(monkeypatch, tmp_path):
    import asyncio
    import sys
    import tempfile

    payload = b"installer-bytes"
    digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    updater = _mock_update(monkeypatch, payload, digest)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    result = asyncio.run(updater.apply_update())
    # Non-Windows/macOS test host: verified download, no execution.
    assert result["status"] == "downloaded"
    dest = tmp_path / "FindTrailsUpdate" / "FindTrails-Setup-9.9.9.exe"
    assert dest.read_bytes() == payload
