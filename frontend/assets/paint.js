/**
 * Areas and labels. The map and the globe call the same functions: the map draws the areas on screen, the globe into
 * the texture of the sphere. So both always show the same thing. Markers are in marks.js.
 *
 * A view is { projection, scale, ox, oy, w, h, ratio, zoom, copies, line }: a point u in map units is drawn at u * scale - o.
 */
import { areaView, data, isPlaced, nothingCovered, state } from './store.js';
import { circle, geometryPath, landPath, PROJECT, world } from './geo.js';
import { band, chart, colourOf, drawGlyph, inkOn, texture } from './style.js';

const FONT = '"Atkinson Next", sans-serif';
export const STATES_FROM = 4.6;    // zoom at which states or provinces replace the country fill
export const DISTRICTS_FROM = 7.5;

/** The shading of an area: colour is the category, strength the activity, texture the confidence, grey is outdated or not covered. */
export function areaStyle(entry) {
  const { primary, others, local } = areaView(entry);
  if (!primary) return null;
  const outdated = primary.freshness === 'OUTDATED', [, alpha, strength] = band(primary.activity);
  return { primary, others, local, outdated, alpha, strength, colour: outdated ? '#7d8590' : colourOf(primary.category), confidence: outdated ? 'LOW' : primary.confidence };
}

const inView = (view, x, y, pad = 0) => x >= -pad && y >= -pad && x <= view.w + pad && y <= view.h + pad;

function place(ctx, view, copy) {
  const s = view.scale * view.ratio;
  ctx.setTransform(s, 0, 0, s, (copy * 256 * view.scale - view.ox) * view.ratio, -view.oy * view.ratio);
}
const flat = (ctx, view) => ctx.setTransform(view.ratio, 0, 0, view.ratio, 0, 0);

function boxVisible(view, copy, [w, s, e, n]) {
  if (view.all) return true;
  const project = PROJECT[view.projection], [x1, y1] = project(w, n), [x2, y2] = project(e, s), shift = copy * 256;
  return (x2 + shift) * view.scale - view.ox > 0 && (x1 + shift) * view.scale - view.ox < view.w && y2 * view.scale - view.oy > 0 && y1 * view.scale - view.oy < view.h;
}

/** Countries whose states are drawn at this zoom, because they are in view and loaded. */
export const statesShown = view => (view.zoom < STATES_FROM ? [] : world.countries.filter(c => world.states.get(c.id)?.length && view.copies.some(k => boxVisible(view, k, c.bbox))));

export function paintAreas(ctx, view) {
  const t = chart(), projection = view.projection, land = landPath(projection), line = view.line || 1, tiles = view.tiles;
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  if (tiles) ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height);
  else { ctx.fillStyle = t.sea; ctx.fillRect(0, 0, ctx.canvas.width, ctx.canvas.height); }
  const uncovered = nothingCovered(), detailed = statesShown(view), divided = new Set(detailed.map(c => c.id));
  const px = w => w * line / view.scale;

  for (const copy of view.copies) {
    place(ctx, view, copy);
    if (!tiles) { ctx.fillStyle = t.land; ctx.fill(land); }
    if (state.overlays.regions) {
      ctx.globalAlpha = 1;
      if (uncovered && !tiles) fillTextured(ctx, view, land, '#7d8590', 0.16, 'LOW');
      const areas = world.countries.filter(c => !divided.has(c.id)).concat(...detailed.map(c => world.states.get(c.id)));
      for (const area of areas) {
        const style = areaStyle(area.level === 'country' ? data.regions.get(area.id) : data.admin1.get(area.country)?.get(area.id));
        if (!style || !boxVisible(view, copy, area.bbox)) continue;
        const path = area.path(projection);
        fillTextured(ctx, view, path, style.colour, style.alpha * state.opacity.regions, style.confidence);
        if (style.others.length) {       // the second category outlines the area
          ctx.save(); ctx.clip(path); ctx.strokeStyle = colourOf(style.others[0].category); ctx.globalAlpha = Math.min(1, state.opacity.regions + 0.1);
          ctx.lineWidth = px(5); ctx.stroke(path); ctx.restore();
        }
      }
    }
    ctx.globalAlpha = 1; ctx.lineJoin = 'round';
    ctx.strokeStyle = t.state; ctx.lineWidth = px(0.8);
    for (const c of detailed) for (const s of world.states.get(c.id)) if (boxVisible(view, copy, s.bbox)) ctx.stroke(s.path(projection));
    if (state.overlays.districts && view.zoom >= DISTRICTS_FROM) {
      ctx.strokeStyle = t.district; ctx.setLineDash([px(3), px(2)]);
      for (const list of world.districts.values()) for (const d of list) if (boxVisible(view, copy, d.bbox)) ctx.stroke(d.path(projection));
      ctx.setLineDash([]);
    }
    ctx.strokeStyle = t.border; ctx.lineWidth = px(0.9); ctx.stroke(land);
    paintShapes(ctx, view, px);
  }
}

