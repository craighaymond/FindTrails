"""Difficulty filters (Explore + Trail Search) and globe search buttons.

Pure JS helpers exercised via Node extraction; surfaces via source checks.
All offline.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")


def _extract(name: str) -> str:
    start = JS.index(f"function {name}(")
    depth = 0
    for i in range(JS.index("{", start), len(JS)):
        if JS[i] == "{":
            depth += 1
        elif JS[i] == "}":
            depth -= 1
            if depth == 0:
                return JS[start : i + 1]
    raise AssertionError(name)


def _node(body: str) -> dict:
    snippet = "\n".join(
        _extract(n)
        for n in (
            "escapeHtml",
            "_globeTypeWord",
            "googleSearchUrlFor",
            "globeButtonHtml",
            "difficultyTier",
            "_matchesDifficulty",
            "_difficultyCounts",
            "difficultyBadgeHtml",
            "_serializeChipState",
            "_restoreChipState",
        )
    )
    probe = "const DIFFICULTY_TIERS = ['green','blue','black','double','unknown'];\n" + snippet + body
    proc = subprocess.run(["node", "-e", probe], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_difficulty_tier_table():
    out = _node(
        """
const labels = [
  "Green (Easy)", "Blue (Intermediate)", "Black Diamond", "Double Black",
  "Green (MTB S0)", "Blue (MTB S1)", "Blue-Black (MTB S2)",
  "Black (MTB S3)", "Double Black (MTB S4+)",
  "Easy (Hiking)", "Moderate (Mountain)", "Hard (Demanding)",
  "Hard (Alpine)", "Very Hard (Alpine)", "Expert (Alpine)",
  "Easy", "Moderate", "Hard", "Advanced", "Intermediate", "Beginner",
  "Class 1 (Primitive / Minimally Developed)",
  "Class 3 (Developed)", "Class 5 (Fully Developed)", "TC2 (Moderate)",
  "", null, "Something Else",
];
console.log(JSON.stringify({ tiers: labels.map(difficultyTier) }));
"""
    )
    assert out["tiers"] == [
        "green", "blue", "black", "double",
        "green", "blue", "blue", "black", "double",
        "green", "blue", "black", "black", "double", "double",
        "green", "blue", "black", "black", "blue", "green",
        "unknown", "unknown", "unknown", "unknown",
        "unknown", "unknown", "unknown",
    ]


def test_difficulty_semantics_matrix():
    out = _node(
        """
const mk = (tiers) => ({ diffTiers: new Set(tiers) });
const cases = {
  none_selected: ["Green (Easy)", "Double Black", ""].map(d => _matchesDifficulty(mk([]), d)),
  blue_and_unknown: ["Blue (Intermediate)", "Green (Easy)", ""].map(d => _matchesDifficulty(mk(["blue", "unknown"]), d)),
  blue_only: ["Blue (Intermediate)", "Green (Easy)", ""].map(d => _matchesDifficulty(mk(["blue"]), d)),
  unknown_only: ["Green (Easy)", "Double Black", ""].map(d => _matchesDifficulty(mk(["unknown"]), d)),
  federal_is_unknown: [
    _matchesDifficulty(mk(["green", "unknown"]), "Class 5 (Fully Developed)"),
    _matchesDifficulty(mk(["green"]), "Class 5 (Fully Developed)"),
  ],
};
console.log(JSON.stringify(cases));
"""
    )
    assert out["none_selected"] == [True, True, True]
    assert out["blue_and_unknown"] == [True, False, True]
    assert out["blue_only"] == [True, False, False]
    assert out["unknown_only"] == [False, False, True]
    assert out["federal_is_unknown"] == [True, False]


def test_difficulty_counts_and_badge():
    out = _node(
        """
console.log(JSON.stringify({
  counts: _difficultyCounts(["Green (Easy)", "Blue (MTB S1)", "Blue-Black (MTB S2)",
    "Black Diamond", "", "Class 2 (Moderately Developed)"]),
  federalBadge: difficultyBadgeHtml("Class 1 (Primitive / Minimally Developed)"),
  blueBadge: difficultyBadgeHtml("Blue (Intermediate)"),
  emptyBadge: difficultyBadgeHtml(""),
}));
"""
    )
    assert out["counts"] == {"green": 1, "blue": 2, "black": 1, "double": 0, "unknown": 2}
    assert "◆" not in out["federalBadge"] and "●" not in out["federalBadge"]
    assert "■" in out["blueBadge"]
    assert out["emptyBadge"] == ""


def test_chip_state_persistence_and_legacy_modes():
    out = _node(
        """
const fs = { include: new Set(["ski"]), exclude: new Set(), mode: "all",
             diffTiers: new Set(["blue", "unknown"]) };
