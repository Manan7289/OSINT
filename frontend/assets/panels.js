/** The panels on the left: layers and filters, events, news, claims, watchlists, sources and saved items. */
import { get, intel, send } from './api.js';
import { ago, byId, debounce, html, link, plural, put, when, words } from './html.js';
import { data, eventVisible, filtersActive, nothingCovered, onChange, resetFilters, set, snapshot, restore, state } from './store.js';
import { world } from './geo.js';
import { BANDS, chip, labelOf } from './style.js';
import { ASSET_NAMES, globeMap } from './globe_map.js';
import { claimRow, currentView, eventRow, open, stateMark, storyRow, VERDICTS } from './inspector.js';
import { ask, confirmAction } from './dialogs.js';

let notify = () => {};
const PAGE = 60;
const shownRows = { events: PAGE, news: PAGE, claims: PAGE };
const newsFilter = { q: '', kind: 'NEWS' }, claimFilter = { q: '', verdict: '' };

/* ---------------------------------------------------------------- layers and filters */

const toggle = (path, label, extra = '') => html`<label class="check"><input type="checkbox" data-bind="${path}"><span>${label}</span>${extra}</label>`;
const slider = (path, label, attrs) => html`<label class="slider"><span>${label}<output data-value="${path}"></output></span><input type="range" aria-label="${label}" data-bind="${path}" ${Object.entries(attrs).map(([k, v]) => html`${k}="${v}" `)}></label>`;
const select = (path, label, options) => html`<label class="select"><span>${label}</span><select data-bind="${path}">${options.map(([v, t]) => html`<option value="${v}">${t}</option>`)}</select></label>`;
const FORMAT = {
  'filters.minSeverity': v => (+v ? `${(+v).toFixed(2)} or more` : 'Any'), 'filters.maxAltitudeFt': v => (+v >= 60000 ? 'Any' : `${(+v).toLocaleString('en-GB')} ft`), 'filters.minSpeedKts': v => (+v ? `${v} kn` : 'Any'),
};

function layersPanel() {
  put(byId('panel-layers-body'), html`
    <fieldset><legend>Categories</legend><ul class="layer-rows">${Object.entries(data.categories).filter(([, c]) => c.enabled !== false).map(([k, c]) => html`<li><label class="check" title="${c.description}"><input type="checkbox" data-category="${k}">${chip(k, false)}<span>${c.label}</span><span class="count" data-count="${k}"></span></label></li>`)}</ul>
      <button type="button" class="link" id="only-none">Show all or none</button></fieldset>
    <fieldset><legend>Map layers</legend>${toggle('overlays.regions', 'Activity circles')}${slider('opacity.regions', 'Circle strength', { min: 0.2, max: 1, step: 0.05 })}${toggle('overlays.events', 'Event markers')}${slider('opacity.events', 'Marker strength', { min: 0.2, max: 1, step: 0.05 })}
      ${toggle('overlays.heat', 'Event density')}${toggle('overlays.chokepoints', 'Sea passages')}${toggle('overlays.geofences', 'Watch zones')}${toggle('overlays.labels', 'Names')}
      ${data.districts?.length ? toggle('overlays.districts', 'District borders', html`<span class="count">${data.districts.join(', ')}</span>`) : ''}</fieldset>
    <fieldset><legend>Tracked assets</legend>${Object.entries(ASSET_NAMES).map(([k, name]) => toggle(`layers.${k}`, name, html`<span class="count" data-asset-count="${k}"></span>`))}${toggle('layers.GPS_JAMMING', 'GPS interference zones', html`<span class="count" data-asset-count="GPS_JAMMING"></span>`)}
      ${slider('opacity.assets', 'Asset strength', { min: 0.2, max: 1, step: 0.05 })}${toggle('overlays.grouping', 'Group when far away')}<p class="quiet" id="asset-state"></p></fieldset>
    <fieldset><legend>Filters</legend>${slider('filters.minSeverity', 'Lowest severity', { min: 0, max: 0.9, step: 0.05 })}
      ${select('filters.confidence', 'Lowest confidence', [['LOW', 'Low'], ['MEDIUM', 'Medium'], ['HIGH', 'High']])}${select('filters.violence', 'Character', [['ANY', 'Any'], ['NONE_REPORTED', 'Peaceful only'], ['REPORTED', 'Violence reported'], ['UNKNOWN', 'Not stated']])}${toggle('filters.breaking', 'Breaking only')}
      ${select('filters.assets', 'Assets', [['ALL', 'All'], ['MILITARY', 'Military'], ['SANCTIONED', 'Matching a sanctions record'], ['AIR', 'Aircraft only'], ['SEA', 'Ships only']])}
      ${slider('filters.maxAltitudeFt', 'Highest altitude', { min: 0, max: 60000, step: 1000 })}${slider('filters.minSpeedKts', 'Lowest speed', { min: 0, max: 1000, step: 25 })}<button type="button" id="reset-filters">Reset filters</button></fieldset>`);
  syncControls();
}

