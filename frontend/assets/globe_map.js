/**
 * The scene behind the map and the globe: which assets and events are visible, what is selected, where the camera is.
 * Both views read this one scene, so filters always give the same result in 2D and 3D.
 */
import { address, cancel, get } from './api.js';
import { ago, byId, debounce, html, plural, put, words } from './html.js';
import { announce, areaView, assetLayer, assetVisible, data, eventVisible, isPlaced, onChange, set, state } from './store.js';
import { areaAt, circle, countryAt, loadDistricts, loadPlaces, loadStates, loadWorld, PROJECT, world } from './geo.js';
import { chip, clearSprites, labelOf, severityWord } from './style.js';
import { DISTRICTS_FROM, STATES_FROM } from './paint.js';
import { Map2D } from './map2d.js';
import { Globe3D } from './globe3d.js';

const ASSET_LAYERS = 'AIRCRAFT,VESSEL,SATELLITE,CAMERA';
const POLL_MS = 12000, SATELLITE_MS = 15000, TICK_MS = 1000;
const REPLAY_WINDOW_MINUTES = 30;
export const ASSET_NAMES = { AIRCRAFT: 'Aircraft', MILITARY_AIRCRAFT: 'Military aircraft', VESSEL: 'Ship', SATELLITE: 'Satellite', CAMERA: 'Public camera' };

export const PRESETS = {
  WORLD: ['World', 24, 14, 2.6], EUROPE: ['Europe', 51, 14, 4.2], MIDEAST: ['Middle East', 30, 45, 4.6], AFRICA: ['Africa', 3, 20, 3.6], SOUTHASIA: ['South Asia', 21, 79, 4.6], EASTASIA: ['East Asia', 33, 118, 4.2],
  NORAM: ['North America', 42, -98, 3.6], SOUTHAM: ['South America', -18, -60, 3.6], HORMUZ: ['Strait of Hormuz', 26.56, 56.25, 7.5], TAIWAN: ['Taiwan Strait', 24, 120, 7], REDSEA: ['Red Sea', 16, 40.5, 5.5], BLACKSEA: ['Black Sea', 44, 34, 5.7],
};

class GlobeMapEngine {
  constructor() {
    this.layersData = { features: [] };
    this.items = new Map();
    this.scene = { ready: false, assets: [], events: [], eventItems: [], selected: null, hovered: null, focus: null, circle: null, draft: null, drawing: false };
    this.on = { pick: () => {}, moved: () => this.moved(), hover: (...a) => this.hover(...a), tileError: () => this.tileError() };
  }
  get currentMode() { return state.mode; }
  get map2D() { return this.flat?.map; }
  get globe3D() { return this.globe?.globe; }
  views(fn) { for (const v of [this.flat, this.globe]) if (v) fn(v); }

  async init(onPick) {
    this.on.pick = (hit, at, event) => (this.scene.drawing ? this.onDraw?.(at) : onPick(hit, at, event));
    this.flat = new Map2D('map-2d', this.scene, this.on);
    onChange(keys => this.react(keys));
    await loadWorld();
    this.scene.ready = true;
    this.flat.request('areas', 'marks');
    byId('map-viewport').classList.remove('loading');
    this.moved();
    if (state.mode === '3D') await this.switchMode('3D');
    this.poll(); this.pollSatellites();
    setInterval(() => this.advance(), TICK_MS);
  }

  react(keys) {
    const has = (...names) => names.some(n => keys.has(n));
    if (has('theme')) { clearSprites(); this.globe?.theme(); }
    if (has('theme', 'basemap', 'offline')) this.flat.basemap();
    if (has('hidden', 'layers', 'overlays', 'filters', 'opacity', 'events', 'categories', 'assets', 'chokepoints')) this.renderLayers();
    if (has('categories')) clearSprites();
    if (has('hidden', 'overlays', 'filters', 'opacity', 'regions', 'coverage', 'geofences', 'categories', 'theme') || (has('events') && (state.overlays.regions || state.overlays.heat || this.hadShapes || data.events.some(e => e.geometry))) || (has('layers', 'assets') && this.hadAreas !== data.areas)) { this.hadAreas = data.areas; this.hadShapes = data.events.some(e => e.geometry); this.views(v => v.request('areas', 'marks')); }
    if (has('overlays')) this.moved();
    if (has('at', 'dataset')) { this.clearAssets(); this.fetchLayers(); }
  }

  /** Works out what is visible and asks the views to draw their markers again. Areas are left alone. */
  renderLayers() {
    this.scene.assets = [...this.items.values()].filter(i => assetVisible(i.p));
    this.scene.events = data.events.filter(eventVisible);
    this.scene.eventItems = this.scene.events.filter(isPlaced).map(e => { const [x, y] = PROJECT.mercator(e.lon, e.lat); return { x, y, lat: e.lat, lon: e.lon, e }; });
    this.views(v => v.request('marks'));
    announce('visible');
  }
  toggleLayer(layer, shown) { set({ layers: { [layer]: shown } }); }

