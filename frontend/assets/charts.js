/** Small charts. Values are plain counts from stored records, and every bar says its value on hover. */
import { html, plural, when } from './html.js';
import { colourOf } from './style.js';

/** Counts over time. `limit` gives several charts one common scale, so they can be compared. */
export function bars(series, { from, minutes, category, limit = Math.max(1, ...series), height = 30, unit = 'event', name = '' }) {
  const n = series.length, step = 240 / n, gap = Math.min(1.2, step * 0.25), start = +new Date(from), total = series.reduce((a, b) => a + b, 0);
  return html`<svg class="bars" viewBox="0 0 240 ${height}" preserveAspectRatio="none" role="img" aria-label="${name}: ${plural(total, unit)} since ${when(from)}, at most ${Math.max(...series)} in one step">
    ${series.map((v, i) => { const h = v ? Math.max(2, v / limit * (height - 2)) : 0; return html`<g data-tip="${plural(v, unit)}, from ${when(new Date(start + i * minutes * 60000))}"><rect x="${(i * step).toFixed(2)}" y="0" width="${step.toFixed(2)}" height="${height}" fill="transparent"/>${v > 0 && html`<rect x="${(i * step + gap / 2).toFixed(2)}" y="${(height - h).toFixed(1)}" width="${(step - gap).toFixed(2)}" height="${h.toFixed(1)}" fill="${category ? colourOf(category) : 'currentColor'}"/>`}</g>`; })}
    <line x1="0" x2="240" y1="${height - 0.5}" y2="${height - 0.5}" class="axis"/></svg>`;
}

/** Two periods side by side for one category. */
export function pair(now, before, limit, category) {
  const width = v => `${v ? Math.max(1.5, v / Math.max(1, limit) * 100) : 0}%`;
  return html`<div class="pair"><div><i style="width:${width(now)};background:${colourOf(category)}"></i><b>${now}</b></div><div><i class="before" style="width:${width(before)}"></i><b>${before}</b></div></div>`;
}

/** Belief, disbelief and uncertainty always add up to one, so they share one bar. */
export function opinion({ belief, disbelief, uncertainty }) {
  const parts = [['supported', belief], ['contradicted', disbelief], ['unknown', uncertainty]];
  return html`<div class="opinion" role="img" aria-label="${parts.map(([k, v]) => `${k} ${Math.round(v * 100)}%`).join(', ')}">${parts.map(([k, v]) => v > 0 && html`<i class="${k}" style="flex:${v}"></i>`)}</div>
    <dl class="opinion-key">${parts.map(([k, v]) => html`<div><dt><i class="${k}"></i>${k[0].toUpperCase() + k.slice(1)}</dt><dd>${v.toFixed(2)}</dd></div>`)}</dl>`;
}
