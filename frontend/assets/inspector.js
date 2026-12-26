/**
 * The inspector: what is known about an area, an event, an asset, a claim or a sea passage, and where that comes from.
 * Everything shown here is read from the database. Where nothing is stored, it says so instead of showing a default.
 */
import { address, cancel, get, intel, send } from './api.js';
import { ago, byId, day, html, link, loadScript, plural, position, put, webUrl, when, words } from './html.js';
import { data, eventVisible, isPlaced, set, state } from './store.js';
import { world } from './geo.js';
import { band, chart, chip, icon, labelOf, severityWord } from './style.js';
import { bars, opinion, pair } from './charts.js';
import { ASSET_NAMES, globeMap } from './globe_map.js';

export const STATE_WORDS = { LIVE: 'Live', CACHED: 'Stored earlier', HISTORICAL: 'Historical', DERIVED: 'Derived', STALE: 'Out of date', SAMPLE: 'Sample data', UNAVAILABLE: 'Not available' };
const VIOLENCE = { NONE_REPORTED: 'Peaceful, no violence reported', REPORTED: 'Violence reported', UNKNOWN: 'Not stated whether it was violent' };
const PRECISION = { EXACT: 'Exact position from the source', CITY: 'Placed at the named town, not at the exact spot', ADMIN1: 'Only the state or province is known', COUNTRY: 'Only the country is known', AREA: 'An area, shown at its centre', UNKNOWN: 'Place not known' };
const LAYER_WORDS = { CONFIRMED: 'Breaking, reported by several independent sources', DEVELOPING: 'Developing, one source so far' };
export const VERDICTS = { TRUE: 'Verified', FALSE: 'False', MISLEADING: 'Misleading', DISPUTED: 'Disputed', UNVERIFIED: 'Unverified', INSUFFICIENT_EVIDENCE: 'Insufficient evidence' };

const now = () => (state.at ? new Date(state.at) : Date.now());
const body = () => byId('inspector-body');
const back = [];
let current = null, wanted = null, graph = null;
let notify = () => {};

export const stateMark = code => html`<span class="data-state ${String(code).toLowerCase()}">${STATE_WORDS[code] || words(code)}</span>`;
const fact = (term, value) => value != null && value !== '' && value !== false && html`<div><dt>${term}</dt><dd>${value}</dd></div>`;
const section = (title, content, { open = true, note = '' } = {}) => html`<details class="section" ${open && 'open'}><summary>${title}${note && html`<span class="quiet">${note}</span>`}</summary><div>${content}</div></details>`;
const button = (action, label, extra = {}) => html`<button type="button" data-act="${action}" ${Object.entries(extra).map(([k, v]) => html`data-${k}="${v}" `)}>${label}</button>`;
export const confidenceMark = level => html`<span class="confidence ${level.toLowerCase()}">${words(level)}</span>`;

/** One event in a list. The same row is used everywhere. */
export const eventRow = e => html`<li><button type="button" class="row" data-act="event" data-id="${e.event_id}">${chip(e.category)}<span class="row-main"><span class="row-title">${e.title}</span>
  <span class="quiet">${ago(e.event_time, now())}, ${severityWord(e.severity).toLowerCase()}, ${words(e.confidence?.level || 'LOW').toLowerCase()} confidence${e.breaking ? ', breaking' : ''}${e.violence === 'NONE_REPORTED' ? ', peaceful' : e.violence === 'REPORTED' && e.category === 'UNREST' ? ', violent' : ''}</span></span></button></li>`;

export const storyRow = s => html`<li class="story"><div class="row-title">${link(s.articles[0].url, s.title)}</div>
  <div class="quiet">${ago(s.latest_at, now())}. ${plural(s.article_count, 'article')} from ${plural(s.independent_sources, 'original source')}${s.corrections ? `, ${plural(s.corrections, 'correction')}` : ''}${s.breaking ? '. Breaking' : ''}${s.language && s.language !== 'en' ? `. Language: ${s.language}` : ''}</div>
  ${s.article_count > 1 || s.corrections ? html`<details><summary>Who reported it</summary><ul class="plain">${s.articles.map(a => html`<li>${link(a.url, a.source_name)} <span class="quiet">${when(a.published_at)}</span>${a.title !== s.title && html`<div>${a.title}</div>`}<div class="quiet">${a.lineage_basis}</div>${a.is_correction && html`<div class="quiet">Marked as a correction</div>`}${a.earlier_titles?.map(t => html`<div class="quiet">Earlier headline: ${t.title || t}</div>`)}</li>`)}</ul></details>` : ''}</li>`;

export const claimRow = c => html`<li class="claim"><div class="verdict ${c.verdict.toLowerCase()}">${VERDICTS[c.verdict]}</div><blockquote>${c.text}</blockquote>
  <div class="quiet">Claimed by ${c.claimant || 'someone not named'}${c.claim_date ? `, ${day(c.claim_date)}` : ''}. ${c.explanation}</div>
  <ul class="plain">${c.reviews.map(r => html`<li>${link(r.url, r.publisher)}: “${r.rating_text}” <span class="quiet">${day(r.review_date)}</span></li>`)}</ul>
  ${c.regions.map(r => html`<div class="quiet">${{ ORIGIN: 'Started in', CIRCULATION: 'Spread in', SUBJECT: 'Is about' }[r.role]} ${world.byId.get(r.region_id)?.name || r.region_id}. ${r.basis} ${webUrl(r.evidence_url) && link(r.evidence_url, 'Evidence')}</div>`)}
  <button type="button" class="link" data-act="claim-region" data-id="${c.claim_id}">Record where it started or spread</button></li>`;

