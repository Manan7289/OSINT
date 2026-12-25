"""backend/main.py - FastAPI application: REST API, server-sent events and the web interface."""

from __future__ import annotations

import asyncio
import base64
import binascii
import datetime
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import Body, Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AliasChoices, BaseModel, Field

from backend.ai.assistant import graphrag_assistant
from backend.ai.search_rrf import hybrid_search_engine
from backend.collectors.feed_client import is_offline
from backend.collectors.orchestrator import orchestrator
from backend.collectors.sweep_delta import parse_polygon, sweep_delta_engine
from backend.collectors.satellite_adapter import satellite_adapter
from backend.collectors.camera_adapter import camera_adapter
from backend.collectors.sanctions_loader import sanctions_loader
from backend.alerts.alert_engine import alert_engine
from backend.visual.media_forensics import media_forensics_engine
from backend.visual.vision_engine import SFACE_PATH, YUNET_PATH, vision_engine
from backend.visual.consent_guard import (
    consent_guard,
    ConsentViolationError,
    QualityGateRejectionError,
)
from backend.core.config import ALLOWED_HOSTS, FRONTEND_DIR, HOST
from backend.core.database import ConflictError, NotFoundError, db
from backend.core.entity_resolution import entity_resolution_engine
from backend.core.graph_analytics import graph_engine
from backend.core.http_guard import LocalApiGuard
from backend.core.spatiotemporal import MOVING_LAYERS, current_telemetry_status, position_age_minutes, spatiotemporal_engine
from backend.intel.pipeline import intel_pipeline
from backend.intel.service import close_sample
from backend.routers import assets as asset_routes, intel as intel_routes
from backend.routers.common import fast_json, parse_bbox, parse_timestamp
from backend.exporters import (
    export_workspace_csv,
    export_workspace_ftm,
    export_workspace_json,
    export_workspace_prov,
    export_workspace_stix,
)
from backend.nlp.extractor import extractor, refang
from backend.nlp.forensics import analyze_file


MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB file upload limit
MAX_BODY_BYTES = 36 * 1024 * 1024  # the same file as base64 inside JSON


# -----------------------------------------------------------------------------
# Demonstration Workspace Seeding
# -----------------------------------------------------------------------------

def seed_demo_workspace_if_empty() -> None:
    """Seeds an initial demonstration investigation case if database has no demonstration workspace."""
    existing = db.list_workspaces()
    if any("Operation Sentinel" in w.get("name", "") for w in existing):
        return

    ws = db.create_workspace(
        name="Operation Sentinel — Infrastructure Footprint",
        description="Demonstration case investigating ASN, CT logs, C2 indicators and corporate LEI ownership",
        tlp_marking="TLP:AMBER",
        opsec_mode="STANDARD",
        scope_domains=["sentinel-intel.org", "darkshadow.net"],
        max_pivot_depth=2,
    )
    ws_id = ws["id"]

    # Entities
    e_domain = db.upsert_entity(ws_id, "Domain", "darkshadow.net", display_label="darkshadow.net (C2 Apex)")
    e_sub = db.upsert_entity(ws_id, "Subdomain", "c2.darkshadow.net", display_label="c2.darkshadow.net", risk_score=85)
    e_ip = db.upsert_entity(ws_id, "IPv4Address", "185.220.101.34", display_label="185.220.101.34", latitude=52.3702, longitude=4.8952, location_label="Amsterdam, NL")
    e_asn = db.upsert_entity(ws_id, "AutonomousSystem", "AS13335", display_label="AS13335 (Cloudflare Inc)")
    e_cve = db.upsert_entity(ws_id, "Vulnerability", "CVE-2024-3400", display_label="CVE-2024-3400 (PAN-OS Zero-Day)", risk_score=95)
    e_co = db.upsert_entity(ws_id, "Company", "ShadowNet Security LLC", display_label="ShadowNet Security LLC")

    # Evidence
    ev1 = db.add_evidence(
        ws_id, "crtsh_ct", "Sectigo_crtsh", "crt.sh CT Log", "https://crt.sh",
        "Certificate Transparency Log for darkshadow.net",
        "Discovered active wildcard certificate and subdomain c2.darkshadow.net",
        {"san": ["darkshadow.net", "*.darkshadow.net", "c2.darkshadow.net"]},
        admiralty_reliability="A", admiralty_credibility=1,
    )
    ev2 = db.add_evidence(
        ws_id, "dns_doh", "Cloudflare", "Cloudflare DoH", "https://cloudflare-dns.com",
        "Authoritative A record resolution for c2.darkshadow.net",
        "Resolved c2.darkshadow.net to 185.220.101.34",
        {"Answer": [{"name": "c2.darkshadow.net", "type": 1, "data": "185.220.101.34"}]},
        admiralty_reliability="A", admiralty_credibility=1,
    )

    # Claims
    db.add_claim(ws_id, e_sub["id"], "SUBDOMAIN_OF", e_domain["id"], epistemic_status="CORROBORATED_FACT", evidence_ids=[ev1["id"]])
    db.add_claim(ws_id, e_sub["id"], "RESOLVES_TO", e_ip["id"], epistemic_status="CORROBORATED_FACT", evidence_ids=[ev2["id"]])
    db.add_claim(ws_id, e_ip["id"], "ROUTED_BY", e_asn["id"], epistemic_status="OBSERVED_FACT", evidence_ids=[ev2["id"]])
    db.add_claim(ws_id, e_ip["id"], "EXPLOITS", e_cve["id"], epistemic_status="DERIVED_INFERENCE")
    db.add_claim(ws_id, e_domain["id"], "REGISTERED_BY", e_co["id"], epistemic_status="OBSERVED_FACT")


logger = logging.getLogger(__name__)

# State of the scheduled sweep, which runs every 15 minutes
auto_sweeper_state = {
    "enabled": True,
    "interval_seconds": 900,
    "last_sweep_at": None,
    "next_sweep_at": None,
    "sweep_count": 0,
}


def _in_seconds(seconds: float) -> str:
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)).isoformat()


async def run_and_publish_sweep(source: str, **kwargs: Any) -> Dict[str, Any]:
    """Runs a sweep in a worker thread, so the API keeps responding, and announces the result."""
    result = await asyncio.to_thread(sweep_delta_engine.run_sweep, **kwargs)
    await alert_engine.publish_sweep(result, source=source)
    for alert in await asyncio.to_thread(intel_pipeline.derive_interference):
        await intel_routes.publish_event("INTEL_ALERT", alert)
    return result


