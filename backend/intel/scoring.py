"""backend/intel/scoring.py - Every formula behind the map. Documented in docs/METHODOLOGY.md.

All functions are pure. They take a moment in time instead of reading the clock, so a replay
gives the same answer as the live view gave then.
"""

from __future__ import annotations

import datetime
import math
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Set

from backend.core.spatiotemporal import haversine_distance_km
from backend.intel.model import CATEGORIES, POINT_PRECISIONS, parse_time

# Contribution of one independent source, by its reliability
SOURCE_WEIGHT = {"A": 0.9, "B": 0.65, "C": 0.4, "D": 0.2, "F": 0.15}
CONFIDENCE_LEVELS = ((0.85, "HIGH"), (0.6, "MEDIUM"), (0.0, "LOW"))
FRESHNESS_LEVELS = ((1.0, "FRESH"), (3.0, "AGEING"), (float("inf"), "OUTDATED"))  # in half-lives

ACTIVITY_SCALE = 3.0  # decayed severity at which activity reaches 63 %

# A region only counts as active when its events are spread out or documented for the whole region
MIN_EVENTS = {"country": 3, "admin1": 2, "admin2": 1}
MIN_PLACES = {"country": 3, "admin1": 2, "admin2": 1}
PLACE_DISTANCE_KM = 60.0