/* ---------------------------------------------------------------- frame */

/** Draws a view, unless the user opened another one while it was loading. */
function show(view, title, subtitle, content, actions = '') {
  if (view !== wanted) return;
  current = view;
  byId('inspector-title').textContent = title;
  put(byId('inspector-subtitle'), subtitle);
  put(byId('inspector-actions'), actions);
  byId('inspector-back').classList.toggle('hidden', !back.length);
  byId('inspector-home').classList.toggle('hidden', view.type === 'overview');
  byId('graph-section').classList.toggle('hidden', !view.entity);
  put(body(), content);
  if (view.fresh) { byId('inspector-scroll').scrollTop = 0; delete view.fresh; }
}
const loading = title => { byId('inspector-title').textContent = title; put(byId('inspector-subtitle'), ''); put(byId('inspector-actions'), ''); byId('graph-section').classList.add('hidden'); put(body(), html`<div class="skeleton" role="status" aria-label="Loading"><i></i><i></i><i></i><i></i></div>`); };
const failed = error => put(body(), html`<div class="notice">${error.message} ${button('retry', 'Try again')}</div>`);

/** Opens a view. `stay` refreshes the current view without a new entry in the history. */
export async function open(view, { stay = false } = {}) {
  wanted = view; cancel('inspector');
  if (!stay) {
    if (current && JSON.stringify(key(current)) !== JSON.stringify(key(view))) back.push(current);
    if (back.length > 30) back.shift();
    view.fresh = true;
    // On a phone only one sheet is open at a time, and the overview does not open by itself
    const phone = innerWidth <= 760;
    if (!phone || view.type !== 'overview' || view.asked) { byId('zone-4-hud').classList.add('open'); if (phone) byId('zone-2-hud').classList.remove('open'); }
    if (!state.layout.rightOpen) set({ layout: { rightOpen: true } });
  }
  try { await VIEWS[view.type](view, stay); } catch (error) { if (view === wanted) { current = view; failed(error); } }
}
const key = v => [v.type, v.id, v.other];
export const refreshInspector = () => wanted && open(wanted, { stay: true });
export const currentView = () => current;
export function goBack() { const view = back.pop(); if (view) { view.fresh = true; current = null; open(view, { stay: true }); mark(view); } }
export const openOverview = ({ asked = false } = {}) => { back.length = 0; globeMap.select(); return open({ type: 'overview', asked }); };

function mark(view) {
  if (view.type === 'region') globeMap.select({ area: view.id });
  else if (view.point) globeMap.select({ point: view.point });
  else if (view.type === 'overview') globeMap.select();
}

const VIEWS = { overview, region, event, events: eventList, leads, asset, entity: caseEntity, passage, compare };

/* ---------------------------------------------------------------- overview */

function overview(view) {
  const events = data.events.filter(eventVisible), breaking = events.filter(e => e.breaking).slice(0, 6);
  const active = [...data.regions.values()].map(r => ({ r, top: r.categories.filter(c => !state.hidden[c.category] && c.shading === 'REGION').sort((a, b) => b.activity - a.activity) })).filter(x => x.top.length)
    .sort((a, b) => b.top[0].activity - a.top[0].activity).slice(0, 12);
  const gaps = Object.entries(data.coverage).filter(([c, v]) => v.status !== 'COVERED' && !state.hidden[c]);
  const passages = data.chokepoints.filter(k => k.events || k.vessels).sort((a, b) => b.events - a.events);
  show(view, 'World overview', `${plural(events.length, 'event')} in the chosen period, ${state.at ? `as known on ${when(state.at)}` : 'up to now'}`, html`
    ${!data.events.length && !data.loading && html`<div class="notice"><strong>No events are stored for this period.</strong><p>${data.summary.working ? 'The connected sources reported nothing that matches.' : 'No source has delivered data yet. Open Sources to see why, or look at the sample data to try the interface.'}</p>${button('panel', 'Open sources', { id: 'sources' })} ${state.dataset === 'live' && button('sample', 'Show sample data')}</div>`}
    ${breaking.length > 0 && section('Breaking', html`<ul class="rows">${breaking.map(eventRow)}</ul>`)}
    ${active.length > 0 && section('Most active areas', html`<ul class="rows">${active.map(({ r, top }) => html`<li><button type="button" class="row" data-act="region" data-id="${r.id}"><span class="row-main"><span class="row-title">${r.name}</span><span class="quiet">${labelOf(top[0].category)}, ${band(top[0].activity)[2].toLowerCase()} activity, ${words(top[0].confidence).toLowerCase()} confidence</span></span><span class="chips">${top.slice(0, 4).map(c => chip(c.category))}</span></button></li>`)}</ul>`)}
    ${passages.length > 0 && section('Sea passages', html`<ul class="rows">${passages.map(k => html`<li><button type="button" class="row" data-act="passage" data-id="${k.id}"><span class="row-main"><span class="row-title">${k.name}</span><span class="quiet">${plural(k.events, 'event')} within ${k.radius_km} km${k.vessels == null ? '' : `, ${plural(k.vessels, 'ship')} seen`}</span></span></button></li>`)}</ul>`)}
    ${gaps.length > 0 && section('What cannot be seen', html`<ul class="rows gaps">${gaps.map(([c, v]) => html`<li>${chip(c)}<div><strong>${labelOf(c)}</strong><div class="quiet">${v.note}</div></div></li>`)}</ul>`)}`);
}

