"""My Trails: click empty map deselects highlighted trail (v1.0.68 report)."""
from __future__ import annotations

import os
from pathlib import Path

from tests.test_editor_p0_ux import editor  # noqa: F401


def test_empty_map_click_deselects(editor):  # noqa: F811
    page = editor["page"]
    page.set_viewport_size({"width": 1400, "height": 900})
    page.evaluate(
        "document.querySelector('.tab-btn[data-tab=\"map\"]')?.click()")
    page.wait_for_timeout(600)
    # Select first library trail via its row (real click path).
    row = page.locator("#trail-list .trail-item").first
    row.wait_for(state="visible", timeout=10000)
    row.click()
    page.wait_for_timeout(900)
    assert page.locator("#trail-list .trail-item.selected").count() == 1
    # Click a map corner away from trails/controls: empty map.
    box = page.locator("#map canvas").first.bounding_box()
    assert box
    page.mouse.click(box["x"] + 40, box["y"] + 130)
    page.wait_for_timeout(400)
    assert page.locator("#trail-list .trail-item.selected").count() == 0
    out = os.environ.get("FINDTRAILS_DESELECT_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / "my-trails-deselected.png"))


def test_deselect_wiring_present():
    src = (Path(__file__).parent.parent / "app/static/app.js").read_text(
        encoding="utf-8")
    assert "function _deselectLibraryTrail()" in src
    assert "if (!hits.length) _deselectLibraryTrail();" in src
    # Trail/cluster/pin hits must not deselect.
    for layer in ("clusters", "unclustered-point", "trail-pins-layer",
                  "trail-lines-layer", "trail-lines-labels"):
        assert f'"{layer}"' in src