const read = path => path.split('.').reduce((o, k) => o?.[k], state);
export function syncControls() {
  for (const input of document.querySelectorAll('[data-bind]')) {
    const value = read(input.dataset.bind);
    if (input.type === 'checkbox') input.checked = Boolean(value); else if (document.activeElement !== input || input.type !== 'search') input.value = value;
    const output = input.parentElement.querySelector(`[data-value="${input.dataset.bind}"]`);
    if (output) output.textContent = (FORMAT[input.dataset.bind] || (v => `${Math.round(v * 100)}%`))(value);
  }
  document.querySelectorAll('[data-category]').forEach(i => { i.checked = !state.hidden[i.dataset.category]; });
}

function counts() {
  const by = {}; for (const e of data.events) by[e.category] = (by[e.category] || 0) + 1;
  document.querySelectorAll('[data-count]').forEach(el => {
    const c = el.dataset.count, none = data.coverage[c]?.status === 'NONE';
    const n = c === 'MISINFORMATION' ? [...data.regions.values()].filter(r => r.categories.some(x => x.category === c)).length : by[c] || 0;
    el.textContent = n || !none ? n.toLocaleString('en-GB') : 'No source'; el.title = n || !none ? '' : data.coverage[c].note;
  });
  const assets = {}, states = new Set();
  for (const i of globeMap.items.values()) { assets[i.layer] = (assets[i.layer] || 0) + 1; states.add(i.p.telemetry_status); }
  assets.GPS_JAMMING = data.areas.length;
  document.querySelectorAll('[data-asset-count]').forEach(el => { el.textContent = (assets[el.dataset.assetCount] || 0).toLocaleString('en-GB'); });
  const note = byId('asset-state');
  if (note) note.textContent = globeMap.assetError || (!globeMap.items.size ? (state.at ? 'No positions are stored for this moment.' : 'No recent positions. The Sources and Sweeps panels show which feeds work.')
    : state.at ? 'Positions reported in the 30 minutes before the replayed moment.' : globeMap.layersData.truncated ? 'Only the newest 20,000 positions are shown.' : states.has('LIVE') ? 'Live positions, moved on between reports along the last heading.' : 'Last known positions. None is live.');
}

/* ---------------------------------------------------------------- legend */

export function legend() {
  const swatch = (a, texture) => html`<span class="swatch ${texture || ''}" style="--a:${a}"></span>`;
  put(byId('legend-body'), html`
    ${nothingCovered() && html`<p><strong>No source has been read for the chosen categories.</strong> The grey dots mean unknown, not calm.</p>`}
    <ul class="legend-categories">${Object.keys(data.categories).filter(c => !state.hidden[c] && data.categories[c].enabled !== false).map(c => html`<li>${chip(c, false)}${labelOf(c)}</li>`)}<li><span class="chip" style="background:#7d8590"></span>Outdated or not covered</li></ul>
    <dl><div><dt>Strength is activity</dt><dd>${BANDS.map(([, a, name]) => html`<span>${swatch(a)}${name}</span>`)}</dd></div>
    <div><dt>Texture is confidence</dt><dd><span>${swatch(0.7)}High</span><span>${swatch(0.7, 'lines')}Medium</span><span>${swatch(0.7, 'dots')}Low</span></dd></div>
    <div><dt>Marker edge is confidence, size is severity</dt><dd><span><i class="edge high"></i>High</span><span><i class="edge medium"></i>Medium</span><span><i class="edge low"></i>Low</span><span><i class="edge ring"></i>Breaking</span></dd></div></dl>
    <p class="quiet">A single event is a point. Where several lie close together, a circle encloses them, never smaller than can be seen. Its fill is the most active category and its inner ring the second. Boundaries show who holds an area in practice, as Natural Earth records it, not who has a claim to it. A badge at a name marks reports that name the area but no place in it. ${data.summary.unplaced ? `${plural(data.summary.unplaced, 'event')} at sea or without a known country count for no area.` : ''}</p>`);
}