/* ---------------------------------------------------------------- area */

const TREND = { RISING: 'Rising', FALLING: 'Falling', STABLE: 'No clear change', UNKNOWN: 'Not comparable' };

async function region(view, stay) {
  const area = world.byId.get(view.id);
  if (!stay || current?.id !== view.id) loading(area?.name || 'Area');
  globeMap.select({ area: view.id });
  const r = await get('inspector', intel(`/regions/${encodeURIComponent(view.id)}`, { hours: state.hours }));
  if (!r) return;
  const limit = Math.max(1, ...Object.values(r.timeline.series).flat()), before = r.comparison;
  const compared = [...new Set([...Object.keys(before.current), ...Object.keys(before.counts)])], most = Math.max(1, ...Object.values(before.current), ...Object.values(before.counts));
  const claimIds = new Set(r.misinformation?.claim_ids || []), claims = [...r.claims].sort((a, b) => claimIds.has(b.claim_id) - claimIds.has(a.claim_id));
  const missing = Object.entries(r.coverage).filter(([, v]) => v.status !== 'COVERED');
  show(view, r.name, html`${r.level === 'country' ? 'Country' : html`${r.level === 'admin2' ? 'District' : 'State or province'} in <button type="button" class="link" data-act="region" data-id="${r.country}">${r.country_name}</button>`}. ${stateMark(r.state)}`, html`
    ${section('Summary', html`<ul class="summary">${r.summary.map(s => html`<li>${s.text}${s.event_ids?.length > 0 && html` <button type="button" class="link" data-act="event" data-id="${s.event_ids[0]}">Latest report</button>`}</li>`)}</ul>
      <p class="quiet">Written by fixed rules from ${plural(r.event_total, 'stored event')} of ${plural(r.independent_sources, 'independent source')}, ${day(r.timeline.from)} to ${when(r.at)}.</p>`)}
    ${r.categories.length > 0 && section('By category', r.categories.map(c => html`<article class="category">
        <header>${chip(c.category, false)}<strong>${labelOf(c.category)}</strong><span>${c.shading === 'REGION' ? `${band(c.activity)[2]} activity` : 'Local only'}</span></header>
        ${r.timeline.series[c.category] && bars(r.timeline.series[c.category], { from: r.timeline.from, minutes: r.timeline.bucket_minutes, category: c.category, limit, name: labelOf(c.category) })}
        <dl class="facts">${fact('Trend', html`${TREND[c.trend.direction] || words(c.trend.direction)}. <span class="quiet">${c.trend.reason}</span>`)}${fact('Confidence', confidenceMark(c.confidence))}${fact('Freshness', html`${words(c.freshness)}${c.newest_age_hours != null && html`, <span class="quiet">newest ${Math.round(c.newest_age_hours)} h old</span>`}`)}
          ${fact('Sources', `${c.independent_sources} independent`)}${c.category === 'UNREST' && fact('Character', `${plural(c.peaceful_events, 'peaceful event')}, ${c.violent_events} with violence`)}${c.contradicted_events > 0 && fact('Contradicted', plural(c.contradicted_events, 'event'))}${fact('Spread', c.reason)}</dl></article>`), { note: 'Bars share one scale' })}
    ${r.events.length > 0 && section('Developments', html`<ul class="rows">${r.events.slice(0, view.all ? 500 : 8).map(eventRow)}</ul>${r.events.length > 8 && !view.all && button('all-events', `Show all ${r.events.length}`)}`)}
    ${misinformation(r, claims, view)}
    ${r.stories.length > 0 && section('Related reports', html`<ul class="plain stories">${r.stories.slice(0, 10).map(storyRow)}</ul>`, { note: r.level === 'country' ? '' : `About ${r.country_name}` })}
    ${r.contradicted.length > 0 && section('Contradictions', html`<p>Sources disagree about these events.</p><ul class="rows">${r.contradicted.map(eventRow)}</ul>`)}
    ${compared.length > 0 && section('Compared with the period before', html`<p class="quiet">${day(before.from)} to ${day(before.to)}, the same length.</p><table class="table"><thead><tr><th>Category</th><th>Now, then before</th></tr></thead><tbody>${compared.map(c => html`<tr><td>${labelOf(c)}</td><td>${pair(before.current[c] || 0, before.counts[c] || 0, most, c)}</td></tr>`)}</tbody></table>`)}
    ${r.sources.length > 0 && section('Evidence', html`<table class="table"><thead><tr><th>Original source</th><th>Grade</th><th>Reports</th></tr></thead><tbody>${r.sources.map(s => html`<tr><td>${s.name}</td><td><abbr title="${data.reliability?.[s.reliability] || ''}">${s.reliability}</abbr></td><td>${s.reports}</td></tr>`)}</tbody></table>
      <p class="quiet">Copies of the same agency text count as one source. Places: ${Object.entries(r.precision).map(([k, n]) => `${n} ${PRECISION[k].toLowerCase()}`).join('; ')}.</p>`, { open: false })}
    ${r.children?.length > 0 && section('States and provinces', html`<ul class="rows">${r.children.map(c => html`<li><button type="button" class="row" data-act="region" data-id="${c.id}"><span class="row-main"><span class="row-title">${c.name}</span></span><span class="chips">${c.categories.slice(0, 5).map(x => chip(x.category))}</span></button></li>`)}</ul>`, { open: false })}
    ${section('Coverage', html`${missing.length ? html`<ul class="rows gaps">${missing.map(([c, v]) => html`<li>${chip(c)}<div><strong>${labelOf(c)}</strong><div class="quiet">${v.note}</div></div></li>`)}</ul>` : html`<p>Every category had at least one working source in this period.</p>`}<p class="quiet">Categories that depend on news reports can miss events. An empty category is not proof of calm.</p>${r.leads > 0 && html`<p>${plural(r.leads, 'machine-read report')} about this area left out as unconfirmed. ${button('leads', 'Look at them', { id: r.id })}</p>`}`, { open: missing.length > 0 })}`,
  html`${button('watch-region', 'Watch', { id: r.id })}${button('compare', 'Compare', { id: r.id })}${button('note', 'Add note', { id: r.id })}<a class="button" href="${intel(`/regions/${encodeURIComponent(r.id)}/report`, { hours: state.hours, format: 'pdf' })}" download>PDF</a>`);
}

