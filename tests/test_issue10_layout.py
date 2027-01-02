"""Issue #10 Section 1 layout-bug regressions (browser, offline).

Each test reproduces one audit bug in the real UI and asserts the fixed
geometry: no label overlap, no covered toolbar buttons, no truncated
placeholder/dropdown text, junction labels deconflicted + fit padding,
and no red validation warning on editor open. Bug 2 (callout clipped)
was already fixed by the docked inspector; pinned here.
Screenshots: set FINDTRAILS_ISSUE10_SHOTS to a directory.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.test_editor_p0_ux import close_editor, editor, open_editor  # noqa: F401


def shot(env, name):
    out = os.environ.get("FINDTRAILS_ISSUE10_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        env["page"].screenshot(path=str(Path(out) / f"issue10-{name}.png"))


@pytest.fixture()
def page(editor):  # noqa: F811
    p = editor["page"]
    p.set_viewport_size({"width": 1400, "height": 900})
    p.evaluate("document.querySelector('.tab-btn[data-tab=\"map\"]')?.click()")
    p.wait_for_timeout(300)
    yield p
    p.set_viewport_size({"width": 1400, "height": 900})


def test_issue10_01_elevation_xaxis_no_collision(editor, page):  # noqa: F811
    # 9.2 mi trail in a 720px chart: the 8 mi tick used to sit ~85px
    # from the end and overlap the bold total label.
    boxes = page.evaluate(
        """() => {
          const host = document.createElement('div');
          host.id = 'issue10-elev-host';
          host.style.cssText = 'position:fixed;left:20px;top:120px;width:720px;'
            + 'background:#0f1419;z-index:9999;padding:8px;';
          document.body.appendChild(host);
          const pts = [];
          for (let i = 0; i <= 100; i++) {
            pts.push({d_km: 14.81 * i / 100, ele_m: 300 + i * 3,
                      lat: 33.4 + i * 0.001, lon: -111.9});
          }
          renderElevationChart(host,
            {profile: pts, has_elevation: true, min_ele_m: 300, max_ele_m: 600},null);
          return [...host.querySelectorAll('svg text')].map(t => {
            const b = t.getBBox();
            return {text: t.textContent, x: b.x, y: b.y,
                    w: b.width, h: b.height};
          });
        }""")
    shot(editor, "01-elevation-xaxis")
    page.evaluate("document.getElementById('issue10-elev-host')?.remove()")
    total = [b for b in boxes if "km /" in b["text"]]
    assert total, boxes
    for b in boxes:
        if b is total[0] or abs(b["y"] - total[0]["y"]) > 2:
            continue
        overlap = not (b["x"] + b["w"] + 4 <= total[0]["x"]
                       or total[0]["x"] + total[0]["w"] + 4 <= b["x"])
        assert not overlap, f"x-axis label {b} overlaps total {total[0]}"


def test_issue10_02_inspector_not_clipped(editor, page):  # noqa: F811
    page.evaluate(
        """() => {
          const el = document.getElementById('map-trail-inspector');
          el.classList.remove('hidden', 'user-moved');
          el.innerHTML = '<div class="map-trail-inspector-header">'
            + '<strong>Flatiron via Siphon Draw</strong></div>'
            + '<div>4.5 mi · 2,995 ft gain</div>';
          _positionTrailInspector('map-trail-inspector',
                                  ['sat-date-badge', 'weather-card']);
        }""")
    page.wait_for_timeout(200)
    shot(editor, "02-inspector")
    geo = page.evaluate(
        """() => {
          const el = document.getElementById('map-trail-inspector');
          const wrap = el.offsetParent.getBoundingClientRect();
          const r = el.getBoundingClientRect();
          return {left: r.left - wrap.left, right: wrap.right - r.right,
                  top: r.top - wrap.top, bottom: wrap.bottom - r.bottom};
        }""")
    page.evaluate(
        "document.getElementById('map-trail-inspector').classList.add('hidden')")
    assert geo["left"] >= 0 and geo["right"] >= 0, geo
    assert geo["top"] >= 0 and geo["bottom"] >= 0, geo


def test_issue10_02b_inspector_not_on_weather_card(editor, page):  # noqa: F811
    # Craig 2027-01-02: the trail-details popup's default top-right
    # spot sat on top of the weather window. Weather appearing after
    # the popup (or growing loading -> forecast) must re-stack the
    # popup below it; weather hiding must let it move back up.
    geo = page.evaluate(
        """async () => {
          _saveTrailInspectorPos(null);
          const el = document.getElementById('map-trail-inspector');
          const wx = document.getElementById('weather-card');
          wx.classList.add('hidden');
          el.classList.remove('hidden', 'user-moved');
          el.innerHTML = '<div class="map-trail-inspector-header">'
            + '<strong>Flatiron via Siphon Draw</strong></div>'
            + '<div class="popup-stats">'
            + '<div class="popup-stat-big popup-stat-distance">Distance: <b>4.5 mi</b></div>'
            + '<div class="popup-stat-big popup-stat-gain">Elev Gain: <b>2,995 ft</b></div>'
            + '<div class="popup-stat-big popup-stat-grade">Grade: <b>12% avg / 38% max</b></div>'
            + '</div>';
          _positionTrailInspector('map-trail-inspector',
                                  ['sat-date-badge', 'weather-card']);
          const wrap = el.offsetParent.getBoundingClientRect();
          const before = el.getBoundingClientRect().top - wrap.top;
          // Weather turns on after the popup is already showing.
          await syncWeatherOverlay(null, false, true, 'weather-card',
                                   null, 'weather-radar', 'weather-radar-layer');
          const wxR = wx.getBoundingClientRect();
          const during = el.getBoundingClientRect().top - wrap.top;
          const wxBottom = wxR.bottom - wrap.top;
          // Weather turns back off: popup returns to the top.
          await syncWeatherOverlay({getLayer: () => null}, true, false,
                                   'weather-card', null,
                                   'weather-radar', 'weather-radar-layer');
          const after = el.getBoundingClientRect().top - wrap.top;
          const fonts = [...el.querySelectorAll('.popup-stat-big')]
            .map((d) => parseFloat(getComputedStyle(d).fontSize));
          return {before, during, wxBottom, after, fonts,
                  wxHidden: wx.classList.contains('hidden')};
        }""")
    shot(editor, "02b-inspector-weather")
    page.evaluate(
        "document.getElementById('map-trail-inspector').classList.add('hidden')")
    assert geo["during"] >= geo["wxBottom"] + 4, geo
    assert geo["after"] <= geo["before"] + 2, geo
    assert geo["wxHidden"], geo
    assert len(set(geo["fonts"])) == 1, geo


def test_issue10_03_explore_filters_do_not_cover_toolbar(editor, page):  # noqa: F811
    page.set_viewport_size({"width": 1024, "height": 768})
    page.evaluate("document.querySelector('.tab-btn[data-tab=\"explore\"]')?.click()")
    page.wait_for_timeout(800)
    shot(editor, "03-explore-filters-1024")
    geo = page.evaluate(
        """() => {
          const bar = document.getElementById('explore-top-bar');
          const pane = bar.parentElement;
          const controls = pane.querySelector(':scope > .map-controls');
          const b = bar.getBoundingClientRect();
          const c = controls.getBoundingClientRect();
          const covered = [...controls.querySelectorAll('button')]
            .filter(btn => btn.offsetParent !== null)
            .filter(btn => {
              const r = btn.getBoundingClientRect();
              return r.left < b.right && r.right > b.left
                  && r.top < b.bottom && r.bottom > b.top;
            }).map(btn => btn.textContent.trim());
          return {barTop: b.top, controlsBottom: c.bottom, covered};
        }""")
    assert geo["covered"] == [], geo
    assert geo["barTop"] >= geo["controlsBottom"] - 1, geo


def test_issue10_04_placeholder_and_state_dropdown_not_truncated(editor, page):  # noqa: F811
    page.set_viewport_size({"width": 1024, "height": 768})
    page.evaluate("document.querySelector('.tab-btn[data-tab=\"explore\"]')?.click()")
    page.wait_for_timeout(500)
    shot(editor, "04-place-search")
    fit = page.evaluate(
        """() => {
          const input = document.getElementById('explore-place-input');
          const cs = getComputedStyle(input);
          const probe = document.createElement('canvas').getContext('2d');
          probe.font = `${cs.fontSize} ${cs.fontFamily}`;
          const textW = probe.measureText(input.placeholder).width;
          const avail = input.clientWidth
            - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
          return {placeholder: input.placeholder, textW, avail};
        }""")
    assert fit["textW"] <= fit["avail"], fit

    page.evaluate("document.querySelector('.tab-btn[data-tab=\"map\"]')?.click()")
    page.wait_for_timeout(300)
    page.evaluate(
        "document.getElementById('filters-subwindow-body')"
        ".classList.remove('hidden')")
    page.wait_for_timeout(200)
    shot(editor, "04-state-dropdown")
    fit2 = page.evaluate(
        """() => {
          const sel = document.getElementById('filter-state');
          const cs = getComputedStyle(sel);
          const probe = document.createElement('canvas').getContext('2d');
          probe.font = `${cs.fontSize} ${cs.fontFamily}`;
          const label = sel.options[0].textContent;
          // leave room for the native dropdown arrow (~18px) + padding
          return {label, textW: probe.measureText(label).width,
                  avail: sel.clientWidth - 26};
        }""")
    assert fit2["textW"] <= fit2["avail"], fit2


def test_issue10_05_junction_labels_deconflicted(editor, page):  # noqa: F811
    ids = list(editor["ids"].values())[:3]
    trip_id = page.evaluate(
        """async (ids) => {
          const r = await fetch('/api/trips', {method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({name: 'Issue10 Junctions'})});
          const trip = (await r.json()).trip;
          for (const id of ids) {
            await fetch(`/api/trips/${trip.id}/trails`, {method: 'POST',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({trail_ids: [id]})});
          }
          return trip.id;
        }""", ids)
    page.evaluate("document.querySelector('.tab-btn[data-tab=\"trips\"]')?.click()")
    page.wait_for_timeout(500)
    page.evaluate(f"openTrip({trip_id})")
    page.wait_for_function(
        "tripsState.map && tripsState.mapLoaded", timeout=20000)
    page.wait_for_timeout(1500)
    shot(editor, "05-junction-labels")
    layout = page.evaluate(
        """() => ['trip-endpoints-label', 'trip-pins-label'].map(id => {
          const layer = tripsState.map.getLayer(id);
          return {id,
            allowOverlap: tripsState.map.getLayoutProperty(
              id, 'text-allow-overlap'),
            variableAnchor: tripsState.map.getLayoutProperty(
              id, 'text-variable-anchor')};
        })""")
    for entry in layout:
        assert entry["allowOverlap"] in (False, None), entry
        assert entry["variableAnchor"], entry


def test_issue10_06_no_red_validation_on_editor_open(editor, page):  # noqa: F811
    open_editor(editor, "loop")
    shot(editor, "06-editor-open")
    assert not page.locator("#editor-name-warn").is_visible()
    assert page.locator("#btn-ed-save-as").is_disabled()
    assert page.locator("#btn-ed-save").is_enabled()
    # Editing the name back to the original stem surfaces the hint.
    original_name = page.input_value("#editor-new-name")
    page.fill("#editor-new-name", original_name + "x")
    page.fill("#editor-new-name", original_name)
    page.wait_for_timeout(200)
    assert page.locator("#editor-name-warn").is_visible()
    close_editor(editor)
