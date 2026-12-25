"""backend/collectors/satellite_adapter.py - Orbital Mechanics & SGP4 Satellite Tracking.

Ingests CelesTrak GP/TLE Two-Line Element sets and propagates real-time WGS84
coordinates, ground nadir sub-satellite points, sensor footprint horizon radiuses,
and 90-minute future orbital tracks via SGP4 (sgp4.api.Satrec).
"""

from __future__ import annotations

import datetime
import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.collectors.feed_client import fetch_text, is_offline
from backend.core.database import DatabaseManager, db
from backend.core.security import CircuitBreaker
from backend.core.spatiotemporal import propagate_satellite_tle

logger = logging.getLogger(__name__)

BOOTSTRAP_SATELLITES = Path(__file__).resolve().parent.parent.parent / "data" / "bootstrap" / "satellites_bootstrap.json"
CELESTRAK_GP_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP=stations&FORMAT=tle"
LIVE_ELEMENTS_TTL_SECONDS = 6 * 3600  # CelesTrak asks clients not to poll more often than every 2 hours
SAMPLE_RETRY_SECONDS = 15 * 60


def parse_tle_text(text: str) -> List[Dict[str, Any]]:
    """Parses three-line element sets (name, line 1, line 2)."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    records = []
    for name, line1, line2 in zip(lines, lines[1:], lines[2:]):
        if line1.startswith("1 ") and line2.startswith("2 ") and not name.startswith(("1 ", "2 ")):
            records.append({"norad_id": line1[2:7].strip(), "sat_name": name.strip(), "line1": line1, "line2": line2})
    return records


class SatelliteAdapter:
    """Satellite OSINT adapter propagating real-time orbits via SGP4."""

    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database
        self.circuit_breaker = CircuitBreaker(failure_threshold=3, cooldown_seconds=300.0)
        self._elements: List[Dict[str, Any]] = []
        self._elements_live = False
        self._elements_expire = 0.0

    def fetch_live_satellites(
        self,
        target_dt_utc: Optional[datetime.datetime] = None,
        target_time: Optional[datetime.datetime] = None,
        max_results: int = 50,
    ) -> List[Dict[str, Any]]:
        """Propagates satellites to the given UTC time (default: now).

        Only current positions are stored. Positions for a requested time are returned
        without being written into the track history.
        """
        requested = target_time or target_dt_utc
        dt = requested or datetime.datetime.now(datetime.timezone.utc)
        raw_satellites = self._load_elements()

        # Propagate each satellite via SGP4
        tracks: List[Dict[str, Any]] = []
        for sat in raw_satellites[:max_results]:
            norad_id = sat.get("norad_id")
            line1 = sat.get("line1")
            line2 = sat.get("line2")
            if not norad_id or not line1 or not line2:
                continue

            try:
                prop = propagate_satellite_tle(line1, line2, target_dt_utc=dt)
                track = {
                    "track_id": f"sat_{norad_id}_{int(dt.timestamp())}",
                    "source_network": "CelesTrak elements, SGP4" if self._elements_live else "Bundled sample, SGP4",
                    "entity_id": f"satellite:{norad_id}",
                    "layer_type": "SATELLITE",
                    "lat": prop["lat"],
                    "lon": prop["lon"],
                    "altitude_m": prop["alt_km"] * 1000.0,
                    "velocity_mps": prop["velocity_kms"] * 1000.0,
                    "heading_deg": 0.0,
                    "telemetry_status": "ORBITAL_PROPAGATED" if self._elements_live else "OFFLINE_BOOTSTRAP",
                    "is_sanctioned": 0,
                    "is_military": 1 if "NRO" in sat.get("sat_name", "") or "USA-" in sat.get("sat_name", "") else 0,
                    "squawk": None,
                    "metadata_json": {
                        "norad_id": norad_id,
                        "sat_name": sat.get("sat_name", f"SAT-{norad_id}"),
                        "orbit_regime": sat.get("orbit_regime") or ("LEO" if prop["alt_km"] < 2000 else "MEO/GEO"),
                        "elements_epoch": prop["elements_epoch"],
                        "footprint_radius_km": prop["footprint_radius_km"],
                        "ground_track_90m": prop["ground_track_90m"],
                    },
                    "observed_at": dt.isoformat(),
                }
                tracks.append(track)
            except ValueError as e:
                logger.info(f"Skipped satellite {norad_id}: {e}")

        # Persist tracks into SQLite geo_tracks
        if tracks and requested is None:
            self.db.insert_geo_tracks_batch(tracks)

        return tracks

    def _load_elements(self) -> List[Dict[str, Any]]:
        """Orbital elements from CelesTrak, or the bundled sample if that fails. Cached in memory."""
        if self._elements and time.monotonic() < self._elements_expire:
            return self._elements

        if not is_offline(self.db) and self.circuit_breaker.allow_request("celestrak"):
            try:
                records = parse_tle_text(fetch_text(CELESTRAK_GP_URL, timeout=5.0))
                if not records:
                    raise ValueError("no element sets in the response")
                self._elements, self._elements_live = records, True
                self._elements_expire = time.monotonic() + LIVE_ELEMENTS_TTL_SECONDS
                self.circuit_breaker.record_success("celestrak")
                return self._elements
            except Exception as e:
                logger.warning(f"CelesTrak feed unreachable: {e}")
                self.circuit_breaker.record_failure("celestrak")

        if not self._elements and BOOTSTRAP_SATELLITES.exists():
            try:
                self._elements = json.loads(BOOTSTRAP_SATELLITES.read_text(encoding="utf-8"))
                self._elements_live = False
            except (OSError, ValueError) as e:
                logger.error(f"Error loading satellite bootstrap sample: {e}")
        self._elements_expire = time.monotonic() + SAMPLE_RETRY_SECONDS
        return self._elements


# Singleton
satellite_adapter = SatelliteAdapter()
