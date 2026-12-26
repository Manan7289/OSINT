"""Provider adapters against small answers written after each provider's documentation.

These are not recordings of live answers. They show that an adapter handles the documented
format, not that the provider still sends it.
"""

from __future__ import annotations

import datetime
import io
import urllib.error
import zipfile

import pytest

from backend.intel.model import parse_time, utcnow
from backend.intel.pipeline import IntelPipeline
from backend.intel.providers import base, build_providers
from backend.intel.providers.base import Provider, ProviderError, http_get
from backend.intel.providers.feeds import GoogleFactChecks, NewsFeed
from backend.intel.providers.hazards import Gdacs, NasaEonet, UsgsEarthquakes, UsWeatherAlerts
from backend.intel.providers.human import Acled, GdeltEvents, IodaOutages, ReliefWeb, WhoOutbreaks
from backend.intel.store import IntelStore, attribute
from backend.core.database import DatabaseManager

NOW = datetime.datetime(2026, 3, 10, 12, 0, tzinfo=datetime.timezone.utc)


def parse(provider, record):
    event = provider.parse(record, NOW)
    if event:
        attribute(event)
        event.validate(NOW)
    return event


def quake(mag=6.1, **props):
    return {"id": "us7000abcd", "geometry": {"type": "Point", "coordinates": [142.4, 38.3, 29.0]},
            "properties": {"mag": mag, "place": "off the east coast of Honshu, Japan", "time": 1773136800000, "updated": 1773137800000, "url": "https://earthquake.usgs.gov/x",
                           "title": f"M {mag} - Japan", "alert": "yellow", "status": "reviewed", "type": "earthquake", "tsunami": 1, **props}}


def test_usgs():
    event = parse(UsgsEarthquakes(), quake())
    assert (event.category, event.event_type, event.precision) == ("GEOLOGICAL", "EARTHQUAKE", "EXACT")
    assert event.event_time == datetime.datetime(2026, 3, 10, 10, 0, tzinfo=datetime.timezone.utc)
    assert event.severity == pytest.approx(0.525) and "6.1" in event.severity_basis
    assert event.country is None  # offshore: no country is guessed
    assert parse(UsgsEarthquakes(), quake(status="deleted")) is None


def test_eonet_keeps_the_observation_time_and_the_original_agency():
    record = {"id": "EONET_1", "title": "Pine Fire", "link": "https://eonet.gsfc.nasa.gov/x", "closed": None, "categories": [{"id": "wildfires"}], "sources": [{"id": "IRWIN", "url": "https://irwin.example"}],
              "geometry": [{"date": "2026-03-01T00:00:00Z", "type": "Point", "coordinates": [-120.5, 38.5]},
                           {"date": "2026-03-08T00:00:00Z", "type": "Point", "coordinates": [-120.4, 38.6], "magnitudeValue": 25000, "magnitudeUnit": "acres"}]}
    event = parse(NasaEonet(), record)
    assert (event.event_time.day, event.updated_at.day, event.status) == (1, 8, "ONGOING")
    assert (event.lat, event.country, event.admin1) == (38.6, "US", "US-CA")
    assert event.evidence[0].lineage == "irwin" and event.severity == 0.25
    assert parse(NasaEonet(), {**record, "categories": [{"id": "seaLakeIce"}]}) is None


def gdacs(kind="FL", alert="Orange"):
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [90.4, 24.0]},
            "properties": {"eventtype": kind, "eventid": 1100, "name": "Flood in Bangladesh", "alertlevel": alert, "fromdate": "2026-03-05T00:00:00", "todate": "2026-03-10T00:00:00", "datemodified": "2026-03-10T06:00:00",
                           "iscurrent": "true", "affectedcountries": [{"iso3": "BGD"}], "url": {"report": "https://www.gdacs.org/report.aspx"}, "severitydata": {"severity": 1, "severitytext": "Magnitude 1"}}}


def test_gdacs():
    event = parse(Gdacs(), gdacs())
    assert (event.category, event.severity, event.status, event.countries) == ("WEATHER", 0.6, "ONGOING", ["BD"])
    # GDACS computes earthquake alerts from USGS data, so both are one source
    assert parse(Gdacs(), gdacs("EQ")).evidence[0].lineage == UsgsEarthquakes().parse(quake(), NOW).evidence[0].lineage


