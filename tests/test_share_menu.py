"""Share menu: staging, auth, traversal, clipboard/reveal command
construction (mocked per OS), menu gating, trip multi-file share."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.database as database
import app.share as share
import app.snapshots as snapshots
import app.trips as trips

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
TOKEN = "test-token-share-menu"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">
<trk><name>Moab Rim Trail</name><trkseg>
<trkpt lat="38.57" lon="-109.55"><ele>1200</ele></trkpt>
<trkpt lat="38.58" lon="-109.54"><ele>1250</ele></trkpt>
</trkseg></trk></gpx>
"""
PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63f8ffff3f0005fe02fea72d1d4c0000000049454e44ae426082"
)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(share, "SHARES_DIR", tmp_path / "shares")
    monkeypatch.setattr(snapshots, "SNAPSHOTS_DIR", tmp_path / "snapshots")
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    database.init_db()
    return tmp_path


def _trail(env, name, sha):
    path = env / f"{sha}.gpx"
    path.write_bytes(GPX)
    return database.insert_trail({
        "name": name, "filename": path.name, "file_path": str(path),
        "country": "USA", "state": "Utah", "source": "file", "source_id": sha,
        "source_url": None, "sha256": sha, "distance_km": 10.0,
        "elevation_gain_m": 300.0, "elevation_loss_m": 300.0,
        "route_type": "Loop", "difficulty": "Blue (Intermediate)",
        "activities": ["Hiking"], "gpx_date": "",
        "min_lat": 38.57, "max_lat": 38.58, "min_lon": -109.55,
        "max_lon": -109.54, "center_lat": 38.575, "center_lon": -109.545,
        "start_lat": 38.57, "start_lon": -109.55,
        "end_lat": 38.58, "end_lon": -109.54, "point_count": 2,
        "geojson": '{"type":"LineString","coordinates":[[-109.55,38.57],[-109.54,38.58]]}',
    })


def _client():
    from app.main import app
    return TestClient(app, base_url="http://127.0.0.1:8765",
                      raise_server_exceptions=False)


# --------------------------------------------------------------- staging

def test_sanitize_filename():
    assert share.sanitize_share_filename("../../etc/passwd.gpx") == "passwd.gpx"
    assert share.sanitize_share_filename('a/b\\c:d*e?f"g<h>i|j.gpx') == "c_d_e_f_g_h_i_j.gpx"
    assert share.sanitize_share_filename("CON.gpx") == "CON_file.gpx"
    assert share.sanitize_share_filename("name... .gpx") == "name.gpx"
    assert share.sanitize_share_filename("line\nbreak.gpx") == "line_break.gpx"
    assert share.sanitize_share_filename("") == "findtrails-share"
    assert share.sanitize_share_filename("2027-04-12 Moab Rim (1).GPX") == "2027-04-12 Moab Rim (1).gpx"


def test_stage_dedupe_caps_and_cleanup(env, monkeypatch):
    manifest = share.stage_share_files(
        [("a.gpx", b"1"), ("a.gpx", b"22"), ("../a.gpx", b"333")], title="T")
    assert [f["name"] for f in manifest["files"]] == ["a.gpx", "a (2).gpx", "a (3).gpx"]
    found = share.get_staged_share(manifest["share_id"])
    assert found is not None and len(found[1]) == 3
    assert all(p.parent == (env / "shares" / manifest["share_id"]).resolve()
               for p in found[1])

    monkeypatch.setattr(share, "MAX_SHARE_FILES", 2)
    with pytest.raises(share.ShareError):
        share.stage_share_files([("a.gpx", b"1")] * 3)
    monkeypatch.setattr(share, "MAX_SHARE_FILES", 200)
    monkeypatch.setattr(share, "MAX_SHARE_FILE_BYTES", 2)
    with pytest.raises(share.ShareError):
        share.stage_share_files([("a.gpx", b"123")])
    monkeypatch.setattr(share, "MAX_SHARE_FILE_BYTES", 64 * 1024 * 1024)
    monkeypatch.setattr(share, "MAX_SHARE_TOTAL_BYTES", 3)
    with pytest.raises(share.ShareError):
        share.stage_share_files([("a.gpx", b"12"), ("b.gpx", b"12")])
    with pytest.raises(share.ShareError):
        share.stage_share_files([])

    # Cleanup: expired dirs go, fresh stay.
    old = share.stage_share_files([("old.gpx", b"x")])
    old_dir = env / "shares" / old["share_id"]
    import os
    import time
    past = time.time() - share.SHARE_TTL_S - 10
    os.utime(old_dir, (past, past))
    removed = share.cleanup_staged_shares()
    assert removed >= 1 and not old_dir.exists()
    assert share.get_staged_share(manifest["share_id"]) is not None


