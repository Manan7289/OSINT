"""backend/routers/intel.py - API of the regional intelligence layer.

`dataset=sample` answers from invented records in a separate database. `at` answers as of a past
moment and never uses anything published after it.
"""

from __future__ import annotations

import asyncio
import datetime
import re
import urllib.parse
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, model_validator

from backend.alerts.alert_engine import alert_engine
from backend.collectors.feed_client import is_offline
from backend.core import config
from backend.core.database import db
from backend.intel import exports, personal
from backend.intel.claims import from_claimreview
from backend.intel.geography import geography
from backend.intel.model import CATEGORIES, RELIABILITY, UNKNOWN_COLOUR, Evidence, IntelEvent, short_hash, utcnow
from backend.intel.pipeline import intel_pipeline
from backend.intel.service import EVENT_CATEGORIES, MAX_HOURS, Dataset, dataset, live, region_name
from backend.routers.common import fast_json, parse_bbox, parse_timestamp, split_list

router = APIRouter(prefix="/api/v1/intel", tags=["Intelligence"])

Hours = Annotated[float, Query(ge=1, le=MAX_HOURS, description="Length of the period in hours")]
RegionId = Annotated[str, Field(pattern=r"^[A-Z]{2}(-[A-Za-z0-9~_.-]{1,12})?(/.{1,80})?$")]
Confidence = Literal["LOW", "MEDIUM", "HIGH"]
UnitInterval = Annotated[float, Field(ge=0, le=1)]


class View:
    """The two parameters every read shares."""

    def __init__(self, dataset_name: Literal["live", "sample"] = Query("live", alias="dataset"), at: Optional[str] = Query(None, description="Show the state of knowledge at this time")) -> None:
        self.data: Dataset = dataset(dataset_name)
        self.at: Optional[datetime.datetime] = parse_timestamp(at) if at else None
        if self.at and self.at >= utcnow():
            self.at = None  # the future is not known, so this is the live view


Viewed = Annotated[View, Depends(View)]


def categories_or_error(value: Optional[str]) -> Optional[List[str]]:
    names = split_list(value)
    unknown = [n for n in names or [] if n.upper() not in CATEGORIES]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown category: {', '.join(unknown)}")
    return [n.upper() for n in names] if names else None


class Filters:
    def __init__(self, categories: Optional[str] = None, region: Optional[str] = None, min_severity: float = Query(0, ge=0, le=1), confidence: Optional[Confidence] = None,
                 q: str = Query("", max_length=200), bbox: Optional[str] = None, violence: Optional[Literal["NONE_REPORTED", "REPORTED", "UNKNOWN", "NOT_APPLICABLE"]] = None, breaking: bool = False) -> None:
        self.values: Dict[str, Any] = {"categories": categories_or_error(categories), "region": region, "min_severity": min_severity, "confidence": confidence, "text": q.strip(),
                                       "bbox": parse_bbox(bbox), "violence": violence, "breaking_only": breaking}


Filtered = Annotated[Filters, Depends(Filters)]


# ---------------------------------------------------------------------------- reading


@router.get("/config")
def get_config() -> Dict[str, Any]:
    return {"categories": live.categories(), "unknown_colour": UNKNOWN_COLOUR, "reliability": RELIABILITY, "max_hours": MAX_HOURS,
            "offline": is_offline(db), "offline_fixed": config.OFFLINE_MODE, "districts": geography.district_countries()}


@router.get("/regions")
def get_regions(view: Viewed, hours: Hours = 168, country: Optional[str] = Query(None, pattern="^[A-Z]{2}$")):
    """Activity per category for every country, or for the states of `country`."""
    return fast_json(view.data.regions(view.at, hours, country))


@router.get("/regions/{region_id:path}/report")
def export_region(region_id: str, view: Viewed, hours: Hours = 168, format: Literal["pdf", "json"] = "pdf"):
    report = view.data.region(region_id, view.at, hours)
    if format == "json":
        return download(fast_json(report).body, "application/json", f"region-{region_id}", "json")
    return download(exports.region_pdf(report, {k: v["label"] for k, v in CATEGORIES.items()}), "application/pdf", f"region-{region_id}", "pdf")


