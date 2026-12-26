"""tests/test_api_hardening.py - Request guard, validation, error codes, uploads and exports."""

from __future__ import annotations

import base64
import hashlib
import io
import re
import shutil
import subprocess
import zipfile

import docx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import main
from backend.core.database import db
from backend.exporters import export_workspace_csv, export_workspace_stix
from backend.main import app
from backend.nlp import forensics


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def ws(client):
    workspace_id = client.post("/api/v2/workspaces", json={"name": "Hardening"}).json()["id"]
    yield workspace_id
    db.delete_workspace(workspace_id)


def jpeg(size=(80, 60), gps=None) -> bytes:
    image, exif = Image.new("RGB", size, "navy"), Image.Exif()
    if gps:
        exif.get_ifd(0x8825).update({1: "S", 2: (33.0, 51.0, 30.0), 3: "E", 4: (151.0, 12.0, 0.0)})
    out = io.BytesIO()
    image.save(out, "JPEG", exif=exif)
    return out.getvalue()


# --- Who may call the API --------------------------------------------------------

def test_unknown_host_names_are_refused(client):
    for host in ("evil.example", "localhost.evil.example", "", "[bad"):
        assert client.get("/api/health", headers={"host": host}).status_code == 400
    for host in ("localhost:8000", "127.0.0.1", "[::1]:8000", "testserver"):
        assert client.get("/api/health", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "http://testserver:9999", "null"])
def test_other_origins_cannot_write_or_read(client, origin):
    before = client.get("/api/v1/sweeps/auto/status").json()["enabled"]
    assert client.post("/api/v1/sweeps/auto/toggle", headers={"origin": origin}).status_code == 403
    response = client.get("/api/v1/sweeps/auto/status", headers={"origin": origin})
    assert response.json()["enabled"] is before
    assert "access-control-allow-origin" not in response.headers


def test_malformed_origin_is_refused(client):
    assert client.post("/api/v1/sweeps/auto/toggle", headers={"origin": "http://[bad"}).status_code == 400


def test_same_origin_writes_are_allowed(client):
    response = client.post("/api/v1/sweeps/auto/toggle", json={"enabled": True}, headers={"origin": "http://testserver"})
    assert response.status_code == 200 and response.json()["enabled"] is True


def test_security_headers_and_body_limit(client):
    headers = client.get("/").headers
    assert "'unsafe-inline'" not in headers["content-security-policy"].split("style-src")[0]
    assert headers["x-content-type-options"] == "nosniff" and headers["x-frame-options"] == "DENY"
    big = client.post("/api/settings", content=b"{}", headers={"content-length": str(main.MAX_BODY_BYTES + 1)})
    assert big.status_code == 413


# --- Error codes and validation ---------------------------------------------------

@pytest.mark.parametrize("method,path,body", [
    ("get", "/api/workspaces/nope/export?format=json", None),
    ("get", "/api/workspaces/nope/graph", None),
    ("post", "/api/workspaces/nope/entities", {"ftm_schema": "Domain", "raw_value": "a.com"}),
    ("post", "/api/collect/document-text", {"workspace_id": "nope", "text_content": "x"}),
    ("post", "/api/ai/query", {"workspace_id": "nope", "query": "x"}),
    ("get", "/api/search?q=x&workspace_id=nope", None),
    ("post", "/api/vault", {"connector_name": "nope", "api_key": "k"}),
])
def test_missing_records_are_404(client, method, path, body):
    assert client.request(method, path, json=body).status_code == 404


def test_merge_errors(client, ws):
    base = f"/api/workspaces/{ws}/resolution"
    assert client.post(f"{base}/merge", json={"winner_id": "a", "absorbed_id": "b"}).status_code == 404
    assert client.post(f"{base}/unmerge", json={"merge_id": "x"}).status_code == 404
    assert client.post(f"{base}/merge", json={}).status_code == 422


@pytest.mark.parametrize("body", [
    {"ftm_schema": "<b>", "raw_value": "x"}, {"ftm_schema": "Domain", "raw_value": ""},
    {"ftm_schema": "Domain", "raw_value": "a.com", "latitude": 91}, {"ftm_schema": "Domain", "raw_value": "a.com", "risk_score": 500},
])
def test_invalid_entities_are_rejected(client, ws, body):
    assert client.post(f"/api/workspaces/{ws}/entities", json=body).status_code == 422


@pytest.mark.parametrize("path", [
    "/api/v1/geospatial/replay?timestamp_iso=junk", "/api/v1/geospatial/satellites?timestamp_iso=junk",
    "/api/v1/geospatial/layers?since=junk", "/api/v1/geospatial/proximity?lat=100&lon=0",
    "/api/audit-logs?limit=-1", "/api/v1/visual/assets?limit=0",
])
def test_invalid_query_values_are_rejected(client, path):
    assert client.get(path).status_code == 422


