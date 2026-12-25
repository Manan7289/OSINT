"""HTTP API of the intelligence layer and of tracked assets, including exports and privacy rules."""

from __future__ import annotations

import csv
import datetime
import io

import pytest
from fastapi.testclient import TestClient

from backend.core.database import db
from backend.intel.model import to_iso, utcnow
from backend.main import app

API = "/api/v1/intel"
NOW = utcnow()


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def workspace():
    created = db.create_workspace("Asset case")["id"]
    yield created
    db.delete_workspace(created)


def ago(minutes):
    return (utcnow() - datetime.timedelta(minutes=minutes)).isoformat()


def track(entity, status="LIVE", minutes=2, **extra):
    layer = {"aircraft": "AIRCRAFT", "vessel": "VESSEL", "satellite": "SATELLITE", "camera": "CAMERA", "event": "EARTHQUAKE"}[entity.split(":")[0]]
    db.insert_geo_tracks_batch([{"track_id": f"{entity}-{minutes}", "entity_id": entity, "layer_type": layer, "lat": 18.9, "lon": 72.9, "telemetry_status": status, "observed_at": ago(minutes),
                                 "source_network": "Test receiver", "metadata": {"callsign": "TEST1"}, **extra}])


def new_event(**extra):
    return {"category": "INFRASTRUCTURE", "title": "=HYPERLINK(\"http://evil\") rail line closed", "event_time": to_iso(NOW), "lat": 19.0, "lon": 72.8, "severity": 0.5,
            "evidence": [{"source_name": "Rail operator", "url": "https://www.rail.example/notice", "reliability": "A"}], **extra}


# --- Reading ----------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/config", "/regions", "/regions?country=IN", "/events", "/timeline", "/stories", "/claims", "/briefing", "/sources", "/chokepoints", "/regions/IN", "/regions/IN-MH", "/compare?regions=IN,FR", "/places?q=pune", "/locate?lat=18.52&lon=73.86", "/watchlists", "/notifications", "/saved"])
@pytest.mark.parametrize("dataset", ["live", "sample"])
def test_every_view_answers(client, path, dataset):
    answer = client.get(f"{API}{path}{'&' if '?' in path else '?'}dataset={dataset}")
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize("path, status", [
    ("/regions/XX", 404), ("/regions/IN-NOPE", 404), ("/events?bbox=1,2,3", 422), ("/events?categories=BOGUS", 422), ("/events?hours=0", 422), ("/events/none:1", 404), ("/compare?regions=IN", 422),
    ("/regions?at=junk", 422), ("/briefing?regions=XX", 422), ("/districts/IN", 404), ("/districts/..", 404), ("/export?format=exe", 422), ("/regions?dataset=other", 422),
])
def test_bad_requests(client, path, status):
    assert client.get(API + path).status_code == status


def test_a_future_time_is_the_live_view(client):
    assert client.get(f"{API}/regions", params={"dataset": "sample", "at": "2999-01-01T00:00:00Z"}).json()["state"] == "SAMPLE"


def test_sources_explain_what_is_missing(client):
    body = client.get(f"{API}/sources").json()
    health = {s["id"]: s for s in body["sources"]}
    assert health["usgs"]["health"] == "OFFLINE" and health["usgs"]["data_state"] == "UNAVAILABLE"
    assert health["acled"]["health"] == "NOT_CONFIGURED" and health["acled"]["missing"] == ["ACLED_EMAIL", "ACLED_PASSWORD"]
    assert client.post(f"{API}/sources/usgs/refresh").json()["status"] == "OFFLINE"
    assert client.post(f"{API}/sources/nope/refresh").status_code == 404


def test_places_know_countries_states_and_cities(client):
    found = client.get(f"{API}/places", params={"q": "maha"}).json()["places"]
    assert any(p["id"] == "IN-MH" for p in found)
    assert client.get(f"{API}/places", params={"q": "Turkey"}).json()["places"][0]["id"] == "TR"
    place = next(p for p in client.get(f"{API}/places", params={"q": "nairobi"}).json()["places"] if p["type"] == "place")
    assert place["lat"] == pytest.approx(-1.28, abs=0.1) and place["detail"] == "Kenya"


# --- Entering and exporting -----------------------------------------------------------------------


