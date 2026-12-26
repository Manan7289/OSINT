/**
 * The globe. Areas are painted into the texture of the sphere, and only for the part of the world in sight, so borders stay
 * sharp up close. Labels and markers lie on a flat canvas above it. The map uses the same painting code for all of them.
 */
import { loadScript } from './html.js';
import { state } from './store.js';
import { paintAreas, paintHeat, paintLabels } from './paint.js';
import { markAt, paintMarks } from './marks.js';
import { chart } from './style.js';

const BLANK = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAAAAAAALAAAAAABAAEAAAIBRAA7';
const RADIUS = 100, RAD = Math.PI / 180, REPEAT = 1000;     // REPEAT is the wrapping mode of the 3D library
export const heightAt = zoom => Math.max(0.03, Math.min(3.6, 1.9 * 2 ** (2.6 - zoom)));
export const zoomAt = height => 2.6 - Math.log2(Math.max(0.02, height) / 1.9);

export class Globe3D {
  constructor(element, scene, on) { Object.assign(this, { element, scene, on, hits: [], dirty: { areas: true, marks: true } }); }

  async start() {
    await loadScript('globe.gl.min.js');
    this.still = matchMedia('(prefers-reduced-motion: reduce)').matches;
    const globe = this.globe = new window.Globe(this.element, { animateIn: false, waitForGlobeReady: true, rendererConfig: { antialias: true, powerPreference: 'high-performance' } });
    await new Promise((resolve, reject) => {
      const limit = setTimeout(() => reject(new Error('The globe did not start')), 20000);
      globe.onGlobeReady(() => { clearTimeout(limit); resolve(); }).globeImageUrl(BLANK).showAtmosphere(true).atmosphereAltitude(0.12).enablePointerInteraction(false);
    });
    const renderer = globe.renderer(), gl = renderer.getContext(), info = gl.getExtension('WEBGL_debug_renderer_info');
    this.software = /swiftshader|llvmpipe|software/i.test(info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : '');
    this.ratio = this.software ? 1 : Math.min(2, window.devicePixelRatio || 1); this.sharp = this.ratio;
    renderer.setPixelRatio(this.ratio);
    const width = Math.min(renderer.capabilities.maxTextureSize, this.software ? 2048 : 4096);
    this.canvas = Object.assign(document.createElement('canvas'), { width, height: width / 2 });
    this.paper = this.canvas.getContext('2d');

    // The sphere shows its texture as it is, without light and shadow, so that shades keep their meaning
    const material = globe.globeMaterial(), Texture = material.map.constructor;
    this.skin = Object.assign(new Texture(this.canvas), { colorSpace: material.map.colorSpace, anisotropy: 4, wrapS: REPEAT });
    material.map = null; material.emissiveMap = this.skin; material.emissive.set('#ffffff'); material.color = material.emissive.clone().set('#000000'); material.shininess = 0; material.needsUpdate = true;

    this.marks = this.element.appendChild(Object.assign(document.createElement('canvas'), { className: 'globe-marks' })).getContext('2d');
    this.listen();
    this.controls = globe.controls(); Object.assign(this.controls, { enableDamping: !this.still, minDistance: 102.5, maxDistance: 480 });
    new ResizeObserver(() => this.resize()).observe(this.element);
    this.resize(); this.theme();
    return this;
  }

  listen() {
    const el = this.element; let down = null;
    const at = e => { const box = el.getBoundingClientRect(), x = e.clientX - box.left, y = e.clientY - box.top; return { hit: markAt(this.hits, x, y), place: this.globe.toGlobeCoords(x, y) }; };
    for (const name of ['pointerdown', 'wheel', 'pointermove']) el.addEventListener(name, () => this.wake(), { passive: true });
    el.addEventListener('pointerdown', e => { down = [e.clientX, e.clientY]; });
    el.addEventListener('pointerup', e => {
      if (!down || Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 5 || e.button) return;
      const { hit, place } = at(e); down = null;
      if (hit || place) this.on.pick(hit, hit || place, e);
    });
    el.addEventListener('pointermove', e => {
      this.last = e;
      this.pointing ??= requestAnimationFrame(() => {
        this.pointing = null; if (this.last.buttons) return;
        const { hit, place } = at(this.last); el.style.cursor = this.scene.drawing ? 'crosshair' : hit ? 'pointer' : 'grab';
        this.on.hover(hit, hit || place || null, this.last);
      });
    });
    el.addEventListener('pointerleave', () => this.on.hover(null));
  }

