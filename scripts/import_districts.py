"""Adds district boundaries of one country from a GeoJSON file.

    python scripts/import_districts.py IN districts.geojson --name shapeName --source "geoBoundaries, CC BY 4.0"

District files are large and have different licences, so none is bundled. geoBoundaries (https://www.geoboundaries.org)
offers them per country as "ADM2". The result is stored in <data dir>/boundaries/<CC>.json. Restart the server afterwards.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.intel.geography import DISTRICT_DIR, geography  # noqa: E402
from scripts.build_boundaries import UNIT, encode, label_point, ring_area, simplify  # noqa: E402

TOLERANCE = 0.004  # degrees, about 400 m


def convert(country: str, data: dict, name_field: str) -> list:
    regions, used = [], set()
    for feature in data["features"]:
        geometry, name = feature.get("geometry") or {}, str((feature.get("properties") or {}).get(name_field) or "").strip()
        polygons = {"Polygon": [geometry.get("coordinates")], "MultiPolygon": geometry.get("coordinates")}.get(geometry.get("type"))
        if not polygons or not name:
            continue
        polygons = [[r for r in ([tuple(p[:2]) for p in ring] for ring in polygon) if len(r) >= 4] for polygon in polygons]
        polygons = sorted((p for p in polygons if p), key=lambda p: -abs(ring_area(p[0])))
        if not polygons:
            continue
        # A closed ring starts and ends at one point, so it is simplified in two halves
        slim = [[simplify(r[:len(r) // 2 + 1], TOLERANCE) + simplify(r[len(r) // 2:], TOLERANCE)[1:] for r in p] for p in polygons]
        label = label_point(slim[0])
        _, state = geography.locate(label[1], label[0])
        region_id = base = f"{state or country}/{name.replace('/', ' ')}"
        count = 2
        while region_id in used:
            region_id, count = f"{base} {count}", count + 1
        used.add(region_id)
        xs, ys = [q[0] for p in slim for q in p[0]], [q[1] for p in slim for q in p[0]]
        regions.append({"id": region_id, "name": name, "area": 0, "bbox": [round(v, 2) for v in (min(xs), min(ys), max(xs), max(ys))],
                        "label": label, "polygons": [[encode(r) for r in p] for p in slim]})
    return regions


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("country", help="two-letter country code, for example IN")
    parser.add_argument("file", type=Path, help="GeoJSON FeatureCollection in degrees")
    parser.add_argument("--name", default="shapeName", help="property that holds the name of the district")
    parser.add_argument("--source", default="", help="origin and licence, stored with the file")
    options = parser.parse_args()
    country = options.country.upper()
    if country not in geography.countries:
        sys.exit(f"{country} is not a known country code")
    regions = convert(country, json.loads(options.file.read_text("utf-8")), options.name)
    if not regions:
        sys.exit(f"No named polygons found. Is '{options.name}' the property with the name?")
    DISTRICT_DIR.mkdir(parents=True, exist_ok=True)
    target = DISTRICT_DIR / f"{country}.json"
    target.write_text(json.dumps({"source": options.source, "unit": UNIT, "regions": regions}, ensure_ascii=False, separators=(",", ":")), "utf-8")
    print(f"{len(regions)} districts written to {target}")


if __name__ == "__main__":
    main()
