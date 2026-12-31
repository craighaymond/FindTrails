"""Device groups / trip packs (#24).

A named set of library trails the user can offload from a device and
load back later. Membership is keyed by geometry identity (name is
never identity) plus a name snapshot, so a renamed device copy still
matches, a trail can be in many groups, and deleting the device copy
never deletes the group. If a member trail leaves the library the
membership row survives (trail_id NULL) and is reported missing.

Re-offload rule: a set whose identities exactly equal an existing
group's is recognized — callers must not prompt for a new name; the
existing group's membership/date is updated instead.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.database import get_db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def identity_key_str(trail: dict[str, Any]) -> str:
    from app.devices import trail_identity_key

    key = trail_identity_key(
        trail["start_lat"], trail["start_lon"],
        trail["end_lat"], trail["end_lon"],
        trail.get("distance_km") or 0.0)
    (a, b), dist = key
    return f"{a[0]},{a[1]}|{b[0]},{b[1]}|{dist}"


def ensure_tables(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS device_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            start_date TEXT NOT NULL DEFAULT '',
            end_date TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_offloaded_at TEXT NOT NULL DEFAULT '',
            last_loaded_at TEXT NOT NULL DEFAULT ''
        )""")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS device_group_trails (
            group_id INTEGER NOT NULL REFERENCES device_groups(id)
                ON DELETE CASCADE,
            identity_key TEXT NOT NULL,
            trail_id INTEGER REFERENCES trails(id) ON DELETE SET NULL,
            name_snapshot TEXT NOT NULL DEFAULT '',
            sha256 TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (group_id, identity_key)
        )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dgt_trail "
        "ON device_group_trails(trail_id)")


def _group_dict(conn, row) -> dict[str, Any]:
    members = conn.execute(
        "SELECT m.identity_key, m.trail_id, m.name_snapshot, m.position, "
        "t.name AS trail_name FROM device_group_trails m "
        "LEFT JOIN trails t ON t.id = m.trail_id "
        "WHERE m.group_id = ? ORDER BY m.position, m.name_snapshot",
        (row["id"],)).fetchall()
    trails = [{
        "identity_key": m["identity_key"],
        "trail_id": m["trail_id"],
        "name": m["trail_name"] or m["name_snapshot"],
        "missing": m["trail_id"] is None,
    } for m in members]
    return {
        "id": row["id"], "name": row["name"], "notes": row["notes"],
        "start_date": row["start_date"], "end_date": row["end_date"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "last_offloaded_at": row["last_offloaded_at"],
        "last_loaded_at": row["last_loaded_at"],
        "trail_ids": [t["trail_id"] for t in trails
                      if t["trail_id"] is not None],
        "trails": trails,
        "trail_count": len(trails),
        "missing_count": sum(1 for t in trails if t["missing"]),
    }


def list_groups() -> list[dict[str, Any]]:
    with get_db() as conn:
        ensure_tables(conn)
        rows = conn.execute(
            "SELECT * FROM device_groups ORDER BY updated_at DESC"
        ).fetchall()
        return [_group_dict(conn, r) for r in rows]


def get_group(group_id: int) -> dict[str, Any] | None:
    with get_db() as conn:
        ensure_tables(conn)
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?",
            (group_id,)).fetchone()
        return _group_dict(conn, row) if row else None


def _add_members(conn, group_id: int, trail_ids: list[int],
                 replace: bool = False) -> int:
    if replace:
        conn.execute(
            "DELETE FROM device_group_trails WHERE group_id = ?",
            (group_id,))
    added = 0
    pos = conn.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS p "
        "FROM device_group_trails WHERE group_id = ?",
        (group_id,)).fetchone()["p"]
    for tid in trail_ids:
        trail = conn.execute(
            "SELECT * FROM trails WHERE id = ?", (tid,)).fetchone()
        if trail is None:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO device_group_trails "
            "(group_id, identity_key, trail_id, name_snapshot, sha256, "
            "position) VALUES (?, ?, ?, ?, ?, ?)",
            (group_id, identity_key_str(dict(trail)), tid,
             trail["name"], trail["sha256"] or "", pos))
        if cur.rowcount:
            added += 1
            pos += 1
        else:  # same identity already a member: refresh the link
            conn.execute(
                "UPDATE device_group_trails SET trail_id = ?, "
                "name_snapshot = ? WHERE group_id = ? AND identity_key = ?",
                (tid, trail["name"], group_id,
                 identity_key_str(dict(trail))))
    conn.execute(
        "UPDATE device_groups SET updated_at = ? WHERE id = ?",
        (_now(), group_id))
    return added


