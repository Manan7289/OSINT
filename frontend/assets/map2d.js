/**
 * The flat map. Leaflet moves and zooms; two canvases draw everything. They are larger than the window and move
 * with the map, so panning costs nothing until the edge of the drawn part comes near.
 */
import { state } from './store.js';
import { paintAreas, paintHeat, paintLabels } from './paint.js';
import { markAt, paintMarks } from './marks.js';
import { PROJECT } from './geo.js';

const L = window.L;
const PAD = 0.3;
const TILES = {
  street: ['https://{s}.basemaps.cartocdn.com/{style}/{z}/{x}/{y}{r}.png', { subdomains: 'abcd', maxZoom: 19, attribution: 'Map © OpenStreetMap contributors, © CARTO' }],
  imagery: ['https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', { maxZoom: 18, attribution: 'Imagery © Esri, Maxar, Earthstar Geographics' }],
};

export class Map2D {
  constructor(element, scene, on) {
    this.scene = scene; this.on = on; this.hits = []; this.dirty = { areas: true, marks: true }; this.ratio = Math.min(2, window.devicePixelRatio || 1);
    const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
    element = document.getElementById(element);
    this.map = L.map(element, {
      center: [state.view.lat, state.view.lon], zoom: state.view.zoom, minZoom: 1.5, maxZoom: 18, zoomSnap: 0.25, zoomDelta: 0.75, wheelPxPerZoomLevel: 90, zoomControl: false,
      worldCopyJump: true, zoomAnimation: !still, fadeAnimation: !still, inertia: !still, maxBounds: [[-89, -Infinity], [89, Infinity]], maxBoundsViscosity: 0.9,
    });
    this.map.attributionControl.setPrefix(false).addAttribution('Boundaries: Natural Earth');
    this.holder = L.DomUtil.create('div', 'chart-layer leaflet-zoom-animated', this.map.getPane('overlayPane'));
    this.areas = L.DomUtil.create('canvas', '', this.holder).getContext('2d');
    this.marks = L.DomUtil.create('canvas', '', this.holder).getContext('2d');
    this.map.on('zoomanim', e => this.stretch(e.center, e.zoom)).on('zoom', () => this.stretch(this.map.getCenter(), this.map.getZoom()));
    this.map.on('zoomend viewreset resize', () => { this.view = null; this.draw(); });
    this.map.on('move', () => this.covered() || this.draw());
    this.map.on('moveend', () => { clearTimeout(this.rest); this.rest = setTimeout(() => { this.view = null; this.request(); }, 180); on.moved(); });
    this.map.on('mousemove', e => this.point(e)).on('mouseout', () => on.hover(null)).on('click', e => on.pick(this.pick(e), e.latlng, e.originalEvent));
    new ResizeObserver(() => this.map.invalidateSize({ animate: false })).observe(element);
    this.basemap();
  }

  basemap() {
    this.tiles?.remove(); this.tiles = null;
    const spec = !state.offline && TILES[state.basemap];
    if (spec) {
      this.tiles = L.tileLayer(spec[0], { ...spec[1], style: state.theme === 'dark' ? 'dark_nolabels' : 'light_nolabels' }).on('tileerror', () => this.on.tileError()).addTo(this.map);
    }
    this.request('areas', 'marks');
  }

  request(...parts) {
    parts.forEach(p => { this.dirty[p] = true; });
    this.frame ??= requestAnimationFrame(() => { this.frame = null; this.draw(); });
  }

  /** While the zoom changes, the drawn picture is scaled. It is drawn afresh when the zoom ends. */
  stretch(center, zoom) {
    if (!this.view) return;
    const { map } = this, scale = map.getZoomScale(zoom, this.view.zoom), half = map.getSize().multiplyBy(0.5 + PAD);
    const corner = half.multiplyBy(-scale).add(map.project(this.view.center, zoom)).subtract(map._getNewPixelOrigin(center, zoom));
    L.DomUtil.setTransform(this.holder, corner, scale);
  }

  covered() {
    if (!this.view) return false;
    const at = this.map.containerPointToLayerPoint([0, 0]).subtract(this.view.corner), size = this.map.getSize();
    return at.x >= 0 && at.y >= 0 && at.x + size.x <= this.view.w && at.y + size.y <= this.view.h;
  }

  layout() {
    const { map } = this, size = map.getSize(), zoom = map.getZoom(), corner = map.containerPointToLayerPoint(size.multiplyBy(-PAD)).round(), scale = 2 ** zoom;
    const w = Math.ceil(size.x * (1 + 2 * PAD)), h = Math.ceil(size.y * (1 + 2 * PAD)), origin = map.getPixelOrigin().add(corner), copies = [];
    for (let k = Math.floor(origin.x / (256 * scale)); k * 256 * scale < origin.x + w; k++) copies.push(k);
    this.view = { projection: 'mercator', scale, zoom, ox: origin.x, oy: origin.y, w, h, ratio: this.ratio, copies, corner, center: map.getCenter(), tiles: Boolean(this.tiles) };
    this.view.at = (item, copy) => [((item.x ?? PROJECT.mercator(item.lon, item.lat)[0]) + copy * 256) * scale - origin.x, (item.y ?? PROJECT.mercator(item.lon, item.lat)[1]) * scale - origin.y];
    for (const c of [this.areas, this.marks]) {
      const [pw, ph] = [Math.round(w * this.ratio), Math.round(h * this.ratio)];
      if (c.canvas.width !== pw || c.canvas.height !== ph) Object.assign(c.canvas, { width: pw, height: ph });
      c.canvas.style.width = `${w}px`; c.canvas.style.height = `${h}px`;
    }
    L.DomUtil.setTransform(this.holder, corner, 1);
    this.dirty = { areas: true, marks: true };
  }

  draw() {
    const size = this.map.getSize();
    if (!size.x || !size.y || !this.scene.ready) return;
    const started = performance.now();
    if (!this.view) this.layout();
    const view = Object.assign(this.view, { events: this.scene.events, circle: this.scene.circle, draft: this.scene.draft, selected: this.scene.selected, hovered: this.scene.hovered });
    if (this.dirty.areas) { paintAreas(this.areas, view); if (state.overlays.heat) paintHeat(this.areas, view, this.scene.events); }
    if (this.dirty.marks) this.drawMarks(view);
    this.dirty = { areas: false, marks: false };
    this.adapt(performance.now() - started);
  }

  /** On slow machines the picture gets coarser before it gets slow. */
  adapt(ms) {
    this.slow = ms > 60 ? (this.slow || 0) + 1 : 0;
    if (this.slow > 4 && this.ratio > 1) { this.ratio = 1; this.slow = 0; this.view = null; this.request(); }
  }

  drawMarks(view) {
    const c = this.marks, { ratio } = this;
    c.setTransform(1, 0, 0, 1, 0, 0); c.clearRect(0, 0, c.canvas.width, c.canvas.height);
    paintLabels(c, view);
    c.setTransform(ratio, 0, 0, ratio, 0, 0);
    this.hits = paintMarks(c, view, this.scene);
  }

  /** The topmost mark under a point, or the place itself. */
  pick(e) {
    if (!this.view) return null;
    const p = e.layerPoint.subtract(this.view.corner);
    return markAt(this.hits, p.x, p.y);
  }
  point(e) {
    this.last = e;
    this.pointing ??= requestAnimationFrame(() => { this.pointing = null; const hit = this.pick(this.last); this.map.getContainer().style.cursor = this.scene.drawing ? 'crosshair' : hit ? 'pointer' : ''; this.on.hover(hit, this.last.latlng, this.last.originalEvent); });
  }
}
