"""My Trips: ordered collections of My Trails library trails.

A trip is a playlist, not a copy: membership rows reference library
trails, removing a trail from a trip never deletes the trail, and
deleting a library trail cascades its memberships away. Dates/days/
notes live on the membership so the same trail can sit on different
days in different trips.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from app.config import load_settings
from app.database import _parse_activities, get_db
from app.gpx_utils import detect_trail_activity, estimate_activity_detail

MAX_TRIP_NAME = 120
MAX_TRIP_NOTES = 2000
MAX_MEMBER_NOTE = 500
MAX_DAY_LABEL = 40
MAX_TRIP_TRAILS = 500


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_date(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ValueError(f"{field} must be a date like 2027-04-12")


def _validate_trip_fields(name: Any, start: Any, end: Any, notes: Any) -> tuple[str, str, str, str]:
    clean_name = str(name or "").strip()[:MAX_TRIP_NAME]
    if not clean_name:
        raise ValueError("Trip name is required")
    start_date = _clean_date(start, "Start date")
    end_date = _clean_date(end, "End date")
    if start_date and end_date and end_date < start_date:
        raise ValueError("End date is before the start date")
    return clean_name, start_date, end_date, str(notes or "").strip()[:MAX_TRIP_NOTES]


_TRIP_TOTALS = """
    COUNT(tt.trail_id) AS trail_count,
    COALESCE(SUM(t.distance_km), 0) AS total_distance_km,
    COALESCE(SUM(t.elevation_gain_m), 0) AS total_elevation_gain_m
"""


def _trip_row(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["archived"] = bool(item.get("archived"))
    item["trail_count"] = int(item.get("trail_count") or 0)
    item["total_distance_km"] = round(float(item.get("total_distance_km") or 0), 3)
    item["total_elevation_gain_m"] = round(float(item.get("total_elevation_gain_m") or 0), 1)
    return item


def list_trips(include_archived: bool = False) -> list[dict[str, Any]]:
    """Upcoming dated trips first, then undated, then past; archived last."""
    where = "" if include_archived else "WHERE tr.archived = 0"
    today = date.today().isoformat()
    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT tr.*, {_TRIP_TOTALS}
            FROM trips tr
            LEFT JOIN trip_trails tt ON tt.trip_id = tr.id
            LEFT JOIN trails t ON t.id = tt.trail_id
            {where}
            GROUP BY tr.id
            ORDER BY tr.archived ASC,
                     CASE
                       WHEN tr.start_date <> '' AND COALESCE(NULLIF(tr.end_date, ''), tr.start_date) >= ? THEN 0
                       WHEN tr.start_date = '' THEN 1
                       ELSE 2
                     END ASC,
                     CASE WHEN tr.start_date <> '' THEN tr.start_date ELSE '' END ASC,
                     CASE WHEN tr.start_date = '' THEN tr.updated_at ELSE '' END DESC,
                     tr.name ASC
            """,
            (today,),
        ).fetchall()
    trips = [_trip_row(r) for r in rows]
    if trips:
        settings = load_settings()
        ids = [t["id"] for t in trips]
        marks = ",".join("?" * len(ids))
        with get_db() as conn:
            mem = conn.execute(
                f"""SELECT tt.trip_id, t.name, t.source, t.activities,
                           t.distance_km, t.elevation_gain_m
                    FROM trip_trails tt JOIN trails t ON t.id = tt.trail_id
                    WHERE tt.trip_id IN ({marks})""", ids).fetchall()
        totals: dict[int, int] = {}
        for m in mem:
            act = detect_trail_activity(
                trail_name=str(m["name"] or ""), source=str(m["source"] or ""),
                activities=", ".join(_parse_activities(m["activities"])))
            totals[m["trip_id"]] = totals.get(m["trip_id"], 0) + estimate_activity_detail(
                float(m["distance_km"] or 0), float(m["elevation_gain_m"] or 0),
                activity=act, settings=settings)["minutes"]
        for t in trips:
            t["total_est_minutes"] = totals.get(t["id"], 0)
    return trips