def test_timestamps_with_an_unencoded_plus(client):
    url = "/api/v1/geospatial/replay?timestamp_iso="
    assert client.get(url + "2026-01-01T12:00:00+02:00").json()["replay_timestamp"] == "2026-01-01T10:00:00+00:00"
    assert client.get(url + "2026-01-01 12:00:00").json()["replay_timestamp"] == "2026-01-01T12:00:00+00:00"


def test_bad_geofences_sweeps_settings_and_formats(client, ws):
    assert client.post("/api/v1/geofences", json={"name": "x", "polygon_geojson": [[0, 0]]}).status_code == 422
    assert client.post("/api/v1/sweeps/run", json={"bbox": [10, 10, 0, 0]}).status_code == 422
    assert client.post("/api/settings", json={"sanctions_source": "LIVE"}).status_code == 422
    assert client.get(f"/api/workspaces/{ws}/export?format=exe").status_code == 422


def test_collection_requires_a_target_and_reports_skips_offline(client, ws):
    url = f"/api/workspaces/{ws}/collect"
    assert client.post(url, json={}).status_code == 422
    assert client.post(url, json={"target": "not a domain!", "schema_type": "Domain"}).status_code == 400
    result = client.post(url, json={"target": "example.org", "schema_type": None}).json()
    assert {r["status"] for r in result["connector_results"]} == {"SKIPPED"}


# --- Behaviour that used to be broken -----------------------------------------------

def test_staging_buffer_lists_and_promotes(client, ws):
    client.post(f"/api/workspaces/{ws}/entities", json={"ftm_schema": "Domain", "raw_value": "s.example", "is_staged": 1, "risk_score": 80})
    assert [e["canonical_value"] for e in client.get(f"/api/workspaces/{ws}/staging").json()] == ["s.example"]
    assert client.get(f"/api/workspaces/{ws}/dashboard").json()["staged_count"] == 1
    assert client.post(f"/api/workspaces/{ws}/staging/promote-high-risk?threshold=50").json()["promoted_count"] == 1
    assert client.get(f"/api/workspaces/{ws}/staging").json() == []


def test_vault_shows_only_a_masked_key(client):
    value = "dummy-" + "value-0001"
    assert client.post("/api/vault", json={"connector_name": "shodan_pro", "api_key": value}).status_code == 200
    entry = next(c for c in client.get("/api/vault").json() if c["name"] == "shodan_pro")
    assert entry["masked_key"] and value not in client.get("/api/vault").text + client.get("/api/connectors").text
    client.post("/api/vault", json={"connector_name": "shodan_pro", "api_key": ""})
    assert next(c for c in client.get("/api/vault").json() if c["name"] == "shodan_pro")["masked_key"] == ""


def test_vector_search_finds_partial_names(client, ws):
    client.post(f"/api/workspaces/{ws}/entities", json={"ftm_schema": "Domain", "raw_value": "darkshadow.example"})
    url = f"/api/workspaces/{ws}/search?mode="
    assert client.get(url + "bm25&q=shadow").json() == []
    assert client.get(url + "semantic&q=shadow").json()[0]["title"] == "darkshadow.example"
    assert client.get(url + "semantic&q=zzz").json() == []


def test_graph_node_belongs_to_its_workspace(client, ws):
    node = client.post(f"/api/workspaces/{ws}/entities", json={"ftm_schema": "Domain", "raw_value": "n.example"}).json()["id"]
    other = client.post("/api/workspaces", json={"name": "Other"}).json()["id"]
    assert client.get(f"/api/workspaces/{ws}/graph/node/{node}").json()["pagerank"] > 0
    assert client.get(f"/api/workspaces/{other}/graph/node/{node}").status_code == 404
    db.delete_workspace(other)


def test_layers_show_each_asset_once_and_label_samples(client):
    with db.get_connection() as conn:  # other files store live vessels in the shared database
        for table in ("geo_latest", "geo_tracks"):
            conn.execute(f"DELETE FROM {table} WHERE layer_type = 'VESSEL';")
    client.post("/api/v1/sweeps/run")
    client.post("/api/v1/sweeps/run")
    features = [f["properties"] for f in client.get("/api/v1/geospatial/layers?layers=VESSEL").json()["features"]]
    ids = [p["entity_id"] for p in features]
    assert ids and len(ids) == len(set(ids))
    assert {p["telemetry_status"] for p in features} == {"OFFLINE_BOOTSTRAP"}
    assert {p["source_network"] for p in features} == {"Bundled sample"}


# --- Files --------------------------------------------------------------------------

