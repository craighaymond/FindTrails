from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

import app.updater as updater

ROOT = Path(__file__).resolve().parent.parent


class _FakeResp:
    def __init__(self, status_code: int, payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=httpx.Request("GET", "https://example.test"), response=httpx.Response(self.status_code))

    def json(self) -> dict[str, Any]:
        return self._payload


def test_updater_uses_etag_304_and_short_ttl_when_asset_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, str]] = []
    responses: list[_FakeResp] = [
        _FakeResp(
            200,
            {
                "tag_name": "v9.9.9",
                "name": "v9.9.9",
                "body": "Fresh release",
                "html_url": "https://github.com/craighaymond/FindTrails/releases/tag/v9.9.9",
                "assets": [
                    {
                        "name": "FindTrails-Setup-9.9.9.exe",
                        "browser_download_url": "https://example.test/FindTrails-Setup-9.9.9.exe",
                        "digest": "sha256:" + ("a" * 64),
                        "size": 10_000_000,
                    }
                ],
            },
            headers={"etag": '"abc123"'},
        ),
        _FakeResp(304),
    ]

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            self._headers = dict(kwargs.get("headers") or {})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url: str):
            calls.append(dict(self._headers))
            return responses.pop(0)

    monkeypatch.setattr(updater, "_cache_ts", 0.0)
    monkeypatch.setattr(updater, "_cache_etag", "")
    monkeypatch.setattr(updater, "_cache_payload", None)
    monkeypatch.setattr(updater, "IS_FROZEN", True)
    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(updater.httpx, "AsyncClient", _FakeClient)

    first = asyncio.run(updater.check_for_update(force=True))
    assert first["update_available"] is True
    assert first["latest_version"] == "9.9.9"
    assert first["asset_name"] == "FindTrails-Setup-9.9.9.exe"
    assert len(calls) == 1
    assert "If-None-Match" not in calls[0]

    # Force re-check sends ETag and accepts 304 Not Modified cleanly
    second = asyncio.run(updater.check_for_update(force=True))
    assert second["latest_version"] == "9.9.9"
    assert len(calls) == 2
    assert calls[1].get("If-None-Match") == '"abc123"'


def test_version_pill_glows_update_now_no_auto_popup() -> None:
    html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")

    # Version pill sits on the same row as <h1>FindTrails</h1> inside .brand-title-row
    brand_start = html.index('<div class="brand">')
    brand_end = html.index('<nav class="tabs"')
    brand_html = html[brand_start:brand_end]
    assert 'class="brand-title-row"' in brand_html
    assert '<h1>FindTrails</h1>' in brand_html
    assert 'id="version-corner-badge"' in brand_html
    assert brand_html.index('<h1>FindTrails</h1>') < brand_html.index('id="version-corner-badge"')
    # Old fixed bottom-left corner div is gone
    assert html.count('id="version-corner-badge"') == 1
    assert ".brand-title-row" in css
    assert ".version-pill.has-update" in css

    # Periodic check, but NO auto-popup: glowing "Update now" pill only;
    # modal opens on pill click / manual check (showFeedback).
    assert "UPDATE_CHECK_INTERVAL_MS" in js
    assert "function _scheduleUpdatePoll(" in js
    assert "_scheduleUpdatePoll();" in js
    assert "⬆ Update now v${updateInfo.latest_version}" in js
    assert "version-pill-glow" in css
    assert "prefers-reduced-motion" in css
    assert "notifiedUpdateVer" not in js
    assert 'id="btn-open-update"' not in html
    check_fn = js[js.index("async function checkAppUpdate"):js.index("function openUpdateModal")]
    assert "if (showFeedback) openUpdateModal();" in check_fn
    assert check_fn.count("openUpdateModal()") == 1

    # Text-only buttons: no icons on Gallery/Public Lands/Camp & Water/Snapshot/Weather
    for label in ("Gallery", "Weather", "Public Lands", "Camp &amp; Water", "Snapshot"):
        assert f">{label}</button>" in html
    for icon_label in ("🖼 Gallery</button>", "🌧 Weather</button>", "🏞 Public Lands</button>",
                       "⛺ Camp &amp; Water</button>", "📷 Snapshot</button>"):
        assert icon_label not in html
