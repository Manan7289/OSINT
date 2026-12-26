"""backend/intel/personal.py - Watchlists with notifications, and saved searches, layouts, bookmarks and notes."""

from __future__ import annotations

import datetime
import json
import uuid
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence

from backend.core.database import DatabaseManager, NotFoundError
from backend.core.spatiotemporal import haversine_distance_km
from backend.intel import leads
from backend.intel.model import to_iso, utcnow
from backend.intel.scoring import CONFIDENCE_LEVELS
from backend.intel.store import IntelStore

KINDS = ("SEARCH", "LAYOUT", "BOOKMARK", "ANNOTATION")


def matches(definition: Dict[str, Any], event: Dict[str, Any]) -> bool:
    """True if an event meets every condition a watchlist sets. An empty condition accepts everything."""
    categories, regions, area = definition.get("categories"), definition.get("regions"), definition.get("area")
    if categories and event["category"] not in categories:
        return False
    places = {event.get("country"), event.get("admin1"), *(event.get("countries") or [])}
    if regions and not places & set(regions):
        return False
    if area and (event["lat"] is None or event["precision"] in ("COUNTRY", "UNKNOWN")
                 or haversine_distance_km(area["lat"], area["lon"], event["lat"], event["lon"]) > area["radius_km"]):
        return False
    if event["severity"] < (definition.get("min_severity") or 0):
        return False
    needed = next((limit for limit, name in CONFIDENCE_LEVELS if name == definition.get("min_confidence")), 0.0)
    if event["confidence"]["score"] < needed:
        return False
    keywords = [k.lower() for k in definition.get("keywords") or [] if k.strip()]
    text = f"{event['title']} {event['summary']} {event['place']}".lower()
    return not keywords or any(k in text for k in keywords)


def evaluate_watchlists(database: DatabaseManager, store: IntelStore, event_ids: Sequence[str], backlog: bool = False) -> List[Dict[str, Any]]:
    """Notifies once per watchlist and underlying event, also when several providers report it.

    `backlog` marks a first reading, or one after a long pause. Then only events of the last two days count.
    """
    if not event_ids:
        return []
    watchlists = [w for w in list_watchlists(database) if w["enabled"]]
    if not watchlists:
        return []
    wanted = set(event_ids)
    # A first reading brings weeks of history. Only what became known lately is news.
    recent = to_iso(utcnow() - datetime.timedelta(hours=48))
    stored = store.events(hours=24 * 7)
    reports: Dict[str, List[str]] = defaultdict(list)
    for e in stored:
        reports[e["correlation_id"]].append(e["event_id"])
    events = [e for e in stored if e["event_id"] in wanted and max(e["known_at"], e.get("updated_at") or "") >= recent
              and (not backlog or e["event_time"] >= recent)]
    alerts = []
    with database.get_connection() as conn:
        for event in events:
            for watchlist in watchlists:
                if not matches(watchlist, event):
                    continue
                known = conn.execute(
                    "SELECT 1 FROM intel_notifications n JOIN intel_events e ON e.event_id = n.event_id WHERE n.watchlist_id = ? "
                    "AND (e.correlation_id = ? OR e.event_id IN (SELECT value FROM json_each(?)));",
                    (watchlist["watchlist_id"], event["correlation_id"], json.dumps(reports[event["correlation_id"]]))).fetchone()
                if known:
                    continue
                conn.execute("INSERT OR IGNORE INTO intel_notifications (watchlist_id, event_id, created_at) VALUES (?, ?, ?);",
                             (watchlist["watchlist_id"], event["event_id"], to_iso(utcnow())))
                alerts.append({
                    "watchlist_id": watchlist["watchlist_id"], "watchlist": watchlist["name"], "event_id": event["event_id"], "title": event["title"],
                    "category": event["category"], "severity": event["severity"], "confidence": event["confidence"]["level"],
                    "channels": watchlist.get("channels") or [],
                })
    return alerts


def list_watchlists(database: DatabaseManager) -> List[Dict[str, Any]]:
    with database.get_connection() as conn:
        rows = conn.execute("SELECT w.*, (SELECT COUNT(*) FROM intel_notifications n WHERE n.watchlist_id = w.watchlist_id AND n.read_at IS NULL "
                            "AND n.event_id NOT IN (SELECT value FROM json_each(?))) AS unread FROM intel_watchlists w ORDER BY w.created_at;",
                            (json.dumps(leads.alerted(conn)),)).fetchall()
    return [{"watchlist_id": r["watchlist_id"], "name": r["name"], "enabled": bool(r["enabled"]), "created_at": r["created_at"],
             "unread": r["unread"], **json.loads(r["definition_json"])} for r in rows]


