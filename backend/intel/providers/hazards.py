"""backend/intel/providers/hazards.py - Natural hazards: USGS, NASA EONET, GDACS and the US National Weather Service."""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional

from backend.intel.geography import geography
from backend.intel.model import Evidence, IntelEvent, parse_time, utcnow
from backend.intel.providers.base import Provider


def _scaled(value: float, low: float, high: float) -> float:
    return max(0.0, min(1.0, (value - low) / (high - low)))


class UsgsEarthquakes(Provider):
    id = "usgs"
    name = "USGS earthquakes"
    categories = ("GEOLOGICAL",)
    reliability = "A"
    interval_minutes = 10
    covers_days = 7
    global_coverage = True
    coverage = "Magnitude 4.5 and above worldwide for the past seven days. Smaller earthquakes are not listed."
    licence = "US public domain"
    homepage = "https://earthquake.usgs.gov/earthquakes/feed/"
    url = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_week.geojson"

    def fetch(self) -> List[Any]:
        return self.get_json(self.url)["features"]

    def parse(self, record: Dict[str, Any], now: datetime.datetime) -> Optional[IntelEvent]:
        props = record["properties"]
        if props.get("type") not in (None, "earthquake") or props.get("status") == "deleted":
            return None
        lon, lat, depth = (list(record["geometry"]["coordinates"]) + [None])[:3]
        magnitude, when = float(props["mag"]), parse_time(props["time"])
        # PAGER rates the expected impact. Without it, magnitude is all there is.
        alert = {"green": 0.25, "yellow": 0.5, "orange": 0.75, "red": 1.0}.get(props.get("alert") or "")
        severity = max(alert or 0.0, _scaled(magnitude, 4.0, 8.0))
        basis = f"Magnitude {magnitude:.1f} on a scale from 4.0 to 8.0" + (f"; PAGER impact alert: {props['alert']}" if alert else "; no PAGER impact alert")
        updated = parse_time(props.get("updated"))
        return IntelEvent(
            provider=self.id, native_id=str(record["id"]), category="GEOLOGICAL", event_type="EARTHQUAKE",
            title=props.get("title") or f"M {magnitude} earthquake", event_time=when, updated_at=updated,
            lat=float(lat), lon=float(lon), precision="EXACT", place=props.get("place") or "",
            severity=severity, severity_basis=basis, status="ENDED", url=props.get("url") or "",
            measures={"magnitude": magnitude, "depth_km": depth, "felt_reports": props.get("felt"),
                      "tsunami_flag": bool(props.get("tsunami")), "review": props.get("status")},
            evidence=[Evidence("USGS", "usgs", "A", props.get("url") or "", props.get("title") or "", when)],
        )


EONET_TYPES = {
    "wildfires": ("ENVIRONMENT", "WILDFIRE"), "severeStorms": ("WEATHER", "STORM"), "floods": ("WEATHER", "FLOOD"),
    "volcanoes": ("GEOLOGICAL", "VOLCANO"), "earthquakes": ("GEOLOGICAL", "EARTHQUAKE"), "landslides": ("GEOLOGICAL", "LANDSLIDE"),
    "drought": ("ENVIRONMENT", "DROUGHT"), "dustHaze": ("ENVIRONMENT", "DUST"), "snow": ("WEATHER", "SNOW"),
    "tempExtremes": ("WEATHER", "TEMPERATURE"), "waterColor": None, "seaLakeIce": None, "manmade": ("INFRASTRUCTURE", "INDUSTRIAL"),
}


