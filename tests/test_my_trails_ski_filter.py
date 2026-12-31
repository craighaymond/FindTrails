"""My Trails activity chips must match stored activities, not just name/notes.

Report (2026-12-31): ski runs in My Trails disappeared when the Ski chip
was clicked, while other routes with "ski" in their name showed. Root
cause: getFilteredLibraryTrails() built its match blob from
name/source/notes only, omitting t.activities -- unlike Devices,
Trip picker, and Trail Search, which all include activities.
"""
from __future__ import annotations

import os
from pathlib import Path

from tests.test_editor_p0_ux import editor  # noqa: F401


def test_ski_chip_matches_stored_activities(editor):  # noqa: F811
    page = editor["page"]
    page.set_viewport_size({"width": 1400, "height": 900})
    page.evaluate(
        "document.querySelector('.tab-btn[data-tab=\"map\"]')?.click()")
    page.wait_for_timeout(600)
    # Keep a debounced library refresh from overwriting injected trails.
    page.route("**/api/trails*", lambda r: r.abort())
    page.evaluate(
        """() => {
          const base = {source: "device:fenix 6 Pro Solar", notes: "",
            country: "United States", state: "Arizona", distance_km: 3.2,
            elevation_gain_m: 420, route_type: "One-Way", difficulty: "",
            user_rating: 0, start_lat: 35.33, start_lon: -111.70};
          state.trails = [
            {...base, id: 9001, name: "Sunrise Run 12", difficulty: "Green",
             created_at: new Date().toISOString(),
             activities: ["Alpine Skiing"]},
            {...base, id: 9002, name: "Agassiz Face", difficulty: "Blue",
             created_at: new Date().toISOString(),
             activities: '["Snowboarding"]'},
            {...base, id: 9003, name: "Desert Walk", difficulty: "Green",
             created_at: "2020-01-01T00:00:00Z",
             activities: ["Hiking"]},
            {...base, id: 9004, name: "Ski Lodge Loop", difficulty: "Black",
             created_at: "2020-01-01T00:00:00Z",
             activities: ["Hiking"]},
            {...base, id: 9005, name: "Expert Chute", difficulty: "Black",
             created_at: new Date().toISOString(),
             activities: ["Alpine Skiing"]},
          ];
          window.__skiTrails = state.trails;
          state.libraryTotal = state.trails.length;
          state.libraryLoaded = true;
          libFilterState.include.clear();
          libFilterState.exclude.clear();
          libFilterState.mode = "all";
          libFilterState.diffTiers.clear();
          libFilterState._syncVisuals?.();
          libFilterState._syncDiffVisuals?.();
          renderTrailList();
        }""")
    page.wait_for_timeout(300)
    names = page.locator("#trail-list .trail-item-title-text").all_inner_texts()
    assert "Sunrise Run 12" in names and "Desert Walk" in names

    page.evaluate(
        "document.querySelector('#lib-chips .filter-chip[data-chip=\"ski\"]')?.click()")
    page.wait_for_timeout(400)
    names = page.locator("#trail-list .trail-item-title-text").all_inner_texts()
    # Ski runs whose names contain no ski/snow keywords must stay visible
    # via their stored activities (array and JSON-string forms).
    assert "Sunrise Run 12" in names, names
    assert "Agassiz Face" in names, names
    assert "Desert Walk" not in names, names
    out = os.environ.get("FINDTRAILS_SKIFILTER_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        # Expand FILTERS and restore injected trails (a poll refresh may
        # have replaced them), then shoot immediately.
        page.evaluate(
            """() => {
              state.trails = window.__skiTrails;
              state.libraryTotal = state.trails.length;
              const btn = document.getElementById("btn-toggle-filters-box");
              if (btn && btn.getAttribute("aria-expanded") !== "true") btn.click();
              renderTrailList();
              return [state.trails.length,
                document.querySelectorAll("#trail-list .trail-item").length,
                document.getElementById("filter-library")?.value,
                [...libFilterState.include], libFilterState.mode];
            }""")
        page.screenshot(path=str(Path(out) / "my-trails-ski-filter.png"))
    # Ski + Easy/Moderate (green/blue) = the downloadable ski set.
    page.evaluate(
        """() => {
          for (const tier of ["green", "blue"]) {
            document.querySelector(
              `#library-diff-chips [data-diff-tier="${tier}"]`)?.click();
          }
        }""")
    page.wait_for_timeout(300)
    names = page.locator("#trail-list .trail-item-title-text").all_inner_texts()
    assert sorted(names) == ["Agassiz Face", "Sunrise Run 12"], names
    # Batch actions act on exactly that filtered set.
    assert "Add filtered to group (2)" in page.locator(
        "#btn-lib-group-filtered").inner_text()
    assert "Send filtered (2)" in page.locator(
        "#btn-lib-send-filtered").inner_text()
    page.evaluate(
        """() => {
          window.__groupIds = null;
          window.addTrailsToDeviceGroupPrompt = (ids) => {
            window.__groupIds = ids;
          };
          document.getElementById("btn-lib-group-filtered")?.click();
        }""")
    assert page.evaluate("window.__groupIds") == [9001, 9002]
    page.evaluate(
        "document.getElementById('btn-lib-send-filtered')?.click()")
    page.wait_for_timeout(500)
    assert "2 trails selected" in page.locator(
        "#send-modal-trail-name").inner_text()
    page.evaluate("document.getElementById('btn-close-send-modal')?.click()")
    # Recent chip: only trails added in the last 30 days.
    page.evaluate(
        """() => {
          document.querySelector('#lib-chips .filter-chip[data-chip="all"]')?.click();
          document.querySelector(
            '#lib-chips .filter-chip[data-chip="recent"]')?.click();
        }""")
    page.wait_for_timeout(300)
    names = page.locator("#trail-list .trail-item-title-text").all_inner_texts()
    assert sorted(names) == ["Agassiz Face", "Expert Chute",
                             "Sunrise Run 12"], names
    # Clear the chip so later tests sharing this page see the full list.
    page.evaluate(
        "document.querySelector('#lib-chips .filter-chip[data-chip=\"all\"]')?.click()")
    page.wait_for_timeout(300)


def test_library_filter_blob_includes_activities():
    src = (Path(__file__).parent.parent / "app/static/app.js").read_text(
        encoding="utf-8")
    start = src.index("function getFilteredLibraryTrails()")
    body = src[start:start + 1600]
    assert "t.activities" in body
