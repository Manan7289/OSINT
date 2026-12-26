"""backend/collectors/orchestrator.py - OSINT connector execution, staging buffer and pivoting.

M03: guarded outbound HTTP, per-connector handlers and the playbook runner.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import ipaddress
import json
import logging
import re
import socket
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

from backend.core.config import rate_limiter, vault
from backend.core.database import DatabaseManager, NotFoundError, db
from backend.core.ontology import canonicalize_entity
from backend.core.security import CircuitOpenError, OPSECGuard, circuit_breaker
from backend.core.tls import tls_context
from backend.nlp.extractor import extractor

from backend.collectors.feed_client import is_offline
from backend.collectors.aviation_adapter import aviation_adapter
from backend.collectors.maritime_adapter import maritime_adapter
from backend.collectors.satellite_adapter import satellite_adapter
from backend.collectors.natural_events_adapter import natural_events_adapter
from backend.collectors.camera_adapter import camera_adapter
from backend.collectors.sanctions_loader import sanctions_loader

logger = logging.getLogger("localosint.collectors")


MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_RATE_LIMIT_WAIT_SECONDS = 30.0
MAX_TEXT_CHARS = 200_000
CONNECTOR_TIMEOUT_SECONDS = 60.0
MAX_PIVOT_TARGETS = 10
DEFAULT_PLAYBOOK = ["dns_doh", "rdap_bootstrap", "crtsh_ct", "ripestat_data"]

_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_PRIVATE_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home.arpa")

_HOSTS = {"Domain", "Subdomain"}
_IPS = {"IPv4Address", "IPv6Address"}

# Target types each connector can look up. Anything else is reported as SKIPPED.
CONNECTOR_TARGET_TYPES: Dict[str, Set[str]] = {
    "dns_doh": _HOSTS,
    "rdap_bootstrap": _HOSTS | _IPS | {"AutonomousSystem"},
    "crtsh_ct": _HOSTS,
    "ripestat_data": _IPS | {"AutonomousSystem"},
    "shodan_internetdb": _IPS,
    "cisa_kev": {"Vulnerability"},
    "first_epss": {"Vulnerability"},
    "gleif_lei": {"Company", "Organization"},
    "nominatim_osm": {"Location", "Company", "Organization"},
    "web_document_osint": _HOSTS,
}


class ConnectorError(Exception):
    """An upstream lookup failed, so there is no result to record."""


class BlockedAddressError(httpx.ConnectError):
    """The SSRF guard refused a destination address."""


def _is_public_ip(address: str) -> bool:
    """True only for globally routable unicast addresses, including those embedded in IPv6."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64_PREFIX:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            ip = embedded
    return ip.is_global and not ip.is_multicast


def _is_shorthand_ipv4(hostname: str) -> bool:
    """True for forms like 127.1, 0x7f.1 or 2130706433. Some systems read these as IPv4 addresses."""
    host = hostname.rstrip(".")
    if ":" in host or not re.fullmatch(r"\d+|0x[0-9a-f]*", host.rsplit(".", 1)[-1], re.IGNORECASE):
        return False
    try:
        ipaddress.IPv4Address(host)
        return False
    except ValueError:
        return True


def _resolve_public(hostname: str) -> List[str]:
    """Resolves a host and returns its addresses. Refuses if any of them is not public."""
    if _is_shorthand_ipv4(hostname):
        raise BlockedAddressError(f"SSRF guard: '{hostname}' is not a standard IPv4 address")
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses or not all(_is_public_ip(a) for a in addresses):
        raise BlockedAddressError(f"SSRF guard: '{hostname}' resolves to a non-public address")
    return addresses


