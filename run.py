from __future__ import annotations

import argparse
import atexit
import json
import os
import socket
import threading
import time
import urllib.request
import webbrowser

import uvicorn

from app.config import DATA_DIR
from app.security import get_or_create_token

RUNTIME_FILE = DATA_DIR / "runtime.json"


def _is_our_server(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=0.8) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8"))
                return payload.get("app") in ("findtrails", "gps-trail-manager")
    except Exception:
        return False
    return False


def _get_existing_instance_url() -> str | None:
    if not RUNTIME_FILE.exists():
        return None
    try:
        info = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
        url = info.get("url")
        if url and _is_our_server(url):
            return url
    except Exception:
        pass
    return None


def _is_port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _find_free_port(host: str, preferred_port: int, max_attempts: int = 100) -> int:
    for port in range(preferred_port, preferred_port + max_attempts):
        if _is_port_free(host, port):
            return port
    # Fallback: ask OS for any free ephemeral port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _write_runtime(host: str, port: int, url: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RUNTIME_FILE.write_text(
        json.dumps({"host": host, "port": port, "url": url, "pid": os.getpid()}, indent=2),
        encoding="utf-8",
    )


def _cleanup_runtime(expected_pid: int) -> None:
    try:
        if RUNTIME_FILE.exists():
            info = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
            if info.get("pid") == expected_pid:
                RUNTIME_FILE.unlink()
    except Exception:
        pass


def _open_browser_when_ready(base_url: str, launch_url: str, timeout: float = 30.0) -> None:
    """Open the browser once /api/health answers, not after a fixed sleep.

    A fixed delay opened a dead tab whenever server import/boot ran long
    (and wasted the delay when boot was fast). Poll briefly; on timeout
    open anyway so the user still gets a tab to retry from."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _is_our_server(base_url):
            break
        time.sleep(0.15)
    webbrowser.open(launch_url)


def main() -> None:
    from app.version import APP_VERSION

    parser = argparse.ArgumentParser(description="FindTrails local web server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Preferred starting port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    parser.add_argument("--verbose", action="store_true", help="Show detailed HTTP request logs")
    args = parser.parse_args()

    # 1. If our own FindTrails server is already running, reuse it instead of spawning a duplicate
    existing_url = _get_existing_instance_url()
    if existing_url:
        print(f"FindTrails is already running at {existing_url}")
        if not args.no_browser:
            webbrowser.open(f"{existing_url}/#ft_token={get_or_create_token()}")
        return

    # 2. Never step on an occupied port—find the first guaranteed-free port
    port = _find_free_port(args.host, args.port)
    url = f"http://{args.host}:{port}"
    if port != args.port:
        print(f"Port {args.port} is in use by another app; using free port {port} instead.")

    _write_runtime(args.host, port, url)
    atexit.register(_cleanup_runtime, os.getpid())

    launch_url = f"{url}/#ft_token={get_or_create_token()}"
    print(f"FindTrails v{APP_VERSION} running at {url}")
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"WARNING: binding to {args.host} makes FindTrails reachable from other "
            "devices. The API still requires the access token; only open the "
            "token link below on devices you trust, and never share it."
        )
        print(f"Open this link on the other device: {launch_url}")
    print('Keep this window open while using FindTrails, or click "Exit App" in your browser to stop.')
    if not args.no_browser:
        threading.Thread(target=_open_browser_when_ready, args=(url, launch_url), daemon=True).start()

    from app.main import app as fastapi_app

    uvicorn.run(
        fastapi_app,
        host=args.host,
        port=port,
        reload=False,
        access_log=args.verbose,
        log_level="info" if args.verbose else "warning",
    )


if __name__ == "__main__":
    main()
