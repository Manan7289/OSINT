/** Dialogs: forms, the briefing, exports, settings, and recording events and evidence by hand. */
import { address, get, intel, send } from './api.js';
import { byId, day, html, plural, put, renderMarkdown, when } from './html.js';
import { announce, data, set, state } from './store.js';
import { chip, icon, labelOf } from './style.js';
import { loadConfig, refresh } from './load.js';
import { eventRow, storyRow } from './inspector.js';
import { regionCode } from './panels.js';

let notify = () => {};

/* ---------------------------------------------------------------- forms */

const field = f => {
  const id = `f-${f.name}`, hint = f.hint && html`<small id="${id}-hint">${f.hint}</small>`, about = f.hint && html`aria-describedby="${id}-hint"`;
  if (f.type === 'checks') return html`<fieldset class="checks"><legend>${f.label}</legend>${f.options.map(([v, t]) => html`<label class="check"><input type="checkbox" name="${f.name}" value="${v}" ${f.value?.includes(v) && 'checked'}><span>${t}</span></label>`)}${hint}</fieldset>`;
  if (f.type === 'select') return html`<label class="field" for="${id}">${f.label}</label><select id="${id}" name="${f.name}" ${about}>${f.options.map(([v, t]) => html`<option value="${v}" ${v === f.value && 'selected'}>${t}</option>`)}</select>${hint}`;
  if (f.type === 'textarea') return html`<label class="field" for="${id}">${f.label}</label><textarea id="${id}" name="${f.name}" rows="4" ${f.required && 'required'} ${about}>${f.value}</textarea>${hint}`;
  return html`<label class="field" for="${id}">${f.label}</label><input id="${id}" name="${f.name}" type="${f.type || 'text'}" value="${f.value}" ${f.required && 'required'} ${['min', 'max', 'step', 'list', 'placeholder'].filter(k => f[k] != null).map(k => html`${k}="${f[k]}" `)} ${about}>${hint}`;
};

/** Shows a form and runs `save` with its values. Stays open with the reason when saving fails. Resolves to null when closed. */
export function ask({ title, fields, submit, save, text = '' }) {
  const dialog = byId('modal-form');
  put(dialog, html`<form method="dialog"><header><h2>${title}</h2><button type="button" class="icon-button" data-close aria-label="Close">${icon('close')}</button></header><div class="dialog-body">${text && html`<p>${text}</p>`}<div class="fields">${fields.map(f => html`<div class="${f.half ? 'half' : ''}">${field(f)}</div>`)}</div><p class="notice hidden" role="alert"></p></div><footer><button type="button" data-close>Cancel</button><button type="submit" class="primary">${submit}</button></footer></form>`);
  return new Promise(resolve => {
    let result = null;
    dialog.onclose = () => resolve(result);
    dialog.querySelector('form').onsubmit = async e => {
      e.preventDefault();
      const form = new FormData(e.target), values = Object.fromEntries(fields.map(f => [f.name, f.type === 'checks' ? form.getAll(f.name) : String(form.get(f.name) ?? '').trim()]));
      const button = e.target.querySelector('[type=submit]'), problem = e.target.querySelector('.notice');
      button.disabled = true;
      try { await save?.(values); result = values; dialog.close(); } catch (error) { problem.textContent = error.message; problem.classList.remove('hidden'); button.disabled = false; }
    };
    if (!dialog.open) dialog.showModal();
  });
}
export const confirmAction = (title, submit, text = '') => ask({ title, submit, text, fields: [] }).then(Boolean);

/* ---------------------------------------------------------------- briefing */

