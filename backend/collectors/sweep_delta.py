"""backend/collectors/sweep_delta.py - Scheduled sweep and delta analysis engine.

Runs every geospatial collector and reports what changed since the previous sweep:
  - NEW_ENTITY: An asset or event with no position report in the preceding 24 hours.
  - SANCTION_MATCH_DETECTED: Active aircraft or vessel matched against OFAC SDN.
  - ESCALATED_RISK: Increased risk, emergency squawks (7500/7600/7700), or M5.5+ earthquakes.
  - ENTERED_GEOFENCE: An asset is inside a watch zone and was not at the previous sweep.
  - AIS_DARK_GAP: Vessel reappeared after >2h AIS gap with >15 km displacement.
Computes the Global Escalation Score E_sweep in [0, 100] from real reports only.
"""

from __future__ import annotations

import datetime
import json
import logging
import threading
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from backend.core.database import DatabaseManager, db
from backend.core.spatiotemporal import MOVING_LAYERS, detect_maritime_dark_gaps, position_age_minutes

logger = logging.getLogger(__name__)


def point_in_polygon(lat: float, lon: float, polygon_coords: List[List[float]]) -> bool:
    """Deterministic Ray-Casting algorithm for point-in-polygon check.
    
    polygon_coords: List of [lon, lat] or [lat, lon] coordinates.
    Standard GeoJSON Polygon is [[lon, lat], ...].
    """
    if not polygon_coords or len(polygon_coords) < 3:
        return False

    # Standard GeoJSON coordinates are [lon, lat] (x, y).
    # If any second coordinate has |coord| > 90.0, the format must be [lat, lon].
    is_lon_lat = True
    for pt in polygon_coords:
        if len(pt) >= 2 and abs(pt[1]) > 90.0:
            is_lon_lat = False
            break

    n = len(polygon_coords)
    inside = False
    p1x = polygon_coords[0][0] if is_lon_lat else polygon_coords[0][1]
    p1y = polygon_coords[0][1] if is_lon_lat else polygon_coords[0][0]

    x, y = lon, lat

    for i in range(1, n + 1):
        p2 = polygon_coords[i % n]
        p2x = p2[0] if is_lon_lat else p2[1]
        p2y = p2[1] if is_lon_lat else p2[0]

        if y > min(p1y, p2y):
            if y <= max(p1y, p2y):
                if x <= max(p1x, p2x):
                    if p1y != p2y:
                        xinters = (y - p1y) * (p2x - p1x) / (p2y - p1y) + p1x
                    if p1x == p2x or x <= xinters:
                        inside = not inside
        p1x, p1y = p2x, p2y

    return inside


def parse_polygon(geojson: Any) -> List[List[float]]:
    """Returns the outer ring of a GeoJSON Feature, Polygon or bare coordinate list.

    Raises ValueError if it is not a usable polygon.
    """
    data = json.loads(geojson) if isinstance(geojson, str) else geojson
    if isinstance(data, dict) and data.get("type") == "Feature":
        data = data.get("geometry")
    if isinstance(data, dict):
        if data.get("type") != "Polygon" or not data.get("coordinates"):
            raise ValueError("Expected a GeoJSON Polygon")
        data = data["coordinates"]
    try:
        ring = data[0] if isinstance(data[0][0], (list, tuple)) else data
        points = [[float(p[0]), float(p[1])] for p in ring]
    except (TypeError, IndexError, KeyError, ValueError):
        raise ValueError("Polygon coordinates must be a list of [longitude, latitude] pairs") from None
    if len({tuple(p) for p in points}) < 3:
        raise ValueError("A polygon needs at least three different points")
    if any(not (abs(a) <= 180 and abs(b) <= 180 and min(abs(a), abs(b)) <= 90) for a, b in points):
        raise ValueError("Polygon coordinates are out of range")
    return points


