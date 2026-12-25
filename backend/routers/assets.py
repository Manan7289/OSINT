"""backend/routers/assets.py - Tracked assets, their promotion into a case, and the case view behind the inspector.

Everything is read from the database. What is not recorded is reported as missing, never filled in.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from backend.collectors.sanctions_loader import sanctions_loader
from backend.collectors.sweep_delta import parse_polygon, point_in_polygon
from backend.core.database import db
from backend.core.ontology import canonicalize_entity
from backend.core.spatiotemporal import current_telemetry_status, position_age_minutes
from backend.intel.geography import geography

router = APIRouter(tags=["Assets"])

SCHEMAS = {"aircraft": "Aircraft", "vessel": "Vessel", "satellite": "Satellite", "camera": "Camera"}
MAX_FIXES, MAX_NODES = 200, 60

Opinion = Tuple[float, float, float, float]


def confidence_of(status: str) -> Tuple[str, Opinion, str]:
    """Admiralty code, opinion and epistemic status for a position report of this kind."""
    if status == "LIVE":
        return "B2", (0.75, 0.00, 0.25, 0.50), "OBSERVED_FACT"
    if status == "ORBITAL_PROPAGATED":
        return "B2", (0.75, 0.00, 0.25, 0.50), "DERIVED_INFERENCE"
    return "F6", (0.10, 0.00, 0.90, 0.50), "UNVERIFIED_CLAIM"


def sanction_match(asset_id: str, meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The matching record of the sanctions list and the identifier that matched."""
    kind, _, native = asset_id.partition(":")
    candidates = {
        "aircraft": [("icao24", native), ("tail_number", meta.get("registration") or meta.get("callsign"))],
        "vessel": [("mmsi", native), ("imo", meta.get("imo")), ("name", meta.get("reported_name"))],
    }.get(kind, [])
    for field, value in candidates:
        record = sanctions_loader.match_asset(**{field: str(value)}) if value else None
        if record:
            source = db.get_settings().get("sanctions_source", "SAMPLE")
            return {"matched_on": field, "matched_value": str(value), "record": {k: record.get(k) for k in ("sanction_id", "sdn_name", "sdn_type", "program", "flag_country", "remarks")},
                    "list": "OFAC SDN list" if source == "LIVE" else "Bundled sample list", "list_is_sample": source != "LIVE", "list_date": db.get_settings().get("sanctions_fetched_at")}
    return None


def find_case_entity(workspace_id: str, asset_id: str) -> Optional[Dict[str, Any]]:
    kind, _, native = asset_id.partition(":")
    if kind not in SCHEMAS or not workspace_id:
        return None
    with db.get_connection() as conn:
        row = conn.execute("SELECT id FROM entities WHERE workspace_id = ? AND ftm_schema = ? AND canonical_value = ?;",
                           (workspace_id, SCHEMAS[kind], canonicalize_entity(SCHEMAS[kind], native)[0])).fetchone()
    return db.get_entity(row["id"]) if row else None


