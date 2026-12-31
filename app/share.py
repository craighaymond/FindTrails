"""Share-menu staging + OS clipboard/reveal helpers.

Exports are staged as real files under ``data/shares/<share-id>/`` so
the OS clipboard can carry *file references* (paste into Messages /
Mail / Finder / Explorer attaches the actual file, not its path as
text) and Reveal can point at a real file. Share IDs are server
UUIDs; client input never becomes a filesystem path — copy/reveal/
download address a staged share by ID (+ file index) only, and every
resolved path is verified inside its share directory.

Clipboard file references:
- macOS: ``osascript -l JavaScript`` + NSPasteboard ``writeObjects``
  with NSURLs. Paths travel as argv, never interpolated into the
  script, so quotes/spaces/unicode in names cannot break out.
- Windows: PowerShell (STA) + ``Clipboard.SetFileDropList`` (the
  CF_HDROP format Explorer/Mail paste expects). Paths travel on
  stdin, one per line; staged names are sanitized newline-free.
- Linux: no portable file-clipboard standard across X11/Wayland
  desktops, so copy reports unsupported honestly instead of putting
  a path string on the clipboard and pretending it is a file.

Staged shares are cleaned up opportunistically on each new stage:
older than ``SHARE_TTL_S`` or beyond the newest ``MAX_STAGED_SHARES``
directories. The clipboard holds references, so a share must outlive
the paste — a week is generous; the count cap bounds disk use.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from app.config import DATA_DIR

SHARES_DIR = DATA_DIR / "shares"
MAX_SHARE_FILES = 200
MAX_SHARE_FILE_BYTES = 64 * 1024 * 1024
MAX_SHARE_TOTAL_BYTES = 256 * 1024 * 1024
MAX_STAGED_SHARES = 50
SHARE_TTL_S = 7 * 24 * 3600
CLIPBOARD_TIMEOUT_S = 15.0
_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_LOCK = threading.Lock()

CONTENT_TYPES = {
    ".gpx": "application/gpx+xml",
    ".kml": "application/vnd.google-earth.kml+xml",
    ".geojson": "application/geo+json",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".zip": "application/zip",
}

_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class ShareError(ValueError):
    """Client-facing share validation failure."""


class ShareUnsupported(ShareError):
    """This OS cannot put file references on the clipboard."""


def shares_dir() -> Path:
    # Module attribute lookup so tests can monkeypatch SHARES_DIR.
    return SHARES_DIR


def sanitize_share_filename(name: str, fallback: str = "findtrails-share") -> str:
    """One safe filename: no directories, no shell/OS-hostile chars.

    Keeps spaces/parentheses/dashes (readable in Messages/Mail),
    strips path separators, quotes, control chars (incl. newline,
    which the Windows stdin protocol relies on), and trailing
    dots/spaces Windows would silently eat. Reserved device names
    get a suffix. Extension (last dot) is preserved, lowercased.
    """
    raw = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem, dot, ext = raw.rpartition(".")
    if not dot or not ext or len(ext) > 10 or not ext.isalnum():
        stem, ext = raw, ""
    clean_stem = "".join(
        c if (c.isalnum() or c in " ._-()") else "_" for c in stem
    ).strip(" .")
    clean_stem = re.sub(r"\s+", " ", clean_stem)[:110].strip(" .") or fallback
    if clean_stem.lower() in _WINDOWS_RESERVED:
        clean_stem += "_file"
    return f"{clean_stem}.{ext.lower()}" if ext else clean_stem


def _dedupe_names(names: list[str]) -> list[str]:
    used: set[str] = set()
    out: list[str] = []
    for name in names:
        stem, dot, ext = name.rpartition(".")
        candidate, n = name, 2
        while candidate.lower() in used:
            candidate = f"{stem} ({n}).{ext}" if dot else f"{name} ({n})"
            n += 1
        used.add(candidate.lower())
        out.append(candidate)
    return out


def cleanup_staged_shares(now: float | None = None) -> int:
    """Drop expired / excess staged shares. Returns dirs removed."""
    base = shares_dir()
    if not base.is_dir():
        return 0
    now = time.time() if now is None else now
    entries = []
    for child in base.iterdir():
        if not child.is_dir() or not _ID_RE.match(child.name):
            continue
        try:
            entries.append((child.stat().st_mtime, child))
        except OSError:
            continue
    entries.sort(key=lambda e: e[0], reverse=True)  # newest first
    removed = 0
    for idx, (mtime, child) in enumerate(entries):
        if idx >= MAX_STAGED_SHARES or now - mtime > SHARE_TTL_S:
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    return removed


def stage_share_files(
    items: list[tuple[str, bytes]], title: str = "", subject: str | None = None
) -> dict[str, Any]:
    """Write export copies into a fresh staged share; return its manifest.

    ``items`` is (desired filename, bytes). Caps are enforced before
    anything is written, so a refused share leaves no partial dir.
    ``subject`` (e.g. ``trip:12:combined``) lets share links be matched
    to earlier uploads of the same thing for safe re-sharing.
    """
    if not items:
        raise ShareError("Nothing to share")
    if len(items) > MAX_SHARE_FILES:
        raise ShareError(
            f"Share is limited to {MAX_SHARE_FILES} files "
            f"({len(items)} requested) — use Export .zip instead"
        )
    total = 0
    for name, data in items:
        if len(data) > MAX_SHARE_FILE_BYTES:
            raise ShareError(
                f"{sanitize_share_filename(name)} is too large to share "
                f"({MAX_SHARE_FILE_BYTES // (1024 * 1024)} MB max per file)"
            )
        total += len(data)
    if total > MAX_SHARE_TOTAL_BYTES:
        raise ShareError(
            f"Share is too large ({MAX_SHARE_TOTAL_BYTES // (1024 * 1024)} MB "
            "max total) — use Export .zip instead"
        )
    names = _dedupe_names([sanitize_share_filename(n) for n, _ in items])
    share_id = uuid.uuid4().hex
    share_path = shares_dir() / share_id
    files = []
    with _LOCK:
        cleanup_staged_shares()
        share_path.mkdir(parents=True, exist_ok=False)
        try:
            for index, ((_, data), name) in enumerate(zip(items, names)):
                dest = share_path / name
                # Sanitized names have no separators; assert containment
                # anyway so a future sanitizer change cannot escape.
                if dest.resolve().parent != share_path.resolve():
                    raise ShareError("Invalid share filename")
                dest.write_bytes(data)
                files.append({
                    "index": index,
                    "name": name,
                    "size": len(data),
                    "content_type": CONTENT_TYPES.get(
                        Path(name).suffix.lower(), "application/octet-stream"
                    ),
                })
            manifest = {
                "share_id": share_id,
                "title": str(title or "")[:300],
                "subject": str(subject)[:120] if subject else None,
                "created_at": time.time(),
                "files": files,
            }
            (share_path / "manifest.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
        except BaseException:
            shutil.rmtree(share_path, ignore_errors=True)
            raise
    return manifest


def get_staged_share(share_id: str) -> tuple[dict[str, Any], list[Path]] | None:
    """(manifest, file paths) for a staged ID, or None.

    The ID must be a server UUID shape and every manifest name must
    resolve inside the share dir — a tampered manifest cannot point
    copy/reveal/download at arbitrary files.
    """
    if not isinstance(share_id, str) or not _ID_RE.match(share_id):
        return None
    share_path = shares_dir() / share_id
    try:
        manifest = json.loads(
            (share_path / "manifest.json").read_text(encoding="utf-8")
        )
    except Exception:
        return None
    if not isinstance(manifest, dict) or manifest.get("share_id") != share_id:
        return None
    paths: list[Path] = []
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        return None
    base = share_path.resolve()
    for entry in files:
        if not isinstance(entry, dict):
            return None
        name = entry.get("name")
        if not isinstance(name, str) or name != sanitize_share_filename(name):
            return None
        path = (share_path / name).resolve()
        if path.parent != base or not path.is_file():
            return None
        paths.append(path)
    return manifest, paths


# ------------------------------------------------------------ OS commands
# Pure construction (argv + stdin), separated from execution so tests
# can pin the exact per-OS command without a Mac/Windows box. Paths
# are never interpolated into a script string.

_MAC_CLIPBOARD_JXA = (
    "ObjC.import('AppKit');"
    "function run(argv){"
    "var pb=$.NSPasteboard.generalPasteboard;"
    "pb.clearContents;"
    "var urls=argv.map(function(p){return $.NSURL.fileURLWithPath(p);});"
    "if(!pb.writeObjects(urls)){throw new Error('NSPasteboard write failed');}"
    "return 'ok';}"
)

_WIN_CLIPBOARD_PS = (
    "Add-Type -AssemblyName System.Windows.Forms;"
    "$raw=[Console]::In.ReadToEnd();"
    "$paths=@($raw -split \"`n\" | ForEach-Object {$_.TrimEnd(\"`r\")} "
    "| Where-Object {$_ -ne ''});"
    "if($paths.Count -eq 0){throw 'No files to copy'};"
    "$list=New-Object System.Collections.Specialized.StringCollection;"
    "foreach($p in $paths){[void]$list.Add($p)};"
    "[System.Windows.Forms.Clipboard]::SetFileDropList($list);"
    "Write-Output 'ok'"
)


def clipboard_command(
    paths: list[Path], platform: str | None = None
) -> tuple[list[str], str | None]:
    """(argv, stdin) putting file references on the OS clipboard."""
    platform = platform or sys.platform
    if not paths:
        raise ShareError("Nothing to copy")
    if platform == "darwin":
        return (
            ["osascript", "-l", "JavaScript", "-e", _MAC_CLIPBOARD_JXA, "--",
             *[str(p) for p in paths]],
            None,
        )
    if platform == "win32":
        return (
            ["powershell", "-NoProfile", "-NonInteractive", "-STA",
             "-Command", _WIN_CLIPBOARD_PS],
            "\n".join(str(p) for p in paths),
        )
    raise ShareUnsupported(
        "Copying files to the clipboard isn't supported on this "
        "operating system — use Download, then attach the file."
    )


def reveal_command(
    paths: list[Path], platform: str | None = None
) -> list[str]:
    """argv revealing staged file(s) in Finder/Explorer/file manager.

    One file: select it. Several: open their (staged) folder, since
    Explorer/Finder select-one semantics would hide the rest.
    """
    platform = platform or sys.platform
    if not paths:
        raise ShareError("Nothing to reveal")
    if platform == "darwin":
        if len(paths) == 1:
            return ["open", "-R", str(paths[0])]
        return ["open", str(paths[0].parent)]
    if platform == "win32":
        if len(paths) == 1:
            # Single argv element: explorer parses /select,<path> itself;
            # no shell ever sees the path.
            return ["explorer", f"/select,{os.path.normpath(str(paths[0]))}"]
        return ["explorer", os.path.normpath(str(paths[0].parent))]
    return ["xdg-open", str(paths[0].parent)]


def share_capabilities(platform: str | None = None) -> dict[str, Any]:
    platform = platform or sys.platform
    return {
        "platform": platform,
        "clipboard_files": platform in ("darwin", "win32"),
        "reveal_label": (
            "Reveal in Finder" if platform == "darwin"
            else "Reveal in Explorer" if platform == "win32"
            else "Open containing folder"
        ),
        "paste_hint": (
            "Paste into Messages or Mail to attach"
            if platform == "darwin"
            else "Paste into Mail or Explorer to attach"
            if platform == "win32"
            else ""
        ),
    }


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def copy_files_to_clipboard(
    paths: list[Path],
    platform: str | None = None,
    runner: Runner = subprocess.run,
) -> None:
    argv, stdin = clipboard_command(paths, platform)
    try:
        proc = runner(
            argv, input=stdin, capture_output=True, text=True,
            timeout=CLIPBOARD_TIMEOUT_S, shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ShareError("Copying to the clipboard timed out") from exc
    except OSError as exc:
        raise ShareError(f"Could not run the clipboard helper: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        raise ShareError(
            "Could not copy file(s) to the clipboard"
            + (f": {detail}" if detail else "")
        )


def reveal_files(
    paths: list[Path],
    platform: str | None = None,
    runner: Runner = subprocess.run,
) -> None:
    argv = reveal_command(paths, platform)
    try:
        proc = runner(
            argv, capture_output=True, text=True,
            timeout=CLIPBOARD_TIMEOUT_S, shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ShareError("Opening the file manager timed out") from exc
    except OSError as exc:
        raise ShareError(f"Could not open the file manager: {exc}") from exc
    # Explorer exits 1 even on success; only macOS/Linux codes count.
    if (platform or sys.platform) != "win32" and proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:200]
        raise ShareError(
            "Could not reveal the file(s)" + (f": {detail}" if detail else "")
        )