function fillTextured(ctx, view, path, colour, alpha, confidence) {
  ctx.globalAlpha = alpha; ctx.fillStyle = colour; ctx.fill(path, 'evenodd');
  const pattern = texture(ctx, confidence, view.ratio * (view.line || 1));
  if (pattern) { ctx.globalAlpha = Math.min(1, alpha + 0.25); pattern.setTransform(ctx.getTransform().inverse()); ctx.fillStyle = pattern; ctx.fill(path, 'evenodd'); }
}

/** Zones, circles and polygon records, plus the outline of what is hovered or selected. */
function paintShapes(ctx, view, px) {
  const t = chart(), draw = (geometry, stroke, fill, dash, width = 1.5) => {
    const path = geometry.paths?.[view.projection] || geometryPath(geometry, view.projection);
    (geometry.paths ??= {})[view.projection] = path;
    if (fill) { ctx.globalAlpha = 0.14; ctx.fillStyle = fill; ctx.fill(path); ctx.globalAlpha = 1; }
    ctx.setLineDash(dash.map(px)); ctx.strokeStyle = stroke; ctx.lineWidth = px(width); ctx.stroke(path); ctx.setLineDash([]);
  };
  if (state.overlays.geofences) for (const zone of data.geofences) if (zone.shape) draw(zone.shape, t.ink, t.ink, [7, 4]);
  for (const area of data.areas) if (state.layers.GPS_JAMMING) draw(area.geometry, colourOf('INFRASTRUCTURE'), colourOf('INFRASTRUCTURE'), [4, 3], 2);
  if (state.overlays.events) for (const e of view.events || []) if (e.geometry?.type?.endsWith('Polygon')) draw(e.geometry, colourOf(e.category), colourOf(e.category), [4, 3], 2);
  if (view.circle) draw(view.circle, t.muted, null, [3, 4]);
  if (view.draft?.coordinates[0].length > 1) draw({ ...view.draft, paths: undefined }, t.ink, t.ink, [2, 3], 2);
  for (const [id, width] of [[view.hovered, 1.4], [view.selected, 2.6]]) {
    const area = id && world.byId.get(id);
    if (area) { ctx.strokeStyle = t.halo; ctx.lineWidth = px(width + 2.5); ctx.stroke(area.path(view.projection)); ctx.strokeStyle = t.ink; ctx.lineWidth = px(width); ctx.stroke(area.path(view.projection)); }
  }
}

/** One hue that grows stronger with the number and severity of events nearby. It shows density, not a border. */
export function paintHeat(ctx, view, events) {
  const step = 4, w = Math.ceil(view.w / step), h = Math.ceil(view.h / step);
  const canvas = Object.assign(document.createElement('canvas'), { width: w, height: h }), c = canvas.getContext('2d', { willReadFrequently: true });
  const project = PROJECT[view.projection], r = Math.max(5, Math.min(16, 5 + view.zoom)) * (view.line || 1);
  for (const event of events) {
    if (!isPlaced(event)) continue;
    const [ux, uy] = project(event.lon, event.lat);
    for (const copy of view.copies) {
      const x = ((ux + copy * 256) * view.scale - view.ox) / step, y = (uy * view.scale - view.oy) / step;
      if (x < -r || y < -r || x > w + r || y > h + r) continue;
      const g = c.createRadialGradient(x, y, 0, x, y, r); g.addColorStop(0, `rgba(0,0,0,${0.12 + 0.3 * event.severity})`); g.addColorStop(1, 'rgba(0,0,0,0)');
      c.fillStyle = g; c.fillRect(x - r, y - r, 2 * r, 2 * r);
    }
  }
  const image = c.getImageData(0, 0, w, h), px = image.data, [from, to] = state.theme === 'dark' ? [[96, 74, 48], [255, 232, 176]] : [[214, 178, 120], [92, 44, 4]];
  for (let i = 3; i < px.length; i += 4) {
    const a = px[i] / 255; if (!a) continue;
    for (let k = 0; k < 3; k++) px[i - 3 + k] = from[k] + (to[k] - from[k]) * a;
    px[i] = Math.min(225, 60 + a * 260) * Math.min(1, a * 8);
  }
  c.putImageData(image, 0, 0);
  flat(ctx, view); ctx.globalAlpha = 1; ctx.drawImage(canvas, 0, 0, w * step, h * step);
}

/* ---------------------------------------------------------------- labels */

const widths = new Map();
function measure(ctx, text) {
  const key = ctx.font + text;
  if (!widths.has(key)) widths.set(key, ctx.measureText(text).width);
  return widths.get(key);
}

