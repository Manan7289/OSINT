/** One state for the map, the globe, the panels and the timeline, with the filters they all share. */

export const CONFIDENCE = ['LOW', 'MEDIUM', 'HIGH'];
const SAVED_KEY = 'localosint.preferences';
const DEFAULTS = {
  theme: 'dark', basemap: 'chart', mode: '2D', hours: 168, panel: 'layers',
  layout: { left: 292, right: 360, leftOpen: true, rightOpen: true, dockOpen: true },
  hidden: {},                                   // categories that are switched off
  layers: { AIRCRAFT: true, MILITARY_AIRCRAFT: true, VESSEL: true, SATELLITE: true, CAMERA: true, GPS_JAMMING: true },
  overlays: { regions: true, events: true, labels: true, heat: false, geofences: true, chokepoints: true, districts: false, grouping: true },
  opacity: { regions: 0.85, events: 1, assets: 1 },
  filters: { text: '', minSeverity: 0, confidence: 'LOW', violence: 'ANY', breaking: false, assets: 'ALL', maxAltitudeFt: 60000, minSpeedKts: 0 },
  view: { lat: 24, lon: 14, zoom: 2.6 }, sound: false, workspace: null,
};
const SESSION = { dataset: 'live', at: null, selection: null, offline: false };

const plain = v => v && typeof v === 'object' && !Array.isArray(v);
function merge(base, saved) {
  if (!plain(base)) return typeof saved === typeof base || base === null ? saved ?? base : base;
  if (!plain(saved)) return base;
  const known = Object.fromEntries(Object.entries(base).map(([k, v]) => [k, k in saved ? merge(v, saved[k]) : v]));
  return Object.keys(base).length ? known : { ...saved };
}
function load() {
  try { return merge(structuredClone(DEFAULTS), JSON.parse(localStorage.getItem(SAVED_KEY))); } catch { return structuredClone(DEFAULTS); }
}

export const state = { ...load(), ...SESSION };

/** Loaded records. Replaced as a whole, then announced with `announce`. */
export const data = {
  categories: {}, events: [], regions: new Map(), admin1: new Map(), coverage: {}, summary: {}, timeline: null,
  chokepoints: [], geofences: [], sources: [], areas: [], loadedAt: null, shownAt: null, serverDown: false,
};

const listeners = new Set();
let changed = null;

/** Tells every listener, once per task, which keys changed. */
export function announce(...keys) {
  if (!changed) {
    changed = new Set();
    queueMicrotask(() => { const keysNow = changed; changed = null; listeners.forEach(fn => fn(keysNow)); });
  }
  keys.forEach(k => changed.add(k));
}
export const onChange = fn => { listeners.add(fn); return () => listeners.delete(fn); };

const store = () => { try { localStorage.setItem(SAVED_KEY, JSON.stringify(Object.fromEntries(Object.keys(DEFAULTS).map(k => [k, state[k]])))); } catch { /* private mode */ } };

/** Changes state. Objects are merged one level deep. */
export function set(patch) {
  for (const [key, value] of Object.entries(patch)) {
    const next = plain(value) && plain(state[key]) ? { ...state[key], ...value } : value;
    if (JSON.stringify(next) === JSON.stringify(state[key])) continue;
    state[key] = next;
    announce(key);
  }
  store();
}
export const resetFilters = () => set({ filters: DEFAULTS.filters, hidden: Object.fromEntries(Object.keys(state.hidden).map(k => [k, false])) });

/** What can be stored as a layout or a search and opened again. */
export const snapshot = () => structuredClone(Object.fromEntries(['basemap', 'mode', 'hours', 'hidden', 'layers', 'overlays', 'opacity', 'filters', 'view'].map(k => [k, state[k]])));
export const restore = saved => set(Object.fromEntries(Object.entries(merge(snapshot(), saved)).map(([k, v]) => [k, v])));

export const isShown = category => !state.hidden[category] && data.categories[category]?.enabled !== false;
export const filtersActive = () => JSON.stringify(state.filters) !== JSON.stringify(DEFAULTS.filters);
const rank = level => CONFIDENCE.indexOf(level);

/** Both views draw exactly the events that pass here. */
export function eventVisible(event) {
  const f = state.filters;
  if (!isShown(event.category) || event.severity < f.minSeverity) return false;
  if (rank(event.confidence.level) < rank(f.confidence)) return false;
  if (f.violence !== 'ANY' && event.violence !== f.violence) return false;
  if (f.breaking && !event.breaking) return false;
  return !f.text || `${event.title} ${event.place || ''} ${event.summary || ''} ${(event.sources || []).join(' ')}`.toLowerCase().includes(f.text.toLowerCase());
}

/** The layer an asset belongs to. Military aircraft have a layer of their own. */
export const assetLayer = p => (p.layer_type === 'AIRCRAFT' && p.is_military ? 'MILITARY_AIRCRAFT' : p.layer_type);

/** Both views draw exactly the assets that pass here. */
export function assetVisible(p) {
  const f = state.filters;
  if (state.layers[assetLayer(p)] === false) return false;
  if (f.assets === 'MILITARY' && !p.is_military) return false;
  if (f.assets === 'SANCTIONED' && !p.is_sanctioned) return false;
  if (f.assets === 'AIR' && p.layer_type !== 'AIRCRAFT') return false;
  if (f.assets === 'SEA' && p.layer_type !== 'VESSEL') return false;
  // The top of the altitude slider means "any height"
  if (p.layer_type === 'AIRCRAFT' && f.maxAltitudeFt < 60000 && p.altitude_m != null && p.altitude_m * 3.28084 > f.maxAltitudeFt) return false;
  return !(f.minSpeedKts && (p.layer_type === 'AIRCRAFT' || p.layer_type === 'VESSEL') && (p.speed_kts ?? 0) < f.minSpeedKts);
}

/** Only these have a place that can be marked. The position of a country-wide report is just where the name stands. */
export const isPlaced = e => e.lat != null && ['EXACT', 'CITY', 'AREA'].includes(e.precision);

/** What is active in an area. `local` are categories with too few reports to speak of activity across it. */
export function areaView(entry) {
  const f = state.filters;
  const shown = (entry?.categories || []).filter(c => isShown(c.category) && c.activity > 0
    && (c.max_severity == null || c.max_severity >= f.minSeverity) && rank(c.confidence) >= rank(f.confidence));
  const filled = shown.filter(c => c.shading === 'REGION').sort((a, b) => b.activity - a.activity);
  return { shown, primary: filled[0] || null, others: filled.slice(1), local: shown.filter(c => c.shading !== 'REGION') };
}

let countryOnly = {};
/** Categories with reports that name an area but no place in it. They stand at its name, so that no place is invented. `whole`: only what is known for the whole country. */
export function areaBadges(entry, whole = false) {
  if (countryOnly.events !== data.events) countryOnly = { events: data.events, keys: new Set(data.events.filter(e => e.precision === 'COUNTRY').map(e => `${e.country} ${e.category}`)) };
  return areaView(entry).shown.filter(c => (c.placed_events == null ? c.shading === 'REGION' : c.events > c.placed_events && (!whole || countryOnly.keys.has(`${entry.id} ${c.category}`))))
    .sort((a, b) => (b.shading === 'REGION') - (a.shading === 'REGION') || b.activity - a.activity);
}

/** No source was read for any category that is switched on, so nothing can be said about any area. */
export const nothingCovered = () => {
  const on = Object.keys(data.coverage).filter(isShown);
  return on.length > 0 && on.every(c => data.coverage[c].status === 'NONE');
};
