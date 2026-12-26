"""backend/alerts/alert_engine.py - Server-Sent Events and outbound alert notifications.

Pushes sweep results and geofence entries to connected browsers, and sends geofence
entries to a Telegram chat or Discord webhook when a zone asks for that channel.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
from typing import Any, AsyncGenerator, Dict, List, Optional
import urllib.request

from backend.collectors.feed_client import is_offline
from backend.core.config import TRACK_RETENTION_DAYS
from backend.core.database import DatabaseManager, db
from backend.core.tls import tls_context

logger = logging.getLogger(__name__)

KEEPALIVE_SECONDS = 20.0


class AlertEngine:
    """Streams SSE updates and dispatches webhooks."""

    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database
        self._sse_subscribers: List[asyncio.Queue] = []
        self._lock = asyncio.Lock()

    async def subscribe_stream(self) -> AsyncGenerator[str, None]:
        """Subscribes an HTTP client to the SSE event stream."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        async with self._lock:
            self._sse_subscribers.append(queue)
        try:
            # Send initial keepalive
            yield f"event: connected\ndata: {json.dumps({'time': datetime.datetime.now(datetime.timezone.utc).isoformat()})}\n\n"
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            async with self._lock:
                if queue in self._sse_subscribers:
                    self._sse_subscribers.remove(queue)

    async def broadcast_event(self, event_type: str, data: Dict[str, Any]) -> None:
        """Pushes an event to all connected SSE clients."""
        payload = f"event: {event_type}\ndata: {json.dumps(data)}\n\n"
        async with self._lock:
            for q in list(self._sse_subscribers):
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass

    async def publish_sweep(self, result: Dict[str, Any], source: str) -> None:
        """Announces a finished sweep, then every asset that entered a geofence during it."""
        await self.broadcast_event("SWEEP_COMPLETED", {
            "sweep_id": result["sweep_id"],
            "escalation_score": result["escalation_score"],
            "deltas_count": result["deltas_count"],
            "stats": result.get("stats", {}),
            "source": source,
        })
        await asyncio.to_thread(self.db.prune_geo_tracks, TRACK_RETENTION_DAYS)
        if not result.get("stats", {}).get("geofence_alerts_count"):
            return
        deltas = await asyncio.to_thread(self.db.get_sweep_deltas, result["sweep_id"])
        zones = {z["geofence_id"]: z for z in await asyncio.to_thread(self.db.list_geofences)}
        for delta in (d for d in deltas if d["delta_type"] == "ENTERED_GEOFENCE"):
            zone = zones.get(delta["curr_value"].get("geofence_id"), {})
            await self.broadcast_event("GEOFENCE_BREACH", {
                "geofence_id": zone.get("geofence_id"),
                "zone_name": zone.get("name"),
                "entity_id": delta["entity_id"],
                "severity": delta["severity"],
                "title": delta["title"],
                "description": delta["description"],
                "lat": delta["lat"],
                "lon": delta["lon"],
            })
            channels = [c for c in zone.get("notify_channels", []) if c != "SSE"]
            if channels:
                await asyncio.to_thread(
                    self.dispatch_alert_notifications, delta["title"], delta["description"], delta["severity"], channels
                )

    def dispatch_alert_notifications(
        self,
        alert_title: str,
        alert_description: str,
        severity: str = "HIGH",
        channels: Optional[List[str]] = None,
    ) -> Dict[str, bool]:
        """Sends an alert to Telegram or Discord, using credentials from the environment."""
        dispatched: Dict[str, bool] = {}
        active_channels = [c.upper() for c in channels or []]
        if not active_channels or is_offline(self.db):
            return dispatched

        # 1. Telegram Bot
        if "TELEGRAM" in active_channels:
            tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
            tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID")
            if tg_token and tg_chat_id:
                try:
                    url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                    msg_text = f"[{severity}] {alert_title}\n{alert_description}"
                    body = json.dumps({"chat_id": tg_chat_id, "text": msg_text}).encode("utf-8")
                    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "LocalOSINT/3.0"})
                    with urllib.request.urlopen(req, timeout=5.0, context=tls_context()) as resp:
                        dispatched["telegram"] = resp.status == 200
                except Exception as e:
                    logger.warning(f"Telegram alert failed: {type(e).__name__}")
                    dispatched["telegram"] = False

        # 2. Discord Webhook
        if "DISCORD" in active_channels:
            discord_url = os.environ.get("DISCORD_WEBHOOK_URL")
            if discord_url and discord_url.startswith("https://"):
                try:
                    color = 0xEF4444 if severity == "CRITICAL" else 0xF59E0B
                    embed = {
                        "title": f"[{severity}] {alert_title}",
                        "description": alert_description,
                        "color": color,
                        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    }
                    body = json.dumps({"embeds": [embed], "allowed_mentions": {"parse": []}}).encode("utf-8")
                    req = urllib.request.Request(discord_url, data=body, headers={"Content-Type": "application/json", "User-Agent": "LocalOSINT/3.0"})
                    with urllib.request.urlopen(req, timeout=5.0, context=tls_context()) as resp:
                        dispatched["discord"] = resp.status in (200, 204)
                except Exception as e:
                    logger.warning(f"Discord webhook failed: {type(e).__name__}")
                    dispatched["discord"] = False

        return dispatched


# Singleton
alert_engine = AlertEngine()