def test_own_events_need_a_linked_source(client):
    assert client.post(f"{API}/events", json=new_event(evidence=[])).status_code == 422
    assert client.post(f"{API}/events", json=new_event(evidence=[{"source_name": "x", "url": "javascript:alert(1)"}])).status_code == 422
    assert client.post(f"{API}/events", json=new_event(lon=None)).status_code == 422


def test_event_life_cycle_and_exports(client):
    made = client.post(f"{API}/events", json=new_event())
    assert made.status_code == 201 and made.json()["created"]
    event_id = made.json()["event_id"]
    assert client.post(f"{API}/events", json=new_event()).json()["created"] is False
    detail = client.get(f"{API}/events/{event_id}").json()
    assert (detail["country"], detail["admin1"], detail["confidence"]["level"]) == ("IN", "IN-MH", "HIGH")

    denial = {"source_name": "Other", "url": "https://other.example/x", "reliability": "B", "stance": "CONTRADICTS"}
    assert client.post(f"{API}/evidence/{event_id}", json=denial).json()["added"] is True
    assert client.post(f"{API}/evidence/{event_id}", json=denial).json()["added"] is False
    assert client.get(f"{API}/events/{event_id}").json()["confidence"]["contradicting_sources"] == 1
    assert client.post(f"{API}/evidence/none:1", json=denial).status_code == 404

    rows = list(csv.DictReader(io.StringIO(client.get(f"{API}/export?format=csv").content.decode("utf-8-sig"))))
    exported = next(r for r in rows if r["event_id"] == event_id)
    assert exported["title"].startswith("'=") and exported["source_links"] == "https://www.rail.example/notice"
    collection = client.get(f"{API}/export?format=geojson").json()
    feature = next(f for f in collection["features"] if f["id"] == event_id)
    assert feature["geometry"]["coordinates"] == [72.8, 19.0] and len(feature["properties"]["evidence"]) == 2
    assert client.get(f"{API}/export?format=json").json()["events"]
    for url in ("/export?format=pdf", "/briefing?format=pdf", "/regions/IN/report"):
        answer = client.get(API + url)
        assert answer.content.startswith(b"%PDF") and "attachment" in answer.headers["content-disposition"]


def test_country_reports_are_exported_without_a_point(client):
    made = client.post(f"{API}/events", json=new_event(title="Country report", lat=None, lon=None, country="FR")).json()
    feature = next(f for f in client.get(f"{API}/export?format=geojson").json()["features"] if f["id"] == made["event_id"])
    assert feature["geometry"] is None and feature["properties"]["precision"] == "COUNTRY"


def test_sample_exports_say_so(client):
    body = client.get(f"{API}/export?format=json&dataset=sample").json()
    assert body["data_state"] == "SAMPLE" and "invented" in body["warning"]
    assert "SAMPLE" in client.get(f"{API}/export?format=csv&dataset=sample").text


def test_claim_import_and_regions(client):
    item = {"@type": "ClaimReview", "claimReviewed": "The harbour bridge was sold to investors last week", "url": "https://checker.example/1", "datePublished": to_iso(NOW), "author": {"name": "Checker", "url": "https://checker.example"}, "reviewRating": {"alternateName": "Fake"}}
    assert client.post(f"{API}/claims/import", json=[item, {"@type": "Article"}, 5]).status_code in (201, 422)
    result = client.post(f"{API}/claims/import", json=[item, {"@type": "Article"}]).json()
    assert result["rejected"] == 1
    claim = next(c for c in client.get(f"{API}/claims").json()["claims"] if "harbour bridge" in c["text"])
    assert claim["verdict"] == "FALSE" and claim["reviews"][0]["url"] == "https://checker.example/1"
    where = {"region_id": "IN-MH", "role": "CIRCULATION", "basis": "Shared in local groups", "evidence_url": "https://report.example"}
    assert client.post(f"{API}/claims/{claim['claim_id']}/regions", json=where).status_code == 201
    assert client.post(f"{API}/claims/{claim['claim_id']}/regions", json={**where, "evidence_url": ""}).status_code == 422
    assert client.post(f"{API}/claims/clm_none/regions", json=where).status_code == 404


