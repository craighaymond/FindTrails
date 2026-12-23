# Vendored MapLibre GL JS

FindTrails bundles MapLibre GL JS locally so the map engine works offline
and no third-party CDN code runs at startup. Map *tiles* still come from
online tile servers; only the rendering engine and label fonts are local.

- **Version:** 5.24.2 (same version previously loaded from unpkg)
- **License:** BSD-3-Clause — see `LICENSE.txt` in this directory and
  `THIRD_PARTY_NOTICES.md` at the repo root
- **Source:** https://registry.npmjs.org/maplibre-gl/-/maplibre-gl-5.24.2.tgz
  (official npm package; `dist/maplibre-gl.js`, `dist/maplibre-gl.css`,
  and `LICENSE.txt` extracted unmodified)
- **npm integrity (sha512):**
  `sha512-DDk/s+91kHQ7FTz967meLpVdb1+H0g8Sn6izPaT7Mlm2LUcOk+VqcMjiTxoMuWsnvTnrkcIEgDSx7hIVAcqWWQ==`
  — verified against the registry metadata before vendoring
- **SHA-256 of vendored files:** recorded in `vendor.json` in this
  directory and checked by the test suite

## Updating

MapLibre updates ship with tested FindTrails releases — the app never
downloads library code at runtime. Before cutting a release, check for a
newer MapLibre and, if updating, run:

```
python tools/update_maplibre.py <version>
```

The script downloads the official npm tarball, verifies its sha512
integrity against the registry (failing closed on mismatch), replaces
the vendored files, and updates `vendor.json` and the notices. Then run
the test suite and a quick map smoke test before releasing.
