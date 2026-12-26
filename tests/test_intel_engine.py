"""Storage, scoring, news, claims and aggregation of the regional intelligence layer."""

from __future__ import annotations

import datetime
import sqlite3

import pytest

from backend.core.database import DatabaseManager
from backend.core.migrations import BASE_VERSION, MIGRATIONS
from backend.intel import personal
from backend.intel.claims import ClaimDesk, assess_region, classify_rating, combined_verdict
from backend.intel.geography import geography
from backend.intel.model import Evidence, IntelEvent, to_iso, utcnow
from backend.intel.news import NewsDesk, parse_feed
from backend.intel.pipeline import IntelPipeline
from backend.intel.scoring import breaking, confidence, merge_reports, shading_rule, trend
from backend.intel.service import Dataset, dataset, live
from backend.intel.store import IntelStore

NOW = utcnow().replace(microsecond=0)
HOUR = datetime.timedelta(hours=1)
DAY = 24 * HOUR
PLACES = {"Mumbai": (19.08, 72.88), "Delhi": (28.61, 77.21), "Kolkata": (22.57, 88.36), "Chennai": (13.08, 80.27)}


def event(native="1", place="Mumbai", category="UNREST", ago=5.0, provider="test", sources=("a",), **extra):
    lat, lon = PLACES[place]
    when = NOW - ago * HOUR
    fields = dict(provider=provider, native_id=native, category=category, event_type="DEMONSTRATION", title=f"Event {native}", event_time=when, published_at=when, updated_at=when, status="ENDED", lat=lat, lon=lon,
                  precision="CITY", severity=0.4, severity_basis="test", violence="NONE_REPORTED", evidence=[Evidence(s, s, "B", f"https://{s}.example/{native}", "", when) for s in sources])
    return IntelEvent(**{**fields, **extra})


@pytest.fixture
def data(tmp_path):
    database = DatabaseManager(tmp_path / "e.db")
    store = IntelStore(database)
    pipeline = IntelPipeline(database, store)
    return Dataset("live", store, NewsDesk(database), ClaimDesk(database), pipeline)


def row(view, region, category):
    found = next((r for r in view["regions"] if r["id"] == region), {"categories": []})
    return next((c for c in found["categories"] if c["category"] == category), None)


# --- Storage -----------------------------------------------------------------------------


def test_repeated_ingestion_changes_nothing(data):
    first = data.store.ingest([event("1"), event("2")], NOW)
    version = data.store.version
    again = data.store.ingest([event("1"), event("2")], NOW + HOUR)
    assert (len(first["created"]), again["created"], again["updated"], again["corroborated"]) == (2, [], [], [])
    assert data.store.count() == 2 and data.store.version == version
    assert len(data.store.events()[0]["evidence"]) == 1


def test_new_source_corroborates_an_event_without_duplicating_it(data):
    data.store.ingest([event("1")], NOW)
    result = data.store.ingest([event("1", sources=("a", "b"))], NOW)
    assert result["corroborated"] == ["test:1"] and data.store.count() == 1
    assert data.store.events()[0]["confidence"]["independent_sources"] == 2


def test_replay_never_shows_what_came_later(data):
    data.store.ingest([event("1", ago=30, title="First report", severity=0.3)], NOW - 30 * HOUR)
    later = event("1", ago=30, title="Corrected report", severity=0.9, updated_at=NOW - 2 * HOUR, sources=("a",))
    later.evidence.append(Evidence("late", "late", "A", "https://late.example", "", NOW - 2 * HOUR))
    data.store.ingest([later, event("2", ago=1)], NOW)
    past = data.store.events(at=NOW - 10 * HOUR)
    assert [(e["title"], e["severity"], len(e["evidence"])) for e in past] == [("First report", 0.3, 1)]
    present = {e["event_id"]: e for e in data.store.events()}
    assert present["test:1"]["title"] == "Corrected report" and len(present["test:1"]["evidence"]) == 2


def test_replay_shows_a_finished_event_as_ongoing(data):
    data.store.ingest([event("1", ago=48, status="ENDED", ends_at=NOW - 5 * HOUR)], NOW)
    past = data.store.events(at=NOW - 20 * HOUR)[0]
    assert (past["status"], past["ends_at"]) == ("ONGOING", None)


