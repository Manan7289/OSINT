/** Starts the page and connects its parts. */
import { get } from './api.js';
import { ago, byId, html, put, when } from './html.js';
import { announce, data, onChange, set, state } from './store.js';
import { loadConfig, loadTimeline, refresh, refreshSoon } from './load.js';
import { world } from './geo.js';
import { icon } from './style.js';
import { globeMap } from './globe_map.js';
import { timeline } from './timeline_4d.js';
import { addToComparison, currentView, initInspector, open, openOverview, refreshInspector, STATE_WORDS } from './inspector.js';
import { addNote, editWatchlist, initPanels, loadWatch, openPanel, regionCode, saveItem } from './panels.js';
import { addEvidence, claimRegion, initDialogs, openBriefing, openExport, openSettings, reportEvent } from './dialogs.js';
import { sweepPanel } from './sweep_delta_hud.js';
import { initCommands, openSearch } from './commands.js';
import { visualStudio } from './visual_studio.js';

/* ---------------------------------------------------------------- messages */

function notify(message, kind = 'info', action) {
  const box = byId('toast-container'), toast = document.createElement('div');
  toast.className = `toast ${kind}`; toast.setAttribute('role', kind === 'error' ? 'alert' : 'status');
  put(toast, html`<span>${message}</span>${action && html`<button type="button">${action.label}</button>`}<button type="button" class="icon-button" aria-label="Dismiss">${icon('close')}</button>`);
  if (action) toast.querySelector('button').onclick = () => { action.run(); toast.remove(); };
  toast.lastElementChild.onclick = () => toast.remove();
  // Shown again as a popover so that it also lies above an open dialog
  if (box.matches(':popover-open')) box.hidePopover();
  box.showPopover();
  box.append(toast); while (box.children.length > 4) box.firstChild.remove();
  setTimeout(() => toast.remove(), kind === 'error' ? 9000 : 5000);
}

let audio;
/** One short, quiet tone. Off unless switched on in the settings. */
function chime(high) {
  if (!state.sound) return;
  try {
    audio ??= new AudioContext(); audio.resume();
    const tone = audio.createOscillator(), gain = audio.createGain(), t = audio.currentTime;
    tone.connect(gain).connect(audio.destination); tone.frequency.value = high ? 880 : 560; gain.gain.setValueAtTime(0.1, t); gain.gain.exponentialRampToValueAtTime(0.001, t + 0.3); tone.start(t); tone.stop(t + 0.3);
  } catch { /* the browser allows sound only after a click */ }
}

/* ---------------------------------------------------------------- status */

function status() {
  const s = data.summary, code = data.serverDown ? 'UNAVAILABLE' : state.dataset === 'sample' ? 'SAMPLE' : state.at ? 'HISTORICAL' : s.state || 'UNAVAILABLE';
  const text = data.serverDown ? 'Server not reachable' : state.offline && code !== 'SAMPLE' ? (s.newest ? `Offline, data from ${ago(s.newest)}` : 'Offline, no data stored') : code === 'SAMPLE' ? 'Sample data' : code === 'UNAVAILABLE' ? 'No source has delivered data' : `${STATE_WORDS[code]}${s.newest && !state.at ? `, newest ${ago(s.newest)}` : ''}`;
  put(byId('status'), html`<span class="dot ${code.toLowerCase()}"></span><span>${text}</span>${s.total && code !== 'SAMPLE' ? html`<span class="quiet">${s.working} of ${s.total} sources</span>` : ''}`);
  byId('sample-banner').classList.toggle('hidden', state.dataset !== 'sample');
  const down = byId('error-banner'), problem = data.serverDown ? `The local server does not answer. ${data.loadedAt ? `The map shows what was loaded at ${when(data.loadedAt)}.` : ''}` : data.error;
  down.classList.toggle('hidden', !problem); byId('error-text').textContent = problem || '';
  byId('map-viewport').classList.toggle('busy', Boolean(data.loading));
}
const setDataset = name => { set({ dataset: name, at: null }); timeline.stop(); sweepPanel.fetchLatestSweep(); openOverview(); };

