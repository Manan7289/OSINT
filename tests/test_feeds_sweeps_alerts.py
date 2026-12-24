"""tests/test_feeds_sweeps_alerts.py - Feed parsing, orbits, sweep deltas, geofences and alerts."""

from __future__ import annotations

import asyncio
import datetime
import json
import math

import pytest

from backend.alerts import alert_engine as alerts_module
from backend.alerts.alert_engine import AlertEngine
from backend.collectors import satellite_adapter as sat_module
from backend.collectors.aviation_adapter import AviationAdapter
from backend.collectors.feed_client import normalize_records, report_time
from backend.collectors.maritime_adapter import MaritimeAdapter
from backend.collectors.sanctions_loader import SanctionsLoader
from backend.collectors.satellite_adapter import SatelliteAdapter, parse_tle_text
from backend.collectors.sweep_delta import SweepDeltaEngine, parse_polygon
from backend.core.config import BASE_DIR
from backend.core.database import DatabaseManager
from backend.core.spatiotemporal import (
    compute_gps_interference_zones,
    current_telemetry_status,
    ecef_to_geodetic,
    propagate_satellite_tle,
)

UTC = datetime.timezone.utc
SAMPLES = {s["norad_id"]: s for s in json.loads((BASE_DIR / "data/bootstrap/satellites_bootstrap.json").read_text("utf-8"))}


@pytest.fixture
def database(tmp_path):
    return DatabaseManager(db_path=tmp_path / "feeds.db")


def minutes_ago(minutes: float) -> str:
    return (datetime.datetime.now(UTC) - datetime.timedelta(minutes=minutes)).isoformat()


# --- Feeds ---------------------------------------------------------------------

def test_aircraft_keep_the_time_they_reported():
    reported = int(datetime.datetime.now(UTC).timestamp()) - 300
    state = ["abc123", "TEST1   ", "Norway", reported, reported, 10.5, 60.2, 9000, False, 200, 90, 0, None, 9100, "1000", False, 0]
    tracks = normalize_records([state, None, ["short"]], AviationAdapter()._normalize_opensky_state)
    assert len(tracks) == 1
    assert datetime.datetime.fromisoformat(tracks[0]["observed_at"]).timestamp() == reported
    assert (tracks[0]["lat"], tracks[0]["lon"]) == (60.2, 10.5)
    assert tracks[0]["source_network"] == "OpenSky Network"


def test_vessel_feature_is_parsed():
    feature = {"mmsi": 230000000, "geometry": {"coordinates": [24.9, 60.1]},
               "properties": {"mmsi": 230000000, "sog": 10.0, "cog": 45.0, "timestampExternal": 1700000000000}}
    track = MaritimeAdapter()._normalize_digitraffic_feature(feature)
    assert (track["lat"], track["lon"]) == (60.1, 24.9)
    assert track["observed_at"].startswith("2023-11-14")


def test_implausible_report_times_fall_back_to_now():
    now = datetime.datetime.now(UTC)
    for value in (None, "x", 0, now.timestamp() + 86400):
        assert abs((report_time(value) - now).total_seconds()) < 5


def test_tle_text_is_parsed_and_marked_as_propagated(database, monkeypatch):
    iss = SAMPLES[25544] if 25544 in SAMPLES else next(iter(SAMPLES.values()))
    text = f"ISS (ZARYA)\r\n{iss['line1']}\r\n{iss['line2']}\r\ngarbage\r\n"
    assert [r["sat_name"] for r in parse_tle_text(text)] == ["ISS (ZARYA)"]

    monkeypatch.setattr(sat_module, "is_offline", lambda _: False)
    monkeypatch.setattr(sat_module, "fetch_text", lambda *a, **k: text)
    adapter = SatelliteAdapter(database)
    assert [t["telemetry_status"] for t in adapter.fetch_live_satellites()] == ["ORBITAL_PROPAGATED"]

    monkeypatch.setattr(sat_module, "fetch_text", lambda *a, **k: "<html>blocked</html>")
    fallback = SatelliteAdapter(database).fetch_live_satellites()
    assert fallback and {t["telemetry_status"] for t in fallback} == {"OFFLINE_BOOTSTRAP"}


def test_decayed_orbit_is_an_error_not_a_position():
    failures = 0
    for sat in SAMPLES.values():
        try:
            position = propagate_satellite_tle(sat["line1"], sat["line2"])
            assert position["alt_km"] > 100
        except ValueError:
            failures += 1
    assert failures == 1  # the bundled Tiangong elements no longer propagate