def test_malformed_events_are_rejected_one_by_one(data):
    bad = [event("x", severity=7), event("y", lat=95.0), event("z", ago=-24 * 30), event("w", category="NONSENSE")]
    result = data.store.ingest([*bad, event("ok")], NOW)
    assert (result["rejected"], result["created"]) == (4, ["test:ok"])


def test_two_providers_reporting_one_earthquake_are_one_event(data):
    def quake(provider, lat, minutes, magnitude, lineage):
        when = NOW - 5 * HOUR + datetime.timedelta(minutes=minutes)
        return IntelEvent(provider=provider, native_id="q", category="GEOLOGICAL", event_type="EARTHQUAKE", title="Quake", event_time=when, lat=lat, lon=70.0, precision="EXACT", severity=0.5, severity_basis="test", measures={"magnitude": magnitude},
                          evidence=[Evidence(provider, lineage, "A", f"https://{provider}.example", "", when)])

    data.store.ingest([quake("usgs", 30.0, 0, 6.0, "usgs"), quake("gdacs", 30.2, 1, 6.1, "usgs"), quake("emsc", 50.0, 0, 6.0, "emsc")], NOW)
    merged = merge_reports(data.store.events())
    assert len(merged) == 2
    joined = next(e for e in merged if len(e.get("related_ids", [])) == 2)
    assert joined["confidence"]["independent_sources"] == 1  # GDACS repeats USGS


def test_antimeridian_and_region_queries(data):
    data.store.ingest([event("w", lat=-17.0, lon=179.5), event("e", lat=-17.0, lon=-179.5), event("in")], NOW)
    assert {e["native_id"] for e in data.store.events(bbox=(170, -30, -170, 0))} == {"w", "e"}
    assert [e["native_id"] for e in data.store.events(region="IN-MH")] == ["in"]


def test_pruning_keeps_ongoing_events(data):
    data.store.ingest([event("old", ago=24 * 200), event("fire", ago=24 * 200, status="ONGOING", updated_at=NOW), event("new")], NOW)
    assert data.store.prune(120) == 1
    assert {e["native_id"] for e in data.store.events()} == {"fire", "new"}


def test_migration_keeps_existing_records(tmp_path):
    path = tmp_path / "old.db"
    database = DatabaseManager(path)
    workspace = database.create_workspace("Kept")["id"]
    entity = database.upsert_entity(workspace, "Domain", "kept.example")["id"]
    database.insert_geo_tracks_batch([{"track_id": "t1", "entity_id": "vessel:1", "layer_type": "VESSEL", "lat": 1, "lon": 2, "observed_at": to_iso(NOW)}])
    with sqlite3.connect(path) as conn:  # back to the version before this feature
        for name, kind in conn.execute("SELECT name, type FROM sqlite_master WHERE (name LIKE 'intel_%' AND name NOT LIKE 'intel_events_rtree_%') OR name IN ('saved_items', 'geo_latest', 'trg_geo_tracks_latest');").fetchall():
            if kind in ("table", "trigger"):
                conn.execute(f"DROP {kind} {name};")
        conn.execute(f"PRAGMA user_version = {BASE_VERSION};")
    conn.close()
    upgraded = DatabaseManager(path)
    with upgraded.get_connection() as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == MIGRATIONS[-1][0]
    assert upgraded.get_entity(entity)["canonical_value"] == "kept.example"
    assert [t["track_id"] for t in upgraded.query_geo_tracks(latest_only=True)] == ["t1"]
    assert IntelStore(upgraded).ingest([event()], NOW)["created"]


# --- Attribution and shading ---------------------------------------------------------------


def test_precision_is_never_improved(data):
    data.store.ingest([event("c", precision="COUNTRY"), event("s", precision="ADMIN1")], NOW)
    found = {e["native_id"]: e for e in data.store.events()}
    assert (found["c"]["country"], found["c"]["admin1"]) == ("IN", None)
    assert found["s"]["admin1"] == "IN-MH"
    assert geography.locate(0.0, -30.0) == (None, None)