/* ---------------------------------------------------------------- events */

function eventsPanel() {
  const order = byId('event-order').value, list = data.events.filter(eventVisible);
  list.sort(order === 'severity' ? (a, b) => b.severity - a.severity : order === 'confidence' ? (a, b) => b.confidence.score - a.confidence.score : (a, b) => b.event_time.localeCompare(a.event_time));
  byId('event-count').textContent = list.length === data.events.length ? plural(list.length, 'event') : `${list.length.toLocaleString('en-GB')} of ${plural(data.events.length, 'event')}`;
  const held = data.leads?.total || 0;
  put(byId('event-leads'), held > 0 && html`${plural(held, 'machine-read report')} left out, because no headline and no other source supports ${held === 1 ? 'it' : 'them'}. <button type="button" class="link" data-act="leads">Look at ${held === 1 ? 'it' : 'them'}</button>`);
  put(byId('event-list'), list.length ? html`${list.slice(0, shownRows.events).map(eventRow)}${list.length > shownRows.events && html`<li><button type="button" data-more="events">Show more</button></li>`}`
    : html`<li class="empty">${data.events.length ? html`No event passes the filters. <button type="button" class="link" data-reset>Reset filters</button>` : data.loading ? 'Loading…' : 'No events are stored for this period.'}</li>`);
}

/* ---------------------------------------------------------------- news and claims */

async function newsPanel() {
  const area = currentView()?.type === 'region' ? currentView().id : '', local = byId('news-local'); local.disabled = !area;
  byId('news-local-name').textContent = area ? `Only ${world.byId.get(area)?.name || area}` : 'Only the selected area';
  try {
    const r = await get('stories', intel('/stories', { hours: state.hours, q: newsFilter.q, kind: newsFilter.kind, region: local.checked && area ? area : undefined, limit: 200 }));
    if (!r) return;
    put(byId('news-list'), r.stories.length ? html`${r.stories.slice(0, shownRows.news).map(storyRow)}${r.stories.length > shownRows.news && html`<li><button type="button" data-more="news">Show more</button></li>`}` : html`<li class="empty">No reports are stored for this choice. ${data.summary.working ? '' : 'The Sources panel shows why feeds are not read.'}</li>`);
  } catch (error) { put(byId('news-list'), html`<li class="empty">${error.message}</li>`); }
}
async function claimsPanel() {
  try {
    const r = await get('claims', intel('/claims', { q: claimFilter.q, verdict: claimFilter.verdict, limit: 300 }));
    if (!r) return;
    put(byId('claim-list'), r.claims.length ? html`${r.claims.slice(0, shownRows.claims).map(claimRow)}${r.claims.length > shownRows.claims && html`<li><button type="button" data-more="claims">Show more</button></li>`}`
      : html`<li class="empty">No fact-checked claims are stored. They come from the Google Fact Check Tools source, which needs a free key, or from a ClaimReview file.</li>`);
  } catch (error) { put(byId('claim-list'), html`<li class="empty">${error.message}</li>`); }
}

/* ---------------------------------------------------------------- watchlists */

