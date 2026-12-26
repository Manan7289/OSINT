/** The activity strip: one lane per category, a playhead, and playback of what was known at each moment. */
import { byId, debounce, html, plural, put, when } from './html.js';
import { data, isShown, onChange, set, state } from './store.js';
import { chart, chip, colourOf, icon, labelOf } from './style.js';

const LANE = 15;
const SPEEDS = [[1, '1 h per step'], [6, '6 h per step'], [24, '1 day per step']];

class Timeline {
  constructor() { this.playing = false; this.speed = 6; }
  get slider() { return byId('scrubber-slider'); }

  init() {
    this.canvas = byId('strip');
    put(byId('select-playback-speed'), SPEEDS.map(([v, label]) => html`<option value="${v}" ${v === this.speed && 'selected'}>${label}</option>`));
    byId('select-playback-speed').addEventListener('change', e => { this.speed = +e.target.value; });
    byId('btn-timeline-play').addEventListener('click', () => this.togglePlay());
    byId('btn-timeline-live').addEventListener('click', () => this.returnToLive());
    this.slider.addEventListener('input', () => { this.stop(); this.readout(this.moment()); this.commit(); });
    this.slider.addEventListener('pointermove', e => this.hint(e));
    this.slider.addEventListener('pointerleave', () => byId('strip-tip').classList.add('hidden'));
    new ResizeObserver(() => this.draw()).observe(byId('strip-wrap'));
    onChange(keys => { if (['timeline', 'hidden', 'theme', 'categories', 'at', 'layout', 'hours', 'dataset'].some(k => keys.has(k))) this.sync(); });
    this.sync();
  }

  /** The slider counts minutes back from the end of the strip. */
  end() { return data.timeline ? +new Date(data.timeline.to) : Date.now(); }
  moment() { const back = +this.slider.value; return back > -this.step() / 2 ? null : new Date(this.end() + back * 60000).toISOString(); }
  step() { return Math.max(1, state.hours * 60 / 672); }
  commit = debounce(() => set({ at: this.moment() }), 160);

  sync() {
    const { slider } = this;
    slider.min = -state.hours * 60; slider.max = 0; slider.step = this.step();
    if (document.activeElement !== slider || this.playing || !state.at) slider.value = state.at ? (new Date(state.at) - this.end()) / 60000 : 0;
    this.readout(state.at); this.draw();
  }

  readout(at) {
    byId('timeline-time-display').textContent = at ? when(at) : 'Now';
    byId('timeline-status-badge').textContent = at ? 'Replay: only what was known then' : '';
    this.slider.setAttribute('aria-valuetext', at ? when(at) : 'Now');
    byId('btn-timeline-live').disabled = !at;
    document.body.classList.toggle('replaying', Boolean(at));
  }

  togglePlay() { if (this.playing) this.stop(); else this.play(); }
  play() {
    this.playing = true; this.button();
    if (!state.at) set({ at: new Date(this.end() - state.hours * 3600000 + 60000).toISOString() });
    this.next();
  }
  stop() { this.playing = false; clearTimeout(this.timer); this.button(); }
  button() { put(byId('btn-timeline-play'), icon(this.playing ? 'pause' : 'play')).setAttribute('aria-label', this.playing ? 'Pause replay' : 'Play the period'); }

  /** A step waits until the previous moment is loaded, so requests never pile up. */
  next() {
    this.timer = setTimeout(() => {
      if (!this.playing) return;
      if (data.loading) { this.next(); return; }
      const at = +new Date(state.at) + this.speed * 3600000;
      if (at >= this.end()) { this.returnToLive(); return; }
      set({ at: new Date(at).toISOString() }); this.next();
    }, 700);
  }
  returnToLive() { this.stop(); set({ at: null }); this.slider.value = 0; }

  lanes() { return Object.keys(data.categories).filter(c => c !== 'MISINFORMATION' && isShown(c)); }