function misinformation(r, claims, view) {
  const m = r.misinformation;
  if (!m) return '';
  const titles = { ELEVATED: 'Elevated: more fact-checked false claims than usual', WITHIN_BASELINE: 'Not elevated', INSUFFICIENT_EVIDENCE: 'Insufficient evidence' };
  return section('Misinformation', html`<p><strong>${titles[m.status] || words(m.status)}</strong></p><p>${m.explanation}</p>
    ${m.requirements.length > 0 && html`<table class="table"><thead><tr><th>Needed for a statement</th><th>Found</th><th>Needed</th></tr></thead><tbody>${m.requirements.map(q => html`<tr class="${q.met ? '' : 'unmet'}"><td>${q.name}</td><td>${q.value}</td><td>${q.required}</td></tr>`)}</tbody></table>`}
    ${m.history?.length > 0 && html`${bars(m.history, { from: new Date(+new Date(r.at) - m.history.length * m.window_days * 86400000), minutes: m.window_days * 1440, category: 'MISINFORMATION', unit: 'false claim', name: 'False or misleading claims' })}<p class="quiet">Claims rated false or misleading that spread here, per ${m.window_days} days.</p>`}
    ${claims.length > 0 && html`<ul class="plain">${claims.slice(0, view.allClaims ? 200 : 4).map(claimRow)}</ul>${claims.length > 4 && !view.allClaims && button('all-claims', `Show all ${claims.length} claims`)}`}`, { open: m.status === 'ELEVATED' });
}

/* ---------------------------------------------------------------- event */