export async function openBriefing() {
  const dialog = byId('modal-briefing'), body = byId('briefing-content');
  if (!dialog.open) dialog.showModal();
  const hours = +byId('briefing-hours').value;
  put(body, html`<div class="skeleton"><i></i><i></i><i></i></div>`);
  byId('briefing-pdf').href = intel('/briefing', { hours, format: 'pdf' });
  try {
    const b = await get('briefing', intel('/briefing', { hours })); if (!b) return;
    const t = b.totals;
    put(body, html`<p class="lead">${plural(t.events, 'event')} in ${plural(t.countries, 'country', 'countries')}, ${day(b.from)} to ${when(b.at)}, from ${plural(t.independent_sources, 'independent source')}. ${t.contradicted ? `Sources disagree about ${plural(t.contradicted, 'event')}.` : ''} ${b.state === 'SAMPLE' ? 'This is sample data.' : ''}</p>
      ${b.breaking.length > 0 && html`<h3>Breaking</h3><ul class="rows">${b.breaking.map(eventRow)}</ul>`}
      <h3>Most serious events</h3>${b.key_events.length ? html`<ul class="rows">${b.key_events.map(eventRow)}</ul>` : html`<p>None recorded in this period.</p>`}
      ${b.active_regions.length > 0 && html`<h3>Active areas</h3><ul class="rows">${b.active_regions.map(r => html`<li><button type="button" class="row" data-act="region" data-id="${r.id}"><span class="row-main"><span class="row-title">${r.name}</span><span class="quiet">${r.categories.map(c => labelOf(c.category)).join(', ')}</span></span><span class="chips">${r.categories.slice(0, 5).map(c => chip(c.category))}</span></button></li>`)}</ul>`}
      ${b.stories.length > 0 && html`<h3>News</h3><ul class="plain stories">${b.stories.map(storyRow)}</ul>`}
      <h3>What this briefing cannot see</h3>${b.gaps.length ? html`<ul>${b.gaps.map(g => html`<li><strong>${g.category}</strong>: ${g.note}</li>`)}</ul>` : html`<p>Every category had a working source.</p>`}<p class="quiet">${b.method}${b.leads > 0 && ` ${plural(b.leads, 'machine-read report')} left out, because no headline and no other source supports them.`}</p>`);
  } catch (error) { put(body, html`<p class="notice">${error.message}</p>`); }
}
async function openSweepBriefing() {
  const body = byId('briefing-markdown-content');
  try { const r = await get('sweep-briefing', '/api/v1/sweeps/latest/briefing'); if (r) await renderMarkdown(body, r.briefing_markdown || 'No sweep has run yet.'); } catch (error) { body.textContent = error.message; }
}

/* ---------------------------------------------------------------- export */

export function openExport() {
  const f = state.filters, shown = Object.keys(data.categories).filter(c => !state.hidden[c] && c !== 'MISINFORMATION');
  const params = { hours: state.hours, categories: shown.length < Object.keys(data.categories).length - 1 ? shown.join(',') : undefined, min_severity: f.minSeverity || undefined, confidence: f.confidence === 'LOW' ? undefined : f.confidence, violence: f.violence === 'ANY' ? undefined : f.violence, breaking: f.breaking || undefined, q: f.text };
  const dialog = byId('modal-export'), ws = encodeURIComponent(state.workspace || '');
  put(byId('export-body'), html`<h3>Events with the current filters</h3><p class="quiet">Every record keeps its sources, times and precision.${state.dataset === 'sample' ? ' The file is marked as sample data.' : ''}</p><div class="button-row">${[['pdf', 'PDF'], ['csv', 'CSV'], ['json', 'JSON'], ['geojson', 'GeoJSON']].map(([k, t]) => html`<a class="button" download href="${intel('/export', { ...params, format: k })}">${t}</a>`)}</div>
    <h3>The open case</h3>${state.workspace ? html`<div class="button-row">${[['json', 'Full case (JSON)'], ['csv', 'Entities (CSV)'], ['stix', 'STIX 2.1'], ['ftm', 'FollowTheMoney'], ['prov', 'W3C PROV']].map(([k, t]) => html`<a class="button" download href="${address(`/api/workspaces/${ws}/export`, { format: k })}">${t}</a>`)}</div>` : html`<p>No case is open.</p>`}`);
  dialog.showModal();
}

/* ---------------------------------------------------------------- records made by hand */

