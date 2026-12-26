"""backend/intel/outages.py - What a drop in one of IODA's signals is worth.

IODA watches each country with separate measurements: routing (BGP), active probing and a network
telescope that listens to unsolicited traffic, for some countries also Google's traffic figures.
Its authors describe the telescope as the most variable signal, disturbed by erratic and spoofed
traffic, and treat an outage seen in several signals as much more likely to be genuine. See
docs/METHODOLOGY.md for the sources.

The rule is applied whenever events are read, not when they are stored. So it also holds for
events stored earlier, for a second signal that drops later, and for a replay.
"""

from __future__ import annotations

import datetime
from collections import defaultdict
from typing import Any, Dict, List, Tuple

from backend.intel.model import parse_time

PROVIDER = "ioda"
KINDS = {"bgp": "routing", "ping-slash24": "probing", "merit-nt": "telescope", "ucsd-nt": "telescope"}
NAMES = {"routing": "routing (BGP)", "probing": "active probing", "telescope": "network telescope", "google": "Google traffic"}
# IODA publishes no shortest duration. These limits are our own choice.
SUSTAINED_MINUTES = {"routing": 60, "probing": 60}
SUSTAINED_NOISY_MINUTES = 180  # telescope, Google traffic and anything unknown
TOLERANCE = datetime.timedelta(minutes=10)  # one round of active probing, the coarsest time step


def kind_of(event: Dict[str, Any]) -> str:
    signal = str(event["measures"].get("signal") or "unknown").lower()
    return "google" if signal.startswith("gtr") else KINDS.get(signal, signal)


def _minutes(value: float) -> str:
    return f"{value:.0f} minutes" if value < 120 else f"{value / 60:.0f} hours"


def judge(events: List[Dict[str, Any]], moment: datetime.datetime) -> None:
    """Sets reach, evidence grades and an explanation for every IODA event in the list.

    AGREED: different signals dropped at the same time. They become one event with several sources.
    SUSTAINED: one signal, but long enough. BRIEF: one signal for a short time, which says little.
    """
    countries: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
    for event in events:
        if event["provider"] == PROVIDER:
            countries[event["country"]].append(event)
    for members in countries.values():
        spans = [_span(e, moment) for e in members]
        for group in _overlapping(members, spans):
            _rate([members[i] for i in group], [spans[i] for i in group])


def _span(event: Dict[str, Any], moment: datetime.datetime) -> Tuple[datetime.datetime, datetime.datetime]:
    start = parse_time(event["event_time"])
    return start, max(start, min(moment, start + datetime.timedelta(minutes=event["measures"].get("duration_minutes") or 0)))


def _overlapping(members: List[Dict[str, Any]], spans: List[tuple]) -> List[List[int]]:
    """Groups drops of different signals that overlap in time. Drops of the same signal are never joined directly."""
    parent = list(range(len(members)))

    def root(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    order = sorted(parent, key=lambda i: spans[i][0])
    for position, i in enumerate(order):
        for j in order[position + 1:]:
            if spans[j][0] > spans[i][1] + TOLERANCE:
                break
            if kind_of(members[i]) != kind_of(members[j]):
                parent[root(j)] = root(i)
    groups: Dict[int, List[int]] = defaultdict(list)
    for i in order:
        groups[root(i)].append(i)
    return list(groups.values())


def _rate(group: List[Dict[str, Any]], spans: List[tuple]) -> None:
    from backend.intel.scoring import confidence

    strongest: Dict[str, float] = {}
    longest: Dict[str, float] = {}
    for event, (start, end) in zip(group, spans):
        kind = kind_of(event)
        strongest[kind] = max(strongest.get(kind, 0.0), event["severity"])
        longest[kind] = max(longest.get(kind, 0.0), (end - start).total_seconds() / 60)
    agreed = len(strongest) > 1
    grades = {}
    for kind, minutes in longest.items():
        limit = SUSTAINED_MINUTES.get(kind)
        sustained = minutes >= (limit or SUSTAINED_NOISY_MINUTES)
        grades[kind] = "A" if sustained and limit else "B" if sustained or agreed else "C"
    names = [NAMES.get(kind, kind) for kind in strongest]
    if agreed:
        rule, text = "AGREED", f"{len(names)} separate IODA signals dropped at the same time: {', '.join(names)}."
    else:
        kind, minutes = next(iter(longest.items()))
        limit = SUSTAINED_MINUTES.get(kind, SUSTAINED_NOISY_MINUTES)
        rule = "SUSTAINED" if minutes >= limit else "BRIEF"
        text = (f"One IODA signal, {names[0]}, was down for {_minutes(minutes)}." if rule == "SUSTAINED" else
                f"One IODA signal, {names[0]}, dropped for {_minutes(minutes)} and no other signal confirms it. That is too little to call it a country-wide outage. "
                f"It takes {_minutes(limit)} or a second signal.")
    evidence = {}
    for event in group:
        for item in event["evidence"]:
            if item["lineage"].startswith("ioda-"):
                item = {**item, "lineage": f"ioda-{kind_of(event)}", "reliability": grades[kind_of(event)]}
            evidence[item["evidence_id"]] = item
    shared = min(e["correlation_id"] for e in group)
    for event in group:
        event["region_wide"] = rule != "BRIEF"
        event["evidence"] = list(evidence.values())
        event["confidence"] = confidence(event["evidence"])
        event["correlation_id"] = shared
        event["signals"] = {"rule": rule, "text": text, "weight": round(sum(strongest.values()), 3),
                            # Drops of one signal in one country repeat the same measurement
                            "repeats": "" if agreed else f"{event['country']}:{next(iter(strongest))}"}
