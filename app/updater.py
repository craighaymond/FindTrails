from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from app.config import IS_FROZEN, PROJECT_ROOT
from app.http_client import USER_AGENT
from app.version import (
    APP_VERSION,
    GITHUB_RELEASES_API,
    GITHUB_RELEASES_PAGE,
    is_newer_version,
)

_CACHE_TTL_S = 1800  # 30 minutes
_cache_ts: float = 0.0
_cache_payload: dict[str, Any] | None = None


def _pick_asset(assets: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not assets:
        return None
    if sys.platform == "win32":
        for a in assets:
            name = (a.get("name") or "").lower()
            if name.endswith(".exe") and "setup" in name:
                return a
        for a in assets:
            if (a.get("name") or "").lower().endswith(".zip"):
                return a
    elif sys.platform == "darwin":
        for a in assets:
            if (a.get("name") or "").lower().endswith(".dmg"):
                return a
    return None


async def check_for_update(force: bool = False) -> dict[str, Any]:
    global _cache_ts, _cache_payload
    now = time.monotonic()
    if not force and _cache_payload is not None and (now - _cache_ts) < _CACHE_TTL_S:
        return _cache_payload

    base: dict[str, Any] = {
        "current_version": APP_VERSION,
        "latest_version": APP_VERSION,
        "update_available": False,
        "is_frozen": IS_FROZEN,
        "platform": sys.platform,
        "release_name": "",
        "release_notes": "",
        "release_url": GITHUB_RELEASES_PAGE,
        "asset_name": "",
        "asset_url": "",
        "asset_digest": "",
        "asset_size": None,
        "asset_size_mb": None,
        "error": None,
    }

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/vnd.github+json",
            },
        ) as client:
            resp = await client.get(GITHUB_RELEASES_API)
            if resp.status_code == 404:
                # Repo has no published releases yet (or is still private)
                _cache_ts = now
                _cache_payload = base
                return base
            resp.raise_for_status()
            data = resp.json()

        tag = str(data.get("tag_name") or "").strip()
        latest_ver = tag.lstrip("vV") or APP_VERSION
        avail = bool(tag) and is_newer_version(latest_ver, APP_VERSION)
        asset = _pick_asset(data.get("assets") or [])

        base.update(
            {
                "latest_version": latest_ver,
                "update_available": avail,
                "release_name": str(data.get("name") or tag or f"v{latest_ver}"),
                "release_notes": str(data.get("body") or "").strip()[:2000],
                "release_url": str(data.get("html_url") or GITHUB_RELEASES_PAGE),
                "asset_name": str(asset.get("name") or "") if asset else "",
                "asset_url": str(asset.get("browser_download_url") or "") if asset else "",
                "asset_digest": str(asset.get("digest") or "") if asset else "",
                "asset_size": int(asset["size"]) if asset and asset.get("size") else None,
                "asset_size_mb": (
                    round(float(asset["size"]) / (1024 * 1024), 1)
                    if asset and asset.get("size")
                    else None
                ),
            }
        )
        _cache_ts = now
        _cache_payload = base
        return base
    except Exception as exc:
        base["error"] = str(exc)
        return base


def _schedule_exit(delay_s: float = 1.2) -> None:
    def _die() -> None:
        time.sleep(delay_s)
        os._exit(0)

    threading.Thread(target=_die, daemon=True).start()



def _safe_asset_filename(asset_name: str) -> str:
    """Basename-only installer filename; rejects traversal/separators."""
    name = Path(asset_name or "").name.strip()
    if not name or name != (asset_name or "").strip() or "/" in name or "\\" in name:
        raise ValueError(f"Refusing suspicious update asset name: {asset_name!r}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+() -]*", name):
        raise ValueError(f"Refusing suspicious update asset name: {asset_name!r}")
    return name


def _expected_sha256(digest: str) -> str | None:
    """Parse a GitHub asset digest like 'sha256:<hex>'."""
    m = re.fullmatch(r"sha256:([0-9a-fA-F]{64})", (digest or "").strip())
    return m.group(1).lower() if m else None

