"""Guard the public security-scanning setup (CodeQL/Dependabot/VirusTotal).

The scanners themselves are enabled in GitHub repository settings
(CodeQL default setup, Dependabot alerts + security fixes, secret
scanning + push protection); these tests pin the in-repo half so the
README confidence box, SECURITY.md, and Dependabot config cannot
silently rot or start claiming checks that are not wired up.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_dependabot_config_covers_pip_and_actions():
    cfg = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'package-ecosystem: "pip"' in cfg
    assert 'package-ecosystem: "github-actions"' in cfg
    assert 'interval: "weekly"' in cfg


def test_readme_confidence_box_near_top():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    box = readme.index("Worried about running an unsigned app?")
    # Near the top: before the screenshots and feature list.
    assert box < readme.index("docs/screenshot.png")
    assert box < readme.index("## What You Can Do")
    assert "https://github.com/craighaymond/FindTrails/security" in readme
    assert "(SECURITY.md)" in readme


def test_security_md_virustotal_hash_links_well_formed():
    sec = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    hashes = re.findall(r"virustotal\.com/gui/file/([0-9a-f]{64})", sec)
    # One per release asset (Setup, Portable, DMG).
    assert len(hashes) >= 3
    assert len(set(hashes)) == len(hashes)
    for term in ("CodeQL", "Dependabot", "secret scanning",
                 "push protection", "SHA-256"):
        assert term in sec