  draw() {
    const { canvas } = this, wrap = byId('strip-wrap'), w = wrap.clientWidth, open = state.layout.dockOpen && innerWidth > 760, lanes = this.lanes(), h = open ? lanes.length * LANE + 16 : 34;
    if (!w || !data.timeline) return;
    const ratio = Math.min(2, window.devicePixelRatio || 1), c = canvas.getContext('2d'), t = chart(), { series, from, bucket_minutes: minutes } = data.timeline;
    canvas.width = w * ratio; canvas.height = h * ratio; canvas.style.height = `${h}px`; wrap.style.height = `${h}px`; c.setTransform(ratio, 0, 0, ratio, 0, 0);
    put(byId('lane-names'), open ? lanes.map(k => html`<li>${chip(k, false)}${labelOf(k)}</li>`) : html`<li class="all">All categories</li>`);
    const n = Object.values(series)[0]?.length || 168, step = w / n, floor = h - 14, bar = Math.max(1, step - 1);
    c.fillStyle = t.muted; c.font = '11px "Atkinson Next", sans-serif'; c.textBaseline = 'bottom'; c.strokeStyle = t.graticule; c.lineWidth = 1;
    const start = +new Date(from), hours = state.hours, tick = hours <= 24 ? 3 : hours <= 72 ? 12 : hours <= 168 ? 24 : hours <= 720 ? 96 : 336;
    for (let at = Math.ceil(start / 86400000) * 86400000 - 86400000; at < this.end(); at += tick * 3600000) {
      const x = (at - start) / (hours * 3600000) * w; if (x < 0 || x > w - 46) continue;
      const date = new Date(at); c.beginPath(); c.moveTo(x + 0.5, 0); c.lineTo(x + 0.5, h - 14); c.stroke();
      c.fillText(tick < 24 && date.getUTCHours() ? `${String(date.getUTCHours()).padStart(2, '0')}:00` : `${date.getUTCDate()} ${date.toLocaleString('en-GB', { month: 'short', timeZone: 'UTC' })}`, x + 3, h);
    }
    if (open) {
      const most = Math.max(1, ...lanes.flatMap(k => series[k] || []));
      lanes.forEach((k, row) => {
        c.fillStyle = colourOf(k);
        (series[k] || []).forEach((v, i) => { if (v) { const tall = Math.max(3, v / most * (LANE - 3)); c.fillRect(i * step, (row + 1) * LANE - tall - 1, bar, tall); } });
      });
    } else {
      const sums = Array.from({ length: n }, (_, i) => lanes.reduce((a, k) => a + (series[k]?.[i] || 0), 0)), most = Math.max(1, ...sums);
      c.fillStyle = t.muted; sums.forEach((v, i) => { if (v) { const tall = Math.max(2, v / most * floor); c.fillRect(i * step, floor - tall, bar, tall); } });
    }
    if (state.at) {        // what came after the replayed moment is only hinted at
      const x = (new Date(state.at) - start) / (hours * 3600000) * w;
      c.globalAlpha = 0.75; c.fillStyle = getComputedStyle(document.documentElement).getPropertyValue('--surface'); c.fillRect(x, 0, w - x, floor);
    }
  }

  hint(e) {
    if (!data.timeline) return;
    const tip = byId('strip-tip'), box = byId('strip-wrap').getBoundingClientRect(), { series, from, bucket_minutes: minutes } = data.timeline, n = Object.values(series)[0]?.length || 1;
    const i = Math.max(0, Math.min(n - 1, Math.floor((e.clientX - box.left) / box.width * n))), rows = this.lanes().filter(k => series[k]?.[i]);
    put(tip, html`<strong>${when(new Date(+new Date(from) + i * minutes * 60000))}</strong>${rows.map(k => html`<div class="hover-row">${chip(k, false)}<span>${labelOf(k)}</span><span class="quiet">${plural(series[k][i], 'event')}</span></div>`)}${!rows.length && html`<div class="quiet">No events recorded in this step</div>`}`);
    tip.classList.remove('hidden'); tip.style.left = `${Math.max(4, Math.min(box.width - tip.offsetWidth - 4, e.clientX - box.left - tip.offsetWidth / 2))}px`;
  }
}
export const timeline = new Timeline();
window.timeline4D = timeline;