@router.get("/api/v1/assets/{asset_id}/dossier")
def asset_dossier(asset_id: str, workspace_id: Optional[str] = Query(None)) -> Dict[str, Any]:
    """Track facts of one asset. It needs no case and creates none."""
    fixes = db.query_geo_tracks(entity_id=asset_id, limit=MAX_FIXES)
    if not fixes:
        raise HTTPException(status_code=404, detail="Nothing was ever recorded for this asset")
    # A real report wins over a bundled sample of the same asset
    real = [f for f in fixes if f["telemetry_status"] != "OFFLINE_BOOTSTRAP"]
    fixes = real or fixes
    latest, meta = fixes[0], fixes[0]["metadata"]
    kind = asset_id.partition(":")[0]
    country, admin1 = geography.locate(latest["lat"], latest["lon"])
    with db.get_connection() as conn:
        deltas = [dict(r) for r in conn.execute("SELECT delta_id, delta_type, severity, title, description, created_at FROM sweep_deltas WHERE entity_id = ? ORDER BY created_at DESC LIMIT 20;", (asset_id,))]
        total = conn.execute("SELECT COUNT(*) FROM geo_tracks WHERE entity_id = ?;", (asset_id,)).fetchone()[0]
    fences = []
    for fence in db.list_geofences():
        try:
            if point_in_polygon(latest["lat"], latest["lon"], parse_polygon(fence["polygon_geojson"])):
                fences.append({"geofence_id": fence["geofence_id"], "name": fence["name"]})
        except ValueError:
            continue
    entity = find_case_entity(workspace_id or "", asset_id)
    hidden = {"display_label", "source_network"}
    return {
        "asset_id": asset_id, "kind": kind.upper(), "label": latest["display_label"], "source": meta.get("source_network") or "Not recorded",
        "data_state": "SAMPLE" if latest["telemetry_status"] == "OFFLINE_BOOTSTRAP" else {"LIVE": "LIVE", "ORBITAL_PROPAGATED": "DERIVED"}.get(current_telemetry_status(latest), "STALE"),
        "latest": {**{k: latest[k] for k in ("lat", "lon", "altitude_m", "speed_kts", "heading_deg", "observed_at", "telemetry_status", "squawk", "is_military", "is_sanctioned")},
                   "age_minutes": round(position_age_minutes(latest), 1)},
        "region": {"country": geography.region(country).name if country else None, "admin1": geography.region(admin1).name if admin1 else None, "country_id": country, "admin1_id": admin1},
        "details": {k: v for k, v in meta.items() if k not in hidden and v not in (None, "", [], {})},
        "fixes": [{k: f[k] for k in ("lat", "lon", "altitude_m", "speed_kts", "heading_deg", "observed_at", "telemetry_status")} for f in fixes], "fix_count": total,
        "sanction": sanction_match(asset_id, meta), "deltas": deltas, "geofences": fences, "promotable": kind in SCHEMAS,
        "case_entity": {"id": entity["id"], "label": entity["display_label"]} if entity else None,
    }


class PromoteRequest(BaseModel):
    workspace_id: str


@router.post("/api/v1/assets/{asset_id}/promote")
def promote_asset(asset_id: str, req: PromoteRequest) -> Dict[str, Any]:
    """Adds an asset to a case with its evidence. Repeating it with the same position adds nothing."""
    kind, _, native = asset_id.partition(":")
    if kind not in SCHEMAS or not native:
        raise HTTPException(status_code=422, detail="Only aircraft, vessels, satellites and cameras can be added to a case")
    if not db.get_workspace(req.workspace_id):
        raise HTTPException(status_code=404, detail="Workspace not found")
    dossier = asset_dossier(asset_id, req.workspace_id)
    latest, match = dossier["latest"], dossier["sanction"]
    code, opinion, status = confidence_of(latest["telemetry_status"])
    existing = find_case_entity(req.workspace_id, asset_id)

    entity = db.upsert_entity(
        req.workspace_id, SCHEMAS[kind], native, display_label=dossier["label"], sl_opinion=opinion, admiralty_code=code, latitude=latest["lat"], longitude=latest["lon"],
        location_label=", ".join(p for p in (dossier["region"]["admin1"], dossier["region"]["country"]) if p),
        properties={"asset_id": asset_id, "observed_at": latest["observed_at"], "telemetry_status": latest["telemetry_status"], **dossier["details"]}, tags=["tracked-asset"])

    evidence, new_evidence = _evidence_once(
        req.workspace_id, "asset_track", dossier["source"], dossier["source"], f"Position report: {dossier['label']}",
        f"{latest['lat']:.4f}, {latest['lon']:.4f} at {latest['observed_at']}", {"asset_id": asset_id, **{k: v for k, v in latest.items() if k != "age_minutes"}, "details": dossier["details"]}, code)
    facts = [("HAS_IDENTIFIER", asset_id, None), ("LAST_SEEN_AT", f"{latest['lat']:.4f}, {latest['lon']:.4f}", latest["observed_at"])]
    if dossier["label"] not in (asset_id, native):
        facts.append(("REPORTED_NAME", dossier["label"], None))
    claims = [db.add_claim(req.workspace_id, entity["id"], predicate, object_literal=value, epistemic_status=status, sl_opinion=opinion, valid_from=since, evidence_ids=[evidence["id"]])
              for predicate, value, since in facts]
    if match:
        code2, opinion2, status2 = confidence_of("OFFLINE_BOOTSTRAP") if match["list_is_sample"] else ("A2", opinion, "DERIVED_INFERENCE")
        listed, added = _evidence_once(
            req.workspace_id, "sanctions_list", "OFAC" if not match["list_is_sample"] else "Bundled sample list", match["list"], f"Sanctions record: {match['record']['sdn_name']}",
            f"Matched on {match['matched_on']} {match['matched_value']}", {k: match[k] for k in ("record", "matched_on", "matched_value", "list")}, code2)
        new_evidence = new_evidence or added
        claims.append(db.add_claim(req.workspace_id, entity["id"], "SANCTIONED_UNDER", object_literal=match["record"]["program"] or "Unnamed program", epistemic_status=status2, sl_opinion=opinion2, evidence_ids=[listed["id"]]))
    if new_evidence or not existing:
        db.append_audit_log("ASSET_PROMOTED", f"{asset_id} added to the case as {entity['id']}", workspace_id=req.workspace_id)
    return {"entity_id": entity["id"], "label": entity["display_label"], "created": existing is None, "new_evidence": new_evidence, "claims": len({c["id"] for c in claims}), "admiralty_code": code}