async function event(view, stay) {
  if (!stay) loading('Event');
  const e = await get('inspector', intel(`/events/${encodeURIComponent(view.id)}`));
  if (!e) return;
  const placed = isPlaced(e);
  if (placed) view.point = { lat: e.lat, lon: e.lon };
  globeMap.select(placed ? { point: view.point } : { area: e.admin1 || e.country });
  const c = e.confidence, supports = e.evidence.filter(x => x.stance === 'SUPPORTS'), against = e.evidence.filter(x => x.stance === 'CONTRADICTS'), context = e.evidence.filter(x => x.stance === 'CONTEXT');
  const list = items => html`<ul class="plain evidence">${items.map(x => html`<li>${link(x.url, x.title || x.source_name)}<div class="quiet">${x.source_name}, grade <abbr title="${data.reliability?.[x.reliability] || ''}">${x.reliability}</abbr>${x.published_at ? `, ${when(x.published_at)}` : ''}. Original source: ${x.lineage}</div></li>`)}</ul>`;
  show(view, e.title, html`${chip(e.category, false)} ${labelOf(e.category)}, ${words(e.event_type).toLowerCase()}. ${stateMark(e.state)}`, html`
    ${e.summary && html`<p>${e.summary}</p>`}${e.breaking && html`<div class="notice">${LAYER_WORDS[e.breaking]}</div>`}
    ${e.lead && html`<div class="notice"><strong>Unconfirmed lead, not counted as an event.</strong><p>${e.check.text}</p><p>It is on no map, in no area, alert or briefing. It counts as soon as a fitting article or another source is found, or when you add evidence.</p></div>`}
    <dl class="facts">${fact('Time', html`${when(e.event_time)} <span class="quiet">${ago(e.event_time, now())}</span>`)}${fact('Status', e.status === 'ONGOING' ? 'Ongoing' : words(e.status))}
      ${fact('Severity', html`${severityWord(e.severity)} <span class="quiet">${e.severity.toFixed(2)} of 1. ${e.severity_basis}</span>`)}${VIOLENCE[e.violence] && fact('Character', VIOLENCE[e.violence])}
      ${fact('Confidence', html`${confidenceMark(c.level)} <span class="quiet">${plural(c.independent_sources, 'independent source')}${c.contradicting_sources ? `, ${c.contradicting_sources} against` : ''}. Score ${c.score.toFixed(2)}, which ranks evidence and is not a probability.</span>`)}
      ${e.signals && fact('Signals', e.signals.text)}${e.check && !e.lead && fact('Headline check', e.check.text)}${fact('Freshness', html`${words(e.freshness.level)}`)}${fact('Place', html`${[e.place, ...Object.values(e.region_names || {}).reverse()].filter((v, i, a) => v && a.indexOf(v) === i).join(', ') || 'Not known'} <span class="quiet">${PRECISION[e.precision]}${placed ? `. ${position(e.lat, e.lon)}` : ''}</span>`)}
      ${Object.entries(e.measures || {}).map(([k, v]) => fact(words(k), typeof v === 'object' ? JSON.stringify(v) : v))}${webUrl(e.url) && fact('Record', link(e.url, 'Open at the source'))}</dl>
    ${section('Evidence', html`${supports.length > 0 ? list(supports) : html`<p>No evidence is stored.</p>`}${against.length > 0 && html`<h4>Against</h4>${list(against)}`}${context.length > 0 && html`<h4>Background</h4>${list(context)}`}${state.dataset === 'live' && !state.at && button('add-evidence', 'Add evidence', { id: e.event_id })}`)}
    ${e.reports.length > 1 && section('Merged reports', html`<p class="quiet">Several sources described the same event. They are counted once.</p><ul class="plain">${e.reports.map(r => html`<li>${link(r.url, r.title)}<div class="quiet">${r.provider}, ${when(r.event_time)}, ${severityWord(r.severity).toLowerCase()}</div></li>`)}</ul>`)}
    ${e.revisions.length > 1 && section('How the report changed', html`<ol class="plain revisions">${e.revisions.map(r => html`<li><span class="quiet">${when(r.known_at)}</span> ${r.title}<div class="quiet">${severityWord(r.severity)}, ${words(r.status || '').toLowerCase()}</div></li>`)}</ol>`, { open: false })}
    ${e.nearby.length > 0 && section('Near in place and time', html`<p class="quiet">Other categories within 150 km and 48 h. Being close does not mean one caused the other.</p><ul class="rows">${e.nearby.map(n => html`<li><button type="button" class="row" data-act="event" data-id="${n.event_id}">${chip(n.category)}<span class="row-main"><span class="row-title">${n.title}</span><span class="quiet">${n.distance_km} km away, ${n.hours_apart} h apart</span></span></button></li>`)}</ul>`)}`,
  html`${placed && button('fly', 'Show on map', { lat: e.lat, lon: e.lon, zoom: 8 })}${e.country && button('region', 'Open area', { id: e.admin1 || e.country })}${button('note', 'Add note', { id: e.event_id })}`);
}

function eventList(view) {
  const events = view.ids.map(id => data.events.find(e => e.event_id === id)).filter(Boolean);
  show(view, plural(events.length, 'event'), 'In one place on the map', html`<ul class="rows">${events.map(eventRow)}</ul>`);
}

/** Machine-read reports that count nowhere. They can be looked at, so that nothing is hidden. */
async function leads(view, stay) {
  if (!stay) loading('Unconfirmed leads');
  const r = await get('inspector', intel('/leads', { hours: state.hours, region: view.id, limit: view.all ? 5000 : 100 }));
  if (!r) return;
  show(view, 'Unconfirmed leads', html`${plural(r.total, 'machine-read report')}${view.id ? ` in ${world.byId.get(view.id)?.name || view.id}` : ''} in the chosen period`, html`
    <p>GDELT's software reads world news and gives every sentence an event type. It often errs: a car crash becomes fighting, a film review a massacre. A report only counts as an event when the address of an article behind it names such an event and no other country, or when another source confirms it.</p>
    <p class="quiet">These reports did not pass. They are stored but count nowhere. A few real events are among them.</p>
    ${r.leads.length ? html`<ul class="rows">${r.leads.map(e => html`<li><button type="button" class="row" data-act="event" data-id="${e.event_id}">${chip(e.category)}<span class="row-main"><span class="row-title">${e.title}</span><span class="quiet">${ago(e.event_time, now())}. ${e.check.rule === 'PLACE' ? 'The articles name another country' : 'No fitting headline'}</span></span></button></li>`)}</ul>` : html`<p>None in this period.</p>`}
    ${r.total > r.leads.length && !view.all && button('all-events', `Show all ${r.total.toLocaleString('en-GB')}`)}`);
}

/* ---------------------------------------------------------------- sea passage */

function passage(view) {
  const k = data.chokepoints.find(p => p.id === view.id);
  if (!k) { show(view, 'Sea passage', '', html`<p>No data for this period.</p>`); return; }
  view.point = { lat: k.lat, lon: k.lon };
  globeMap.select({ point: view.point, ring: { lat: k.lat, lon: k.lon, km: k.radius_km } });
  const events = data.events.filter(e => k.event_ids.includes(e.event_id));
  show(view, k.name, 'Sea passage', html`<dl class="facts">${fact('Events', `${k.events} within ${k.radius_km} km`)}${fact('Ships seen', k.vessels == null ? 'Not known' : k.vessels)}${fact('Most severe', k.max_severity == null ? false : severityWord(k.max_severity))}</dl><p class="quiet">${k.vessel_note}</p>
    ${events.length > 0 ? section('Events nearby', html`<ul class="rows">${events.map(eventRow)}</ul>`) : html`<p>No events were reported near this passage in the chosen period.</p>`}`, button('fly', 'Show on map', { lat: k.lat, lon: k.lon, zoom: 6.5 }));
}