async def background_scheduled_sweeper():
    delay = 10
    while True:
        auto_sweeper_state["next_sweep_at"] = _in_seconds(delay)
        await asyncio.sleep(delay)
        delay = auto_sweeper_state["interval_seconds"]
        if not auto_sweeper_state["enabled"]:
            continue
        try:
            await run_and_publish_sweep("SCHEDULED")
            auto_sweeper_state["last_sweep_at"] = _in_seconds(0)
            auto_sweeper_state["sweep_count"] += 1
        except Exception:
            logger.exception("Scheduled sweep failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    seed_demo_workspace_if_empty()
    db.purge_expired_faces()
    sanctions_loader.load_local()
    tasks = [asyncio.create_task(background_scheduled_sweeper()), asyncio.create_task(intel_pipeline.loop(intel_routes.publish_event))]
    yield
    for task in tasks:
        task.cancel()
    close_sample()
    await orchestrator.close()


def require_workspace(workspace_id: str) -> None:
    if not db.get_workspace(workspace_id):
        raise HTTPException(status_code=404, detail="Workspace not found")


def require_workspace_in_path(request: Request) -> None:
    if "workspace_id" in request.path_params:
        require_workspace(request.path_params["workspace_id"])


app = FastAPI(
    title="LocalOSINT",
    description="Local OSINT workstation: geospatial feeds, link analysis with provenance, and consent-gated image analysis.",
    version="3.1.0",
    lifespan=lifespan,
    dependencies=[Depends(require_workspace_in_path)],
)
app.add_middleware(LocalApiGuard, allowed_hosts=[HOST, *ALLOWED_HOSTS], max_body_bytes=MAX_BODY_BYTES, offline=lambda: is_offline(db))
app.include_router(intel_routes.router)
app.include_router(asset_routes.router)


@app.exception_handler(ValueError)
async def handle_value_error(request: Request, exc: ValueError) -> JSONResponse:
    """The storage layer raises these for missing records, conflicts and unusable input."""
    status = 404 if isinstance(exc, NotFoundError) else 409 if isinstance(exc, ConflictError) else 400
    logger.info("%s %s -> %s: %s", request.method, request.url.path, status, exc)
    return JSONResponse({"detail": str(exc)}, status_code=status)


Limit = Annotated[int, Query(ge=1, le=10000)]
Latitude = Annotated[float, Field(ge=-90, le=90)]
Longitude = Annotated[float, Field(ge=-180, le=180)]
UnitInterval = Annotated[float, Field(ge=0, le=1)]
SchemaName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
TlpMarking = Literal["TLP:CLEAR", "TLP:GREEN", "TLP:AMBER", "TLP:AMBER+STRICT", "TLP:RED"]


def decode_base64_image(value: Any) -> bytes:
    """Accepts plain base64 or a data: URL."""
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail="Image data must be a base64 string")
    try:
        data = base64.b64decode("".join(value.split(",", 1)[-1].split()), validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="Image data is not valid base64") from None
    return check_upload_size(data)


def check_upload_size(data: bytes) -> bytes:
    if not data:
        raise HTTPException(status_code=400, detail="The file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File exceeds 25 MB limit")
    return data


async def read_upload(file: UploadFile) -> bytes:
    return check_upload_size(await file.read(MAX_UPLOAD_BYTES + 1))


def clean_filename(name: Any, default: str = "upload") -> str:
    """Keeps only the last path component. The name is stored and displayed, never opened."""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    return "".join(ch for ch in base if ch.isprintable())[:200] or default


# -----------------------------------------------------------------------------
# Request & Response Models
# -----------------------------------------------------------------------------

class WorkspaceCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    tlp_marking: TlpMarking = "TLP:CLEAR"
    opsec_mode: Literal["STANDARD", "PASSIVE_ONLY"] = "STANDARD"
    scope_domains: List[str] = Field(default_factory=list)
    max_pivot_depth: int = Field(2, ge=0, le=5)
    staging_threshold: int = Field(50, ge=1)
    tags: List[str] = Field(default_factory=list)


class EntityCreateRequest(BaseModel):
    ftm_schema: SchemaName
    raw_value: str = Field(min_length=1, max_length=4096)
    display_label: Optional[str] = None
    is_staged: int = Field(0, ge=0, le=1)
    risk_score: int = Field(0, ge=0, le=100)
    latitude: Optional[Latitude] = None
    longitude: Optional[Longitude] = None
    location_label: str = ""
    properties: Dict[str, Any] = Field(default_factory=dict)
    aliases: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)


class WorkspaceCollectRequest(BaseModel):
    target: str = Field(min_length=1, max_length=2048, validation_alias=AliasChoices("target", "target_query"))
    target_type: Optional[str] = Field("AUTO", validation_alias=AliasChoices("schema_type", "target_type"))
    connectors: Optional[List[str]] = None
    depth: int = Field(1, ge=0, le=5)


class StagingPromoteRequest(BaseModel):
    entity_ids: Optional[List[str]] = None
    promote_all_above_risk: Optional[int] = None


class ClaimCreateRequest(BaseModel):
    subject_entity_id: str
    predicate: str = Field(min_length=1, max_length=200)
    object_entity_id: Optional[str] = None
    object_literal: str = ""
    epistemic_status: str = "OBSERVED_FACT"
    sl_belief: UnitInterval = 0.75
    sl_disbelief: UnitInterval = 0.00
    sl_uncertainty: UnitInterval = 0.25
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    evidence_ids: List[str] = Field(default_factory=list)


class PlaybookRunRequest(BaseModel):
    workspace_id: str
    target_query: str = Field(min_length=1, max_length=2048)
    target_type: str = "AUTO"
    connectors: Optional[List[str]] = None
    pivot_depth: int = Field(1, ge=0, le=5)


class DocumentTextRequest(BaseModel):
    workspace_id: str
    text_content: str
    title: str = "Pasted Intelligence Text"


class MergeRequest(BaseModel):
    primary_entity_id: str = Field(validation_alias=AliasChoices("primary_entity_id", "winner_id"))
    duplicate_entity_id: str = Field(validation_alias=AliasChoices("duplicate_entity_id", "absorbed_id"))
    match_probability: UnitInterval = 0.95


class AIQueryRequest(BaseModel):
    workspace_id: str
    query: str


class ReportGenerateRequest(BaseModel):
    workspace_id: str
    title: str
    query: str
    report_type: str = "COMPREHENSIVE"
    tlp_marking: TlpMarking = "TLP:CLEAR"


class SettingsUpdateRequest(BaseModel):
    settings: Dict[str, str]


class ConnectorUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    plaintext_api_key: Optional[str] = None
    rate_limit_rpm: Optional[int] = Field(None, ge=1, le=6000)


# -----------------------------------------------------------------------------
# REST Endpoints
# -----------------------------------------------------------------------------