let watchlists = [];
export async function loadWatch() {
  try {
    const [lists, notes] = await Promise.all([get('watchlists', '/api/v1/intel/watchlists'), get('notifications', '/api/v1/intel/notifications?limit=100')]);
    if (!lists || !notes) return;
    watchlists = lists.watchlists;
    const bell = byId('unread'); bell.textContent = notes.unread || ''; bell.classList.toggle('hidden', !notes.unread);
    byId('btn-bell').setAttribute('aria-label', notes.unread ? `Alerts, ${notes.unread} unread` : 'Alerts');
    put(byId('alert-list'), notes.notifications.length ? notes.notifications.slice(0, 40).map(n => html`<li><button type="button" class="row ${n.read_at ? '' : 'unread'}" data-act="event" data-id="${n.event_id}">${chip(n.category)}<span class="row-main"><span class="row-title">${n.title}</span><span class="quiet">${n.watchlist}, ${ago(n.created_at)}</span></span></button></li>`) : html`<li class="empty">No alerts yet. A watchlist sends one when a new event matches it.</li>`);
    byId('mark-read').disabled = !notes.unread;
    put(byId('watchlist-list'), watchlists.length ? watchlists.map(w => html`<li class="item"><label class="check"><input type="checkbox" data-watch="${w.watchlist_id}" ${w.enabled && 'checked'}><span>${w.name}</span></label><div class="quiet">${describe(w)}</div><div class="item-actions"><button type="button" class="link" data-edit-watch="${w.watchlist_id}">Edit</button><button type="button" class="link" data-delete-watch="${w.watchlist_id}">Delete</button></div></li>`) : html`<li class="empty">No watchlists yet.</li>`);
  } catch (error) { put(byId('watchlist-list'), html`<li class="empty">${error.message}</li>`); }
}
const describe = w => [w.regions?.map(r => world.byId.get(r)?.name || r).join(', ') || (w.area ? `Within ${w.area.radius_km} km of ${w.area.lat.toFixed(1)}, ${w.area.lon.toFixed(1)}` : 'Everywhere'), w.categories?.length ? w.categories.map(labelOf).join(', ') : 'All categories',
  w.min_severity ? `severity ${w.min_severity} or more` : '', w.min_confidence !== 'LOW' ? `${words(w.min_confidence).toLowerCase()} confidence or better` : '', w.keywords?.length ? `words: ${w.keywords.join(', ')}` : '', w.channels?.length ? `also sent to ${w.channels.map(words).join(' and ')}` : ''].filter(Boolean).join('. ');

export async function editWatchlist(existing, region) {
  const w = existing || { name: region ? world.byId.get(region)?.name || region : '', regions: region ? [region] : [], categories: [], min_severity: 0, min_confidence: 'LOW', keywords: [], channels: [], enabled: true };
  const named = (w.regions || []).map(r => world.byId.get(r)?.name || r).join(', ');
  const v = await ask({
    title: existing ? 'Edit watchlist' : 'New watchlist', submit: 'Save watchlist',
    fields: [{ name: 'name', label: 'Name', value: w.name, required: true }, { name: 'regions', label: 'Countries, separated by commas', value: named, hint: 'Leave empty to watch everywhere.', list: 'area-names' },
      { name: 'categories', label: 'Categories', type: 'checks', options: Object.keys(data.categories).filter(c => c !== 'MISINFORMATION').map(c => [c, labelOf(c)]), value: w.categories, hint: 'None ticked means all.' },
      { name: 'min_severity', label: 'Lowest severity, 0 to 1', type: 'number', min: 0, max: 1, step: 0.05, value: w.min_severity }, { name: 'min_confidence', label: 'Lowest confidence', type: 'select', options: [['LOW', 'Low'], ['MEDIUM', 'Medium'], ['HIGH', 'High']], value: w.min_confidence },
      { name: 'keywords', label: 'Words in the title, separated by commas', value: (w.keywords || []).join(', ') }, { name: 'channels', label: 'Also send to', type: 'checks', options: [['TELEGRAM', 'Telegram'], ['DISCORD', 'Discord']], value: w.channels, hint: 'Needs the keys described in .env.example. The alert then leaves this computer.' }],
    async save(v) {
      const codes = v.regions.split(',').map(s => s.trim()).filter(Boolean).map(regionCode), wrong = codes.find(c => !c.id);
      if (wrong) throw new Error(`“${wrong.name}” is not a known area.`);
      const body = { name: v.name, enabled: w.enabled, regions: codes.map(c => c.id), categories: v.categories, area: w.area || null, min_severity: +v.min_severity, min_confidence: v.min_confidence, keywords: v.keywords.split(',').map(s => s.trim()).filter(Boolean), channels: v.channels };
      await send(existing ? 'PUT' : 'POST', `/api/v1/intel/watchlists${existing ? `/${existing.watchlist_id}` : ''}`, body);
    },
  });
  if (v) { notify('Watchlist saved.'); loadWatch(); }
}
export function regionCode(name) {
  const text = name.trim().toLowerCase(), found = [...world.byId.values()].find(r => r.name.toLowerCase() === text || r.id.toLowerCase() === text);
  return { name, id: found?.id };
}

/* ---------------------------------------------------------------- sources */