class NasaEonet(Provider):
    id = "eonet"
    name = "NASA EONET"
    categories = ("ENVIRONMENT", "WEATHER", "GEOLOGICAL")
    reliability = "A"
    interval_minutes = 30
    covers_days = 14
    delay_days = 5
    coverage = "Curated natural events, listed about five days late. Not complete: many small fires and floods are missing, and US wildfires are over-represented."
    licence = "NASA open data"
    homepage = "https://eonet.gsfc.nasa.gov/"
    url = "https://eonet.gsfc.nasa.gov/api/v3/events?status=all&days=14&limit=800"

    def fetch(self) -> List[Any]:
        return self.get_json(self.url, timeout=45.0)["events"]

    def parse(self, record: Dict[str, Any], now: datetime.datetime) -> Optional[IntelEvent]:
        kind = next((EONET_TYPES[c["id"]] for c in record["categories"] if EONET_TYPES.get(c["id"])), None)
        geometry = [g for g in record["geometry"] if g.get("coordinates")]
        if not kind or not geometry:
            return None
        first, last = geometry[0], geometry[-1]
        footprint, precision = None, "EXACT"
        if last["type"] == "Point":
            lon, lat = last["coordinates"][:2]
        else:
            ring = last["coordinates"][0]
            lon, lat = sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)
            footprint, precision = {"type": last["type"], "coordinates": last["coordinates"]}, "AREA"
        value, unit = last.get("magnitudeValue"), (last.get("magnitudeUnit") or "").lower()
        severity, basis = 0.3, "EONET lists the event without a size, so it gets the lowest listed level"
        if value and unit == "kts":
            severity, basis = _scaled(value, 20, 140), f"Wind speed {value:g} kt on a scale from 20 to 140"
        elif value and unit == "acres":
            severity, basis = max(0.15, _scaled(value, 0, 100_000)), f"Burned area {value:,.0f} acres on a scale up to 100,000"
        closed = parse_time(record.get("closed"))
        start, latest = parse_time(first["date"]), parse_time(last["date"])
        source = (record.get("sources") or [{}])[0]
        link = source.get("url") or record.get("link") or ""
        upstream = source.get("id") or "EONET"
        return IntelEvent(
            provider=self.id, native_id=str(record["id"]), category=kind[0], event_type=kind[1], title=record["title"],
            summary=record.get("description") or "", event_time=start, updated_at=latest,
            ends_at=closed, status="ENDED" if closed else "ONGOING", lat=float(lat), lon=float(lon), geometry=footprint,
            precision=precision, severity=severity, severity_basis=basis, url=link,
            measures={k: v for k, v in {"size": value, "unit": last.get("magnitudeUnit"), "positions": len(geometry)}.items() if v},
            # EONET passes on reports of other agencies, so the agency is the original source
            evidence=[Evidence(f"NASA EONET ({upstream})", upstream.lower(), "A", link, record["title"])],
        )


GDACS_TYPES = {
    "EQ": ("GEOLOGICAL", "EARTHQUAKE"), "TC": ("WEATHER", "STORM"), "FL": ("WEATHER", "FLOOD"),
    "VO": ("GEOLOGICAL", "VOLCANO"), "DR": ("ENVIRONMENT", "DROUGHT"), "WF": ("ENVIRONMENT", "WILDFIRE"),
}


def _gdacs_id(feature: Dict[str, Any]) -> tuple:
    props = feature.get("properties") or {}
    return props.get("eventtype"), str(props.get("eventid"))


