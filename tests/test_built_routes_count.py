"""Built Routes count must match Route Builder.

A Route Builder plan that has not been saved as a combined GPX has no
source=planned_trip library trail, so counting only those trails made
My Trails read "Built Routes (0)" while Route Builder showed the plan.
The memberships payload now carries slim plan summaries and the
frontend lists unsaved plans in Built Routes.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.database as database
from app.config import AppSettings
from app.main import app

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def env(tmp_path, monkeypatch):
    trails_dir = tmp_path / "trails"
    trails_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    database.init_db()
    settings = AppSettings(trails_dir=str(trails_dir))
    for mod in ("app.config", "app.trips", "app.main"):
        monkeypatch.setattr(f"{mod}.load_settings", lambda: settings)
    return settings


def test_memberships_payload_lists_unsaved_route_builder_plan(env):
    from app.trips import create_trip

    trip = create_trip("Fat Mans from south side")
    # No combined GPX saved: no planned_trip trail exists.
    assert not [t for t in database.list_trails()
                if t["source"] == "planned_trip"]
    with TestClient(app, base_url="http://127.0.0.1") as client:
        res = client.get("/api/trips/memberships", headers=AUTH)
    assert res.status_code == 200
    trips = res.json()["trips"]
    assert [t["id"] for t in trips] == [trip["id"]]
    assert trips[0]["name"] == "Fat Mans from south side"
    assert trips[0]["trail_count"] == 0


def test_built_routes_frontend_lists_unsaved_plans():
    js = (ROOT / "app/static/app.js").read_text()
    assert "tripsState.builtRoutes = data.trips || []" in js
    assert "_builtRoutePlan" in js
    assert "_renderBuiltRoutePlanItemHtml" in js
    assert "Not saved as GPX yet" in js
    # The unsaved label slow-glows so it is not missed in the stats line.
    assert 'class="unsaved-plan-label"' in js
    css = (ROOT / "app/static/styles.css").read_text()
    assert ".unsaved-plan-label" in css
    assert "unsaved-plan-glow" in css
    assert "prefers-reduced-motion" in css.split(".unsaved-plan-label")[1][:600]
    assert "data-built-route-id" in js
    # Saved plans are not double-counted: unsaved list skips trip ids
    # that already have a planned_trip library trail.
    assert "_savedTripIds.has(Number(trip.id))" in js
