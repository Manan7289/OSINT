"""Which machine-read reports count as events. The addresses are real ones from GDELT, December 2026."""

from __future__ import annotations

import datetime

import pytest

from backend.core.database import DatabaseManager
from backend.intel import exports, personal
from backend.intel.claims import ClaimDesk
from backend.intel.leads import countries_named, headline, names_event
from backend.intel.model import Evidence, IntelEvent, to_iso, utcnow
from backend.intel.news import NewsDesk
from backend.intel.pipeline import IntelPipeline
from backend.intel.service import Dataset
from backend.intel.store import IntelStore

NOW = utcnow().replace(microsecond=0)
HOUR = datetime.timedelta(hours=1)
CRASH = "https://cphpost.dk/2026-12-26/news/round-up/tesla-with-7-teens-crashes-into-house-in-naestved/"
FILM = "https://www.aceshowbiz.com/news/view/00264291.html"
MISSILES = "https://www.dailyadvertiser.com.au/story/9414108/one-dead-as-kyiv-hit-by-missiles-after-xmas-ceasefire/"
BLAST = "https://example.org/world/suicide-bomber-kills-at-least-27-in-northwest-pakistan"
WHERE = {"DK": ("Copenhagen, K\u00f8avn*, Denmark", 55.68, 12.57), "NL": ("Amsterdam, Noord-Holland, Netherlands", 52.37, 4.9), "UA": ("Kyiv, Kyyiv, Misto, Ukraine", 50.43, 30.52),
         "PK": ("Peshawar, North-West Frontier, Pakistan", 34.01, 71.58), "AF": ("Kabul, Kabol, Afghanistan", 34.52, 69.18), "IN": ("Delhi, Delhi, India", 28.61, 77.21)}


def report(country, *urls, category="CONFLICT", event_type="ARMED_CLASH", label="Fighting", provider="gdelt", ago=8, native=None, **extra):
    place, lat, lon = WHERE[country]
    when = NOW - ago * HOUR
    lineage = "gdelt" if provider == "gdelt" else provider
    fields = dict(provider=provider, native_id=native or f"{country}-{event_type}", category=category, event_type=event_type, title=f"{label} reported: {place}", event_time=when, published_at=when, updated_at=when,
                  status="ENDED", lat=lat, lon=lon, precision="CITY", place=place, severity=0.65, severity_basis="test", violence="REPORTED", evidence=[Evidence("example.org", lineage, "C", u, "", when) for u in urls])
    return IntelEvent(**{**fields, **extra})


@pytest.fixture
def data(tmp_path):
    database = DatabaseManager(tmp_path / "e.db")
    store = IntelStore(database)
    return Dataset("live", store, NewsDesk(database), ClaimDesk(database), IntelPipeline(database, store))


def test_the_two_reported_cases_count_nowhere_and_stay_stored(data):
    personal.save_watchlist(data.store.db, "All", {"categories": [], "regions": []})
    created = data.store.ingest([report("DK", CRASH), report("NL", FILM), report("UA", MISSILES)], NOW)["created"]
    view = data.events(None, 72)
    assert [e["country"] for e in view["events"]] == ["UA"]
    assert view["leads"] == {"total": 2, "by_category": {"CONFLICT": 2}}
    assert [r["id"] for r in data.regions(None, 72)["regions"]] == ["UA"]
    briefing = data.briefing(None, 72)
    assert briefing["totals"]["events"] == 1 and {e["country"] for e in briefing["key_events"]} == {"UA"} and briefing["leads"] == 2
    assert exports.briefing_pdf(briefing).startswith(b"%PDF")
    assert [a["title"] for a in personal.evaluate_watchlists(data.store.db, data.store, created)] == ["Fighting reported: Kyiv, Kyyiv, Misto, Ukraine"]
    assert sum(data.timeline(None, 72)["series"]["CONFLICT"]) == 1
    # Nothing is deleted. The report can be opened and says why it does not count.
    assert data.store.count() == 3
    leads = {e["country"]: e for e in data.leads(None, 72)["leads"]}
    assert leads["DK"]["title"] == "Fighting reported: Copenhagen, Denmark"  # without the part that is damaged in GDELT's file
    assert "names armed conflict" in leads["DK"]["check"]["text"] and "no headline" in leads["NL"]["check"]["text"]
    opened = data.event("gdelt:DK-ARMED_CLASH")
    assert opened["lead"] and opened["check"]["rule"] == "KIND" and not opened["breaking"]
    region = data.region("DK", None, 72)
    assert (region["event_total"], region["categories"], region["leads"]) == (0, [], 1)


def test_a_well_supported_report_still_counts(data):
    data.store.ingest([report("PK", CRASH, BLAST)], NOW)
    opened = data.event("gdelt:PK-ARMED_CLASH")
    assert not opened["lead"] and "suicide bomber kills at least 27" in opened["check"]["text"]


