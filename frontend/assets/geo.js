/** Bundled boundaries (Natural Earth, public domain): decoding, drawing paths, and finding the area under a point. */

/** Widest latitude of the web map projection. */
const MAX_LAT = 85.0511;
const clampLat = lat => Math.max(-MAX_LAT, Math.min(MAX_LAT, lat));

/** Both projections use the same units: the world is 256 wide. */
export const PROJECT = {
  mercator: (lon, lat) => [(lon + 180) / 360 * 256, (1 - Math.asinh(Math.tan(clampLat(lat) * Math.PI / 180)) / Math.PI) * 128],
  plate: (lon, lat) => [(lon + 180) / 360 * 256, (90 - lat) / 180 * 128],
};

class Area {
  constructor(raw, country) {
    Object.assign(this, { id: raw.id, name: raw.name, area: raw.area || 0, bbox: raw.bbox, label: raw.label, country: country || raw.id, level: raw.id.includes('/') ? 'admin2' : country ? 'admin1' : 'country', hasStates: Boolean(raw.admin1) });
    // Rings are stored as differences in thousandths of a degree
    this.polygons = raw.polygons.flatMap((polygon, n) => {
      let crosses = false;
      const rings = polygon.map(flat => {
        const ring = new Float32Array(flat.length); let x = 0, y = 0, turn = 0;
        for (let i = 0; i < flat.length; i += 2) {
          // A jump of more than half the world is the date line. The outline goes on past 180 degrees instead.
          if (i && Math.abs(flat[i]) > 180000) { turn -= Math.sign(flat[i]) * 360; crosses = true; }
          x += flat[i]; y += flat[i + 1]; ring[i] = x / 1000 + turn; ring[i + 1] = y / 1000;
        }
        return ring;
      });
      if (crosses && !n) { const xs = rings[0].filter((_, i) => i % 2 === 0); this.label = [((Math.min(...xs) + Math.max(...xs)) / 2 + 540) % 360 - 180, this.label[1]]; }
      const shift = Math.sign(rings[0][0]) * -360;
      return crosses ? [rings, rings.map(ring => ring.map((v, i) => (i % 2 ? v : v + shift)))] : [rings];
    });
    this.paths = {};
  }

  /** The outline in one projection, built once and then only scaled. */
  path(projection) {
    return this.paths[projection] ??= outline(this.polygons, projection);
  }

  contains(lon, lat) {
    const [w, s, e, n] = this.bbox;
    if (lon < w || lon > e || lat < s || lat > n) return false;
    return this.polygons.some(polygon => polygon.reduce((inside, ring) => inside !== inRing(ring, lon, lat), false));
  }
}

function outline(polygons, projection) {
  const path = new Path2D(), project = PROJECT[projection];
  for (const polygon of polygons) for (const ring of polygon) {
    for (let i = 0; i < ring.length; i += 2) { const [x, y] = project(ring[i], ring[i + 1]); if (i) path.lineTo(x, y); else path.moveTo(x, y); }
    path.closePath();
  }
  return path;
}

function inRing(ring, lon, lat) {
  let inside = false;
  for (let i = 0, j = ring.length - 2; i < ring.length; j = i, i += 2) {
    const yi = ring[i + 1], yj = ring[j + 1];
    if (yi > lat !== yj > lat && lon < (ring[j] - ring[i]) * (lat - yi) / (yj - yi) + ring[i]) inside = !inside;
  }
  return inside;
}

/** A GeoJSON Polygon or MultiPolygon as a drawing path. */
export function geometryPath(geometry, projection) {
  const polygons = geometry.type === 'MultiPolygon' ? geometry.coordinates : [geometry.coordinates];
  return outline(polygons.map(p => p.map(ring => ring.flat())), projection);
}

/** A circle on the ground, as a polygon, so that it is right in every projection. */
export function circle(lat, lon, km) {
  const d = km / 6371, a = lat * Math.PI / 180, ring = [];
  for (let i = 0; i <= 64; i++) {
    const t = i / 32 * Math.PI, y = Math.asin(Math.sin(a) * Math.cos(d) + Math.cos(a) * Math.sin(d) * Math.cos(t));
    ring.push([lon + Math.atan2(Math.sin(t) * Math.sin(d) * Math.cos(a), Math.cos(d) - Math.sin(a) * Math.sin(y)) * 180 / Math.PI, y * 180 / Math.PI]);
  }
  return { type: 'Polygon', coordinates: [ring] };
}

export const world = { countries: [], byId: new Map(), states: new Map(), districts: new Map(), places: null, land: {} };
const loading = new Map();
const once = (key, job) => { if (!loading.has(key)) loading.set(key, job().catch(error => { loading.delete(key); throw error; })); return loading.get(key); };
const file = async url => { const r = await fetch(url); if (!r.ok) throw new Error(`Could not load ${url}`); return r.json(); };

export const loadWorld = () => once('world', async () => {
  world.countries = (await file('/assets/geo/world.json')).regions.map(r => new Area(r));
  world.countries.sort((a, b) => b.area - a.area).forEach(c => world.byId.set(c.id, c));
});

/** All countries as one path, so land and borders take one call each. */
export function landPath(projection) {
  if (!world.land[projection]) {
    world.land[projection] = new Path2D();
    world.countries.forEach(c => world.land[projection].addPath(c.path(projection)));
  }
  return world.land[projection];
}

/** States or provinces of a country, loaded when the map is close enough to show them. */
export const loadStates = country => once(`states ${country}`, async () => {
  if (!world.byId.get(country)?.hasStates) return [];
  const areas = (await file(`/assets/geo/admin1/${country}.json`)).regions.map(r => new Area(r, country));
  areas.forEach(a => world.byId.set(a.id, a));
  world.states.set(country, areas);
  return areas;
});

/** Districts exist only for countries whose boundary file the owner imported. */
export const loadDistricts = country => once(`districts ${country}`, async () => {
  const areas = (await file(`/api/v1/intel/districts/${country}`)).regions.map(r => new Area(r, country));
  areas.forEach(a => world.byId.set(a.id, a)); world.districts.set(country, areas);
  return areas;
});

export const loadPlaces = () => once('places', async () => { world.places = await file('/assets/geo/places.json'); });

export const areaAt = (areas, lat, lon) => { const x = ((lon + 540) % 360) - 180; return areas?.find(a => a.contains(x, lat)) || null; };
export const countryAt = (lat, lon) => {
  const x = ((lon + 540) % 360) - 180;
  // Enclaves such as Lesotho lie inside a larger outline, so the smallest match wins
  return world.countries.filter(c => c.contains(x, lat)).pop() || null;
};
