"""Regression tests for the bundled MapLibre + label fonts (2026-12-23).

The map engine and glyphs ship inside the app: no CDN script/style in
index.html, glyphs served from local static files, vendored files match
the recorded SHA-256 manifest, license notices present, and the update
script fails closed on an integrity mismatch. All offline.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
STATIC = ROOT / "app" / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
JS = (STATIC / "app.js").read_text(encoding="utf-8")
VENDOR = STATIC / "vendor" / "maplibre"
FONTS = STATIC / "vendor" / "fonts"


def test_no_external_script_or_stylesheet():
    refs = re.findall(r'<(?:script|link)[^>]+(?:src|href)="(https?:)?//[^"]+"', HTML)
    assert refs == [], f"external script/style references remain: {refs}"
    assert "unpkg" not in HTML and "demotiles" not in JS


def test_maplibre_loaded_from_local_vendor_path():
    assert '/static/vendor/maplibre/maplibre-gl.css' in HTML
    assert '/static/vendor/maplibre/maplibre-gl.js' in HTML


def test_glyphs_are_local_and_font_stack_is_bundled():
    glyph_urls = re.findall(r'glyphs:\s*"([^"]+)"', JS)
    assert glyph_urls, "no glyphs URL found"
    assert all(u == "/static/vendor/fonts/{fontstack}/{range}.pbf" for u in glyph_urls)
    # Every symbol layer names the bundled stack explicitly (MapLibre's
    # default stack is not bundled).
    assert JS.count('"text-font": ["Noto Sans Regular"]') == JS.count('"text-field"')
    assert (FONTS / "Noto Sans Regular" / "0-255.pbf").is_file()


def test_glyph_ranges_cover_full_bmp():
    ranges = sorted(p.name for p in (FONTS / "Noto Sans Regular").glob("*.pbf"))
    assert len(ranges) == 256
    assert "0-255.pbf" in ranges and "65280-65535.pbf" in ranges
    for name in ranges:
        assert (FONTS / "Noto Sans Regular" / name).stat().st_size > 0


def test_vendored_files_match_manifest_hashes():
    manifest = json.loads((VENDOR / "vendor.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "maplibre-gl"
    assert manifest["license"] == "BSD-3-Clause"
    assert manifest["npm_integrity"].startswith("sha512-")
    for filename, expected in manifest["files"].items():
        data = (VENDOR / filename).read_bytes()
        assert hashlib.sha256(data).hexdigest() == expected, filename


def test_license_and_notices_present():
    assert "BSD-3-Clause" in (VENDOR / "LICENSE.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE" in (FONTS / "OFL.txt").read_text(encoding="utf-8")
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    manifest = json.loads((VENDOR / "vendor.json").read_text(encoding="utf-8"))
    assert f"<!-- maplibre-version -->{manifest['version']}<!--" in notices
    assert "MapLibre contributors" in notices
    assert "Noto" in notices and "Open Font License" in notices


def _load_update_script():
    spec = importlib.util.spec_from_file_location(
        "update_maplibre", ROOT / "tools" / "update_maplibre.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_update_script_fails_closed_on_hash_mismatch():
    mod = _load_update_script()
    import base64

    good = "sha512-" + base64.b64encode(hashlib.sha512(b"tarball").digest()).decode()
    mod.verify_integrity(b"tarball", good)  # matching hash passes
    with pytest.raises(mod.IntegrityError):
        mod.verify_integrity(b"tampered", good)
    with pytest.raises(mod.IntegrityError):
        mod.verify_integrity(b"tarball", "sha1-deadbeef")
