"""backend/intel/store.py - Storage of intelligence events and their evidence.

Ingestion is idempotent: an event is identified by provider and native id, evidence by event,
original source and address. Content changes are kept as revisions, which is what lets a replay
show an event as it was known at that time.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import threading
from collections import OrderedDict, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from backend.core.database import DatabaseManager, NotFoundError, db
from backend.core.spatiotemporal import haversine_distance_km
from backend.intel import leads as machine_leads
from backend.intel import outages
from backend.intel.geography import geography
from backend.intel.model import POINT_PRECISIONS, Evidence, IntelEvent, parse_time, payload_hash, to_iso, utcnow
from backend.intel.scoring import confidence

logger = logging.getLogger(__name__)

Bbox = Tuple[float, float, float, float]


def attribute(event: IntelEvent) -> None:
    """Fills in country and state from the position, never finer than the source's own precision."""
    if event.lat is None or event.precision == "UNKNOWN":
        if event.precision in ("COUNTRY", "UNKNOWN"):
            event.admin1 = None
        return
    country, admin1 = geography.locate(event.lat, event.lon)
    event.country = event.country or country
    if event.precision == "COUNTRY":
        event.admin1 = None  # the position is only a label point
    elif admin1 and admin1.startswith(f"{event.country}-"):
        event.admin1 = event.admin1 or admin1


def _storm_name(event: Dict[str, Any]) -> str:
    match = re.search(r"\b(?:cyclone|hurricane|typhoon|storm|depression)\s+([a-z][a-z-]{2,})", event["title"].lower())
    return match.group(1) if match else ""