async def apply_update() -> dict[str, Any]:
    """
    Seamlessly upgrade FindTrails:
    - Windows standalone (.exe): download latest Setup installer & launch it with /CLOSEAPPLICATIONS, then exit.
    - macOS standalone (.dmg): download DMG to ~/Downloads and open it.
    - Source install (git repo): run `git pull --ff-only` safely and notify user to restart.
    """
    info = await check_for_update(force=True)
    if info.get("error"):
        return {"status": "error", "message": f"Could not reach GitHub Releases: {info['error']}"}
    if not info.get("update_available"):
        return {"status": "up_to_date", "message": f"FindTrails v{APP_VERSION} is already up to date."}

    # Case 1: Standalone installer (Windows or macOS) with matching release asset
    if IS_FROZEN and info.get("asset_url") and info.get("asset_name"):
        asset_url = info["asset_url"]
        try:
            asset_name = _safe_asset_filename(info["asset_name"])
        except ValueError as exc:
            return {"status": "error", "message": str(exc), "release_url": info["release_url"]}
        expected_sha = _expected_sha256(info.get("asset_digest") or "")
        if not expected_sha:
            # Fail closed: never execute an installer we cannot verify.
            return {
                "status": "manual",
                "shutting_down": False,
                "message": (
                    "GitHub did not publish a SHA-256 checksum for this update, so "
                    "FindTrails will not download and run it automatically. "
                    "Download it manually from GitHub Releases instead."
                ),
                "release_url": info["release_url"],
            }
        try:
            dest_dir = Path.home() / "Downloads" if sys.platform == "darwin" else Path(tempfile.gettempdir()) / "FindTrailsUpdate"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / asset_name
            if dest_path.resolve().parent != dest_dir.resolve():
                return {
                    "status": "error",
                    "message": "Refusing update download outside the update folder.",
                    "release_url": info["release_url"],
                }
            max_bytes = int(info.get("asset_size") or 0) or 500 * 1024 * 1024
            hasher = hashlib.sha256()
            downloaded = 0
            part_path = dest_path.with_name(dest_path.name + ".part")
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(120.0, connect=10.0),
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT},
            ) as client:
                async with client.stream("GET", asset_url) as resp:
                    resp.raise_for_status()
                    with part_path.open("wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            downloaded += len(chunk)
                            if downloaded > max_bytes:
                                raise ValueError(
                                    "Update download was larger than the published "
                                    "asset size; discarding it."
                                )
                            hasher.update(chunk)
                            f.write(chunk)
            if hasher.hexdigest().lower() != expected_sha:
                part_path.unlink(missing_ok=True)
                return {
                    "status": "error",
                    "shutting_down": False,
                    "message": (
                        "Update checksum mismatch: the downloaded installer does not "
                        "match GitHub's published SHA-256, so it was discarded and "
                        "not run. Try again, or download manually from GitHub Releases."
                    ),
                    "release_url": info["release_url"],
                }
            part_path.replace(dest_path)

            if sys.platform == "win32" and dest_path.suffix.lower() == ".exe":
                # Launch Inno Setup installer; it closes this app cleanly and relaunches the new version
                subprocess.Popen(
                    [str(dest_path), "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"],
                    close_fds=True,
                )
                _schedule_exit(1.2)
                return {
                    "status": "installing",
                    "shutting_down": True,
                    "message": f"Downloaded {asset_name}. Launching installer and closing FindTrails so the upgrade can complete...",
                }

            if sys.platform == "darwin" and dest_path.suffix.lower() == ".dmg":
                subprocess.Popen(["open", str(dest_path)], close_fds=True)
                return {
                    "status": "downloaded",
                    "shutting_down": False,
                    "message": f"Downloaded and opened {asset_name} in Downloads. Drag FindTrails.app to Applications to finish upgrading.",
                }

            return {
                "status": "downloaded",
                "shutting_down": False,
                "message": f"Downloaded {asset_name} to {dest_path}.",
                "release_url": info["release_url"],
            }
        except Exception as exc:
            return {
                "status": "error",
                "message": f"Download failed ({exc}). You can download manually from GitHub Releases.",
                "release_url": info["release_url"],
            }

    # Case 2: Running from source (git clone)
    git_dir = PROJECT_ROOT / ".git"
    if not IS_FROZEN and git_dir.exists():
        try:
            proc = subprocess.run(
                ["git", "pull", "--ff-only", "origin", "main"],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0:
                return {
                    "status": "pulled",
                    "shutting_down": False,
                    "message": f"Updated source to v{info['latest_version']} via git pull. Click Exit App and re-run start_findtrails.bat to launch the new version.",
                }
            return {
                "status": "error",
                "message": f"git pull could not fast-forward ({proc.stderr.strip() or proc.stdout.strip()}). Download from GitHub Releases or update manually.",
                "release_url": info["release_url"],
            }
        except Exception as exc:
            return {
                "status": "error",
                "message": f"Auto-pull failed ({exc}). Open GitHub Releases to download v{info['latest_version']}.",
                "release_url": info["release_url"],
            }

    # Fallback: open release page
    return {
        "status": "manual",
        "shutting_down": False,
        "message": f"FindTrails v{info['latest_version']} is available on GitHub Releases.",
        "release_url": info["release_url"],
    }