def test_geodetic_conversion():
    assert ecef_to_geodetic(6378.137, 0, 0) == pytest.approx((0, 0, 0), abs=1e-6)
    assert ecef_to_geodetic(0, 0, 6356.752314)[0::2] == pytest.approx((90, 0), abs=1e-5)
    # 45 degrees north, 7 east, 400 km up, built from the WGS84 definition
    e2, a = 6.69437999014e-3, 6378.137
    n = a / math.sqrt(1 - e2 * 0.5)
    lat, lon = math.radians(45), math.radians(7)
    x, y = ((n + 400) * math.cos(lat) * f(lon) for f in (math.cos, math.sin))
    assert ecef_to_geodetic(x, y, (n * (1 - e2) + 400) * math.sin(lat)) == pytest.approx((45, 7, 400), abs=1e-5)


def test_sanctions_csv(database):
    row = '{},"{}","{}","PROG","","","","","","{}","","{}"'
    text = "\n".join([
        row.format(1, "OCEAN TEST", "vessel", "Panama", "Vessel Registration Identification IMO 9999999; MMSI 999999999"),
        row.format(2, "EP-TST", "aircraft", "-0-", "Aircraft Mode S Transponder Code 73ABCD; Aircraft Tail Number EP-TST"),
    ])
    loader = SanctionsLoader(database)
    records = loader._parse_ofac_csv(text)
    loader._build_memory_cache(records)
    assert loader.match_asset(imo="9999999")["sdn_name"] == "OCEAN TEST"
    assert loader.match_asset(icao24="73abcd")["sanction_id"] == "sdn_2"
    assert loader.match_asset(tail_number="EPTST")["sanction_id"] == "sdn_2"
    assert loader.source == "SAMPLE"


# --- Positions -----------------------------------------------------------------

def test_only_recent_movers_are_live():
    track = {"layer_type": "AIRCRAFT", "telemetry_status": "LIVE", "observed_at": minutes_ago(5)}
    assert current_telemetry_status(track) == "LIVE"
    assert current_telemetry_status({**track, "observed_at": minutes_ago(45)}) == "DELAYED"
    assert current_telemetry_status({**track, "telemetry_status": "OFFLINE_BOOTSTRAP"}) == "OFFLINE_BOOTSTRAP"


def test_interference_zone_reports_measured_nacp():
    tracks = [{"layer_type": "AIRCRAFT", "lat": 50 + i / 100, "lon": 30.0, "metadata": {"nac_p": n}, "entity_id": str(i)}
              for i, n in enumerate([0, 1, 5])]
    zones = compute_gps_interference_zones(tracks)
    assert zones
    for zone in zones:
        assert zone["avg_nacp"] != 2
        ring = zone["polygon"][0]
        north = max(p[1] for p in ring)
        assert (north - zone["center_lat"] if "center_lat" in zone else north - 50) * 111 >= 20


# --- Sweeps --------------------------------------------------------------------

class FakeCollectors:
    """Stands in for the orchestrator: each sweep stores the given tracks."""

    def __init__(self, database):
        self.database, self.tracks, self.live = database, [], True

    def run_all_geospatial_collectors(self, bbox=None):
        self.database.insert_geo_tracks_batch(self.tracks)
        return {"maritime": {"count": len(self.tracks), "live": self.live}}


def vessel(lat, lon, minutes=1, entity="vessel:1", **extra):
    return {"entity_id": entity, "layer_type": "VESSEL", "lat": lat, "lon": lon, "telemetry_status": "LIVE",
            "observed_at": minutes_ago(minutes), "metadata": {"vessel_name": "TEST"}, **extra}


