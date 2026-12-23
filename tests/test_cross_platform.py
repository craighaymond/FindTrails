"""Windows/macOS cross-platform guards (v1.0.31 lint pass)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from app import devices, updater
from app.geocoder import sanitize_fs_name
from app.version import APP_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    "name",
    ["CON", "con", "PRN", "AUX", "NUL", "COM1", "com9", "LPT1", "lpt9", "CON.txt"],
)
def test_sanitize_fs_name_avoids_windows_reserved_names(name: str) -> None:
    cleaned = sanitize_fs_name(name)
    assert cleaned.split(".")[0].upper() not in {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }


def test_sanitize_fs_name_keeps_normal_names() -> None:
    assert sanitize_fs_name("Console Trail") == "Console Trail"
    assert sanitize_fs_name("Auxiliary Loop") == "Auxiliary Loop"
    assert sanitize_fs_name("...") == "Unknown"


def test_mtp_helpers_degrade_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert devices._run_mtp_ps("anything") == ""
    assert devices._detect_windows_mtp_garmin_devices() == []
    assert devices._scan_windows_mtp_trails("dev", "storage") == []


def test_updater_asset_selection_per_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    assets = [
        {"name": "FindTrails-macOS.dmg"},
        {"name": "FindTrails-Setup-1.0.31.exe"},
        {"name": "FindTrails-Windows-Portable.zip"},
    ]
    monkeypatch.setattr(sys, "platform", "win32")
    assert updater._pick_asset(assets)["name"].endswith(".exe")
    monkeypatch.setattr(sys, "platform", "darwin")
    assert updater._pick_asset(assets)["name"].endswith(".dmg")
    monkeypatch.setattr(sys, "platform", "linux")
    assert updater._pick_asset(assets) is None


def test_installer_version_matches_app_version() -> None:
    iss = (REPO_ROOT / "packaging" / "findtrails.iss").read_text(encoding="utf-8")
    match = re.search(r'#define MyAppVersion "([^"]+)"', iss)
    assert match is not None
    assert match.group(1) == APP_VERSION