def test_one_local_incident_does_not_colour_a_country(data):
    data.store.ingest([event("1", severity=0.95, violence="REPORTED")], NOW)
    local = row(data.regions(None, 168), "IN", "UNREST")
    assert local["shading"] == "LOCAL" and "too few" in local["reason"]
    # Many reports from a single city are still local
    data.store.ingest([event(str(i), ago=i) for i in range(2, 12)], NOW)
    assert row(data.regions(None, 168), "IN", "UNREST")["shading"] == "LOCAL"
    data.store.ingest([event(p, place=p) for p in ("Delhi", "Kolkata", "Chennai")], NOW)
    assert row(data.regions(None, 168), "IN", "UNREST")["shading"] == "REGION"


def test_overlapping_categories_stay_separate(data):
    data.store.ingest([event(f"u{p}", place=p) for p in PLACES] + [event(f"w{p}", place=p, category="WEATHER", event_type="FLOOD", violence="NOT_APPLICABLE") for p in PLACES]
                      + [event("one", category="INFRASTRUCTURE", violence="NOT_APPLICABLE")], NOW)
    view = data.regions(None, 168)
    assert row(view, "IN", "UNREST")["shading"] == row(view, "IN", "WEATHER")["shading"] == "REGION"
    assert row(view, "IN", "INFRASTRUCTURE")["shading"] == "LOCAL"
    assert row(view, "IN", "UNREST")["events"] == 4


def test_peaceful_and_violent_events_are_counted_apart(data):
    data.store.ingest([event("p1"), event("p2", place="Delhi"), event("v", place="Kolkata", violence="REPORTED")], NOW)
    unrest = row(data.regions(None, 168), "IN", "UNREST")
    assert (unrest["peaceful_events"], unrest["violent_events"]) == (2, 1)


def test_missing_coverage_is_stated(data):
    view = data.regions(None, 168)
    assert view["state"] == "UNAVAILABLE" and view["regions"] == []
    assert {c["status"] for c in view["coverage"].values()} == {"NONE"}
    assert any(line.get("gap") for line in data.region("FR", None, 168)["summary"])
    data.store.record_run("usgs", NOW, "OK", {}, 5, NOW - 30 * DAY)
    coverage = data.regions(None, 168)["coverage"]
    assert coverage["GEOLOGICAL"]["status"] == "COVERED" and coverage["GEOLOGICAL"]["worldwide"]
    assert coverage["CONFLICT"]["status"] == "NONE"


def test_trend_needs_a_comparable_period(data):
    data.store.ingest([event(str(i), ago=i + 1) for i in range(20)], NOW)
    assert row(data.regions(None, 168), "IN", "UNREST")["trend"]["direction"] == "UNKNOWN"
    data.store.record_run("gdelt", NOW, "OK", {}, 20, NOW - 60 * DAY)
    assert row(data.regions(None, 168), "IN", "UNREST")["trend"]["direction"] == "RISING"
    assert trend(5, 4, True)["direction"] == "STABLE"


# --- Scores ----------------------------------------------------------------------------------


def proof(lineage, reliability="B", stance="SUPPORTS"):
    return {"lineage": lineage, "reliability": reliability, "stance": stance}


def test_confidence_counts_each_original_source_once():
    single = confidence([proof("reuters")])
    assert confidence([proof("reuters")] * 40) == single
    assert confidence([proof("reuters"), proof("afp")])["score"] > single["score"]
    assert confidence([proof("reuters"), proof("ministry", "A", "CONTRADICTS")])["score"] < single["score"]
    assert confidence([])["level"] == "LOW"


def test_breaking_needs_corroboration():
    def made(sources, severity=0.8, reliability="C"):
        items = [proof(s, reliability) for s in sources]
        return {"known_at": to_iso(NOW - HOUR), "event_time": to_iso(NOW - 2 * HOUR), "severity": severity, "evidence": items, "confidence": confidence(items)}

    assert breaking(made(["a"]), NOW) == "DEVELOPING"
    assert breaking(made(["a", "b"]), NOW) == "CONFIRMED"
    assert breaking(made(["a"], reliability="A"), NOW) == "CONFIRMED"
    assert breaking(made(["a"], severity=0.3), NOW) == ""
    assert breaking(made(["a", "b"]), NOW + 12 * HOUR) == ""


