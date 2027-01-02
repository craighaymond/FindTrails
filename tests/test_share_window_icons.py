"""Upward arrows only where the function is actually 'up'/external.

Craig (2027-01-01): a button on the share window had an upward
pointing arrow for a function not associated with "up" (the
snapshot Share button's outbox-tray emoji). Internal navigation
buttons (Send To, Send trip, Choose/Pick Specific Trails) likewise
carried a diagonal up arrow; they open in-app dialogs, not external
sites. External web links keep the conventional diagonal arrow,
Download keeps its down arrow, and Update keeps its up arrow.
"""
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1]
        / "app" / "static" / "index.html").read_text(encoding="utf-8")


def test_share_and_internal_send_buttons_have_no_up_arrow():
    assert "📤 Share" not in HTML
    assert 'id="btn-snapshot-share"' in HTML
    assert ">Share</button>" in HTML
    for label in ("↗ Send To", "↗ Send trip to device",
                  "↗ Choose Specific Trails",
                  "↗ Pick Specific Trails"):
        assert label not in HTML, label
    for label in (">Send To</button>", ">Send trip to device</button>",
                  ">Choose Specific Trails…</button>",
                  "Pick Specific Trails &amp; All Options"):
        assert label in HTML, label


def test_meaningful_arrows_kept():
    # External web apps: diagonal arrow is the external-link cue.
    assert "Garmin Connect Web ↗" in HTML
    assert "Garmin Explore ↗" in HTML
    assert "Strava Route Builder ↗" in HTML
    # Download is a down arrow; updating is an up arrow.
    assert "⬇ Download" in HTML
    assert "⬆ Check for Updates" in HTML