def create_group(name: str, trail_ids: list[int] | None = None,
                 notes: str = "", start_date: str = "",
                 end_date: str = "") -> dict[str, Any]:
    name = (name or "").strip()
    if not name:
        raise ValueError("Group name is required")
    with get_db() as conn:
        ensure_tables(conn)
        cur = conn.execute(
            "INSERT INTO device_groups (name, notes, start_date, "
            "end_date, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (name, notes, start_date, end_date, _now(), _now()))
        gid = int(cur.lastrowid)
        if trail_ids:
            _add_members(conn, gid, trail_ids)
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?", (gid,)).fetchone()
        return _group_dict(conn, row)


def update_group(group_id: int, fields: dict[str, Any]) -> dict | None:
    allowed = {"name", "notes", "start_date", "end_date"}
    sets = {k: str(v).strip() for k, v in fields.items() if k in allowed}
    if "name" in sets and not sets["name"]:
        raise ValueError("Group name is required")
    with get_db() as conn:
        ensure_tables(conn)
        if sets:
            sql = ", ".join(f"{k} = ?" for k in sets)
            conn.execute(
                f"UPDATE device_groups SET {sql}, updated_at = ? "
                "WHERE id = ?", (*sets.values(), _now(), group_id))
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?",
            (group_id,)).fetchone()
        return _group_dict(conn, row) if row else None


def delete_group(group_id: int) -> bool:
    """Delete the group only — never library trails or device copies."""
    with get_db() as conn:
        ensure_tables(conn)
        cur = conn.execute(
            "DELETE FROM device_groups WHERE id = ?", (group_id,))
        return cur.rowcount > 0


def add_trails(group_id: int, trail_ids: list[int]) -> dict | None:
    with get_db() as conn:
        ensure_tables(conn)
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?",
            (group_id,)).fetchone()
        if not row:
            return None
        _add_members(conn, group_id, trail_ids)
        return _group_dict(conn, row)


def remove_trail(group_id: int, trail_id: int) -> dict | None:
    with get_db() as conn:
        ensure_tables(conn)
        conn.execute(
            "DELETE FROM device_group_trails "
            "WHERE group_id = ? AND trail_id = ?", (group_id, trail_id))
        conn.execute(
            "UPDATE device_groups SET updated_at = ? WHERE id = ?",
            (_now(), group_id))
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?",
            (group_id,)).fetchone()
        return _group_dict(conn, row) if row else None


def set_members(group_id: int, trail_ids: list[int]) -> dict | None:
    """Edit a group: replace membership with exactly these trails.

    Missing-member rows (trail deleted from library) are dropped only
    because the user explicitly saved a new member list.
    """
    with get_db() as conn:
        ensure_tables(conn)
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?",
            (group_id,)).fetchone()
        if not row:
            return None
        _add_members(conn, group_id, trail_ids, replace=True)
        return _group_dict(conn, row)


def merge_groups(target_id: int, source_ids: list[int],
                 name: str = "", delete_sources: bool = True,
                 ) -> dict | None:
    """Merge source groups into target, deduped by identity.

    Missing members survive the merge (identity rows copied as-is).
    Source groups are deleted by default; library/device copies are
    never touched.
    """
    sources = [s for s in dict.fromkeys(source_ids) if s != target_id]
    if not sources:
        raise ValueError("Pick at least one other group to merge")
    with get_db() as conn:
        ensure_tables(conn)
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?",
            (target_id,)).fetchone()
        if not row:
            return None
        for sid in sources:
            if conn.execute("SELECT 1 FROM device_groups WHERE id = ?",
                            (sid,)).fetchone() is None:
                raise ValueError(f"Device group {sid} not found")
        pos = conn.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p "
            "FROM device_group_trails WHERE group_id = ?",
            (target_id,)).fetchone()["p"]
        for sid in sources:
            for m in conn.execute(
                    "SELECT * FROM device_group_trails WHERE group_id = ? "
                    "ORDER BY position", (sid,)).fetchall():
                cur = conn.execute(
                    "INSERT OR IGNORE INTO device_group_trails "
                    "(group_id, identity_key, trail_id, name_snapshot, "
                    "sha256, position) VALUES (?, ?, ?, ?, ?, ?)",
                    (target_id, m["identity_key"], m["trail_id"],
                     m["name_snapshot"], m["sha256"], pos))
                if cur.rowcount:
                    pos += 1
            if delete_sources:
                conn.execute(
                    "DELETE FROM device_groups WHERE id = ?", (sid,))
        if (name or "").strip():
            conn.execute(
                "UPDATE device_groups SET name = ? WHERE id = ?",
                (name.strip(), target_id))
        conn.execute(
            "UPDATE device_groups SET updated_at = ? WHERE id = ?",
            (_now(), target_id))
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?",
            (target_id,)).fetchone()
        return _group_dict(conn, row)


def memberships() -> dict[str, list[dict[str, Any]]]:
    """trail_id -> [{id, name}] for My Trails chips/filter."""
    out: dict[str, list[dict[str, Any]]] = {}
    for group in list_groups():
        for tid in group["trail_ids"]:
            out.setdefault(str(tid), []).append(
                {"id": group["id"], "name": group["name"]})
    return out


def _identities_for(conn, trail_ids: list[int]) -> set[str]:
    keys = set()
    for tid in trail_ids:
        trail = conn.execute(
            "SELECT * FROM trails WHERE id = ?", (tid,)).fetchone()
        if trail is not None:
            keys.add(identity_key_str(dict(trail)))
    return keys