const HEALTH = { OK: 'Working', DEGRADED: 'Last read failed', FAILING: 'Failing', STALE: 'Late', WAITING: 'Not read yet', OFFLINE: 'Offline mode', NOT_CONFIGURED: 'Needs a key', MANUAL: 'Filled by hand' };
export async function sourcesPanel() {
  try {
    const r = await get('sources', intel('/sources', { hours: state.hours, at: undefined }));
    if (!r) return;
    data.sources = r.sources;
    const groups = [['EVENTS', 'Events'], ['NEWS', 'News feeds'], ['CLAIMS', 'Fact-checks'], ['DERIVED', 'Worked out here'], ['MANUAL', 'Added here']];
    put(byId('source-list'), html`${state.dataset === 'sample' && html`<p class="notice">The state of the sources is part of the sample. It is invented too.</p>`}<p>${r.sources_working} of ${r.sources_total} event sources work. ${r.newest_data ? `Newest data: ${when(r.newest_data)}.` : 'No data has been read yet.'}</p>${groups.map(([kind, title]) => { const list = r.sources.filter(s => (groups.some(g => g[0] === s.kind) ? s.kind : 'EVENTS') === kind); return list.length > 0 && html`<h3>${title}</h3><ul class="sources">${list.map(source)}</ul>`; })}`);
  } catch (error) { put(byId('source-list'), html`<p class="empty">${error.message}</p>`); }
}
const source = s => html`<li><details><summary><span class="health ${s.health.toLowerCase()}"></span><span class="row-main"><span class="row-title">${s.name}</span><span class="quiet">${HEALTH[s.health] || words(s.health)}${s.last_success ? `, last read ${ago(s.last_success)}` : ''}</span></span>${s.categories.map(c => chip(c))}</summary>
  ${s.message && html`<p class="notice">${s.message}</p>`}${s.missing.length > 0 && html`<p>Set ${s.missing.map((m, i) => html`${i > 0 && ', '}<code>${m}</code>`)} in the <code>.env</code> file and restart. <code>.env.example</code> says where to get it.</p>`}<p>${s.coverage}</p>
  <dl class="facts"><div><dt>Data</dt><dd>${stateMark(s.data_state)}</dd></div><div><dt>Grade</dt><dd>${s.reliability}. <span class="quiet">${data.reliability?.[s.reliability] || ''}</span></dd></div>${s.records != null && html`<div><dt>Last read</dt><dd>${plural(s.records, 'record')}${s.rejected ? `, ${s.rejected} rejected` : ''}, ${s.duration_ms} ms</dd></div>`}${s.runs_24h > 0 && html`<div><dt>Last 24 h</dt><dd>${s.ok_24h} of ${s.runs_24h} reads succeeded</dd></div>`}${s.next_run && html`<div><dt>Next read</dt><dd>${when(s.next_run)}</dd></div>`}<div><dt>Licence</dt><dd>${s.licence}</dd></div></dl>
  <p>${s.homepage && link(s.homepage, 'About this source')} ${s.kind !== 'MANUAL' && state.dataset === 'live' && html`<button type="button" data-refresh="${s.id}" ${['OFFLINE', 'NOT_CONFIGURED'].includes(s.health) && 'disabled'}>Read now</button>`}</p></details></li>`;

/* ---------------------------------------------------------------- saved items */