def save_watchlist(database: DatabaseManager, name: str, definition: Dict[str, Any], enabled: bool = True, watchlist_id: Optional[str] = None) -> Dict[str, Any]:
    with database.get_connection() as conn:
        if watchlist_id:
            if not conn.execute("UPDATE intel_watchlists SET name = ?, definition_json = ?, enabled = ? WHERE watchlist_id = ?;",
                                (name, json.dumps(definition), int(enabled), watchlist_id)).rowcount:
                raise NotFoundError("Watchlist not found")
        else:
            watchlist_id = f"wl_{uuid.uuid4().hex[:12]}"
            conn.execute("INSERT INTO intel_watchlists VALUES (?, ?, ?, ?, ?);", (watchlist_id, name, json.dumps(definition), int(enabled), to_iso(utcnow())))
    return next(w for w in list_watchlists(database) if w["watchlist_id"] == watchlist_id)


def delete_watchlist(database: DatabaseManager, watchlist_id: str) -> None:
    with database.get_connection() as conn:
        conn.execute("DELETE FROM intel_notifications WHERE watchlist_id = ?;", (watchlist_id,))
        if not conn.execute("DELETE FROM intel_watchlists WHERE watchlist_id = ?;", (watchlist_id,)).rowcount:
            raise NotFoundError("Watchlist not found")


def notifications(database: DatabaseManager, unread_only: bool = False, limit: int = 100) -> List[Dict[str, Any]]:
    with database.get_connection() as conn:
        rows = conn.execute(
            "SELECT n.*, w.name AS watchlist, e.payload_json FROM intel_notifications n JOIN intel_watchlists w ON w.watchlist_id = n.watchlist_id "
            "JOIN intel_events e ON e.event_id = n.event_id WHERE n.event_id NOT IN (SELECT value FROM json_each(?)) "
            f"{'AND n.read_at IS NULL' if unread_only else ''} ORDER BY n.id DESC LIMIT ?;", (json.dumps(leads.alerted(conn)), limit)).fetchall()
    result = []
    for r in rows:
        event = json.loads(r["payload_json"])
        if event["provider"] == leads.PROVIDER:
            leads.tidy(event)
        result.append({"id": r["id"], "watchlist_id": r["watchlist_id"], "watchlist": r["watchlist"], "event_id": r["event_id"], "created_at": r["created_at"],
                       "read_at": r["read_at"], **{k: event[k] for k in ("title", "category", "severity", "event_time")}})
    return result


def mark_read(database: DatabaseManager, ids: Optional[List[int]] = None) -> int:
    """Marks the given notifications as read, or all of them."""
    with database.get_connection() as conn:
        if ids is None:
            return conn.execute("UPDATE intel_notifications SET read_at = ? WHERE read_at IS NULL;", (to_iso(utcnow()),)).rowcount
        return conn.executemany("UPDATE intel_notifications SET read_at = ? WHERE id = ? AND read_at IS NULL;", [(to_iso(utcnow()), i) for i in ids]).rowcount


def list_items(database: DatabaseManager, kind: Optional[str] = None) -> List[Dict[str, Any]]:
    with database.get_connection() as conn:
        rows = conn.execute("SELECT * FROM saved_items WHERE ? IS NULL OR kind = ? ORDER BY updated_at DESC;", (kind, kind)).fetchall()
    return [{"item_id": r["item_id"], "kind": r["kind"], "name": r["name"], "payload": json.loads(r["payload_json"]),
             "created_at": r["created_at"], "updated_at": r["updated_at"]} for r in rows]


def save_item(database: DatabaseManager, kind: str, name: str, payload: Dict[str, Any], item_id: Optional[str] = None) -> Dict[str, Any]:
    content, stamp = json.dumps(payload), to_iso(utcnow())
    if len(content) > 100_000:
        raise ValueError("The saved item is too large")
    with database.get_connection() as conn:
        if item_id:
            if not conn.execute("UPDATE saved_items SET name = ?, payload_json = ?, updated_at = ? WHERE item_id = ?;", (name, content, stamp, item_id)).rowcount:
                raise NotFoundError("Saved item not found")
        else:
            item_id = f"itm_{uuid.uuid4().hex[:12]}"
            conn.execute("INSERT INTO saved_items VALUES (?, ?, ?, ?, ?, ?);", (item_id, kind, name, content, stamp, stamp))
    return next(i for i in list_items(database) if i["item_id"] == item_id)


def delete_item(database: DatabaseManager, item_id: str) -> None:
    with database.get_connection() as conn:
        if not conn.execute("DELETE FROM saved_items WHERE item_id = ?;", (item_id,)).rowcount:
            raise NotFoundError("Saved item not found")