@app.get("/api/health")
@app.get("/api/v2/health")
@app.get("/api/v3/health")
def get_health() -> Dict[str, Any]:
    conns = db.get_connectors()
    workspaces = db.list_workspaces()
    ready_count = sum(1 for c in conns if c["implemented"] and c["enabled"] and (not c["requires_api_key"] or c["has_api_key"]))

    return {
        "status": "healthy",
        "version": "3.0.0",
        "database_wal": True,
        "onnx_available": YUNET_PATH.exists() and SFACE_PATH.exists(),
        "workspace_count": len(workspaces),
        "connectors_total": len(conns),
        "connectors_implemented": sum(1 for c in conns if c["implemented"]),
        "connectors_ready": ready_count,
        "sanctions_indexed": sanctions_loader.count(),
        "sanctions_source": sanctions_loader.source,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


# Workspaces
@app.get("/api/workspaces")
@app.get("/api/v2/workspaces")
def list_workspaces():
    return db.list_workspaces()


@app.post("/api/workspaces")
@app.post("/api/v2/workspaces")
def create_workspace(req: WorkspaceCreateRequest):
    return db.create_workspace(
        name=req.name,
        description=req.description,
        tlp_marking=req.tlp_marking,
        opsec_mode=req.opsec_mode,
        scope_domains=req.scope_domains,
        max_pivot_depth=req.max_pivot_depth,
        staging_threshold=req.staging_threshold,
        tags=req.tags,
    )


@app.get("/api/workspaces/{workspace_id}")
@app.get("/api/v2/workspaces/{workspace_id}")
def get_workspace(workspace_id: str):
    ws = db.get_workspace(workspace_id)
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return ws


@app.delete("/api/workspaces/{workspace_id}")
@app.delete("/api/v2/workspaces/{workspace_id}")
def delete_workspace(workspace_id: str):
    deleted = db.delete_workspace(workspace_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return {"status": "DELETED", "workspace_id": workspace_id}


# Entities
@app.get("/api/workspaces/{workspace_id}/entities")
@app.get("/api/v2/workspaces/{workspace_id}/entities")
def list_entities(
    workspace_id: str,
    ftm_schema: Optional[str] = None,
    include_staged: bool = False,
    min_belief: Optional[float] = None,
    q: Optional[str] = None,
    limit: Limit = 500,
):
    return db.list_entities(
        workspace_id=workspace_id,
        ftm_schema=ftm_schema,
        include_staged=include_staged,
        min_belief=min_belief,
        search_query=q,
        limit=limit,
    )


@app.post("/api/workspaces/{workspace_id}/entities")
@app.post("/api/v2/workspaces/{workspace_id}/entities")
def create_entity(workspace_id: str, req: EntityCreateRequest):
    return db.upsert_entity(
        workspace_id=workspace_id,
        ftm_schema=req.ftm_schema,
        raw_value=req.raw_value,
        display_label=req.display_label,
        is_staged=req.is_staged,
        risk_score=req.risk_score,
        latitude=req.latitude,
        longitude=req.longitude,
        location_label=req.location_label,
        properties=req.properties,
        aliases=req.aliases,
        tags=req.tags,
    )


@app.post("/api/workspaces/{workspace_id}/staging/promote")
@app.post("/api/v2/workspaces/{workspace_id}/staging/promote")
def promote_staging(workspace_id: str, req: StagingPromoteRequest):
    promoted = db.promote_staged_entities(
        workspace_id=workspace_id,
        entity_ids=req.entity_ids,
        min_risk=req.promote_all_above_risk,
    )
    return {"status": "PROMOTED", "promoted_count": promoted}


# Claims (Bitemporal Edges)
@app.get("/api/workspaces/{workspace_id}/claims")
@app.get("/api/workspaces/{workspace_id}/relationships")
@app.get("/api/v2/workspaces/{workspace_id}/claims")
def list_claims(
    workspace_id: str,
    epistemic_status: Optional[str] = None,
    as_of_time: Optional[str] = None,
    subject_id: Optional[str] = None,
    object_id: Optional[str] = None,
    limit: Limit = 1000,
):
    return db.list_claims(
        workspace_id=workspace_id,
        epistemic_status=epistemic_status,
        as_of_time=as_of_time,
        subject_id=subject_id,
        object_id=object_id,
        limit=limit,
    )


@app.post("/api/workspaces/{workspace_id}/claims")
@app.post("/api/workspaces/{workspace_id}/relationships")
@app.post("/api/v2/workspaces/{workspace_id}/claims")
def create_claim(workspace_id: str, req: ClaimCreateRequest):
    return db.add_claim(
        workspace_id=workspace_id,
        subject_entity_id=req.subject_entity_id,
        predicate=req.predicate,
        object_entity_id=req.object_entity_id,
        object_literal=req.object_literal,
        epistemic_status=req.epistemic_status,
        sl_opinion=(req.sl_belief, req.sl_disbelief, req.sl_uncertainty, 0.50),
        valid_from=req.valid_from,
        valid_until=req.valid_until,
        evidence_ids=req.evidence_ids,
    )


# Collection Playbooks & Forensics
@app.post("/api/collect/workflow")
@app.post("/api/collect/playbook")
@app.post("/api/v2/collect/workflow")
async def run_collection_playbook(req: PlaybookRunRequest):
    require_workspace(req.workspace_id)
    return await orchestrator.run_playbook(
        workspace_id=req.workspace_id,
        target_query=req.target_query,
        target_type=req.target_type,
        connectors=req.connectors,
        pivot_depth=req.pivot_depth,
    )


@app.post("/api/collect/document-text")
@app.post("/api/v2/collect/document-text")
def collect_document_text(req: DocumentTextRequest):
    require_workspace(req.workspace_id)
    return store_pasted_text(req.workspace_id, req.text_content, req.title)


def store_observables(workspace_id: str, extracted: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        db.upsert_entity(workspace_id=workspace_id, ftm_schema=schema, raw_value=value)
        for schema, values in extracted.items()
        if schema not in ("simhash_64", "DGA_Domains")
        for value in values
    ]


def store_pasted_text(workspace_id: str, text: str, title: str) -> Dict[str, Any]:
    extracted = extractor.extract_all(text)
    ev = db.add_evidence(
        workspace_id=workspace_id,
        connector_id="local_doc_forensics",
        upstream_lineage_family="LocalAnalyst",
        source_name="Document Text Paste",
        source_url="local://paste",
        title=title,
        summary_text=f"Extracted observables from {title}",
        raw_payload={"extracted": extracted},
        simhash_64=extracted.get("simhash_64", "0000000000000000"),
    )
    entities = store_observables(workspace_id, extracted)
    return {"status": "EXTRACTED", "evidence_id": ev["id"], "entities": entities, "extracted": extracted}


def store_uploaded_file(workspace_id: str, name: Optional[str], contents: bytes) -> Dict[str, Any]:
    filename = clean_filename(name)
    analysis = analyze_file(filename, contents)
    ev = db.add_evidence(
        workspace_id=workspace_id,
        connector_id="local_doc_forensics",
        upstream_lineage_family="LocalFile",
        source_name=f"File: {filename}",
        source_url=f"local://file/{filename}",
        title=f"Forensic Analysis of {filename}",
        summary_text=f"Analyzed {analysis.get('file_type')} file ({len(contents)} bytes)",
        raw_payload=analysis,
        simhash_64=analysis.get("simhash_64", "0000000000000000"),
    )
    entities = store_observables(workspace_id, analysis.get("entities", {}))
    return {"status": "ANALYZED", "filename": filename, "evidence_id": ev["id"], "analysis": analysis, "entities": entities}


@app.post("/api/collect/document-upload")
@app.post("/api/v2/collect/document-upload")
async def collect_document_upload(
    workspace_id: str = Query(...),
    file: UploadFile = File(...),
):
    require_workspace(workspace_id)
    return await asyncio.to_thread(store_uploaded_file, workspace_id, file.filename, await read_upload(file))


# Entity Resolution
@app.get("/api/workspaces/{workspace_id}/entity-resolution")
@app.get("/api/v2/workspaces/{workspace_id}/entity-resolution")
def get_entity_resolution_candidates(
    workspace_id: str,
    min_probability: float = 0.50,
):
    return entity_resolution_engine.evaluate_candidates(
        workspace_id=workspace_id, min_probability=min_probability
    )


@app.post("/api/workspaces/{workspace_id}/entity-resolution/merge")
@app.post("/api/v2/workspaces/{workspace_id}/entity-resolution/merge")
def merge_entities_endpoint(workspace_id: str, req: MergeRequest):
    return entity_resolution_engine.merge_entities(
        workspace_id=workspace_id,
        primary_entity_id=req.primary_entity_id,
        duplicate_entity_id=req.duplicate_entity_id,
        match_probability=req.match_probability,
    )


@app.post("/api/workspaces/{workspace_id}/entity-resolution/unmerge/{merge_id}")
@app.post("/api/v2/workspaces/{workspace_id}/entity-resolution/unmerge/{merge_id}")
def unmerge_entity_endpoint(workspace_id: str, merge_id: str):
    return entity_resolution_engine.unmerge_entity(workspace_id=workspace_id, merge_id=merge_id)


# Graph & Spatiotemporal
@app.get("/api/workspaces/{workspace_id}/graph")
@app.get("/api/v2/workspaces/{workspace_id}/graph")
def get_workspace_graph(
    workspace_id: str,
    as_of_time: Optional[str] = None,
    hide_shared_infra: bool = False,
    include_staged: bool = False,
):
    graph = graph_engine.analyze_workspace_graph(
        workspace_id=workspace_id,
        as_of_time=as_of_time,
        hide_shared_infra=hide_shared_infra,
        include_staged=include_staged,
    )
    for edge in graph.get("edges", []):
        if "source" not in edge:
            edge["source"] = edge.get("subject_entity_id")
        if "target" not in edge:
            edge["target"] = edge.get("object_entity_id")
        if "schema" not in edge:
            edge["schema"] = edge.get("predicate", "RELATED")
        if "weight" not in edge:
            edge["weight"] = edge.get("ief_edge_weight", 1.0)
    for node in graph.get("nodes", []):
        if "label" not in node:
            node["label"] = node.get("display_label") or node.get("canonical_value")
        if "schema" not in node:
            node["schema"] = node.get("ftm_schema")
    return graph


@app.get("/api/workspaces/{workspace_id}/geospatial")
@app.get("/api/v2/workspaces/{workspace_id}/geospatial")
def get_geospatial_clusters(workspace_id: str):
    return spatiotemporal_engine.get_geospatial_clusters(workspace_id)


@app.get("/api/workspaces/{workspace_id}/timeline")
@app.get("/api/v2/workspaces/{workspace_id}/timeline")
def get_timeline_bursts(workspace_id: str):
    return spatiotemporal_engine.get_timeline_burst_analysis(workspace_id)


@app.get("/api/workspaces/{workspace_id}/evidence")
@app.get("/api/v2/workspaces/{workspace_id}/evidence")
def list_evidence(workspace_id: str, limit: Limit = 500):
    return db.list_evidence(workspace_id=workspace_id, limit=limit)


# Search, AI Assistant & Reports
@app.get("/api/workspaces/{workspace_id}/search")
@app.get("/api/v2/workspaces/{workspace_id}/search")
def search_workspace(
    workspace_id: str,
    q: str = Query(...),
    mode: str = "hybrid_rrf",
    limit: Limit = 50,
):
    return hybrid_search_engine.hybrid_search(
        workspace_id=workspace_id, query=q, mode=mode, limit=limit
    )


@app.post("/api/ai/query")
@app.post("/api/v2/ai/query")
def query_ai_assistant(req: AIQueryRequest):
    require_workspace(req.workspace_id)
    return graphrag_assistant.compile_graphrag_report(req.workspace_id, req.query)


@app.post("/api/reports/generate")
@app.post("/api/v2/reports/generate")
def generate_report(req: ReportGenerateRequest):
    require_workspace(req.workspace_id)
    return graphrag_assistant.generate_and_save_report(
        workspace_id=req.workspace_id,
        title=req.title,
        query=req.query,
        report_type=req.report_type,
        tlp_marking=req.tlp_marking,
    )


@app.get("/api/workspaces/{workspace_id}/reports")
@app.get("/api/v2/workspaces/{workspace_id}/reports")
def list_reports(workspace_id: str):
    return db.list_reports(workspace_id)


# Exporters
@app.get("/api/workspaces/{workspace_id}/export")
@app.get("/api/v2/workspaces/{workspace_id}/export")
def export_workspace(workspace_id: str, format: str = Query("json")):
    fmt = format.lower().strip()
    if fmt not in ("json", "csv", "stix", "ftm", "prov"):
        raise HTTPException(status_code=422, detail="format must be json, csv, stix, ftm or prov")
    if fmt == "csv":
        data = export_workspace_csv(workspace_id)
        return Response(content=data, media_type="text/csv", headers={"Content-Disposition": f"attachment; filename={workspace_id}.csv"})
    elif fmt == "stix":
        data = export_workspace_stix(workspace_id)
        return JSONResponse(content=data)
    elif fmt == "ftm":
        data = export_workspace_ftm(workspace_id)
        return PlainTextResponse(content=data, headers={"Content-Disposition": f"attachment; filename={workspace_id}.ftm.jsonl"})
    elif fmt == "prov":
        data = export_workspace_prov(workspace_id)
        return JSONResponse(content=data)
    else:
        # Default JSON
        data = export_workspace_json(workspace_id)
        return JSONResponse(content=data)


# Connectors, Tasks, Settings & Audit Logs
@app.get("/api/connectors")
@app.get("/api/v2/connectors")
def list_connectors():
    return db.get_connectors()


@app.put("/api/connectors/{connector_id}")
@app.put("/api/v2/connectors/{connector_id}")
def update_connector_config(connector_id: str, req: ConnectorUpdateRequest):
    updated = db.update_connector(
        connector_id=connector_id,
        enabled=req.enabled,
        plaintext_api_key=req.plaintext_api_key,
        rate_limit_rpm=req.rate_limit_rpm,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Connector not found")
    return {"status": "UPDATED", "connector_id": connector_id}


@app.get("/api/tasks")
@app.get("/api/v2/tasks")
def list_tasks(workspace_id: Optional[str] = None, limit: Limit = 50):
    return db.list_tasks(workspace_id=workspace_id, limit=limit)


@app.get("/api/settings")
@app.get("/api/v2/settings")
def get_settings():
    settings = db.get_settings()
    is_valid, count, msg = db.audit_log_status()
    return {
        "settings": settings,
        "audit_integrity": {
            "is_valid": is_valid,
            "entries_verified": count,
            "status_message": msg,
        },
    }


@app.put("/api/settings")
@app.put("/api/v2/settings")
def update_settings(req: SettingsUpdateRequest):
    return save_settings(req.settings)


EDITABLE_SETTINGS = {"opsec_mode", "offline_mode", "ai_provider", "staging_threshold", "user_agent"}


def save_settings(values: Dict[str, Any]) -> Dict[str, Any]:
    unknown = sorted(set(values) - EDITABLE_SETTINGS)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown setting: {', '.join(unknown)}")
    for key, value in values.items():
        db.set_setting(key, str(value))
    return {"status": "UPDATED", "settings": db.get_settings()}


@app.get("/api/audit-logs")
@app.get("/api/v2/audit-logs")
def get_audit_logs(limit: Limit = 100):
    return db.get_audit_logs(limit=limit)


# -----------------------------------------------------------------------------
# Frontend Workstation API Convenience Endpoints
# -----------------------------------------------------------------------------

@app.get("/api/workspaces/{workspace_id}/dashboard")
def get_workspace_dashboard(workspace_id: str):
    entities = db.list_entities(workspace_id, include_staged=True, limit=10000)
    claims = db.list_claims(workspace_id, limit=10000)
    evidence = db.list_evidence(workspace_id, limit=10)
    staged = [e for e in entities if e.get("is_staged")]
    active = [e for e in entities if not e.get("is_staged")]

    by_id = {e["id"]: e for e in active}
    hubs_data = [
        {**h, "canonical_value": by_id[h["id"]]["canonical_value"]}
        for h in graph_engine.analyze_workspace_graph(workspace_id)["top_hubs"][:5]
        if h["id"] in by_id
    ]

    latest_ev = [
        {
            "id": ev["id"],
            "source_name": ev.get("source_name", "N/A"),
            "admiralty_code": f"{ev.get('admiralty_reliability', 'B')}{ev.get('admiralty_credibility', 2)}",
            "title": ev.get("title", ""),
            "observed_at": ev.get("observed_at", ""),
        }
        for ev in evidence
    ]

    conflicts = [c for c in claims if c.get("sl_disbelief", 0.0) >= 0.25]

    return {
        "entities_count": len(active),
        "claims_count": len(claims),
        "staged_count": len(staged),
        "evidence_count": len(db.list_evidence(workspace_id, limit=10000)),
        "contradiction_alerts_count": len(conflicts),
        "top_hubs": hubs_data,
        "latest_evidence": latest_ev,
    }


@app.get("/api/workspaces/{workspace_id}/staging")
def get_staging_buffer(workspace_id: str):
    entities = db.list_entities(workspace_id, include_staged=True, limit=10000)
    return [e for e in entities if e.get("is_staged")]


@app.post("/api/workspaces/{workspace_id}/staging/promote-high-risk")
def promote_high_risk_endpoint(workspace_id: str, threshold: int = 50):
    promoted = db.promote_staged_entities(workspace_id=workspace_id, min_risk=threshold)
    return {"status": "PROMOTED", "promoted_count": promoted}


@app.post("/api/workspaces/{workspace_id}/forensics/paste")
def forensics_paste(workspace_id: str, text: str = Body(..., embed=True)):
    stored = store_pasted_text(workspace_id, text, "Advisory Paste Analysis")
    extracted = stored["extracted"]
    observables = [v for k, values in extracted.items() if k not in ("simhash_64", "DGA_Domains") for v in values]
    return {**stored, "refanged_text": refang(text), "observables": observables}


@app.post("/api/workspaces/{workspace_id}/forensics/upload")
async def forensics_upload(workspace_id: str, file: UploadFile = File(...)):
    return await asyncio.to_thread(store_uploaded_file, workspace_id, file.filename, await read_upload(file))


@app.get("/api/workspaces/{workspace_id}/resolution/candidates")
def get_er_candidates(workspace_id: str):
    data = entity_resolution_engine.evaluate_candidates(workspace_id=workspace_id)
    raw_candidates = data.get("candidates", [])
    enriched = []
    for c in raw_candidates:
        enriched.append({
            **c,
            "entity_a": {"id": c["entity_a_id"], "label": c["entity_a_label"], "schema": c["entity_a_schema"]},
            "entity_b": {"id": c["entity_b_id"], "label": c["entity_b_label"], "schema": c["entity_b_schema"]},
            "waterfall": {"factors": c.get("waterfall_factors", [])},
            "fs_log2_weight": c.get("fellegi_sunter_log2_weight", 0.0),
        })
    return enriched


@app.get("/api/workspaces/{workspace_id}/resolution/ledger")
def get_er_ledger(workspace_id: str):
    history = entity_resolution_engine.get_merge_ledger(workspace_id=workspace_id)
    return [
        {
            "merge_id": h["id"],
            "winner_id": h["winner_entity_id"],
            "absorbed_id": h["absorbed_entity_id"],
            "match_probability": h["match_probability"],
            "status": "UNMERGED" if h.get("is_reverted") else "MERGED",
            "merged_at": h.get("merged_at"),
        }
        for h in history
    ]


@app.post("/api/workspaces/{workspace_id}/resolution/merge")
def merge_resolution_endpoint(workspace_id: str, req: MergeRequest):
    return merge_entities_endpoint(workspace_id, req)


@app.post("/api/workspaces/{workspace_id}/resolution/unmerge")
def unmerge_resolution_endpoint(workspace_id: str, merge_id: str = Body(..., embed=True)):
    return entity_resolution_engine.unmerge_entity(workspace_id=workspace_id, merge_id=merge_id)


@app.get("/api/workspaces/{workspace_id}/graph/node/{entity_id}")
def get_graph_node_details(workspace_id: str, entity_id: str):
    ent = db.get_entity(entity_id)
    if not ent or ent["workspace_id"] != workspace_id:
        raise HTTPException(status_code=404, detail="Entity not found")
    adj = graph_engine.analyze_workspace_graph(workspace_id)
    predicted = []
    for link in adj.get("predicted_links", []):
        u = link["source_id"]
        v = link["target_id"]
        if u == entity_id or v == entity_id:
            other = v if u == entity_id else u
            o_ent = db.get_entity(other)
            o_label = o_ent.get("display_label") if o_ent else other
            predicted.append({
                "target_id": other,
                "target_label": o_label,
                "score": link["adamic_adar_score"],
            })
    node = next((n for n in adj["nodes"] if n["id"] == entity_id), {})
    return {
        **ent,
        "belief_score": ent.get("sl_belief", 0.75),
        "disbelief_score": ent.get("sl_disbelief", 0.0),
        "uncertainty_score": ent.get("sl_uncertainty", 0.25),
        "pagerank": node.get("ief_pagerank", 0.0),
        "degree": node.get("degree", 0),
        "predicted_missing_links": predicted[:5],
    }


@app.post("/api/workspaces/{workspace_id}/collect")
async def collect_endpoint(workspace_id: str, req: WorkspaceCollectRequest):
    return await orchestrator.run_playbook(
        workspace_id=workspace_id,
        target_query=req.target,
        target_type=req.target_type or "AUTO",
        connectors=req.connectors,
        pivot_depth=req.depth,
    )


@app.post("/api/workspaces/{workspace_id}/ai/query")
def ai_query_ws(workspace_id: str, body: Dict[str, Any] = Body(...)):
    query = str(body.get("query") or "")
    res = graphrag_assistant.compile_graphrag_report(workspace_id, query)
    res["response"] = res.get("answer_markdown", "")
    return res


@app.post("/api/workspaces/{workspace_id}/ai/report")
def ai_report_ws(workspace_id: str, body: Dict[str, Any] = Body(...)):
    title = body.get("title", "Investigation Report")
    query = body.get("query", "Comprehensive Findings")
    return graphrag_assistant.generate_and_save_report(
        workspace_id=workspace_id,
        title=title,
        query=query,
    )


@app.get("/api/workspaces/{workspace_id}/provenance")
def get_provenance_ledger(workspace_id: str):
    return db.list_evidence(workspace_id=workspace_id, limit=500)


@app.get("/api/export/{workspace_id}/{format_type}")
def export_alias(workspace_id: str, format_type: str):
    return export_workspace(workspace_id=workspace_id, format=format_type)


@app.get("/api/search")
def search_alias(q: str = Query(...), workspace_id: Optional[str] = Query(None), mode: str = "hybrid_rrf", limit: Limit = 50):
    if not workspace_id:
        workspaces = db.list_workspaces()
        if not workspaces:
            return {"results": []}
        workspace_id = workspaces[0]["id"]
    require_workspace(workspace_id)
    results = hybrid_search_engine.hybrid_search(workspace_id=workspace_id, query=q, mode=mode, limit=limit)
    return {"results": results}


@app.get("/api/vault")
def get_vault():
    conns = db.get_connectors()
    return [
        {
            "name": c["connector_id"],
            "category": c["category"],
            "requires_key": bool(c["requires_api_key"]),
            "masked_key": c["masked_api_key"],
            "implemented": c["implemented"],
            "rate_limit_rpm": c.get("rate_limit_rpm", 60),
            "circuit_breaker_status": c.get("circuit_state", "READY"),
        }
        for c in conns
    ]


@app.post("/api/vault")
def update_vault(connector_name: str = Body(...), api_key: str = Body(..., max_length=4096)):
    """Stores a connector's API key encrypted. An empty key deletes the stored one."""
    if not db.update_connector(connector_id=connector_name, plaintext_api_key=api_key.strip()):
        raise HTTPException(status_code=404, detail="Connector not found")
    return {"status": "SAVED", "connector_name": connector_name}


@app.post("/api/settings")
def update_settings_post(body: Dict[str, Any] = Body(...)):
    return save_settings(body)


# -----------------------------------------------------------------------------
# SWEEP-DELTA ENDPOINTS
# -----------------------------------------------------------------------------

class SweepRunRequest(BaseModel):
    investigation_id: str = "default"
    bbox: Optional[List[float]] = None  # [min_lon, min_lat, max_lon, max_lat]


@app.post("/api/v1/sweeps/run")
async def run_sweep_endpoint(req: SweepRunRequest = Body(default_factory=SweepRunRequest)):
    bbox = None
    if req.bbox is not None:
        if len(req.bbox) != 4 or not (
            -180 <= req.bbox[0] < req.bbox[2] <= 180 and -90 <= req.bbox[1] < req.bbox[3] <= 90
        ):
            raise HTTPException(status_code=422, detail="bbox must be [min_lon, min_lat, max_lon, max_lat]")
        bbox = tuple(req.bbox)
    return await run_and_publish_sweep("MANUAL", investigation_id=req.investigation_id, bbox=bbox)


@app.get("/api/v1/sweeps/latest")
def get_latest_sweep_endpoint():
    latest = sweep_delta_engine.ensure_initial_sweep()
    return {**latest, "deltas": db.get_sweep_deltas(latest["sweep_id"])}


@app.get("/api/v1/sweeps/{sweep_id}/deltas")
def get_sweep_deltas_endpoint(sweep_id: str, severity: Optional[str] = None):
    return db.get_sweep_deltas(sweep_id, severity=severity)


@app.get("/api/v1/sweeps/latest/briefing")
def get_latest_sweep_briefing_endpoint():
    return graphrag_assistant.generate_sweep_briefing(sweep_delta_engine.ensure_initial_sweep()["sweep_id"])


@app.get("/api/v1/sweeps/auto/status")
def get_auto_sweep_status():
    return auto_sweeper_state


class AutoSweepRequest(BaseModel):
    enabled: Optional[bool] = None


@app.post("/api/v1/sweeps/auto/toggle")
def toggle_auto_sweep(
    enabled: Optional[bool] = Query(None),
    body: Optional[AutoSweepRequest] = Body(None),
):
    """Sets the state given in the body or query, or flips it when neither is given."""
    if body is not None and body.enabled is not None:
        enabled = body.enabled
    if enabled is not None:
        auto_sweeper_state["enabled"] = enabled
    else:
        auto_sweeper_state["enabled"] = not auto_sweeper_state["enabled"]
    return auto_sweeper_state


# -----------------------------------------------------------------------------
# GEOSPATIAL & KINETIC LAYERS ENDPOINTS
# -----------------------------------------------------------------------------

MAX_MOVING_ASSET_AGE_MINUTES = 6 * 60


def split_layers(layers: Optional[str]) -> Optional[List[str]]:
    return [name.strip().upper() for name in layers.split(",") if name.strip()] if layers else None


def track_feature(track: Dict[str, Any], status: str) -> Dict[str, Any]:
    """Converts a stored position report to a GeoJSON feature."""
    copied = (
        "track_id", "entity_id", "layer_type", "display_label", "callsign_or_name", "altitude_m", "heading",
        "speed_kts", "velocity_mps", "is_military", "is_sanctioned", "observed_at", "metadata",
    )
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [track["lon"], track["lat"]]},
        "properties": {
            **{key: track.get(key) for key in copied},
            "telemetry_status": status,
            "is_sample": track["telemetry_status"] == "OFFLINE_BOOTSTRAP",
            "source_network": track["metadata"].get("source_network") or "Not recorded",
        },
    }


@app.get("/api/v1/geospatial/layers")
def get_geospatial_layers(
    request: Request,
    layers: Optional[str] = Query(None, description="Comma-separated layer types, e.g. AIRCRAFT,VESSEL,SATELLITE,EARTHQUAKE,CAMERA"),
    since: Optional[str] = Query(None),
    limit: int = Query(5000, ge=1, le=50000),
    bbox: Optional[str] = Query(None, description="west,south,east,north"),
    include_sample: bool = Query(True, description="false leaves out the bundled sample records"),
):
    """The latest known position of every asset. Unchanged data is answered with 304."""
    sweep_delta_engine.ensure_initial_sweep()
    names = split_layers(layers)
    tracks = db.query_geo_tracks(
        layer_types=names,
        since_iso=parse_timestamp(since).isoformat() if since else None,
        bbox=parse_bbox(bbox),
        limit=limit + 1,
        latest_only=True,
        include_sample=include_sample,
    )
    truncated = len(tracks) > limit
    # An aircraft or vessel that has been silent for hours is no longer where it was last seen
    tracks = [
        t for t in tracks[:limit]
        if t["layer_type"] not in MOVING_LAYERS or position_age_minutes(t) <= MAX_MOVING_ASSET_AGE_MINUTES
    ]
    features = [track_feature(t, current_telemetry_status(t)) for t in tracks]

    # Add GPS interference zones if aircraft present
    for z in spatiotemporal_engine.compute_gps_interference_zones(tracks):
        features.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": z["polygon"]},
            "properties": {
                "layer_type": "GPS_JAMMING",
                "display_label": f"GPS Interference Zone ({z['severity']})",
                "severity": z["severity"],
                "aircraft_count": z["aircraft_count"],
                "avg_nacp": z["avg_nacp"],
                "telemetry_status": "DERIVED_INFERENCE",
            },
        })

    newest = max((t["observed_at"] for t in tracks), default="")
    digest = hashlib.sha256("|".join(f"{f['properties'].get('track_id')}{f['properties'].get('telemetry_status')}" for f in features).encode()).hexdigest()[:20]
    return fast_json({
        "type": "FeatureCollection",
        "features": features,
        "count": len(features),
        "truncated": truncated,
        "newest_report": newest or None,
        "sanctions_list": sanctions_loader.source,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }, request, digest)