def gdacs_list(count, kind="WF", first=0, hours_apart=1.0, **extra):
    now = utcnow().replace(tzinfo=None, microsecond=0)
    found = [gdacs(kind, "Green") for _ in range(count)]
    for i, f in enumerate(found):
        f["properties"].update(eventid=first + i, todate=(now - datetime.timedelta(hours=i * hours_apart)).isoformat(), **extra)
    return found


def read_gdacs(monkeypatch, recent, search):
    provider, asked = Gdacs(), []
    monkeypatch.setattr(provider, "get_json", lambda url, **k: asked.append(url) or {"features": recent if "EVENTS4APP" in url else search})
    return provider, asked, provider.collect(utcnow())[0]


def test_gdacs_reads_both_lists_and_the_recent_one_counts(monkeypatch):
    """MAP without a type answers HTTP 400 "Eventtype is required.", so the requests are fixed here."""
    ongoing = gdacs_list(2, "DR")
    outline = {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": []}, "properties": {}}
    search = gdacs_list(3, "DR", iscurrent="false") + gdacs_list(1, "VO", iscurrent="false") + [outline]
    provider, asked, events = read_gdacs(monkeypatch, ongoing, search)
    assert asked == ["https://www.gdacs.org/gdacsapi/api/events/geteventlist/EVENTS4APP",
                     "https://www.gdacs.org/gdacsapi/api/events/geteventlist/SEARCH?eventlist=EQ;TC;FL;VO;WF;DR"]
    assert {e.native_id: e.status for e in events} == {"DR-0": "ONGOING", "DR-1": "ONGOING", "DR-2": "ENDED", "VO-0": "ENDED"}
    assert provider.covers_days == 4


def test_a_full_gdacs_list_claims_no_more_than_it_covers(monkeypatch):
    assert read_gdacs(monkeypatch, gdacs_list(99, hours_apart=0.5), [])[0].covers_days == 4
    provider, _, events = read_gdacs(monkeypatch, gdacs_list(100, hours_apart=0.5), gdacs_list(1, "TC"))
    assert provider.covers_days == pytest.approx(99 * 0.5 / 24, abs=0.01) and len(events) == 101


def test_the_pipeline_records_the_reach_known_after_reading(tmp_path, monkeypatch):
    database = DatabaseManager(tmp_path / "g.db")
    pipeline = IntelPipeline(database, IntelStore(database))
    monkeypatch.setattr(IntelPipeline, "state", lambda self, provider: "READY")
    monkeypatch.setattr(pipeline.providers["gdacs"], "get_json", lambda url, **k: {"features": gdacs_list(100, hours_apart=0.24)})
    assert pipeline.run("gdacs", force=True)["status"] == "OK"
    reach = utcnow() - parse_time(pipeline.store.provider_history()["gdacs"]["covers_from"])
    assert reach.total_seconds() / 3600 == pytest.approx(99 * 0.24, abs=0.1)


def test_weather_alert_has_an_area_and_no_point():
    ring = [[-90, 30], [-89, 30], [-89, 31], [-90, 31], [-90, 30]]
    event = parse(UsWeatherAlerts(), {"geometry": {"type": "Polygon", "coordinates": [ring]}, "properties": {
        "id": "urn:oid:1", "event": "Flash Flood Warning", "severity": "Severe", "certainty": "Likely", "sent": "2026-03-10T05:00:00-05:00", "onset": "2026-03-10T05:00:00-05:00", "ends": "2026-03-10T11:00:00-05:00", "areaDesc": "Harrison"}})
    assert (event.precision, event.event_type, event.country) == ("AREA", "FLOOD", "US")


def gdelt_row(code="190", root="1", articles="12", geo="4", day="20260309", added="20260310114500", url="https://www.example.com/a", feature="-1044367"):
    row = [""] * 61
    row[0], row[1], row[25], row[26], row[28], row[33] = "123", day, root, code, code[:2], articles
    row[51], row[52], row[53], row[56], row[57], row[58], row[59], row[60] = geo, "Kharkiv, Kharkivs'ka Oblast', Ukraine", "UP", "49.98", "36.25", feature, added, url
    return row


def test_gdelt_groups_rows_and_never_claims_a_city_for_a_country():
    provider = GdeltEvents()
    provider.fetch = lambda: [gdelt_row(), gdelt_row(url="https://other.example/b", articles="8"), gdelt_row(url="https://www.example.com/c"), gdelt_row(code="010"), gdelt_row(articles="1"), gdelt_row(day="20160309"), ["broken"]]
    events, records, malformed = provider.collect(NOW)
    assert (len(events), records, malformed) == (1, 7, 1)
    # Several outlets, but nobody can tell copies from own reporting, so together they are one source
    assert {e.source_name for e in events[0].evidence} == {"example.com", "other.example"}
    assert {e.lineage for e in events[0].evidence} == {"gdelt"}
    assert events[0].violence == "REPORTED"
    assert parse(provider, gdelt_row(code="141")).violence == "NONE_REPORTED"
    assert parse(provider, gdelt_row(geo="1")).admin1 is None


def test_gdelt_reads_the_zip():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as bundle:
        bundle.writestr("x.CSV", "\t".join(gdelt_row()))
    assert len(GdeltEvents.rows(out.getvalue())[0]) == 61


def test_acled_maps_precision_and_protests():
    record = {"event_id_cnty": "IND1", "event_date": "2026-03-01", "event_type": "Protests", "sub_event_type": "Peaceful protest", "location": "Pune", "latitude": "18.52", "longitude": "73.86",
              "geo_precision": "2", "fatalities": "0", "source": "Times; Hindu", "timestamp": "1772600000", "notes": "x"}
    event = parse(Acled(), record)
    assert (event.violence, event.precision, event.admin1, len(event.evidence)) == ("NONE_REPORTED", "CITY", "IN-MH", 2)
    assert parse(Acled(), {**record, "sub_event_type": "Excessive force against protesters"}).violence == "REPORTED"
    assert parse(Acled(), {**record, "geo_precision": "3"}).precision == "ADMIN1"


def test_who_places_a_notice_only_when_it_names_one_country():
    record = {"DonId": "2026-DON1", "UrlName": "2026-DON1", "Title": "Cholera - Malawi", "PublicationDateAndTime": "2026-03-02T10:00:00Z", "Summary": "<p>Text</p>"}
    event = parse(WhoOutbreaks(), record)
    assert (event.country, event.precision, event.summary.strip()) == ("MW", "COUNTRY", "Text")
    assert parse(WhoOutbreaks(), {**record, "Title": "Measles - Global situation"}).country is None


def test_reliefweb():
    event = parse(ReliefWeb(), {"id": 5, "fields": {"name": "Sudan: Floods", "status": "alert", "glide": "FL-2026-000001-SDN", "primary_country": {"iso3": "SDN"}, "country": [{"iso3": "SDN"}],
                                                      "primary_type": {"code": "FL"}, "date": {"event": "2026-03-01T00:00:00+00:00", "created": "2026-03-02T00:00:00+00:00"}, "url_alias": "https://reliefweb.int/x"}})
    assert (event.category, event.country, event.measures["glide"]) == ("WEATHER", "SD", "FL-2026-000001-SDN")


def test_ioda_ignores_small_dips():
    start = int(NOW.timestamp()) - 7200
    record = {"location": "country/IR", "start": start, "duration": 7100, "score": 25000.0, "datasource": "bgp"}
    event = parse(IodaOutages(), record)
    assert (event.country, event.region_wide, event.status, event.precision) == ("IR", True, "ONGOING", "COUNTRY")
    assert parse(IodaOutages(), {**record, "score": 12}) is None


def test_google_key_stays_out_of_the_address(monkeypatch):
    seen = []
    monkeypatch.setenv("GOOGLE_FACTCHECK_API_KEY", "secret-key")
    monkeypatch.setenv("LOCALOSINT_FACTCHECK_SITES", "a.example,b.example")

    def answer(self, url, headers=None, **_):
        seen.append((url, headers))
        if "b.example" in url:
            raise ProviderError("b failed")
        return {"claims": [{"text": "Claim", "claimReview": [{"publisher": {"site": "a.example"}, "url": "https://a.example/1", "textualRating": "False", "reviewDate": "2026-03-01T00:00:00Z"}]}]}

    monkeypatch.setattr(GoogleFactChecks, "get_json", answer)
    assert len(GoogleFactChecks().fetch()) == 1  # one failing publisher does not lose the other
    assert all("secret-key" not in url and headers["X-Goog-Api-Key"] == "secret-key" for url, headers in seen)


def test_feed_refuses_entity_expansion(monkeypatch):
    bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><rss><channel><item><title>&b;</title></item></channel></rss>'
    monkeypatch.setattr(NewsFeed, "get", lambda self, url, **_: bomb)
    with pytest.raises(ProviderError):
        NewsFeed({"id": "x", "name": "X", "url": "https://x.example"}).fetch()


# --- Shared behaviour ------------------------------------------------------------------


class FakeResponse(io.BytesIO):
    headers: dict = {}


def test_http_get_retries_and_respects_retry_after(monkeypatch):
    answers = [urllib.error.HTTPError("https://x.example/?key=secret", 503, "busy", {"Retry-After": "7"}, None), OSError("reset"), FakeResponse(b"ok")]
    pauses = []

    def urlopen(request, timeout, context):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(base.urllib.request, "urlopen", urlopen)
    assert http_get("https://x.example/", sleep=pauses.append) == b"ok"
    assert pauses[0] == 7 and 2 <= pauses[1] <= 4


def test_http_get_does_not_retry_refusals_or_leak_the_address(monkeypatch):
    calls = []

    def urlopen(request, timeout, context):
        calls.append(1)
        raise urllib.error.HTTPError(request.full_url, 403, "no", {}, None)

    monkeypatch.setattr(base.urllib.request, "urlopen", urlopen)
    with pytest.raises(ProviderError) as error:
        http_get("https://x.example/?key=secret")
    assert len(calls) == 1 and "secret" not in str(error.value)


class Fake(Provider):
    id, name, categories = "fake", "Fake", ("GEOLOGICAL",)
    answers: list = []

    def fetch(self):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    parse = UsgsEarthquakes.parse


class Good(Fake):
    id = "good"
    answers = [[]]


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    database = DatabaseManager(tmp_path / "p.db")
    monkeypatch.setattr("backend.intel.pipeline.is_offline", lambda _: False)
    return IntelPipeline(database, IntelStore(database), providers={"fake": Fake(), "good": Good()})


def test_outage_backs_off_and_leaves_other_providers_alone(pipeline):
    Fake.answers = [ProviderError("down")] * 3 + [[quake()]]
    before = utcnow()
    assert pipeline.run("fake")["status"] == "ERROR"
    first = pipeline.next_run("fake") - before
    pipeline.run("fake")
    assert pipeline.next_run("fake") - utcnow() > first * 1.5
    pipeline.run("fake")
    assert pipeline.run("fake")["status"] == "PAUSED"  # the circuit is open
    assert pipeline.run("good")["status"] == "OK"
    assert pipeline.store.provider_history()["fake"]["last_run"]["message"] == "down"
    assert pipeline.run("fake", force=True)["status"] == "OK"


def test_changed_format_is_an_error_not_an_empty_result(pipeline):
    Fake.answers = [[{"unexpected": 1}, {"unexpected": 2}]]
    result = pipeline.run("fake")
    assert result["status"] == "ERROR" and "format" in result["message"]


def test_offline_and_missing_keys_never_start_a_request(tmp_path, monkeypatch):
    for name in ("ACLED_EMAIL", "ACLED_PASSWORD", "RELIEFWEB_APPNAME", "GOOGLE_FACTCHECK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(base.urllib.request, "urlopen", lambda *a, **k: pytest.fail("a request was made"))
    database = DatabaseManager(tmp_path / "o.db")
    offline = IntelPipeline(database, IntelStore(database))
    assert offline.run("usgs")["status"] == "OFFLINE" and offline.due(utcnow()) == []
    assert {offline.run(i)["status"] for i in ("acled", "reliefweb", "google_factcheck")} == {"NOT_CONFIGURED"}


def test_catalogue_is_complete():
    for provider in build_providers().values():
        assert provider.name and provider.coverage and provider.licence and provider.reliability in "ABCDF"
    assert parse_time("Tue, 10 Mar 2026 10:00:00 GMT") == datetime.datetime(2026, 3, 10, 10, tzinfo=datetime.timezone.utc)


@pytest.mark.parametrize("data,expected", [
    (b"\n  <!DOCTYPE html><html><body>Please enable JavaScript</body></html>", "sent a web page instead of a feed"),
    (b'<?xml version="1.0"?>\n<!DOCTYPE html PUBLIC "x"><html><body>JavaScript</body></html>', "sent a web page instead of a feed"),
    (b"", "sent an empty answer"),
    (b"<rss><channel><item><title>Tom & Jerry</title></item></channel></rss>", "ParseError at line 1, column"),
])
def test_an_unreadable_feed_says_what_came_instead(monkeypatch, data, expected):
    feed = NewsFeed({"id": "x", "name": "X", "url": "https://x.example/feed"})
    monkeypatch.setattr(feed, "get", lambda *a, **k: data)
    with pytest.raises(ProviderError, match=expected) as error:
        feed.fetch()
    assert "Jerry" not in str(error.value) and "JavaScript" not in str(error.value)


def test_blank_lines_before_the_xml_declaration_are_tolerated(monkeypatch):
    feed = NewsFeed({"id": "x", "name": "X", "url": "https://x.example/feed"})
    item = b"<item><title>T</title><link>https://x.example/1</link><pubDate>Tue, 10 Mar 2026 10:00:00 GMT</pubDate></item>"
    monkeypatch.setattr(feed, "get", lambda *a, **k: b'\n\n<?xml version="1.0" encoding="utf-8"?><rss><channel>' + item + b"</channel></rss>")
    assert [a["title"] for a in feed.fetch()] == ["T"]


UNDECLARED = b"""<?xml version="1.0" encoding="UTF-8"?><!-- <rss> -->
<rss xmlns:atom="http://www.w3.org/2005/Atom" version="2.0"><channel><atom:link href="https://x.example/feed" rel="self"/>
<item><title>A claim &#8211; checked</title><link>https://x.example/1</link><pubDate>Tue, 10 Mar 2026 10:00:00 +0000</pubDate>
<dc:creator><![CDATA[Desk]]></dc:creator><content:encoded><![CDATA[<p>Text with <o:p>its own</o:p> tags</p>]]></content:encoded>
<media:content url="https://x.example/1.jpg" medium="image"/><snf:analytics><![CDATA[<script></script>]]></snf:analytics></item></channel></rss>"""


def feed_from(monkeypatch, data):
    feed = NewsFeed({"id": "x", "name": "X", "url": "https://x.example/feed"})
    monkeypatch.setattr(feed, "get", lambda *a, **k: data)
    return feed


def test_a_feed_with_undeclared_prefixes_is_read(monkeypatch):
    """The fault in PolitiFact's feed: content, dc, media and snf are used but never declared."""
    article, = feed_from(monkeypatch, UNDECLARED).fetch()
    assert (article["title"], article["url"], article["credit"]) == ("A claim \u2013 checked", "https://x.example/1", "Desk")
    assert parse_time(article["published_at"]) == datetime.datetime(2026, 3, 10, 10, tzinfo=datetime.timezone.utc)


@pytest.mark.parametrize("data", [
    UNDECLARED.replace(b"</channel>", b""),
    UNDECLARED.replace(b"&#8211;", b"&"),
    UNDECLARED.replace(b"<!-- <rss> -->", b'<!DOCTYPE rss [<!ENTITY a "aaaa">]>').replace(b"&#8211;", b"&a;"),
    UNDECLARED[:-40],
])
def test_other_faults_are_still_refused(monkeypatch, data):
    with pytest.raises(ProviderError, match="cannot be read"):
        feed_from(monkeypatch, data).fetch()
