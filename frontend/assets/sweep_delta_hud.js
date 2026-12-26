/** Sweeps of the tracked assets, what changed between them, and the watch zones they check. */
import { get, send } from './api.js';
import { ago, byId, html, plural, put, when, words } from './html.js';
import { announce, data, state } from './store.js';
import { ask, confirmAction } from './dialogs.js';
import { globeMap } from './globe_map.js';

class SweepPanel {
  constructor() { this.points = []; }

  init(notify) {
    this.notify = notify;
    byId('btn-run-sweep').addEventListener('click', () => this.run());
    byId('auto-sweep').addEventListener('change', async e => { try { this.auto = await send('POST', '/api/v1/sweeps/auto/toggle', { enabled: e.target.checked }); } catch (error) { notify(error.message, 'error'); } this.showSchedule(); });
    byId('escalation-gauge').addEventListener('click', () => byId('score-help').classList.toggle('hidden'));
    byId('btn-draw-geofence').addEventListener('click', () => (globeMap.scene.drawing ? this.cancelDrawing() : this.startDrawing()));
    byId('draw-done').addEventListener('click', () => this.finishDrawing());
    byId('draw-undo').addEventListener('click', () => { this.points.pop(); this.drawn(); });
    byId('draw-cancel').addEventListener('click', () => this.cancelDrawing());
    byId('zone-list').addEventListener('click', e => this.zoneAction(e));
    globeMap.onDraw = at => { this.points.push([+at.lng.toFixed(5), +at.lat.toFixed(5)]); this.drawn(); };
    this.fetchLatestSweep(); this.fetchZones(); this.fetchSchedule();
    setInterval(() => this.fetchSchedule(), 60000);
  }

  async fetchSchedule() { this.auto = await get('auto', '/api/v1/sweeps/auto/status').catch(() => this.auto) || this.auto; this.showSchedule(); }
  showSchedule() {
    byId('auto-sweep').checked = Boolean(this.auto?.enabled);
    byId('next-sweep').textContent = !this.auto?.enabled ? 'Switched off' : this.auto.next_sweep_at ? `Next at ${when(this.auto.next_sweep_at)}` : '';
  }

  async fetchLatestSweep() { try { const s = await get('sweep', '/api/v1/sweeps/latest'); if (s) this.show(s); } catch (error) { put(byId('sweep-deltas-list'), html`<li class="empty">${error.message}</li>`); } }

  async run() {
    const button = byId('btn-run-sweep'); button.disabled = true; button.textContent = 'Reading feeds…';
    try {
      const s = await send('POST', '/api/v1/sweeps/run', { investigation_id: 'default' });
      this.show(s); globeMap.fetchLayers(); this.notify(`Sweep finished. ${plural((s.deltas || []).length, 'change')}, ${s.sources_succeeded} of ${s.sources_polled} feeds answered.`);
    } catch (error) { this.notify(error.message, 'error'); } finally { button.disabled = false; button.textContent = 'Run a sweep now'; }
  }

  show(sweep) {
    const real = (sweep.deltas || []).filter(d => !d.title.startsWith('[Sample data]')), sample = (sweep.deltas || []).length - real.length, list = state.dataset === 'sample' ? sweep.deltas || [] : real;
    const known = sweep.sources_succeeded > 0;
    put(byId('escalation-gauge'), html`<span>Change score</span><strong>${known ? Math.round(sweep.escalation_score || 0) : 'Not known'}</strong>${known && html`<span class="quiet">of 100</span>`}`);
    put(byId('sweep-stats-summary'), html`Last sweep ${ago(sweep.completed_at || sweep.started_at)}. ${sweep.sources_succeeded} of ${sweep.sources_polled} feeds answered.${sample > 0 && state.dataset !== 'sample' && ` ${plural(sample, 'change')} in the bundled sample records ${sample === 1 ? 'is' : 'are'} left out.`}`);
    put(byId('sweep-deltas-list'), list.length ? list.map(d => html`<li><button type="button" class="row" ${d.entity_id && html`data-act="asset" data-id="${d.entity_id}"`}><span class="row-main"><span class="row-title">${d.title}</span><span class="quiet">${words(d.severity)}, ${words(d.delta_type).toLowerCase()}. ${d.description}</span></span></button></li>`) : html`<li class="empty">${known ? 'Nothing changed in the last sweep.' : 'No feed answered, so nothing can be said about changes.'}</li>`);
  }