const localNow = () => new Date().toISOString().slice(0, 16);
const evidenceFields = [{ name: 'source_name', half: true, label: 'Source', required: true, placeholder: 'Name of the publisher' }, { name: 'url', label: 'Link to the evidence', type: 'url', required: true, placeholder: 'https://' },
  { name: 'reliability', half: true, label: 'How reliable is this source?', type: 'select', value: 'C', options: [['A', 'A, completely reliable'], ['B', 'B, usually reliable'], ['C', 'C, fairly reliable'], ['D', 'D, not usually reliable'], ['F', 'F, cannot be judged']] }];

export async function reportEvent(point) {
  const v = await ask({
    title: 'Record an event', submit: 'Record event', text: 'An event needs a link to evidence. It is stored on this computer only.',
    fields: [{ name: 'title', label: 'What happened', required: true }, { name: 'category', half: true, label: 'Category', type: 'select', options: Object.keys(data.categories).filter(c => c !== 'MISINFORMATION').map(c => [c, labelOf(c)]), value: 'CONFLICT' },
      { name: 'event_time', half: true, label: 'When, in UTC', type: 'datetime-local', value: localNow(), required: true }, { name: 'lat', half: true, label: 'Latitude', type: 'number', step: 'any', min: -90, max: 90, value: point?.lat.toFixed(4), required: true }, { name: 'lon', half: true, label: 'Longitude', type: 'number', step: 'any', min: -180, max: 180, value: point?.lon.toFixed(4), required: true },
      { name: 'precision', half: true, label: 'How exact is the place?', type: 'select', value: 'CITY', options: [['EXACT', 'Exact'], ['CITY', 'Town'], ['ADMIN1', 'State or province'], ['COUNTRY', 'Country only']] },
      { name: 'severity', half: true, label: 'Severity, 0 to 1', type: 'number', min: 0, max: 1, step: 0.05, value: 0.4, required: true }, { name: 'violence', half: true, label: 'Violence', type: 'select', value: 'UNKNOWN', options: [['UNKNOWN', 'Not stated'], ['NONE_REPORTED', 'None reported, peaceful'], ['REPORTED', 'Reported'], ['NOT_APPLICABLE', 'Does not apply']] }, ...evidenceFields],
    save: v => send('POST', '/api/v1/intel/events', { category: v.category, title: v.title, event_time: `${v.event_time}:00Z`, lat: +v.lat, lon: +v.lon, precision: v.precision, severity: +v.severity, violence: v.violence, evidence: [{ source_name: v.source_name, url: v.url, reliability: v.reliability }] }),
  });
  if (v) { notify('Event recorded.'); refresh(); }
}
export async function addEvidence(id) {
  const v = await ask({ title: 'Add evidence', submit: 'Add evidence', fields: [{ name: 'stance', half: true, label: 'This source', type: 'select', value: 'SUPPORTS', options: [['SUPPORTS', 'Supports the event'], ['CONTRADICTS', 'Contradicts it'], ['CONTEXT', 'Gives background only']] }, { name: 'title', label: 'Title of the page' }, ...evidenceFields],
    save: v => send('POST', `/api/v1/intel/evidence/${encodeURIComponent(id)}`, v) });
  if (v) { notify('Evidence added.'); await refresh(); announce('evidence'); }
}
export async function claimRegion(id) {
  const v = await ask({ title: 'Where did this claim start or spread?', submit: 'Save', text: 'Only record what the linked evidence shows. The publisher or the subject of a claim does not say where it spread.',
    fields: [{ name: 'area', label: 'Area', required: true, list: 'area-names' }, { name: 'role', label: 'The claim', type: 'select', value: 'CIRCULATION', options: [['CIRCULATION', 'Spread here'], ['ORIGIN', 'Started here'], ['SUBJECT', 'Is about this area']] }, { name: 'basis', label: 'How is this known?', required: true }, { name: 'evidence_url', label: 'Link to the evidence', type: 'url', required: true, placeholder: 'https://' }],
    save: v => { const area = regionCode(v.area); if (!area.id) throw new Error(`“${v.area}” is not a known area.`); return send('POST', `/api/v1/intel/claims/${encodeURIComponent(id)}/regions`, { region_id: area.id, role: v.role, basis: v.basis, evidence_url: v.evidence_url }); } });
  if (v) { notify('Saved.'); refresh(); }
}

