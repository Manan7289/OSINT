/** Colours, category glyphs, confidence textures and marker sprites. The map, the globe, the legend and the lists all use these. */
import { html } from './html.js';
import { data, state } from './store.js';

/** Glyphs on a 24 by 24 grid. `s` is drawn as a line, `f` is filled. */
const GLYPHS = {
  CONFLICT: { f: 'M12 2l2.2 5.6 5.7-1.9-2.6 5.3 5 2.9-5.9 1 .5 5.9L12 17l-4.9 3.8.5-5.9-5.9-1 5-2.9-2.6-5.3 5.7 1.9z' },
  UNREST: { f: 'M4 9v6h3l8 5V4L7 9z', s: 'M18.5 8.5a5 5 0 0 1 0 7' },
  MISINFORMATION: { f: 'M3 4h18v12h-8l-5 5v-5H3z', knock: 'M8 7l8 6M16 7l-8 6' },
  POLITICAL: { f: 'M12 2L2 8v2h20V8zM4 11h3v7H4zM10.5 11h3v7h-3zM17 11h3v7h-3zM2 19h20v3H2z' },
  WEATHER: { s: 'M2 8c3-3 5-3 7 0s4 3 6 0 4-3 7 0M2 16c3-3 5-3 7 0s4 3 6 0 4-3 7 0' },
  GEOLOGICAL: { s: 'M1 12h5l2.5-7 5 15 3-11 1.5 3h5' },
  CONNECTIVITY: { s: 'M2 9a15 15 0 0 1 20 0M6 13.5a9 9 0 0 1 12 0M4 21L20 3', f: 'M12 16.5a2 2 0 1 1 0 4 2 2 0 0 1 0-4z' },
  ENVIRONMENT: { f: 'M13 1c1 5 6 7 6 13a7 7 0 0 1-14 0c0-3 2-5 3-7 1 1 1.500 2 2 3 2-2 3-5 3-9z' },
  INFRASTRUCTURE: { f: 'M14 1L4 14h6l-1 9L20 9h-6z' },
  HUMANITARIAN: { f: 'M9 2h6v7h7v6h-7v7H9v-7H2V9h7z' },
};

const ICONS = {
  layers: 'M12 3l9 5-9 5-9-5zM3 12.500l9 5 9-5M3 17l9 5 9-5', events: 'M4 6h16M4 12h16M4 18h10', news: 'M4 4h13v16H6a2 2 0 0 1-2-2zM17 9h3v9a2 2 0 0 1-2 2M7 8h7M7 12h7M7 16h4',
  claims: 'M4 12l5 5L20 6', watch: 'M6 17V11a6 6 0 0 1 12 0v6l2 2H4zM10 21h4', sweeps: 'M12 12L19 5M12 3a9 9 0 1 0 9 9M12 7a5 5 0 1 0 5 5', sources: 'M4 18v-4M9 18v-8M14 18V6M19 18v-6',
  saved: 'M6 3h12v18l-6-5-6 5z', search: 'M10.500 4a6.500 6.500 0 1 1 0 13 6.500 6.500 0 0 1 0-13zM15.500 15.500L21 21', close: 'M5 5l14 14M19 5L5 19', back: 'M14 5l-7 7 7 7',
  menu: 'M4 6h16M4 12h16M4 18h16', play: 'M7 4l13 8-13 8z', pause: 'M7 4v16M17 4v16', plus: 'M12 4v16M4 12h16', minus: 'M4 12h16', full: 'M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5',
  home: 'M3 12a9 9 0 1 0 18 0 9 9 0 0 0-18 0M3 12h18M12 3c-6 6-6 12 0 18M12 3c6 6 6 12 0 18', draw: 'M4 20l3-11 8-5 5 6-5 9zM4 20l6-6', sun: 'M12 8a4 4 0 1 1 0 8 4 4 0 0 1 0-8M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2',
  right: 'M9 5l7 7-7 7', down: 'M5 9l7 7 7-7', more: 'M5 12h.01M12 12h.01M19 12h.01', key: 'M4 5h16v14H4zM8 9h.01M12 9h.01M16 9h.01M8 15h8',
};

export const icon = name => html`<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${ICONS[name]}"/></svg>`;

/** Light text on dark fills, dark text on light fills. */
export function inkOn(hex) {
  const [r, g, b] = [1, 3, 5].map(i => (parseInt(hex.slice(i, i + 2), 16) / 255) ** 2.2);
  return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.24 ? '#10181d' : '#ffffff';
}
const UNKNOWN = '#7d8590';
export const colourOf = category => data.categories[category]?.colour || UNKNOWN;
export const labelOf = category => data.categories[category]?.label || category;

/** A category mark for the page. It always carries the shape as well as the colour. */
export function chip(category, title = true) {
  const g = GLYPHS[category] || {}, colour = colourOf(category), ink = inkOn(colour);
  return html`<span class="chip" style="background:${colour}" ${title ? html`role="img" aria-label="${labelOf(category)}" title="${labelOf(category)}"` : html`aria-hidden="true"`}><svg viewBox="0 0 24 24">${
    g.f && html`<path d="${g.f}" fill="${ink}"/>`}${g.knock && html`<path d="${g.knock}" stroke="${colour}" stroke-width="2.600" fill="none"/>`}${
    g.s && html`<path d="${g.s}" stroke="${ink}" stroke-width="2.800" stroke-linecap="round" fill="none"/>`}</svg></span>`;
}

