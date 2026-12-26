/** Loads the records that the map, the timeline and the lists share. */
import { get, intel } from './api.js';
import { announce, data, onChange, state } from './store.js';
import { debounce } from './html.js';
import { STATES_FROM } from './paint.js';

export const loadConfig = async () => {
  const config = await get('config', '/api/v1/intel/config');
  if (!config) return;
  Object.assign(data, { categories: config.categories, reliability: config.reliability, districts: config.districts, offlineFixed: config.offline_fixed });
  state.offline = config.offline;
  announce('categories', 'offline');
};

/** Reads areas, events and sea passages for the chosen period. A slow old answer is dropped, never shown. */
let turn = 0;
export async function refresh() {
  const mine = ++turn, at = state.at;
  data.loading = true; announce('loading');
  try {
    const [areas, events, passages] = await Promise.all([
      get('regions', intel('/regions', { hours: state.hours })), get('events', intel('/events', { hours: state.hours })), get('chokepoints', intel('/chokepoints', { hours: state.hours })),
    ]);
    if (!areas || !events || !passages) return;     // a newer request is on its way
    data.regions = new Map(areas.regions.map(r => [r.id, r]));
    data.coverage = areas.coverage;
    data.summary = { state: areas.state, newest: areas.newest_data, working: areas.sources_working, total: areas.sources_total, at: areas.at, unplaced: areas.unplaced };
    data.events = events.events; data.eventTotal = events.total; data.leads = events.leads;
    data.chokepoints = passages.chokepoints;
    data.admin1 = new Map(); waiting = new Set(); data.shownAt = at; data.loadedAt = new Date().toISOString(); data.error = null;
    announce('regions', 'events', 'coverage', 'chokepoints', 'summary');
    loadStateShading();
  } catch (error) { data.error = error.message; announce('error'); } finally { if (mine === turn) { data.loading = false; announce('loading'); } }
}

/** Shading of states is only read for countries that are in view and have reports. */
let waiting = new Set();
export async function loadStateShading() {
  if (state.view.zoom < STATES_FROM - 0.2) return;
  const shown = data.admin1, busy = waiting, wanted = (window.globeMap?.wanted || []).filter(c => data.regions.has(c) && !shown.has(c) && !busy.has(c));
  await Promise.all(wanted.map(async country => {
    busy.add(country);
    try {
      const answer = await get(`states ${country}`, intel('/regions', { hours: state.hours, country }));
      if (answer && data.admin1 === shown) { shown.set(country, new Map(answer.regions.map(r => [r.id, r]))); announce('regions'); }
    } catch { /* the country stays without state shading until the next refresh */ } finally { busy.delete(country); }
  }));
}

/** The activity strip always covers the whole period up to now, also while an earlier moment is replayed. */
export async function loadTimeline() {
  try {
    const strip = await get('timeline', intel('/timeline', { hours: state.hours, buckets: 168, at: undefined }));
    if (strip) { data.timeline = strip; announce('timeline'); }
  } catch { /* the strip keeps its last content, the status line reports the problem */ }
}

export const refreshSoon = debounce(() => { if (!state.at) refresh(); loadTimeline(); }, 800);

onChange(keys => {
  if (keys.has('at') || keys.has('hours') || keys.has('dataset')) refresh();
  if (keys.has('hours') || keys.has('dataset')) loadTimeline();
  if (keys.has('near')) loadStateShading();
});