/* ---------------------------------------------------------------- settings */

export function openSettings() {
  put(byId('settings-body'), html`
    <h3>Appearance</h3><div class="setting"><label for="set-theme">Theme</label><select id="set-theme"><option value="dark">Dark</option><option value="light">Light</option></select></div>
    <div class="setting"><label for="set-basemap">Background</label><select id="set-basemap" ${state.offline && 'disabled'}><option value="chart">Built-in chart</option><option value="street">Streets (CARTO, from the internet)</option><option value="imagery">Satellite imagery (Esri, from the internet)</option></select></div>
    <p class="quiet">${state.offline ? 'Offline mode is on, so only the built-in chart is available.' : 'The internet backgrounds tell the provider which part of the map you look at. The built-in chart sends nothing.'} Internet backgrounds work on the flat map only.</p>
    <div class="setting"><label for="set-sound">Sound for alerts</label><input type="checkbox" id="set-sound" ${state.sound && 'checked'}></div>
    <h3>Network</h3><div class="setting"><label for="set-offline">Offline mode</label><input type="checkbox" id="set-offline" ${state.offline && 'checked'} ${data.offlineFixed && 'disabled'}></div><p class="quiet">${data.offlineFixed && 'Switched on in the .env file, so it cannot be changed here. '}Stops every request to the internet, from the server and from this page. Stored data stays available. The page reloads when you change this.</p>
    <h3>Categories</h3><p class="quiet">Half-life is the time after which an event counts half as much.</p><table class="table settings-table"><thead><tr><th>Use</th><th>Category</th><th>Colour</th><th>Half-life, hours</th></tr></thead><tbody>${Object.entries(data.categories).map(([k, c]) => html`<tr data-row="${k}"><td><input type="checkbox" data-f="enabled" aria-label="Use ${c.label}" ${c.enabled && 'checked'}></td><td>${chip(k, false)} ${c.label}</td><td><input type="color" data-f="colour" aria-label="Colour of ${c.label}" value="${c.colour}"></td><td><input type="number" min="1" max="2160" data-f="half_life_hours" aria-label="Half-life of ${c.label}" value="${c.half_life_hours}"></td></tr>`)}</tbody></table>
    <p class="quiet">The default colours stay distinguishable under the common forms of colour blindness.</p><button type="button" class="primary" id="save-categories">Save categories</button>`);
  byId('set-theme').value = state.theme; byId('set-basemap').value = state.basemap;
  byId('modal-settings').showModal();
}

export function initDialogs(tools) {
  notify = tools.notify;
  document.addEventListener('click', e => {
    if (e.target.closest('[data-close]')) e.target.closest('dialog').close();
    if (e.target instanceof HTMLDialogElement) e.target.close();      // the area around the dialog
    if (e.target.closest('dialog [data-act]')) e.target.closest('dialog').close();
  });
  byId('briefing-hours').addEventListener('change', openBriefing);
  byId('sweep-briefing').addEventListener('toggle', e => { if (e.target.open) openSweepBriefing(); });
  byId('settings-body').addEventListener('change', async e => {
    const { id, value, checked } = e.target;
    if (id === 'set-theme') set({ theme: value });
    if (id === 'set-basemap') set({ basemap: value });
    if (id === 'set-sound') set({ sound: checked });
    if (id === 'set-offline') { try { await send('PUT', '/api/settings', { settings: { offline_mode: checked ? 'true' : 'false' } }); location.reload(); } catch (error) { e.target.checked = !checked; notify(error.message, 'error'); } }
  });
  byId('settings-body').addEventListener('click', async e => {
    if (e.target.id !== 'save-categories') return;
    const body = Object.fromEntries([...document.querySelectorAll('[data-row]')].map(r => { const of = n => r.querySelector(`[data-f=${n}]`); return [r.dataset.row, { enabled: of('enabled').checked, colour: of('colour').value, half_life_hours: +of('half_life_hours').value }]; }));
    try { await send('PUT', '/api/v1/intel/config/categories', body); await loadConfig(); refresh(); notify('Categories saved.'); } catch (error) { notify(error.message, 'error'); }
  });
}