def test_documented_region_wide_event_colours_the_region():
    outage = {"precision": "COUNTRY", "region_wide": True, "lat": 32.0, "lon": 53.0}
    assert shading_rule([outage], "country")["shading"] == "REGION"
    assert shading_rule([{**outage, "region_wide": False}], "country")["shading"] == "LOCAL"


# --- News --------------------------------------------------------------------------------------


def article(source, title, summary, ago=3.0, **extra):
    return {"url": f"https://{source}.example/{abs(hash(title + summary)) % 10**8}", "source_id": source, "source_name": source, "title": title, "summary": summary, "language": "en",
            "published_at": NOW - ago * HOUR, "credit": "", "kind": "NEWS", **extra}


WIRE = "Heavy rain flooded large parts of Dhaka on Tuesday and thousands of residents moved to shelters, officials in Bangladesh said."


def test_syndicated_articles_are_one_source(data):
    title = "Floods force thousands from homes in Bangladesh"
    data.news.ingest([article("paper1", title, WIRE, 5, credit="Reuters"), article("paper2", title, WIRE, 4, credit="By Reuters staff"), article("paper3", title + " capital", WIRE, 3)], NOW)
    stories = data.news.stories()
    assert (len(stories), stories[0]["article_count"], stories[0]["independent_sources"]) == (1, 3, 1)
    assert stories[0]["corroboration"] == "SINGLE_SOURCE" and not stories[0]["breaking"]
    assert stories[0]["articles"][2]["lineage"] == "agency:reuters"  # copied without a credit
    own = "Bangladesh floods: our reporters counted twelve crowded shelters in Dhaka while rain continued and thousands left homes."
    data.news.ingest([article("paper4", "Thousands leave homes as Bangladesh floods spread", own, 2)], NOW)
    assert data.news.stories()[0]["independent_sources"] == 2


def test_similar_headlines_about_different_countries_are_two_stories(data):
    data.news.ingest([article("a", "Strong earthquake hits Chile", "Buildings shook in Chile on Monday."), article("b", "Strong earthquake hits Japan", "Buildings shook in Japan on Monday.")], NOW)
    assert len(data.news.stories()) == 2


def test_headline_changes_are_kept_and_hidden_from_earlier_replays(data):
    first = article("paper1", "Mayor of Lyon resigns after vote", "The mayor of Lyon in France stepped down on Monday.", 10)
    data.news.ingest([first], NOW - 9 * HOUR)
    data.news.ingest([{**first, "title": "Correction: mayor of Lyon does not resign after vote"}], NOW - HOUR)
    now = data.news.stories()[0]
    assert now["corrections"] == 1 and now["articles"][0]["earlier_titles"][0]["title"] == first["title"]
    assert data.news.stories(at=NOW - 5 * HOUR)[0]["articles"][0]["title"] == first["title"]
    assert data.news.ingest([first], NOW)["created"] == 0


