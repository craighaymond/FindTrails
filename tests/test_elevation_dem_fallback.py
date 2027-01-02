"""Elevation enrichment DEM fallback (Craig, 2027-01-01).

"Elevation profile unavailable despite 3D mountains": enrichment
depended solely on the Open-Meteo API, while the 3D view renders
Terrarium DEM tiles. If the API fails, sample those same DEM tiles.
"""
from __future__ import annotations

import app.elevation as elevation
from app.tile_placeholder import encode_png_rgba

GPX_NO_ELE = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">
<trk><name>Mountain</name><trkseg>
<trkpt lat="33.5000" lon="-112.0000"/>
<trkpt lat="33.5050" lon="-111.9950"/>
<trkpt lat="33.5100" lon="-111.9900"/>
</trkseg></trk></gpx>"""


class _Resp:
    def __init__(self, status_code, content=b"", payload=None):
        self.status_code = status_code
        self.content = content
        self._payload = payload or {}

    def json(self):
        return self._payload


def _terrarium_tile(ele_m: float) -> bytes:
    total = ele_m + 32768.0
    r = int(total // 256)
    g = int(total - r * 256)
    b = int(round((total - r * 256 - g) * 256))
    rgba = bytes([r, g, b, 255]) * (256 * 256)
    return encode_png_rgba(256, 256, rgba)


def test_dem_fallback_when_elevation_api_fails(monkeypatch):
    tile = _terrarium_tile(1000.0)

    class Client:
        def get(self, url, params=None, timeout=None):
            if "open-meteo" in url:
                return _Resp(503)
            assert "terrarium" in url
            return _Resp(200, content=tile)

    monkeypatch.setattr(elevation, "get_sync_client", lambda: Client())
    out, enriched, holes, total = elevation.enrich_gpx_elevation_detailed(
        GPX_NO_ELE)
    assert enriched is True
    assert holes == 0 and total == 3
    assert out.count(b"<ele>1000.0</ele>") == 3


def test_no_fallback_invents_nothing_when_both_fail(monkeypatch):
    class Client:
        def get(self, url, params=None, timeout=None):
            return _Resp(503)

    monkeypatch.setattr(elevation, "get_sync_client", lambda: Client())
    out, enriched, holes, total = elevation.enrich_gpx_elevation_detailed(
        GPX_NO_ELE)
    assert enriched is False
    assert out == GPX_NO_ELE
    assert holes == total == 3
