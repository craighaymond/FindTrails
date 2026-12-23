#!/usr/bin/env python3
"""Bump the vendored MapLibre GL JS copy to a given version.

Usage: python tools/update_maplibre.py <version>   (e.g. 5.24.2)

Downloads the official npm tarball for maplibre-gl@<version>, verifies its
sha512 integrity against the npm registry metadata (fails closed: nothing
is written on mismatch), then replaces the vendored dist files + LICENSE,
and updates vendor.json and the version marker in THIRD_PARTY_NOTICES.md.

MapLibre updates ship with tested FindTrails releases; the app never
downloads library code at runtime. After running this, run the test suite
and a map smoke test before releasing.
"""

import base64
import hashlib
import io
import json
import re
import sys
import tarfile
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = REPO_ROOT / "app" / "static" / "vendor" / "maplibre"
NOTICES = REPO_ROOT / "THIRD_PARTY_NOTICES.md"
REGISTRY = "https://registry.npmjs.org/maplibre-gl"

# Members extracted from the npm tarball -> vendored filename.
MEMBERS = {
    "package/dist/maplibre-gl.js": "maplibre-gl.js",
    "package/dist/maplibre-gl.css": "maplibre-gl.css",
    "package/LICENSE.txt": "LICENSE.txt",
}


class IntegrityError(RuntimeError):
    pass


def verify_integrity(data: bytes, integrity: str) -> None:
    """Raise IntegrityError unless data matches the npm sha512 integrity."""
    if not integrity.startswith("sha512-"):
        raise IntegrityError(f"unsupported integrity format: {integrity!r}")
    actual = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
    if actual != integrity:
        raise IntegrityError(
            f"integrity mismatch: registry says {integrity}, "
            f"downloaded tarball hashes to {actual}; refusing to vendor"
        )


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "findtrails-vendor"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def update(version: str) -> dict:
    meta = json.loads(fetch(f"{REGISTRY}/{version}"))
    tarball_url = meta["dist"]["tarball"]
    integrity = meta["dist"]["integrity"]
    tarball = fetch(tarball_url)
    verify_integrity(tarball, integrity)  # fail closed before writing anything

    extracted = {}
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
        for member, filename in MEMBERS.items():
            f = tar.extractfile(member)
            if f is None:
                raise RuntimeError(f"{member} missing from tarball; refusing to vendor")
            extracted[filename] = f.read()

    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    hashes = {}
    for filename, data in extracted.items():
        tmp = VENDOR_DIR / (filename + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(VENDOR_DIR / filename)
        hashes[filename] = hashlib.sha256(data).hexdigest()

    manifest = {
        "name": "maplibre-gl",
        "version": version,
        "license": meta.get("license", "BSD-3-Clause"),
        "source": tarball_url,
        "npm_integrity": integrity,
        "files": hashes,
    }
    (VENDOR_DIR / "vendor.json").write_text(json.dumps(manifest, indent=2) + "\n")

    if NOTICES.exists():
        text = NOTICES.read_text(encoding="utf-8")
        text, n = re.subn(
            r"(<!-- maplibre-version -->)[^<]*(<!-- /maplibre-version -->)",
            rf"\g<1>{version}\g<2>",
            text,
        )
        if n:
            NOTICES.write_text(text, encoding="utf-8")
    return manifest


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not re.fullmatch(r"\d+\.\d+\.\d+", argv[1]):
        print(__doc__)
        return 2
    try:
        manifest = update(argv[1])
    except IntegrityError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"Vendored maplibre-gl {manifest['version']} from {manifest['source']}")
    for name, digest in manifest["files"].items():
        print(f"  {name}  sha256:{digest}")
    print("Now run the test suite and a map smoke test before releasing.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