/* ---------------------------------------------------------------- asset */

async function asset(view, stay) {
  if (!stay) loading(view.label || 'Asset');
  const d = await get('inspector', address(`/api/v1/assets/${encodeURIComponent(view.id)}/dossier`, { workspace_id: state.workspace }));
  if (!d) return;
  const l = d.latest; view.point = { lat: l.lat, lon: l.lon }; view.entity = d.case_entity?.id || null;
  globeMap.select({ point: view.point, ring: { ...view.point, km: 50 } });
  const near = await get('near', address('/api/v1/geospatial/proximity', { lat: l.lat, lon: l.lon, radius_km: 50, limit: 30 })).catch(() => null);
  const others = (near?.proximate_assets || []).filter(a => a.entity_id !== d.asset_id && (state.dataset === 'sample' || a.telemetry_status !== 'OFFLINE_BOOTSTRAP'));
  const kind = d.kind === 'AIRCRAFT' && l.is_military ? 'MILITARY_AIRCRAFT' : d.kind;
  show(view, d.label, html`${ASSET_NAMES[kind] || words(kind)}. ${stateMark(d.data_state)}`, html`
    ${state.at && html`<div class="notice">These are the latest stored facts, not those of the replayed moment.</div>`}${d.sanction && sanction(d.sanction)}
    <dl class="facts">${fact('Last report', html`${when(l.observed_at)} <span class="quiet">${ago(l.observed_at)}</span>`)}${fact('Position', position(l.lat, l.lon))}${fact('Area', [d.region.admin1, d.region.country].filter(Boolean).join(', ') || 'Outside every country, or at sea')}
      ${d.kind !== 'CAMERA' && fact('Height', l.altitude_m == null ? 'Not reported' : `${Math.round(l.altitude_m).toLocaleString('en-GB')} m`)}${d.kind !== 'CAMERA' && fact('Speed', l.speed_kts == null ? 'Not reported' : `${l.speed_kts.toFixed(1)} kn`)}${fact('Heading', l.heading_deg == null ? 'Not reported' : `${Math.round(l.heading_deg)}°`)}
      ${fact('Transponder code', l.squawk)}${fact('Identifier', d.asset_id.split(':').slice(1).join(':'))}${fact('Source', d.source)}${fact('Zones', d.geofences.map(g => g.name).join(', '))}</dl>
    ${d.kind === 'CAMERA' && html`<p>Pictures are never fetched automatically. Save a frame and open it in image analysis.</p>${button('image-tools', 'Open image analysis')}`}
    ${d.case_entity ? html`<div id="case-part"></div>` : d.promotable ? html`<p class="quiet">Not part of the open case. These are track facts only, so there is no confidence rating.</p>` : ''}
    ${section('Positions', d.fix_count > 1 ? html`<table class="table"><thead><tr><th>Time</th><th>Position</th><th>Speed</th></tr></thead><tbody>${d.fixes.slice(0, 12).map(f => html`<tr><td>${when(f.observed_at)}</td><td>${f.lat.toFixed(2)}, ${f.lon.toFixed(2)}</td><td>${f.speed_kts == null ? 'Not reported' : `${Math.round(f.speed_kts)} kn`}</td></tr>`)}</tbody></table><p class="quiet">${plural(d.fix_count, 'report')} stored.</p>` : html`<p>One report is stored.</p>`, { open: false })}
    ${d.deltas.length > 0 && section('Changes noticed by sweeps', html`<ul class="plain">${d.deltas.map(x => html`<li>${x.title}<div class="quiet">${when(x.created_at)}. ${x.description}</div></li>`)}</ul>`)}
    ${section('Within 50 km', near === null ? html`<p>Could not be loaded.</p>` : others.length ? html`<ul class="rows">${others.map(a => html`<li><button type="button" class="row" data-act="asset" data-id="${a.entity_id}"><span class="row-main"><span class="row-title">${a.display_label || a.entity_id}</span><span class="quiet">${ASSET_NAMES[a.layer_type] || words(a.layer_type)}, ${a.distance_km.toFixed(1)} km, bearing ${Math.round(a.bearing_deg)}°</span></span></button></li>`)}</ul>` : html`<p>No other asset has a recent position here.</p>`, { note: `${others.length}` })}
    ${Object.keys(d.details).length > 0 && section('Details from the source', html`<dl class="facts">${Object.entries(d.details).map(([k, v]) => fact(words(k), webUrl(v) ? link(v, 'Open') : typeof v === 'object' ? JSON.stringify(v) : v))}</dl>`, { open: false })}`,
  html`${d.promotable && !d.case_entity && button('promote', 'Add to case', { id: d.asset_id })}${button('fly', 'Show on map', { lat: l.lat, lon: l.lon, zoom: 9 })}`);
  if (d.case_entity) { const part = await casePart(d.case_entity.id); if (view === wanted && byId('case-part')) { put(byId('case-part'), part); drawGraph(d.case_entity.id); } }
}

