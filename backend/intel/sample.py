"""backend/intel/sample.py - An invented dataset for trying out the interface.

It lives in its own temporary database and is never stored with, or counted among, real data.
Every title starts with "Sample:" and every link points to example.org.
"""

from __future__ import annotations

import datetime
import random
from typing import Any, Dict, List, Tuple

from backend.core.database import DatabaseManager
from backend.intel.claims import ClaimDesk
from backend.intel.model import Evidence, IntelEvent
from backend.intel.news import NewsDesk
from backend.intel.store import IntelStore

# category, event type, violence, title, severity, how many, places
Place = Tuple[str, float, float]
SETS: List[Tuple[str, str, str, str, float, int, List[Place]]] = [
    ("CONFLICT", "ARMED_CLASH", "REPORTED", "Fighting reported", 0.65, 46, [("Kharkiv", 49.99, 36.23), ("Donetsk", 48.02, 37.80), ("Zaporizhzhia", 47.84, 35.14), ("Kherson", 46.64, 32.62), ("Sumy", 50.91, 34.80)]),
    ("CONFLICT", "AIR_STRIKE", "REPORTED", "Air strike reported", 0.75, 22, [("Khartoum", 15.50, 32.56), ("El Fasher", 13.63, 25.35), ("Port Sudan", 19.62, 37.22), ("Nyala", 12.05, 24.88)]),
    ("CONFLICT", "ARMED_CLASH", "REPORTED", "Fighting reported", 0.6, 1, [("Goma", -1.68, 29.22)]),
    ("UNREST", "DEMONSTRATION", "NONE_REPORTED", "Peaceful demonstration", 0.25, 24, [("Paris", 48.86, 2.35), ("Lyon", 45.76, 4.84), ("Marseille", 43.30, 5.37), ("Toulouse", 43.60, 1.44)]),
    ("UNREST", "RIOT", "REPORTED", "Violent protest", 0.6, 9, [("Nairobi", -1.29, 36.82), ("Mombasa", -4.04, 39.67), ("Kisumu", -0.09, 34.77), ("Nakuru", -0.30, 36.08)]),
    ("UNREST", "DEMONSTRATION", "NONE_REPORTED", "Peaceful demonstration", 0.25, 3, [("Mumbai", 19.08, 72.88)]),
    ("POLITICAL", "EMERGENCY_RULE", "NOT_APPLICABLE", "Emergency powers extended", 0.6, 4, [("Lima", -12.05, -77.04), ("Arequipa", -16.41, -71.54), ("Cusco", -13.53, -71.97)]),
    ("WEATHER", "FLOOD", "NOT_APPLICABLE", "River flooding", 0.6, 9, [("Dhaka", 23.81, 90.41), ("Sylhet", 24.89, 91.87), ("Khulna", 22.85, 89.54), ("Rangpur", 25.75, 89.25)]),
    ("WEATHER", "FLOOD", "NOT_APPLICABLE", "Urban flooding", 0.45, 5, [("Pune", 18.52, 73.86), ("Nagpur", 21.15, 79.09), ("Nashik", 20.00, 73.79)]),
    ("WEATHER", "STORM", "NOT_APPLICABLE", "Severe storm", 0.7, 6, [("Miami", 25.76, -80.19), ("New Orleans", 29.95, -90.07), ("Houston", 29.76, -95.37), ("Tampa", 27.95, -82.46)]),
    ("GEOLOGICAL", "EARTHQUAKE", "NOT_APPLICABLE", "Earthquake", 0.4, 18, [("off Honshu", 38.30, 142.40), ("Sumatra", -0.95, 99.80), ("Santiago", -33.10, -71.60), ("Mindanao", 6.50, 126.40), ("Crete", 35.10, 25.20), ("Anchorage", 61.20, -150.00)]),
    ("CONNECTIVITY", "OUTAGE", "NOT_APPLICABLE", "Internet outage signal", 0.6, 3, [("Iran", 32.43, 53.69)]),
    ("CONNECTIVITY", "OUTAGE", "NOT_APPLICABLE", "Internet outage signal", 0.45, 2, [("Syria", 34.80, 38.99)]),
    ("ENVIRONMENT", "WILDFIRE", "NOT_APPLICABLE", "Wildfire", 0.5, 20, [("Fresno", 36.75, -119.77), ("Redding", 40.59, -122.39), ("Alice Springs", -23.70, 133.88), ("Bendigo", -36.76, 144.28), ("Cuiabá", -15.60, -56.10), ("Porto Velho", -8.76, -63.90)]),
    ("INFRASTRUCTURE", "PORT_CLOSURE", "NOT_APPLICABLE", "Port operations suspended", 0.55, 4, [("Suez", 29.97, 32.55), ("Aden", 12.79, 45.03), ("Rotterdam", 51.92, 4.48)]),
    ("HUMANITARIAN", "OUTBREAK", "NOT_APPLICABLE", "Cholera outbreak", 0.6, 6, [("Lilongwe", -13.96, 33.77), ("Harare", -17.83, 31.05), ("Beira", -19.84, 34.84), ("Lusaka", -15.39, 28.32)]),
]
OUTLETS = [("Sample wire A", "sample-wire-a", "B"), ("Sample wire B", "sample-wire-b", "B"), ("Sample daily C", "sample-daily-c", "C"), ("Sample agency D", "sample-agency-d", "A")]
CLAIM_STARTS = ["A video shows", "Officials admitted", "A leaked letter proves", "Doctors confirmed"]
CLAIM_ENDS = ["a bridge collapsing during the recent flood", "banks closing for two weeks from Monday", "poisoned tap water across the capital", "troops crossing the northern border overnight",
              "voting machines switched off in ten districts", "a ban on cash payments next month", "schools selling private phone records"]