  /* ------------------------------------------------------------ assets */

  /** Keeps the item of every asset that is still there, so nothing is rebuilt that did not change. */
  setLayers(collection) {
    this.layersData = collection;
    const seen = new Set(), areas = [];
    for (const { geometry, properties: p } of collection.features) {
      if (geometry.type !== 'Point') { areas.push({ geometry, p }); continue; }
      const [lon, lat] = geometry.coordinates, id = p.entity_id;
      if (lat == null || lon == null) continue;
      seen.add(id); this.upsert(id, lat, lon, p);
    }
    for (const id of this.items.keys()) if (!seen.has(id)) this.items.delete(id);
    if (areas.length || data.areas.length) data.areas = areas;
    announce('assets');
  }
  upsert(id, lat, lon, p) {
    const item = this.items.get(id) || {}, [x, y] = PROJECT.mercator(lon, lat);
    const speed = p.velocity_mps ?? (p.speed_kts ?? 0) * 0.514444;
    this.items.set(id, Object.assign(item, { id, lat, lon, x, y, p, layer: assetLayer(p), speed, moves: p.telemetry_status === 'LIVE' && speed > 1 && p.heading != null && ['AIRCRAFT', 'VESSEL'].includes(p.layer_type), stamp: performance.now() }));
  }
  clearAssets() { this.items.clear(); this.layersData = { features: [] }; if (data.areas.length) data.areas = []; announce('assets'); }

  /** The latest positions, or the positions at the replayed moment. One key for both, so the newer request always wins. */
  async fetchLayers() {
    const common = { layers: ASSET_LAYERS, include_sample: state.dataset === 'sample', limit: 20000 };
    const url = state.at ? address('/api/v1/geospatial/replay', { ...common, timestamp_iso: state.at, window_minutes: REPLAY_WINDOW_MINUTES }) : address('/api/v1/geospatial/layers', common);
    try {
      const collection = await get('assets', url);
      if (collection) { this.assetError = null; this.setLayers(collection); }
    } catch (error) { this.assetError = error.message; announce('assetError'); }
  }
  /** The next request starts only after the last one ended. Nothing is asked while the page is hidden or replaying. */
  async poll() {
    if (!document.hidden && !state.at) await this.fetchLayers();
    setTimeout(() => this.poll(), POLL_MS);
  }
  async pollSatellites() {
    if (!document.hidden && !state.at && state.layers.SATELLITE && [...this.items.values()].some(i => i.layer === 'SATELLITE')) {
      const list = await get('satellites', '/api/v1/geospatial/satellites').catch(() => null);
      if (list && !state.at) {
        for (const s of list) {
          const known = this.items.get(s.entity_id);
          if (known && s.lat != null) this.upsert(s.entity_id, s.lat, s.lon, { ...known.p, altitude_m: s.altitude_m, speed_kts: s.velocity_mps * 1.94384, observed_at: s.observed_at || known.p.observed_at, telemetry_status: s.telemetry_status });
        }
        this.renderLayers();
      }
    }
    setTimeout(() => this.pollSatellites(), SATELLITE_MS);
  }

  /** Between reports, live aircraft and ships move on along their last heading, for 40 seconds at most. */
  advance() {
    if (document.hidden || state.at || this.camera().zoom < 6) return;
    const now = performance.now(); let moved = false;
    for (const item of this.scene.assets) {
      if (!item.moves || now - item.stamp > 40000) continue;
      const metres = item.speed * TICK_MS / 1000, turn = item.p.heading * Math.PI / 180;
      item.lat += metres * Math.cos(turn) / 111320; item.lon += metres * Math.sin(turn) / (111320 * Math.max(0.05, Math.cos(item.lat * Math.PI / 180)));
      [item.x, item.y] = PROJECT.mercator(item.lon, item.lat); moved = true;
    }
    if (moved) (state.mode === '3D' ? this.globe : this.flat).request('marks');
  }

  /* ------------------------------------------------------------ camera */

  camera() { if (state.mode === '3D' && this.globe) return this.globe.position(); const c = this.map2D.getCenter(); return { lat: c.lat, lon: ((c.lng + 540) % 360) - 180, zoom: this.map2D.getZoom() }; }

  bounds() { if (state.mode === '3D' && this.globe) return this.globe.bounds(); const b = this.map2D.getBounds(); return [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()]; }