SQUARE = {"type": "Polygon", "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]]}


@pytest.fixture
def sweeps(database):
    fake, engine = FakeCollectors(database), SweepDeltaEngine(database)

    def run(*tracks):
        fake.tracks = list(tracks)
        result = engine.run_sweep(orchestrator_instance=fake)
        return result, [d["delta_type"] for d in result["deltas"]]

    run.fake, run.engine = fake, engine
    return run


def test_geofence_alerts_once_per_entry(database, sweeps):
    database.create_geofence("Zone", json.dumps(SQUARE), monitored_layers=["VESSEL"])
    assert "ENTERED_GEOFENCE" not in sweeps(vessel(20, 20, 5))[1]
    assert sweeps(vessel(5, 5, 4))[1].count("ENTERED_GEOFENCE") == 1
    assert "ENTERED_GEOFENCE" not in sweeps(vessel(6, 6, 3))[1]
    assert "ENTERED_GEOFENCE" not in sweeps(vessel(20, 20, 2))[1]
    assert sweeps(vessel(5, 5, 1))[1].count("ENTERED_GEOFENCE") == 1


def test_new_entity_is_reported_once(sweeps):
    sweeps(vessel(20, 20, 5))
    military = vessel(30, 30, 2, entity="vessel:2", is_military=True)
    assert sweeps(military)[1] == ["NEW_ENTITY"]
    assert sweeps({**military, "observed_at": minutes_ago(1)})[1] == []


@pytest.mark.parametrize("others_received", [True, False])
def test_dark_gap_needs_other_traffic_during_the_silence(sweeps, others_received):
    """If nothing at all was received, the gap is in our reception and not in the vessel's reports."""
    others = [vessel(40, 40, m, entity="vessel:9") for m in (600, 400, 200)] if others_received else []
    sweeps(vessel(20, 20, 14 * 60), *others)
    assert ("AIS_DARK_GAP" in sweeps(vessel(21, 21, 1))[1]) is others_received


def test_sweep_counts_live_sources_and_labels_samples(sweeps):
    sweeps.fake.live = False
    result, _ = sweeps(vessel(1, 1, is_sanctioned=True, telemetry_status="OFFLINE_BOOTSTRAP"))
    assert (result["sources_polled"], result["sources_succeeded"]) == (1, 0)
    assert result["stats"]["uses_sample_data"] is True
    assert result["deltas"][0]["title"].startswith("[Sample data]")


def test_failed_sweep_is_not_used_as_the_latest(database, sweeps):
    first, _ = sweeps(vessel(1, 1, 5))
    sweeps.fake.run_all_geospatial_collectors = lambda bbox=None: 1 / 0
    with pytest.raises(ZeroDivisionError):
        sweeps.engine.run_sweep(orchestrator_instance=sweeps.fake)
    assert database.get_latest_sweep_run()["sweep_id"] == first["sweep_id"]


@pytest.mark.parametrize("value", [
    "not json", {}, {"type": "Point", "coordinates": [1, 2]}, {"type": "Polygon", "coordinates": []},
    {"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [0, 0]]]}, [[0, 0], [500, 0], [0, 5]], [["a", "b"]] * 4,
    [[float("nan"), 0], [1, 1], [2, 2]],
])
def test_unusable_polygons_are_rejected(value):
    with pytest.raises(ValueError):
        parse_polygon(value)


def test_polygon_forms():
    ring = SQUARE["coordinates"][0]
    for form in (SQUARE, json.dumps(SQUARE), {"type": "Feature", "geometry": SQUARE}, ring):
        assert parse_polygon(form) == ring


# --- Alerts --------------------------------------------------------------------

def test_alerts_use_environment_credentials(database, monkeypatch):
    sent = []

    class Response:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(alerts_module, "is_offline", lambda _: False)
    monkeypatch.setattr(alerts_module.urllib.request, "urlopen", lambda req, **k: sent.append(req) or Response())
    engine = AlertEngine(database)

    engine.dispatch_alert_notifications("t", "d", "HIGH", ["DISCORD", "TELEGRAM"])
    assert sent == []  # nothing configured
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "http://insecure.example/hook")
    engine.dispatch_alert_notifications("t", "d", "HIGH", ["DISCORD"])
    assert sent == []  # not https
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://hooks.example/hook")
    engine.dispatch_alert_notifications("t", "d", "HIGH", ["DISCORD"])
    assert [r.full_url for r in sent] == ["https://hooks.example/hook"]

    monkeypatch.setattr(alerts_module, "is_offline", lambda _: True)
    engine.dispatch_alert_notifications("t", "d", "HIGH", ["DISCORD"])
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_geofence_entry_reaches_subscribers(database, sweeps, monkeypatch):
    database.create_geofence("Zone", json.dumps(SQUARE), notify_channels=["SSE", "TELEGRAM"])
    result, _ = await asyncio.to_thread(sweeps, vessel(5, 5))
    engine = AlertEngine(database)
    dispatched = []
    monkeypatch.setattr(engine, "dispatch_alert_notifications", lambda *a: dispatched.append(a))
    stream = engine.subscribe_stream()
    await anext(stream)
    await engine.publish_sweep(result, source="TEST")
    events = [await anext(stream), await anext(stream)]
    await stream.aclose()
    assert "SWEEP_COMPLETED" in events[0] and "GEOFENCE_BREACH" in events[1] and '"Zone"' in events[1]
    assert dispatched[0][3] == ["TELEGRAM"]