@app.get("/api/v1/geospatial/replay")
def get_geospatial_replay(
    timestamp_iso: str = Query(..., description="Target timestamp ISO"),
    window_minutes: int = Query(30, ge=1, le=1440),
    layers: Optional[str] = Query(None),
    limit: int = Query(5000, ge=1, le=50000),
    include_sample: bool = Query(True),
):
    """Where each asset was last seen at the given time, looking back `window_minutes`."""
    target_dt = parse_timestamp(timestamp_iso)
    tracks = db.query_geo_tracks(
        layer_types=split_layers(layers),
        since_iso=(target_dt - datetime.timedelta(minutes=window_minutes)).isoformat(),
        until_iso=target_dt.isoformat(),
        limit=limit + 1,
        latest_only=True,
        include_sample=include_sample,
    )
    features = [track_feature(t, "HISTORICAL") for t in tracks[:limit]]
    return fast_json({
        "type": "FeatureCollection",
        "features": features,
        "replay_timestamp": target_dt.isoformat(),
        "window_minutes": window_minutes,
        "count": len(features),
        "truncated": len(tracks) > limit,
    })


@app.get("/api/v1/geospatial/satellites")
def get_satellites_endpoint(timestamp_iso: Optional[str] = None):
    # An explicit time also means the positions are not stored: the map polls this every 15 seconds
    target_dt = parse_timestamp(timestamp_iso) if timestamp_iso else datetime.datetime.now(datetime.timezone.utc)
    return satellite_adapter.fetch_live_satellites(target_time=target_dt)