def test_staged_id_traversal_and_tampered_manifest(env):
    assert share.get_staged_share("../../etc") is None
    assert share.get_staged_share("z" * 32) is None
    assert share.get_staged_share("") is None
    manifest = share.stage_share_files([("a.gpx", b"data")])
    manifest_path = env / "shares" / manifest["share_id"] / "manifest.json"
    tampered = json.loads(manifest_path.read_text())
    tampered["files"][0]["name"] = "../../settings.json"
    manifest_path.write_text(json.dumps(tampered))
    assert share.get_staged_share(manifest["share_id"]) is None


# ------------------------------------------------------- command construction

def test_clipboard_command_mac_multi_arg_safe():
    paths = [Path('/tmp/a "quoted" trail.gpx'), Path("/tmp/b's.gpx")]
    argv, stdin = share.clipboard_command(paths, platform="darwin")
    assert argv[:4] == ["osascript", "-l", "JavaScript", "-e"]
    assert "NSPasteboard" in argv[4] and "writeObjects" in argv[4]
    # Paths are argv after --, never interpolated into the script.
    assert argv[5] == "--" and argv[6:] == [str(p) for p in paths]
    assert "quoted" not in argv[4] and stdin is None


def test_clipboard_command_windows_multi_stdin():
    paths = [Path(r"C:\Users\Craig\a trail.gpx"), Path(r"C:\Users\Craig\b.gpx")]
    argv, stdin = share.clipboard_command(paths, platform="win32")
    assert argv[0] == "powershell" and "-STA" in argv
    assert "SetFileDropList" in argv[-1]  # CF_HDROP
    assert stdin == "\n".join(str(p) for p in paths)
    assert "a trail" not in argv[-1]


def test_clipboard_linux_honest_unsupported():
    with pytest.raises(share.ShareUnsupported):
        share.clipboard_command([Path("/tmp/a.gpx")], platform="linux")
    caps = share.share_capabilities("linux")
    assert caps["clipboard_files"] is False
    assert share.share_capabilities("darwin")["reveal_label"] == "Reveal in Finder"
    assert share.share_capabilities("win32")["reveal_label"] == "Reveal in Explorer"


def test_reveal_command_per_os():
    # Use PurePosixPath for macOS/Linux cases so the test is host-OS independent
    # (a plain Path("/tmp/...") renders with backslashes when run on Windows).
    from pathlib import PurePosixPath

    one = [PurePosixPath("/tmp/shares/x/a.gpx")]
    assert share.reveal_command(one, "darwin") == ["open", "-R", "/tmp/shares/x/a.gpx"]
    assert share.reveal_command(one + [PurePosixPath("/tmp/shares/x/b.gpx")], "darwin") == \
        ["open", "/tmp/shares/x"]
    win = share.reveal_command([Path(r"C:\shares\x\a.gpx")], "win32")
    assert win[0] == "explorer" and win[1].startswith("/select,")
    assert len(win) == 2  # one argv element, no shell string
    assert share.reveal_command(one, "linux") == ["xdg-open", "/tmp/shares/x"]


