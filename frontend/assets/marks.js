/** Markers. The map and the globe draw them with this one function, so both group, fade and size them alike. */
import { data, state } from './store.js';
import { assetSprite, chart, chokepointSprite, clusterSprite, eventSprite, groupSprite } from './style.js';

const GROUP_BELOW = 8;       // zoom from which assets are always drawn one by one

/** Collects items that would overlap at this scale. Cells are fixed to the ground, so groups do not change while panning. */
export function cluster(items, scale, cell, least) {
  const size = cell / scale, cells = new Map(), singles = [], groups = [];
  for (const item of items) {
    const key = Math.floor(item.x / size) * 1e6 + Math.floor(item.y / size), found = cells.get(key);
    if (found) found.push(item); else cells.set(key, [item]);
  }
  for (const members of cells.values()) {
    if (members.length < least) { singles.push(...members); continue; }
    let x = 0, y = 0, lat = 0, lon = 0;
    for (const m of members) { x += m.x; y += m.y; lat += m.lat; lon += m.lon; }
    const n = members.length;
    groups.push({ x: x / n, y: y / n, lat: lat / n, lon: lon / n, items: members });
  }
  return { singles, groups };
}

/** Joins groups and items whose marks would still cover each other, the largest first, so every number stays readable. */
export function separate({ singles, groups }, scale, distance) {
  const reach = distance / scale, cells = new Map(), kept = [];
  const all = [...groups.sort((a, b) => b.items.length - a.items.length), ...singles.map(item => ({ x: item.x, y: item.y, lat: item.lat, lon: item.lon, items: [item] }))];
  for (const g of all) {
    const cx = Math.floor(g.x / reach), cy = Math.floor(g.y / reach); let near = null;
    for (let i = -1; i <= 1 && !near; i++) for (let j = -1; j <= 1 && !near; j++) near = cells.get((cx + i) * 1e6 + cy + j)?.find(k => Math.hypot(k.x - g.x, k.y - g.y) < reach);
    if (near) { near.items = near.items.concat(g.items); continue; }
    const cell = cx * 1e6 + cy, found = cells.get(cell);
    if (found) found.push(g); else cells.set(cell, [g]);
    kept.push(g);
  }
  return { singles: kept.filter(g => g.items.length === 1).map(g => g.items[0]), groups: kept.filter(g => g.items.length > 1) };
}

/** Grouping again is only needed when the items or the scale changed. */
const kept = {};
function grouped(name, items, scale, cell, least, distance) {
  const last = kept[name];
  if (last && last.items === items && last.scale === scale && performance.now() - last.at < 5000) return last.result;
  const found = cluster(items, scale, cell, least);
  return (kept[name] = { items, scale, at: performance.now(), result: distance ? separate(found, scale, distance) : found }).result;
}

/** Draws every marker and returns where they are, the topmost last. `view.at` gives the position of an item, or null if it is out of sight. */
export function paintMarks(c, view, scene) {
  const hits = [], { ratio } = view, scale = view.groupScale || view.scale;
  const stamp = (item, image, r, hit) => {
    const half = image.size / 2;
    for (const copy of view.copies) {
      const at = view.at(item, copy);
      if (!at || at[0] < -half || at[1] < -half || at[0] > view.w + half || at[1] > view.h + half) continue;
      c.drawImage(image, at[0] - half, at[1] - half, image.size, image.size);
      hits.push({ x: at[0], y: at[1], r, lat: item.lat, lng: item.lon, ...hit });
    }
  };
  if (state.overlays.chokepoints) for (const k of data.chokepoints) stamp(k, chokepointSprite(ratio), 11, { type: 'chokepoint', record: k });

  c.globalAlpha = state.opacity.assets;
  const grouping = state.overlays.grouping && view.zoom < GROUP_BELOW, assets = grouping ? grouped('assets', scene.assets, scale, 64, 4) : { singles: scene.assets, groups: [] };
  for (const item of assets.singles) stamp(item, assetSprite(item.layer, item.p.heading, item.p.is_sanctioned, ratio), 11, { type: 'asset', record: item.p });
  for (const g of assets.groups) stamp(g, groupSprite(g.items.length, ratio), 14, { type: 'assets', records: g.items });

  if (state.overlays.events) {
    const events = grouped('events', scene.eventItems, scale, 36, 2, 34);
    for (const g of events.groups) {
      const counts = {}; for (const i of g.items) counts[i.e.category] = (counts[i.e.category] || 0) + 1;
      c.globalAlpha = state.opacity.events; stamp(g, clusterSprite(counts, g.items.length, ratio), 17, { type: 'events', records: g.items.map(i => i.e) });
    }
    for (const item of events.singles) {
      c.globalAlpha = state.opacity.events * Math.max(0.55, item.e.freshness.decay);
      const image = eventSprite(item.e, ratio); stamp(item, image, image.size / 2 - 5, { type: 'event', record: item.e });
    }
  }
  c.globalAlpha = 1;
  if (scene.focus) for (const copy of view.copies) {
    const at = view.at(scene.focus, copy), t = chart(); if (!at) continue;
    for (const [colour, width] of [[t.halo, 5], [t.ink, 2]]) {
      c.strokeStyle = colour; c.lineWidth = width; c.beginPath();
      for (const [dx, dy] of [[1, 1], [-1, 1], [-1, -1], [1, -1]]) { c.moveTo(at[0] + dx * 19, at[1] + dy * 11); c.lineTo(at[0] + dx * 19, at[1] + dy * 19); c.lineTo(at[0] + dx * 11, at[1] + dy * 19); }
      c.stroke();
    }
  }
  return hits;
}

export function markAt(hits, x, y) {
  for (let i = hits.length - 1; i >= 0; i--) if (Math.hypot(hits[i].x - x, hits[i].y - y) <= hits[i].r + 2) return hits[i];
  return null;
}
