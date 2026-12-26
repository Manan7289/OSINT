"""backend/intel/service.py - Turns stored events, news and claims into the views of the interface.

One Dataset serves live data, another the invented sample. They share every line of code and no record.
"""

from __future__ import annotations

import datetime
import json
import re
import shutil
import tempfile
import threading
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from backend.core.database import DatabaseManager, NotFoundError
from backend.core.spatiotemporal import haversine_distance_km
from backend.intel.claims import ClaimDesk, claim_desk
from backend.intel.geography import geography
from backend.intel.model import CATEGORIES, parse_time, to_iso, utcnow
from backend.intel.news import NewsDesk, news_desk
from backend.intel.pipeline import IntelPipeline, intel_pipeline
from backend.intel.scoring import breaking, freshness, merge_reports, summarise, trend
from backend.intel.store import IntelStore, intel_store

EVENT_CATEGORIES = [c for c in CATEGORIES if c != "MISINFORMATION"]
MAX_HOURS = 24 * 90
LATE = "Some of these reports come from a source that lists events days later, so the latest days are incomplete."

CHOKEPOINTS: List[Tuple[str, str, float, float, float]] = [
    ("hormuz", "Strait of Hormuz", 26.57, 56.25, 250), ("bab_el_mandeb", "Bab el-Mandeb", 12.58, 43.33, 300), ("suez", "Suez Canal", 30.45, 32.35, 200),
    ("bosphorus", "Turkish Straits", 40.72, 28.23, 200), ("malacca", "Strait of Malacca", 2.50, 101.50, 400), ("taiwan", "Taiwan Strait", 24.50, 119.50, 300),
    ("panama", "Panama Canal", 9.08, -79.68, 200), ("gibraltar", "Strait of Gibraltar", 35.95, -5.60, 200), ("dover", "Strait of Dover", 51.00, 1.50, 150),
    ("good_hope", "Cape of Good Hope", -34.36, 18.47, 300),
]