def test_copy_and_reveal_execution_mocked():
    calls = []

    def fake_runner(argv, **kw):
        calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    share.copy_files_to_clipboard([Path("/tmp/a.gpx")], platform="darwin",
                                  runner=fake_runner)
    assert calls[0][1]["timeout"] == share.CLIPBOARD_TIMEOUT_S
    share.reveal_files([Path("/tmp/a.gpx")], platform="darwin", runner=fake_runner)

    def failing(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    with pytest.raises(share.ShareError):
        share.copy_files_to_clipboard([Path("/tmp/a.gpx")], platform="darwin",
                                      runner=failing)
    # Explorer exits 1 on success: not an error on Windows.
    share.reveal_files([Path(r"C:\a.gpx")], platform="win32", runner=failing)

    def timing_out(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))

    with pytest.raises(share.ShareError):
        share.copy_files_to_clipboard([Path("/tmp/a.gpx")], platform="win32",
                                      runner=timing_out)


# ------------------------------------------------------------------- API

def test_share_api_auth_required(env):
    client = _client()
    assert client.get("/api/share/capabilities").status_code == 401
    assert client.post("/api/share/stage", json={"kind": "trail", "trail_id": 1}).status_code == 401
    assert client.post("/api/share/" + "a" * 32 + "/copy").status_code == 401
    assert client.get("/api/share/capabilities", headers=AUTH).status_code == 200


def test_share_trail_trip_snapshot_api(env, monkeypatch):
    a = _trail(env, "Alpha", "aaa")
    b = _trail(env, "Beta", "bbb")
    trip = trips.create_trip("Moab", "2027-04-10", "2027-04-12")
    trips.add_trails_to_trip(trip["id"], [a["id"], b["id"]])
    trips.update_trip_trail(trip["id"], a["id"], {"day_date": "2027-04-11"})
    record = snapshots.save_snapshot(PNG_1PX, {"title": "View", "fileBase": "moab-view"})
    client = _client()

    # Trail stage + file download by staged id/index only.
    res = client.post("/api/share/stage", headers=AUTH,
                      json={"kind": "trail", "trail_id": a["id"], "fmt": "gpx"})
    assert res.status_code == 200, res.text
    staged = res.json()["share"]
    assert staged["files"][0]["name"] == "aaa.gpx"
    dl = client.get(f"/api/share/{staged['share_id']}/files/0", headers=AUTH)
    assert dl.status_code == 200 and dl.content == GPX
    assert client.get(f"/api/share/{staged['share_id']}/files/9",
                      headers=AUTH).status_code == 404
    assert client.get("/api/share/../../etc/files/0", headers=AUTH).status_code in (404, 405)

    # Trip default share stages ONE combined .gpx file (never zipped as a multi-file archive).
    res = client.post("/api/share/stage", headers=AUTH,
                      json={"kind": "trip", "trip_id": trip["id"]})
    assert res.status_code == 200, res.text
    comb_files = res.json()["share"]["files"]
    assert len(comb_files) == 1 and comb_files[0]["name"] == "Moab.gpx"

    # Trip multi-file with date-prefix names remains available when combined=False.
    res = client.post("/api/share/stage", headers=AUTH,
                      json={"kind": "trip", "trip_id": trip["id"], "date_prefix": True, "combined": False})
    assert res.status_code == 200, res.text
    names = [f["name"] for f in res.json()["share"]["files"]]
    assert names[0] == "2027-04-11 Alpha.gpx" and names[1] == "Beta.gpx"

    # Snapshot (gallery) stage.
    res = client.post("/api/share/stage", headers=AUTH,
                      json={"kind": "snapshot", "snapshot_id": record["id"]})
    assert res.status_code == 200, res.text
    assert res.json()["share"]["files"][0]["name"] == "moab-view-snapshot.png"

    # Unsaved snapshot upload stage; non-image refused.
    res = client.post("/api/share/stage-snapshot", headers=AUTH,
                      files={"file": ("x.png", PNG_1PX, "image/png")},
                      data={"name": "my view.png", "title": "View"})
    assert res.status_code == 200, res.text
    assert res.json()["share"]["files"][0]["name"] == "my view.png"
    res = client.post("/api/share/stage-snapshot", headers=AUTH,
                      files={"file": ("x.png", b"not an image", "image/png")})
    assert res.status_code == 400

    # Copy/reveal go through the OS helpers (mocked at module level).
    seen = {}
    monkeypatch.setattr(share, "copy_files_to_clipboard",
                        lambda paths: seen.setdefault("copy", [p.name for p in paths]))
    monkeypatch.setattr(share, "reveal_files",
                        lambda paths: seen.setdefault("reveal", [p.name for p in paths]))
    res = client.post(f"/api/share/{staged['share_id']}/copy", headers=AUTH)
    assert res.status_code == 200 and seen["copy"] == ["aaa.gpx"]
    res = client.post(f"/api/share/{staged['share_id']}/reveal", headers=AUTH)
    assert res.status_code == 200 and seen["reveal"] == ["aaa.gpx"]
    assert client.post("/api/share/" + "b" * 32 + "/copy",
                       headers=AUTH).status_code == 404


