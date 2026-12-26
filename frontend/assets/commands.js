/** The search field, which also runs commands, and the keyboard shortcuts. */
import { address, cancel, get } from './api.js';
import { byId, debounce, html, position, put, words } from './html.js';
import { data, eventVisible, set, state } from './store.js';
import { world } from './geo.js';
import { chip } from './style.js';
import { ASSET_NAMES, globeMap, PRESETS } from './globe_map.js';
import { open } from './inspector.js';

const PANELS = [['layers', 'Layers and filters'], ['events', 'Events'], ['news', 'News'], ['claims', 'Fact-checks'], ['watch', 'Watch'], ['sweeps', 'Sweeps'], ['sources', 'Sources'], ['saved', 'Saved']];
let commands = [], results = [], chosen = 0;

/** "48.85, 2.35" or "48.85N 2.35E" */
export function coordinates(text) {
  const m = text.trim().match(/^(-?\d{1,2}(?:\.\d+)?)\s*°?\s*([NS])?[\s,;]+(-?\d{1,3}(?:\.\d+)?)\s*°?\s*([EW])?$/i);
  if (!m) return null;
  const lat = +m[1] * (/s/i.test(m[2] || '') ? -1 : 1), lon = +m[3] * (/w/i.test(m[4] || '') ? -1 : 1);
  return Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? { lat, lon } : null;
}

function local(query) {
  const q = query.toLowerCase(), has = text => text.toLowerCase().includes(q), found = [], at = coordinates(query);
  if (at) found.push({ group: 'Position', title: position(at.lat, at.lon), run: () => { globeMap.select({ point: at }); globeMap.flyTo(at.lat, at.lon, 8); } });
  found.push(...commands.filter(c => !q || has(c.title)).slice(0, q ? 6 : 9).map(c => ({ group: 'Commands', ...c })));
  if (q.length > 1) {
    found.push(...[...globeMap.items.values()].filter(i => has(`${i.p.display_label} ${i.p.callsign_or_name} ${i.id}`)).slice(0, 5).map(i => ({ group: 'Tracked assets', title: i.p.display_label || i.id, note: ASSET_NAMES[i.layer], run: () => { globeMap.flyTo(i.lat, i.lon, 8); open({ type: 'asset', id: i.id }); } })));
    found.push(...data.events.filter(e => eventVisible(e) && has(`${e.title} ${e.place || ''}`)).slice(0, 5).map(e => ({ group: 'Events', title: e.title, mark: chip(e.category, false), run: () => { if (e.lat != null) globeMap.flyTo(e.lat, e.lon, 7); open({ type: 'event', id: e.event_id }); } })));
  }
  return found;
}

const remote = debounce(async query => {
  const [places, entities] = await Promise.all([
    get('places', address('/api/v1/intel/places', { q: query, limit: 8 })).catch(() => null), state.workspace ? get('entities', address('/api/search', { q: query, workspace_id: state.workspace, limit: 8 })).catch(() => null) : null,
  ]);
  if (byId('global-search-input').value.trim() !== query) return;
  const extra = (places?.places || []).map(p => ({ group: 'Places', title: p.name, note: p.detail, run: () => { if (p.type === 'region') { p.label = [p.lon, p.lat]; globeMap.flyToArea(world.byId.get(p.id) || p); open({ type: 'region', id: p.id }); } else { globeMap.select({ point: p }); globeMap.flyTo(p.lat, p.lon, 9); } } }));
  extra.push(...(entities?.results || []).filter(r => r.record_kind === 'ENTITY').slice(0, 5).map(r => ({ group: 'In the open case', title: r.title || 'Untitled', note: words(r.record_kind), run: () => open({ type: 'entity', id: r.record_id }) })));
  results = [...local(query), ...extra]; chosen = Math.min(chosen, Math.max(0, results.length - 1)); draw(query);
}, 180);