const spots = new WeakMap();
function spotOf(key, lon, lat) {
  if (!spots.has(key)) { const [x, y] = PROJECT.mercator(lon, lat); spots.set(key, { lon, lat, x, y }); }
  return spots.get(key);
}

/** Area names with the marks of further categories, then cities. Labels that would overlap are left out. */
export function paintLabels(ctx, view) {
  const t = chart(), taken = [], line = 1, detailed = statesShown(view), divided = new Set(detailed.map(c => c.id));
  flat(ctx, view); ctx.globalAlpha = 1; ctx.textBaseline = 'middle'; ctx.textAlign = 'center'; ctx.lineJoin = 'round';
  const free = box => !taken.some(o => box[0] < o[2] && box[2] > o[0] && box[1] < o[3] && box[3] > o[1]) && taken.push(box);
  const write = (text, x, y, size, colour, weight, halo) => {
    ctx.font = `${weight} ${size}px ${FONT}`;
    ctx.strokeStyle = halo; ctx.lineWidth = 3 * line; ctx.strokeText(text, x, y); ctx.fillStyle = colour; ctx.fillText(text, x, y);
  };
  const areas = world.countries.filter(c => !divided.has(c.id)).concat(...detailed.map(c => world.states.get(c.id)));
  const ranked = areas.map(area => ({ area, entry: area.level === 'country' ? data.regions.get(area.id) : data.admin1.get(area.country)?.get(area.id) }))
    .map(r => ({ ...r, style: state.overlays.regions ? areaStyle(r.entry) : null, unplaced: state.overlays.events ? areaView(r.entry).unplaced : [] }));
  ranked.sort((a, b) => Boolean(b.style) - Boolean(a.style) || (b.unplaced.length > 0) - (a.unplaced.length > 0) || b.area.area - a.area.area);
  for (const { area, style, unplaced } of ranked) {
    const width = (area.bbox[2] - area.bbox[0]) / 360 * 256 * view.scale, size = (area.level === 'country' ? 12 : 11) * line;
    if (!style && !unplaced.length && width < area.name.length * 8 * line) continue;
    const spot = spotOf(area, ...area.label);
    for (const copy of view.copies) {
      const at = view.at(spot, copy); if (!at || !inView(view, ...at, 40)) continue;
      const [x, y] = at;
      ctx.font = `600 ${size}px ${FONT}`;
      const text = measure(ctx, area.name), filled = style ? [style.primary, ...style.others] : [], marks = [...filled, ...unplaced].slice(0, 5), chip = 15 * line, half = Math.max(text, marks.length * (chip + 2 * line)) / 2 + 3 * line;
      if (!free([x - half, y - size, x + half, y + size + (marks.length ? chip : 0)])) continue;
      if (state.overlays.labels) write(area.name, x, y, size, style ? t.ink : t.muted, style ? 600 : 400, view.tiles ? t.halo : style ? t.halo : t.land);
      marks.forEach((c, i) => {
        const cx = x + (i - (marks.length - 1) / 2) * (chip + 2 * line), cy = y + size * 0.75 + chip / 2, colour = colourOf(c.category);
        ctx.setLineDash([]); ctx.globalAlpha = i < filled.length ? 1 : 0.6; ctx.fillStyle = t.halo; ctx.beginPath(); ctx.roundRect(cx - chip / 2 - line, cy - chip / 2 - line, chip + 2 * line, chip + 2 * line, 3 * line); ctx.fill();
        ctx.fillStyle = colour; ctx.beginPath(); ctx.roundRect(cx - chip / 2, cy - chip / 2, chip, chip, 2 * line); ctx.fill();
        drawGlyph(ctx, c.category, cx, cy, chip * 0.72, inkOn(colour), colour);
      });
      ctx.globalAlpha = 1;
    }
  }
  if (!state.overlays.labels || !world.places || view.zoom < 4.5) return;
  const smallest = 6e6 / 2.6 ** (view.zoom - 4);
  ctx.textAlign = 'left';
  for (const row of world.places) {
    const [name, , lon, lat, people] = row;
    if (people < smallest) break;        // sorted by size
    const spot = spotOf(row, lon, lat);
    for (const copy of view.copies) {
      const at = view.at(spot, copy); if (!at || !inView(view, ...at)) continue;
      const [x, y] = at;
      ctx.font = `400 11px ${FONT}`;
      if (!free([x - 3, y - 7, x + 8 + measure(ctx, name), y + 7])) continue;
      ctx.fillStyle = t.halo; ctx.fillRect(x - 3, y - 3, 6, 6); ctx.fillStyle = t.muted; ctx.fillRect(x - 2, y - 2, 4, 4);
      write(name, x + 6, y, 11, t.muted, 400, view.tiles ? t.halo : t.land);
    }
  }
}