def match_groups(trail_ids: list[int]) -> dict[str, Any]:
    """Exact-group recognition for the re-offload no-prompt rule."""
    with get_db() as conn:
        ensure_tables(conn)
        keys = _identities_for(conn, trail_ids)
        exact, partial = None, []
        for row in conn.execute("SELECT * FROM device_groups").fetchall():
            member_keys = {r["identity_key"] for r in conn.execute(
                "SELECT identity_key FROM device_group_trails "
                "WHERE group_id = ?", (row["id"],)).fetchall()}
            if keys and member_keys == keys:
                exact = _group_dict(conn, row)
            elif keys & member_keys:
                partial.append({
                    "id": row["id"], "name": row["name"],
                    "overlap": len(keys & member_keys),
                    "group_count": len(member_keys),
                    "selected_count": len(keys),
                })
        partial.sort(key=lambda p: -p["overlap"])
        return {"exact": exact, "partial": partial,
                "prompt_needed": exact is None}


def record_offload(trail_ids: list[int], *, group_id: int | None = None,
                   name: str = "", no_group: bool = False) -> dict | None:
    """After a verified offload: update exact/existing group silently,
    create a named group, or record nothing (no_group)."""
    if no_group or not trail_ids:
        return None
    match = match_groups(trail_ids)
    if group_id is None and match["exact"] is not None:
        group_id = match["exact"]["id"]  # recognized: no new name
    if group_id is None:
        if not (name or "").strip():
            return None
        group = create_group(name, trail_ids)
        group_id = group["id"]
    with get_db() as conn:
        ensure_tables(conn)
        _add_members(conn, group_id, trail_ids, replace=True)
        conn.execute(
            "UPDATE device_groups SET last_offloaded_at = ?, "
            "updated_at = ? WHERE id = ?", (_now(), _now(), group_id))
        row = conn.execute(
            "SELECT * FROM device_groups WHERE id = ?",
            (group_id,)).fetchone()
        return _group_dict(conn, row) if row else None


def annotate_on_device(groups: list[dict[str, Any]],
                       on_device_trail_ids) -> list[dict[str, Any]]:
    """Badge data vs the fetched device trails: a group is "on
    device" only when 100% of its members identity-match a fetched
    device course; otherwise report the partial n/m count. Missing
    members count toward m (they cannot be on the device)."""
    on_device = set(on_device_trail_ids or [])
    for g in groups:
        total = g.get("trail_count") or 0
        count = sum(1 for tr in g.get("trails", [])
                    if tr.get("trail_id") in on_device)
        g["on_device_count"] = count
        g["on_device_total"] = total
        g["on_device"] = bool(total) and count == total
    return groups


def load_preview(group_id: int, *, device_count: int | None = None,
                 device_limit: int | None = None,
                 on_device_trail_ids: list[int] | None = None,
                 ) -> dict[str, Any] | None:
    group = get_group(group_id)
    if group is None:
        return None
    on_device = set(on_device_trail_ids or [])
    to_send = [t for t in group["trails"]
               if not t["missing"] and t["trail_id"] not in on_device]
    already = [t for t in group["trails"]
               if t["trail_id"] in on_device]
    would = (device_count + len(to_send)
             if device_count is not None else None)
    return {
        "group": group,
        "to_send_ids": [t["trail_id"] for t in to_send],
        "already_on_device": [t["name"] for t in already],
        "missing": [t["name"] for t in group["trails"] if t["missing"]],
        "device_count": device_count,
        "device_limit": device_limit,
        "would_be": would,
        "would_exceed": bool(
            would is not None and device_limit
            and would > device_limit),
        "capacity_text": (
            f"{device_count}/{device_limit} now, {would}/{device_limit} "
            "after loading" if would is not None and device_limit
            else "Device capacity unknown"),
    }


def mark_loaded(group_id: int) -> None:
    with get_db() as conn:
        ensure_tables(conn)
        conn.execute(
            "UPDATE device_groups SET last_loaded_at = ?, "
            "updated_at = ? WHERE id = ?", (_now(), _now(), group_id))


def group_from_trip(trip_id: int) -> dict[str, Any] | None:
    with get_db() as conn:
        ensure_tables(conn)
        trip = conn.execute(
            "SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        if trip is None:
            return None
        trail_ids = [r["trail_id"] for r in conn.execute(
            "SELECT trail_id FROM trip_trails WHERE trip_id = ? "
            "ORDER BY position", (trip_id,)).fetchall()]
        name, notes = trip["name"], trip["notes"]
        start, end = trip["start_date"], trip["end_date"]
    return create_group(name, trail_ids, notes=notes,
                        start_date=start, end_date=end)


def trip_from_group(group_id: int) -> dict[str, Any] | None:
    group = get_group(group_id)
    if group is None:
        return None
    from app.trips import add_trails_to_trip, create_trip

    trip = create_trip(group["name"], group["start_date"],
                       group["end_date"], group["notes"])
    if group["trail_ids"]:
        trip = add_trails_to_trip(trip["id"], group["trail_ids"]) or trip
    return trip