class SweepDeltaEngine:
    """Autonomous engine computing diffs, escalations, and geofence breaches between sweeps."""

    def __init__(self, database: DatabaseManager = db) -> None:
        self.db = database
        self._sweep_lock = threading.Lock()

    def ensure_initial_sweep(self) -> Dict[str, Any]:
        """Returns the latest sweep, running one first if there has never been any."""
        latest = self.db.get_latest_sweep_run()
        if latest is None:
            with self._sweep_lock:
                latest = self.db.get_latest_sweep_run()
                if latest is None:
                    self._run_sweep("default", None, None)
                    latest = self.db.get_latest_sweep_run()
        return latest or {}

    def run_sweep(
        self,
        investigation_id: str = "default",
        orchestrator_instance: Any = None,
        bbox: Optional[Tuple[float, float, float, float]] = None,
    ) -> Dict[str, Any]:
        """Runs one sweep. Concurrent calls wait for each other, so deltas never compare half a sweep."""
        with self._sweep_lock:
            return self._run_sweep(investigation_id, orchestrator_instance, bbox)

    def _run_sweep(
        self,
        investigation_id: str,
        orchestrator_instance: Any,
        bbox: Optional[Tuple[float, float, float, float]],
    ) -> Dict[str, Any]:
        sweep_id = self.db.create_sweep_run(investigation_id=investigation_id)
        try:
            return self._collect_and_compare(sweep_id, orchestrator_instance, bbox)
        except Exception:
            self.db.fail_sweep_run(sweep_id)
            raise

    def _collect_and_compare(
        self, sweep_id: str, orchestrator_instance: Any, bbox: Optional[Tuple[float, float, float, float]]
    ) -> Dict[str, Any]:
        from backend.collectors.orchestrator import orchestrator

        orch = orchestrator_instance or orchestrator
        prev_run = self.db.get_latest_sweep_run()
        prev_sweep_id = prev_run.get("sweep_id") if prev_run else None
        day_ago = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)).isoformat()
        known_entities = self.db.track_entity_ids(since_iso=day_ago)

        # Execute all live collectors concurrently
        collect_results = orch.run_all_geospatial_collectors(bbox=bbox)
        sources_polled = len(collect_results)
        sources_succeeded = sum(1 for v in collect_results.values() if v["live"])

        # The current picture: one row per asset, without aircraft and vessels that stopped reporting
        tracks = [
            t
            for t in self.db.query_geo_tracks(since_iso=day_ago, limit=20000, latest_only=True)
            if t["layer_type"] not in MOVING_LAYERS or position_age_minutes(t) <= 60
        ]

        # Compute deltas
        deltas, stats = self.compute_sweep_deltas(
            sweep_id=sweep_id,
            curr_tracks=tracks,
            prev_sweep_id=prev_sweep_id,
            known_entities=known_entities,
        )

        stats["sources_polled"] = sources_polled
        stats["sources_succeeded"] = sources_succeeded
        stats["status"] = "COMPLETED"

        # Complete sweep run in SQLite
        self.db.complete_sweep_run(sweep_id=sweep_id, stats=stats, deltas=deltas)

        return {
            "sweep_id": sweep_id,
            "status": "COMPLETED",
            "sources_polled": sources_polled,
            "sources_succeeded": sources_succeeded,
            "escalation_score": stats["escalation_score"],
            "deltas_count": len(deltas),
            "deltas": deltas[:50],  # Return top 50 in API response
            "stats": stats,
            "sources": collect_results,
            "completed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }

    def compute_sweep_deltas(
        self,
        sweep_id: str,
        curr_tracks: List[Dict[str, Any]],
        prev_sweep_id: Optional[str] = None,
        known_entities: Optional[Set[str]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Computes structured delta records comparing curr_tracks against the prior sweep."""
        deltas: List[Dict[str, Any]] = []
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Load active geofence zones
        zones = []
        for gf in self.db.list_geofences(active_only=True):
            try:
                zones.append((gf, parse_polygon(gf["polygon_geojson"])))
            except ValueError as e:
                logger.warning(f"Ignoring geofence {gf['geofence_id']}: {e}")
        inside: Dict[Tuple[str, str], Dict[str, Any]] = {}
        known_entities = known_entities or set()

        sanction_count = 0
        emergency_count = 0
        escalated_count = 0
        new_high_risk_count = 0

        # Track-level evaluation
        seen_entities = set()
        for trk in curr_tracks:
            ent_id = trk.get("entity_id") or trk.get("track_id")
            if ent_id in seen_entities:
                continue
            seen_entities.add(ent_id)

            lat = trk.get("lat")
            lon = trk.get("lon")
            meta = trk.get("metadata") or {}
            layer = trk.get("layer_type", "UNKNOWN")
            is_sample = trk.get("telemetry_status") == "OFFLINE_BOOTSTRAP"
            sample = "[Sample data] " if is_sample else ""
            counts = 0 if is_sample else 1  # sample records are listed, but never raise a score or an alert

            # 1. SANCTION_MATCH_DETECTED
            if trk.get("is_sanctioned"):
                sanction_count += counts
                prog = meta.get("sanction_program") or "OFAC-SDN"
                asset_label = meta.get("vessel_name") or meta.get("callsign") or ent_id
                deltas.append({
                    "delta_id": f"dlt_sanc_{uuid.uuid4().hex[:10]}",
                    "sweep_id": sweep_id,
                    "entity_id": ent_id,
                    "delta_type": "SANCTION_MATCH_DETECTED",
                    "severity": "CRITICAL",
                    "title": f"{sample}OFAC Sanction Match: {asset_label}",
                    "description": f"Active {layer} flagged under sanctions program [{prog}]. Coordinates: ({lat:.4f}, {lon:.4f})",
                    "prev_value_json": {},
                    "curr_value_json": {"program": prog, "lat": lat, "lon": lon},
                    "lat": lat,
                    "lon": lon,
                    "created_at": now,
                })

            # 2. EMERGENCY SQUAWK
            squawk = trk.get("squawk")
            if squawk in ("7500", "7600", "7700"):
                emergency_count += counts
                meaning = {"7500": "Hijack", "7600": "Radio Failure", "7700": "General Emergency"}.get(squawk, "Emergency")
                deltas.append({
                    "delta_id": f"dlt_emg_{uuid.uuid4().hex[:10]}",
                    "sweep_id": sweep_id,
                    "entity_id": ent_id,
                    "delta_type": "ESCALATED_RISK",
                    "severity": "CRITICAL",
                    "title": f"{sample}Aircraft Emergency Squawk {squawk} ({meaning})",
                    "description": f"Aircraft {meta.get('callsign', ent_id)} squawking {squawk} at {trk.get('altitude_m') or 0:.0f}m altitude.",
                    "prev_value_json": {},
                    "curr_value_json": {"squawk": squawk, "meaning": meaning},
                    "lat": lat,
                    "lon": lon,
                    "created_at": now,
                })

            # 3. HIGH-MAGNITUDE EARTHQUAKE
            if layer == "EARTHQUAKE" and (meta.get("magnitude") or 0) >= 5.5:
                escalated_count += counts
                deltas.append({
                    "delta_id": f"dlt_eq_{uuid.uuid4().hex[:10]}",
                    "sweep_id": sweep_id,
                    "entity_id": ent_id,
                    "delta_type": "ESCALATED_RISK",
                    "severity": "HIGH",
                    "title": f"{sample}Significant Seismic Event: {meta.get('title')}",
                    "description": f"Earthquake M{meta.get('magnitude')} at depth {meta.get('depth_km') or 0:.1f} km.",
                    "prev_value_json": {},
                    "curr_value_json": {"mag": meta.get("magnitude")},
                    "lat": lat,
                    "lon": lon,
                    "created_at": now,
                })

            # 4. GEOFENCES (compared with the previous sweep below)
            if lat is not None and lon is not None and not is_sample:
                for gf, ring in zones:
                    if gf["monitored_layers"] and layer not in gf["monitored_layers"]:
                        continue
                    if point_in_polygon(lat, lon, ring):
                        inside[(gf["geofence_id"], ent_id)] = {"zone": gf, "track": trk}

            # 5. NEW_ENTITY
            if prev_sweep_id and ent_id not in known_entities:
                is_high_risk = trk.get("is_sanctioned") or trk.get("is_military") or layer in ("EARTHQUAKE", "WILDFIRE")
                if is_high_risk:
                    new_high_risk_count += counts
                deltas.append({
                    "delta_id": f"dlt_new_{uuid.uuid4().hex[:10]}",
                    "sweep_id": sweep_id,
                    "entity_id": ent_id,
                    "delta_type": "NEW_ENTITY",
                    "severity": "HIGH" if is_high_risk else "INFO",
                    "title": f"{sample}New Asset: {meta.get('vessel_name') or meta.get('callsign') or ent_id}",
                    "description": f"Newly appeared {layer} observed at ({lat:.4f}, {lon:.4f}).",
                    "prev_value_json": {},
                    "curr_value_json": {"layer": layer, "status": trk.get("telemetry_status")},
                    "lat": lat,
                    "lon": lon,
                    "created_at": now,
                })

        # ENTERED_GEOFENCE: inside now, not inside at the previous sweep
        geofence_count = len(inside)
        entered = self.db.swap_geofence_presence(set(inside))
        for key in sorted(entered):
            gf, trk = inside[key]["zone"], inside[key]["track"]
            meta = trk.get("metadata") or {}
            label = meta.get("vessel_name") or meta.get("callsign") or key[1]
            deltas.append({
                "delta_id": f"dlt_gf_{uuid.uuid4().hex[:10]}",
                "sweep_id": sweep_id,
                "entity_id": key[1],
                "delta_type": "ENTERED_GEOFENCE",
                "severity": gf.get("min_severity") or "HIGH",
                "title": f"Geofence Intrusion: {gf['name']}",
                "description": f"{trk['layer_type']} ({label}) entered watched zone '{gf['name']}'.",
                "prev_value_json": {},
                "curr_value_json": {"geofence_id": gf["geofence_id"], "zone_name": gf["name"]},
                "lat": trk["lat"],
                "lon": trk["lon"],
                "created_at": now,
            })

        # 6. AIS DARK GAPS
        for dg in self._current_dark_gaps():
            deltas.append({
                "delta_id": f"dlt_gap_{uuid.uuid4().hex[:10]}",
                "sweep_id": sweep_id,
                "entity_id": f"vessel:{dg['mmsi']}",
                "delta_type": "AIS_DARK_GAP",
                "severity": "HIGH",
                "title": f"AIS Dark-Ship Gap: {dg['vessel_name']}",
                "description": f"Vessel MMSI {dg['mmsi']} went dark for {dg['gap_hours']:.1f}h and reappeared {dg['displacement_km']:.1f} km away.",
                "prev_value_json": {"lat": dg["last_reported_lat"], "lon": dg["last_reported_lon"]},
                "curr_value_json": {"gap_hours": dg["gap_hours"], "displacement_km": dg["displacement_km"]},
                "lat": dg["reappeared_lat"],
                "lon": dg["reappeared_lon"],
                "created_at": now,
            })

        # Calculate the escalation score E_sweep in [0, 100]
        # Formula: min(100, 15*N_sanction + 10*N_in_geofence + 8*N_emergency + 3*N_escalated + 0.5*N_new_high_risk)
        raw_score = (
            (15.0 * sanction_count)
            + (10.0 * geofence_count)
            + (8.0 * emergency_count)
            + (3.0 * escalated_count)
            + (0.5 * new_high_risk_count)
        )
        escalation_score = min(100.0, round(raw_score, 1))

        stats = {
            "new_entities_count": len([d for d in deltas if d["delta_type"] == "NEW_ENTITY"]),
            "escalated_count": escalated_count,
            "sanction_matches_count": sanction_count,
            "geofence_alerts_count": len(entered),
            "assets_in_geofences": geofence_count,
            "live_assets": sum(t.get("telemetry_status") != "OFFLINE_BOOTSTRAP" for t in curr_tracks),
            "uses_sample_data": any(t.get("telemetry_status") == "OFFLINE_BOOTSTRAP" for t in curr_tracks),
            "escalation_score": escalation_score,
            "summary_briefing_md": f"Sweep completed with {len(deltas)} deltas. Escalation score: {escalation_score}/100.",
        }

        return deltas, stats

    def _current_dark_gaps(self) -> List[Dict[str, Any]]:
        """Vessels that reappeared since the last sweep after a long silence.

        A silence counts only if other vessels were being received during it. Otherwise the
        gap is ours (the application was stopped or the feed was down), not the vessel's.
        """
        recent = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=15)).isoformat()
        gaps = detect_maritime_dark_gaps(self.db.recent_vessel_pairs(since_iso=recent))
        return [g for g in gaps if self.db.live_vessel_reports_between(g["last_reported_at"], g["reappeared_at"])]


# Singleton
sweep_delta_engine = SweepDeltaEngine()