/* ---------------------------------------------------------------- live updates */

function connect() {
  const stream = new EventSource('/api/v1/stream'), on = (name, fn) => stream.addEventListener(name, e => { try { fn(JSON.parse(e.data)); } catch { /* an unreadable message is skipped */ } });
  on('INTEL_UPDATED', () => { if (state.dataset === 'live') refreshSoon(); });
  on('INTEL_ALERT', d => { loadWatch(); chime(d.severity > 0.6); notify(`${d.watchlist}: ${d.title}`, 'info', { label: 'Open', run: () => open({ type: 'event', id: d.event_id }) }); });
  on('SWEEP_COMPLETED', () => { sweepPanel.fetchLatestSweep(); sweepPanel.fetchSchedule(); if (!state.at) globeMap.fetchLayers(); });
  on('GEOFENCE_BREACH', d => { chime(true); notify(`Watch zone: ${d.title || d.zone_name}`, 'info', { label: 'Open zones', run: () => openPanel('watch') }); });
}

async function loadWorkspaces() {
  const select = byId('case-select');
  try {
    const list = await get('workspaces', '/api/workspaces');
    if (!list) return;
    put(select, list.length ? list.map(w => html`<option value="${w.id}">${w.name}</option>`) : html`<option value="">No case</option>`);
    if (!list.some(w => w.id === state.workspace)) set({ workspace: list[0]?.id || null });
    select.value = state.workspace || '';
  } catch { put(select, html`<option value="">Cases not available</option>`); }
  select.addEventListener('change', () => { set({ workspace: select.value }); if (['asset', 'entity'].includes(currentView()?.type)) { if (currentView().type === 'entity') openOverview(); else refreshInspector(); } });
}

/* ---------------------------------------------------------------- layout */

function applyLayout() {
  const { left, right, leftOpen, rightOpen, dockOpen } = state.layout, root = document.documentElement;
  root.dataset.theme = state.theme;
  root.style.setProperty('--left', `${left}px`); root.style.setProperty('--right', `${right}px`);
  document.body.classList.toggle('left-closed', !leftOpen); document.body.classList.toggle('right-closed', !rightOpen); document.body.classList.toggle('dock-closed', !dockOpen);
  byId('zone-2-hud').classList.toggle('open', leftOpen && byId('zone-2-hud').classList.contains('open')); if (!rightOpen) byId('zone-4-hud').classList.remove('open');
  byId('btn-dock').setAttribute('aria-expanded', dockOpen); byId('btn-inspector').setAttribute('aria-expanded', rightOpen);
  document.querySelectorAll('[data-hours]').forEach(b => { b.setAttribute('aria-pressed', +b.dataset.hours === state.hours); });
  byId('hours-select').value = state.hours;
  byId('btn-mode-2d').setAttribute('aria-pressed', state.mode === '2D'); byId('btn-mode-3d').setAttribute('aria-pressed', state.mode === '3D');
}

function resizer(id, side, sign) {
  const bar = byId(id), change = width => set({ layout: { [side]: Math.round(Math.max(260, Math.min(620, width))) } });
  bar.addEventListener('pointerdown', e => {
    const start = e.clientX, from = state.layout[side]; bar.setPointerCapture(e.pointerId); document.body.classList.add('resizing');
    const move = m => change(from + sign * (m.clientX - start));
    bar.addEventListener('pointermove', move); bar.addEventListener('lostpointercapture', () => { bar.removeEventListener('pointermove', move); document.body.classList.remove('resizing'); }, { once: true });
  });
  bar.addEventListener('keydown', e => { const step = { ArrowLeft: -16, ArrowRight: 16 }[e.key]; if (step) { e.preventDefault(); change(state.layout[side] + sign * step); } });
}

