"""backend/exporters.py - Multi-Format Export Engine (JSON, CSV, STIX 2.1, FtM JSONL, W3C PROV).

The FtM output is FollowTheMoney-style JSON Lines: it uses this project's own schema names.
"""

from __future__ import annotations

import csv
import datetime
import io
import json
import re
import uuid
from typing import Any, Dict, List

from backend.core.database import DatabaseManager, db


def _csv_safe(value: Any) -> Any:
    """Stops spreadsheet programs from running collected text as a formula."""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def _stix_time(value: Any) -> str:
    try:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        dt = datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


# Schemas with a direct STIX cyber-observable equivalent
STIX_VALUE_OBSERVABLES = {
    "Domain": "domain-name",
    "Subdomain": "domain-name",
    "IPv4Address": "ipv4-addr",
    "IPv6Address": "ipv6-addr",
    "URL": "url",
    "Email": "email-addr",
}
STIX_HASHES = {"MD5": "MD5", "SHA1": "SHA-1", "SHA256": "SHA-256"}
INDICATOR_RISK_THRESHOLD = 70


def export_workspace_json(workspace_id: str, database: DatabaseManager = db) -> Dict[str, Any]:
    """Exports full workspace bundle with entities, claims, evidence, and audit logs."""
    ws = database.get_workspace(workspace_id)
    if not ws:
        raise ValueError(f"Workspace {workspace_id} not found")

    entities = database.list_entities(workspace_id=workspace_id, include_staged=True, limit=10000)
    claims = database.list_claims(workspace_id=workspace_id, limit=20000)
    evidence = database.list_evidence(workspace_id=workspace_id, limit=5000)
    reports = database.list_reports(workspace_id=workspace_id)

    return {
        "version": "2.0.0",
        "format": "LocalOSINT_Workspace_JSON",
        "workspace": ws,
        "entities": entities,
        "claims": claims,
        "evidence_artifacts": evidence,
        "reports": reports,
    }


def export_workspace_csv(workspace_id: str, database: DatabaseManager = db) -> str:
    """Exports workspace entities as standard CSV format."""
    entities = database.list_entities(workspace_id=workspace_id, include_staged=True, limit=20000)
    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "id", "ftm_schema", "canonical_value", "display_label",
        "sl_belief", "risk_score", "is_staged", "is_shared_infra",
        "independent_sources", "first_seen_at", "last_seen_at"
    ])

    for e in entities:
        writer.writerow([_csv_safe(v) for v in (
            e["id"], e["ftm_schema"], e["canonical_value"], e["display_label"],
            e.get("sl_belief", 0.75), e.get("risk_score", 0),
            e.get("is_staged", 0), e.get("is_shared_infra", 0),
            e.get("independent_source_count", 1),
            e.get("first_seen_at", ""), e.get("last_seen_at", ""),
        )])

    return output.getvalue()