  moved = debounce(async () => {
    const view = this.camera(), rounded = { lat: +view.lat.toFixed(4), lon: +view.lon.toFixed(4), zoom: +view.zoom.toFixed(2) };
    set({ view: rounded });
    if (!this.scene.ready) return;
    if (view.zoom >= 4.4 && !world.places) loadPlaces().then(() => this.views(v => v.request('marks'))).catch(() => {});
    if (view.zoom < STATES_FROM - 0.2) return;
    const [west, south, east, north] = this.bounds(), near = world.countries.filter(c => c.hasStates && c.bbox[0] < east && c.bbox[2] > west && c.bbox[1] < north && c.bbox[3] > south);
    await Promise.all(near.slice(0, 24).map(c => loadStates(c.id).catch(() => {})));
    if (state.overlays.districts && view.zoom >= DISTRICTS_FROM) await Promise.all(near.filter(c => data.districts?.includes(c.id)).map(c => loadDistricts(c.id).catch(() => {})));
    this.wanted = near.map(c => c.id);
    announce('near'); this.views(v => v.request('areas', 'marks'));
  }, 120);

  async switchMode(mode) {
    const view = this.camera();
    if (mode === '3D') {
      try {
        byId('map-viewport').classList.add('loading');
        this.starting ??= new Globe3D(byId('globe-3d'), this.scene, this.on).start();
        byId('globe-3d').classList.remove('hidden');
        this.globe = await this.starting;
      } catch (error) {
        this.starting = null; byId('globe-3d').classList.add('hidden'); byId('map-viewport').classList.remove('loading');
        set({ mode: '2D' });
        console.warn('Globe:', error);
        this.onError?.(document.createElement('canvas').getContext('webgl2') ? 'The globe could not start. The flat map shows the same data.' : 'The globe needs WebGL, which this browser does not offer. The flat map shows the same data.');
        return;
      }
      byId('map-viewport').classList.remove('loading'); byId('map-2d').classList.add('hidden');
      set({ mode: '3D' }); this.globe.show(view);
    } else {
      this.globe?.hide(); byId('globe-3d').classList.add('hidden'); byId('map-2d').classList.remove('hidden');
      set({ mode: '2D' });
      this.map2D.invalidateSize({ animate: false }); this.map2D.setView([view.lat, view.lon], view.zoom, { animate: false });
      this.flat.view = null; this.flat.request('areas', 'marks');
    }
  }

  flyTo(lat, lon, zoom = 6) {
    if (state.mode === '3D' && this.globe) this.globe.look({ lat, lon, zoom });
    else if (matchMedia('(prefers-reduced-motion: reduce)').matches) this.map2D.setView([lat, lon], zoom, { animate: false });
    else this.map2D.flyTo([lat, lon], zoom, { duration: 0.9 });
  }
  flyToCoords(lat, lon, zoom) { this.flyTo(lat, lon, zoom); }
  flyToPreset(key) { const [, lat, lon, zoom] = PRESETS[key]; this.flyTo(lat, lon, zoom); }
  flyToArea(area) {
    // A country on both sides of the date line has a box around the whole world, so its label is the better centre
    if (area.bbox[2] - area.bbox[0] > 180) this.flyTo(area.label[1], area.label[0], Math.max(2.6, Math.min(7, 9.4 - Math.log10(area.area || 1))));
    else this.flyToBox(area.bbox);
  }
  flyToBox([w, s, e, n]) {
    const size = byId('map-viewport').getBoundingClientRect(), zoom = Math.log2(Math.min(size.width / 256 / ((e - w) / 360), size.height / 256 / ((n - s) / 180))) - 0.5;
    this.flyTo((s + n) / 2, (w + e) / 2, Math.max(2.2, Math.min(11, zoom)));
  }
  zoomBy(step) { if (state.mode === '3D') { const v = this.globe.position(); this.globe.look({ ...v, zoom: v.zoom + step }, 300); } else this.map2D.setZoom(this.map2D.getZoom() + step); }

  /* ------------------------------------------------------------ selection and hover */

  select({ area = null, point = null, ring = null } = {}) {
    Object.assign(this.scene, { selected: area, focus: point, circle: ring && circle(ring.lat, ring.lon, ring.km) });
    this.views(v => v.request('areas', 'marks'));
  }
  setDraft(points) {
    this.scene.draft = points?.length ? { type: 'Polygon', coordinates: [[...points, points[0]]] } : null;
    this.views(v => v.request('areas'));
  }

  areaUnder({ lat, lng }) {
    const country = countryAt(lat, lng);
    if (!country || this.camera().zoom < STATES_FROM) return country;
    const district = state.overlays.districts && this.camera().zoom >= DISTRICTS_FROM && areaAt(world.districts.get(country.id), lat, lng);
    return district || areaAt(world.states.get(country.id), lat, lng) || country;
  }
  entryOf(area) { return area.level === 'country' ? data.regions.get(area.id) : data.admin1.get(area.country)?.get(area.id); }