const KINDS = { BOOKMARK: 'Bookmarks', SEARCH: 'Searches', LAYOUT: 'Layouts', ANNOTATION: 'Notes' };
let saved = [];
export async function savedPanel() {
  try {
    const r = await get('saved', '/api/v1/intel/saved'); if (!r) return;
    saved = r.items;
    put(byId('saved-list'), Object.entries(KINDS).map(([kind, title]) => { const list = saved.filter(i => i.kind === kind); return html`<h3>${title}</h3>${list.length ? html`<ul class="plain">${list.map(i => html`<li class="item"><button type="button" class="link" data-open-saved="${i.item_id}">${i.name}</button>${i.payload.text && html`<div>${i.payload.text}</div>`}<div class="quiet">${when(i.updated_at)}</div><div class="item-actions"><button type="button" class="link" data-delete-saved="${i.item_id}">Delete</button></div></li>`)}</ul>` : html`<p class="empty">${{ BOOKMARK: 'Bookmark a place to come back to it.', SEARCH: 'Set filters, then save them here.', LAYOUT: 'Save layers, filters and position together.', ANNOTATION: 'Open an area or event and choose Add note.' }[kind]}</p>`}`; }));
  } catch (error) { put(byId('saved-list'), html`<p class="empty">${error.message}</p>`); }
}
export async function saveItem(kind) {
  const v = await ask({ title: { BOOKMARK: 'Bookmark this view', SEARCH: 'Save these filters', LAYOUT: 'Save this layout' }[kind], submit: 'Save', fields: [{ name: 'name', label: 'Name', required: true }],
    save: v => { const all = snapshot(), view = currentView(); return send('POST', '/api/v1/intel/saved', { kind, name: v.name, payload: kind === 'BOOKMARK' ? { view: all.view, open: view && { type: view.type, id: view.id, other: view.other } } : kind === 'SEARCH' ? { filters: all.filters, hidden: all.hidden, hours: all.hours } : all }); } });
  if (v) { notify('Saved.'); openPanel('saved'); savedPanel(); }
}
export async function addNote(id, title) {
  const v = await ask({ title: `Note on ${title}`, submit: 'Save note', fields: [{ name: 'text', label: 'Note', type: 'textarea', required: true }], save: v => send('POST', '/api/v1/intel/saved', { kind: 'ANNOTATION', name: title, payload: { text: v.text, id, type: currentView()?.type, dataset: state.dataset } }) });
  if (v) { notify('Note saved. You find it under Saved.'); if (state.panel === 'saved') savedPanel(); }
}
function openSaved(item) {
  const p = item.payload;
  if (item.kind === 'BOOKMARK') { globeMap.flyTo(p.view.lat, p.view.lon, p.view.zoom); if (p.open?.type) open(p.open); }
  else if (item.kind === 'ANNOTATION') open({ type: p.type, id: p.id });
  else { restore(p); if (p.view) globeMap.flyTo(p.view.lat, p.view.lon, p.view.zoom); if (p.mode && p.mode !== globeMap.currentMode) globeMap.switchMode(p.mode); notify(`${item.name} opened.`); }
}

/* ---------------------------------------------------------------- frame */

const PANELS = { layers: counts, events: eventsPanel, news: newsPanel, claims: claimsPanel, watch: loadWatch, sweeps: () => {}, sources: sourcesPanel, saved: savedPanel };
export function openPanel(name, { toggleOpen = false } = {}) {
  // In small windows the panel lies over the map and starts closed
  const isOpen = state.layout.leftOpen && (innerWidth > 1100 || byId('zone-2-hud').classList.contains('open'));
  if (toggleOpen && state.panel === name && isOpen) { byId('zone-2-hud').classList.remove('open'); set({ layout: { leftOpen: innerWidth <= 1100 } }); showPanel(); return; }
  set({ panel: name, layout: { leftOpen: true } });
  byId('zone-2-hud').classList.add('open');
  if (innerWidth <= 760) byId('zone-4-hud').classList.remove('open');
  showPanel();
}
function showPanel() {
  document.querySelectorAll('[data-panel]').forEach(b => { const on = b.dataset.panel === state.panel && state.layout.leftOpen && (innerWidth > 1100 || byId('zone-2-hud').classList.contains('open')); b.classList.toggle('active', on); b.setAttribute('aria-pressed', on); });
  document.querySelectorAll('.panel').forEach(p => p.classList.toggle('hidden', p.id !== `panel-${state.panel}`));
  PANELS[state.panel]();
}