/** One tooltip for every small chart bar. */
function tips() {
  const tip = byId('tip');
  document.addEventListener('pointerover', e => {
    const text = e.target.closest?.('[data-tip]')?.dataset.tip; tip.classList.toggle('hidden', !text); if (!text) return;
    tip.textContent = text; tip.style.transform = `translate(${Math.min(innerWidth - tip.offsetWidth - 6, Math.max(6, e.clientX - tip.offsetWidth / 2))}px, ${e.clientY - tip.offsetHeight - 14}px)`;
  });
}

/* ---------------------------------------------------------------- map clicks */

function onPick(hit, at, event) {
  if (event?.shiftKey && !hit) { const area = globeMap.areaUnder(at); if (area && currentView()?.type === 'compare') { addToComparison(area.id); return; } }
  if (!hit) {
    const area = globeMap.areaUnder(at);
    if (area) open({ type: 'region', id: area.id }); else if (currentView()?.type !== 'overview') openOverview();
    return;
  }
  const { record } = hit;
  if (hit.type === 'event') open({ type: 'event', id: record.event_id });
  else if (hit.type === 'asset') open({ type: 'asset', id: record.entity_id, label: record.display_label });
  else if (hit.type === 'chokepoint') open({ type: 'passage', id: record.id });
  else if (hit.type === 'assets') globeMap.flyTo(at.lat, at.lng, Math.min(9, globeMap.map2D.getZoom() + 2));
  else {
    const spread = Math.max(...hit.records.map(e => Math.hypot(e.lat - hit.records[0].lat, e.lon - hit.records[0].lon)));
    if (spread > 0.4 && globeMap.map2D.getZoom() < 8) globeMap.flyTo(at.lat, at.lng, globeMap.map2D.getZoom() + 2);
    open({ type: 'events', ids: hit.records.map(e => e.event_id), id: hit.records[0].event_id });
  }
}

/* ---------------------------------------------------------------- start */

const fullscreen = () => (document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen().catch(() => notify('This browser does not allow full screen here.', 'error')));
const focusMode = () => { const on = document.body.classList.toggle('focus-mode'); byId('btn-leave-focus').classList.toggle('hidden', !on); };
const openImages = () => { byId('modal-visual-studio').showModal(); visualStudio.fetchAndRenderGallery(); };
const closeMenu = () => { byId('menu').classList.add('hidden'); byId('btn-menu').setAttribute('aria-expanded', 'false'); };

const actions = {
  toggleMode: () => globeMap.switchMode(state.mode === '2D' ? '3D' : '2D'), togglePlay: () => timeline.togglePlay(), toNow: () => timeline.returnToLive(), briefing: openBriefing, exportData: openExport, fullscreen, focusMode, settings: openSettings, images: openImages,
  theme: () => set({ theme: state.theme === 'dark' ? 'light' : 'dark' }), overview: () => openOverview({ asked: true }), reportEvent: () => reportEvent(globeMap.scene.focus || state.view), sample: () => setDataset(state.dataset === 'sample' ? 'live' : 'sample'), help: () => byId('modal-help').showModal(),
  drawZone: () => { openPanel('watch'); sweepPanel.startDrawing(); }, watchlist: () => editWatchlist(), bookmark: () => saveItem('BOOKMARK'), panel: openPanel,
  escape: () => { closeMenu(); if (globeMap.scene.drawing) sweepPanel.cancelDrawing(); else if (document.body.classList.contains('focus-mode')) focusMode(); else if (innerWidth < 760) { byId('zone-2-hud').classList.remove('open'); byId('zone-4-hud').classList.remove('open'); } },
};

