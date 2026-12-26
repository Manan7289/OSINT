"""backend/intel/model.py - Categories, enums and the event record shared by every provider.

Four properties are kept apart on purpose and are never folded into one number:
severity (how bad), confidence (how well evidenced), source reliability (how good each source
usually is) and freshness (how recent).
"""

from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

UTC = datetime.timezone.utc

# colour: default overlay colour. half_life_hours: age at which an event counts half as much.
CATEGORIES: Dict[str, Dict[str, Any]] = {
    "CONFLICT": {"label": "Armed conflict", "colour": "#d60e0c", "half_life_hours": 72,
                 "description": "Reported fighting, shelling, air strikes and other organised violence."},
    "UNREST": {"label": "Civil unrest", "colour": "#ee6c1c", "half_life_hours": 48,
               "description": "Demonstrations, strikes and riots. Peaceful and violent events are kept apart."},
    "MISINFORMATION": {"label": "Misinformation", "colour": "#704ed0", "half_life_hours": 336,
                       "description": "Unusually many claims rated false by independent fact-checkers."},
    "POLITICAL": {"label": "Political instability", "colour": "#fded26", "half_life_hours": 96,
                  "description": "Threats, sanctions, emergency rule and other political pressure."},
    "WEATHER": {"label": "Floods and storms", "colour": "#4698fe", "half_life_hours": 72,
                "description": "Floods, cyclones, severe storms and other extreme weather."},
    "GEOLOGICAL": {"label": "Earthquakes and volcanoes", "colour": "#64e9fa", "half_life_hours": 48,
                   "description": "Earthquakes, volcanic activity, landslides and tsunamis."},
    "CONNECTIVITY": {"label": "Internet disruption", "colour": "#f655bb", "half_life_hours": 24,
                     "description": "Measured drops in internet connectivity."},
    "ENVIRONMENT": {"label": "Wildfires and environment", "colour": "#80624b", "half_life_hours": 96,
                    "description": "Wildfires, drought and other environmental emergencies."},
    "INFRASTRUCTURE": {"label": "Infrastructure and transport", "colour": "#fbaa18", "half_life_hours": 48,
                       "description": "Disrupted transport, energy, navigation signals and supply routes."},
    "HUMANITARIAN": {"label": "Health and humanitarian", "colour": "#379789", "half_life_hours": 336,
                     "description": "Disease outbreaks, displacement, food crises and relief operations."},
}
UNKNOWN_COLOUR = "#7d8590"
# Every pair of these ten colours stays apart under red-green colour blindness (OKLab distance 8.6 or more).

# How exactly the source located the event
PRECISIONS = ("EXACT", "CITY", "ADMIN1", "COUNTRY", "AREA", "UNKNOWN")
POINT_PRECISIONS = ("EXACT", "CITY")  # only these are drawn as a point

VIOLENCE = ("NONE_REPORTED", "REPORTED", "UNKNOWN", "NOT_APPLICABLE")
STANCES = ("SUPPORTS", "CONTRADICTS", "CONTEXT")

# Admiralty reliability of the source itself, independent of any single report
RELIABILITY = {
    "A": "Completely reliable: official instrument network or the measuring agency",
    "B": "Usually reliable: established organisation with editorial or review process",
    "C": "Fairly reliable: machine-coded or lightly reviewed reporting",
    "D": "Not usually reliable",
    "F": "Reliability cannot be judged",
}


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(UTC)