  resize() {
    const { clientWidth: w, clientHeight: h } = this.element; if (!w || !h) return;
    this.w = w; this.h = h; this.globe.width(w).height(h);
    const c = this.marks.canvas; Object.assign(c, { width: Math.round(w * this.sharp), height: Math.round(h * this.sharp) }); c.style.width = `${w}px`; c.style.height = `${h}px`;
    this.request('marks');
  }
  theme() { this.globe.backgroundColor(chart().space).atmosphereColor(state.theme === 'dark' ? '#5d7783' : '#9fb4bd'); this.request('areas', 'marks'); }

  show(view) { this.shown = true; this.resize(); this.look(view, 0); this.request('areas', 'marks'); }
  hide() { this.shown = false; this.running = false; this.globe.pauseAnimation(); }
  look({ lat, lon, zoom }, ms = 900) { this.wake(ms + 1500); this.globe.pointOfView({ lat, lng: lon, altitude: heightAt(zoom) }, this.still ? 0 : ms); }
  position() { const { lat, lng, altitude } = this.globe.pointOfView(); return { lat, lon: lng, zoom: zoomAt(altitude) }; }

  request(...parts) { parts.forEach(p => { this.dirty[p] = true; }); if (this.shown) this.wake(); }

  /** Draws while something moves or changes, then rests, so a still globe costs nothing. */
  wake(ms = 1500) {
    this.awake = Math.max(this.awake || 0, performance.now() + ms);
    if (this.running || !this.shown) return;
    this.running = true; this.globe.resumeAnimation();
    let frames = 0, since = performance.now();
    const tick = now => {
      if (!this.running) return;
      if (now > this.awake && !this.controls.autoRotate) { this.running = false; this.globe.pauseAnimation(); return; }
      this.draw(); frames++;
      if (now - since > 2500) { this.adapt(1000 * frames / (now - since)); frames = 0; since = now; }
      requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  }
  /** Lowers the resolution of the sphere when it cannot keep up. Labels and markers stay sharp. */
  adapt(fps) {
    if (fps > 25 || this.ratio <= 0.5) return;
    this.ratio = Math.max(0.5, this.ratio - 0.5); this.globe.renderer().setPixelRatio(this.ratio); this.globe.width(this.w).height(this.h);
  }

  draw() {
    const camera = this.globe.camera(), p = camera.position, key = `${p.x.toFixed(3)},${p.y.toFixed(3)},${p.z.toFixed(3)}`;
    if (key !== this.key) {
      this.key = key; this.dirty.marks = true; this.awake = Math.max(this.awake, performance.now() + 400);
      clearTimeout(this.rest); this.rest = setTimeout(() => { this.dirty.areas = this.dirty.areas || !this.fits(false); this.wake(); this.on.moved(); }, 180);
    }
    if (this.dirty.areas || !this.fits(true)) { this.paintSkin(); this.dirty.areas = false; }
    if (this.dirty.marks) { this.paintOver(camera); this.dirty.marks = false; }
  }

  /** The part of the world in sight, as [west, south, east, north] in degrees. */
  bounds() {
    const { lat, lng, altitude } = this.globe.pointOfView(), d = 1 + altitude, corner = Math.atan(Math.tan(this.globe.camera().fov / 2 * RAD) * Math.hypot(1, this.w / this.h));
    const reach = (Math.sin(corner) * d >= 1 ? Math.acos(1 / d) : Math.asin(d * Math.sin(corner)) - corner) / RAD;
    const wide = Math.abs(lat) + reach >= 89 ? 180 : Math.asin(Math.min(1, Math.sin(reach * RAD) / Math.cos(lat * RAD))) / RAD;
    return [lng - wide, Math.max(-90, lat - reach), lng + wide, Math.min(90, lat + reach)];
  }
  /** How often the painted part fits around the world. Whole numbers let the texture wrap at the date line. */
  parts([w, s, e, n], margin) { return Math.max(1, Math.min(60, Math.floor(Math.min(360 / ((e - w) * margin), 180 / ((n - s) * margin))))); }
  fits(loosely) {
    const skin = this.window; if (!skin) return false;
    const b = this.bounds(), middle = (b[0] + b[2]) / 2, off = Math.abs(((middle - skin.west - skin.wide / 2 + 540) % 360) - 180);
    const inside = skin.k === 1 || (off + (b[2] - b[0]) / 2 <= skin.wide / 2 && b[1] >= skin.south - 0.01 && b[3] <= skin.south + skin.wide / 2 + 0.01);
    return loosely ? inside : inside && this.parts(b, 1.35) <= skin.k * 1.5;
  }

  paintSkin() {
    const { width: w, height: h } = this.canvas, { scene } = this, b = this.bounds(), k = this.parts(b, 1.35), wide = 360 / k;
    const west = k === 1 ? -180 : (b[0] + b[2]) / 2 - wide / 2, south = k === 1 ? -90 : Math.max(-90, Math.min(90 - wide / 2, (b[1] + b[3]) / 2 - wide / 4)), scale = w * k / 256;
    this.window = { k, wide, west, south };
    const ox = (west + 180) / 360 * w * k, oy = (90 - south - wide / 2) / 360 * w * k, copies = [];
    for (let i = Math.floor(ox / (256 * scale)); i * 256 * scale < ox + w; i++) copies.push(i);
    // One screen pixel in pixels of the texture, so lines and textures look as thick as on the map
    const line = Math.max(0.6, Math.min(3, w * k / 360 / this.pixelsPerDegree()));
    const view = { projection: 'plate', scale, ox, oy, w, h, ratio: 1, zoom: this.position().zoom, copies, line, events: scene.events, circle: scene.circle, draft: scene.draft, selected: scene.selected };
    paintAreas(this.paper, view);
    if (state.overlays.heat) paintHeat(this.paper, view, scene.events);
    this.skin.repeat.set(k, k); this.skin.offset.set(-(((west + 180) / 360) * k), -((south + 90) / 180) * k);
    this.skin.needsUpdate = true;
  }
  pixelsPerDegree() { return this.h / 2 / Math.tan(this.globe.camera().fov / 2 * RAD) / this.globe.pointOfView().altitude * RAD; }

  paintOver(camera) {
    const c = this.marks, ratio = this.sharp, { w, h } = this;
    c.setTransform(1, 0, 0, 1, 0, 0); c.clearRect(0, 0, c.canvas.width, c.canvas.height);
    camera.updateMatrixWorld();
    const p = camera.projectionMatrix.elements, m = camera.matrixWorldInverse.elements, eye = camera.position, near = RADIUS * RADIUS, zoom = this.position().zoom, scale = this.pixelsPerDegree() * 360 / 256;
    const at = (item, copy, margin = 1) => {
      let v = item.v;
      if (!v || v.lat !== item.lat || v.lon !== item.lon) { const a = (90 - item.lat) * RAD, b = (90 - item.lon) * RAD; v = item.v = { lat: item.lat, lon: item.lon, x: RADIUS * Math.sin(a) * Math.cos(b), y: RADIUS * Math.cos(a), z: RADIUS * Math.sin(a) * Math.sin(b) }; }
      if (v.x * eye.x + v.y * eye.y + v.z * eye.z < near * margin) return null;         // behind the horizon
      const x = m[0] * v.x + m[4] * v.y + m[8] * v.z + m[12], y = m[1] * v.x + m[5] * v.y + m[9] * v.z + m[13], z = m[2] * v.x + m[6] * v.y + m[10] * v.z + m[14];
      return [(1 - p[0] * x / z) * w / 2, (1 + p[5] * y / z) * h / 2];
    };
    // Marks are grouped in steps of the zoom, so that groups do not flicker while it changes
    const view = { projection: 'plate', at, copies: [0], w, h, ratio, zoom, scale, ox: 0, oy: 0, groupScale: 2 ** (Math.round(Math.log2(scale) * 2) / 2), all: true };
    paintLabels(c, { ...view, at: (item, copy) => at(item, copy, 1.12) });
    c.setTransform(ratio, 0, 0, ratio, 0, 0);
    this.hits = paintMarks(c, view, this.scene);
  }
}
