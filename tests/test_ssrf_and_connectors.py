"""tests/test_ssrf_and_connectors.py - Outbound request guard, connector handlers and pivoting."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import socket
import ssl
import urllib.error

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from backend.collectors import feed_client
from backend.collectors import orchestrator as orch_module
from backend.collectors.orchestrator import (
    BlockedAddressError,
    CollectorOrchestrator,
    ConnectorError,
    PinnedTransport,
    _is_public_ip,
    _resolve_public,
    _validate_outbound_url,
    normalize_target,
)
from backend.core import config, tls
from backend.core.database import IMPLEMENTED_CONNECTORS, DatabaseManager
from backend.core.security import circuit_breaker


# --- Address and URL checks ---------------------------------------------------

@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0",
    "100.64.0.1", "224.0.0.1", "255.255.255.255", "::1", "::", "fe80::1", "fc00::1", "fe80::1%eth0",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "2002:7f00:1::", "64:ff9b::a00:1", "ff02::1",
])
def test_internal_addresses_are_not_public(address):
    assert _is_public_ip(address) is False


@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_global_addresses_are_public(address):
    assert _is_public_ip(address) is True


@pytest.mark.parametrize("url", [
    "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://2130706433/", "http://0x7f.1/", "http://127.1/",
    "http://localhost./", "http://printer.local/", "http://metadata.google.internal/",
    "https://user:pass@8.8.8.8/", "https:///nohost", "", None,
])
def test_unsafe_urls_are_rejected(url):
    assert _validate_outbound_url(url) is False


@pytest.mark.parametrize("host", ["2130706433", "0x7f.1", "127.1", "0177.0.0.1", "0x7f000001", "127.1."])
def test_shorthand_addresses_are_refused_without_a_lookup(host, monkeypatch):
    """Systems disagree on these forms, so the result must not depend on the resolver."""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("the resolver was called"))
    with pytest.raises(BlockedAddressError):
        _resolve_public(host)


def test_host_is_refused_if_any_address_is_internal(monkeypatch):
    answers = [(None, None, None, "", (a, 0)) for a in ("8.8.8.8", "10.0.0.5")]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answers)
    with pytest.raises(BlockedAddressError):
        _resolve_public("mixed.example")
    assert _validate_outbound_url("https://mixed.example/") is False


# --- Connection pinning -------------------------------------------------------

@pytest.mark.asyncio
async def test_transport_refuses_a_name_that_rebinds_to_an_internal_address(monkeypatch):
    """The URL check sees a public address; the lookup made for the connection sees a private one."""
    lookups = iter(["8.8.8.8", "127.0.0.1"])
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(None, None, None, "", (next(lookups), 0))])
    assert _validate_outbound_url("http://rebind.example/") is True

    contacted = []
    inner = httpx.MockTransport(lambda r: contacted.append(r) or httpx.Response(200))
    async with httpx.AsyncClient(transport=PinnedTransport(inner)) as client:
        with pytest.raises(BlockedAddressError):
            await client.get("http://rebind.example/")
    assert contacted == []


@pytest.mark.asyncio
async def test_transport_tries_the_next_address_when_one_is_unreachable(monkeypatch):
    monkeypatch.setattr(orch_module, "_resolve_public", lambda host: ["2606:4700::1", "8.8.8.8"])
    tried = []

    def handler(request):
        tried.append(request.url.host)
        if len(tried) == 1:
            raise httpx.ConnectError("no IPv6 route")
        return httpx.Response(200, text=request.headers["host"])

    async with httpx.AsyncClient(transport=PinnedTransport(httpx.MockTransport(handler))) as client:
        response = await client.get("http://two.example/")
    assert tried == ["2606:4700::1", "8.8.8.8"]
    assert response.text == "two.example"


def _self_signed(hostname: str, folder) -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = folder / "cert.pem", folder / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(cert_file), str(key_file)


@pytest.mark.asyncio
async def test_pinned_tls_still_verifies_the_real_host_name(monkeypatch, tmp_path):
    cert, key = _self_signed("pinned.example", tmp_path)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert, key)

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=server_context)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(orch_module, "_resolve_public", lambda host: ["127.0.0.1"])
    trust = ssl.create_default_context(cafile=cert)
    transport = PinnedTransport(httpx.AsyncHTTPTransport(verify=trust))
    try:
        async with httpx.AsyncClient(transport=transport) as client:
            assert (await client.get(f"https://pinned.example:{port}/")).text == "ok"
            with pytest.raises(httpx.ConnectError):
                await client.get(f"https://other.example:{port}/")
    finally:
        server.close()


@pytest.mark.asyncio
async def test_outgoing_https_adds_certifi_and_keeps_every_check(monkeypatch, tmp_path):
    known, unknown = tmp_path / "known", tmp_path / "unknown"
    known.mkdir(), unknown.mkdir()
    pair, strange = _self_signed("localhost", known), _self_signed("localhost", unknown)
    wrong_name = _self_signed("other.example", tmp_path)
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(open(pair[0]).read() + open(wrong_name[0]).read())

    async def serve(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        await writer.drain()
        writer.close()

    async def fetch(certificate):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*certificate)
        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
        try:
            return await asyncio.to_thread(feed_client.fetch_json, f"https://localhost:{server.sockets[0].getsockname()[1]}/")
        finally:
            server.close()

    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("no_proxy", "localhost")
    monkeypatch.setattr(tls.certifi, "where", lambda: str(bundle))
    system = ssl.create_default_context().cert_store_stats()["x509_ca"]
    tls.tls_context.cache_clear()
    try:
        context = tls.tls_context()
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        assert context.cert_store_stats()["x509_ca"] == system + 2  # added to the system's list, not instead of it
        assert await fetch(pair) == {}
        for refused in (strange, wrong_name):
            with pytest.raises(urllib.error.URLError, match="CERTIFICATE_VERIFY_FAILED"):
                await fetch(refused)
    finally:
        tls.tls_context.cache_clear()


# --- Connector handlers against canned responses ------------------------------

@pytest.fixture
def online(tmp_path, monkeypatch):
    """An orchestrator whose requests go to a test-supplied handler instead of the network."""
    monkeypatch.setattr(config, "OFFLINE_MODE", False)
    monkeypatch.setattr(orch_module, "_resolve_public", lambda host: (
        ["8.8.8.8"] if not _is_ip(host) or _is_public_ip(host) else _refuse(host)))
    circuit_breaker.__init__()
    database = DatabaseManager(db_path=tmp_path / "connectors.db")

    def build(handler):
        orc = CollectorOrchestrator(database=database)
        orc._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        orc._client_loop = asyncio.get_running_loop()
        return orc, database

    yield build
    circuit_breaker.__init__()


def _is_ip(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _refuse(host):
    raise BlockedAddressError(host)


@pytest.mark.asyncio
async def test_redirect_to_an_internal_address_is_blocked(online):
    requested = []

    def handler(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data"})

    orc, _ = online(handler)
    status, data, _ = await orc.execute_http("dns_doh", "https://public.example/")
    assert status == 500 and "SSRF" in data["error"]
    assert requested == ["https://public.example/"]


@pytest.mark.asyncio
async def test_oversized_response_is_refused(online, monkeypatch):
    monkeypatch.setattr(orch_module, "MAX_RESPONSE_BYTES", 1000)
    orc, _ = online(lambda r: httpx.Response(200, content=b"x" * 2000))
    with pytest.raises(ConnectorError):
        await orc.fetch("dns_doh", "https://public.example/")


DNS = {"A": [{"type": 5, "data": "alias.example.net."}, {"type": 1, "data": "93.184.216.34"}],
       "MX": [{"type": 15, "data": "10 mail.example.org."}], "NS": [{"type": 2, "data": "ns1.example.org."}]}


def dns_handler(request):
    return httpx.Response(200, json={"Answer": DNS.get(request.url.params["type"], [])})


@pytest.mark.asyncio
async def test_dns_records_become_entities_claims_and_evidence(online):
    orc, database = online(dns_handler)
    ws = database.create_workspace(name="dns")["id"]
    result = await orc.run_playbook(ws, "https://Example.org/path", connectors=["dns_doh"], pivot_depth=0)

    assert result["connector_results"] == [{"connector_id": "dns_doh", "status": "COMPLETED", "message": ""}]
    values = {(e["ftm_schema"], e["canonical_value"]) for e in database.list_entities(ws)}
    assert values == {("Domain", "example.org"), ("IPv4Address", "93.184.216.34"),
                      ("Domain", "mail.example.org"), ("Domain", "ns1.example.org")}
    claims = database.list_claims(ws)
    assert {c["predicate"] for c in claims} == {"RESOLVES_TO", "HAS_MAIL_SERVER", "HAS_NAME_SERVER"}
    evidence = database.list_evidence(ws)
    assert len(evidence) == 1 and all(c["evidence_ids"] == [evidence[0]["id"]] for c in claims)


@pytest.mark.asyncio
async def test_failed_lookup_stores_no_evidence(online):
    orc, database = online(lambda r: httpx.Response(500))
    ws = database.create_workspace(name="fail")["id"]
    result = await orc.run_playbook(ws, "example.org", connectors=["crtsh_ct"])
    assert result["connector_results"][0]["status"] == "FAILED"
    assert database.list_evidence(ws) == []


@pytest.mark.asyncio
async def test_rdap_roles_and_missing_records(online):
    def card(name, *roles):
        return {"roles": list(roles), "vcardArray": ["vcard", [["fn", {}, "text", name]]]}

    def handler(request):
        if "missing" in request.url.path:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"entities": [card("Good Registrar", "registrar"), card("Abuse Desk", "abuse")]})

    orc, _ = online(handler)
    entities, claims, _ = await orc._collect_rdap_bootstrap("ws", "example.org", "Domain")
    assert [e["raw_value"] for e in entities] == ["example.org", "Good Registrar"]
    assert [c["predicate"] for c in claims] == ["REGISTERED_BY"]
    entities, claims, _ = await orc._collect_rdap_bootstrap("ws", "missing.org", "Domain")
    assert len(entities) == 1 and claims == []


@pytest.mark.asyncio
async def test_crtsh_keeps_only_real_subdomains(online):
    names = "*.example.org\nAPI.example.org\nnotexample.org\nexample.org"
    orc, _ = online(lambda r: httpx.Response(200, json=[{"name_value": names}]))
    entities, claims, _ = await orc._collect_crtsh_ct("ws", "example.org")
    assert [e["raw_value"] for e in entities] == ["example.org", "api.example.org"]
    assert len(claims) == 1


@pytest.mark.asyncio
async def test_pivoting_stays_in_scope_and_within_limits(online, monkeypatch):
    monkeypatch.setattr(orch_module, "MAX_PIVOT_TARGETS", 3)
    looked_up = []

    def handler(request):
        looked_up.append(request.url.params["q"].removeprefix("%."))
        names = "\n".join(f"h{i}.example.org" for i in range(20))
        return httpx.Response(200, json=[{"name_value": names + "\nother.net"}])

    orc, database = online(handler)
    ws = database.create_workspace(name="pivot", max_pivot_depth=1)["id"]
    result = await orc.run_playbook(ws, "example.org", connectors=["crtsh_ct"], pivot_depth=5)
    assert result["pivot_depth"] == 1
    assert len(looked_up) == 4 and all(h.endswith("example.org") for h in looked_up)


@pytest.mark.asyncio
async def test_connectors_that_cannot_run_say_why(online):
    orc, database = online(lambda r: pytest.fail("no request expected"))
    ws = database.create_workspace(name="skip")["id"]
    database.update_connector("crtsh_ct", enabled=False)
    result = await orc.run_playbook(ws, "example.org", connectors=["crtsh_ct", "cisa_kev", "no_such"])
    assert [(r["connector_id"], r["status"]) for r in result["connector_results"]] == [
        ("crtsh_ct", "SKIPPED"), ("cisa_kev", "SKIPPED"), ("no_such", "FAILED")]
    assert "disabled" in result["connector_results"][0]["message"]


@pytest.mark.asyncio
async def test_passive_mode_allows_third_party_lookups_but_not_visiting_the_target(online):
    orc, database = online(dns_handler)
    ws = database.create_workspace(name="passive", opsec_mode="PASSIVE_ONLY")["id"]
    database.update_connector("web_document_osint", enabled=True)
    result = await orc.run_playbook(ws, "example.org", connectors=["dns_doh", "web_document_osint"], pivot_depth=0)
    assert [r["status"] for r in result["connector_results"]] == ["COMPLETED", "SKIPPED"]


def test_catalogue_matches_the_code():
    handlers = {n.removeprefix("_collect_") for n in dir(CollectorOrchestrator) if n.startswith("_collect_")}
    assert handlers == set(orch_module.CONNECTOR_TARGET_TYPES)
    assert set(IMPLEMENTED_CONNECTORS) == handlers | {"local_doc_forensics"}


@pytest.mark.parametrize("query,kind", [
    ("exa mple.org", "Domain"), ("a.org/../b", "IPv4Address"), ("ASX", "AutonomousSystem"),
    ("CVE-1", "Vulnerability"), ("", "Company"),
])
def test_malformed_targets_are_rejected(query, kind):
    with pytest.raises(ValueError):
        normalize_target(query, kind)