class Gdacs(Provider):
    id = "gdacs"
    name = "GDACS disaster alerts"
    categories = ("GEOLOGICAL", "WEATHER", "ENVIRONMENT")
    reliability = "A"
    interval_minutes = 20
    covers_days = LISTED_DAYS = 4.0
    global_coverage = True
    coverage = ("Worldwide alerts scored by expected humanitarian impact: the 100 most recent of the last 4 days, plus the site's search list, which "
                "holds more hazard types. On busy days minor alerts can be missing. Automatic, so first alerts are often revised.")
    licence = "Free use with attribution to GDACS (EC and UN)"
    homepage = "https://www.gdacs.org/"
    base = "https://www.gdacs.org/gdacsapi/api/events/geteventlist/"
    recent_url = base + "EVENTS4APP"
    search_url = base + "SEARCH?eventlist=EQ;TC;FL;VO;WF;DR"
    FULL = 100  # the documented most that one answer holds

    def fetch(self) -> List[Any]:
        """Reads two lists. The recent one knows what is still going on, but many small fires can push other hazards out of it.

        The search list brings those back. Where both have an event, the recent list counts.
        """
        recent, search = self._points(self.recent_url), self._points(self.search_url)
        self.covers_days = self._reach(recent)
        known = {_gdacs_id(f) for f in recent}
        return recent + [f for f in search if _gdacs_id(f) not in known]

    def _points(self, url: str) -> List[Any]:
        # An event can have several features (point, track, affected area). The points carry the facts.
        return [f for f in self.get_json(url, timeout=45.0)["features"] if (f.get("geometry") or {}).get("type") == "Point"]

    def _reach(self, recent: List[Any]) -> float:
        """A full list is sorted by end date and cut off, so it is only complete back to the oldest end date in it."""
        if len(recent) < self.FULL:
            return self.LISTED_DAYS
        ends = [end for f in recent if (end := parse_time((f.get("properties") or {}).get("todate")))]
        return min(self.LISTED_DAYS, max(0.0, (utcnow() - min(ends)).total_seconds() / 86400)) if ends else 0.0

    def parse(self, record: Dict[str, Any], now: datetime.datetime) -> Optional[IntelEvent]:
        props = record["properties"]
        kind = GDACS_TYPES.get(props["eventtype"])
        if not kind:
            return None
        lon, lat = record["geometry"]["coordinates"][:2]
        alert = str(props.get("alertlevel") or "").lower()
        severity = {"green": 0.2, "orange": 0.6, "red": 0.9}[alert]
        start, end = parse_time(props["fromdate"]), parse_time(props.get("todate"))
        current = str(props.get("iscurrent", "")).lower() == "true" and kind[1] != "EARTHQUAKE"
        codes = [geography.by_iso3(c.get("iso3") or "") for c in props.get("affectedcountries") or []]
        countries = list(dict.fromkeys(c for c in codes if c))
        url = props.get("url")
        link = url.get("report", "") if isinstance(url, dict) else url or ""
        title = props.get("name") or props.get("description") or props["eventtype"]
        size = props.get("severitydata") or {}
        published = parse_time(props.get("datemodified")) or start
        return IntelEvent(
            provider=self.id, native_id=f"{props['eventtype']}-{props['eventid']}", category=kind[0], event_type=kind[1],
            title=title, summary=props.get("htmldescription") or props.get("description") or "", event_time=start, updated_at=published,
            ends_at=None if current else end, status="ONGOING" if current else "ENDED", lat=float(lat), lon=float(lon),
            precision="EXACT", countries=countries, severity=severity,
            severity_basis=f"GDACS {alert} alert: expected humanitarian impact" + (f"; {size['severitytext']}" if size.get("severitytext") else ""),
            measures={k: v for k, v in {"alert": alert, "glide": props.get("glide"), "size": size.get("severity"),
                                        "magnitude": size.get("severity") if props["eventtype"] == "EQ" else None}.items() if v},
            # Earthquake alerts are computed from USGS data, so they are not a second source for the event itself
            evidence=[Evidence("GDACS", "usgs" if props["eventtype"] == "EQ" else "gdacs", "A", link, title, start)],
            url=link,
        )


class UsWeatherAlerts(Provider):
    id = "nws"
    name = "US National Weather Service"
    categories = ("WEATHER",)
    reliability = "A"
    interval_minutes = 10
    coverage = "United States and its waters only. Severe and extreme alerts."
    licence = "US public domain"
    homepage = "https://www.weather.gov/documentation/services-web-api"
    url = "https://api.weather.gov/alerts/active?status=actual&message_type=alert,update&severity=Severe,Extreme"

    def fetch(self) -> List[Any]:
        # Alerts without their own outline refer to forecast zones. They are left out rather than placed by guess.
        return [f for f in self.get_json(self.url, headers={"Accept": "application/geo+json"})["features"] if f.get("geometry")]

    def parse(self, record: Dict[str, Any], now: datetime.datetime) -> Optional[IntelEvent]:
        props, geometry = record["properties"], record["geometry"]
        ring = geometry["coordinates"][0] if geometry["type"] == "Polygon" else geometry["coordinates"][0][0]
        lon, lat = sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)
        sent = parse_time(props["sent"])
        starts = parse_time(props.get("onset") or props.get("effective")) or sent
        severity = {"Extreme": 0.85, "Severe": 0.6}[props["severity"]]
        event = props["event"]
        kind = "FLOOD" if "flood" in event.lower() else "STORM"
        reference = props.get("web") or f"https://api.weather.gov/alerts/{props['id']}"
        return IntelEvent(
            provider=self.id, native_id=props["id"].rsplit(":", 1)[-1] if props["id"].count(":") > 6 else props["id"],
            category="WEATHER", event_type=kind, title=f"{event}: {props.get('areaDesc', '')}"[:280],
            summary=props.get("headline") or "", event_time=min(starts, sent), published_at=sent,
            ends_at=parse_time(props.get("ends") or props.get("expires")), status="ENDED" if (parse_time(props.get("ends") or props.get("expires")) or now) < now else "ONGOING",
            updated_at=sent, lat=lat, lon=lon, geometry={"type": geometry["type"], "coordinates": geometry["coordinates"]},
            precision="AREA", severity=severity, severity_basis=f"NWS severity: {props['severity']}, certainty: {props.get('certainty', 'not stated')}",
            measures={"urgency": props.get("urgency"), "certainty": props.get("certainty")}, url=reference,
            evidence=[Evidence("US National Weather Service", "nws", "A", reference, event, sent)],
        )