def test_category_settings(client):
    changed = client.put(f"{API}/config/categories", json={"UNREST": {"colour": "#112233", "half_life_hours": 12, "enabled": False}}).json()["categories"]
    assert (changed["UNREST"]["colour"], changed["UNREST"]["enabled"], changed["CONFLICT"]["enabled"]) == ("#112233", False, True)
    for bad in ({"UNREST": {"colour": "red"}}, {"UNREST": {"half_life_hours": 0}}, {"NOPE": {"enabled": True}}):
        assert client.put(f"{API}/config/categories", json=bad).status_code in (400, 422)
    assert client.put(f"{API}/config/categories", json={}).json()["categories"]["UNREST"]["colour"] != "#112233"


def test_watchlists_and_saved_items(client):
    made = client.post(f"{API}/watchlists", json={"name": "W", "regions": ["IN"], "categories": ["INFRASTRUCTURE"]}).json()
    client.post(f"{API}/events", json=new_event(title="Second closure"))
    body = client.get(f"{API}/notifications?unread=true").json()
    assert body["unread"] == 1 and body["notifications"][0]["title"] == "Second closure"
    assert client.post(f"{API}/notifications/read", json={}).json()["marked"] == 1
    assert client.put(f"{API}/watchlists/{made['watchlist_id']}", json={"name": "W2", "enabled": False}).json()["name"] == "W2"
    assert client.delete(f"{API}/watchlists/{made['watchlist_id']}").status_code == 200
    assert client.delete(f"{API}/watchlists/{made['watchlist_id']}").status_code == 404
    assert client.post(f"{API}/watchlists", json={"name": "W", "regions": ["ZZ"]}).status_code == 422

    saved = client.post(f"{API}/saved", json={"kind": "BOOKMARK", "name": "Here", "payload": {"lat": 1}}).json()
    assert client.get(f"{API}/saved?kind=BOOKMARK").json()["items"][0]["payload"] == {"lat": 1}
    assert client.put(f"{API}/saved/{saved['item_id']}", json={"kind": "BOOKMARK", "name": "There"}).json()["name"] == "There"
    assert client.delete(f"{API}/saved/{saved['item_id']}").status_code == 200


# --- Position layers -------------------------------------------------------------------------------


def test_layers_can_leave_out_samples_and_answer_unchanged(client):
    track("vessel:200000001")
    url = "/api/v1/geospatial/layers?layers=VESSEL&include_sample=false"
    answer = client.get(url)
    assert {f["properties"]["is_sample"] for f in answer.json()["features"]} == {False}
    assert client.get(url, headers={"If-None-Match": answer.headers["etag"]}).status_code == 304
    track("vessel:200000002")
    assert client.get(url, headers={"If-None-Match": answer.headers["etag"]}).status_code == 200
    assert client.get("/api/v1/geospatial/layers?limit=1").json()["truncated"] is True


def test_sample_records_raise_no_score(client):
    result = client.post("/api/v1/sweeps/run").json()
    sample = [d for d in result["deltas"] if d["title"].startswith("[Sample data]")]
    assert sample and result["stats"]["sanction_matches_count"] == 0 and result["escalation_score"] == 0


def test_page_blocks_every_outside_request_when_offline(client):
    policy = client.get("/").headers["content-security-policy"]
    assert "http" not in policy and "script-src 'self';" in policy
    assert "https://" not in client.get("/").text.split("</head>")[0]


# --- Assets ------------------------------------------------------------------------------------------


def test_dossier_reports_facts_only(client, workspace):
    track("aircraft:4ca7f1", minutes=3)
    track("aircraft:4ca7f1", minutes=1)
    body = client.get(f"/api/v1/assets/aircraft:4ca7f1/dossier?workspace_id={workspace}").json()
    assert (body["fix_count"], body["source"], body["region"]["admin1_id"]) == (2, "Test receiver", "IN-MH")
    assert body["sanction"] is None and body["case_entity"] is None and body["promotable"] and body["data_state"] == "LIVE"
    assert client.get("/api/v1/assets/aircraft:none/dossier").status_code == 404
    assert client.get(f"/api/workspaces/{workspace}/entities").json() in ([], {"entities": []})  # looking creates nothing


def test_sanction_match_names_the_identifier_and_the_list(client):
    client.post("/api/v1/sweeps/run")
    match = client.get("/api/v1/assets/vessel:422039000/dossier").json()["sanction"]
    assert (match["matched_on"], match["matched_value"], match["list_is_sample"]) == ("mmsi", "422039000", True)
    assert match["record"]["sdn_name"] == "BEHSHAD"