const saved = _serializeChipState(fs);
const fs2 = { include: new Set(), exclude: new Set(), mode: "all",
              diffTiers: new Set() };
_restoreChipState(fs2, saved);
const legacy = { include: new Set(), exclude: new Set(), mode: "all",
                 diffTiers: new Set() };
_restoreChipState(legacy, { include: [], exclude: [], mode: "hard" });
const junk = { include: new Set(), exclude: new Set(), mode: "all",
               diffTiers: new Set() };
_restoreChipState(junk, { diffTiers: ["blue", "unknown", "bogus"] });
console.log(JSON.stringify({
  saved, restored: [...fs2.diffTiers],
  legacyTiers: [...legacy.diffTiers].sort(), legacyMode: legacy.mode,
  junkTiers: [...junk.diffTiers],
}));
"""
    )
    assert out["saved"]["diffTiers"] == ["blue", "unknown"]
    assert out["restored"] == ["blue", "unknown"]
    assert out["legacyTiers"] == ["black", "double"]
    assert out["legacyMode"] == "all"
    assert out["junkTiers"] == ["blue", "unknown"]


def test_globe_query_and_escaping():
    out = _node(
        """
console.log(JSON.stringify({
  withState: googleSearchUrlFor("Sunset Trail", "Arizona"),
  noState: googleSearchUrlFor("Sunset Trail", ""),
  quoted: googleSearchUrlFor('O"Brien <Trail>', "Utah"),
  btn: globeButtonHtml("O'Brien Trail", "Arizona"),
  ski: googleSearchUrlFor("Blue Spruce", "Arizona", ["Ski / Snow"]),
  skiInName: googleSearchUrlFor("Blue Spruce Ski Run", "Arizona", ["Ski / Snow"]),
  mtb: googleSearchUrlFor("Slickrock", "Utah", ["Bike"]),
  multi: googleSearchUrlFor("Shared Path", "Utah", ["Hiking", "Bike", "Horse"]),
  hikingOnly: googleSearchUrlFor("Sunset Trail", "Arizona", ["Hiking"]),
  dogsOnly: googleSearchUrlFor("Sunset Trail", "Arizona", ["Hiking", "Dogs OK"]),
  ohv: googleSearchUrlFor("Hell's Revenge", "Utah", '["4WD / OHV"]'),
  none: googleSearchUrlFor("Sunset Trail", "Arizona", undefined),
}));
"""
    )
    assert out["withState"] == (
        "https://www.google.com/search?q=%22Sunset%20Trail%22%20Arizona%20trail"
    )
    assert out["noState"] == "https://www.google.com/search?q=%22Sunset%20Trail%22%20trail"
    assert "%3CTrail%3E" in out["quoted"] and '"' not in out["quoted"].split("q=")[1]
    btn = out["btn"]
    assert 'target="_blank"' in btn and 'rel="noopener"' in btn
    assert 'title="Search Google for this trail"' in btn
    assert 'data-action="stop"' in btn and "🌐" in btn
    assert "O&#39;Brien" in btn  # apostrophe escaped in aria-label
    # Trail type added only when unambiguous (single non-hiking activity).
    q = lambda url: url.split("q=")[1]
    assert q(out["ski"]) == "%22Blue%20Spruce%22%20Arizona%20ski%20trail"
    assert q(out["skiInName"]) == "%22Blue%20Spruce%20Ski%20Run%22%20Arizona%20trail"
    assert q(out["mtb"]) == "%22Slickrock%22%20Utah%20mountain%20bike%20trail"
    assert q(out["ohv"]) == "%22Hell's%20Revenge%22%20Utah%20ohv%20trail"
    for key in ("multi", "hikingOnly", "dogsOnly", "none"):
        assert q(out[key]).endswith("%20trail"), key
        assert "ski" not in q(out[key]) and "bike" not in q(out[key]), key


def test_difficulty_chip_rows_both_views():
    for prefix in ("explore", "discover", "library", "devnav"):
        assert f'id="{prefix}-diff-chips"' in HTML
    for tier in ("green", "blue", "black", "double", "unknown"):
        assert HTML.count(f'data-diff-tier="{tier}"') == 4
        assert HTML.count(f'data-diff-count="{tier}"') == 4
    # All difficulty tiers (including unknown) start off by default in all four rows.
    assert HTML.count('class="filter-chip" aria-pressed="false" data-diff-tier="unknown"') == 4
    # Legacy single-mode easy/hard chips replaced by the tier row.
    assert 'data-chip="easy"' not in HTML and 'data-chip="hard"' not in HTML
    assert '_wireDifficultyChipBar("#explore-diff-chips"' in JS
    assert '_wireDifficultyChipBar("#discover-diff-chips"' in JS
    assert "_matchesDifficulty(exploreFilterState, p.difficulty)" in JS
    assert "_matchesDifficulty(discoverFilterState, item.difficulty)" in JS
    assert '_wireDifficultyChipBar("#library-diff-chips", libFilterState' in JS
    assert "_matchesDifficulty(libFilterState, t.difficulty)" in JS
    assert '_wireDifficultyChipBar("#devnav-diff-chips", devnavFilterState' in JS
    assert "_matchesDifficulty(devnavFilterState, t.difficulty)" in JS
    # Selected difficulty chips share the exact trail-type active treatment:
    # same .filter-chip.active class, no separate selected style.
    assert ".filter-chip.active {" in CSS
    assert not re.search(r"diff[^\n]*\.active\s*\{", CSS)
    assert 'b.classList.toggle("active", on)' in JS


def test_globe_surfaces_present():
    # 1 library row, 2 library popup, 3 explore row, 4 explore popup,
    # 5 discover row, 8 ideas candidate: globeButtonHtml call sites.
    for call in (
        "globeButtonHtml(t.name, t.state, t.activities)",          # library row
        "globeButtonHtml(props.name, props.state, props.activities)",  # library popup
        "globeButtonHtml(p.name, p.state, p.activities)",          # explore row + popup
        "globeButtonHtml(item.name, item.state || item.region, item.activities)",  # discover row
        'globeButtonHtml(c, "")',                    # ideas candidate
    ):
        assert call in JS, call
    assert JS.count("globeButtonHtml(p.name, p.state, p.activities)") == 2
    # 6 preview modal, 7 elevation drawers: static placeholders + setters.
    for el in ("preview-globe", "elev-globe", "explore-elev-globe"):
        assert f'id="{el}"' in HTML
        assert f'getElementById("{el}")' in JS
    # Reviews button merged into the globe (plain trail search only).
    assert "Reviews ↗" not in JS
    assert "reviewsUrlFor" not in JS


def test_globe_absent_from_no_list_surfaces():
    # Device/Strava rows, attention, queue, editor/send/delete/snapshot
    # modals, web-links panel: no globe markup in those renderers/sections.
    def section(start: str, end: str) -> str:
        return JS[JS.index(start) : JS.index(end, JS.index(start))]

    assert "globe" not in section("function renderDeviceTrailsList", "function renderStravaKindFilters")
    assert "globe" not in section("function renderStravaList", "function renderAttentionModal")
    assert "globe" not in section("function renderAttentionModal", "function renderQueueStatus") \
        if "function renderQueueStatus" in JS[JS.index("function renderAttentionModal"):] else True
    assert "globe" not in section("function renderWebLinksPanel", "window.importDirectWebUrl")
    for modal in ("send-modal", "editor-modal", "delete-trail-modal", "snapshot-modal"):
        start = HTML.index(f'id="{modal}"')
        nxt = HTML.find('class="modal-backdrop', start + 10)
        chunk = HTML[start : nxt if nxt != -1 else start + 4000]
        assert "globe" not in chunk, modal
    assert "onclick=" not in JS and "onclick=" not in HTML


def test_progressive_import_refresh():
    # Bulk imports show trails in My Trails as they land: list-only
    # refresh coalesced to <=1 per 800 ms, wired into every bulk loop,
    # with the final full refresh (geometry) unchanged.
    assert "function refreshLibraryProgressive()" in JS
    assert "800 - (now - _progressiveRefreshLast)" in JS
    assert JS.count("refreshLibrary({ listOnly: true, coalesce: true })") == 2
    assert "if (!listOnly && (geoPromise || _libraryGeoNeedsFetch(fingerprint)))" in JS
    # file import, device full-sync, device import, Strava import
    assert JS.count("refreshLibraryProgressive(); }") == 4


def test_add_to_my_trails_wording():
    # Adding a discovered trail queues it into My Trails; it does not
    # save a GPX file to disk. "Save GPX" copy is only for actually
    # saving the file (Save & Share menu, Craig 2027-01-01), never
    # for the add-to-library action.
    assert 'title="Save GPX"' not in JS
    assert ">Save GPX</button>" not in JS
    assert "Save to My Trails" not in JS and "Save to My Trails" not in HTML
    assert JS.count("+ Add to My Trails</button>") >= 1  # Shared Explore trail inspector
    assert 'title="Add to My Trails" aria-label="Add to My Trails"' in JS
    assert 'data-action="download-explore" data-key="${safeKey}">+</button>' in JS
    assert "Add to My Trails (${n})" in JS and "Add to My Trails (0)" in HTML
    assert "✓ In My Trails" in JS
