# Security

FindTrails is free, open-source (MIT), and built in public. You do not
have to take its safety on trust — the checks below are visible to anyone.

## Checked in public

- **Source code scanning:** GitHub CodeQL default setup scans the Python,
  JavaScript/TypeScript, and GitHub Actions code on pushes and pull
  requests, and on a schedule. Results live in the repository
  [Security tab](https://github.com/craighaymond/FindTrails/security).
- **Dependencies:** Dependabot vulnerability alerts and automated
  security-fix pull requests are enabled, with weekly version-update
  pull requests configured in
  [`.github/dependabot.yml`](.github/dependabot.yml).
- **Secrets:** GitHub secret scanning and push protection are enabled,
  so a credential committed by mistake is flagged (and blocked at push
  time) instead of quietly shipping.
- **Release files:** every release asset publishes a SHA-256 digest on
  the [Releases page](https://github.com/craighaymond/FindTrails/releases),
  and the in-app updater verifies that digest before running anything.
  To check a downloaded file with antivirus engines, open its
  VirusTotal report by hash — for example, v1.1.9:
  - [FindTrails-Setup-1.1.9.exe](https://www.virustotal.com/gui/file/14378ba117c4541379e21c01a75b6b5dc92c9d81a5c447e4fa2278923da40f46)
  - [FindTrails-Windows-Portable.zip](https://www.virustotal.com/gui/file/06a7db32f0a1d0a144847cb236b3a0b8e4c6ce1580c8a04832162b6602761634)
  - [FindTrails-macOS.dmg](https://www.virustotal.com/gui/file/a362f5c3bcf7a79fe0c08135b9686434986427dacedda6f9f45eb455d02fc232)

  For any other release, copy the asset's SHA-256 digest from the
  release page and open `https://www.virustotal.com/gui/file/<digest>`.
  If VirusTotal has never seen that exact file, it will say so and
  offer to scan an uploaded copy. Note that unsigned, PyInstaller-built
  apps commonly draw a small number of heuristic false positives; the
  SHA-256 match against the GitHub release is the authoritative check
  that the file you downloaded is the file that was published.

## Reporting a vulnerability

Please report security issues privately through GitHub:
[Report a vulnerability](https://github.com/craighaymond/FindTrails/security/advisories/new).
Include the FindTrails version, your operating system, and steps to
reproduce. Please do not open a public issue for an unpatched
vulnerability.

## Maintainer checklist (each release)

1. Confirm the CodeQL, Dependabot, and secret-scanning tabs show no
   new unaddressed alerts.
2. After publishing, verify each asset's SHA-256 digest on the release
   page and update the VirusTotal links above to the new version.
3. If a VirusTotal report does not exist yet for an asset, upload that
   asset once so future visitors get an instant report by hash.
