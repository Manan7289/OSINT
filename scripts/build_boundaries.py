"""Builds the bundled country and first-level boundaries from Natural Earth 5.1.2 (public domain).

    npm pack @motionscript/geography@1.12.0 @cublya/world-atlas@3.0.0 @paramira/geo-packs@0.1.0   # then unpack them
    python scripts/build_boundaries.py <motionscript-geography> <cublya-world-atlas> <paramira-geo-packs>

All three packages republish Natural Earth. The first has countries and states cut from shared arcs, so an
arc is simplified once and neighbouring regions still meet exactly. The second supplies ISO alpha-3 codes,
the third the populated places used for city labels and search.

Output, read by the browser and by backend/intel/geography.py:
  frontend/assets/geo/world.json          every country, about 5 km tolerance
  frontend/assets/geo/admin1/<CC>.json    states or provinces of one country, about 1.5 km tolerance
  frontend/assets/geo/places.json         [name, country, longitude, latitude, population]
A ring is a flat list [x0, y0, dx, dy, ...] in thousandths of a degree.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "frontend" / "assets" / "geo"
UNIT = 1000
MISSING_ISO3 = {
    "BQ": "BES", "BV": "BVT", "CX": "CXR", "FR": "FRA", "GF": "GUF", "GP": "GLP", "MQ": "MTQ", "NO": "NOR",
    "RE": "REU", "SJ": "SJM", "TW": "TWN", "XK": "XKX", "YT": "MYT",
}
EARTH_RADIUS_KM = 6371.0  # the source gives areas in steradians


def simplify(points: list, tolerance: float) -> list:
    """Douglas-Peucker that never moves the end points."""
    if len(points) < 3:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = points[a], points[b]
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        worst, index = 0.0, 0
        for i in range(a + 1, b):
            x, y = points[i]
            d = abs(dy * (x - x1) - dx * (y - y1)) / length if length else math.hypot(x - x1, y - y1)
            if d > worst:
                worst, index = d, i
        if worst > tolerance:
            keep[index] = True
            stack += [(a, index), (index, b)]
    return [p for p, k in zip(points, keep) if k]


def ring_area(ring: list) -> float:
    return sum(ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1] for i in range(len(ring) - 1)) / 2


def inside(x: float, y: float, rings: list) -> bool:
    hit = False
    for ring in rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                hit = not hit
    return hit


def label_point(rings: list) -> list:
    """The middle of the widest inside stretch over a few latitudes: always inside the polygon."""
    ys = [p[1] for p in rings[0]]
    low, high = min(ys), max(ys)
    best, answer = -1.0, rings[0][0]
    for step in range(1, 12):
        y = low + (high - low) * step / 12
        xs = sorted((x2 - x1) * (y - y1) / (y2 - y1) + x1
                    for ring in rings for (x1, y1), (x2, y2) in zip(ring, ring[1:]) if (y1 > y) != (y2 > y))
        for left, right in zip(xs[::2], xs[1::2]):
            width = (right - left) * (1 - abs(step - 6) / 14)
            if width > best:
                best, answer = width, [(left + right) / 2, y]
    return [round(v, 2) for v in answer]


def encode(ring: list) -> list:
    flat, px, py = [], 0, 0
    for x, y in ring:
        qx, qy = round(x * UNIT), round(y * UNIT)
        if flat and qx == px and qy == py:
            continue
        flat += [qx - px, qy - py]
        px, py = qx, qy
    return flat


def convert(path: Path, tolerance: float, min_area: float) -> list:
    data = json.loads(path.read_text("utf-8"))
    (sx, sy), (tx, ty) = data["transform"]["scale"], data["transform"]["translate"]
    arcs = []
    for flat in data["arcs"]:
        x = y = 0
        points = []
        for i in range(0, len(flat), 3):  # x, y, and a simplification weight that is not needed here
            x, y = x + flat[i], y + flat[i + 1]
            points.append((x * sx + tx, y * sy + ty))
        arcs.append(simplify(points, tolerance))
    regions = []
    for feature in data["features"]:
        polygons = []
        for polygon in feature["polygons"]:
            rings = []
            for indices in polygon:
                ring: list = []
                for index in indices:
                    arc = arcs[index] if index >= 0 else arcs[~index][::-1]
                    ring += arc[1:] if ring else arc
                if len(ring) >= 4:
                    rings.append(ring)
            if rings:
                polygons.append(rings)
        if not polygons:
            continue
        polygons.sort(key=lambda p: -abs(ring_area(p[0])))
        kept = [p for i, p in enumerate(polygons) if i == 0 or abs(ring_area(p[0])) >= min_area]
        xs = [q[0] for p in kept for q in p[0]]
        ys = [q[1] for p in kept for q in p[0]]
        regions.append({
            "id": feature["code"], "name": feature["name"], "area": round(feature["area"] * EARTH_RADIUS_KM ** 2),
            "bbox": [round(v, 2) for v in (min(xs), min(ys), max(xs), max(ys))],
            "label": label_point(kept[0]), "polygons": [[encode(r) for r in p] for p in kept],
        })
    return regions


def write(path: Path, regions: list) -> int:
    payload = {"source": "Natural Earth 5.1.2 (public domain), de facto boundaries", "unit": UNIT, "regions": regions}
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "utf-8")
    return path.stat().st_size


def main() -> None:
    source, atlas = Path(sys.argv[1]) / "data" / "v1", Path(sys.argv[2])
    iso3 = {}
    for geometry in json.loads((atlas / "countries-10m.json").read_text("utf-8"))["objects"]["countries"]["geometries"]:
        iso3[geometry["properties"].get("isoA2")] = geometry["properties"].get("isoA3")
    iso3 = {k: v for k, v in iso3.items() if k and v}
    iso3 = {**MISSING_ISO3, **iso3}
    (OUT / "admin1").mkdir(parents=True, exist_ok=True)
    countries = []
    for path in sorted((source / "countries").glob("*.json")):
        countries += convert(path, 0.045, 0.02)
    for country in countries:
        country["iso3"] = iso3.get(country["id"]) or ""
    by_id = {c["id"]: c for c in countries}
    total, states = 0, 0
    for path in sorted((source / "states").glob("*.json")):
        regions = [r for r in convert(path, 0.014, 0.002) if "-" in r["id"]]
        country = by_id.get(path.stem)
        if country and len(regions) > 1:
            total += write(OUT / "admin1" / path.name, regions)
            states += len(regions)
            country["admin1"] = len(regions)
    size = write(OUT / "world.json", countries)
    alpha2 = {c["iso3"]: c["id"] for c in countries if c["iso3"]}
    places = [[p[0], alpha2.get(p[1].split("/")[1], ""), round(p[2], 2), round(p[3], 2), p[4]]
              for p in json.loads((Path(sys.argv[3]) / "data" / "places.json").read_text("utf-8")) if p[4] >= 50_000]
    places.sort(key=lambda p: -p[4])
    (OUT / "places.json").write_text(json.dumps(places, ensure_ascii=False, separators=(",", ":")), "utf-8")
    print(f"{len(places)} places")
    print(f"{len(countries)} countries in {size / 1024:.0f} KB, {states} first-level regions in {total / 1024:.0f} KB")


if __name__ == "__main__":
    main()