const sanction = s => html`<div class="notice strong"><strong>Matches a sanctions record</strong>${s.list_is_sample && html`<p>The list is the bundled sample, not the current official one.</p>`}
  <dl class="facts">${fact('Listed name', s.record.sdn_name)}${fact('Programme', s.record.program || 'Not named in the list')}${fact('Matched on', `${words(s.matched_on).toLowerCase()} ${s.matched_value}`)}${fact('List', s.list)}</dl><p class="quiet">A matching name or number is a lead. Check the official list before acting on it.</p></div>`;

/* ---------------------------------------------------------------- case entity */

async function casePart(id) {
  const v = await get('case', `/api/workspaces/${state.workspace}/entities/${encodeURIComponent(id)}/case-view`);
  if (!v) return '';
  return html`${section('Confidence', v.confidence ? html`${opinion(v.confidence)}<p class="quiet">Admiralty code ${v.confidence.admiralty_code}. ${plural(v.evidence_count, 'piece')} of evidence from ${plural(v.independent_sources, 'independent source')}.</p>` : html`<p>No evidence is linked to this entity, so there is no rating.</p>`)}
    ${section('Claims in this case', v.claims.length ? html`<ul class="plain">${v.claims.map(c => html`<li>${words(c.predicate)}: ${c.other_id ? html`<button type="button" class="link" data-act="entity" data-id="${c.other_id}">${c.other}</button>` : c.other}<div class="quiet">${words(c.epistemic_status)}${c.evidence.length ? '' : '. No evidence linked'}</div>${c.evidence.map(e => html`<div class="quiet">${e.admiralty} ${e.source_url ? link(e.source_url, e.title) : e.title}</div>`)}</li>`)}</ul>` : html`<p>No claims are stored.</p>`)}
    ${v.merges.length > 0 && section('Merged entities', html`<ul class="plain">${v.merges.map(m => html`<li>${m.absorbed} <span class="quiet">match ${Math.round(m.match_probability * 100)}%, ${when(m.merged_at)}</span> ${button('unmerge', 'Undo merge', { id: m.merge_id })}</li>`)}</ul>`)}`;
}

async function caseEntity(view, stay) {
  if (!stay) loading('Case entity');
  const v = await get('inspector', `/api/workspaces/${state.workspace}/entities/${encodeURIComponent(view.id)}/case-view`);
  if (!v) return;
  const e = v.entity; view.entity = e.id;
  if (e.latitude != null) view.point = { lat: e.latitude, lon: e.longitude };
  globeMap.select({ point: view.point });
  show(view, e.display_label, `${words(e.ftm_schema)} in the open case`, html`<dl class="facts">${fact('Value', e.canonical_value)}${fact('Place', e.location_label)}${fact('Risk score', e.risk_score ? `${e.risk_score} of 100` : false)}${fact('Reasons', (e.risk_reasons || []).join('; '))}${fact('First seen', when(e.first_seen_at))}${fact('Last seen', when(e.last_seen_at))}</dl>${await casePart(e.id)}`,
    html`${v.asset_id && button('asset', 'Open track', { id: v.asset_id })}${view.point && button('fly', 'Show on map', { ...view.point, zoom: 9 })}`);
  if (view === wanted) drawGraph(e.id);
}

/** The surroundings of an entity, drawn from stored claims only. */
async function drawGraph(id) {
  const note = byId('graph-note');
  note.textContent = 'Loading…';
  try {
    const [g] = await Promise.all([get('graph', `/api/workspaces/${state.workspace}/graph/ego/${encodeURIComponent(id)}?hops=2`), loadScript('cytoscape.min.js')]);
    if (!g || current?.entity !== id) return;
    graph?.destroy(); graph = null;
    byId('cy-container').classList.toggle('hidden', g.nodes.length < 2);
    note.textContent = g.nodes.length < 2 ? 'No stored claim links this entity to anything else.' : `${plural(g.nodes.length, 'node')}, ${plural(g.edges.length, 'link')}${g.truncated ? '. More exist than are shown.' : ''}`;
    if (g.nodes.length < 2) return;
    const t = chart();
    graph = window.cytoscape({
      container: byId('cy-container'), minZoom: 0.3, maxZoom: 3,
      elements: [...g.nodes.map(n => ({ data: { id: n.id, label: n.label, kind: n.kind, root: n.id === g.root ? 1 : 0 } })), ...g.edges.map(e => ({ data: { id: e.id, source: e.source, target: e.target, label: words(e.predicate) } }))],
      style: [
        { selector: 'node', style: { 'background-color': t.ship, label: 'data(label)', color: t.ink, 'font-size': 10, 'font-family': 'Atkinson Next, sans-serif', 'text-valign': 'bottom', 'text-margin-y': 4, 'text-wrap': 'ellipsis', 'text-max-width': 110, width: 14, height: 14 } },
        { selector: 'node[root = 1]', style: { width: 22, height: 22, 'background-color': t.ink } }, { selector: 'node[kind = "LITERAL"]', style: { shape: 'rectangle', 'background-color': t.border } },
        { selector: 'edge', style: { width: 1.2, 'line-color': t.border, 'target-arrow-color': t.border, 'target-arrow-shape': 'triangle', 'arrow-scale': 0.8, 'curve-style': 'bezier', label: 'data(label)', 'font-size': 8, color: t.muted, 'text-rotation': 'autorotate', 'text-background-color': t.sea, 'text-background-opacity': 1, 'text-background-padding': 1 } },
      ],
      layout: { name: 'concentric', concentric: n => 10 - n.data('root') * -10, minNodeSpacing: 34, padding: 18, animate: false },
    });
    graph.on('tap', 'node[kind = "ENTITY"]', e => { if (e.target.id() !== id) open({ type: 'entity', id: e.target.id() }); });
  } catch (error) { note.textContent = error.message; byId('cy-container').classList.add('hidden'); }
}