def _evidence_once(workspace_id: str, connector: str, lineage: str, source: str, title: str, summary: str, payload: Dict[str, Any], code: str) -> Tuple[Dict[str, Any], bool]:
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    with db.get_connection() as conn:
        row = conn.execute("SELECT id FROM evidence_artifacts WHERE workspace_id = ? AND connector_id = ? AND payload_sha256 = ?;", (workspace_id, connector, digest)).fetchone()
    if row:
        return db.get_evidence(row["id"]), False
    return db.add_evidence(workspace_id, connector, lineage, source, "", title, summary, payload, admiralty_reliability=code[0], admiralty_credibility=int(code[1])), True


@router.get("/api/workspaces/{workspace_id}/entities/{entity_id}/case-view")
def case_view(workspace_id: str, entity_id: str) -> Dict[str, Any]:
    """An entity with its claims, the evidence behind each, and the merges that can be undone."""
    entity = require_entity(workspace_id, entity_id)
    claims = db.list_claims(workspace_id, subject_id=entity_id, limit=300) + db.list_claims(workspace_id, object_id=entity_id, limit=300)
    ids = {c["id"] for c in claims}
    evidence: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    names: Dict[str, str] = {}
    with db.get_connection() as conn:
        for row in conn.execute(
            "SELECT ce.claim_id, ce.stance, e.id, e.source_name, e.source_url, e.title, e.summary_text, e.admiralty_reliability, e.admiralty_credibility, e.upstream_lineage_family, e.observed_at "
            "FROM claim_evidence ce JOIN evidence_artifacts e ON e.id = ce.evidence_id JOIN claims c ON c.id = ce.claim_id WHERE c.workspace_id = ? AND ? IN (c.subject_entity_id, c.object_entity_id);", (workspace_id, entity_id)):
            evidence[row["claim_id"]].append({**{k: row[k] for k in ("id", "stance", "source_name", "source_url", "title", "observed_at")}, "summary": row["summary_text"],
                                              "admiralty": f"{row['admiralty_reliability']}{row['admiralty_credibility']}", "lineage": row["upstream_lineage_family"]})
        for row in conn.execute("SELECT id, display_label FROM entities WHERE workspace_id = ? AND id IN (SELECT object_entity_id FROM claims WHERE subject_entity_id = ? UNION SELECT subject_entity_id FROM claims WHERE object_entity_id = ?);",
                                (workspace_id, entity_id, entity_id)):
            names[row["id"]] = row["display_label"]
    seen, rows = set(), []
    for claim in claims:
        if claim["id"] in seen or claim["id"] not in ids:
            continue
        seen.add(claim["id"])
        outgoing = claim["subject_entity_id"] == entity_id
        other = claim["object_entity_id"] if outgoing else claim["subject_entity_id"]
        rows.append({
            "id": claim["id"], "predicate": claim["predicate"], "direction": "OUT" if outgoing else "IN", "other_id": other, "other": names.get(other) or claim["object_literal"] or "",
            "epistemic_status": claim["epistemic_status"], "opinion": {k: claim[f"sl_{k}"] for k in ("belief", "disbelief", "uncertainty")} if evidence.get(claim["id"]) else None,
            "valid_from": claim["valid_from"], "last_observed_at": claim["last_observed_at"], "evidence": evidence.get(claim["id"], []),
        })
    linked = {e["id"]: e for items in evidence.values() for e in items}
    merges = [m for m in db.list_merge_ledger_records(workspace_id) if m["winner_entity_id"] == entity_id and not m["is_reverted"]]
    return {
        "entity": {k: entity.get(k) for k in ("id", "ftm_schema", "canonical_value", "display_label", "is_staged", "risk_score", "risk_reasons", "latitude", "longitude", "location_label", "properties", "aliases", "tags", "first_seen_at", "last_seen_at")},
        # Entities start with a preset opinion. It is only shown once evidence stands behind it.
        "confidence": {"admiralty_code": entity["admiralty_code"], **{k: entity[f"sl_{k}"] for k in ("belief", "disbelief", "uncertainty")}} if linked else None,
        "independent_sources": len({e["lineage"] for e in linked.values() if e["stance"] == "SUPPORTS"}), "claims": rows, "evidence_count": len(linked),
        "asset_id": (entity.get("properties") or {}).get("asset_id"),
        "merges": [{"merge_id": m["id"], "absorbed": m["absorbed_entity_snapshot"].get("display_label") or m["absorbed_entity_id"], "match_probability": m["match_probability"], "merged_at": m["merged_at"]} for m in merges],
    }