export function drawGlyph(ctx, category, x, y, size, ink, behind) {
  const g = GLYPHS[category]; if (!g) return;
  ctx.save(); ctx.translate(x - size / 2, y - size / 2); ctx.scale(size / 24, size / 24);
  ctx.lineCap = ctx.lineJoin = 'round'; ctx.setLineDash([]); ctx.fillStyle = ctx.strokeStyle = ink;
  if (g.f) ctx.fill(new Path2D(g.f));
  if (g.s) { ctx.lineWidth = 2.8; ctx.stroke(new Path2D(g.s)); }
  if (g.knock) { ctx.lineWidth = 2.6; ctx.strokeStyle = behind; ctx.stroke(new Path2D(g.knock)); }
  ctx.restore();
}

/** Canvas colours for the two themes. The page itself takes its colours from styles.css. */
export const CHART = {
  dark: { sea: '#15222a', land: '#2a3a43', border: '#54686f', state: '#40525b', district: '#4a5c64', ink: '#e9eeef', muted: '#a6b6bc', halo: '#15222a', texture: 'rgba(8,16,20,.62)', plane: '#e9eeef', ship: '#b9c9cf', space: '#0d161b', graticule: 'rgba(233,238,239,.07)' },
  light: { sea: '#c9d8de', land: '#f3f5f2', border: '#8fa1a8', state: '#bccace', district: '#c9d3d6', ink: '#17242b', muted: '#4c616b', halo: '#ffffff', texture: 'rgba(255,255,255,.72)', plane: '#17242b', ship: '#3e5560', space: '#e3eaec', graticule: 'rgba(23,36,43,.09)' },
};
export const chart = () => CHART[state.theme];

/** Four steps of shading, so that intensity can be read back from the legend. */
export const BANDS = [[0.25, 0.3, 'Low'], [0.5, 0.5, 'Moderate'], [0.75, 0.7, 'High'], [1.01, 0.9, 'Very high']];
export const band = activity => BANDS.find(([limit]) => activity < limit);
export const severityWord = s => (s == null ? 'Not rated' : s < 0.3 ? 'Minor' : s < 0.55 ? 'Moderate' : s < 0.8 ? 'Serious' : 'Severe');

const textures = new Map();
/** Confidence as texture: none for high, lines for medium, dots for low. */
export function texture(ctx, level, ratio = 1) {
  if (level === 'HIGH') return null;
  const key = `${level}${state.theme}${ratio}`;
  if (!textures.has(key)) {
    const n = 8 * ratio, tile = Object.assign(document.createElement('canvas'), { width: n, height: n }), c = tile.getContext('2d');
    c.fillStyle = c.strokeStyle = chart().texture; c.lineWidth = 1.7 * ratio;
    if (level === 'MEDIUM') { c.beginPath(); for (const o of [-n, 0, n]) { c.moveTo(o - 2, n + 2); c.lineTo(o + n + 2, -2); } c.stroke(); }
    else for (const [x, y] of [[2, 2], [6, 6]]) { c.beginPath(); c.arc(x * ratio, y * ratio, 1.75 * ratio, 0, 7); c.fill(); }
    textures.set(key, tile);
  }
  return ctx.createPattern(textures.get(key), 'repeat');
}

/* ---------------------------------------------------------------- sprites */

const sprites = new Map();
export const clearSprites = () => { sprites.clear(); textures.clear(); };

function sprite(key, size, ratio, draw) {
  const id = `${key}|${ratio}|${state.theme}`;
  let made = sprites.get(id);
  if (!made) {
    const canvas = Object.assign(document.createElement('canvas'), { width: Math.ceil(size * ratio), height: Math.ceil(size * ratio) });
    const c = canvas.getContext('2d'); c.scale(ratio, ratio); c.translate(size / 2, size / 2);
    draw(c);
    sprites.set(id, made = Object.assign(canvas, { size }));
  }
  return made;
}

const HULLS = {
  AIRCRAFT: 'M0-9c.9 0 1.300 1 1.300 2.500V-2.500L8.500 2v1.800L1.300 2V6l2.200 1.700V9L0 8l-3.500 1V7.700L-1.300 6V2L-8.500 3.800V2L-1.300-2.500V-6.500C-1.300-8-.9-9 0-9z',
  MILITARY_AIRCRAFT: 'M0-10L2-3l7 8v2L2.500 5.500 3.500 9H-3.500L-2.500 5.500-9 7V5l7-8z',
  VESSEL: 'M0-8C3-4.500 3.600-1 3.600 7.500h-7.200C-3.600-1-3-4.500 0-8z',
  SATELLITE: 'M-2.500-3h5v6h-5zM-9-2h5v4h-5zM4-2h5v4H4z',
  CAMERA: 'M-7-4.500h9v9h-9zM3-1.500l5-3v9L3 1.500z',
};
const TURNS = ['AIRCRAFT', 'MILITARY_AIRCRAFT', 'VESSEL'];