def get_trip(trip_id: int, include_geojson: bool = False) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute(
            f"""
            SELECT tr.*, {_TRIP_TOTALS}
            FROM trips tr
            LEFT JOIN trip_trails tt ON tt.trip_id = tr.id
            LEFT JOIN trails t ON t.id = tt.trail_id
            WHERE tr.id = ?
            GROUP BY tr.id
            """,
            (trip_id,),
        ).fetchone()
        if not row:
            return None
        trip = _trip_row(row)
        geo_col = ", t.geojson" if include_geojson else ""
        members = conn.execute(
            f"""
            SELECT tt.position, tt.day_date, tt.day_label, tt.note AS trip_note,
                   t.id, t.name, t.filename, t.file_path, t.country, t.state,
                   t.source, t.distance_km, t.elevation_gain_m,
                   t.elevation_loss_m, t.route_type, t.difficulty,
                   t.activities, t.min_lat, t.max_lat, t.min_lon, t.max_lon,
                   t.start_lat, t.start_lon, t.end_lat, t.end_lon{geo_col}
            FROM trip_trails tt
            JOIN trails t ON t.id = tt.trail_id
            WHERE tt.trip_id = ?
            ORDER BY tt.position ASC, tt.trail_id ASC
            """,
            (trip_id,),
        ).fetchall()
    trails = []
    settings = load_settings()
    total_est_min = 0
    for m in members:
        item = dict(m)
        item["activities"] = _parse_activities(item.get("activities"))
        act = detect_trail_activity(
            trail_name=str(item.get("name") or ""),
            source=str(item.get("source") or ""),
            activities=", ".join(item["activities"]),
        )
        est = estimate_activity_detail(
            float(item.get("distance_km") or 0),
            float(item.get("elevation_gain_m") or 0),
            activity=act, settings=settings)
        item["est_minutes"] = est["minutes"]
        item["est_activity"] = act
        item["est_flat_mph"] = est["flat_mph"]
        item["est_climb_ft_per_hr"] = est["climb_ft_per_hr"]
        item["est_basis"] = est["basis"]
        total_est_min += est["minutes"]
        if include_geojson:
            try:
                item["geojson"] = json.loads(item["geojson"])
            except (TypeError, ValueError):
                item["geojson"] = None
        trails.append(item)
    trip["trails"] = trails
    trip["total_est_minutes"] = total_est_min
    return trip


def create_trip(name: Any, start_date: Any = "", end_date: Any = "", notes: Any = "") -> dict[str, Any]:
    clean = _validate_trip_fields(name, start_date, end_date, notes)
    now = _now()
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO trips (name, start_date, end_date, notes, archived, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 0, ?, ?)",
            (*clean, now, now),
        )
        trip_id = int(cur.lastrowid)
    return get_trip(trip_id)  # type: ignore[return-value]