def confidence(evidence: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Combines independent sources: 1 - product(1 - weight), each original source once.

    Sources that contradict the event lower the result by their own combined weight.
    The result ranks evidence. It is not the probability that the event happened.
    """
    supports: Dict[str, float] = {}
    contradicts: Dict[str, float] = {}
    for item in evidence:
        if item["stance"] == "CONTEXT":
            continue
        side = contradicts if item["stance"] == "CONTRADICTS" else supports
        weight = SOURCE_WEIGHT.get(item["reliability"], SOURCE_WEIGHT["F"])
        side[item["lineage"]] = max(side.get(item["lineage"], 0.0), weight)

    def combined(side: Dict[str, float]) -> float:
        return 1.0 - math.prod(1.0 - w for w in side.values())

    score = combined(supports) * (1.0 - combined(contradicts))
    return {
        "score": round(score, 3),
        "level": next(level for limit, level in CONFIDENCE_LEVELS if score >= limit),
        "independent_sources": len(supports),
        "contradicting_sources": len(contradicts),
    }


def reference_time(event: Dict[str, Any], at: datetime.datetime) -> datetime.datetime:
    """When the event was last current: its latest update if it is still going on, else its start."""
    start = parse_time(event["event_time"])
    if event.get("status") == "ONGOING":
        latest = parse_time(event.get("updated_at")) or start
        return min(max(start, latest), at)
    ended = parse_time(event.get("ends_at"))
    return min(max(start, ended), at) if ended else min(start, at)


def freshness(event: Dict[str, Any], at: datetime.datetime, half_life: float) -> Dict[str, Any]:
    age = max(0.0, (at - reference_time(event, at)).total_seconds() / 3600)
    return {
        "age_hours": round(age, 1),
        "decay": round(0.5 ** (age / half_life), 4),
        "level": next(level for limit, level in FRESHNESS_LEVELS if age / half_life <= limit),
    }


def activity(values: Iterable[float]) -> float:
    """Maps the sum of decayed severities to 0..1. It rises quickly at first and never passes 1."""
    return round(1.0 - math.exp(-sum(values) / ACTIVITY_SCALE), 3)


def separate_places(points: List[tuple], limit: int = 50) -> int:
    """How many locations lie more than PLACE_DISTANCE_KM apart."""
    kept: List[tuple] = []
    for lat, lon in points:
        if all(haversine_distance_km(lat, lon, a, b) > PLACE_DISTANCE_KM for a, b in kept):
            kept.append((lat, lon))
            if len(kept) >= limit:
                break
    return len(kept)


def merge_reports(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per underlying event. Reports of the same event by several providers are joined."""
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for event in events:
        groups[event["correlation_id"]].append(event)
    merged = []
    for members in groups.values():
        lead = max(members, key=lambda e: (e["confidence"]["score"], e["precision"] in POINT_PRECISIONS, e["severity"]))
        if len(members) > 1:
            seen: Dict[str, Dict[str, Any]] = {e["evidence_id"]: e for m in members for e in m["evidence"]}
            lead = {**lead, "severity": max(m["severity"] for m in members), "evidence": list(seen.values()),
                    "confidence": confidence(seen.values()), "related_ids": sorted(m["event_id"] for m in members)}
        merged.append(lead)
    return merged


def _brief(event: Dict[str, Any]) -> bool:
    return (event.get("signals") or {}).get("rule") == "BRIEF"


def contributions(events: List[Dict[str, Any]], fresh: List[Dict[str, Any]]) -> List[float]:
    """Decayed severities. Drops of one outage signal repeat a measurement, so only the strongest counts."""
    values, repeated = [], {}
    for event, state in zip(events, fresh):
        signals = event.get("signals") or {}
        value = signals.get("weight", event["severity"]) * state["decay"]
        if signals.get("repeats"):
            repeated[signals["repeats"]] = max(repeated.get(signals["repeats"], 0.0), value)
        else:
            values.append(value)
    return values + list(repeated.values())


def shading_rule(events: List[Dict[str, Any]], level: str) -> Dict[str, Any]:
    """Decides whether a whole region may be called active, and says why.

    REGION: the activity covers the region. LOCAL: single places only. The map fills no region in either case.
    """
    wide = [e for e in events if e["precision"] == ("COUNTRY" if level == "country" else "ADMIN1") and e.get("region_wide")]
    if wide:
        main = max(wide, key=lambda e: e.get("severity", 0))
        return {"shading": "REGION", "reason": (main.get("signals") or {}).get("text") or "A source documents this for the whole region."}
    points = [(e["lat"], e["lon"]) for e in events if e["precision"] in POINT_PRECISIONS and e["lat"] is not None]
    places = separate_places(points)
    if level == "country":
        # States named by the source count as places too
        places = max(places, len({e["admin1"] for e in events if e.get("admin1")}))
    if len(events) >= MIN_EVENTS[level] and places >= MIN_PLACES[level]:
        return {"shading": "REGION", "reason": f"{len(events)} events in {places} separate places."}
    if events and all(_brief(e) for e in events):
        return {"shading": "LOCAL", "reason": events[0]["signals"]["text"] if len(events) == 1 else
                f"{len(events)} brief drops, each in a single IODA signal that no other signal confirms. Repeated drops of one signal count once."}
    return {"shading": "LOCAL", "reason": f"{len(events)} event{'s' if len(events) != 1 else ''} in {places or 'no exactly known'} "
                                          f"place{'s' if places != 1 else ''}: too few to speak of activity across the region."}


def summarise(events: List[Dict[str, Any]], level: str, at: datetime.datetime, half_lives: Dict[str, float]) -> List[Dict[str, Any]]:
    """Per-category activity for one region. `events` are its events in the time window."""
    by_category: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for event in merge_reports(events):
        by_category[event["category"]].append(event)
    rows = []
    for category, items in by_category.items():
        half_life = half_lives.get(category, CATEGORIES[category]["half_life_hours"])
        fresh = [freshness(e, at, half_life) for e in items]
        newest = min(fresh, key=lambda f: f["age_hours"])
        sources: Set[str] = {s["lineage"] for e in items for s in e["evidence"] if s["stance"] == "SUPPORTS"}
        # Brief drops do not hide how well a real outage is evidenced
        best = sorted((e["confidence"]["score"] for e in [i for i in items if not _brief(i)] or items), reverse=True)
        typical = best[len(best) // 2]
        rows.append({
            "category": category,
            "activity": activity(contributions(items, fresh)),
            "events": len(items),
            "placed_events": sum(e["precision"] in (*POINT_PRECISIONS, "AREA") for e in items),
            "max_severity": max(e["severity"] for e in items),
            "violent_events": sum(e["violence"] == "REPORTED" for e in items),
            "peaceful_events": sum(e["violence"] == "NONE_REPORTED" for e in items),
            "independent_sources": len(sources),
            "contradicted_events": sum(e["confidence"]["contradicting_sources"] > 0 for e in items),
            "confidence": next(name for limit, name in CONFIDENCE_LEVELS if typical >= limit),
            "freshness": newest["level"], "newest_age_hours": newest["age_hours"],
            **shading_rule(items, level),
        })
    rows.sort(key=lambda r: (-r["activity"], r["category"]))
    return rows


def trend(current: int, previous: int, comparable: bool, reason: str = "") -> Dict[str, Any]:
    """Change against the previous period of the same length, if both were covered."""
    if not comparable:
        return {"direction": "UNKNOWN", "previous": None, "reason": reason or "The previous period was not covered."}
    # Counts this small move by chance: a change needs about two standard deviations
    noise = 2.0 * math.sqrt(max(1, current + previous))
    direction = "STABLE" if abs(current - previous) <= noise else "RISING" if current > previous else "FALLING"
    return {"direction": direction, "previous": previous, "change": current - previous,
            "reason": f"{current} now, {previous} before. Differences up to {noise:.0f} are treated as chance."}


BREAKING_HOURS = 6


def breaking(event: Dict[str, Any], at: datetime.datetime) -> str:
    """CONFIRMED, DEVELOPING or an empty string.

    A new report counts as confirmed once two original sources carry it, or when the agency that
    measures such events rates it severe. A severe report from one other source is only developing.
    """
    age = (at - parse_time(event["known_at"])).total_seconds() / 3600
    if not 0 <= age <= BREAKING_HOURS or (at - parse_time(event["event_time"])).total_seconds() > 48 * 3600:
        return ""
    proof = event["confidence"]
    if proof["contradicting_sources"]:
        return "DEVELOPING" if event["severity"] >= 0.6 else ""
    official = any(e["reliability"] == "A" and e["stance"] == "SUPPORTS" for e in event["evidence"])
    if (proof["independent_sources"] >= 2 and event["severity"] >= 0.4) or (official and event["severity"] >= 0.7):
        return "CONFIRMED"
    return "DEVELOPING" if event["severity"] >= 0.7 else ""