def _validate_outbound_url(url: str) -> bool:
    """Rejects non-HTTP schemes, embedded credentials and hosts that resolve to non-public addresses.

    A name that does not resolve here passes this check. PinnedTransport repeats the
    check on the address it actually connects to, so such a request still cannot reach
    an internal host.
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
        hostname = (parsed.hostname or "").rstrip(".").lower()
        if parsed.scheme.lower() not in ("http", "https") or not hostname:
            return False
        if parsed.username or parsed.password:
            return False
        if hostname in ("localhost", "ip6-localhost", "ip6-loopback") or hostname.endswith(_PRIVATE_SUFFIXES):
            return False
        try:
            _resolve_public(hostname)
        except socket.gaierror:
            pass
        return True
    except (ValueError, httpx.HTTPError, OSError):
        return False


class PinnedTransport(httpx.AsyncBaseTransport):
    """Connects to the exact address that passed the SSRF check, which defeats DNS rebinding."""

    def __init__(self, inner: Optional[httpx.AsyncBaseTransport] = None) -> None:
        # No connection reuse: connections are keyed by address, and two sites can share one.
        self._inner = inner or httpx.AsyncHTTPTransport(verify=tls_context(), limits=httpx.Limits(max_keepalive_connections=0))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        hostname = request.url.host
        try:
            addresses = await asyncio.to_thread(_resolve_public, hostname)
        except socket.gaierror as exc:
            raise httpx.ConnectError(f"Could not resolve '{hostname}'") from exc
        # The Host header is already set. SNI keeps certificate checks on the real name.
        request.extensions = {**request.extensions, "sni_hostname": hostname}
        original_url = request.url
        for remaining, address in zip(range(len(addresses) - 1, -1, -1), addresses):
            request.url = original_url.copy_with(host=address)
            try:
                return await self._inner.handle_async_request(request)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if not remaining:
                    raise
        raise httpx.ConnectError(f"No address for '{hostname}'")

    async def aclose(self) -> None:
        await self._inner.aclose()


def normalize_target(query: str, target_type: str) -> str:
    """Returns the bare identifier for a target, or raises ValueError if it is malformed."""
    value = (query or "").strip()
    if target_type in _HOSTS:
        host = urllib.parse.urlparse(value if "://" in value else f"//{value}").hostname or ""
        host = canonicalize_entity("Domain", host)[0]
        if len(host) > 253 or not re.fullmatch(r"(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9-]{2,63}", host):
            raise ValueError(f"'{query}' is not a valid domain name")
        return host
    if target_type in _IPS:
        return str(ipaddress.ip_address(value))
    if target_type == "AutonomousSystem":
        match = re.fullmatch(r"(?:AS)?\s*(\d{1,10})", value, re.IGNORECASE)
        if not match:
            raise ValueError(f"'{query}' is not a valid AS number")
        return f"AS{match.group(1)}"
    if target_type == "Vulnerability":
        value = value.upper()
        if not re.fullmatch(r"CVE-\d{4}-\d{4,}", value):
            raise ValueError(f"'{query}' is not a valid CVE identifier")
        return value
    if not value or len(value) > 500:
        raise ValueError("Target must be between 1 and 500 characters")
    return value


def detect_target_type(query: str) -> str:
    """Heuristically detects target FollowTheMoney schema from query string."""
    q = query.strip()
    if not q:
        return "Domain"

    # Check IPv4
    try:
        ip = ipaddress.ip_address(q)
        return "IPv4Address" if ip.version == 4 else "IPv6Address"
    except ValueError:
        pass

    # Check ASN
    if re.match(r"^AS\d+$", q, re.IGNORECASE):
        return "AutonomousSystem"
    if q.isdigit() and len(q) <= 6:
        return "AutonomousSystem"

    # Check CVE
    if re.match(r"^CVE-\d{4}-\d+$", q, re.IGNORECASE):
        return "Vulnerability"

    # Check Email
    if re.match(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$", q):
        return "Email"

    # Check Domain / URL
    if "://" in q or ("." in q and not " " in q and len(q.split(".")[-1]) in (2, 3, 4, 5, 6)):
        return "Domain"

    return "Company"


def calculate_composite_vulnerability_risk(is_kev: bool, cvss_score: float, epss_score: float) -> int:
    """Calculates composite vulnerability risk score [0..100].
    
    Formula: Risk = min(100, I_KEV * 95 + (1 - I_KEV) * (0.6 * CVSS * 10 + 0.4 * EPSS * 100))
    """
    if is_kev:
        return 95
    base = (0.6 * float(cvss_score) * 10.0) + (0.4 * float(epss_score) * 100.0)
    return int(min(100, max(0, round(base))))


class CollectorOrchestrator:
    """Asynchronous Event Bus & Multi-Source OSINT Orchestration Engine."""

    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database
        self._http_client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def http_client(self) -> httpx.AsyncClient:
        """A client bound to the running event loop. Redirects are followed by hand, one checked hop at a time."""
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._client_loop is not loop:
            # A configured proxy does its own name resolution, so an address cannot be pinned through it.
            transport = None if urllib.request.getproxies() else PinnedTransport()
            self._http_client = httpx.AsyncClient(timeout=15.0, follow_redirects=False, transport=transport, verify=tls_context())
            self._client_loop = loop
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and self._client_loop is asyncio.get_running_loop():
            await self._http_client.aclose()
        self._http_client = None

    def is_offline(self) -> bool:
        return is_offline(self.db)

    async def _send(
        self, method: str, url: str, headers: Dict[str, str], params: Any, json_body: Any
    ) -> Tuple[int, bytes, str]:
        """Sends a request, re-checking the SSRF guard on every redirect and capping the body size."""
        for _ in range(MAX_REDIRECTS + 1):
            request = self.http_client.build_request(method, url, headers=headers, params=params, json=json_body)
            response = await self.http_client.send(request, stream=True)
            try:
                if not response.has_redirect_location:
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise ConnectorError(f"Response exceeds {MAX_RESPONSE_BYTES // (1024 * 1024)} MB")
                    return response.status_code, bytes(body), response.encoding or "utf-8"
                url = urllib.parse.urljoin(url, response.headers["location"])
                if response.status_code == 303 and method != "HEAD":
                    method, json_body = "GET", None
                params = None
            finally:
                await response.aclose()
            if not await asyncio.to_thread(_validate_outbound_url, url):
                raise BlockedAddressError("SSRF guard blocked a redirect target")
        raise ConnectorError("Too many redirects")

    async def execute_http(
        self,
        connector_id: str,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        cache_ttl: int = 3600,
    ) -> Tuple[int, Any, bool]:
        """Executes rate-limited, circuit-breaker-protected HTTP request with SQLite caching.
        
        Returns:
            (status_code: int, response_data: Any, from_cache: bool)
        """
        # SSRF Guard
        if not await asyncio.to_thread(_validate_outbound_url, url):
            logger.warning("SSRF guard blocked a request from connector %s", connector_id)
            return 400, {"error": f"SSRF Protection: URL '{url}' is forbidden"}, False

        # Build cache key
        cache_seed = f"{connector_id}:{method}:{url}:{json.dumps(params or {}, sort_keys=True)}:{json.dumps(json_body or {}, sort_keys=True)}"
        cache_key = hashlib.sha256(cache_seed.encode("utf-8")).hexdigest()
        now_epoch = time.time()

        # Check HTTP cache
        with self.db.get_connection() as conn:
            cur = conn.execute(
                "SELECT status_code, response_json, expires_epoch FROM http_cache WHERE cache_key = ?;",
                (cache_key,),
            )
            row = cur.fetchone()
            if row and row["expires_epoch"] > now_epoch:
                try:
                    return row["status_code"], json.loads(row["response_json"]), True
                except Exception:
                    pass

        settings = self.db.get_settings()
        if self.is_offline():
            return 503, {"error": "Offline mode is active", "offline": True}, False

        # Check circuit breaker
        try:
            circuit_breaker.can_execute(connector_id)
        except CircuitOpenError as e:
            return 503, {"error": str(e)}, False

        # Apply the connector's own rate limit
        with self.db.get_connection() as conn:
            row = conn.execute(
                "SELECT rate_limit_rpm FROM connector_configs WHERE connector_id = ?;", (connector_id,)
            ).fetchone()
        rpm = row["rate_limit_rpm"] if row else 30
        deadline = time.monotonic() + MAX_RATE_LIMIT_WAIT_SECONDS
        while True:
            allowed, wait_sec = rate_limiter.acquire(connector_id, rpm)
            if allowed:
                break
            if time.monotonic() + wait_sec > deadline:
                circuit_breaker.release_probe(connector_id)
                return 429, {"error": f"Local rate limit of {rpm} requests/min reached"}, False
            await asyncio.sleep(wait_sec)

        req_headers = {
            "User-Agent": settings.get("user_agent", "LocalOSINT-Workstation/3.0"),
            "Accept": "application/json",
        }
        if headers:
            req_headers.update(headers)

        try:
            status_code, body, encoding = await self._send(method, url, req_headers, params, json_body)
            try:
                data = json.loads(body)
            except ValueError:
                data = {"raw_text": body.decode(encoding, errors="replace")[:MAX_TEXT_CHARS]}

            if status_code < 400:
                circuit_breaker.record_success(connector_id)
                # Cache response
                with self.db.get_connection() as conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO http_cache (cache_key, connector_id, url, status_code, response_json, created_epoch, expires_epoch)
                        VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (cache_key, connector_id, url, status_code, json.dumps(data), now_epoch, now_epoch + cache_ttl),
                    )
                return status_code, data, False
            if status_code in (400, 404, 410, 422):
                circuit_breaker.record_success(connector_id)  # the service answered; it has no such record
            else:
                circuit_breaker.record_failure(connector_id, status_code=status_code)
            return status_code, data, False

        except (httpx.HTTPError, httpx.InvalidURL, ConnectorError, OSError) as e:
            circuit_breaker.record_failure(connector_id, status_code=500)
            return 500, {"error": str(e) or type(e).__name__}, False

    async def fetch(self, connector_id: str, url: str, **kwargs: Any) -> Any:
        """Returns the response data, None if the source has no such record, or raises ConnectorError."""
        status, data, _ = await self.execute_http(connector_id, url, **kwargs)
        if status == 404:
            return None
        if status >= 400:
            detail = data.get("error") if isinstance(data, dict) else None
            raise ConnectorError(str(detail or f"HTTP {status} from {urllib.parse.urlparse(url).hostname}"))
        return data

    # -------------------------------------------------------------------------
    # Collector Execution
    # -------------------------------------------------------------------------

    async def run_connector(
        self,
        workspace_id: str,
        connector_id: str,
        target_query: str,
        target_type: str,
        task_id: str,
    ) -> Dict[str, Any]:
        """Runs a single connector against the target query and stores discoveries."""
        def finish(status: str, message: str) -> Dict[str, Any]:
            self.db.update_task(task_id, status=status, error_message=message)
            return {"status": status, "message": message, "entities": 0, "claims": 0}

        with self.db.get_connection() as conn:
            cfg = conn.execute("SELECT * FROM connector_configs WHERE connector_id = ?;", (connector_id,)).fetchone()
        if not cfg:
            return finish("FAILED", f"Connector {connector_id} not registered")

        # Check API key if required
        enc_key = cfg["encrypted_api_key"]
        api_key = vault.decrypt(enc_key) if enc_key else ""
        if cfg["requires_api_key"] and not api_key:
            return finish("SKIPPED", f"API Key required for {cfg['display_name']}. Please configure in Settings.")

        handler = getattr(self, f"_collect_{connector_id}", None)
        if handler is None:
            return finish("SKIPPED", f"{cfg['display_name']} is listed in the catalogue but not implemented yet")
        if not cfg["enabled"]:
            return finish("SKIPPED", f"{cfg['display_name']} is disabled in Settings")
        supported = CONNECTOR_TARGET_TYPES.get(connector_id)
        if supported is not None and target_type not in supported:
            return finish("SKIPPED", f"{cfg['display_name']} does not look up {target_type} targets")

        # Check OPSEC mode
        ws = self.db.get_workspace(workspace_id)
        opsec_mode = ws.get("opsec_mode", "STANDARD") if ws else "STANDARD"
        allowed, reason = OPSECGuard.validate_request(
            target_url_or_host=cfg["base_url"],
            opsec_mode=opsec_mode,
            is_passive_connector=bool(cfg["is_passive"]),
            investigated_target=target_query,
        )
        if not allowed:
            return finish("SKIPPED", reason)

        try:
            discovered_entities, discovered_claims, raw_evidence = await handler(
                workspace_id=workspace_id,
                target_query=target_query,
                target_type=target_type,
                api_key=api_key,
                connector_cfg=dict(cfg),
            )

            return await asyncio.to_thread(
                self._store_results, workspace_id, ws, dict(cfg), target_query, task_id,
                discovered_entities, discovered_claims, raw_evidence,
            )

        except ConnectorError as e:
            return finish("SKIPPED" if self.is_offline() else "FAILED", str(e))
        except Exception as e:
            logger.exception(f"Error in connector {connector_id}")
            return finish("FAILED", f"{type(e).__name__}: {e}")

    def _store_results(
        self,
        workspace_id: str,
        ws: Optional[Dict[str, Any]],
        cfg: Dict[str, Any],
        target_query: str,
        task_id: str,
        discovered_entities: List[Dict[str, Any]],
        discovered_claims: List[Dict[str, Any]],
        raw_evidence: Any,
    ) -> Dict[str, Any]:
        """Persists one connector run: evidence, entities (staged above the threshold) and claims."""
        # Store evidence artifact
        ev = self.db.add_evidence(
            workspace_id=workspace_id,
            connector_id=cfg["connector_id"],
            upstream_lineage_family=cfg["upstream_lineage_family"],
            source_name=cfg["display_name"],
            source_url=cfg["base_url"],
            title=f"{cfg['display_name']} report on {target_query}",
            summary_text=f"Discovered {len(discovered_entities)} entities and {len(discovered_claims)} relationships for {target_query}",
            raw_payload=raw_evidence or {},
            admiralty_reliability=cfg["default_admiralty_reliability"],
        )

        # Staging threshold check
        staging_threshold = ws.get("staging_threshold", 50) if ws else 50
        total_discovered = len(discovered_entities)
        staged_count = 0

        persisted_entities: Dict[str, str] = {}
        for idx, ent in enumerate(discovered_entities):
            is_staged = 1 if (total_discovered > staging_threshold and idx >= staging_threshold) else 0
            if is_staged:
                staged_count += 1

            created = self.db.upsert_entity(
                workspace_id=workspace_id,
                ftm_schema=ent["ftm_schema"],
                raw_value=ent["raw_value"],
                display_label=ent.get("display_label"),
                is_staged=is_staged,
                risk_score=ent.get("risk_score", 0),
                latitude=ent.get("latitude"),
                longitude=ent.get("longitude"),
                properties=ent.get("properties"),
            )
            persisted_entities[f"{ent['ftm_schema']}:{ent['raw_value']}"] = created["id"]

        # Store claims
        persisted_claim_count = 0
        for clm in discovered_claims:
            s_id = persisted_entities.get(f"{clm['subject_schema']}:{clm['subject_value']}")
            o_id = persisted_entities.get(f"{clm['object_schema']}:{clm['object_value']}")
            if s_id:
                self.db.add_claim(
                    workspace_id=workspace_id,
                    subject_entity_id=s_id,
                    predicate=clm["predicate"],
                    object_entity_id=o_id,
                    object_literal=clm.get("object_literal", ""),
                    epistemic_status=clm.get("epistemic_status", "OBSERVED_FACT"),
                    evidence_ids=[ev["id"]],
                )
                persisted_claim_count += 1

        self.db.update_task(
            task_id=task_id,
            status="COMPLETED",
            progress=100,
            entities_found=total_discovered,
            claims_found=persisted_claim_count,
            staged_count=staged_count,
            result_summary={"entities": total_discovered, "claims": persisted_claim_count, "evidence_id": ev["id"]},
        )
        return {
            "status": "COMPLETED",
            "entities": total_discovered,
            "claims": persisted_claim_count,
            "staged": staged_count,
            "active": [(e["ftm_schema"], e["raw_value"]) for e in discovered_entities[:max(staging_threshold, 0)]],
        }

    # -------------------------------------------------------------------------
    # Individual Connector Implementations
    # -------------------------------------------------------------------------

    async def _collect_dns_doh(self, workspace_id: str, target_query: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """Cloudflare DNS-over-HTTPS resolution (A, AAAA, MX, NS)."""
        domain = normalize_target(target_query, "Domain")
        entities: List[Dict] = [{"ftm_schema": "Domain", "raw_value": domain}]
        claims: List[Dict] = []
        raw_evidence: Dict[str, Any] = {"records": {}}

        # The answer section can also hold CNAME records, so each record's own type is checked.
        record_types = {"A": 1, "AAAA": 28, "MX": 15, "NS": 2}
        for qtype, type_code in record_types.items():
            data = await self.fetch(
                "dns_doh",
                "https://cloudflare-dns.com/dns-query",
                params={"name": domain, "type": qtype},
                headers={"Accept": "application/dns-json"},
            )
            answers = data.get("Answer", []) if isinstance(data, dict) else []
            raw_evidence["records"][qtype] = answers
            for ans in answers:
                value = str(ans.get("data", "")).strip()
                if ans.get("type") != type_code or not value:
                    continue
                if qtype in ("A", "AAAA"):
                    schema, predicate = ("IPv4Address" if qtype == "A" else "IPv6Address"), "RESOLVES_TO"
                elif qtype == "MX":
                    schema, predicate, value = "Domain", "HAS_MAIL_SERVER", value.split()[-1].rstrip(".")
                else:
                    schema, predicate, value = "Domain", "HAS_NAME_SERVER", value.rstrip(".")
                if value:
                    entities.append({"ftm_schema": schema, "raw_value": value})
                    claims.append({
                        "subject_schema": "Domain", "subject_value": domain,
                        "predicate": predicate,
                        "object_schema": schema, "object_value": value,
                    })

        return entities, claims, raw_evidence

    async def _collect_rdap_bootstrap(self, workspace_id: str, target_query: str, target_type: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """RDAP registration lookup for domains, IP addresses and AS numbers."""
        clean = normalize_target(target_query, target_type)
        if target_type == "AutonomousSystem":
            path = f"autnum/{clean[2:]}"
        elif target_type in _IPS:
            path = f"ip/{clean}"
        else:
            path = f"domain/{clean}"

        entities: List[Dict] = [{"ftm_schema": target_type, "raw_value": clean}]
        claims: List[Dict] = []
        data = await self.fetch("rdap_bootstrap", f"https://rdap.org/{path}")

        # Abuse and technical contacts are neither owners nor registrars, so they stay in the evidence only.
        predicates = {"registrant": "OWNED_BY", "registrar": "REGISTERED_BY"}
        for ent in (data or {}).get("entities", []) if isinstance(data, dict) else []:
            name = self._rdap_name(ent)
            for role in ent.get("roles", []):
                if role in predicates and name:
                    entities.append({"ftm_schema": "Company", "raw_value": name})
                    claims.append({
                        "subject_schema": target_type, "subject_value": clean,
                        "predicate": predicates[role],
                        "object_schema": "Company", "object_value": name,
                    })

        return entities, claims, data if isinstance(data, dict) else {}

    @staticmethod
    def _rdap_name(entity: Dict[str, Any]) -> str:
        """The formatted name from an RDAP jCard, or the registry handle."""
        vcard = entity.get("vcardArray") or []
        for field in vcard[1] if len(vcard) > 1 else []:
            if len(field) > 3 and field[0] == "fn" and isinstance(field[3], str) and field[3].strip():
                return field[3].strip()
        return entity.get("handle") or ""

    async def _collect_crtsh_ct(self, workspace_id: str, target_query: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """crt.sh Certificate Transparency subdomains and certificates."""
        domain = normalize_target(target_query, "Domain")
        entities: List[Dict] = [{"ftm_schema": "Domain", "raw_value": domain}]
        claims: List[Dict] = []

        data = await self.fetch("crtsh_ct", "https://crt.sh", params={"q": f"%.{domain}", "output": "json"})

        subdomains: Set[str] = set()
        if isinstance(data, list):
            for cert in data[:100]:  # limit to 100 certs
                name_val = cert.get("name_value", "")
                for sub in name_val.split("\n"):
                    sub = sub.strip().lower().removeprefix("*.")
                    if sub and sub != domain and sub.endswith("." + domain):
                        subdomains.add(sub)

        for sub in sorted(list(subdomains)):
            entities.append({"ftm_schema": "Subdomain", "raw_value": sub})
            claims.append({
                "subject_schema": "Subdomain", "subject_value": sub,
                "predicate": "SUBDOMAIN_OF",
                "object_schema": "Domain", "object_value": domain,
            })

        return entities, claims, {"total_certs": len(data) if isinstance(data, list) else 0, "subdomains": sorted(subdomains)}

    async def _collect_ripestat_data(self, workspace_id: str, target_query: str, target_type: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """RIPEstat: the holder of an AS number, or the AS and prefix that announce an IP address."""
        clean = normalize_target(target_query, target_type)
        entities: List[Dict] = [{"ftm_schema": target_type, "raw_value": clean}]
        claims: List[Dict] = []

        call = "as-overview" if target_type == "AutonomousSystem" else "network-info"
        data = await self.fetch(
            "ripestat_data", f"https://stat.ripe.net/data/{call}/data.json", params={"resource": clean}
        )
        result = (data.get("data") or {}) if isinstance(data, dict) else {}

        if target_type == "AutonomousSystem":
            holder = result.get("holder")
            if holder:
                entities.append({"ftm_schema": "Company", "raw_value": holder})
                claims.append({
                    "subject_schema": "AutonomousSystem", "subject_value": clean,
                    "predicate": "MANAGED_BY",
                    "object_schema": "Company", "object_value": holder,
                })
        else:
            if result.get("prefix"):
                entities[0]["properties"] = {"announced_prefix": result["prefix"]}
            for number in result.get("asns") or []:
                asn = f"AS{number}"
                entities.append({"ftm_schema": "AutonomousSystem", "raw_value": asn})
                claims.append({
                    "subject_schema": target_type, "subject_value": clean,
                    "predicate": "ROUTED_BY",
                    "object_schema": "AutonomousSystem", "object_value": asn,
                })

        return entities, claims, data if isinstance(data, dict) else {}

    async def _collect_shodan_internetdb(self, workspace_id: str, target_query: str, target_type: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """Shodan InternetDB keyless open ports, hostnames, and known CVEs."""
        ip = normalize_target(target_query, target_type)
        entities: List[Dict] = [{"ftm_schema": target_type, "raw_value": ip}]
        claims: List[Dict] = []

        data = await self.fetch("shodan_internetdb", f"https://internetdb.shodan.io/{ip}")

        if isinstance(data, dict):
            entities[0]["properties"] = {"open_ports": data.get("ports", [])}
            vulns = data.get("vulns", [])
            hostnames = data.get("hostnames", [])

            for h in hostnames:
                entities.append({"ftm_schema": "Domain", "raw_value": h})
                claims.append({
                    "subject_schema": "Domain", "subject_value": h,
                    "predicate": "RESOLVES_TO",
                    "object_schema": target_type, "object_value": ip,
                })

            for cve in vulns:
                entities.append({"ftm_schema": "Vulnerability", "raw_value": cve, "risk_score": 75})
                claims.append({
                    "subject_schema": target_type, "subject_value": ip,
                    "predicate": "VULNERABLE_TO",
                    "epistemic_status": "DERIVED_INFERENCE",  # inferred from service banners, not tested
                    "object_schema": "Vulnerability", "object_value": cve,
                })

        return entities, claims, data if isinstance(data, dict) else {}

    async def _collect_cisa_kev(self, workspace_id: str, target_query: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """CISA Known Exploited Vulnerabilities catalog."""
        clean = target_query.upper().strip()
        entities: List[Dict] = []
        claims: List[Dict] = []

        data = await self.fetch(
            "cisa_kev",
            "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json",
            cache_ttl=86400,
        )

        matched_vuln = None
        if isinstance(data, dict):
            for v in data.get("vulnerabilities", []):
                if v.get("cveID", "").upper() == clean:
                    matched_vuln = v
                    break

        if matched_vuln:
            cve_id = matched_vuln["cveID"]
            vendor = matched_vuln.get("vendorProject", "")
            product = matched_vuln.get("product", "")
            risk = calculate_composite_vulnerability_risk(is_kev=True, cvss_score=9.0, epss_score=0.85)

            entities.append({
                "ftm_schema": "Vulnerability",
                "raw_value": cve_id,
                "display_label": f"{cve_id} ({vendor} {product}) [CISA KEV]",
                "risk_score": risk,
            })
            if vendor:
                entities.append({"ftm_schema": "Company", "raw_value": vendor})
                claims.append({
                    "subject_schema": "Vulnerability", "subject_value": cve_id,
                    "predicate": "AFFECTS_VENDOR",
                    "object_schema": "Company", "object_value": vendor,
                })

        return entities, claims, matched_vuln or {}

    async def _collect_first_epss(self, workspace_id: str, target_query: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """FIRST.org Exploit Prediction Scoring System."""
        clean = target_query.upper().strip()
        entities: List[Dict] = []
        claims: List[Dict] = []

        data = await self.fetch(
            "first_epss",
            "https://api.first.org/data/v1/epss",
            params={"cve": clean},
        )

        epss_info = {}
        if isinstance(data, dict):
            entries = data.get("data", [])
            if entries:
                epss_info = entries[0]
                prob = float(epss_info.get("epss", 0.0))
                entities.append({
                    "ftm_schema": "Vulnerability",
                    "raw_value": clean,
                    "risk_score": int(prob * 100),
                    "properties": {"epss_score": prob, "epss_percentile": float(epss_info.get("percentile", 0.0))},
                })

        return entities, claims, epss_info

    async def _collect_gleif_lei(self, workspace_id: str, target_query: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """GLEIF Corporate LEI Level 1 & Level 2 Ownership records."""
        entities: List[Dict] = [{"ftm_schema": "Company", "raw_value": target_query}]
        claims: List[Dict] = []

        data = await self.fetch(
            "gleif_lei",
            "https://api.gleif.org/api/v1/lei-records",
            params={"filter[entity.legalName]": target_query, "page[size]": 5},
        )

        if isinstance(data, dict):
            for rec in data.get("data", []):
                attrs = rec.get("attributes", {})
                ent_info = attrs.get("entity", {})
                legal_name = ent_info.get("legalName", {}).get("name")
                lei = attrs.get("lei")
                country = ent_info.get("legalAddress", {}).get("country")
                if legal_name:
                    entities.append({
                        "ftm_schema": "Company",
                        "raw_value": legal_name,
                        "properties": {"lei": lei, "country": country},
                    })
                    # A name search returns candidates, which is not proof that they are the same company.
                    if canonicalize_entity("Company", legal_name)[0] != canonicalize_entity("Company", target_query)[0]:
                        claims.append({
                            "subject_schema": "Company", "subject_value": target_query,
                            "predicate": "NAME_MATCHES",
                            "epistemic_status": "DERIVED_INFERENCE",
                            "object_schema": "Company", "object_value": legal_name,
                        })

        return entities, claims, data if isinstance(data, dict) else {}

    async def _collect_nominatim_osm(self, workspace_id: str, target_query: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """OpenStreetMap Nominatim Geocoding."""
        entities: List[Dict] = []
        claims: List[Dict] = []

        data = await self.fetch(
            "nominatim_osm",
            "https://nominatim.openstreetmap.org/search",
            params={"q": target_query, "format": "json", "limit": 1},
        )

        if isinstance(data, list) and data:
            loc = data[0]
            lat = float(loc.get("lat", 0.0))
            lon = float(loc.get("lon", 0.0))
            disp_name = loc.get("display_name", target_query)

            entities.append({
                "ftm_schema": "Location",
                "raw_value": disp_name,
                "display_label": disp_name[:40],
                "latitude": lat,
                "longitude": lon,
            })

        return entities, claims, data[0] if (isinstance(data, list) and data) else {}

    async def _collect_web_document_osint(self, workspace_id: str, target_query: str, **kwargs) -> Tuple[List[Dict], List[Dict], Dict]:
        """Fetches web document and extracts observables with strict SSRF validation."""
        entities: List[Dict] = []
        claims: List[Dict] = []
        url = target_query if "://" in target_query else f"https://{target_query}"
        data = await self.fetch("web_document_osint", url)
        if isinstance(data, dict):
            raw_text = data.get("raw_text", "")
            extracted = extractor.extract_all(raw_text)
            for schema, values in extracted.items():
                if schema in ("simhash_64", "DGA_Domains"):
                    continue
                for val in values:
                    entities.append({"ftm_schema": schema, "raw_value": val})
        return entities, claims, data if isinstance(data, dict) else {}

    # -------------------------------------------------------------------------
    # Playbook Workflow Execution & BFS Pivoting
    # -------------------------------------------------------------------------

    async def run_playbook(
        self,
        workspace_id: str,
        target_query: str,
        target_type: str = "AUTO",
        connectors: Optional[List[str]] = None,
        pivot_depth: int = 1,
    ) -> Dict[str, Any]:
        """Runs the selected connectors on the target, then pivots breadth-first on what they find.

        Pivoting is bounded by the workspace's max_pivot_depth and MAX_PIVOT_TARGETS, and only
        follows hosts under the target or the workspace scope, and the addresses they resolve to.
        """
        ws = await asyncio.to_thread(self.db.get_workspace, workspace_id)
        if ws is None:
            raise NotFoundError(f"Workspace {workspace_id} not found")
        resolved_type = detect_target_type(target_query) if target_type in (None, "", "AUTO") else target_type
        root = normalize_target(target_query, resolved_type)
        selected_connectors = connectors or DEFAULT_PLAYBOOK
        max_depth = max(0, min(pivot_depth, ws["max_pivot_depth"]))
        scope = [d.lower() for d in ws["scope_domains"]] + ([root] if resolved_type in _HOSTS else [])

        # The target itself belongs in the case even if every lookup fails.
        await asyncio.to_thread(self.db.upsert_entity, workspace_id, resolved_type, root)

        seen: Set[Tuple[str, str]] = {(resolved_type, root)}
        frontier: List[Tuple[str, str]] = [(resolved_type, root)]
        total_entities = total_claims = staged_entities = 0
        executed_tasks: List[str] = []
        outcomes: List[Dict[str, Any]] = []

        for depth in range(max_depth + 1):
            jobs = []
            for schema, value in frontier:
                for cid in selected_connectors:
                    if depth > 0 and schema not in CONNECTOR_TARGET_TYPES.get(cid, {schema}):
                        continue
                    # Only the page fetcher needs the full URL rather than the bare host.
                    query = target_query.strip() if depth == 0 and cid == "web_document_osint" else value
                    task = self.db.create_task(
                        workspace_id=workspace_id, connector_id=cid, target_query=query,
                        target_type=schema, pivot_depth=depth,
                    )
                    executed_tasks.append(task["id"])
                    jobs.append((cid, self._run_with_timeout(workspace_id, cid, query, schema, task["id"])))

            results = await asyncio.gather(*(job for _, job in jobs))
            discovered: List[Tuple[str, str]] = []
            for (cid, _), res in zip(jobs, results):
                total_entities += res.get("entities", 0)
                total_claims += res.get("claims", 0)
                staged_entities += res.get("staged", 0)
                discovered.extend(res.get("active", []))
                if depth == 0:
                    outcomes.append({"connector_id": cid, "status": res["status"], "message": res.get("message", "")})

            budget = MAX_PIVOT_TARGETS + 1 - len(seen)
            frontier = self._pivot_targets(discovered, scope, seen, budget)
            seen.update(frontier)
            if not frontier:
                break

        return {
            "workspace_id": workspace_id,
            "target_query": target_query,
            "target_type": resolved_type,
            "pivot_depth": max_depth,
            "targets_examined": len(seen),
            "connector_results": outcomes,
            "tasks_executed": len(executed_tasks),
            "total_entities_discovered": total_entities,
            "total_claims_created": total_claims,
            "staged_entities": staged_entities,
            "status": "COMPLETED",
        }

    async def _run_with_timeout(
        self, workspace_id: str, connector_id: str, query: str, schema: str, task_id: str
    ) -> Dict[str, Any]:
        try:
            return await asyncio.wait_for(
                self.run_connector(workspace_id, connector_id, query, schema, task_id), CONNECTOR_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            message = f"Timed out after {CONNECTOR_TIMEOUT_SECONDS:.0f}s"
            self.db.update_task(task_id, status="FAILED", error_message=message)
            return {"status": "FAILED", "message": message, "entities": 0, "claims": 0}

    @staticmethod
    def _pivot_targets(
        discovered: List[Tuple[str, str]], scope: List[str], seen: Set[Tuple[str, str]], budget: int
    ) -> List[Tuple[str, str]]:
        """Chooses which discoveries to look up next: in-scope hosts and addresses, never shared infrastructure."""
        targets: List[Tuple[str, str]] = []
        for schema, raw in discovered:
            if len(targets) >= budget:
                break
            if schema not in _HOSTS | _IPS:
                continue
            value, _, is_shared = canonicalize_entity(schema, raw)
            if is_shared or (schema, value) in seen or (schema, value) in targets:
                continue
            if schema in _HOSTS and not any(value == d or value.endswith("." + d) for d in scope):
                continue
            targets.append((schema, value))
        return targets

    # Alias for specification compatibility
    run_investigation_workflow = run_playbook

    def run_all_geospatial_collectors(
        self,
        bbox: Optional[Tuple[float, float, float, float]] = None,
        max_workers: int = 8,
    ) -> Dict[str, Any]:
        """Runs the aviation, maritime, orbital, hazard, camera and sanctions collectors concurrently.

        Returns {layer: {"count": int, "live": bool}}. `live` is False when only bundled sample data was available.
        """
        results: Dict[str, Dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_layer = {
                executor.submit(aviation_adapter.fetch_live_flights, bbox): "aviation",
                executor.submit(maritime_adapter.fetch_live_vessels, bbox): "maritime",
                executor.submit(satellite_adapter.fetch_live_satellites): "satellites",
                executor.submit(natural_events_adapter.fetch_live_events): "natural_events",
                executor.submit(camera_adapter.fetch_cameras, bbox): "cameras",
                executor.submit(sanctions_loader.load_sanctions): "sanctions",
            }
            for future in concurrent.futures.as_completed(future_to_layer):
                layer = future_to_layer[future]
                try:
                    res = future.result()
                    if isinstance(res, list):
                        live = any(t["telemetry_status"] != "OFFLINE_BOOTSTRAP" for t in res)
                        results[layer] = {"count": len(res), "live": live}
                    else:
                        results[layer] = {"count": res, "live": sanctions_loader.source == "LIVE"}
                except Exception as e:
                    logger.warning(f"Collector for {layer} failed: {e}")
                    results[layer] = {"count": 0, "live": False}
        return results


# Singleton
orchestrator = CollectorOrchestrator()
