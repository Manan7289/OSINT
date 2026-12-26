/**
 * Where events happened, as circles on the ground. A single event is only a point. Where several lie close together,
 * one circle encloses them. No country or state is ever filled, because a report says nothing about the rest of it.
 */
import { isPlaced } from './store.js';
import { circle } from './geo.js';

const EARTH_KM = 40075, RAD = Math.PI / 180;
const NEAR_KM = 100, NEAR_PX = 30;       // events closer than the larger of the two share a circle
const EDGE_KM = 25;                      // a town is known by its centre, so the circle reaches beyond it
const LEAST_PX = 26;                     // wide enough to be seen around the marker in the middle
const ACTIVITY_SCALE = 3;                // as in backend/intel/scoring.py

const distance = (a, b) => 12742 * Math.asin(Math.min(1, Math.sqrt(Math.sin((b.lat - a.lat) * RAD / 2) ** 2 + Math.cos(a.lat * RAD) * Math.cos(b.lat * RAD) * Math.sin((b.lon - a.lon) * RAD / 2) ** 2)));

/** Middle of several points. It is found on the sphere, so the date line is no special case. */
function middle(events) {
  let x = 0, y = 0, z = 0;
  for (const e of events) { const c = Math.cos(e.lat * RAD); x += c * Math.cos(e.lon * RAD); y += c * Math.sin(e.lon * RAD); z += Math.sin(e.lat * RAD); }
  return { lat: Math.atan2(z, Math.hypot(x, y)) / RAD, lon: Math.atan2(y, x) / RAD };
}

/** Categories of one circle, the most active first. The formula is the one the server uses for areas. */
function rate(events) {
  const by = new Map();
  for (const e of events) { const found = by.get(e.category); if (found) found.push(e); else by.set(e.category, [e]); }
  return [...by].map(([category, list]) => {
    const proof = list.map(e => e.confidence).sort((a, b) => b.score - a.score), newest = list.reduce((a, b) => (b.freshness.age_hours < a.freshness.age_hours ? b : a));
    return { category, events: list.length, activity: 1 - Math.exp(-list.reduce((n, e) => n + (e.severity || 0) * e.freshness.decay, 0) / ACTIVITY_SCALE), confidence: proof[proof.length >> 1].level, freshness: newest.freshness.level };
  }).sort((a, b) => b.activity - a.activity || a.category.localeCompare(b.category));
}

let last = {};
/** Circles for one zoom. The map and the globe ask with the same events and zoom, so they get the same circles. */
export function eventCircles(events, zoom) {
  const step = Math.round(zoom * 2) / 2;
  if (last.events === events && last.step === step) return last.circles;
  const pixel = EARTH_KM / (256 * 2 ** step), near = Math.max(NEAR_KM, NEAR_PX * pixel), groups = [];
  for (const e of events.filter(isPlaced).sort((a, b) => (b.severity || 0) - (a.severity || 0) || (a.event_id < b.event_id ? -1 : 1))) {
    let best = null, least = near;
    for (const g of groups) { if (Math.abs(g.lat - e.lat) * 111 > least) continue; const d = distance(g, e); if (d < least) { best = g; least = d; } }
    if (best) best.events.push(e); else groups.push({ lat: e.lat, lon: e.lon, events: [e] });
  }
  const circles = groups.filter(g => g.events.length > 1).map(g => {
    const at = middle(g.events), km = Math.max(LEAST_PX * pixel * Math.cos(at.lat * RAD), EDGE_KM + Math.max(...g.events.map(e => distance(at, e))));
    return { ...at, km, events: g.events, categories: rate(g.events), geometry: whole(circle(at.lat, at.lon, km)) };
  }).sort((a, b) => b.km - a.km);
  last = { events, step, circles };
  return circles;
}

/** A circle across the date line is drawn at both edges of the world. */
function whole({ coordinates: [ring] }) {
  const xs = ring.map(p => p[0]), shift = Math.max(...xs) > 180 ? -360 : Math.min(...xs) < -180 ? 360 : 0;
  return { type: 'MultiPolygon', coordinates: shift ? [[ring], [ring.map(([x, y]) => [x + shift, y])]] : [[ring]] };
}