/* ---------------------------------------------------------------- comparison */

async function compare(view, stay) {
  if (!stay) loading('Compare areas');
  const ids = [view.id, ...(view.other || [])], names = ids.map(i => world.byId.get(i)?.name || i);
  const picker = html`<form id="compare-form" class="inline-form"><label for="compare-input">Add an area</label><input id="compare-input" type="search" list="area-names" autocomplete="off" placeholder="Name of a country"><button type="submit">Add</button></form>`;
  if (ids.length < 2) { show(view, 'Compare areas', names[0], html`<p>Choose up to three more areas to set beside ${names[0]}.</p>${picker}`); return; }
  const r = await get('inspector', intel('/compare', { regions: ids.join(','), hours: state.hours }));
  if (!r) return;
  const categories = [...new Set(r.regions.flatMap(x => x.categories.map(c => c.category)))], limit = Math.max(1, ...r.regions.flatMap(x => Object.values(x.timeline.series).flat()));
  show(view, 'Compare areas', `Last ${state.hours >= 48 ? `${state.hours / 24} days` : `${state.hours} h`}`, html`
    <div class="compare" style="--n:${r.regions.length}">${r.regions.map(x => html`<section><h3><button type="button" class="link" data-act="region" data-id="${x.id}">${x.name}</button></h3><p class="quiet">${plural(x.event_total, 'event')}, ${plural(x.independent_sources, 'independent source')}</p></section>`)}</div>
    ${categories.map(c => html`<h4 class="compare-category">${chip(c, false)} ${labelOf(c)}</h4><div class="compare" style="--n:${r.regions.length}">${r.regions.map(x => { const found = x.categories.find(k => k.category === c); return html`<section>${x.timeline.series[c] ? bars(x.timeline.series[c], { from: x.timeline.from, minutes: x.timeline.bucket_minutes, category: c, limit, name: `${x.name}, ${labelOf(c)}` }) : ''}<p>${found ? html`${band(found.activity)[2]}, ${confidenceMark(found.confidence)}<br><span class="quiet">${plural(found.events, c === 'MISINFORMATION' ? 'claim' : 'event')}. ${TREND[found.trend.direction] || ''}</span>` : html`<span class="quiet">Nothing reported</span>`}</p></section>`; })}</div>`)}
    <p class="quiet">All bars share one scale. Counts depend on how closely each area is covered by the sources, so they are not a ranking of places.</p>${ids.length < 4 && picker}`);
}
export function addToComparison(id) {
  if (current?.type !== 'compare' || current.id === id || current.other?.includes(id)) return;
  open({ ...current, other: [...(current.other || []), id].slice(0, 3) }, { stay: true });
}

/* ---------------------------------------------------------------- actions */

export function initInspector(tools) {
  notify = tools.notify;
  const go = {
    event: d => open({ type: 'event', id: d.id }), region: d => { open({ type: 'region', id: d.id }); tools.showArea(d.id); }, asset: d => open({ type: 'asset', id: d.id }), entity: d => open({ type: 'entity', id: d.id }), passage: d => open({ type: 'passage', id: d.id }),
    retry: () => refreshInspector(), leads: d => open({ type: 'leads', id: d.id }), 'all-events': () => { current.all = true; refreshInspector(); }, 'all-claims': () => { current.allClaims = true; refreshInspector(); },
    fly: d => globeMap.flyTo(+d.lat, +d.lon, +d.zoom), compare: d => open({ type: 'compare', id: d.id }), panel: d => tools.openPanel(d.id), sample: () => tools.setDataset('sample'),
    'watch-region': d => tools.watchRegion(d.id), note: d => tools.addNote(d.id, byId('inspector-title').textContent), 'add-evidence': d => tools.addEvidence(d.id), 'claim-region': d => tools.claimRegion(d.id), 'image-tools': () => tools.openImages(),
    promote: async (d, target) => { target.disabled = true; const r = await send('POST', `/api/v1/assets/${encodeURIComponent(d.id)}/promote`, { workspace_id: state.workspace }); notify(r.created ? `${r.label} was added to the case with ${plural(r.claims, 'claim')}.` : 'It was already in the case.'); refreshInspector(); },
    unmerge: async d => { await send('POST', `/api/workspaces/${state.workspace}/resolution/unmerge`, { merge_id: d.id }); notify('The merge was undone.'); refreshInspector(); },
  };
  document.addEventListener('click', async e => {
    const target = e.target.closest('[data-act]'), run = target && go[target.dataset.act];
    if (!run) return;
    try { await run(target.dataset, target); } catch (error) { target.disabled = false; notify(error.message, 'error'); }
  });
  byId('inspector-back').addEventListener('click', goBack);
  byId('inspector-home').addEventListener('click', () => openOverview({ asked: true }));
}