def same_event(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """True if two providers describe one event. Conservative: when in doubt they stay apart."""
    if a["provider"] == b["provider"] or a["category"] != b["category"]:
        return False
    glide_a, glide_b = a["measures"].get("glide"), b["measures"].get("glide")
    if glide_a and glide_b:
        return glide_a == glide_b
    if None in (a["lat"], b["lat"]):
        return False
    gap = abs((parse_time(a["event_time"]) - parse_time(b["event_time"])).total_seconds()) / 3600
    distance = haversine_distance_km(a["lat"], a["lon"], b["lat"], b["lon"])
    if a["event_type"] == b["event_type"] == "EARTHQUAKE":
        difference = abs((a["measures"].get("magnitude") or 0) - (b["measures"].get("magnitude") or 0))
        return gap <= 0.05 and distance <= 150 and difference <= 1.0
    if _storm_name(a) and _storm_name(a) == _storm_name(b):
        return gap <= 24 * 21 and distance <= 3000
    if a["precision"] not in POINT_PRECISIONS or b["precision"] not in POINT_PRECISIONS:
        return False
    if a["event_type"] != b["event_type"]:
        return False
    limits = {"WILDFIRE": (24 * 7, 20), "VOLCANO": (24 * 30, 20), "FLOOD": (72, 60)}
    max_gap, max_distance = limits.get(a["event_type"], (24, 25))
    return gap <= max_gap and distance <= max_distance


class IntelStore:
    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database
        self.version = 0  # grows with every change, so readers can reuse earlier results
        self._cache: "OrderedDict[tuple, Any]" = OrderedDict()
        self._lock = threading.Lock()

    def touch(self) -> None:
        with self._lock:
            self.version += 1
            self._cache.clear()

    def cached(self, key: tuple, build: Any) -> Any:
        """Reuses a result until the data changes. Callers must not modify it."""
        key = (self.version, *key)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        value = build()
        with self._lock:
            if key[0] == self.version:
                self._cache[key] = value
                while len(self._cache) > 24:
                    self._cache.popitem(last=False)
        return value

    # ------------------------------------------------------------------ ingestion

    def ingest(self, events: Iterable[IntelEvent], now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        """Stores events. Running it again with the same input changes nothing."""
        now = now or utcnow()
        accepted, rejected = [], 0
        for event in events:
            try:
                attribute(event)
                event.validate(now)
            except (TypeError, ValueError) as exc:
                rejected += 1
                logger.debug("Rejected %s: %s", getattr(event, "event_id", "event"), exc)
                continue
            accepted.append(event)
        created, updated, corroborated = [], [], []
        with self.db.get_connection() as conn:
            for event in accepted:
                payload = event.payload()
                digest, stamp = payload_hash(payload), to_iso(now)
                # A source may stamp a record a few minutes ahead, but what was read is known
                known, changed_at = to_iso(min(event.known_at(now), now)), to_iso(min(event.updated_at or now, now))
                start = to_iso(event.event_time)
                until = max(start, to_iso(event.updated_at or now) if event.status == "ONGOING" else to_iso(event.ends_at or event.event_time))
                row = conn.execute(
                    "SELECT id, payload_hash, known_at FROM intel_events WHERE event_id = ?;", (event.event_id,)
                ).fetchone()
                if row is None:
                    cursor = conn.execute(
                        """
                        INSERT INTO intel_events (event_id, provider, category, country, admin1, event_time, known_at,
                            current_until, ingested_at, updated_at, correlation_id, payload_json, payload_hash)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (event.event_id, event.provider, event.category, event.country, event.admin1, start, known,
                         until, stamp, stamp, event.event_id, json.dumps(payload), digest),
                    )
                    row_id = cursor.lastrowid
                    conn.execute("INSERT OR REPLACE INTO intel_event_revisions VALUES (?, ?, ?);", (event.event_id, known, json.dumps(payload)))
                    created.append(event.event_id)
                else:
                    row_id = row["id"]
                    if row["payload_hash"] == digest:
                        conn.execute("UPDATE intel_events SET current_until = MAX(current_until, ?) WHERE id = ?;", (until, row_id))
                    else:
                        # A revision never applies before the event was first known
                        conn.execute("INSERT OR REPLACE INTO intel_event_revisions VALUES (?, ?, ?);",
                                     (event.event_id, max(changed_at, row["known_at"]), json.dumps(payload)))
                        conn.execute(
                            """
                            UPDATE intel_events SET category = ?, country = ?, admin1 = ?, event_time = ?, known_at = MIN(known_at, ?),
                                current_until = ?, updated_at = ?, payload_json = ?, payload_hash = ? WHERE id = ?;
                            """,
                            (event.category, event.country, event.admin1, start, known, until, stamp, json.dumps(payload), digest, row_id),
                        )
                        updated.append(event.event_id)
                if event.lat is not None:
                    conn.execute("INSERT OR REPLACE INTO intel_events_rtree VALUES (?, ?, ?, ?, ?);",
                                 (row_id, event.lon, event.lon, event.lat, event.lat))
                added = conn.executemany(
                    """
                    INSERT OR IGNORE INTO intel_evidence (evidence_id, event_id, source_name, lineage, reliability, stance, title, url, published_at, ingested_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    [(e.key(event.event_id), event.event_id, e.source_name[:200], e.lineage[:200], e.reliability, e.stance,
                      " ".join(e.title.split())[:300], e.url[:2000], to_iso(min(e.published_at or event.published_at or now, now)), stamp)
                     for e in event.evidence],
                ).rowcount
                if added > 0 and row is not None:
                    corroborated.append(event.event_id)
            self._correlate(conn, created)
        if created or updated or corroborated:
            self.touch()
        return {"accepted": len(accepted), "rejected": rejected, "created": created, "updated": updated, "corroborated": corroborated}

    def add_evidence(self, event_id: str, item: Evidence, now: Optional[datetime.datetime] = None) -> bool:
        """Links one more report to an event. False if it was already there."""
        stamp = to_iso(now or utcnow())
        with self.db.get_connection() as conn:
            if not conn.execute("SELECT 1 FROM intel_events WHERE event_id = ?;", (event_id,)).fetchone():
                raise NotFoundError("Event not found")
            added = conn.execute(
                "INSERT OR IGNORE INTO intel_evidence (evidence_id, event_id, source_name, lineage, reliability, stance, title, url, published_at, ingested_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
                (item.key(event_id), event_id, item.source_name[:200], item.lineage[:200], item.reliability, item.stance, item.title[:300],
                 item.url[:2000], to_iso(item.published_at) if item.published_at else stamp, stamp),
            ).rowcount
        if added:
            self.touch()
        return bool(added)

    def _correlate(self, conn: Any, event_ids: Sequence[str]) -> None:
        """Joins new events with reports of the same event from other providers."""
        for event_id in event_ids:
            row = conn.execute("SELECT * FROM intel_events WHERE event_id = ?;", (event_id,)).fetchone()
            event = json.loads(row["payload_json"])
            candidates: List[Any] = []
            if event["lat"] is not None:
                reach = 30.0 if _storm_name(event) else 2.0
                candidates = conn.execute(
                    """
                    SELECT e.* FROM intel_events_rtree r JOIN intel_events e ON e.id = r.id
                    WHERE r.min_lat BETWEEN ? AND ? AND r.min_lon BETWEEN ? AND ? AND e.category = ? AND e.provider != ?;
                    """,
                    (event["lat"] - reach, event["lat"] + reach, event["lon"] - reach, event["lon"] + reach, event["category"], event["provider"]),
                ).fetchall()
            if event["measures"].get("glide"):
                candidates += conn.execute(
                    "SELECT * FROM intel_events WHERE category = ? AND provider != ? AND json_extract(payload_json, '$.measures.glide') = ?;",
                    (event["category"], event["provider"], event["measures"]["glide"]),
                ).fetchall()
            for other in candidates:
                if same_event(event, json.loads(other["payload_json"])):
                    current = conn.execute("SELECT correlation_id FROM intel_events WHERE event_id = ?;", (event_id,)).fetchone()[0]
                    lead = min(current, other["correlation_id"])
                    conn.execute("UPDATE intel_events SET correlation_id = ? WHERE correlation_id IN (?, ?);",
                                 (lead, current, other["correlation_id"]))

    # ------------------------------------------------------------------ queries

    def events(
        self,
        at: Optional[datetime.datetime] = None,
        hours: float = 168,
        categories: Optional[Sequence[str]] = None,
        region: Optional[str] = None,
        bbox: Optional[Bbox] = None,
        providers: Optional[Sequence[str]] = None,
        event_id: Optional[str] = None,
        limit: int = 20000,
        leads: bool = False,
    ) -> List[Dict[str, Any]]:
        """Events as they were known at `at`, newest first, with their evidence and confidence.

        With `at`, nothing published later is used: neither events, nor evidence, nor revisions.
        `leads` adds the machine-read reports that nothing supports. One asked for by its id is always returned.
        """
        moment = at or utcnow()
        stamp, since = to_iso(moment), to_iso(moment - datetime.timedelta(hours=hours))
        where, params = ["e.known_at <= ?", "e.event_time <= ?"], [stamp, stamp]
        if event_id:
            where.append("e.event_id = ?")
            params.append(event_id)
        else:
            where.append("e.current_until >= ?")
            params.append(since)
        for column, values in (("category", categories), ("provider", providers)):
            if values is not None:
                where.append(f"e.{column} IN ({','.join('?' for _ in values)})")
                params.extend(values)
        if region:
            if "-" in region:
                where.append("e.admin1 = ?")
                params.append(region.split("/")[0])
            else:
                where.append("(e.country = ? OR EXISTS (SELECT 1 FROM json_each(e.payload_json, '$.countries') WHERE value = ?))")
                params.extend([region, region])
        if bbox:
            west, south, east, north = bbox
            longitudes = "min_lon BETWEEN ? AND ?" if west <= east else "(min_lon >= ? OR min_lon <= ?)"
            where.append(f"e.id IN (SELECT id FROM intel_events_rtree WHERE min_lat BETWEEN ? AND ? AND {longitudes})")
            params.extend([south, north, west, east])
        condition = " AND ".join(where)
        content = "e.payload_json"
        if at is not None:
            content = "(SELECT r.payload_json FROM intel_event_revisions r WHERE r.event_id = e.event_id AND r.known_at <= ? ORDER BY r.known_at DESC LIMIT 1)"
        with self.db.get_connection() as conn:
            rows = conn.execute(
                f"SELECT e.event_id, e.correlation_id, e.known_at, e.ingested_at, e.updated_at AS stored_at, {content} AS content "
                f"FROM intel_events e WHERE {condition} ORDER BY e.event_time DESC LIMIT ?;",
                ([stamp] if at is not None else []) + params + [limit],
            ).fetchall()
            evidence: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for item in conn.execute(
                f"SELECT v.* FROM intel_evidence v WHERE v.published_at <= ? AND v.event_id IN "
                f"(SELECT e.event_id FROM intel_events e WHERE {condition}) ORDER BY v.published_at;", [stamp] + params,
            ):
                evidence[item["event_id"]].append(dict(item))
        result = []
        for row in rows:
            if row["content"] is None:
                continue
            event = json.loads(row["content"])
            event.update(correlation_id=row["correlation_id"], known_at=row["known_at"], ingested_at=row["ingested_at"],
                         evidence=evidence[row["event_id"]], confidence=confidence(evidence[row["event_id"]]))
            # Collected later than the replayed moment, so its details may include early corrections
            event["reconstructed"] = at is not None and (event.get("updated_at") or row["known_at"]) > stamp
            if at is not None and event.get("status") == "ENDED" and (event.get("ends_at") or "") > stamp:
                event["status"], event["ends_at"] = "ONGOING", None
            result.append(event)
        if event_id and any(e["provider"] == outages.PROVIDER for e in result):
            # What one signal is worth depends on the country's other signals
            around = self.events(at=at, hours=hours, providers=[outages.PROVIDER], region=result[0]["country"])
            result = [e for e in around if e["event_id"] == event_id] or result
        else:
            outages.judge(result, moment)
        if not any(e["provider"] == machine_leads.PROVIDER for e in result):
            return result
        if event_id:
            # Another source may report the same event
            first = result[0]
            same = self.events(at=at, hours=hours, categories=[first["category"]], region=first["country"], leads=True) if first["country"] else []
            return [e for e in same if e["event_id"] == event_id] or self._judged(result)
        return [e for e in self._judged(result) if leads or not e.get("lead")]

    @staticmethod
    def _judged(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        machine_leads.judge(events)
        return events

    def revisions(self, event_id: str) -> List[Dict[str, Any]]:
        with self.db.get_connection() as conn:
            rows = conn.execute("SELECT known_at, payload_json FROM intel_event_revisions WHERE event_id = ? ORDER BY known_at;", (event_id,)).fetchall()
        return [{"known_at": r["known_at"], **{k: json.loads(r["payload_json"]).get(k) for k in ("title", "severity", "status", "summary")}} for r in rows]

    def count(self) -> int:
        with self.db.get_connection() as conn:
            return conn.execute("SELECT COUNT(*) FROM intel_events;").fetchone()[0]

    # ------------------------------------------------------------------ provider runs

    def record_run(self, provider: str, started: datetime.datetime, status: str, result: Optional[Dict[str, Any]] = None,
                   records: int = 0, covers_from: Optional[datetime.datetime] = None, message: str = "",
                   tolerance: datetime.timedelta = datetime.timedelta(hours=1)) -> None:
        """Logs a run. `covers_from` is carried on from the run before unless a gap longer than `tolerance` lies between them."""
        result, finished = result or {}, utcnow()
        with self.db.get_connection() as conn:
            if covers_from:
                before = conn.execute("SELECT covers_from, finished_at FROM intel_provider_runs WHERE provider = ? AND status = 'OK' AND covers_from IS NOT NULL "
                                      "ORDER BY id DESC LIMIT 1;", (provider,)).fetchone()
                if before and parse_time(before["finished_at"]) >= covers_from - tolerance:
                    covers_from = min(covers_from, parse_time(before["covers_from"]))
            conn.execute(
                """
                INSERT INTO intel_provider_runs (provider, started_at, finished_at, status, records, rejected, created, updated, duration_ms, covers_from, message)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (provider, to_iso(started), to_iso(finished), status, records, result.get("rejected", 0), len(result.get("created", [])),
                 len(result.get("updated", [])), int((finished - started).total_seconds() * 1000), to_iso(covers_from) if covers_from else None, message[:500]),
            )
            # The last run of every unbroken stretch stays, because it says which periods were covered
            conn.execute("DELETE FROM intel_provider_runs WHERE provider = ? AND id NOT IN "
                         "(SELECT id FROM intel_provider_runs WHERE provider = ? ORDER BY id DESC LIMIT 500) AND id NOT IN "
                         "(SELECT MAX(id) FROM intel_provider_runs WHERE provider = ? AND status = 'OK' GROUP BY covers_from);", (provider, provider, provider))
        self.touch()

    def provider_history(self) -> Dict[str, Dict[str, Any]]:
        """Last run, last success and the stretches of time that were covered without a gap, per provider."""
        with self.db.get_connection() as conn:
            last = conn.execute("SELECT * FROM intel_provider_runs WHERE id IN (SELECT MAX(id) FROM intel_provider_runs GROUP BY provider);").fetchall()
            covered: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
            for r in conn.execute("SELECT provider, COALESCE(covers_from, finished_at) AS start, MAX(finished_at) AS until FROM intel_provider_runs "
                                  "WHERE status = 'OK' GROUP BY provider, start ORDER BY until;"):
                covered[r["provider"]].append((r["start"], r["until"]))
            recent = {r["provider"]: dict(r) for r in conn.execute(
                "SELECT provider, COUNT(*) AS runs, SUM(status = 'OK') AS ok FROM intel_provider_runs WHERE finished_at >= ? GROUP BY provider;",
                (to_iso(utcnow() - datetime.timedelta(days=1)),))}
        return {r["provider"]: {"last_run": dict(r), "covered": covered[r["provider"]],
                                "last_success": covered[r["provider"]][-1][1] if covered[r["provider"]] else None,
                                "covers_from": covered[r["provider"]][-1][0] if covered[r["provider"]] else None,
                                "runs_24h": recent.get(r["provider"], {}).get("runs", 0), "ok_24h": recent.get(r["provider"], {}).get("ok", 0) or 0}
                for r in last}

    def prune(self, keep_days: int) -> int:
        """Deletes events that ended more than `keep_days` ago. Zero keeps everything."""
        if keep_days <= 0:
            return 0
        cutoff = to_iso(utcnow() - datetime.timedelta(days=keep_days))
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM intel_events_rtree WHERE id IN (SELECT id FROM intel_events WHERE current_until < ?);", (cutoff,))
            removed = conn.execute("DELETE FROM intel_events WHERE current_until < ?;", (cutoff,)).rowcount
            for table in ("intel_event_revisions", "intel_evidence", "intel_notifications"):
                conn.execute(f"DELETE FROM {table} WHERE event_id NOT IN (SELECT event_id FROM intel_events);")
            conn.execute("DELETE FROM intel_articles WHERE published_at < ?;", (cutoff,))
        if removed:
            self.touch()
        return removed


intel_store = IntelStore()