async function start() {
  document.querySelectorAll('[data-icon]').forEach(el => { el.insertAdjacentHTML('afterbegin', icon(el.dataset.icon).text); });
  applyLayout();
  window.app = { showToast: notify, openEntity: id => open({ type: 'entity', id }) };
  globeMap.onError = message => notify(message, 'error');
  const tools = { notify, openPanel, setDataset, addNote, addEvidence, claimRegion, openImages, watchRegion: id => editWatchlist(null, id), showArea: id => { const area = world.byId.get(id); if (area) globeMap.flyToArea(area); } };
  initInspector(tools); initDialogs(tools); initPanels(tools); initCommands(actions); timeline.init(); sweepPanel.init(notify); visualStudio.init(); tips();
  resizer('resize-left', 'left', 1); resizer('resize-right', 'right', -1);

  const click = (id, fn) => byId(id).addEventListener('click', fn);
  click('btn-mode-2d', () => globeMap.switchMode('2D')); click('btn-mode-3d', () => globeMap.switchMode('3D')); click('btn-zoom-in', () => globeMap.zoomBy(1)); click('btn-zoom-out', () => globeMap.zoomBy(-1)); click('btn-world', () => globeMap.flyToPreset('WORLD'));
  click('btn-bell', () => openPanel('watch')); click('status', () => openPanel('sources')); click('btn-dock', () => set({ layout: { dockOpen: !state.layout.dockOpen } })); click('btn-inspector', () => set({ layout: { rightOpen: !state.layout.rightOpen } }));
  click('btn-leave-focus', focusMode); click('leave-sample', () => setDataset('live')); click('btn-retry', () => { refresh(); loadTimeline(); globeMap.fetchLayers(); }); click('btn-search', openSearch);
  click('close-left', () => { byId('zone-2-hud').classList.remove('open'); set({ layout: { leftOpen: false } }); }); click('close-right', () => { byId('zone-4-hud').classList.remove('open'); set({ layout: { rightOpen: false } }); });
  click('btn-menu', () => { const hidden = byId('menu').classList.toggle('hidden'); byId('btn-menu').setAttribute('aria-expanded', !hidden); byId('menu-sample').textContent = state.dataset === 'sample' ? 'Return to live data' : 'Show sample data'; });
  document.addEventListener('click', e => { const item = e.target.closest('[data-command]'); if (item) { closeMenu(); actions[item.dataset.command](); } else if (!e.target.closest('#menu, #btn-menu')) closeMenu(); });
  document.querySelectorAll('[data-hours]').forEach(b => b.addEventListener('click', () => { timeline.stop(); set({ hours: +b.dataset.hours, at: null }); }));
  byId('hours-select').addEventListener('change', e => { timeline.stop(); set({ hours: +e.target.value, at: null }); });
  document.addEventListener('submit', e => { if (e.target.id !== 'compare-form') return; e.preventDefault(); const area = regionCode(byId('compare-input').value); if (area.id) addToComparison(area.id); else notify(`“${area.name}” is not a known area.`, 'error'); });

  onChange(keys => {
    if (['layout', 'theme', 'hours', 'mode'].some(k => keys.has(k))) applyLayout();
    if (['summary', 'serverDown', 'error', 'dataset', 'at', 'offline', 'loading'].some(k => keys.has(k))) status();
    if (keys.has('summary') || keys.has('evidence') || (keys.has('visible') && currentView()?.type === 'overview')) { if (!document.activeElement?.closest('#inspector-body input')) refreshInspector(); }
    if (keys.has('hours') && currentView()?.type !== 'overview') refreshInspector();
  });
  setInterval(status, 30000);

  const map = globeMap.init(onPick);
  try { await loadConfig(); } catch (error) { data.error = error.message; status(); }
  await Promise.all([map.catch(error => { data.error = error.message; status(); }), loadWorkspaces(), refresh(), loadTimeline()]);
  put(byId('area-names'), world.countries.map(c => html`<option value="${c.name}"></option>`));
  await openOverview();
  connect();
  document.body.classList.add('started'); announce('started');
}
start();
