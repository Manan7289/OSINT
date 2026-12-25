"""Fills a throwaway database with synthetic, clearly labelled features for the benchmarks.

    python scripts/benchmark/seed_db.py <data-dir> <feature-count>

The rows use the LIVE status only so that both the old and the new interface take their normal
rendering path. The data directory must not be the real one: the script refuses ./data.
"""
import datetime
import os
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
target, count = Path(sys.argv[1]).resolve(), int(sys.argv[2])
if target == ROOT / "data":
    sys.exit("Refusing to write benchmark data into ./data")
os.environ.update(LOCALOSINT_SKIP_DOTENV="1", LOCALOSINT_DATA_DIR=str(target), OFFLINE_MODE="true",
                  LOCALOSINT_DB_PATH=str(target / "localosint.db"))

from backend.core.database import db  # noqa: E402

rng = random.Random(42)
now = datetime.datetime.now(datetime.timezone.utc)
LAYERS = [("AIRCRAFT", 0.45), ("VESSEL", 0.40), ("EARTHQUAKE", 0.06), ("CAMERA", 0.05), ("SATELLITE", 0.04)]
rows = []
for i in range(count):
    layer = rng.choices([l for l, _ in LAYERS], [w for _, w in LAYERS])[0]
    moving = layer in ("AIRCRAFT", "VESSEL")
    rows.append({
        "track_id": f"bench_{i}", "entity_id": f"{layer.lower()}:bench{i}", "layer_type": layer,
        "lat": rng.uniform(-60, 72), "lon": rng.uniform(-179, 179),
        "altitude_m": rng.uniform(500, 12000) if layer == "AIRCRAFT" else 0,
        "velocity_mps": rng.uniform(50, 260) if layer == "AIRCRAFT" else rng.uniform(1, 12) if moving else 0,
        "heading_deg": rng.uniform(0, 360) if moving else 0, "telemetry_status": "LIVE",
        "is_military": int(layer == "AIRCRAFT" and rng.random() < 0.05),
        "metadata_json": {"title": f"BENCH {i}", "source_network": "Synthetic benchmark", "nac_p": 10,
                          **({"magnitude": round(rng.uniform(2.5, 6.5), 1)} if layer == "EARTHQUAKE" else {})},
        "observed_at": (now - datetime.timedelta(seconds=rng.uniform(0, 600))).isoformat(),
    })
start = datetime.datetime.now()
db.insert_geo_tracks_batch(rows)
sweep = db.create_sweep_run()
db.complete_sweep_run(sweep, {"status": "COMPLETED", "escalation_score": 0}, [])
print(f"{count} rows in {(datetime.datetime.now() - start).total_seconds() * 1000:.0f} ms")