def test_a_report_in_the_wrong_country_does_not_count(data):
    data.store.ingest([report("AF", BLAST)], NOW)
    assert data.events(None, 72)["total"] == 0
    check = data.event("gdelt:AF-ARMED_CLASH")["check"]
    assert check["rule"] == "PLACE" and "Pakistan" in check["text"]


def test_other_evidence_turns_a_lead_into_an_event(data):
    data.store.ingest([report("NL", FILM), report("IN", FILM, provider="gdelt")], NOW)
    assert data.events(None, 72)["total"] == 0
    # Evidence added by hand
    data.store.ingest([report("NL", FILM, evidence=[Evidence("example.org", "gdelt", "C", FILM, "", NOW - HOUR), Evidence("Reporter", "reporter", "B", "https://example.org/r", "", NOW - HOUR)])], NOW)
    # The same event in another source
    data.store.ingest([report("IN", "https://acled.example/1", provider="acled")], NOW)
    view = data.events(None, 72)
    assert {e["country"] for e in view["events"]} == {"NL", "IN"} and view["leads"]["total"] == 0
    assert data.event("gdelt:NL-ARMED_CLASH")["check"]["rule"] == data.event("gdelt:IN-ARMED_CLASH")["check"]["rule"] == "CONFIRMED"


def test_a_fitting_article_that_came_later_does_not_change_a_replay(data):
    data.store.ingest([report("PK", CRASH, ago=30)], NOW - 30 * HOUR)
    later = report("PK", CRASH, ago=30)
    later.evidence.append(Evidence("example.org", "gdelt", "C", BLAST, "", NOW - 2 * HOUR))
    data.store.ingest([later], NOW)
    assert data.events(NOW - 10 * HOUR, 72)["total"] == 0 and data.events(None, 72)["total"] == 1


def test_alerts_sent_before_the_rule_are_no_longer_listed(data):
    database = data.store.db
    saved = personal.save_watchlist(database, "All", {"categories": [], "regions": []})
    data.store.ingest([report("DK", CRASH), report("UA", MISSILES)], NOW)
    with database.get_connection() as conn:
        for name in ("DK", "UA"):
            conn.execute("INSERT INTO intel_notifications (watchlist_id, event_id, created_at) VALUES (?, ?, ?);", (saved["watchlist_id"], f"gdelt:{name}-ARMED_CLASH", to_iso(NOW)))
    assert [n["event_id"] for n in personal.notifications(database)] == ["gdelt:UA-ARMED_CLASH"]
    assert personal.list_watchlists(database)[0]["unread"] == 1
    with database.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM intel_notifications;").fetchone()[0] == 2


@pytest.mark.parametrize("category,event_type,words,expected", [
    ("CONFLICT", "ARMED_CLASH", "iranian-army-says-it-shot-down-us-drone-near-strait-of-hormuz", True),
    ("CONFLICT", "AIR_STRIKE", "israel-launches-airstrikes-shells-southern-lebanon-despite-withdrawal-deal", True),
    ("CONFLICT", "ARMED_CLASH", "masacre-y-bombardeo-en-la-frontera", True),
    ("CONFLICT", "ARMED_CLASH", "navy-surpasses-200-test-launches-of-trident-ii-missile", False),
    ("CONFLICT", "ARMED_CLASH", "suspect-in-deadly-rv-park-shooting-booked-into-jail", False),
    ("CONFLICT", "ASSASSINATION", "christmas-1945-a-daring-shore-landing-under-cover-of-festivities", False),
    ("CONFLICT", "BOMBING", "2021-lanjhi-ied-blast-case-nia-seizes-arms-ammunition-and-cash", False),
    ("UNREST", "DEMONSTRATION", "thousands-protest-in-santiago-against-anglo-american", True),
    ("UNREST", "DEMONSTRATION", "volkswagen-exports-its-first-china-developed-nev", False),
    ("UNREST", "RIOT", "9-masked-thieves-loot-michigan-store", False),
    ("POLITICAL", "SANCTIONS", "eu-sanctions-russias-starlink-rival", True),
    ("POLITICAL", "SANCTIONS", "spain-to-boycott-eurovision-for-second-straight-year", False),
    ("POLITICAL", "EMERGENCY_RULE", "gov-kemp-declares-state-of-emergency-for-counties-impacted-by-flooding", False),
    ("POLITICAL", "MILITARY_THREAT", "iran-threatens-to-target-us-ai-facilities-if-attacked-again", True),
    ("POLITICAL", "MILITARY_THREAT", "guterres-warns-of-deepening-crisis-amid-drone-attacks", False),
])
def test_what_a_headline_names(category, event_type, words, expected):
    assert names_event(category, event_type, f"https://example.org/2026/12/24/{words}.html", 2026) is expected


def test_the_words_of_an_address():
    assert headline("https://war.example/a/Explosi%C3%B3n-en-Bogot%C3%A1?x=missile") == "a explosion en bogota"
    assert countries_named("https://example.org/finlands-air-force-shoots-down-russian-drone") == {"FI", "RU"}
    assert countries_named("https://example.org/world/12345") == frozenset()