def update_trip(trip_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        if not row:
            return None
        merged = dict(row)
        for key in ("name", "start_date", "end_date", "notes"):
            if key in fields and fields[key] is not None:
                merged[key] = fields[key]
        clean = _validate_trip_fields(
            merged["name"], merged["start_date"], merged["end_date"], merged["notes"]
        )
        archived = merged["archived"]
        if "archived" in fields and fields["archived"] is not None:
            archived = 1 if fields["archived"] else 0
        conn.execute(
            "UPDATE trips SET name = ?, start_date = ?, end_date = ?, notes = ?,"
            " archived = ?, updated_at = ? WHERE id = ?",
            (*clean, archived, _now(), trip_id),
        )
        # Clear any member day_date that now falls outside the updated trip range
        # so HTML5 min/max date inputs and Day N math stay valid.
        new_start, new_end = clean[1], clean[2]
        cleared_dates = 0
        if new_start or new_end:
            clauses: list[str] = []
            params: list[Any] = []
            if new_start:
                clauses.append("day_date < ?")
                params.append(new_start)
            if new_end:
                clauses.append("day_date > ?")
                params.append(new_end)
            cur = conn.execute(
                f"UPDATE trip_trails SET day_date = '' "
                f"WHERE trip_id = ? AND day_date <> '' AND ({' OR '.join(clauses)})",
                [trip_id, *params],
            )
            cleared_dates = cur.rowcount or 0
    trip = get_trip(trip_id)
    if trip is not None and cleared_dates:
        trip["cleared_dates"] = cleared_dates
    return trip


def delete_trip(trip_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM trips WHERE id = ?", (trip_id,))
        return cur.rowcount > 0


def duplicate_trip(trip_id: int) -> dict[str, Any] | None:
    source = get_trip(trip_id)
    if not source:
        return None
    copy = create_trip(
        f"{source['name']} copy"[:MAX_TRIP_NAME],
        source["start_date"], source["end_date"], source["notes"],
    )
    with get_db() as conn:
        conn.execute(
            "INSERT INTO trip_trails (trip_id, trail_id, position, day_date, day_label, note)"
            " SELECT ?, trail_id, position, day_date, day_label, note"
            " FROM trip_trails WHERE trip_id = ?",
            (copy["id"], trip_id),
        )
    return get_trip(copy["id"])


def add_trails_to_trip(trip_id: int, trail_ids: list[int]) -> dict[str, Any] | None:
    """Add library trails (existing members skipped). Returns trip + added count."""
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        existing = {
            r["trail_id"]
            for r in conn.execute(
                "SELECT trail_id FROM trip_trails WHERE trip_id = ?", (trip_id,)
            ).fetchall()
        }
        if len(existing) >= MAX_TRIP_TRAILS:
            raise ValueError(f"A trip holds at most {MAX_TRIP_TRAILS} trails")
        next_pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM trip_trails WHERE trip_id = ?",
            (trip_id,),
        ).fetchone()["p"]
        added = 0
        seen: set[int] = set()
        for tid in trail_ids:
            tid = int(tid)
            if tid in seen or tid in existing:
                continue
            seen.add(tid)
            if len(existing) + added >= MAX_TRIP_TRAILS:
                raise ValueError(f"A trip holds at most {MAX_TRIP_TRAILS} trails")
            if not conn.execute("SELECT 1 FROM trails WHERE id = ?", (tid,)).fetchone():
                continue  # not a library trail; picker only offers library trails
            conn.execute(
                "INSERT INTO trip_trails (trip_id, trail_id, position) VALUES (?, ?, ?)",
                (trip_id, tid, next_pos),
            )
            next_pos += 1
            added += 1
        if added:
            conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    trip = get_trip(trip_id)
    if trip is not None:
        trip["added"] = added
    return trip


def remove_trail_from_trip(trip_id: int, trail_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM trip_trails WHERE trip_id = ? AND trail_id = ?",
            (trip_id, trail_id),
        )
        if cur.rowcount:
            conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
        return cur.rowcount > 0


def update_trip_trail(
    trip_id: int, trail_id: int, fields: dict[str, Any]
) -> dict[str, Any] | None:
    with get_db() as conn:
        trip = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        member = conn.execute(
            "SELECT * FROM trip_trails WHERE trip_id = ? AND trail_id = ?",
            (trip_id, trail_id),
        ).fetchone()
        if not trip or not member:
            return None
        day_date = member["day_date"]
        if "day_date" in fields and fields["day_date"] is not None:
            day_date = _clean_date(fields["day_date"], "Trail date")
            if day_date and trip["start_date"] and day_date < trip["start_date"]:
                raise ValueError("Trail date is before the trip start date")
            if day_date and trip["end_date"] and day_date > trip["end_date"]:
                raise ValueError("Trail date is after the trip end date")
        day_label = member["day_label"]
        if "day_label" in fields and fields["day_label"] is not None:
            day_label = str(fields["day_label"]).strip()[:MAX_DAY_LABEL]
        note = member["note"]
        if "note" in fields and fields["note"] is not None:
            note = str(fields["note"]).strip()[:MAX_MEMBER_NOTE]
        conn.execute(
            "UPDATE trip_trails SET day_date = ?, day_label = ?, note = ?"
            " WHERE trip_id = ? AND trail_id = ?",
            (day_date, day_label, note, trip_id, trail_id),
        )
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    return get_trip(trip_id)


def reorder_trip_trails(trip_id: int, trail_ids: list[int]) -> dict[str, Any] | None:
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return None
        members = [
            r["trail_id"]
            for r in conn.execute(
                "SELECT trail_id FROM trip_trails WHERE trip_id = ? ORDER BY position",
                (trip_id,),
            ).fetchall()
        ]
        wanted = [int(t) for t in trail_ids if int(t) in set(members)]
        # Any members the client omitted keep their relative order at the end.
        ordered = wanted + [t for t in members if t not in set(wanted)]
        for pos, tid in enumerate(ordered):
            conn.execute(
                "UPDATE trip_trails SET position = ? WHERE trip_id = ? AND trail_id = ?",
                (pos, trip_id, tid),
            )
        conn.execute("UPDATE trips SET updated_at = ? WHERE id = ?", (_now(), trip_id))
    return get_trip(trip_id)


def trip_memberships() -> dict[str, list[str]]:
    """{trail_id: [trip names]} for the My Trails 🧳 badge."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT tt.trail_id, tr.name FROM trip_trails tt"
            " JOIN trips tr ON tr.id = tt.trip_id WHERE tr.archived = 0"
            " ORDER BY tr.name ASC"
        ).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(str(r["trail_id"]), []).append(r["name"])
    return out


# ---------------------------------------------------------- date-prefix naming

def member_display_date(trip: dict[str, Any], member: dict[str, Any]) -> str:
    """ISO date for a member: its own day_date, else trip start (single-day)."""
    if member.get("day_date"):
        return str(member["day_date"])
    if trip.get("start_date") and trip.get("start_date") == trip.get("end_date"):
        return str(trip["start_date"])
    return ""


def prefixed_course_name(trip: dict[str, Any], member: dict[str, Any]) -> str:
    """'2027-04-12 Moab Rim Trail' — devices sort courses alphabetically,
    so the trip lands on the watch in chronological order."""
    name = str(member.get("name") or "Trail").strip()
    day = member_display_date(trip, member)
    if day and not name.startswith(day):
        return f"{day} {name}"
    return name


def safe_gpx_filename(course_name: str, fallback_stem: str) -> str:
    stem = "".join(
        c if c.isalnum() or c in " ._-()" else "_" for c in course_name
    ).strip() or fallback_stem
    return f"{stem[:120]}.gpx"


_NAME_RE = re.compile(r"(<name>)(.*?)(</name>)", re.DOTALL)
_TRK_BODY_RE = re.compile(r"<(?:trkseg|rtept|/(?:trk|rte))\b")


def rename_gpx_course(data: bytes, new_name: str) -> bytes:
    """Rename the track/route <name> in a GPX copy (library file untouched).

    Devices show the internal course name, not the filename, so the date
    prefix must go inside the file. Searching only within the <trk>/<rte>
    header (before the first <trkseg>/<rtept> or closing tag) guarantees we
    never overwrite a <trkpt> or trailing <wpt> <name> when the track itself
    has no <name>.
    """
    text = data.decode("utf-8", errors="replace")
    escaped = xml_escape(new_name)
    for tag in ("trk", "rte"):
        start = text.find(f"<{tag}>")
        if start == -1:
            start = text.find(f"<{tag} ")
        if start == -1:
            continue
        open_end = text.find(">", start)
        if open_end == -1:
            continue
        body_start = open_end + 1
        stop_match = _TRK_BODY_RE.search(text, body_start)
        header_end = stop_match.start() if stop_match else len(text)
        match = _NAME_RE.search(text, body_start, header_end)
        if match:
            return (text[: match.start()] + f"<name>{escaped}</name>" + text[match.end():]).encode("utf-8")
        return (text[:body_start] + f"<name>{escaped}</name>" + text[body_start:]).encode("utf-8")
    match = _NAME_RE.search(text)
    if match:
        return (text[: match.start()] + f"<name>{escaped}</name>" + text[match.end():]).encode("utf-8")
    return data