@router.get("/regions/{region_id:path}")
def get_region(region_id: str, view: Viewed, hours: Hours = 168, compare_to: Optional[str] = None):
    """The dossier of one region. `compare_to` is the end of the period to compare with."""
    return fast_json(view.data.region(region_id, view.at, hours, parse_timestamp(compare_to) if compare_to else None))


@router.get("/compare")
def compare_regions(view: Viewed, regions: str, hours: Hours = 168):
    names = split_list(regions) or []
    if not 2 <= len(names) <= 4:
        raise HTTPException(status_code=422, detail="Give two to four regions")
    rows = []
    for name in names:
        full = view.data.region(name, view.at, hours)
        rows.append({k: full[k] for k in ("id", "name", "area_km2", "summary", "categories", "event_total", "independent_sources", "timeline", "comparison", "precision", "misinformation")})
    return fast_json({"regions": rows, "coverage": full["coverage"], "at": full["at"], "hours": hours, "state": full["state"]})


@router.get("/events")
def get_events(view: Viewed, filters: Filtered, hours: Hours = 168, limit: int = Query(10000, ge=1, le=20000)):
    return fast_json(view.data.events(view.at, hours, limit, **filters.values))


@router.get("/leads")
def get_leads(view: Viewed, filters: Filtered, hours: Hours = 168, limit: int = Query(500, ge=1, le=5000)):
    """Machine-read reports that no headline and no other source supports. They count nowhere."""
    return fast_json(view.data.leads(view.at, hours, limit, **filters.values))


@router.get("/events/{event_id:path}")
def get_event(event_id: str, view: Viewed):
    return fast_json(view.data.event(event_id, view.at))


@router.get("/timeline")
def get_timeline(view: Viewed, hours: Hours = 168, buckets: int = Query(96, ge=4, le=400)):
    return fast_json(view.data.timeline(view.at, hours, buckets))


@router.get("/stories")
def get_stories(view: Viewed, hours: Hours = 72, region: Optional[str] = None, q: str = Query("", max_length=200), kind: Literal["NEWS", "FACT_CHECK"] = "NEWS", limit: int = Query(60, ge=1, le=300)):
    return fast_json({"stories": view.data.news.stories(at=view.at, hours=hours, region=region, text=q, kind=kind, limit=limit), **view.data.data_state(view.at)})


@router.get("/claims")
def get_claims(view: Viewed, region: Optional[str] = None, role: Optional[Literal["ORIGIN", "CIRCULATION", "SUBJECT"]] = None,
               verdict: Optional[Literal["TRUE", "FALSE", "MISLEADING", "DISPUTED", "UNVERIFIED", "INSUFFICIENT_EVIDENCE"]] = None, q: str = Query("", max_length=200), limit: int = Query(100, ge=1, le=1000)):
    return fast_json({"claims": view.data.claims.list(at=view.at, region=region, role=role, verdict=verdict, text=q, limit=limit)})


@router.get("/briefing")
def get_briefing(view: Viewed, hours: Hours = 24, regions: Optional[str] = None, format: Literal["json", "pdf"] = "json"):
    names = split_list(regions) or []
    if any(geography.region(n) is None for n in names):
        raise HTTPException(status_code=422, detail="Unknown region")
    data = view.data.briefing(view.at, hours, names)
    return download(exports.briefing_pdf(data), "application/pdf", "briefing", "pdf") if format == "pdf" else fast_json(data)


@router.get("/sources")
def get_sources(view: Viewed, hours: Hours = 168):
    return fast_json({"sources": view.data.sources(), "coverage": view.data.coverage(view.at or utcnow(), hours), **view.data.data_state(view.at)})


@router.get("/chokepoints")
def get_chokepoints(view: Viewed, hours: Hours = 168):
    return fast_json({"chokepoints": view.data.chokepoints(view.at, hours), **view.data.data_state(view.at)})