  hover(hit, at, event) {
    const card = byId('hover-card'), area = !hit && at && !this.scene.drawing ? this.areaUnder(at) : null;
    if (this.scene.hovered !== (area?.id || null)) { this.scene.hovered = area?.id || null; if (state.mode === '2D') this.flat.request('areas'); }
    byId('cursor-position').textContent = at ? `${Math.abs(at.lat).toFixed(2)}°${at.lat < 0 ? 'S' : 'N'} ${Math.abs(((at.lng + 540) % 360) - 180).toFixed(2)}°${((at.lng + 540) % 360) - 180 < 0 ? 'W' : 'E'}` : '';
    const content = this.scene.drawing ? null : hit ? describeHit(hit) : area && describeArea(area, this.entryOf(area));
    if (!content || !event || event.pointerType === 'touch') { card.classList.add('hidden'); return; }
    put(card, content); card.classList.remove('hidden');
    const box = byId('map-viewport').getBoundingClientRect(), x = event.clientX - box.left, y = event.clientY - box.top;
    card.style.transform = `translate(${Math.min(x + 16, box.width - card.offsetWidth - 8)}px, ${y + card.offsetHeight + 24 > box.height ? Math.max(8, y - card.offsetHeight - 12) : y + 18}px)`;
  }

  tileError = debounce(() => { this.onError?.('The background map could not be loaded. The built-in chart is shown instead.'); set({ basemap: 'chart' }); }, 800);
  stop() { cancel('assets'); }
}

const now = () => (state.at ? new Date(state.at) : Date.now());

function describeArea(area, entry) {
  if (area.level === 'admin2') return html`<strong>${area.name}</strong><div class="quiet">District. Click to read its reports.</div>`;
  const { primary, others, local } = areaView(entry), rows = [primary, ...others].filter(Boolean).slice(0, 4);
  return html`<strong>${area.name}</strong>${rows.length ? rows.map(c => html`<div class="hover-row">${chip(c.category)}<span>${labelOf(c.category)}</span><span class="quiet">${words(c.confidence)} confidence, ${c.newest_age_hours == null ? words(c.freshness).toLowerCase() : `${Math.round(c.newest_age_hours)} h old`}</span></div>`)
    : html`<div class="quiet">${local.length ? `${plural(local.reduce((n, c) => n + c.events, 0), 'local report')}. Too few to speak of activity across the area.` : 'No reports match. This is not proof that nothing happened.'}</div>`}`;
}

function describeHit(hit) {
  if (hit.type === 'event') { const e = hit.record; return html`<strong>${e.title}</strong><div class="hover-row">${chip(e.category)}<span>${severityWord(e.severity)}, ${words(e.confidence.level).toLowerCase()} confidence</span></div><div class="quiet">${ago(e.event_time, now())}, ${plural(e.confidence.independent_sources, 'independent source')}</div>`; }
  if (hit.type === 'events') { const counts = {}; hit.records.forEach(e => { counts[e.category] = (counts[e.category] || 0) + 1; }); return html`<strong>${plural(hit.records.length, 'event')} here</strong>${Object.entries(counts).map(([c, n]) => html`<div class="hover-row">${chip(c)}<span>${labelOf(c)}</span><span class="quiet">${n}</span></div>`)}`; }
  if (hit.type === 'assets') { const counts = {}; hit.records.forEach(i => { counts[i.layer] = (counts[i.layer] || 0) + 1; }); return html`<strong>${plural(hit.records.length, 'asset')} here</strong>${Object.entries(counts).map(([k, n]) => html`<div class="hover-row"><span>${ASSET_NAMES[k]}</span><span class="quiet">${n}</span></div>`)}`; }
  if (hit.type === 'chokepoint') return html`<strong>${hit.record.name}</strong><div class="quiet">Sea passage. ${plural(hit.record.events, 'event')} within ${hit.record.radius_km} km.</div>`;
  const p = hit.record;
  return html`<strong>${p.display_label || p.callsign_or_name || p.entity_id}</strong><div class="quiet">${ASSET_NAMES[assetLayer(p)] || words(p.layer_type)}${p.speed_kts != null && `, ${Math.round(p.speed_kts)} kn`}${p.altitude_m != null && `, ${Math.round(p.altitude_m).toLocaleString('en-GB')} m`}</div><div class="quiet">${ago(p.observed_at, now())}${p.is_sanctioned ? ', matches a sanctions record' : ''}</div>`;
}

export const globeMap = new GlobeMapEngine();
window.globeMap = globeMap;