function draw(query) {
  const list = byId('search-results-list'), input = byId('global-search-input'); let group = '';
  put(list, results.length ? results.map((r, i) => { const head = r.group !== group && html`<li class="group" role="presentation">${r.group}</li>`; group = r.group; return html`${head}<li role="option" id="r${i}" data-index="${i}" aria-selected="${i === chosen}">${r.mark || ''}<span>${r.title}</span>${r.note && html`<span class="quiet">${r.note}</span>`}${r.keys && html`<kbd>${r.keys}</kbd>`}</li>`; })
    : html`<li class="empty">Nothing found for “${query}”.</li>`);
  input.setAttribute('aria-activedescendant', results.length ? `r${chosen}` : '');
  byId(`r${chosen}`)?.scrollIntoView({ block: 'nearest' });
}
function update() {
  const query = byId('global-search-input').value.trim();
  chosen = 0; results = local(query); byId('search-pop').classList.remove('hidden'); byId('global-search-input').setAttribute('aria-expanded', 'true'); draw(query);
  if (query.length > 1) remote(query); else { cancel('places'); cancel('entities'); }
}
function close() { byId('search-pop').classList.add('hidden'); byId('global-search-input').setAttribute('aria-expanded', 'false'); document.body.classList.remove('searching'); }
function run(i) { const r = results[i]; if (!r) return; const input = byId('global-search-input'); input.value = ''; input.blur(); close(); r.run(); }
export function openSearch() { document.body.classList.add('searching'); byId('global-search-input').focus(); byId('global-search-input').select(); }

export function initCommands(actions) {
  const go = (title, keys, act) => ({ title, keys, run: act });
  commands = [
    go('Switch between map and globe', 'G', actions.toggleMode), go('Play or pause the replay', 'Space', actions.togglePlay), go('Return to now', 'N', actions.toNow), go('Open the briefing', 'B', actions.briefing), go('Export', 'E', actions.exportData),
    go('Draw a watch zone', 'Z', actions.drawZone), go('Full screen', 'F', actions.fullscreen), go('Hide everything but the map', 'H', actions.focusMode), go('Switch between dark and light', 'T', actions.theme), go('World overview', 'O', actions.overview), go('Record an event', '', actions.reportEvent), go('Image analysis', '', actions.images),
    go('Settings', '', actions.settings), go('Show or hide sample data', '', actions.sample), go('Keyboard shortcuts', '?', actions.help), go('New watchlist', '', actions.watchlist), go('Bookmark this view', '', actions.bookmark),
    ...PANELS.map(([id, title], i) => go(`Open ${title.toLowerCase()}`, String(i + 1), () => actions.panel(id))), ...Object.keys(PRESETS).map(k => go(`Go to ${PRESETS[k][0]}`, '', () => globeMap.flyToPreset(k))),
  ];
  const input = byId('global-search-input');
  input.addEventListener('focus', update); input.addEventListener('input', update);
  input.addEventListener('blur', () => setTimeout(() => { if (document.activeElement !== input) close(); }, 120));
  input.addEventListener('keydown', e => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); chosen = (chosen + (e.key === 'ArrowDown' ? 1 : -1) + results.length) % (results.length || 1); draw(input.value.trim()); }
    else if (e.key === 'Enter') { e.preventDefault(); run(chosen); } else if (e.key === 'Escape') { input.value = ''; input.blur(); close(); }
  });
  byId('search-results-list').addEventListener('mousedown', e => { const row = e.target.closest('[data-index]'); if (row) { e.preventDefault(); run(+row.dataset.index); } });

  put(byId('shortcut-list'), html`${commands.filter(c => c.keys).map(c => html`<div><dt><kbd>${c.keys}</kbd></dt><dd>${c.title}</dd></div>`)}<div><dt><kbd>Ctrl K</kbd> <kbd>/</kbd></dt><dd>Search and commands</dd></div><div><dt><kbd>[</kbd> <kbd>]</kbd></dt><dd>Show or hide the left or right panel</dd></div><div><dt><kbd>+</kbd> <kbd>-</kbd></dt><dd>Zoom</dd></div><div><dt><kbd>Esc</kbd></dt><dd>Close or stop drawing</dd></div>`);
  document.addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); openSearch(); return; }
    if (e.ctrlKey || e.metaKey || e.altKey || document.querySelector('dialog[open]') || e.target.closest('input:not([type=checkbox]):not([type=range]), select, textarea')) return;
    if (e.key === ' ' && e.target.closest('button, a, summary, input')) return;
    const command = commands.find(c => c.keys && (c.keys === 'Space' ? e.key === ' ' : c.keys.toLowerCase() === e.key.toLowerCase()));
    const other = { '/': openSearch, '[': () => set({ layout: { leftOpen: !state.layout.leftOpen } }), ']': () => set({ layout: { rightOpen: !state.layout.rightOpen } }), '+': () => globeMap.zoomBy(1), '-': () => globeMap.zoomBy(-1), Escape: actions.escape }[e.key];
    const act = command?.run || other;
    if (act) { e.preventDefault(); act(); }
  });
}
