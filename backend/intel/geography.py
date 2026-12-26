"""backend/intel/geography.py - Bundled boundaries, point lookup and place names in text.

Region ids are ISO 3166 codes: "IN" for a country, "IN-MH" for a state or province. Districts are
used when the owner imported a boundary file with scripts/import_districts.py ("IN-MH/Pune").
Boundaries follow Natural Earth's de facto view and express no position on disputed territory.
"""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.core.config import DATA_DIR, FRONTEND_DIR

GEO_DIR = FRONTEND_DIR / "assets" / "geo"
DISTRICT_DIR = DATA_DIR / "boundaries"

# Names in headlines that differ from the names in the boundary file
ALIASES = {
    "US": ["United States", "U.S.", "USA"], "GB": ["Britain", "UK", "U.K.", "Great Britain"],
    "RU": ["Russian Federation"], "KR": ["South Korea", "Republic of Korea"], "KP": ["North Korea", "DPRK"],
    "IR": ["Islamic Republic of Iran"], "SY": ["Syrian Arab Republic"], "CD": ["DR Congo", "DRC", "Democratic Republic of the Congo", "Democratic Republic of Congo"],
    "CG": ["Republic of the Congo", "Congo-Brazzaville"], "CZ": ["Czechia", "Czech Republic"], "AE": ["UAE", "United Arab Emirates"],
    "SA": ["Saudi Arabia"], "TR": ["Turkey", "Türkiye", "Turkiye"], "MM": ["Myanmar", "Burma"], "CI": ["Ivory Coast", "Cote d'Ivoire"],
    "PS": ["Palestine", "Gaza", "Gaza Strip", "West Bank", "Palestinian Territory", "occupied Palestinian territory"],
    "CF": ["Central African Republic"], "SS": ["South Sudan"], "DO": ["Dominican Republic"], "BA": ["Bosnia", "Bosnia and Herzegovina"],
    "VE": ["Venezuela"], "TZ": ["Tanzania"], "LA": ["Laos"], "VN": ["Vietnam", "Viet Nam"], "BO": ["Bolivia"], "MD": ["Moldova"],
    "SB": ["Solomon Islands"], "EH": ["Western Sahara"], "GQ": ["Equatorial Guinea"], "MK": ["North Macedonia"], "SZ": ["Eswatini"],
    "TL": ["Timor-Leste", "East Timor"], "PG": ["Papua New Guinea"], "XK": ["Kosovo"], "HK": ["Hong Kong"], "TW": ["Taiwan"],
}
# Country names that are also something else in a headline
AMBIGUOUS = {"JE", "GE", "TD", "JO", "GN", "TG", "CU", "NU", "NF", "HM", "UM", "IO", "TF", "GS"}


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)).lower()


def decode_ring(flat: List[int], unit: int) -> List[Tuple[float, float]]:
    x = y = 0
    ring = []
    for i in range(0, len(flat), 2):
        x, y = x + flat[i], y + flat[i + 1]
        ring.append((x / unit, y / unit))
    return ring


class Region:
    """A named area with its polygons."""

    __slots__ = ("id", "name", "level", "country", "iso3", "area", "bbox", "label", "polygons", "has_admin1")

    def __init__(self, raw: Dict[str, Any], level: str, unit: int) -> None:
        self.id, self.name, self.level = raw["id"], raw["name"], level
        self.country = raw["id"].split("-")[0]
        self.iso3, self.area = raw.get("iso3", ""), raw.get("area") or 0
        self.bbox, self.label = tuple(raw["bbox"]), tuple(raw["label"])
        self.polygons = [[decode_ring(r, unit) for r in polygon] for polygon in raw["polygons"]]
        self.has_admin1 = bool(raw.get("admin1"))

    def contains(self, lat: float, lon: float) -> bool:
        west, south, east, north = self.bbox
        if not (west <= lon <= east and south <= lat <= north):
            return False
        return any(_in_rings(lon, lat, polygon) for polygon in self.polygons)

    def info(self) -> Dict[str, Any]:
        return {"id": self.id, "name": self.name, "level": self.level, "country": self.country,
                "bbox": list(self.bbox), "label": list(self.label), "area_km2": self.area}


def _in_rings(x: float, y: float, rings: List[List[Tuple[float, float]]]) -> bool:
    hit = False
    for ring in rings:
        px, py = ring[-1]
        for qx, qy in ring:
            if (py > y) != (qy > y) and x < (qx - px) * (y - py) / (qy - py) + px:
                hit = not hit
            px, py = qx, qy
    return hit


