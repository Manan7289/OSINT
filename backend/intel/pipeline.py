"""backend/intel/pipeline.py - Runs the providers on their own schedules and stores what they return.

fetch -> validate and normalise (provider) -> deduplicate, locate, link evidence (store) -> watchlists.
Each provider runs alone: a failure is recorded for the source health view and pauses only that one.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import threading
from typing import Any, Callable, Dict, List, Optional

from backend.collectors.feed_client import is_offline
from backend.core.database import DatabaseManager, db
from backend.core.security import CircuitBreaker
from backend.core.spatiotemporal import compute_gps_interference_zones, position_age_minutes
from backend.intel.claims import ClaimDesk, claim_desk
from backend.intel.model import Evidence, IntelEvent, parse_time, utcnow
from backend.intel.news import NewsDesk, news_desk
from backend.intel.personal import evaluate_watchlists
from backend.intel.providers import Provider, ProviderError, build_providers
from backend.intel.store import IntelStore, intel_store

logger = logging.getLogger(__name__)

RETENTION_DAYS = int(os.environ.get("LOCALOSINT_INTEL_RETENTION_DAYS", "120"))
MAX_BACKOFF_MINUTES = 240
MAX_MESSAGES_PER_RUN = 10


class IntelPipeline:
    def __init__(self, database: DatabaseManager = db, store: IntelStore = intel_store, news: NewsDesk = news_desk,
                 claims: ClaimDesk = claim_desk, providers: Optional[Dict[str, Provider]] = None) -> None:
        self.db, self.store, self.news, self.claims = database, store, news, claims
        self.providers = build_providers() if providers is None else providers
        self.breaker = CircuitBreaker(failure_threshold=3, cooldown_seconds=600.0)
        self._due: Dict[str, datetime.datetime] = {}
        self._failures: Dict[str, int] = {}
        self._running: set = set()
        self._lock = threading.Lock()

    @property
    def scheduled(self) -> List[Provider]:
        return [p for p in self.providers.values() if p.kind in ("EVENTS", "NEWS", "CLAIMS")]

    def state(self, provider: Provider) -> str:
        """Why a provider cannot run right now, or READY."""
        if provider.kind in ("DERIVED", "MANUAL"):
            return "READY"
        if provider.missing_configuration():
            return "NOT_CONFIGURED"
        return "OFFLINE" if is_offline(self.db) else "READY"

    def next_run(self, provider_id: str) -> Optional[datetime.datetime]:
        return self._due.get(provider_id)

    def due(self, now: datetime.datetime) -> List[str]:
        return [p.id for p in self.scheduled if self._due.get(p.id, now) <= now and self.state(p) == "READY" and p.id not in self._running]

    def run(self, provider_id: str, force: bool = False) -> Dict[str, Any]:
        """One complete run. Returns what happened and the watchlist hits. Never raises for provider problems."""
        provider = self.providers[provider_id]
        state = self.state(provider)
        if state != "READY" or provider.kind in ("DERIVED", "MANUAL"):
            return {"provider": provider_id, "status": state if state != "READY" else "NOT_SCHEDULED", "alerts": []}
        with self._lock:
            if provider_id in self._running:
                return {"provider": provider_id, "status": "RUNNING", "alerts": []}
            self._running.add(provider_id)
        started = utcnow()
        try:
            if not self.breaker.allow_request(provider_id) and not force:
                return {"provider": provider_id, "status": "PAUSED", "alerts": []}
            try:
                outcome = self._collect(provider, started)
            except ProviderError as exc:
                return self._failed(provider, started, str(exc))
            except Exception as exc:
                logger.exception("Provider %s failed", provider_id)
                return self._failed(provider, started, f"Unexpected {type(exc).__name__}")
            self.breaker.record_success(provider_id)
            self._failures.pop(provider_id, None)
            self._due[provider_id] = utcnow() + datetime.timedelta(minutes=provider.interval_minutes)
            return {"provider": provider_id, "status": "OK", **outcome}
        finally:
            with self._lock:
                self._running.discard(provider_id)

    def _collect(self, provider: Provider, started: datetime.datetime) -> Dict[str, Any]:
        past = parse_time(self.store.provider_history().get(provider.id, {}).get("last_success"))
        backlog = past is None or started - past > datetime.timedelta(days=2)
        if provider.kind == "EVENTS":
            events, records, malformed = provider.collect(started)
            result = self.store.ingest(events, started)
            result["rejected"] += malformed
        else:
            items = provider.fetch()
            records = len(items)
            desk: Any = self.news if provider.kind == "NEWS" else self.claims
            counts = desk.ingest(items, started)
            result = {"created": [None] * counts["created"], "updated": [None] * counts.get("revised", 0), "rejected": counts.get("rejected", 0)}
        covers = started - datetime.timedelta(days=provider.covers_days)  # some sources only know after reading how far it reached
        self.store.record_run(provider.id, started, "OK", result, records, covers, tolerance=provider.tolerance)
        alerts: List[Dict[str, Any]] = []
        if provider.kind == "EVENTS":
            alerts = evaluate_watchlists(self.db, self.store, [*result["created"], *result["updated"], *result["corroborated"]], backlog)
        return {"records": records, "created": len(result["created"]), "updated": len(result["updated"]), "rejected": result["rejected"], "alerts": alerts}

    def _failed(self, provider: Provider, started: datetime.datetime, message: str) -> Dict[str, Any]:
        self.breaker.record_failure(provider.id)
        count = self._failures[provider.id] = self._failures.get(provider.id, 0) + 1
        pause = min(MAX_BACKOFF_MINUTES, provider.interval_minutes * 2 ** min(count - 1, 6))
        self._due[provider.id] = utcnow() + datetime.timedelta(minutes=pause)
        self.store.record_run(provider.id, started, "ERROR", message=message)
        logger.warning("Provider %s failed (%s in a row): %s", provider.id, count, message)
        return {"provider": provider.id, "status": "ERROR", "message": message, "alerts": []}

    def derive_interference(self) -> List[Dict[str, Any]]:
        """Stores areas where several aircraft report poor position accuracy. Sample aircraft are ignored."""
        started = utcnow()
        since = (started - datetime.timedelta(minutes=60)).isoformat()
        aircraft = [t for t in self.db.query_geo_tracks(["AIRCRAFT"], since_iso=since, limit=20000, latest_only=True, include_sample=False)
                    if position_age_minutes(t, started) <= 60]
        if not aircraft:
            return []
        events = []
        for zone in compute_gps_interference_zones(aircraft):
            if zone["aircraft_count"] < 3:
                continue  # fewer can simply be faulty receivers
            lat, lon = zone["center_lat"], zone["center_lon"]
            events.append(IntelEvent(
                provider="gps_derived", native_id=f"{started:%Y%m%d}-{round(lat)}-{round(lon)}", category="INFRASTRUCTURE", event_type="GNSS_INTERFERENCE",
                title="Possible satellite navigation interference",
                summary="Aircraft in this area report unusually poor position accuracy. Jamming is one possible cause. This is a calculation, not a report.",
                event_time=started.replace(hour=0, minute=0, second=0, microsecond=0), published_at=started, updated_at=started, status="ONGOING", lat=lat, lon=lon,
                precision="AREA", geometry={"type": "Polygon", "coordinates": zone["polygon"]}, severity=min(0.7, 0.3 + zone["aircraft_count"] / 50),
                severity_basis=f"{zone['aircraft_count']} aircraft affected", measures={"aircraft": zone["aircraft_count"], "derived": True},
                evidence=[Evidence("ADS-B aircraft reports", "adsb", "C", "", "Derived from reported position accuracy", started)],
            ))
        result = self.store.ingest(events, started)
        self.store.record_run("gps_derived", started, "OK", result, len(aircraft), started)
        return evaluate_watchlists(self.db, self.store, result["created"])

    async def loop(self, publish: Callable[[str, Dict[str, Any]], Any]) -> None:
        """Runs due providers until cancelled, at most three at a time."""
        gate = asyncio.Semaphore(3)
        tasks: set = set()

        async def one(provider_id: str) -> None:
            async with gate:
                await self.announce(await asyncio.to_thread(self.run, provider_id), publish)

        await asyncio.sleep(3)
        last_prune: Optional[datetime.datetime] = None
        while True:
            now = utcnow()
            try:
                for provider_id in await asyncio.to_thread(self.due, now):
                    self._due[provider_id] = now + datetime.timedelta(minutes=5)  # not started twice while it waits
                    task = asyncio.create_task(one(provider_id))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                if last_prune is None or now - last_prune > datetime.timedelta(hours=12):
                    last_prune = now
                    await asyncio.to_thread(self.store.prune, RETENTION_DAYS)
            except Exception:
                logger.exception("Intelligence scheduler error")
            await asyncio.sleep(20)

    @staticmethod
    async def announce(outcome: Dict[str, Any], publish: Callable[[str, Dict[str, Any]], Any]) -> None:
        if outcome["status"] in ("OK", "ERROR"):
            await publish("INTEL_UPDATED", {k: outcome.get(k) for k in ("provider", "status", "created", "updated")})
        for n, alert in enumerate(outcome["alerts"]):
            # All alerts reach the page. A flood is not passed on to Telegram or Discord.
            await publish("INTEL_ALERT", alert if n < MAX_MESSAGES_PER_RUN else {**alert, "channels": []})


intel_pipeline = IntelPipeline()