def to_iso(value: datetime.datetime) -> str:
    """UTC with whole seconds. One fixed format, so stored times compare correctly as text."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def parse_time(value: Any, default: Optional[datetime.datetime] = None) -> Optional[datetime.datetime]:
    """Reads ISO 8601, an RFC 822 date, or epoch seconds or milliseconds. Naive times are taken as UTC."""
    if value in (None, ""):
        return default
    try:
        if isinstance(value, datetime.datetime):
            parsed = value
        elif isinstance(value, (int, float)):
            parsed = datetime.datetime.fromtimestamp(value / 1000 if value > 1e11 else value, UTC)
        else:
            text = str(value).strip()
            try:
                parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                from email.utils import parsedate_to_datetime

                parsed = parsedate_to_datetime(text)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return default


def short_hash(*parts: Any) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:20]


@dataclass
class Evidence:
    """One report that an event is based on.

    `lineage` names the original source. Reports that share it count as one source,
    however many outlets republished them.
    """

    source_name: str
    lineage: str
    reliability: str
    url: str = ""
    title: str = ""
    published_at: Optional[datetime.datetime] = None
    stance: str = "SUPPORTS"

    def key(self, event_id: str) -> str:
        return "evd_" + short_hash(event_id, self.lineage, self.url or self.title or self.source_name)


@dataclass
class IntelEvent:
    provider: str
    native_id: str
    category: str
    event_type: str
    title: str
    event_time: datetime.datetime
    precision: str
    severity: float  # 0 to 1
    severity_basis: str
    evidence: List[Evidence]
    summary: str = ""
    lat: Optional[float] = None
    lon: Optional[float] = None
    geometry: Optional[Dict[str, Any]] = None  # Polygon or MultiPolygon footprint, if the source gives one
    country: Optional[str] = None
    admin1: Optional[str] = None
    place: str = ""
    countries: List[str] = field(default_factory=list)  # other affected countries
    published_at: Optional[datetime.datetime] = None
    updated_at: Optional[datetime.datetime] = None
    ends_at: Optional[datetime.datetime] = None
    status: str = "REPORTED"  # REPORTED, ONGOING or ENDED
    violence: str = "NOT_APPLICABLE"
    measures: Dict[str, Any] = field(default_factory=dict)  # documented quantities, e.g. magnitude
    region_wide: bool = False  # the source documents this for the whole country or state, not one place in it
    url: str = ""

    @property
    def event_id(self) -> str:
        return f"{self.provider}:{self.native_id}"

    def validate(self, now: Optional[datetime.datetime] = None) -> None:
        """Raises ValueError for anything that could not be stored or drawn honestly."""
        now = now or utcnow()
        if self.category not in CATEGORIES:
            raise ValueError(f"unknown category {self.category!r}")
        if self.precision not in PRECISIONS:
            raise ValueError(f"unknown precision {self.precision!r}")
        if self.violence not in VIOLENCE:
            raise ValueError(f"unknown violence value {self.violence!r}")
        if not self.native_id or not str(self.title).strip():
            raise ValueError("an event needs an id and a title")
        if not 0.0 <= self.severity <= 1.0:
            raise ValueError("severity is outside 0 to 1")
        if not self.evidence:
            raise ValueError("an event needs evidence")
        for name in ("lat", "lon"):
            value, limit = getattr(self, name), 90 if name == "lat" else 180
            if value is not None and not -limit <= value <= limit:
                raise ValueError(f"{name} is out of range")
        if (self.lat is None) != (self.lon is None):
            raise ValueError("a position needs both coordinates")
        if self.precision in POINT_PRECISIONS and self.lat is None:
            raise ValueError("a point precision needs coordinates")
        if self.event_time.year < 1970 or self.event_time > now + datetime.timedelta(days=2):
            raise ValueError("implausible event time")

    def known_at(self, now: Optional[datetime.datetime] = None) -> datetime.datetime:
        """When this first became public, never before the event itself. Without any date: now."""
        dates = [e.published_at for e in self.evidence if e.published_at]
        if self.published_at:
            dates.append(self.published_at)
        return max(min(dates), self.event_time) if dates else max(now or utcnow(), self.event_time)

    def payload(self) -> Dict[str, Any]:
        """The stored form. Evidence is stored separately."""
        data = asdict(self)
        data.pop("evidence")
        for key, value in data.items():
            if isinstance(value, datetime.datetime):
                data[key] = to_iso(value)
        data["event_id"] = self.event_id
        data["severity"] = round(self.severity, 3)
        data["title"] = " ".join(self.title.split())[:300]
        data["summary"] = " ".join(self.summary.split())[:1200]
        return data


def payload_hash(payload: Dict[str, Any]) -> str:
    """Identifies a change in content. The provider's own update time alone is not a change."""
    content = {k: v for k, v in payload.items() if k != "updated_at"}
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()