def require_entity(workspace_id: str, entity_id: str) -> Dict[str, Any]:
    entity = db.get_entity(entity_id)
    if not entity or entity["workspace_id"] != workspace_id:
        raise HTTPException(status_code=404, detail="Entity not found")
    return entity


@router.get("/api/workspaces/{workspace_id}/graph/ego/{entity_id}")
def ego_graph(workspace_id: str, entity_id: str, hops: int = Query(2, ge=1, le=3)) -> Dict[str, Any]:
    """The surroundings of one entity, from stored claims only. Values without an entity become end points."""
    root = require_entity(workspace_id, entity_id)
    nodes: Dict[str, Dict[str, Any]] = {entity_id: {"id": entity_id, "label": root["display_label"], "schema": root["ftm_schema"], "hop": 0, "kind": "ENTITY"}}
    edges: Dict[str, Dict[str, Any]] = {}
    frontier, truncated = [entity_id], False
    with db.get_connection() as conn:
        for hop in range(1, hops + 1):
            if not frontier:
                break
            marks = ",".join("?" for _ in frontier)
            rows = conn.execute(
                f"SELECT c.*, s.display_label AS s_label, s.ftm_schema AS s_schema, o.display_label AS o_label, o.ftm_schema AS o_schema FROM claims c JOIN entities s ON s.id = c.subject_entity_id "
                f"LEFT JOIN entities o ON o.id = c.object_entity_id WHERE c.workspace_id = ? AND (c.subject_entity_id IN ({marks}) OR c.object_entity_id IN ({marks})) ORDER BY c.last_observed_at DESC;",
                (workspace_id, *frontier, *frontier)).fetchall()
            following = []
            for row in rows:
                target = row["object_entity_id"] or f"literal:{row['id']}"
                ends = [(row["subject_entity_id"], row["s_label"], row["s_schema"], "ENTITY"), (target, row["o_label"] or row["object_literal"], row["o_schema"] or "Value", "ENTITY" if row["object_entity_id"] else "LITERAL")]
                missing = [e for e in ends if e[0] not in nodes]
                if len(nodes) + len(missing) > MAX_NODES:
                    truncated = True
                    continue
                for node_id, label, schema, kind in missing:
                    nodes[node_id] = {"id": node_id, "label": label, "schema": schema, "hop": hop, "kind": kind}
                    if kind == "ENTITY":
                        following.append(node_id)
                edges[row["id"]] = {"id": row["id"], "source": row["subject_entity_id"], "target": target, "predicate": row["predicate"], "epistemic_status": row["epistemic_status"]}
            frontier = following
    return {"root": entity_id, "hops": hops, "nodes": list(nodes.values()), "edges": list(edges.values()), "truncated": truncated, "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