  /* ------------------------------------------------------------ watch zones */

  async fetchZones() {
    try {
      const zones = await get('zones', '/api/v1/geofences'); if (!zones) return;
      data.geofences = zones.map(z => { let shape = z.polygon_geojson; if (typeof shape === 'string') try { shape = JSON.parse(shape); } catch { shape = null; } return { ...z, shape: shape?.coordinates ? shape : null }; });
      announce('geofences');
      put(byId('zone-list'), data.geofences.length ? data.geofences.map(z => html`<li class="item"><button type="button" class="link" data-zone="${z.geofence_id}">${z.name}</button><div class="quiet">${(z.monitored_layers || []).map(l => ({ AIRCRAFT: 'Aircraft', VESSEL: 'Ships', EARTHQUAKE: 'Earthquakes' }[l] || words(l))).join(', ')}, from ${words(z.min_severity).toLowerCase()}</div><div class="item-actions"><button type="button" class="link" data-delete-zone="${z.geofence_id}">Delete</button></div></li>`) : html`<li class="empty">No zones yet. Draw one to be told when aircraft or ships enter it.</li>`);
    } catch (error) { put(byId('zone-list'), html`<li class="empty">${error.message}</li>`); }
  }
  async zoneAction(e) {
    const { zone, deleteZone } = e.target.dataset;
    if (zone) { const ring = data.geofences.find(z => z.geofence_id === zone)?.shape?.coordinates[0]; if (ring) { const xs = ring.map(p => p[0]), ys = ring.map(p => p[1]); globeMap.flyToBox([Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)]); } }
    if (deleteZone && await confirmAction('Delete this watch zone?', 'Delete zone')) { try { await send('DELETE', `/api/v1/geofences/${deleteZone}`); this.notify('Zone deleted.'); } catch (error) { this.notify(error.message, 'error'); } this.fetchZones(); }
  }

  startDrawing() { this.points = []; globeMap.scene.drawing = true; byId('draw-bar').classList.remove('hidden'); this.drawn(); byId('hover-card').classList.add('hidden'); }
  drawn() {
    globeMap.setDraft(this.points);
    byId('draw-text').textContent = this.points.length < 3 ? `Click the corners of the zone on the map. ${3 - this.points.length} more needed.` : `${this.points.length} corners. Add more or finish.`;
    byId('draw-done').disabled = this.points.length < 3; byId('draw-undo').disabled = !this.points.length;
  }
  cancelDrawing() { globeMap.scene.drawing = false; this.points = []; globeMap.setDraft(null); byId('draw-bar').classList.add('hidden'); }
  async finishDrawing() {
    const ring = [...this.points, this.points[0]];
    const v = await ask({ title: 'Save watch zone', submit: 'Save zone', fields: [{ name: 'name', label: 'Name', required: true }, { name: 'layers', label: 'Watch for', type: 'checks', options: [['AIRCRAFT', 'Aircraft'], ['VESSEL', 'Ships'], ['EARTHQUAKE', 'Earthquakes']], value: ['AIRCRAFT', 'VESSEL', 'EARTHQUAKE'] },
      { name: 'severity', label: 'Lowest alert level', type: 'select', value: 'MEDIUM', options: [['LOW', 'Low'], ['MEDIUM', 'Medium'], ['HIGH', 'High'], ['CRITICAL', 'Critical']] }],
    save: v => { if (!v.layers.length) throw new Error('Choose at least one kind of asset.'); return send('POST', '/api/v1/geofences', { name: v.name, polygon_geojson: { type: 'Polygon', coordinates: [ring] }, monitored_layers: v.layers, min_severity: v.severity, notify_channels: ['SSE'] }); } });
    if (v) { this.notify('Zone saved. It is checked at every sweep.'); this.cancelDrawing(); this.fetchZones(); }
  }
}
export const sweepPanel = new SweepPanel();
window.sweepDeltaHud = sweepPanel;