class Dataset:
    def __init__(self, name: str, store: IntelStore, news: NewsDesk, claims: ClaimDesk, pipeline: IntelPipeline) -> None:
        self.name, self.store, self.news, self.claims, self.pipeline = name, store, news, claims, pipeline

    # ------------------------------------------------------------------ settings

    def categories(self) -> Dict[str, Dict[str, Any]]:
        """The defaults with the owner's changes on top."""
        try:
            changes = json.loads(self.pipeline.db.get_settings().get("intel_categories") or "{}")
        except ValueError:
            changes = {}
        return {key: {**value, "enabled": True, **changes.get(key, {})} for key, value in CATEGORIES.items()}

    def save_categories(self, changes: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        for key, change in changes.items():
            if key not in CATEGORIES:
                raise ValueError(f"Unknown category {key}")
            if "colour" in change and not re.fullmatch(r"#[0-9a-fA-F]{6}", str(change["colour"])):
                raise ValueError("A colour must look like #1a2b3c")
            if "half_life_hours" in change and not 1 <= float(change["half_life_hours"]) <= 24 * 90:
                raise ValueError("The half-life must be between 1 hour and 90 days")
        self.pipeline.db.set_setting("intel_categories", json.dumps(
            {k: {f: v[f] for f in ("colour", "half_life_hours", "enabled") if f in v} for k, v in changes.items()}))
        intel_store.touch()
        return self.categories()

    def half_lives(self) -> Dict[str, float]:
        return {key: float(value["half_life_hours"]) for key, value in self.categories().items()}

    # ------------------------------------------------------------------ sources and coverage

    def sources(self) -> List[Dict[str, Any]]:
        history, now = self.store.provider_history(), utcnow()
        result = []
        for provider in self.pipeline.providers.values():
            past = history.get(provider.id, {})
            last, state = past.get("last_run"), self.pipeline.state(provider) if self.name == "live" else "READY"
            success = parse_time(past.get("last_success"))
            late = success is None or now - success > provider.tolerance
            if provider.kind == "MANUAL":
                health = "MANUAL"
            elif state != "READY":
                health = state
            elif last is None:
                health = "WAITING"
            elif last["status"] == "ERROR":
                health = "FAILING" if late else "DEGRADED"
            else:
                health = "STALE" if late else "OK"
            due = self.pipeline.next_run(provider.id)
            result.append({
                "id": provider.id, "name": provider.name, "kind": provider.kind, "categories": list(provider.categories), "reliability": provider.reliability,
                "health": health, "data_state": "UNAVAILABLE" if success is None else "SAMPLE" if self.name == "sample" else "STALE" if late else "CACHED" if state != "READY" else "LIVE",
                "last_success": past.get("last_success"), "last_run": last["finished_at"] if last else None, "duration_ms": last["duration_ms"] if last else None,
                "records": last["records"] if last else None, "rejected": last["rejected"] if last else None, "message": last["message"] if last and last["status"] == "ERROR" else "",
                "covers_from": past.get("covers_from"), "runs_24h": past.get("runs_24h", 0), "ok_24h": past.get("ok_24h", 0),
                "next_run": to_iso(due) if due and state == "READY" else None, "interval_minutes": provider.interval_minutes, "global_coverage": provider.global_coverage,
                "coverage": provider.coverage, "licence": provider.licence, "homepage": provider.homepage, "optional": provider.optional,
                "missing": provider.missing_configuration(), "breaker": self.pipeline.breaker.get_state(provider.id),
            })
        return result

    def coverage(self, at: datetime.datetime, hours: float) -> Dict[str, Dict[str, Any]]:
        """Per category: was anything watching during the period? Without that, an empty map means nothing."""
        start, history = at - datetime.timedelta(hours=hours), self.store.provider_history()
        result = {}
        for category in CATEGORIES:
            watching, partial, worldwide = [], [], False
            for provider in self.pipeline.providers.values():
                if category not in provider.categories or provider.kind == "MANUAL":
                    continue
                stretches = [s for s in covered(history, provider) if s[0] < at and s[1] > start]
                if not stretches:
                    continue
                full = any(since <= start and until >= at for since, until in stretches)
                (watching if full else partial).append(provider.name)
                worldwide = worldwide or (full and provider.global_coverage)
            status = "COVERED" if watching else "PARTIAL" if partial else "NONE"
            result[category] = {
                "status": status, "sources": watching + partial, "worldwide": worldwide,
                "note": {"NONE": "No source was read for this period. Nothing can be said, including that it was quiet.",
                         "PARTIAL": "Sources covered only part of this period.",
                         "COVERED": "Worldwide detection: no report means nothing was detected." if worldwide
                                    else "Sources were read, but they do not see everything. No report does not mean calm."}[status],
            }
        return result

    def data_state(self, at: Optional[datetime.datetime]) -> Dict[str, Any]:
        """One honest label for everything on the map."""
        relevant = [s for s in self.sources() if s["kind"] in ("EVENTS", "DERIVED")]
        newest = max((s["last_success"] for s in relevant if s["last_success"]), default=None)
        if self.name == "sample":
            state = "SAMPLE"
        elif newest is None and not self.store.count():
            state = "UNAVAILABLE"
        elif at is not None:
            state = "HISTORICAL"
        elif newest is None:
            state = "LIVE"  # only your own entries
        else:
            states = {s["data_state"] for s in relevant}
            state = next((s for s in ("LIVE", "CACHED", "STALE") if s in states), "STALE")
        return {"state": state, "newest_data": newest, "sources_working": sum(s["health"] == "OK" for s in relevant if s["kind"] == "EVENTS"),
                "sources_total": sum(s["kind"] == "EVENTS" for s in relevant)}

    # ------------------------------------------------------------------ events

    def window(self, at: Optional[datetime.datetime], hours: float) -> Tuple[datetime.datetime, List[Dict[str, Any]]]:
        """Merged events of a period, with freshness."""
        moment, events, _ = self._read(at, hours)
        return moment, events

    def _read(self, at: Optional[datetime.datetime], hours: float) -> Tuple[datetime.datetime, List[Dict[str, Any]], List[Dict[str, Any]]]:
        """The events of a period and, apart from them, the leads. Reused for a minute, because freshness changes slowly."""
        moment = (at or utcnow()).replace(microsecond=0)
        half_lives = self.half_lives()

        def build() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
            stored = self.store.events(at=at, hours=hours, leads=True)
            events, leads = merge_reports([e for e in stored if not e.get("lead")]), [e for e in stored if e.get("lead")]
            for event in events + leads:
                event["freshness"] = freshness(event, moment, half_lives[event["category"]])
                event["breaking"] = "" if event.get("lead") else breaking(event, moment)
            return events, leads

        key = moment if at else moment.replace(second=0)
        return (moment, *self.store.cached(("window", key, hours, tuple(half_lives.values())), build))

    def leads(self, at: Optional[datetime.datetime], hours: float, limit: int = 500, **filters: Any) -> Dict[str, Any]:
        """Machine-read reports that nothing supports. They are kept and can be looked at, but count nowhere."""
        moment, _, leads = self._read(at, hours)
        chosen = [e for e in leads if self.passes(e, **filters)]
        return {"leads": [{**brief(e), "check": e["check"]} for e in chosen[:limit]], "total": len(chosen), "by_category": dict(Counter(e["category"] for e in chosen)),
                "at": to_iso(moment), "hours": hours}

    def events(self, at: Optional[datetime.datetime], hours: float, limit: int = 10000, **filters: Any) -> Dict[str, Any]:
        moment, events = self.window(at, hours)
        chosen = [e for e in events if self.passes(e, **filters)]
        total = len(chosen)
        if total > limit:
            # Keep what matters most now, not just the newest
            chosen = sorted(chosen, key=lambda e: e["severity"] * e["freshness"]["decay"], reverse=True)[:limit]
        chosen.sort(key=lambda e: e["event_time"], reverse=True)
        held = self.leads(at, hours, 0, **filters)
        return {"events": [brief(e) for e in chosen], "total": total, "leads": {"total": held["total"], "by_category": held["by_category"]}, "at": to_iso(moment), "hours": hours, **self.data_state(at)}

    @staticmethod
    def passes(event: Dict[str, Any], categories: Optional[Sequence[str]] = None, region: Optional[str] = None, min_severity: float = 0.0,
               confidence: Optional[str] = None, text: str = "", bbox: Optional[Tuple[float, float, float, float]] = None, violence: Optional[str] = None,
               breaking_only: bool = False) -> bool:
        if categories is not None and event["category"] not in categories:
            return False
        if region and not in_region(event, region):
            return False
        if event["severity"] < min_severity or (violence and event["violence"] != violence) or (breaking_only and not event["breaking"]):
            return False
        order = ("LOW", "MEDIUM", "HIGH")
        if confidence and order.index(event["confidence"]["level"]) < order.index(confidence):
            return False
        if bbox:
            west, south, east, north = bbox
            if event["lat"] is None or not south <= event["lat"] <= north:
                return False
            if not (west <= event["lon"] <= east if west <= east else event["lon"] >= west or event["lon"] <= east):
                return False
        return not text or text.lower() in f"{event['title']} {event['summary']} {event['place']} {event['event_type']}".lower()

    def event(self, event_id: str, at: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        moment = at or utcnow()
        found = self.store.events(at=at, hours=MAX_HOURS, event_id=event_id)
        if not found:
            raise NotFoundError("Event not found" + (" at this point in time" if at else ""))
        lead = found[0]
        reports = [e for e in self.store.events(at=at, hours=MAX_HOURS, categories=[lead["category"]], region=lead["country"]) if e["correlation_id"] == lead["correlation_id"]]
        event = dict(merge_reports(reports or found)[0])
        event["freshness"] = freshness(event, moment, self.half_lives()[event["category"]])
        event["breaking"] = breaking(event, moment)
        event["reports"] = [{k: r[k] for k in ("event_id", "provider", "title", "severity", "severity_basis", "event_time", "url")} for r in reports or found]
        event["revisions"] = [r for r in self.store.revisions(event["event_id"]) if r["known_at"] <= to_iso(moment)]
        event["nearby"] = self.nearby(event, at)
        event["region_names"] = {r: geography.region(r).name for r in (event["country"], event["admin1"]) if r and geography.region(r)}
        event.update(state=self.data_state(at)["state"])
        return event

    def nearby(self, event: Dict[str, Any], at: Optional[datetime.datetime], km: float = 150, hours: float = 48) -> List[Dict[str, Any]]:
        """Events of other categories close in space and time. Closeness suggests a question, not a cause."""
        if event["lat"] is None or event["precision"] in ("COUNTRY", "UNKNOWN", "ADMIN1"):
            return []
        when, found = parse_time(event["event_time"]), []
        for other in self.window(at, 24 * 30)[1]:
            if other["category"] == event["category"] or other["lat"] is None or other["precision"] in ("COUNTRY", "UNKNOWN", "ADMIN1"):
                continue
            gap = abs((parse_time(other["event_time"]) - when).total_seconds()) / 3600
            if gap <= hours and abs(other["lat"] - event["lat"]) < 2 and (distance := haversine_distance_km(event["lat"], event["lon"], other["lat"], other["lon"])) <= km:
                found.append({**brief(other), "distance_km": round(distance), "hours_apart": round(gap, 1)})
        return sorted(found, key=lambda e: e["distance_km"])[:12]

    # ------------------------------------------------------------------ regions

    def regions(self, at: Optional[datetime.datetime], hours: float, country: Optional[str] = None) -> Dict[str, Any]:
        """Activity per category for every country, or for the states of one country."""
        moment, events = self.window(at, hours)
        level = "admin1" if country else "country"
        half_lives, coverage = self.half_lives(), self.coverage(moment, hours)

        def build() -> List[Dict[str, Any]]:
            grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for event in events:
                for region_id in self._placed_in(event, country):
                    grouped[region_id].append(event)
            before, late = self._previous_counts(moment, hours, country), self._late(hours)
            since = to_iso(moment - datetime.timedelta(hours=hours))
            claims = {} if country else self.claims.assessments(at)
            rows = []
            for region_id in grouped.keys() | claims.keys():
                region = geography.region(region_id)
                if region is None:
                    continue
                summary = summarise(grouped.get(region_id, []), level, moment, half_lives)
                for row in summary:
                    started = sum(e["category"] == row["category"] and e["event_time"] >= since for e in grouped[region_id])
                    delayed = any(e["category"] == row["category"] and e["provider"] in late for e in grouped[region_id])
                    row["trend"] = trend(started, before.get((region_id, row["category"]), 0), not delayed and self._comparable(row["category"], moment, hours), LATE if delayed else "")
                if region_id in claims:
                    summary.append(misinformation_row(claims[region_id]))
                rows.append({"id": region_id, "name": region.name, "categories": sorted(summary, key=lambda r: -(r["activity"] or 0))})
            rows.sort(key=lambda r: -(r["categories"][0]["activity"] or 0) if r["categories"] else 0)
            return rows

        key = moment if at else moment.replace(second=0)
        rows = self.store.cached(("regions", key, hours, country, tuple(half_lives.values())), build)
        return {"level": level, "country": country, "at": to_iso(moment), "hours": hours, "regions": rows, "coverage": coverage,
                "unplaced": sum(1 for e in events if not e["country"] and not e.get("countries")), **self.data_state(at)}

    @staticmethod
    def _placed_in(event: Dict[str, Any], country: Optional[str]) -> List[str]:
        if country:
            return [event["admin1"]] if event["admin1"] and event["country"] == country else []
        return list(dict.fromkeys([*([event["country"]] if event["country"] else []), *(event.get("countries") or [])]))

    def _previous_counts(self, moment: datetime.datetime, hours: float, country: Optional[str]) -> Dict[Tuple[str, str], int]:
        """New events per region in the period before. Both periods are counted with what is known at `moment`."""
        end = moment - datetime.timedelta(hours=hours)
        since, until = to_iso(end - datetime.timedelta(hours=hours)), to_iso(end)
        counts: Counter = Counter()
        for event in merge_reports(self.store.events(at=moment, hours=2 * hours)):
            if since <= event["event_time"] < until:
                counts.update((region_id, event["category"]) for region_id in self._placed_in(event, country))
        return counts

    def _late(self, hours: float) -> set:
        """Sources that list events so late that the end of a period of this length is always incomplete."""
        return {p.id for p in self.pipeline.providers.values() if p.delay_days * 24 > 0.1 * hours}

    def _comparable(self, category: str, moment: datetime.datetime, hours: float) -> bool:
        """Two periods can only be compared if the same sources covered both."""
        history, start = self.store.provider_history(), moment - datetime.timedelta(hours=2 * hours)
        active = [covered(history, p) for p in self.pipeline.providers.values() if category in p.categories and p.kind != "MANUAL" and history.get(p.id, {}).get("last_success")]
        return bool(active) and all(any(since <= start and until >= moment for since, until in stretches) for stretches in active)

    def region(self, region_id: str, at: Optional[datetime.datetime], hours: float, compare_to: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        """Everything the inspector shows about one region."""
        region = geography.region(region_id)
        if region is None:
            raise NotFoundError(f"Unknown region {region_id}")
        moment, everything = self.window(at, hours)
        events = [e for e in everything if in_region(e, region_id)]
        level = region.level
        rows = summarise(events, level, moment, self.half_lives())
        coverage = self.coverage(moment, hours)
        end = compare_to or moment - datetime.timedelta(hours=hours)
        since, earlier_since = (to_iso(t - datetime.timedelta(hours=hours)) for t in (moment, end))
        gap, late = (moment - end).total_seconds() / 3600, self._late(hours)
        known = merge_reports([e for e in self.store.events(at=moment, hours=gap + hours) if in_region(e, region_id)])
        before = Counter(e["category"] for e in known if earlier_since <= e["event_time"] < to_iso(end))
        current = Counter(e["category"] for e in events if e["event_time"] >= since)
        for row in rows:
            delayed = any(e["category"] == row["category"] and e["provider"] in late for e in events)
            row["trend"] = trend(current[row["category"]], before[row["category"]], not delayed and self._comparable(row["category"], moment, max(hours, (gap + hours) / 2)), LATE if delayed else "")
        country = region.country
        # Circulation is recorded and measured per country. A state must not inherit its country's result.
        assessment = self.claims.assessments(at).get(country) if level == "country" else None
        if assessment:
            rows.append(misinformation_row(assessment))
        claims = self.claims.list(at=at, region=region_id, limit=100)
        for claim in claims:
            claim["roles"] = [r["role"] for r in claim["regions"] if r["region_id"].startswith(region_id)]
        sources = Counter((e["lineage"], e["source_name"], e["reliability"]) for event in events for e in event["evidence"] if e["stance"] == "SUPPORTS")
        ordered = sorted(events, key=lambda e: e["event_time"], reverse=True)
        return {
            **region.info(), "country_name": geography.countries[country].name, "at": to_iso(moment), "hours": hours,
            "summary": executive_summary(region.name, rows, events, coverage, hours, self.categories()),
            "categories": rows, "coverage": coverage, "events": [{**brief(e), "evidence": e["evidence"]} for e in ordered[:200]], "event_total": len(events),
            "leads": self.leads(at, hours, 0, region=region_id)["total"],
            "comparison": {"from": earlier_since, "to": to_iso(end), "counts": dict(before), "events": sum(before.values()), "current": dict(current)},
            "timeline": histogram(events, moment, hours), "contradicted": [brief(e) for e in ordered if e["confidence"]["contradicting_sources"]][:20],
            "sources": [{"lineage": k[0], "name": k[1], "reliability": k[2], "reports": n} for k, n in sources.most_common(40)], "independent_sources": len({k[0] for k in sources}),
            "precision": dict(Counter(e["precision"] for e in events)), "stories": self.news.stories(at=at, hours=min(hours, 24 * 14), region=country, limit=25),
            "claims": claims[:40], "misinformation": assessment or no_circulation(level), "children": self.regions(at, hours, country)["regions"][:60] if level == "country" and region.has_admin1 else [],
            **self.data_state(at),
        }

    # ------------------------------------------------------------------ feed, briefing, analytics

    def timeline(self, at: Optional[datetime.datetime], hours: float, buckets: int = 96) -> Dict[str, Any]:
        moment, events = self.window(at, hours)
        return {"at": to_iso(moment), "hours": hours, **histogram(events, moment, hours, buckets)}

    def briefing(self, at: Optional[datetime.datetime], hours: float = 24, regions: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """A briefing assembled from stored facts. No language model is involved, and every line names its evidence."""
        moment, events = self.window(at, hours)
        if regions:
            events = [e for e in events if any(in_region(e, r) for r in regions)]
        settings, coverage = self.categories(), self.coverage(moment, hours)
        overview = [r for r in self.regions(at, hours)["regions"] if not regions or r["id"] in regions]
        since = to_iso(moment - datetime.timedelta(hours=hours))
        new = [e for e in events if e["event_time"] >= since]
        # One entry per country and category, so a single crisis does not fill the page
        leading: Dict[Tuple[Any, str], Dict[str, Any]] = {}
        for event in sorted(new, key=lambda e: (e["confidence"]["level"] != "LOW", e["severity"] * e["freshness"]["decay"]), reverse=True):
            leading.setdefault((event["country"], event["category"]), event)
        stories = self.news.stories(at=at, hours=hours, limit=200)
        return {
            "title": "Situation briefing", "at": to_iso(moment), "from": since, "hours": hours, "regions": [region_name(r) for r in regions or []],
            "totals": {"events": len(new), "ongoing": sum(e["status"] == "ONGOING" for e in events), "countries": len({e["country"] for e in new if e["country"]}),
                       "independent_sources": len({s["lineage"] for e in new for s in e["evidence"]}), "contradicted": sum(e["confidence"]["contradicting_sources"] > 0 for e in new)},
            "breaking": [{**brief(e), "evidence": e["evidence"]} for e in events if e["breaking"]][:12],
            "key_events": [{**brief(e), "evidence": e["evidence"]} for e in leading.values()][:15],
            "by_category": [{"category": c, "label": settings[c]["label"], "events": sum(e["category"] == c for e in new), "coverage": coverage[c]["status"]} for c in EVENT_CATEGORIES],
            "active_regions": [{"id": r["id"], "name": r["name"], "categories": [c for c in r["categories"] if c["activity"]][:3]} for r in overview[:12]],
            "stories": [s for s in stories if s["independent_sources"] >= 2][:10], "gaps": [{"category": settings[c]["label"], "note": coverage[c]["note"]} for c in CATEGORIES if coverage[c]["status"] != "COVERED"],
            "leads": sum(self.leads(at, hours, 0, region=r)["total"] for r in regions) if regions else self.leads(at, hours, 0)["total"],
            "method": "Assembled by fixed rules from stored records. No text was generated by a language model.", **self.data_state(at),
        }

    def chokepoints(self, at: Optional[datetime.datetime], hours: float) -> List[Dict[str, Any]]:
        """Reports near major shipping passages, and whether ship positions are available there at all."""
        moment, events = self.window(at, hours)
        until = to_iso(moment)
        vessels = [] if self.name == "sample" else self.pipeline.db.query_geo_tracks(
            ["VESSEL"], since_iso=(moment - datetime.timedelta(hours=6)).isoformat(), until_iso=until if at else None, limit=50000, latest_only=True, include_sample=False)
        result = []
        for key, name, lat, lon, radius in CHOKEPOINTS:
            near = [e for e in events if e["lat"] is not None and e["precision"] in ("EXACT", "CITY", "AREA") and haversine_distance_km(lat, lon, e["lat"], e["lon"]) <= radius]
            ships = sum(haversine_distance_km(lat, lon, v["lat"], v["lon"]) <= radius for v in vessels)
            result.append({
                "id": key, "name": name, "lat": lat, "lon": lon, "radius_km": radius, "events": len(near), "categories": dict(Counter(e["category"] for e in near)),
                "max_severity": max((e["severity"] for e in near), default=None), "event_ids": [e["event_id"] for e in near[:20]], "vessels": ships or None,
                "vessel_note": f"{ships} ships reported a position in the last 6 hours" if ships else "No ship positions are received here. This says nothing about traffic.",
            })
        return sorted(result, key=lambda c: (-c["events"], c["name"]))


# ---------------------------------------------------------------------- helpers

BRIEF = ("event_id", "correlation_id", "provider", "category", "event_type", "title", "summary", "event_time", "ends_at", "updated_at", "known_at", "status", "lat", "lon", "geometry",
         "precision", "place", "country", "admin1", "countries", "region_wide", "severity", "severity_basis", "violence", "confidence", "freshness", "breaking", "measures", "url")


def brief(event: Dict[str, Any]) -> Dict[str, Any]:
    """An event without its evidence list. Empty fields are dropped to keep large answers small."""
    short = {k: event[k] for k in BRIEF if event.get(k) not in (None, "", [], {}, False)}
    short["sources"] = sorted({e["source_name"] for e in event["evidence"] if e["stance"] == "SUPPORTS"})[:6]
    return short


def in_region(event: Dict[str, Any], region_id: str) -> bool:
    if "/" in region_id:
        region = geography.region(region_id)
        return bool(region and event["lat"] is not None and event["precision"] in ("EXACT", "CITY") and region.contains(event["lat"], event["lon"]))
    if "-" in region_id:
        return event["admin1"] == region_id
    return event["country"] == region_id or region_id in (event.get("countries") or [])


def region_name(region_id: str) -> str:
    region = geography.region(region_id)
    return region.name if region else region_id


def histogram(events: List[Dict[str, Any]], moment: datetime.datetime, hours: float, buckets: int = 48) -> Dict[str, Any]:
    start, step = moment - datetime.timedelta(hours=hours), hours * 3600 / buckets
    series: Dict[str, List[int]] = {}
    for event in events:
        slot = int((parse_time(event["event_time"]) - start).total_seconds() // step)
        if 0 <= slot <= buckets:
            series.setdefault(event["category"], [0] * buckets)[min(slot, buckets - 1)] += 1
    return {"from": to_iso(start), "to": to_iso(moment), "bucket_minutes": round(step / 60, 2), "series": series}


def misinformation_row(assessment: Dict[str, Any]) -> Dict[str, Any]:
    elevated = assessment["status"] == "ELEVATED"
    return {"category": "MISINFORMATION", "activity": assessment["activity"], "events": assessment["claims"], "independent_sources": assessment["publishers"], "status": assessment["status"],
            "shading": "REGION" if elevated else "LOCAL", "reason": assessment["explanation"], "confidence": "HIGH" if elevated and assessment["publishers"] >= 3 else "MEDIUM" if elevated else "LOW",
            "freshness": "FRESH", "trend": {"direction": "RISING" if elevated else "UNKNOWN", "previous": None, "reason": assessment["explanation"]}, "max_severity": None}


def covered(history: Dict[str, Dict[str, Any]], provider: Any) -> List[Tuple[datetime.datetime, datetime.datetime]]:
    """Periods a provider covered without a gap. The latest reading counts until the next one is overdue."""
    return [(parse_time(since), parse_time(until) + provider.tolerance) for since, until in history.get(provider.id, {}).get("covered", [])]


def no_circulation(level: str = "country") -> Dict[str, Any]:
    return {"status": "INSUFFICIENT_EVIDENCE", "claims": 0, "publishers": 0, "requirements": [], "history": [], "claim_ids": [],
            "explanation": "This is measured for whole countries only." if level != "country" else "No fact-checked claim has documented circulation here. That a claim is about this place does not show that it spread here."}


def executive_summary(name: str, rows: List[Dict[str, Any]], events: List[Dict[str, Any]], coverage: Dict[str, Dict[str, Any]], hours: float, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Plain sentences built from counts. Each names the events behind it."""
    period = f"{hours / 24:g} days" if hours >= 48 else f"{hours:g} hours"
    active = [r for r in rows if r["events"] and r["category"] != "MISINFORMATION"]
    lines: List[Dict[str, Any]] = []
    if not active:
        lines.append({"text": f"No reports about {name} in the last {period}.", "event_ids": []})
    for row in active[:4]:
        members = sorted((e for e in events if e["category"] == row["category"]), key=lambda e: e["severity"] * e["freshness"]["decay"], reverse=True)
        n, k = row["events"], row["independent_sources"]
        text = f"{settings[row['category']]['label']}: {n} event{'s' if n != 1 else ''} from {k} independent source{'s' if k != 1 else ''}"
        if row["violent_events"] and row["peaceful_events"]:
            text += f", {row['peaceful_events']} peaceful and {row['violent_events']} violent"
        elif row["peaceful_events"]:
            text += ", no violence reported"
        moved = row.get("trend", {}).get("direction")
        text += {"RISING": ", more than the period before", "FALLING": ", fewer than the period before"}.get(moved or "", "")
        lines.append({"text": f"{text}. Most significant: {members[0]['title']}.", "event_ids": [e["event_id"] for e in members[:3]]})
    disputed = sum(r["contradicted_events"] for r in active)
    if disputed:
        lines.append({"text": f"{disputed} event{'s are' if disputed != 1 else ' is'} disputed by another source.", "event_ids": [e["event_id"] for e in events if e["confidence"]["contradicting_sources"]][:5]})
    blind = [settings[c]["label"].lower() for c in CATEGORIES if coverage[c]["status"] == "NONE"]
    if blind:
        lines.append({"text": f"Not covered: {', '.join(blind)}.", "event_ids": [], "gap": True})
    return lines


# ---------------------------------------------------------------------- datasets

live = Dataset("live", intel_store, news_desk, claim_desk, intel_pipeline)
_sample: Optional[Tuple[datetime.datetime, Dataset, str]] = None
_sample_lock = threading.Lock()


def dataset(name: str = "live") -> Dataset:
    """`live` or `sample`. The sample is built on first use and renewed when its dates get old."""
    global _sample
    if name != "sample":
        return live
    with _sample_lock:
        now = utcnow()
        if _sample is None or now - _sample[0] > datetime.timedelta(hours=6):
            from backend.intel.sample import build_sample

            directory = tempfile.mkdtemp(prefix="localosint-sample-")
            database = DatabaseManager(Path(directory) / "sample.db")
            build_sample(database, now)
            if _sample is not None:
                shutil.rmtree(_sample[2], ignore_errors=True)
            _sample = (now, Dataset("sample", IntelStore(database), NewsDesk(database), ClaimDesk(database), intel_pipeline), directory)
        return _sample[1]


def close_sample() -> None:
    global _sample
    with _sample_lock:
        if _sample is not None:
            shutil.rmtree(_sample[2], ignore_errors=True)
            _sample = None