def test_feed_formats():
    feed = {"id": "x", "name": "X", "language": "en"}
    rss = b"""<rss><channel><item><title>A &amp; B</title><link>https://x.example/a?utm_source=rss&amp;id=1#top</link><pubDate>Tue, 10 Mar 2026 10:00:00 GMT</pubDate><description>&lt;p&gt;Hello &lt;script&gt;x&lt;/script&gt;&lt;/p&gt;</description></item>
              <item><title>No date</title><link>https://x.example/b</link></item><item><title>Bad link</title><link>javascript:alert(1)</link><pubDate>Tue, 10 Mar 2026 10:00:00 GMT</pubDate></item></channel></rss>"""
    items = parse_feed(rss, feed)
    assert [(i["title"], i["url"]) for i in items] == [("A & B", "https://x.example/a?id=1")] and "<" not in items[0]["summary"]
    atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link href="https://x.example/c"/><updated>2026-03-10T10:00:00Z</updated></entry></feed>"""
    assert parse_feed(atom, feed)[0]["url"] == "https://x.example/c"


# --- Claims -------------------------------------------------------------------------------------


@pytest.mark.parametrize("text, verdict", [
    ("False", "FALSE"), ("Pants on Fire", "FALSE"), ("Mostly False", "MISLEADING"), ("Not true", "FALSE"), ("True", "TRUE"), ("Falso", "FALSE"), ("Engañoso", "MISLEADING"), ("गलत", "FALSE"), ("Unproven", "UNVERIFIED"),
    ("Four Pinocchios", "INSUFFICIENT_EVIDENCE"), ("", "INSUFFICIENT_EVIDENCE"), ("No evidence", "UNVERIFIED"),
])
def test_ratings_are_mapped_and_never_guessed(text, verdict):
    assert classify_rating(text) == verdict


def review(site, verdict="FALSE", days=1.0):
    return {"publisher": site, "publisher_site": site, "verdict": verdict, "review_date": to_iso(NOW - days * DAY)}


def test_combined_verdicts():
    assert combined_verdict([])["verdict"] == "UNVERIFIED"
    assert combined_verdict([review("a"), review("b", "TRUE")])["verdict"] == "DISPUTED"
    assert combined_verdict([review("a", "TRUE", 5), review("a", "FALSE", 1)])["verdict"] == "FALSE"  # a publisher may correct itself


def claims_in(count, days, sites=("a", "b"), verdict="FALSE"):
    return [{"claim_id": f"{days}-{i}", "reviews": [review(sites[i % len(sites)], verdict, days)]} for i in range(count)]


def test_misinformation_needs_evidence_for_every_requirement():
    baseline = claims_in(2, 40) + claims_in(2, 70) + claims_in(2, 100) + claims_in(2, 130) + claims_in(2, 160)
    assert assess_region(claims_in(30, 3), NOW)["status"] == "INSUFFICIENT_EVIDENCE"  # no baseline
    assert assess_region(claims_in(12, 3, ("a",)) + baseline, NOW)["status"] == "INSUFFICIENT_EVIDENCE"  # one publisher
    assert assess_region(claims_in(3, 3) + baseline, NOW)["status"] == "INSUFFICIENT_EVIDENCE"  # too few claims
    assert assess_region(claims_in(12, 3, verdict="TRUE") + baseline, NOW)["status"] == "INSUFFICIENT_EVIDENCE"
    raised = assess_region(claims_in(12, 3) + baseline, NOW)
    assert raised["status"] == "ELEVATED" and raised["p_value"] < 0.01
    # The same rise while fact-checkers published six times as much everywhere is not unusual
    assert assess_region(claims_in(12, 3) + baseline, NOW, [600, 100, 100, 100, 100, 100, 100])["status"] == "WITHIN_BASELINE"


def test_subject_and_publisher_never_count_as_circulation(data):
    for n in range(20):
        data.claims.ingest([{"text": f"Claim number {n} says minister {n} of India sold island {n}", "reviews": [{"publisher": "Indian checker", "publisher_site": "checker.in", "url": f"https://checker.in/{n}", "rating_text": "False", "review_date": to_iso(NOW - DAY)}]}])
    listed = data.claims.list(region="IN")
    assert len(listed) == 20 and {r["role"] for r in listed[0]["regions"]} == {"SUBJECT"}
    assert data.claims.assessments() == {}
    dossier = data.region("IN", None, 168)
    assert dossier["misinformation"]["status"] == "INSUFFICIENT_EVIDENCE" and all(c["category"] != "MISINFORMATION" for c in dossier["categories"])
    with pytest.raises(ValueError):
        data.claims.set_region(listed[0]["claim_id"], "IN", "CIRCULATION", "seen there", "no link")


def test_the_same_claim_from_two_publishers_is_one_claim(data):
    item = {"text": "Drinking hot water cures the new virus within two days", "reviews": [{"publisher": "A", "publisher_site": "a.example", "url": "https://a.example/1", "rating_text": "False", "review_date": to_iso(NOW - DAY)}]}
    other = {**item, "text": "Drinking hot water cures new virus within two days!", "reviews": [{**item["reviews"][0], "publisher_site": "b.example", "url": "https://b.example/1"}]}
    data.claims.ingest([item, other])
    data.claims.ingest([item, other])
    listed = data.claims.list()
    assert len(listed) == 1 and listed[0]["publishers"] == 2
    assert data.claims.list(at=NOW - 3 * DAY) == []


# --- Watchlists and sample data ------------------------------------------------------------------


def test_watchlist_notifies_once(data):
    database = data.store.db
    personal.save_watchlist(database, "Maharashtra", {"regions": ["IN-MH"], "categories": ["UNREST"], "min_severity": 0.3, "min_confidence": "MEDIUM"})
    ids = data.store.ingest([event("hit"), event("weak", sources=()), event("else", place="Delhi"), event("low", severity=0.1)], NOW)["created"]
    alerts = personal.evaluate_watchlists(database, data.store, ids)
    assert [a["event_id"] for a in alerts] == ["test:hit"]
    assert personal.evaluate_watchlists(database, data.store, ids) == []
    items = personal.notifications(database, unread_only=True)
    assert len(items) == 1 and personal.mark_read(database, [items[0]["id"]]) == 1
    assert personal.notifications(database, unread_only=True) == []


def test_country_level_reports_do_not_match_a_circle(data):
    event_at_label = {**event().payload(), "precision": "COUNTRY", "confidence": {"score": 1.0}, "country": "IN", "admin1": None}
    assert not personal.matches({"area": {"lat": 19, "lon": 72.9, "radius_km": 500}}, event_at_label)


def test_sample_data_never_reaches_live_data():
    before = live.store.count()
    sample = dataset("sample")
    view = sample.regions(None, 168)
    assert view["state"] == "SAMPLE" and view["regions"]
    assert all(e["title"].startswith("Sample:") for e in sample.events(None, 168)["events"])
    assert sample.store.db.db_path != live.store.db.db_path
    assert live.store.count() == before and not any(e["provider"] == "sample" for e in live.store.events())


def test_imported_districts_belong_to_their_state(tmp_path, monkeypatch):
    from backend.intel import geography as module
    from scripts.import_districts import convert

    square = [[73.6, 18.3], [74.2, 18.3], [74.2, 18.8], [73.6, 18.8], [73.6, 18.3]]
    data = {"features": [{"properties": {"n": "Pune"}, "geometry": {"type": "Polygon", "coordinates": [square]}}, {"properties": {}, "geometry": {"type": "Polygon", "coordinates": [square]}}]}
    regions = convert("IN", data, "n")
    assert [r["id"] for r in regions] == ["IN-MH/Pune"]
    (tmp_path / "IN.json").write_text(__import__("json").dumps({"unit": 1000, "regions": regions}))
    local = module.Geography(district_dir=tmp_path)
    assert local.district_countries() == ["IN"]
    district = local.region("IN-MH/Pune")
    assert district.level == "admin2" and district.contains(18.52, 73.86) and not district.contains(19.5, 73.86)


@pytest.mark.parametrize("wording, verdict", [
    ("Not accurate", "FALSE"), ("Not entirely true", "MISLEADING"), ("False. There is no evidence for it.", "FALSE"), ("No es cierto", "INSUFFICIENT_EVIDENCE"),
    ("nicht wahr", "INSUFFICIENT_EVIDENCE"), ("不属实", "INSUFFICIENT_EVIDENCE"), ("غير صحيح", "INSUFFICIENT_EVIDENCE"), ("No evidence", "UNVERIFIED"), ("True", "TRUE"),
])
def test_a_negated_rating_is_never_read_as_true(wording, verdict):
    assert classify_rating(wording) == verdict


def test_a_gap_in_collection_is_not_covered(data):
    data.store.record_run("usgs", NOW, "OK", {}, 5, NOW - 60 * DAY)
    data.store.record_run("usgs", NOW, "OK", {}, 5, NOW - 7 * DAY)
    assert data.store.provider_history()["usgs"]["covers_from"] == to_iso(NOW - 60 * DAY)  # carried on
    with data.store.db.get_connection() as conn:
        conn.execute("UPDATE intel_provider_runs SET finished_at = ?;", (to_iso(NOW - 20 * DAY),))
    data.store.record_run("usgs", NOW, "OK", {}, 5, NOW - 7 * DAY)
    assert len(data.store.provider_history()["usgs"]["covered"]) == 2
    assert data.coverage(utcnow(), 24 * 5)["GEOLOGICAL"]["status"] == "COVERED"
    assert data.coverage(utcnow(), 24 * 15)["GEOLOGICAL"]["status"] == "PARTIAL"
    assert data.coverage(NOW - 30 * DAY, 24)["GEOLOGICAL"]["status"] == "COVERED"
    assert data.coverage(NOW - 15 * DAY, 24)["GEOLOGICAL"]["status"] == "NONE"
    assert not data._comparable("GEOLOGICAL", utcnow(), 24 * 7)


def test_circulation_stays_with_its_country_and_its_date(data):
    review = {"publisher": "Checker", "publisher_site": "checker.example", "url": "https://checker.example/1", "rating_text": "False", "review_date": to_iso(NOW - 5 * DAY)}
    data.claims.ingest([{"text": "A claim about nothing in particular that people shared", "reviews": [review]}], NOW)
    claim = data.claims.list()[0]["claim_id"]
    data.claims.set_region(claim, "IN", "CIRCULATION", "Seen in public posts", "https://example.org/seen", NOW - DAY)
    assert data.region("IN", None, 168)["misinformation"]["claims"] == 1
    state = data.region("IN-MH", None, 168)
    assert state["misinformation"]["claims"] == 0 and state["claims"] == [] and "MISINFORMATION" not in [c["category"] for c in state["categories"]]
    assert data.claims.list(at=NOW - 2 * DAY)[0]["regions"] == []


def test_a_first_reading_does_not_flood_the_alerts(data):
    personal.save_watchlist(data.store.db, "All", {"categories": [], "regions": []})
    created = data.store.ingest([event("old", ago=100), event("new", place="Delhi", ago=3)], NOW)["created"]
    assert [a["event_id"] for a in personal.evaluate_watchlists(data.store.db, data.store, created)] == ["test:new"]
    undated = [Evidence("a", "a", "B", "https://a.example/1")]
    created = data.store.ingest([event("undated", place="Kolkata", ago=100, published_at=None, updated_at=None, evidence=undated)], utcnow())["created"]
    assert personal.evaluate_watchlists(data.store.db, data.store, created, backlog=True) == []
    assert len(personal.evaluate_watchlists(data.store.db, data.store, created)) == 1  # listed late by a source that is read regularly


def test_an_undated_record_is_known_from_its_storage(data):
    data.store.ingest([event("late", ago=48, published_at=None, updated_at=None, evidence=[Evidence("a", "a", "B", "https://a.example/1")])], NOW)
    assert data.store.events(at=NOW - 10 * HOUR) == [] and len(data.store.events()) == 1


def test_a_record_stamped_ahead_is_known_at_once(data):
    ahead = NOW + HOUR / 4
    data.store.ingest([event("slot", ago=5, published_at=ahead, evidence=[Evidence("a", "a", "B", "https://a.example/1", "", ahead)])], NOW)
    found = data.store.events()
    assert len(found) == 1 and found[0]["known_at"] == to_iso(NOW) and len(found[0]["evidence"]) == 1


def test_a_backfill_is_no_rise_and_a_late_source_has_no_trend(data):
    data.store.record_run("gdelt", NOW, "OK", {}, 40, NOW - 60 * DAY)
    # Loaded today, undated: the same number of events in both weeks
    undated = dict(published_at=None, updated_at=None, evidence=[Evidence("a", "a", "B", "https://a.example/1")])
    data.store.ingest([event(str(i), ago=6 + 16 * i, provider="gdelt", **undated) for i in range(20)], NOW)
    assert row(data.regions(None, 168), "IN", "UNREST")["trend"]["direction"] == "STABLE"
    assert next(c for c in data.region("IN", None, 168)["categories"] if c["category"] == "UNREST")["trend"]["direction"] == "STABLE"
    data.store.ingest([event("late", place="Delhi", provider="acled", ago=20)], NOW)
    late = row(data.regions(None, 168), "IN", "UNREST")["trend"]
    assert late["direction"] == "UNKNOWN" and "later" in late["reason"]


# --- Internet outages ----------------------------------------------------------------------


def outage(signal, ago, minutes, country="DE", severity=0.4):
    """As the IODA adapter stores it: grade A and documented for the whole country."""
    when, region = NOW - ago * HOUR, geography.countries[country]
    end = when + datetime.timedelta(minutes=minutes)
    return IntelEvent(
        provider="ioda", native_id=f"{country}-{int(when.timestamp())}-{signal}", category="CONNECTIVITY", event_type="OUTAGE", title=f"Internet outage signal: {region.name}",
        event_time=when, published_at=when, ends_at=end, status="ENDED", country=country, precision="COUNTRY", region_wide=True, lat=region.label[1], lon=region.label[0],
        severity=severity, severity_basis="test", measures={"signal": signal, "duration_minutes": minutes}, evidence=[Evidence(f"IODA ({signal})", f"ioda-{signal}", "A", "https://ioda.example/DE", "", when)])


def test_brief_drops_of_one_signal_neither_shade_a_country_nor_add_up(data):
    data.store.ingest([outage("merit-nt", 5, 19)], NOW)
    single = row(data.regions(None, 168), "DE", "CONNECTIVITY")
    assert (single["shading"], single["confidence"], single["events"]) == ("LOCAL", "LOW", 1) and "no other signal" in single["reason"]
    data.store.ingest([outage("merit-nt", 6 + 10 * i, 32) for i in range(11)], NOW)
    many = row(data.regions(None, 168), "DE", "CONNECTIVITY")
    assert (many["shading"], many["confidence"], many["events"]) == ("LOCAL", "LOW", 12)
    assert many["activity"] == single["activity"] < 0.25
    assert not any(e["region_wide"] for e in data.store.events())


@pytest.mark.parametrize("signal,minutes,confidence_level", [("bgp", 60, "HIGH"), ("ping-slash24", 240, "HIGH"), ("merit-nt", 180, "MEDIUM")])
def test_a_sustained_outage_shades_the_country(data, signal, minutes, confidence_level):
    data.store.ingest([outage(signal, 10, minutes), *(outage("ucsd-nt", 30 + 5 * i, 20) for i in range(4))], NOW)
    found = row(data.regions(None, 168), "DE", "CONNECTIVITY")
    assert (found["shading"], found["confidence"]) == ("REGION", confidence_level) and "was down for" in found["reason"]


def test_signals_that_agree_become_one_well_evidenced_outage(data):
    data.store.ingest([outage("bgp", 10, 25, severity=0.7), outage("ping-slash24", 9.9, 30, severity=0.7)], NOW)
    found = row(data.regions(None, 168), "DE", "CONNECTIVITY")
    assert (found["shading"], found["confidence"], found["events"], found["independent_sources"]) == ("REGION", "HIGH", 1, 2)
    single = data.event(data.store.events()[0]["event_id"])
    assert single["signals"]["rule"] == "AGREED" and len(single["reports"]) == 2 and single["confidence"]["independent_sources"] == 2
    # Two telescopes are one kind of signal, and drops hours apart do not confirm each other
    data.store.ingest([outage("merit-nt", 10, 25, "FR"), outage("ucsd-nt", 10, 25, "FR"), outage("bgp", 30, 25, "IT"), outage("ping-slash24", 20, 25, "IT")], NOW)
    view = data.regions(None, 168)
    assert {row(view, c, "CONNECTIVITY")["shading"] for c in ("FR", "IT")} == {"LOCAL"}


def test_an_outage_is_judged_by_what_was_known_then(data):
    data.store.ingest([outage("bgp", 10, 180)], NOW)
    assert data.store.events(at=NOW - 9.5 * HOUR)[0]["signals"]["rule"] == "BRIEF"
    assert data.store.events(at=NOW - 8 * HOUR)[0]["signals"]["rule"] == "SUSTAINED"


def test_agreeing_signals_alert_once(data):
    personal.save_watchlist(data.store.db, "Net", {"categories": ["CONNECTIVITY"], "min_confidence": "MEDIUM"})
    first = data.store.ingest([outage("bgp", 2, 25)], utcnow())["created"]
    assert personal.evaluate_watchlists(data.store.db, data.store, first) == []
    second = data.store.ingest([outage("ping-slash24", 2, 25)], utcnow())["created"]
    assert len(personal.evaluate_watchlists(data.store.db, data.store, second)) == 1
    third = data.store.ingest([outage("merit-nt", 2, 25)], utcnow())["created"]
    assert personal.evaluate_watchlists(data.store.db, data.store, third) == []