class Geography:
    """Loads countries on first use and each country's states when they are needed."""

    def __init__(self, directory: Path = GEO_DIR, district_dir: Path = DISTRICT_DIR) -> None:
        self.directory, self.district_dir = directory, district_dir
        self._lock = threading.Lock()
        self._countries: Dict[str, Region] = {}
        self._admin1: Dict[str, Dict[str, Region]] = {}
        self._districts: Dict[str, Dict[str, Region]] = {}
        self._names: Optional[re.Pattern[str]] = None
        self._name_ids: Dict[str, str] = {}
        self._places: Optional[Tuple[List[Any], List[Any]]] = None

    def _load(self, path: Path, level: str) -> Dict[str, Region]:
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return {r["id"]: Region(r, level, data["unit"]) for r in data["regions"]}

    @property
    def countries(self) -> Dict[str, Region]:
        if not self._countries:
            with self._lock:
                self._countries = self._countries or self._load(self.directory / "world.json", "country")
        return self._countries

    def admin1(self, country: str) -> Dict[str, Region]:
        if country not in self._admin1:
            if country not in self.countries:
                return {}
            regions = self._load(self.directory / "admin1" / f"{country}.json", "admin1")
            with self._lock:
                self._admin1[country] = regions
        return self._admin1[country]

    def districts(self, country: str) -> Dict[str, Region]:
        """Optional second-level areas. Empty unless the owner imported a file for the country."""
        if country not in self._districts:
            if country not in self.countries:
                return {}
            regions = self._load(self.district_dir / f"{country}.json", "admin2")
            with self._lock:
                self._districts[country] = regions
        return self._districts[country]

    def district_countries(self) -> List[str]:
        """Countries whose district boundaries the owner imported."""
        return sorted(p.stem for p in self.district_dir.glob("[A-Z][A-Z].json"))

    def region(self, region_id: str) -> Optional[Region]:
        if region_id in self.countries:
            return self.countries[region_id]
        country = region_id.split("-")[0]
        return self.admin1(country).get(region_id) or self.districts(country).get(region_id)

    def by_iso3(self, code: str) -> Optional[str]:
        return next((c.id for c in self.countries.values() if c.iso3 and c.iso3 == code.upper()), None)

    def locate(self, lat: float, lon: float) -> Tuple[Optional[str], Optional[str]]:
        """(country, state) that contain a point. (None, None) at sea: nothing is guessed."""
        return self._locate(round(lat, 3), round(lon, 3))

    @lru_cache(maxsize=20000)
    def _locate(self, lat: float, lon: float) -> Tuple[Optional[str], Optional[str]]:
        near = [c for c in self.countries.values()
                if c.bbox[0] - 0.1 <= lon <= c.bbox[2] + 0.1 and c.bbox[1] - 0.1 <= lat <= c.bbox[3] + 0.1]
        # State outlines are finer than country outlines, so they decide first
        for country in near:
            if country.has_admin1:
                for region in self.admin1(country.id).values():
                    if region.contains(lat, lon):
                        return country.id, region.id
        for country in near:
            if country.contains(lat, lon):
                return country.id, None
        return None, None

    def district_file(self, country: str) -> Optional[bytes]:
        path = self.district_dir / f"{country}.json"
        return path.read_bytes() if country in self.countries and path.is_file() else None

    def search(self, query: str, limit: int = 12) -> List[Dict[str, Any]]:
        """Countries, states and cities whose name contains the query. Better matches first."""
        needle, found = _fold(query.strip()), []
        if self._places is None:
            try:
                places = json.loads((self.directory / "places.json").read_text("utf-8"))
            except (OSError, ValueError):
                places = []
            entries = [(_fold(name), 0, c.id, c.name, "Country", c) for c in self.countries.values() for name in [c.name, *ALIASES.get(c.id, [])]]
            for c in self.countries.values():
                if c.has_admin1:
                    entries += [(_fold(r.name), 1, r.id, r.name, f"State or province, {c.name}", r) for r in self.admin1(c.id).values()]
            self._places = (entries, places)
        entries, places = self._places
        for name, rank, region_id, label, kind, region in entries:
            if needle in name:
                found.append((not name.startswith(needle), rank, -(region.area or 0), {"type": "region", "id": region_id, "name": label, "detail": kind, "lat": region.label[1], "lon": region.label[0], "bbox": list(region.bbox)}))
        for place in places:
            name = _fold(place[0])
            if needle in name:
                country = self.countries.get(place[1])
                found.append((not name.startswith(needle), 2, -place[4], {"type": "place", "id": f"{place[0]}|{place[1]}", "name": place[0], "detail": country.name if country else place[1], "lat": place[3], "lon": place[2]}))
        found.sort(key=lambda f: f[:3])
        unique: Dict[str, Dict[str, Any]] = {}
        for *_, item in found:
            unique.setdefault(item["id"], item)
        return list(unique.values())[:limit]

    def country_in_text(self, text: str) -> List[str]:
        """Countries that a text names explicitly, in order of appearance."""
        if self._names is None:
            names = {}
            for country in self.countries.values():
                if country.id not in AMBIGUOUS:
                    names[_fold(country.name)] = country.id
                for alias in ALIASES.get(country.id, []):
                    names[_fold(alias)] = country.id
            self._name_ids = names
            ordered = sorted((n for n in names if len(n) > 3 or n in ("usa", "u.s.", "uk", "u.k.", "uae", "drc")), key=len, reverse=True)
            self._names = re.compile(r"(?<![\w.])(" + "|".join(re.escape(n) for n in ordered) + r")(?!\w)")
        found = [self._name_ids[m] for m in self._names.findall(_fold(text))]
        return list(dict.fromkeys(found))

    def country_by_name(self, name: str) -> Optional[str]:
        """The country a source gave by name, or None if it is not exactly one known country."""
        self.country_in_text("")
        direct = self._name_ids.get(_fold(name.strip()))
        if direct:
            return direct
        found = self.country_in_text(name)
        return found[0] if len(found) == 1 else None


geography = Geography()
