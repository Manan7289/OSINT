"""backend/intel/providers/human.py - Conflict, unrest, health, relief and connectivity: GDELT, ACLED, WHO, ReliefWeb, IODA."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import re
import urllib.parse
import zipfile
from collections import defaultdict
from typing import Any, Dict, List, Optional

from backend.intel.geography import geography
from backend.intel.model import Evidence, IntelEvent, parse_time, utcnow
from backend.intel.providers.base import Provider, ProviderError

# CAMEO codes that describe something that happened, as opposed to statements about it.
# Code 18 ("assault") is left out except for its armed forms, because news coding fills it with ordinary crime.
CAMEO = {
    "14": ("UNREST", "DEMONSTRATION", "NONE_REPORTED", 0.25, "Demonstration or protest"),
    "145": ("UNREST", "RIOT", "REPORTED", 0.6, "Violent protest or riot"),
    "183": ("CONFLICT", "BOMBING", "REPORTED", 0.7, "Bombing or suicide attack"),
    "185": ("CONFLICT", "ASSASSINATION", "REPORTED", 0.6, "Attempted assassination"),
    "186": ("CONFLICT", "ASSASSINATION", "REPORTED", 0.7, "Assassination"),
    "19": ("CONFLICT", "ARMED_CLASH", "REPORTED", 0.65, "Fighting"),
    "195": ("CONFLICT", "AIR_STRIKE", "REPORTED", 0.75, "Aerial attack"),
    "20": ("CONFLICT", "MASS_VIOLENCE", "REPORTED", 0.95, "Mass violence"),
    "1724": ("POLITICAL", "EMERGENCY_RULE", "NOT_APPLICABLE", 0.7, "State of emergency or martial law"),
    "175": ("POLITICAL", "REPRESSION", "NOT_APPLICABLE", 0.6, "Violent repression reported"),
    "163": ("POLITICAL", "SANCTIONS", "NOT_APPLICABLE", 0.4, "Embargo, boycott or sanctions"),
    "138": ("POLITICAL", "MILITARY_THREAT", "NOT_APPLICABLE", 0.45, "Threat of military force"),
}
GEO_PRECISION = {"1": "COUNTRY", "2": "ADMIN1", "3": "CITY", "4": "CITY", "5": "ADMIN1"}


def cameo_kind(code: str) -> Optional[tuple]:
    return next((CAMEO[code[:n]] for n in (4, 3, 2) if code[:n] in CAMEO), None)


class GdeltEvents(Provider):
    id = "gdelt"
    name = "GDELT 2.0 events"
    categories = ("CONFLICT", "UNREST", "POLITICAL")
    reliability = "C"
    interval_minutes = 15
    coverage = ("Events that software extracted from world news. Media attention is uneven, places and types are often wrong, "
                "and old events reappear. Treat every entry as a lead.")
    licence = "Free for any use with a citation and link to gdeltproject.org"
    homepage = "https://www.gdeltproject.org/"
    base = os.environ.get("LOCALOSINT_GDELT_BASE", "https://storage.googleapis.com/data.gdeltproject.org/gdeltv2")
    MIN_ARTICLES = int(os.environ.get("LOCALOSINT_GDELT_MIN_ARTICLES", "5"))

    def fetch(self) -> List[Any]:
        line = self.get(f"{self.base}/lastupdate.txt").decode("ascii", "replace").splitlines()[0].split()
        if len(line) != 3 or not re.fullmatch(r"\d{14}\.export\.CSV\.zip", line[2].rsplit("/", 1)[-1]):
            raise ProviderError("GDELT's update list has an unexpected format")
        archive = self.get(f"{self.base}/{line[2].rsplit('/', 1)[-1]}", timeout=60.0)
        if hashlib.md5(archive, usedforsecurity=False).hexdigest() != line[1]:
            raise ProviderError("The GDELT file does not match its published checksum")
        return self.rows(archive)

    @staticmethod
    def rows(archive: bytes) -> List[List[str]]:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            entry = bundle.infolist()[0]
            if entry.file_size > 200 * 1024 * 1024:
                raise ProviderError("The GDELT file is implausibly large")
            text = bundle.read(entry).decode("utf-8", "replace")
        return [row for row in csv.reader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE) if row]

    def parse(self, record: List[str], now: datetime.datetime) -> Optional[IntelEvent]:
        if len(record) != 61:
            raise ValueError("expected 61 columns")
        kind = cameo_kind(record[26])
        precision = GEO_PRECISION.get(record[51])
        if not kind or not precision or record[25] != "1" or int(record[33] or 0) < self.MIN_ARTICLES:
            return None
        day = datetime.datetime.strptime(record[1], "%Y%m%d").replace(tzinfo=datetime.timezone.utc)
        added = datetime.datetime.strptime(record[59], "%Y%m%d%H%M%S").replace(tzinfo=datetime.timezone.utc)
        if not datetime.timedelta(0) <= added - day <= datetime.timedelta(days=3):
            return None  # articles about anniversaries and past events
        category, event_type, violence, severity, label = kind
        place, url = record[52], record[60]
        domain = (urllib.parse.urlsplit(url).hostname or "unknown").removeprefix("www.")
        return IntelEvent(
            provider=self.id, native_id=f"{record[1]}-{event_type}-{record[58] or record[52]}"[:120], category=category, event_type=event_type,
            title=f"{label} reported: {place}", event_time=day, published_at=added, updated_at=added, status="ENDED",
            lat=float(record[56]), lon=float(record[57]), precision=precision, place=place, severity=severity,
            severity_basis=f"Fixed level for the event type '{label.lower()}'. GDELT does not report damage or casualties.",
            violence=violence, measures={"articles": int(record[33]), "cameo": record[26]}, url=url,
            # GDELT does not tell copies of one agency text from separate reporting, so everything it reads is one source
            evidence=[Evidence(domain, "gdelt", "C", url, "", added)],
        )

    def combine(self, events: List[IntelEvent]) -> List[IntelEvent]:
        """Joins machine-coded rows with the same day, type and place into one event with several sources."""
        groups: Dict[str, List[IntelEvent]] = defaultdict(list)
        for event in events:
            groups[event.event_id].append(event)
        combined = []
        for members in groups.values():
            lead = max(members, key=lambda e: e.measures["articles"])
            # Later files add sources to the event, not changes. Per-file counts would look like revisions.
            lead.measures, lead.published_at = {"cameo": lead.measures["cameo"]}, None
            lead.evidence = list({(e.lineage, e.url): e for m in members for e in m.evidence}.values())[:40]
            combined.append(lead)
        return combined


class Acled(Provider):
    id = "acled"
    name = "ACLED"
    categories = ("CONFLICT", "UNREST")
    reliability = "B"
    interval_minutes = 720
    covers_days = 30
    delay_days = 7
    coverage = "Researcher-coded conflict and protest events, updated weekly. What an account may read depends on its access level."
    licence = "Account and acceptance of ACLED's terms required. Commercial use and redistribution need a licence."
    homepage = "https://acleddata.com/"
    required_env = ("ACLED_EMAIL", "ACLED_PASSWORD")
    optional = True
    TYPES = {
        "Battles": ("CONFLICT", "ARMED_CLASH", "REPORTED", 0.65), "Explosions/Remote violence": ("CONFLICT", "BOMBING", "REPORTED", 0.7),
        "Violence against civilians": ("CONFLICT", "VIOLENCE_AGAINST_CIVILIANS", "REPORTED", 0.7),
        "Protests": ("UNREST", "DEMONSTRATION", "NONE_REPORTED", 0.25), "Riots": ("UNREST", "RIOT", "REPORTED", 0.55),
    }

    def fetch(self) -> List[Any]:
        form = urllib.parse.urlencode({"username": os.environ["ACLED_EMAIL"], "password": os.environ["ACLED_PASSWORD"],
                                       "grant_type": "password", "client_id": "acled"}).encode()
        token = self.get_json("https://acleddata.com/oauth/token", body=form, headers={"Content-Type": "application/x-www-form-urlencoded"}).get("access_token")
        if not token:
            raise ProviderError("ACLED did not accept the account")
        since = (utcnow() - datetime.timedelta(days=self.covers_days)).strftime("%Y-%m-%d")
        query = urllib.parse.urlencode({"event_date": since, "event_date_where": ">=", "limit": 5000, "_format": "json"})
        answer = self.get_json(f"https://acleddata.com/api/acled/read?{query}", headers={"Authorization": f"Bearer {token}"}, timeout=60.0)
        return answer.get("data") or []

    def parse(self, record: Dict[str, Any], now: datetime.datetime) -> Optional[IntelEvent]:
        kind = self.TYPES.get(record["event_type"])
        if not kind:
            return None
        category, event_type, violence, severity = kind
        if record["event_type"] == "Protests" and record.get("sub_event_type") == "Excessive force against protesters":
            violence, severity = "REPORTED", 0.5
        deaths = int(record.get("fatalities") or 0)
        severity = min(1.0, severity + min(0.3, deaths / 100))
        when, published = parse_time(record["event_date"]), parse_time(record.get("timestamp"))
        if published is None:
            published = when
        sources = [s.strip() for s in str(record.get("source") or "ACLED").split(";") if s.strip()]
        return IntelEvent(
            provider=self.id, native_id=str(record["event_id_cnty"]), category=category, event_type=event_type,
            title=f"{record.get('sub_event_type') or record['event_type']}: {record.get('location') or record.get('admin1')}",
            summary=record.get("notes") or "", event_time=when, published_at=published, updated_at=published, status="ENDED",
            lat=float(record["latitude"]), lon=float(record["longitude"]),
            precision={"1": "EXACT", "2": "CITY", "3": "ADMIN1"}[str(record["geo_precision"])], place=record.get("location") or "",
            severity=severity, severity_basis=f"Level for '{record['event_type']}', raised by {deaths} reported deaths" if deaths else f"Level for '{record['event_type']}'. No deaths reported.",
            violence=violence, measures={"reported_deaths": deaths, "source_scale": record.get("source_scale")},
            evidence=[Evidence(f"{name} (coded by ACLED)", name.lower(), "B", "https://acleddata.com/", record.get("sub_event_type") or "", published) for name in sources[:10]],
        )


class WhoOutbreaks(Provider):
    id = "who_don"
    name = "WHO Disease Outbreak News"
    categories = ("HUMANITARIAN",)
    reliability = "A"
    interval_minutes = 360
    covers_days = 180
    coverage = "Only outbreaks that WHO publishes a notice on. The place is the country named in the title."
    licence = "WHO terms: free non-commercial use with attribution"
    homepage = "https://www.who.int/emergencies/disease-outbreak-news"
    url = "https://www.who.int/api/news/diseaseoutbreaknews?$orderby=PublicationDateAndTime%20desc&$top=60"

    def fetch(self) -> List[Any]:
        return self.get_json(self.url)["value"]

    def parse(self, record: Dict[str, Any], now: datetime.datetime) -> Optional[IntelEvent]:
        title = record.get("OverrideTitle") or record["Title"]
        when = parse_time(record["PublicationDateAndTime"])
        countries = geography.country_in_text(title)
        link = f"https://www.who.int/emergencies/disease-outbreak-news/item/{record['UrlName']}"
        summary = re.sub(r"<[^>]+>", " ", record.get("Summary") or record.get("Overview") or "")
        single = len(countries) == 1
        label = geography.countries[countries[0]].label if single else (None, None)
        return IntelEvent(
            provider=self.id, native_id=str(record.get("DonId") or record["UrlName"]), category="HUMANITARIAN", event_type="OUTBREAK",
            title=title, summary=summary, event_time=when, published_at=when, updated_at=parse_time(record.get("LastModified")) or when,
            country=countries[0] if single else None, countries=countries, precision="COUNTRY" if single else "UNKNOWN",
            lat=label[1], lon=label[0], severity=0.5, severity_basis="Fixed level: WHO published an outbreak notice",
            evidence=[Evidence("World Health Organization", "who", "A", link, title, when)], url=link,
        )


RELIEFWEB_TYPES = {
    "EP": ("HUMANITARIAN", "OUTBREAK"), "CE": ("HUMANITARIAN", "COMPLEX_EMERGENCY"), "FL": ("WEATHER", "FLOOD"), "FF": ("WEATHER", "FLOOD"),
    "TC": ("WEATHER", "STORM"), "ST": ("WEATHER", "STORM"), "EQ": ("GEOLOGICAL", "EARTHQUAKE"), "VO": ("GEOLOGICAL", "VOLCANO"),
    "LS": ("GEOLOGICAL", "LANDSLIDE"), "MS": ("GEOLOGICAL", "LANDSLIDE"), "TS": ("GEOLOGICAL", "TSUNAMI"), "DR": ("ENVIRONMENT", "DROUGHT"),
    "WF": ("ENVIRONMENT", "WILDFIRE"), "FR": ("ENVIRONMENT", "FIRE"), "IN": ("ENVIRONMENT", "INSECTS"), "CW": ("WEATHER", "TEMPERATURE"),
    "HT": ("WEATHER", "TEMPERATURE"), "SS": ("WEATHER", "FLOOD"), "AC": ("INFRASTRUCTURE", "TECHNOLOGICAL"), "OT": ("HUMANITARIAN", "OTHER"),
}


class ReliefWeb(Provider):
    id = "reliefweb"
    name = "ReliefWeb disasters"
    categories = ("HUMANITARIAN", "WEATHER", "GEOLOGICAL", "ENVIRONMENT", "INFRASTRUCTURE")
    reliability = "A"
    interval_minutes = 60
    covers_days = 365
    coverage = "Disasters that UN OCHA's editors opened a page for. Location is the country."
    licence = "Free with attribution. Requires an application name approved by ReliefWeb."
    homepage = "https://apidoc.reliefweb.int/"
    required_env = ("RELIEFWEB_APPNAME",)
    optional = True

    def fetch(self) -> List[Any]:
        name = urllib.parse.quote(os.environ["RELIEFWEB_APPNAME"])
        body = json.dumps({
            "limit": 200, "sort": ["date.event:desc"], "filter": {"field": "status", "value": ["alert", "ongoing"], "operator": "OR"},
            "fields": {"include": ["id", "name", "status", "glide", "primary_country.iso3", "country.iso3", "primary_type.code",
                                   "primary_type.name", "date.event", "date.created", "date.changed", "url", "url_alias"]},
        }).encode()
        return self.get_json(f"https://api.reliefweb.int/v2/disasters?appname={name}", body=body, headers={"Content-Type": "application/json"})["data"]

    def parse(self, record: Dict[str, Any], now: datetime.datetime) -> Optional[IntelEvent]:
        data = record["fields"]
        kind = RELIEFWEB_TYPES.get((data.get("primary_type") or {}).get("code") or "", ("HUMANITARIAN", "OTHER"))
        country = geography.by_iso3((data.get("primary_country") or {}).get("iso3") or "")
        codes = [geography.by_iso3(c.get("iso3") or "") for c in data.get("country") or []]
        started, created = parse_time(data["date"]["event"]), parse_time(data["date"].get("created"))
        label = geography.countries[country].label if country else (None, None)
        link = data.get("url_alias") or data.get("url") or ""
        return IntelEvent(
            provider=self.id, native_id=str(record["id"]), category=kind[0], event_type=kind[1], title=data["name"],
            event_time=started, published_at=created, updated_at=parse_time(data["date"].get("changed")), status="ONGOING",
            country=country, countries=[c for c in codes if c], precision="COUNTRY" if country else "UNKNOWN", lat=label[1], lon=label[0],
            severity=0.65 if data.get("status") == "alert" else 0.5, severity_basis=f"ReliefWeb status: {data.get('status')}",
            measures={"glide": data["glide"]} if data.get("glide") else {},
            evidence=[Evidence("ReliefWeb (UN OCHA)", "reliefweb", "A", link, data["name"], created or started)], url=link,
        )


class IodaOutages(Provider):
    id = "ioda"
    name = "IODA internet outages"
    categories = ("CONNECTIVITY",)
    reliability = "A"
    interval_minutes = 15
    covers_days = 3
    global_coverage = True
    coverage = "Country-wide drops in routing, probing or background traffic. Local, mobile-only and platform blocking is usually invisible."
    licence = "Free for research use with attribution to IODA, Georgia Tech"
    homepage = "https://ioda.inetintel.cc.gatech.edu/"
    base = "https://api.ioda.inetintel.cc.gatech.edu/v2/outages/events"

    def fetch(self) -> List[Any]:
        end = int(utcnow().timestamp())
        query = urllib.parse.urlencode({"from": end - int(self.covers_days * 86400), "until": end, "entityType": "country", "limit": 500})
        return self.get_json(f"{self.base}?{query}", timeout=45.0)["data"]

    def parse(self, record: Dict[str, Any], now: datetime.datetime) -> Optional[IntelEvent]:
        code = str(record["location"]).rsplit("/", 1)[-1].upper()
        region = geography.countries[code]
        start = parse_time(int(record["start"]))
        duration, score = int(record.get("duration") or 0), float(record["score"])
        ends = start + datetime.timedelta(seconds=duration)
        source = str(record.get("datasource") or "combined signals")
        if score < 1000:
            return None  # our own cut-off: short or shallow dips would fill the map
        severity = min(1.0, 0.25 + 0.15 * max(0, len(str(int(score))) - 3))
        ongoing = now - ends < datetime.timedelta(minutes=30)
        return IntelEvent(
            provider=self.id, native_id=f"{code}-{int(record['start'])}-{source}".replace(" ", "_"), category="CONNECTIVITY", event_type="OUTAGE",
            title=f"Internet outage signal: {region.name}", summary=f"IODA detected a drop in {source} lasting {duration // 60} minutes.",
            event_time=start, published_at=start, updated_at=ends if ongoing else None, ends_at=None if ongoing else ends,
            status="ONGOING" if ongoing else "ENDED", country=code, precision="COUNTRY", region_wide=True, lat=region.label[1], lon=region.label[0],
            severity=severity, severity_basis=f"IODA score {score:,.0f}: size of the drop times its duration, on a logarithmic scale",
            measures={"score": score, "duration_minutes": duration // 60, "signal": source}, url=f"https://ioda.inetintel.cc.gatech.edu/country/{code}",
            # Reach and grade are set by outages.judge() when the event is read
            evidence=[Evidence(f"IODA ({source})", f"ioda-{source}", "A", f"https://ioda.inetintel.cc.gatech.edu/country/{code}", "", start)],
        )