def export_workspace_stix(workspace_id: str, database: DatabaseManager = db) -> Dict[str, Any]:
    """Exports workspace knowledge graph as an OASIS STIX 2.1 JSON bundle."""
    ws = database.get_workspace(workspace_id)
    if not ws:
        raise ValueError(f"Workspace {workspace_id} not found")

    entities = database.list_entities(workspace_id=workspace_id, include_staged=False, limit=5000)
    claims = database.list_claims(workspace_id=workspace_id, limit=10000)
    stix_objects: List[Dict[str, Any]] = []
    stix_id_map: Dict[str, str] = {}

    # Observables carry no timestamps; domain and relationship objects require them
    for e in entities:
        schema, val, lbl = e["ftm_schema"], e["canonical_value"], e["display_label"]
        uid = uuid.uuid5(uuid.NAMESPACE_DNS, f"{workspace_id}:{e['id']}")
        dated = {"created": _stix_time(e.get("first_seen_at")), "modified": _stix_time(e.get("last_seen_at"))}
        asn = val.upper().removeprefix("AS")
        pattern = None

        if schema in STIX_VALUE_OBSERVABLES:
            stix_type = STIX_VALUE_OBSERVABLES[schema]
            obj: Dict[str, Any] = {"type": stix_type, "value": val}
            escaped = val.replace("\\", "\\\\").replace("'", "\\'")
            pattern = f"[{stix_type}:value = '{escaped}']"
        elif schema in STIX_HASHES:
            obj = {"type": "file", "hashes": {STIX_HASHES[schema]: val}}
            pattern = f"[file:hashes.'{STIX_HASHES[schema]}' = '{val}']"
        elif schema == "AutonomousSystem" and asn.isdigit():
            obj = {"type": "autonomous-system", "number": int(asn), "name": lbl}
        elif schema == "Vulnerability":
            obj = {"type": "vulnerability", **dated, "name": val, "description": lbl}
        elif schema in ("Company", "Organization", "Person"):
            identity_class = "individual" if schema == "Person" else "organization"
            obj = {"type": "identity", **dated, "name": lbl, "identity_class": identity_class}
        else:
            obj = {"type": "x-localosint-entity", **dated, "name": lbl, "entity_schema": schema, "value": val}

        obj = {"type": obj.pop("type"), "spec_version": "2.1", "id": "", **obj}
        obj["id"] = f"{obj['type']}--{uid}"
        stix_id_map[e["id"]] = obj["id"]
        stix_objects.append(obj)

        if pattern and (e.get("risk_score") or 0) >= INDICATOR_RISK_THRESHOLD:
            stix_objects.append({
                "type": "indicator",
                "spec_version": "2.1",
                "id": f"indicator--{uid}",
                **dated,
                "name": lbl,
                "description": f"Observable with risk score {e['risk_score']}",
                "pattern": pattern,
                "pattern_type": "stix",
                "valid_from": dated["created"],
            })

    # Map claims to STIX Relationship Objects (SROs)
    for c in claims:
        s_id = stix_id_map.get(c["subject_entity_id"])
        o_id = stix_id_map.get(c.get("object_entity_id", ""))
        if s_id and o_id:
            rel_uid = uuid.uuid5(uuid.NAMESPACE_DNS, f"{c['id']}")
            rel_sro = {
                "type": "relationship",
                "spec_version": "2.1",
                "id": f"relationship--{rel_uid}",
                "created": _stix_time(c.get("first_observed_at")),
                "modified": _stix_time(c.get("last_observed_at")),
                "relationship_type": re.sub(r"[^a-z0-9]+", "-", c["predicate"].lower()).strip("-") or "related-to",
                "source_ref": s_id,
                "target_ref": o_id,
                "confidence": int(c.get("sl_belief", 0.75) * 100),
            }
            stix_objects.append(rel_sro)

    return {
        "type": "bundle",
        "id": f"bundle--{uuid.uuid4()}",
        "objects": stix_objects,
    }


def export_workspace_ftm(workspace_id: str, database: DatabaseManager = db) -> str:
    """Exports entities in FollowTheMoney (FtM) JSON Lines format."""
    entities = database.list_entities(workspace_id=workspace_id, include_staged=False, limit=10000)
    lines = []
    for e in entities:
        ftm_rec = {
            "id": e["id"],
            "schema": e["ftm_schema"],
            "properties": {
                "name": [e["display_label"]],
                "canonical": [e["canonical_value"]],
            },
        }
        lines.append(json.dumps(ftm_rec))
    return "\n".join(lines)


def export_workspace_prov(workspace_id: str, database: DatabaseManager = db) -> Dict[str, Any]:
    """Exports evidence artifacts and their derivations as W3C PROV-JSON."""
    evidence = database.list_evidence(workspace_id=workspace_id, limit=5000)

    prov_entities = {}
    prov_agents = {}
    prov_derivations = {}

    for ev in evidence:
        prov_entities[ev["id"]] = {
            "prov:type": "osint:EvidenceArtifact",
            "osint:source_name": ev["source_name"],
            "osint:upstream_lineage_family": ev["upstream_lineage_family"],
            "osint:payload_sha256": ev["payload_sha256"],
            "osint:observed_at": ev["observed_at"],
            "osint:admiralty": f"{ev['admiralty_reliability']}{ev['admiralty_credibility']}",
        }
        agent_id = f"agent:{ev['connector_id']}"
        prov_agents[agent_id] = {
            "prov:type": "prov:SoftwareAgent",
            "osint:connector": ev["connector_id"],
        }
        if ev.get("parent_evidence_id"):
            der_id = f"der_{ev['id']}"
            prov_derivations[der_id] = {
                "prov:generatedEntity": ev["id"],
                "prov:usedEntity": ev["parent_evidence_id"],
            }

    return {
        "prefix": {
            "prov": "http://www.w3.org/ns/prov#",
            "osint": "https://github.com/Manan7289/OSINT/prov#",
        },
        "entity": prov_entities,
        "agent": prov_agents,
        "wasDerivedFrom": prov_derivations,
    }
