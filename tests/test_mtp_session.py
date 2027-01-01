"""MTP watch-hang guards: one session at a time, queue timeout,
kill-on-timeout with a clear reason, COM handles closed."""
import subprocess
import threading
from pathlib import Path

import pytest

from app import devices


def test_mtp_session_serializes_and_times_out(monkeypatch):
    monkeypatch.setattr(devices, "MTP_SESSION_TIMEOUT_SECONDS", 0.2)
    held = threading.Event()
    release = threading.Event()

    def holder():
        with devices._mtp_session("copy to device"):
            held.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert held.wait(5)
        with pytest.raises(RuntimeError, match="another device operation"):
            with devices._mtp_session("device scan"):
                pass
    finally:
        release.set()
        t.join(5)
    # Session free again, and nested (whole-op) entry is reentrant.
    with devices._mtp_session("copy to device"):
        with devices._mtp_session("delete from device"):
            pass


def test_mtp_ps_timeout_kills_process_and_surfaces_reason(monkeypatch):
    monkeypatch.setattr(devices.sys, "platform", "win32")
    monkeypatch.setattr(devices, "MTP_TIMEOUT_SETTLE_SECONDS", 0)
    calls = {"kill": 0, "script": ""}

    class FakeProc:
        returncode = None

        def communicate(self, timeout=None):
            if timeout and timeout < 10:
                raise subprocess.TimeoutExpired("powershell", timeout)
            return "", ""

        def kill(self):
            calls["kill"] += 1

    def fake_popen(argv, **kw):
        import base64
        calls["script"] = base64.b64decode(argv[-1]).decode("utf-16-le")
        return FakeProc()

    monkeypatch.setattr(devices.subprocess, "Popen", fake_popen)
    with pytest.raises(RuntimeError, match="timed out after 1s"):
        devices._run_mtp_ps("$sh = New-Object -ComObject Shell.Application",
                            timeout=1.0, op="copy to device")
    assert calls["kill"] == 1
    # COM handle closed in a finally, whatever happens.
    assert "ReleaseComObject($sh)" in calls["script"]
    assert "finally" in calls["script"]


def test_mtp_ops_hold_one_session_and_wpd_closes_handles():
    root = Path(__file__).resolve().parent.parent
    src = (root / "app/devices.py").read_text()
    assert '_mtp_session("copy to device")' in src
    for op in ("device detection", "device scan", "read from device",
               "delete from device"):
        assert f'op="{op}"' in src
    wpd = (root / "app/wpd_delete.py").read_text()
    assert "FinalReleaseComObject" in wpd
    assert "device.Close()" in wpd
    assert "Release(en)" in wpd  # enumerator
    assert "Release(mgr)" in wpd