def test_image_endpoint_rejects_unreadable_input(client):
    url = "/api/v1/visual/analyze"
    for bad in ("abc", "aGVsbG8=", "", None, 5):
        assert client.post(url, json={"image_b64": bad}).status_code == 400
    assert client.post(url, content=b"{", headers={"content-type": "application/json"}).status_code == 400
    bomb = io.BytesIO()
    Image.new("1", (9000, 9000)).save(bomb, "PNG")
    response = client.post(url, files={"file": ("big.png", bomb.getvalue())})
    assert response.status_code == 400 and "too large" in response.json()["detail"]


def test_gps_reaches_the_response_and_the_stored_asset(client):
    result = client.post("/api/v1/visual/analyze", files={"file": ("../../x/shot.jpg", jpeg(gps=True))}).json()
    assert result["filename"] == "shot.jpg"
    assert result["forensics"]["gps_coordinates"] == [-33.858333, 151.2]
    stored = client.get(f"/api/v1/visual/assets/{result['asset_id']}").json()
    assert (stored["lat"], stored["lon"]) == (-33.858333, 151.2)
    assert all("redacted_image_b64" not in a for a in client.get("/api/v1/visual/assets").json())

    document = forensics.analyze_file("shot.jpg", jpeg(gps=True))
    assert (document["latitude"], document["longitude"]) == (-33.858333, 151.2)


def test_document_upload_stores_observables(client, ws, monkeypatch):
    document, out = docx.Document(), io.BytesIO()
    document.add_paragraph("Beacon to c2[.]example[.]com")
    document.save(out)
    url = f"/api/workspaces/{ws}/forensics/upload"
    result = client.post(url, files={"file": ("a.docx", out.getvalue())}).json()
    assert "c2.example.com" in [e["canonical_value"] for e in result["entities"]]
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 10)
    assert client.post(url, files={"file": ("a.txt", b"x" * 11)}).status_code == 413


def test_docx_that_expands_too_far_is_not_opened(monkeypatch):
    monkeypatch.setattr(forensics, "MAX_DOCX_EXPANDED_BYTES", 1000)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"0" * 100_000)
    assert "expands" in forensics.analyze_file("bomb.docx", out.getvalue())["metadata"]["error"]


# --- Exports ------------------------------------------------------------------------

def test_csv_export_neutralises_formulas(ws):
    db.upsert_entity(ws, "Company", "=HYPERLINK(1)", display_label="=HYPERLINK(1)")
    row = export_workspace_csv(ws).splitlines()[1]
    assert ",'=HYPERLINK(1)" in row and ",=HYPERLINK" not in row


def test_stix_objects_have_required_fields(ws):
    risky = db.upsert_entity(ws, "Domain", "bad.example", risk_score=90)["id"]
    asn = db.upsert_entity(ws, "AutonomousSystem", "AS64500")["id"]
    db.upsert_entity(ws, "URL", "https://a.example/it's", risk_score=90)
    db.upsert_entity(ws, "SHA256", "a" * 64)
    db.upsert_entity(ws, "Location", "Oslo")
    db.add_claim(ws, risky, "ROUTED_BY", asn)
    objects = export_workspace_stix(ws)["objects"]
    assert {o["type"] for o in objects} == {"domain-name", "autonomous-system", "url", "file", "indicator", "relationship", "x-localosint-entity"}
    for o in objects:
        assert o["id"].startswith(o["type"] + "--") and o["spec_version"] == "2.1"
        if o["type"] in ("indicator", "relationship"):
            assert o["created"].endswith("Z") and o["modified"].endswith("Z")
    patterns = {o["pattern"] for o in objects if o["type"] == "indicator"}
    assert patterns == {"[domain-name:value = 'bad.example']", "[url:value = 'https://a.example/it\\'s']"}


# --- Frontend -----------------------------------------------------------------------

@pytest.mark.skipif(not shutil.which("node"), reason="Node.js is not installed")
def test_frontend_scripts_parse():
    for script in sorted((main.FRONTEND_DIR / "assets").glob("*.js")):
        result = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_no_code_from_the_internet_and_bundled_libraries_are_verified():
    html = (main.FRONTEND_DIR / "index.html").read_text("utf-8")
    assert not re.findall(r'(?:src|href)="(?:https?:)?//', html)
    vendor = main.FRONTEND_DIR / "assets" / "vendor"
    recorded = dict(re.findall(r"^\| (\S+\.(?:js|css)) .*`([A-Za-z0-9+/=]{64})` \|$", (vendor / "README.md").read_text("utf-8"), re.M))
    present = {f.name: base64.b64encode(hashlib.sha384(f.read_bytes()).digest()).decode() for f in vendor.iterdir() if f.suffix in (".js", ".css")}
    assert present and present == recorded