# ------------------------------------------------------------------- UI

def test_share_menu_surfaces_wired():
    # Row + popup delegated action, drawer/trip/gallery/snapshot triggers.
    assert 'data-action="open-share"' in JS
    assert JS.count('data-action="open-share"') >= 2  # row + popup
    for el_id in ("btn-elev-share", "btn-trip-share", "btn-gallery-share",
                  "btn-snapshot-share"):
        assert f'id="{el_id}"' in HTML
        assert el_id in JS
    assert 'aria-haspopup="menu"' in HTML
    assert 'setAttribute("role", "menu")' in JS
    assert 'role="menuitem"' in JS
    for key in ("ArrowDown", "ArrowUp", "Escape", "Home", "End"):
        assert key in JS
    assert "navigator.share" in JS and "canShare" in JS
    assert "onclick" not in JS and "onclick" not in HTML


def test_share_menu_model_gating_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    start = JS.index("/* Pure menu model")
    end = JS.index("let _shareCapsPromise")
    harness = JS[start:end] + """
const mac = shareMenuModel({canShareFiles:true, clipboardFiles:true,
  revealLabel:"Reveal in Finder", pasteHint:"Paste into Messages or Mail to attach",
  fileCount:3, downloadLabel:"Save .zip"});
const trailWin = shareMenuModel({canShareFiles:false, clipboardFiles:true,
  canSendToDevice:true, fileCount:1, downloadLabel:"Save GPX"});
const linux = shareMenuModel({canShareFiles:false, clipboardFiles:false,
  revealLabel:"Open containing folder", fileCount:1, downloadLabel:"Save GPX"});
const gpxNav = {share(){}, canShare(d){ return d.files[0].type.startsWith("image/"); }};
console.log(JSON.stringify({mac, trailWin, linux,
  gpx: canShareFileType("application/gpx+xml", gpxNav),
  png: canShareFileType("image/png", gpxNav),
  none: canShareFileType("image/png", {})}));
"""
    res = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    # Clean top: Save first, Share link + QR right under it.
    assert [i["id"] for i in out["mac"]] == ["download", "link", "copy", "share", "reveal"]
    assert out["mac"][0]["label"] == "Save .zip"
    assert out["mac"][1]["label"] == "Share link + QR…"
    assert out["mac"][2]["label"] == "Copy 3 files"
    # Trails: Save GPX, QR, then Send to Device; no View in Explore.
    assert [i["id"] for i in out["trailWin"]] == ["download", "link", "send", "copy", "reveal"]
    assert out["trailWin"][0]["label"] == "Save GPX"
    assert out["trailWin"][2]["label"] == "Send to Device"
    assert not any("Explore" in i["label"] for i in out["trailWin"])
    # No navigator.share for the type -> OS Share omitted; Copy disabled honestly.
    assert [i["id"] for i in out["linux"]] == ["download", "link", "copy", "reveal"]
    assert out["linux"][2]["enabled"] is False
    assert out["linux"][2]["label"] == "Copy file"
    assert out["gpx"] is False and out["png"] is True and out["none"] is False