@app.get("/api/v1/geospatial/proximity")
def get_geospatial_proximity(
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    radius_km: float = Query(50.0, ge=1.0, le=500.0),
    layers: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """Assets whose latest known position is within radius_km of a point."""
    proximate = spatiotemporal_engine.find_proximate_assets(
        center_lat=lat,
        center_lon=lon,
        radius_km=radius_km,
        layer_types=split_layers(layers),
        limit=limit,
    )
    return {
        "center": {"lat": lat, "lon": lon},
        "radius_km": radius_km,
        "count": len(proximate),
        "proximate_assets": proximate,
    }


# -----------------------------------------------------------------------------
# GEOFENCES & REAL-TIME SSE ENDPOINTS
# -----------------------------------------------------------------------------

class GeofenceCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    polygon_geojson: Any  # GeoJSON Feature or Polygon, or a list of [lon, lat] pairs
    monitored_layers: Optional[List[str]] = None
    min_severity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] = "MEDIUM"
    notify_channels: Optional[List[Literal["SSE", "TELEGRAM", "DISCORD"]]] = None


@app.post("/api/v1/geofences")
def create_geofence_endpoint(req: GeofenceCreateRequest):
    try:
        ring = parse_polygon(req.polygon_geojson)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"Invalid polygon: {e}") from None
    gid = db.create_geofence(
        name=req.name,
        polygon_geojson=json.dumps({"type": "Polygon", "coordinates": [ring]}),
        monitored_layers=req.monitored_layers,
        min_severity=req.min_severity,
        notify_channels=req.notify_channels,
    )
    return {"geofence_id": gid, "name": req.name, "status": "CREATED"}