@pytest.mark.parametrize("asset, status, code, belief, epistemic", [
    ("aircraft:aa0001", "LIVE", "B2", 0.75, "OBSERVED_FACT"), ("satellite:99901", "ORBITAL_PROPAGATED", "B2", 0.75, "DERIVED_INFERENCE"), ("camera:cam-9", "OFFLINE_BOOTSTRAP", "F6", 0.10, "UNVERIFIED_CLAIM"),
])
def test_promotion_is_graded_and_idempotent(client, workspace, asset, status, code, belief, epistemic):
    track(asset, status)
    before = len(db.get_audit_logs(1000))
    first = client.post(f"/api/v1/assets/{asset}/promote", json={"workspace_id": workspace}).json()
    again = client.post(f"/api/v1/assets/{asset}/promote", json={"workspace_id": workspace}).json()
    assert (first["created"], again["created"], again["new_evidence"], first["entity_id"]) == (True, False, False, again["entity_id"])
    assert len(db.get_audit_logs(1000)) == before + 1
    view = client.get(f"/api/workspaces/{workspace}/entities/{first['entity_id']}/case-view").json()
    assert view["confidence"]["admiralty_code"] == code and view["confidence"]["belief"] == belief
    assert {c["epistemic_status"] for c in view["claims"]} == {epistemic} and view["evidence_count"] == 1
    assert len(view["claims"]) == len({(c["predicate"], c["other"]) for c in view["claims"]})
    assert client.get(f"/api/v1/assets/{asset}/dossier?workspace_id={workspace}").json()["case_entity"]["id"] == first["entity_id"]


def test_events_cannot_be_promoted(client, workspace):
    track("event:quake1")
    assert client.get("/api/v1/assets/event:quake1/dossier").json()["promotable"] is False
    assert client.post("/api/v1/assets/event:quake1/promote", json={"workspace_id": workspace}).status_code == 422
    assert client.post("/api/v1/assets/aircraft:none/promote", json={"workspace_id": workspace}).status_code == 404
    assert client.post("/api/v1/assets/aircraft:none/promote", json={"workspace_id": "none"}).status_code == 404


def test_case_view_shows_no_preset_numbers(client, workspace):
    entity = db.upsert_entity(workspace, "Domain", "bare.example")["id"]
    view = client.get(f"/api/workspaces/{workspace}/entities/{entity}/case-view").json()
    assert view["confidence"] is None and view["independent_sources"] == 0 and view["claims"] == []


def test_ego_graph_comes_from_claims(client, workspace):
    a, b, c = (db.upsert_entity(workspace, "Domain", f"{n}.example")["id"] for n in "abc")
    db.add_claim(workspace, a, "LINKS_TO", b)
    db.add_claim(workspace, b, "LINKS_TO", c)
    db.add_claim(workspace, a, "HAS_NOTE", object_literal="value")
    url = f"/api/workspaces/{workspace}/graph/ego/{a}"
    one, two = client.get(url + "?hops=1").json(), client.get(url).json()
    assert {n["label"] for n in one["nodes"]} == {"a.example", "b.example", "value"} and not one["truncated"]
    assert {n["id"] for n in two["nodes"]} >= {a, b, c} and len(two["edges"]) == 3
    assert next(n for n in two["nodes"] if n["label"] == "value")["kind"] == "LITERAL"
    for n in range(80):
        db.add_claim(workspace, a, "HAS_NOTE", object_literal=f"n{n}")
    big = client.get(url).json()
    assert big["truncated"] and len(big["nodes"]) == 60
    assert client.get(url + "?hops=4").status_code == 422 and client.get(f"/api/workspaces/{workspace}/graph/ego/none").status_code == 404


def test_unmerge_uses_the_recorded_merge(client, workspace):
    a, b = db.upsert_entity(workspace, "Company", "Acme One")["id"], db.upsert_entity(workspace, "Company", "Acme Two")["id"]
    client.post(f"/api/workspaces/{workspace}/resolution/merge", json={"primary_entity_id": a, "duplicate_entity_id": b, "match_probability": 0.9})
    view = client.get(f"/api/workspaces/{workspace}/entities/{a}/case-view").json()
    assert view["merges"][0]["absorbed"] == "Acme Two"
    assert client.post(f"/api/workspaces/{workspace}/resolution/unmerge", json={"merge_id": view["merges"][0]["merge_id"]}).status_code == 200
    assert client.get(f"/api/workspaces/{workspace}/entities/{a}/case-view").json()["merges"] == []