export function initPanels(tools) {
  notify = tools.notify;
  document.querySelectorAll('[data-panel]').forEach(b => b.addEventListener('click', () => openPanel(b.dataset.panel, { toggleOpen: true })));
  const bind = e => {
    const { bind: path } = e.target.dataset;
    if (path) { const [group, key] = path.split('.'), value = e.target.type === 'checkbox' ? e.target.checked : e.target.type === 'range' ? +e.target.value : e.target.value; set({ [group]: { [key]: value } }); }
    if (e.target.dataset.category) set({ hidden: { [e.target.dataset.category]: !e.target.checked } });
  };
  document.addEventListener('input', bind);
  const panel = byId('zone-2-hud');
  panel.addEventListener('change', async e => {
    const d = e.target.dataset;
    if (d.watch) { const w = watchlists.find(x => x.watchlist_id === d.watch), { watchlist_id: id, unread, created_at: made, ...rest } = w; try { await send('PUT', `/api/v1/intel/watchlists/${id}`, { ...rest, enabled: e.target.checked }); } catch (error) { notify(error.message, 'error'); } loadWatch(); }
  });
  panel.addEventListener('click', async e => {
    const t = e.target.closest('button'); if (!t) return;
    const d = t.dataset;
    try {
      if (d.more) { shownRows[d.more] += 100; PANELS[state.panel](); }
      if (d.reset !== undefined || t.id === 'reset-filters') resetFilters();
      if (t.id === 'only-none') { const any = Object.keys(data.categories).some(c => !state.hidden[c]); set({ hidden: Object.fromEntries(Object.keys(data.categories).map(c => [c, any])) }); }
      if (d.refresh) { t.disabled = true; t.textContent = 'Reading…'; const r = await send('POST', `/api/v1/intel/sources/${encodeURIComponent(d.refresh)}/refresh`); notify(r.status === 'OK' ? `${plural(r.records, 'record')} read, ${r.created} new.` : r.message || { RUNNING: 'This source is being read already.' }[r.status] || 'This source cannot be read now.', r.status === 'ERROR' ? 'error' : 'info'); sourcesPanel(); }
      if (d.editWatch) editWatchlist(watchlists.find(w => w.watchlist_id === d.editWatch));
      if (d.deleteWatch && await confirmAction('Delete this watchlist and its alerts?', 'Delete watchlist')) { await send('DELETE', `/api/v1/intel/watchlists/${d.deleteWatch}`); loadWatch(); }
      if (t.id === 'new-watchlist') editWatchlist();
      if (t.id === 'mark-read') { await send('POST', '/api/v1/intel/notifications/read', {}); loadWatch(); }
      if (d.save) saveItem(d.save);
      if (d.openSaved) openSaved(saved.find(i => i.item_id === d.openSaved));
      if (d.deleteSaved && await confirmAction('Delete this saved item?', 'Delete')) { await send('DELETE', `/api/v1/intel/saved/${d.deleteSaved}`); savedPanel(); }
    } catch (error) { notify(error.message, 'error'); if (d.refresh) sourcesPanel(); }
  });
  byId('event-order').addEventListener('change', eventsPanel);
  const typed = (id, target, key, run) => byId(id).addEventListener('input', debounce(e => { target[key] = e.target.value; run(); }, 250));
  typed('news-search', newsFilter, 'q', newsPanel); typed('claim-search', claimFilter, 'q', claimsPanel);
  byId('news-kind').addEventListener('change', e => { newsFilter.kind = e.target.value; newsPanel(); }); byId('news-local').addEventListener('change', newsPanel);
  put(byId('claim-verdict'), html`<option value="">Every verdict</option>${Object.entries(VERDICTS).map(([v, t]) => html`<option value="${v}">${t}</option>`)}`);
  byId('claim-verdict').addEventListener('change', e => { claimFilter.verdict = e.target.value; claimsPanel(); });
  byId('legend').addEventListener('toggle', () => { try { localStorage.setItem('localosint.legend', byId('legend').open); } catch { /* private mode */ } });
  byId('legend').open = (localStorage.getItem('localosint.legend') ?? String(innerWidth > 1700)) === 'true' && innerWidth > 900;

  onChange(keys => {
    const has = (...names) => names.some(n => keys.has(n));
    if (has('categories')) layersPanel();
    if (has('filters', 'hidden', 'overlays', 'layers', 'opacity')) syncControls();
    if (has('categories', 'hidden', 'coverage', 'theme', 'summary')) legend();
    if (has('visible', 'coverage', 'assets', 'assetError', 'categories')) counts();
    if (has('panel', 'layout')) showPanel();
    else if (state.panel === 'events' && has('visible', 'loading')) eventsPanel();
    else if (['news', 'claims'].includes(state.panel) && has('hours', 'at', 'dataset', 'inspected')) PANELS[state.panel]();
    else if (state.panel === 'sources' && has('summary', 'dataset', 'offline')) sourcesPanel();
    if (has('filters')) byId('filter-note').classList.toggle('hidden', !filtersActive());
  });
  byId('filter-note').classList.toggle('hidden', !filtersActive());
  byId('filter-note').addEventListener('click', resetFilters);
  showPanel(); loadWatch();
}