@app.get("/api/v1/geofences")
def list_geofences_endpoint(active_only: bool = True):
    return db.list_geofences(active_only=active_only)


@app.delete("/api/v1/geofences/{geofence_id}")
def delete_geofence_endpoint(geofence_id: str):
    ok = db.delete_geofence(geofence_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Geofence not found")
    return {"status": "DELETED", "geofence_id": geofence_id}


@app.get("/api/v1/stream")
async def sse_event_stream():
    return StreamingResponse(
        alert_engine.subscribe_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# -----------------------------------------------------------------------------
# PRIVACY-PRESERVING VISUAL INTELLIGENCE STUDIO ENDPOINTS
# -----------------------------------------------------------------------------

def is_explicitly_off(value: Any) -> bool:
    """Blurring is switched off only by a clear "false"; anything unclear keeps it on."""
    return str(value).strip().lower() in ("false", "0", "off", "no")


def analyze_and_store_image(image: bytes, filename: str, investigation_id: str, blur: bool) -> Dict[str, Any]:
    forensics = media_forensics_engine.parse_image_forensics(image, filename=filename)
    vision = vision_engine.analyze_image(image, blur_bystanders=blur)
    # Turning blur off only affects this response. The stored copy is always blurred.
    stored = vision if blur else vision_engine.analyze_image(image, blur_bystanders=True)
    gps = forensics["gps_coordinates"]
    asset_id = db.save_visual_asset({
        "investigation_id": investigation_id,
        "filename": filename,
        "sha256_hash": forensics["sha256_hash"],
        "phash_64": forensics["phash_64"],
        "dhash_64": forensics["dhash_64"],
        "ahash_64": forensics["ahash_64"],
        "width": vision["dimensions"][0],
        "height": vision["dimensions"][1],
        "laplacian_sharpness": vision["laplacian_sharpness"],
        "quality_grade": vision["quality_grade"],
        "faces_detected": vision["faces_detected"],
        "bystanders_blurred": True,
        "exif_json": forensics["exif"],
        "c2pa_json": forensics["c2pa"],
        "lat": gps[0] if gps else None,
        "lon": gps[1] if gps else None,
        "redacted_image_b64": stored["processed_image_b64"],
    })
    return {
        "asset_id": asset_id,
        "filename": filename,
        "forensics": forensics,
        "vision": {
            "faces_detected": vision["faces_detected"],
            "detector_mode": vision["detector_mode"],
            "redaction_warning": vision["redaction_warning"],
            "laplacian_sharpness": vision["laplacian_sharpness"],
            "quality_grade": vision["quality_grade"],
            "quality_gate_passed": vision["quality_gate_passed"],
            "bystanders_blurred": blur,
            "face_crops": vision["faces"],
        },
        "similar_assets_count": forensics["similar_assets_count"],
        "similar_assets": forensics["similar_assets"][:5],
        "redacted_image_b64": vision["processed_image_b64"],
    }


@app.post("/api/v1/visual/analyze")
async def analyze_visual_asset(request: Request, blur_bystanders: bool = Query(True)):
    """Accepts JSON with `image_b64`, or a multipart form with `file`."""
    if "application/json" in request.headers.get("content-type", ""):
        try:
            fields: Any = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="Request body is not valid JSON") from None
        if not isinstance(fields, dict):
            raise HTTPException(status_code=400, detail="Expected a JSON object")
    else:
        fields = await request.form()

    upload = fields.get("file")
    if hasattr(upload, "read"):
        image, name = await read_upload(upload), upload.filename
    else:
        image, name = decode_base64_image(fields.get("image_b64", "")), fields.get("filename")

    return await asyncio.to_thread(
        analyze_and_store_image,
        image,
        clean_filename(name, "upload.jpg"),
        str(fields.get("investigation_id") or "default"),
        not is_explicitly_off(fields.get("blur_bystanders", blur_bystanders)),
    )


class GalleryEnrollRequest(BaseModel):
    image_b64: str
    subject_name: str
    consent_purpose: str
    consent_attestation: bool
    expiration_days: int = 90


@app.post("/api/v1/visual/gallery/enroll")
def enroll_consented_gallery_subject(req: GalleryEnrollRequest):
    if not req.consent_attestation:
        raise HTTPException(
            status_code=403,
            detail="Biometric enrollment rejected: Explicit consent attestation is legally mandatory.",
        )
    img_bytes = decode_base64_image(req.image_b64)
    try:
        result = consent_guard.enroll_subject(
            image_bytes=img_bytes,
            subject_name=req.subject_name,
            consent_purpose=req.consent_purpose,
            consent_attestation=req.consent_attestation,
            expiration_days=req.expiration_days,
        )
        return result
    except ConsentViolationError as cve:
        raise HTTPException(status_code=403, detail=str(cve))
    except QualityGateRejectionError as qre:
        raise HTTPException(status_code=422, detail=str(qre))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


class VerifyProbeRequest(BaseModel):
    probe_image_b64: str
    consent_reason: str
    bbox: Optional[List[int]] = None


@app.post("/api/v1/visual/verify")
def verify_visual_probe(req: VerifyProbeRequest):
    if not req.consent_reason or not req.consent_reason.strip():
        raise HTTPException(
            status_code=403,
            detail="Verification rejected: consent_reason is mandatory. Unconsented stranger matching is architecturally blocked.",
        )
    img_bytes = decode_base64_image(req.probe_image_b64)
    try:
        result = consent_guard.verify_against_gallery(
            probe_image_bytes=img_bytes,
            consent_reason=req.consent_reason,
            bbox=req.bbox,
        )
        return result
    except ConsentViolationError as cve:
        raise HTTPException(status_code=403, detail=str(cve))
    except QualityGateRejectionError as qre:
        raise HTTPException(status_code=422, detail=str(qre))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/api/v1/visual/assets")
def list_visual_assets_endpoint(limit: Limit = 100):
    """Lists stored images without their pixels; fetch one asset to get its redacted image."""
    return [{k: v for k, v in a.items() if k != "redacted_image_b64"} for a in db.list_visual_assets(limit=limit)]


@app.get("/api/v1/visual/assets/{asset_id}")
def get_visual_asset_endpoint(asset_id: str):
    asset = db.get_visual_asset(asset_id)
    if not asset:
        raise HTTPException(status_code=404, detail="Visual asset not found")
    return asset


@app.get("/api/v1/visual/gallery")
def list_gallery_subjects_endpoint(non_expired_only: bool = True):
    subjects = db.list_consented_faces(non_expired_only=non_expired_only)
    return [{k: v for k, v in s.items() if k not in ("embedding_blob", "image_sha256")} for s in subjects]


@app.delete("/api/v1/visual/gallery/{gallery_id}")
def revoke_gallery_subject_endpoint(gallery_id: str):
    with db.get_connection() as conn:
        cur = conn.execute("DELETE FROM consented_face_gallery WHERE gallery_id = ?;", (gallery_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Subject not found")
    db.append_audit_log(action="CONSENT_GALLERY_REVOKE", details=f"Revoked consented gallery ID: {gallery_id}")
    return {"status": "REVOKED", "gallery_id": gallery_id}


# -----------------------------------------------------------------------------
# SANCTIONS & CAMERAS LOOKUP ENDPOINTS
# -----------------------------------------------------------------------------

@app.get("/api/v1/sanctions/lookup")
def lookup_sanctions(
    mmsi: Optional[str] = None,
    imo: Optional[str] = None,
    icao24: Optional[str] = None,
    tail_number: Optional[str] = None,
    name: Optional[str] = None,
):
    match = sanctions_loader.match_asset(
        mmsi=mmsi,
        imo=imo,
        icao24=icao24,
        tail_number=tail_number,
        name=name,
    )
    return {"matched": match is not None, "record": match}


@app.get("/api/v1/cameras")
def get_cameras_endpoint():
    cameras = camera_adapter.fetch_cameras()
    return {"cameras": cameras, "count": len(cameras)}


# -----------------------------------------------------------------------------
# Static UI Mount
# -----------------------------------------------------------------------------

assets_path = FRONTEND_DIR / "assets"
if assets_path.exists():
    app.mount("/assets", StaticFiles(directory=str(assets_path)), name="assets")


@app.get("/", response_class=HTMLResponse)
def serve_index():
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return HTMLResponse(content=index_file.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>LocalOSINT</h1><p>The frontend files are missing.</p>", status_code=500)