def build_sample(database: DatabaseManager, now: datetime.datetime) -> None:
    rng, day = random.Random(7), datetime.timedelta(days=1)
    store, news, claims = IntelStore(database), NewsDesk(database), ClaimDesk(database)
    events = []
    for index, (category, kind, violence, title, severity, count, places) in enumerate(SETS):
        for n in range(count):
            place, lat, lon = places[n % len(places)]
            # Two thirds fall in the last week, so a comparison with the week before has something to show
            when = now - day * (rng.uniform(0.05, 7) if n % 3 else rng.uniform(7, 14))
            if n == 2 and severity >= 0.6:
                when = now - datetime.timedelta(hours=rng.uniform(1, 5))  # something recent to show
            wide = category == "CONNECTIVITY"
            jitter = 0.0 if wide else 0.5
            magnitude = round(rng.uniform(4.5, 6.6), 1) if kind == "EARTHQUAKE" else None
            level = max(0.1, min(1.0, severity + rng.uniform(-0.15, 0.2)))
            picked = rng.sample(OUTLETS, rng.choice([1, 1, 2, 3]))
            proof = [Evidence(name, lineage, grade, f"https://example.org/sample/{index}-{n}/{lineage}", f"Sample: {title}, {place}", when + datetime.timedelta(minutes=20 * i))
                     for i, (name, lineage, grade) in enumerate(picked)]
            if n % 11 == 5:
                proof.append(Evidence("Sample ministry E", "sample-ministry-e", "C", f"https://example.org/sample/{index}-{n}/denial", "Sample: Official statement disputes the report", when + datetime.timedelta(hours=2), "CONTRADICTS"))
            ongoing = kind in ("FLOOD", "WILDFIRE", "OUTAGE", "OUTBREAK", "PORT_CLOSURE") and n % 2 == 0
            events.append(IntelEvent(
                provider="sample", native_id=f"{index}-{n}", category=category, event_type=kind, violence=violence,
                title=f"Sample: {'M ' + str(magnitude) + ' ' if magnitude else ''}{title.lower() if magnitude else title}, {place}",
                summary="Invented record for trying out the interface. It describes nothing that happened.", event_time=when, published_at=when,
                updated_at=now - datetime.timedelta(hours=1) if ongoing else when, status="ONGOING" if ongoing else "ENDED",
                lat=lat + rng.uniform(-jitter, jitter), lon=lon + rng.uniform(-jitter, jitter), place=place, precision="COUNTRY" if wide else "CITY", region_wide=wide,
                severity=level, severity_basis="Invented value", measures={"magnitude": magnitude} if magnitude else {}, evidence=proof))
    store.ingest(events, now)

    articles: List[Dict[str, Any]] = []
    for n, (headline, country) in enumerate([("River levels keep rising after a week of rain", "Bangladesh"), ("Talks resume on ceasefire terms", "Sudan"), ("Port reopens after three days", "Egypt"),
                                             ("Officials extend emergency powers", "Peru"), ("Thousands march over pension plans", "France")]):
        base = now - datetime.timedelta(hours=3 + 9 * n)
        text = f"Sample: {headline} in {country}. Invented article for trying out the interface, issued at checkpoint {n}."
        for i, (name, lineage, _) in enumerate(OUTLETS[: 2 + n % 3]):
            articles.append({"url": f"https://example.org/sample/news/{n}/{lineage}", "source_id": lineage, "source_name": name, "language": "en", "kind": "NEWS",
                             "title": f"Sample: {headline} in {country}" + (" as aid arrives" if i == 1 else ""), "credit": "",
                             "summary": text if i != 1 else f"Sample: Local crews describe {headline.lower()} across {country}, with separate interviews and figures.",
                             "published_at": base + datetime.timedelta(minutes=25 * i)})
    news.ingest(articles, now)

    checks = []
    for n in range(26):
        # About two checks a month before, then a rise in the last four weeks
        when = now - day * (rng.uniform(1, 26) if n < 13 else rng.uniform(29, 190))
        site = f"checker-{'abc'[n % 3]}.example.org"
        checks.append({"text": f"Sample: {CLAIM_STARTS[n % 4]} {CLAIM_ENDS[n % 7]}", "claimant": "Sample social media posts", "claim_date": (when - day * 2).isoformat(), "language": "en",
                       "reviews": [{"publisher": f"Sample checker {'ABC'[n % 3]}", "publisher_site": site, "url": f"https://{site}/sample/{n}", "title": f"Sample: Fact-check {n + 1}",
                                    "rating_text": "Misleading" if n % 5 == 0 else "False", "review_date": when.isoformat(), "language": "en"}]})
    checks.append({"text": "Sample: a dam will be opened tomorrow without warning", "claimant": "Sample messaging group", "claim_date": (now - day * 3).isoformat(), "language": "en",
                   "reviews": [{"publisher": "Sample checker A", "publisher_site": "checker-a.example.org", "url": "https://checker-a.example.org/sample/dam", "title": "Sample: Dam claim", "rating_text": "False", "review_date": (now - day * 2).isoformat()},
                               {"publisher": "Sample checker B", "publisher_site": "checker-b.example.org", "url": "https://checker-b.example.org/sample/dam", "title": "Sample: Dam claim", "rating_text": "True", "review_date": (now - day).isoformat()}]})
    for n in range(70):
        # Checks without any known region show how busy the fact-checkers were. They colour nothing.
        when, site = now - day * (n * 196 / 70 + 0.5), f"checker-{'abc'[n % 3]}.example.org"
        checks.append({"text": f"Sample: general claim {n + 1} on subject {n + 1} by group {n + 1} about product {n + 1}", "claimant": "Sample website", "claim_date": None, "language": "en",
                       "reviews": [{"publisher": f"Sample checker {'ABC'[n % 3]}", "publisher_site": site, "url": f"https://{site}/sample/general/{n}", "title": f"Sample: General check {n + 1}",
                                    "rating_text": ["False", "True", "Misleading", "Unproven"][n % 4], "review_date": when.isoformat(), "language": "en"}]})
    claims.ingest(checks, now)
    for claim in claims.list(at=now, limit=200):
        if "general claim" in claim["text"]:
            continue
        claims.set_region(claim["claim_id"], "BR", "CIRCULATION", "Sample: invented circulation record", "https://example.org/sample/circulation", now - day * 200)
    # Quiet areas in the sample are covered, so the interface can show the difference to missing coverage
    for provider in ("usgs", "eonet", "gdacs", "gdelt", "ioda", "who_don", "google_factcheck", "feed:un_news"):
        store.record_run(provider, now, "OK", {}, 0, now - day * 200)
