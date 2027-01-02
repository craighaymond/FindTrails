"""My Trails: left-list click updates the top-right details window.

Craig, 2027-01-01: clicking a trail trace on the map updated the
top-right name/details window, but clicking the same trail in the
left-hand list did not -- the window kept showing the previously
clicked trail. Both paths must share one selection: inspector,
highlight, and elevation drawer follow the clicked trail, and an
empty-map deselect clears the inspector too.
"""
from __future__ import annotations

import os
from pathlib import Path

from tests.test_editor_p0_ux import editor  # noqa: F401


def _inspector(page):
    return page.evaluate(
        """() => {
          const el = document.getElementById('map-trail-inspector');
          return {
            hidden: el.classList.contains('hidden'),
            trailId: el.dataset.trailId || '',
            title: el.querySelector('.popup-title')?.textContent?.trim() || '',
          };
        }"""
    )


def test_left_list_click_updates_details_window(editor):  # noqa: F811
    page = editor["page"]
    page.set_viewport_size({"width": 1400, "height": 900})
    page.evaluate(
        "document.querySelector('.tab-btn[data-tab=\"map\"]')?.click()")
    page.wait_for_timeout(600)
    rows = page.locator("#trail-list .trail-item[data-id]")
    rows.first.wait_for(state="visible", timeout=30000)
    assert rows.count() >= 2

    # Click first trail in the left list: details window shows it.
    first_id = rows.nth(0).get_attribute("data-id")
    rows.nth(0).click()
    page.wait_for_timeout(900)
    insp = _inspector(page)
    assert not insp["hidden"], "details window not shown after left-list click"
    assert insp["trailId"] == first_id
    assert insp["title"]

    # Click a different trail in the left list: window must follow,
    # not keep showing the first trail.
    second_id = rows.nth(1).get_attribute("data-id")
    assert second_id != first_id
    rows.nth(1).click()
    page.wait_for_timeout(900)
    insp = _inspector(page)
    assert not insp["hidden"]
    assert insp["trailId"] == second_id, (
        f"details window stale: shows trail {insp['trailId']}, "
        f"clicked {second_id}")
    assert page.locator(
        "#trail-list .trail-item.selected").get_attribute("data-id") == second_id

    # Details layout: distance and gain each on their own larger line,
    # difficulty next, then estimated time (activity in parentheses)
    # and average/max grade -- max grade is the steepest section, so
    # no separate steepest line.
    page.wait_for_function(
        """() => document.querySelector(
          '#map-trail-inspector .popup-stat-grade')
          ?.textContent.includes('% max')""",
        timeout=10000)
    lines = page.evaluate(
        """() => [...document.querySelectorAll(
            '#map-trail-inspector .popup-stats > div')].map((d) => ({
              cls: d.className,
              text: d.textContent.trim(),
              fontSize: parseFloat(getComputedStyle(d).fontSize),
            }))""")
    texts = [line["text"] for line in lines]
    assert texts[0].startswith("Distance:"), texts
    assert texts[1].startswith("Elev Gain:"), texts
    assert texts[2].startswith("Difficulty:"), texts
    assert texts[3].startswith("Estimated time:"), texts
    assert "(hike)" in texts[3], texts
    assert texts[4].startswith("Grade:"), texts
    assert "% avg" in texts[4] and "% max" in texts[4], texts
    assert not any("Steepest" in t for t in texts), texts
    # No Open Folder button on the details card (header one stays).
    assert page.locator(
        "#map-trail-inspector button", has_text="Open Folder").count() == 0
    assert page.locator("#btn-open-library-folder").count() == 1
    # GPX / Send / Share merged into one Save & Share menu button.
    insp_btns = page.evaluate(
        """() => [...document.querySelectorAll(
            '#map-trail-inspector .popup-actions button, '
            + '#map-trail-inspector .popup-actions a')]
          .map((b) => b.textContent.trim())""")
    assert "Save & Share" in insp_btns, insp_btns
    assert "Send to Device" not in insp_btns, insp_btns
    assert "Share" not in insp_btns, insp_btns
    assert not any(b.endswith("GPX") and b != "Edit GPX" for b in insp_btns), insp_btns
    page.locator(
        "#map-trail-inspector button", has_text="Save & Share").click()
    page.wait_for_timeout(700)
    menu_items = page.evaluate(
        """() => [...document.querySelectorAll(
            '.share-menu:not(.hidden) [data-share-action]')]
          .map((b) => b.querySelector('.share-menu-item-label')
            ?.textContent.trim())""")
    assert menu_items[:3] == [
        "Save GPX", "Share link + QR…", "Send to Device"], menu_items
    assert not any("Explore" in (m or "") for m in menu_items), menu_items
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    # Distance, elev gain, estimated time and grade all the same
    # headline size (Craig 2027-01-02); difficulty stays smaller.
    assert lines[0]["fontSize"] == lines[1]["fontSize"], lines
    assert lines[3]["fontSize"] == lines[0]["fontSize"], lines
    assert lines[4]["fontSize"] == lines[0]["fontSize"], lines
    assert lines[0]["fontSize"] > lines[2]["fontSize"], lines

    out = os.environ.get("FINDTRAILS_SELECTION_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / "my-trails-selection-sync.png"))

    # Empty-map deselect clears the details window as well.
    box = page.locator("#map canvas").first.bounding_box()
    assert box
    page.mouse.click(box["x"] + 40, box["y"] + 130)
    page.wait_for_timeout(400)
    assert page.locator("#trail-list .trail-item.selected").count() == 0
    assert _inspector(page)["hidden"], "details window stale after deselect"


def test_selection_sync_wiring_present():
    src = (Path(__file__).parent.parent / "app/static/app.js").read_text(
        encoding="utf-8")
    # zoomToTrail (left-list path) must fill the same inspector the
    # map-trace click fills, and deselect must close it.
    zoom = src[src.index("window.zoomToTrail = "):]
    zoom = zoom[:zoom.index("\n};")]
    assert "showTrailPopup(t," in zoom
    deselect = src[src.index("function _deselectLibraryTrail()"):]
    deselect = deselect[:deselect.index("\n}")]
    assert "closeTrailInspector()" in deselect
    # Explore right card carries the same detail stats.
    explore = src[src.index("function openExploreTrailInspector"):]
    explore = explore[:explore.index("\nfunction closeTrailInspector")]
    for cls in ("popup-stat-distance", "popup-stat-gain",
                "popup-stat-difficulty", "popup-stat-est-time",
                "popup-stat-grade"):
        assert cls in explore, cls
    # Estimated time + grade headline-sized like distance, both cards.
    assert src.count("popup-stat-big popup-stat-est-time") == 2
    assert src.count("popup-stat-big popup-stat-grade") == 2
    assert "_fillExploreInspectorStats" in src
    # Explore left-list + button is enlarged.
    assert "explore-row-add-btn" in src
    css = (Path(__file__).parent.parent / "app/static/styles.css").read_text(
        encoding="utf-8")
    add_btn = css[css.index(".explore-row-add-btn"):]
    assert "font-size: 20px" in add_btn[:300]