@router.get("/places")
def search_places(q: str = Query(min_length=1, max_length=100), limit: int = Query(12, ge=1, le=50)):
    return fast_json({"places": geography.search(q, limit)})


@router.get("/locate")
def locate(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    country, admin1 = geography.locate(lat, lon)
    return {"country": geography.region(country).info() if country else None, "admin1": geography.region(admin1).info() if admin1 else None}


@router.get("/districts/{country}")
def get_districts(country: str):
    """District outlines that the owner imported for a country, in the format of the bundled files."""
    data = geography.district_file(country)
    if data is None:
        raise HTTPException(status_code=404, detail="No district boundaries were imported for this country")
    return Response(data, media_type="application/json", headers={"Cache-Control": "no-cache"})


@router.get("/export")
def export_events(view: Viewed, filters: Filtered, hours: Hours = 168, format: Literal["csv", "json", "geojson", "pdf"] = "csv"):
    """The filtered events with their evidence."""
    moment, events = view.data.window(view.at, hours)
    chosen = sorted((e for e in events if view.data.passes(e, **filters.values)), key=lambda e: e["event_time"], reverse=True)[:20000]
    state = view.data.data_state(view.at)["state"]
    meta = {"data_state": state, "generated_at": utcnow().isoformat(), "as_of": moment.isoformat(), "hours": hours, "note": exports.BOUNDARY_NOTE, **({"warning": exports.SAMPLE_NOTE} if state == "SAMPLE" else {})}
    if format == "csv":
        return download(exports.events_csv(chosen, state).encode("utf-8-sig"), "text/csv; charset=utf-8", "events", "csv")
    if format == "geojson":
        return download(exports.events_geojson(chosen, meta).encode(), "application/geo+json", "events", "geojson")
    if format == "json":
        return download(fast_json({**meta, "events": chosen}).body, "application/json", "events", "json")
    where = region_name(filters.values["region"]) if filters.values["region"] else "Worldwide"
    listed = chosen[:250]
    return download(exports.pdf("Event list", f"{where}  |  {hours:g} hours up to {moment:%Y-%m-%d %H:%M} UTC  |  {len(listed)} of {len(chosen)} events", [{"heading": "Events", "events": listed}], state), "application/pdf", "events", "pdf")


def download(body: bytes, media_type: str, name: str, extension: str) -> Response:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", name)
    return Response(body, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{safe}-{utcnow():%Y%m%d-%H%M}.{extension}"'})


# ---------------------------------------------------------------------------- writing


class CategoryChange(BaseModel):
    colour: Optional[str] = Field(None, pattern=r"^#[0-9a-fA-F]{6}$")
    half_life_hours: Optional[float] = Field(None, ge=1, le=24 * 90)
    enabled: Optional[bool] = None


@router.put("/config/categories")
def put_categories(changes: Dict[str, CategoryChange]):
    return {"categories": live.save_categories({k: v.model_dump(exclude_none=True) for k, v in changes.items()})}


@router.post("/sources/{provider_id}/refresh")
async def refresh_source(provider_id: str):
    if provider_id not in intel_pipeline.providers:
        raise HTTPException(status_code=404, detail="Unknown source")
    outcome = await asyncio.to_thread(intel_pipeline.run, provider_id, True)
    await publish(outcome)
    return {k: v for k, v in outcome.items() if k != "alerts"}


async def publish(outcome: Dict[str, Any]) -> None:
    """Tells open browsers, and forwards watchlist hits to the channels the watchlist names."""
    await intel_pipeline.announce(outcome, publish_event)


async def publish_event(kind: str, data: Dict[str, Any]) -> None:
    await alert_engine.broadcast_event(kind, data)
    if kind == "INTEL_ALERT" and data.get("channels"):
        await asyncio.to_thread(alert_engine.dispatch_alert_notifications, f"{data['watchlist']}: {data['title']}",
                                f"Severity {data['severity']:.2f}, {data['confidence'].lower()} confidence.", "HIGH", data["channels"])


class EvidenceIn(BaseModel):
    source_name: str = Field(min_length=1, max_length=200)
    url: str = Field(max_length=2000, pattern=r"^https?://")
    title: str = Field("", max_length=300)
    reliability: Literal["A", "B", "C", "D", "F"] = "F"
    stance: Literal["SUPPORTS", "CONTRADICTS", "CONTEXT"] = "SUPPORTS"
    published_at: Optional[str] = None

    def build(self) -> Evidence:
        host = (urllib.parse.urlsplit(self.url).hostname or "").removeprefix("www.")
        if not host:
            raise HTTPException(status_code=422, detail="The link has no host name")
        published = parse_timestamp(self.published_at) if self.published_at else None
        return Evidence(self.source_name, host, self.reliability, self.url, self.title, published, self.stance)


class EventIn(BaseModel):
    category: Literal["CONFLICT", "UNREST", "POLITICAL", "WEATHER", "GEOLOGICAL", "CONNECTIVITY", "ENVIRONMENT", "INFRASTRUCTURE", "HUMANITARIAN"]
    title: str = Field(min_length=3, max_length=280)
    summary: str = Field("", max_length=1200)
    event_time: str
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lon: Optional[float] = Field(None, ge=-180, le=180)
    precision: Literal["EXACT", "CITY", "ADMIN1", "COUNTRY", "UNKNOWN"] = "CITY"
    country: Optional[str] = Field(None, pattern="^[A-Z]{2}$")
    severity: UnitInterval
    violence: Literal["NONE_REPORTED", "REPORTED", "UNKNOWN", "NOT_APPLICABLE"] = "UNKNOWN"
    ongoing: bool = False
    evidence: List[EvidenceIn] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def located(self) -> "EventIn":
        if (self.lat is None) != (self.lon is None):
            raise ValueError("Give both coordinates or neither")
        if self.country and self.country not in geography.countries:
            raise ValueError("Unknown country")
        return self


@router.post("/events", status_code=201)
async def create_event(req: EventIn):
    """Records an event of your own. At least one linked source is required."""
    when = parse_timestamp(req.event_time)
    lat, lon = req.lat, req.lon
    if lat is None and req.country:
        lon, lat = geography.countries[req.country].label
        precision = "COUNTRY"
    else:
        precision = req.precision
    event = IntelEvent(
        provider="analyst", native_id=short_hash(req.category, req.title.lower(), when.isoformat()), category=req.category, event_type="ANALYST_REPORT", title=req.title, summary=req.summary, event_time=when,
        updated_at=utcnow() if req.ongoing else None, status="ONGOING" if req.ongoing else "ENDED", lat=lat, lon=lon, precision=precision, country=req.country, severity=req.severity,
        severity_basis="Your own estimate", violence=req.violence, evidence=[e.build() for e in req.evidence])
    result = await asyncio.to_thread(intel_pipeline.store.ingest, [event])
    if result["rejected"]:
        raise HTTPException(status_code=422, detail="The event was refused. Check the time, the position and its precision.")
    db.append_audit_log("INTEL_EVENT_ADDED", f"{event.event_id}: {req.title}")
    alerts = await asyncio.to_thread(personal.evaluate_watchlists, db, intel_pipeline.store, result["created"])
    await publish({"provider": "analyst", "status": "OK", "created": len(result["created"]), "updated": len(result["updated"]), "alerts": alerts})
    return {"event_id": event.event_id, "created": bool(result["created"])}


@router.post("/evidence/{event_id:path}", status_code=201)
def add_evidence(event_id: str, req: EvidenceIn):
    """Links a report to an existing event, also one that contradicts it."""
    added = intel_pipeline.store.add_evidence(event_id, req.build())
    if added:
        db.append_audit_log("INTEL_EVIDENCE_ADDED", f"{event_id}: {req.stance} {req.url}")
    return {"added": added}


@router.post("/claims/import", status_code=201)
def import_claims(items: List[Dict[str, Any]] = Body(max_length=2000)):
    """Imports schema.org ClaimReview objects, the format fact-checkers publish."""
    claims, malformed = [], 0
    for item in items:
        try:
            claims.append(from_claimreview(item))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            malformed += 1
    result = live.claims.ingest(claims)
    live.store.touch()
    db.append_audit_log("INTEL_CLAIMS_IMPORTED", f"{result['created']} new claims from {len(items)} records")
    return {**result, "rejected": result["rejected"] + malformed}


class ClaimRegionIn(BaseModel):
    region_id: RegionId
    role: Literal["ORIGIN", "CIRCULATION", "SUBJECT"]
    basis: str = Field(min_length=5, max_length=500)
    evidence_url: str = Field(max_length=2000, pattern=r"^https?://")


@router.post("/claims/{claim_id}/regions", status_code=201)
def add_claim_region(claim_id: str, req: ClaimRegionIn):
    """Records where a claim started, spread, or what it is about. A link that shows it is required."""
    live.claims.set_region(claim_id, req.region_id, req.role, req.basis, req.evidence_url)
    live.store.touch()
    db.append_audit_log("INTEL_CLAIM_REGION", f"{claim_id}: {req.role} {req.region_id}")
    return {"status": "SAVED"}


# ---------------------------------------------------------------------------- watchlists and personal items


class Area(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    radius_km: float = Field(gt=0, le=2000)


class WatchlistIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    enabled: bool = True
    regions: List[RegionId] = Field(default_factory=list, max_length=100)
    categories: List[str] = Field(default_factory=list)
    area: Optional[Area] = None
    min_severity: UnitInterval = 0.0
    min_confidence: Confidence = "LOW"
    keywords: List[Annotated[str, Field(max_length=80)]] = Field(default_factory=list, max_length=30)
    channels: List[Literal["TELEGRAM", "DISCORD"]] = Field(default_factory=list)

    @model_validator(mode="after")
    def known(self) -> "WatchlistIn":
        if any(c not in EVENT_CATEGORIES for c in self.categories):
            raise ValueError("Unknown category")
        if any(geography.region(r) is None for r in self.regions):
            raise ValueError("Unknown region")
        return self

    def definition(self) -> Dict[str, Any]:
        return self.model_dump(exclude={"name", "enabled"})


@router.get("/watchlists")
def get_watchlists():
    return {"watchlists": personal.list_watchlists(db)}


@router.post("/watchlists", status_code=201)
def create_watchlist(req: WatchlistIn):
    return personal.save_watchlist(db, req.name, req.definition(), req.enabled)


@router.put("/watchlists/{watchlist_id}")
def update_watchlist(watchlist_id: str, req: WatchlistIn):
    return personal.save_watchlist(db, req.name, req.definition(), req.enabled, watchlist_id)


@router.delete("/watchlists/{watchlist_id}")
def remove_watchlist(watchlist_id: str):
    personal.delete_watchlist(db, watchlist_id)
    return {"status": "DELETED"}


@router.get("/notifications")
def get_notifications(unread: bool = False, limit: int = Query(100, ge=1, le=500)):
    items = personal.notifications(db, unread, limit)
    return {"notifications": items, "unread": sum(w["unread"] for w in personal.list_watchlists(db))}


@router.post("/notifications/read")
def read_notifications(ids: Optional[List[int]] = Body(None, embed=True)):
    return {"marked": personal.mark_read(db, ids)}


Kind = Literal["SEARCH", "LAYOUT", "BOOKMARK", "ANNOTATION"]


class SavedItemIn(BaseModel):
    kind: Kind
    name: str = Field(min_length=1, max_length=200)
    payload: Dict[str, Any] = Field(default_factory=dict)


@router.get("/saved")
def get_saved(kind: Optional[Kind] = None):
    return {"items": personal.list_items(db, kind)}


@router.post("/saved", status_code=201)
def create_saved(req: SavedItemIn):
    return personal.save_item(db, req.kind, req.name, req.payload)


@router.put("/saved/{item_id}")
def update_saved(item_id: str, req: SavedItemIn):
    return personal.save_item(db, req.kind, req.name, req.payload, item_id)


@router.delete("/saved/{item_id}")
def remove_saved(item_id: str):
    personal.delete_item(db, item_id)
    return {"status": "DELETED"}