/** Assets are drawn in the chart's own ink. Colour stays reserved for event categories, and shape tells the kinds apart. */
export function assetSprite(layer, heading, sanctioned, ratio) {
  const step = TURNS.includes(layer) && heading != null ? Math.round(((heading % 360) + 360) % 360 / 10) % 36 : 0;
  return sprite(`a${layer}${step}${sanctioned ? '!' : ''}`, 30, ratio, c => {
    const t = chart();
    c.save(); c.rotate(step * Math.PI / 18);
    const path = new Path2D(HULLS[layer] || 'M0-4a4 4 0 1 0 .01 0z');
    c.lineJoin = 'round'; c.lineWidth = 3; c.strokeStyle = t.halo; c.stroke(path);
    c.fillStyle = layer === 'VESSEL' || layer === 'CAMERA' || layer === 'SATELLITE' ? t.ship : t.plane;
    if (layer === 'MILITARY_AIRCRAFT') { c.lineWidth = 1.6; c.strokeStyle = t.plane; c.fillStyle = t.halo; c.fill(path); c.stroke(path); } else c.fill(path);
    c.restore();
    if (sanctioned) {
      c.lineWidth = 4; c.strokeStyle = t.halo; c.beginPath(); c.rect(-12, -12, 24, 24); c.stroke();
      c.lineWidth = 2; c.strokeStyle = t.ink; c.stroke();
    }
  });
}

export const eventRadius = severity => 7 + 6 * (severity ?? 0.3);

/** Event marker: colour and glyph are the category, size is severity, the edge is confidence. */
export function eventSprite(event, ratio) {
  const r = Math.round(eventRadius(event.severity)), level = event.confidence.level, breaking = Boolean(event.breaking);
  return sprite(`e${event.category}${r}${level}${breaking}`, 2 * r + 14, ratio, c => {
    const t = chart(), colour = colourOf(event.category);
    if (breaking) { c.lineWidth = 1.5; c.strokeStyle = t.ink; c.beginPath(); c.arc(0, 0, r + 5, 0, 7); c.stroke(); }
    c.fillStyle = t.halo; c.beginPath(); c.arc(0, 0, r + 2.5, 0, 7); c.fill();
    c.fillStyle = colour; c.beginPath(); c.arc(0, 0, r, 0, 7); c.fill();
    c.lineWidth = 1.8; c.strokeStyle = t.ink; c.setLineDash({ HIGH: [], MEDIUM: [5, 3], LOW: [1.5, 3.5] }[level]);
    c.beginPath(); c.arc(0, 0, r + 1, 0, 7); c.stroke();
    drawGlyph(c, event.category, 0, 0, r * 1.3, inkOn(colour), colour);
  });
}

/** Several events in one place. The ring shows how they divide between categories. */
export function clusterSprite(counts, total, ratio) {
  const parts = Object.entries(counts).sort((a, b) => b[1] - a[1]), r = Math.min(22, 11 + Math.log2(total) * 1.7);
  return sprite(`c${total}${parts.join()}`, 2 * r + 10, ratio, c => {
    const t = chart(); let from = -Math.PI / 2;
    c.fillStyle = t.halo; c.beginPath(); c.arc(0, 0, r + 2, 0, 7); c.fill();
    c.lineWidth = 5;
    for (const [category, n] of parts) {
      const to = from + 2 * Math.PI * n / total, gap = parts.length > 1 ? 0.09 : 0;
      c.strokeStyle = colourOf(category); c.beginPath(); c.arc(0, 0, r - 2, from + gap, Math.max(from + gap + 0.05, to - gap)); c.stroke(); from = to;
    }
    label(c, String(total), t.ink);
  });
}

export function groupSprite(total, ratio) {
  const text = total > 999 ? `${(total / 1000).toFixed(1)}k` : String(total), w = 14 + text.length * 7;
  return sprite(`g${text}`, w + 8, ratio, c => {
    const t = chart();
    c.fillStyle = t.halo; c.strokeStyle = t.ship; c.lineWidth = 1.4; c.beginPath(); c.roundRect(-w / 2, -9, w, 18, 3); c.fill(); c.stroke();
    label(c, text, t.ink);
  });
}
function label(c, text, colour) {
  c.setLineDash([]); c.fillStyle = colour; c.font = '600 12px "Atkinson Next", sans-serif'; c.textAlign = 'center'; c.textBaseline = 'middle'; c.fillText(text, 0, 0.5);
}

export function chokepointSprite(ratio) {
  return sprite('k', 22, ratio, c => {
    const t = chart(); c.strokeStyle = t.halo; c.lineWidth = 5; c.lineCap = 'round'; const p = new Path2D('M-6-7c4 4 4 10 0 14M6-7c-4 4-4 10 0 14');
    c.stroke(p); c.strokeStyle = t.muted; c.lineWidth = 2; c.stroke(p);
  });
}
