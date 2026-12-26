/** Safe HTML, formatting and lazy loading. Names and titles come from public feeds, so they are never trusted. */

const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/** The one place where text becomes safe HTML. */
export const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, ch => ESCAPES[ch]);

class SafeHtml { constructor(text) { this.text = text; } }

const render = value => {
  if (value instanceof SafeHtml) return value.text;
  if (Array.isArray(value)) return value.map(render).join('');
  return value === false || value == null ? '' : escapeHtml(value);
};

/** Tagged template: every inserted value is escaped unless it is itself the result of html`...`. */
export const html = (strings, ...values) => new SafeHtml(strings.reduce((out, part, i) => out + render(values[i - 1]) + part));

export const put = (element, content) => { if (element) element.innerHTML = render(content); return element; };

export const byId = id => document.getElementById(id);

/** Only web links are followed. Feeds can contain other schemes. */
export const webUrl = url => (/^https?:\/\//i.test(url || '') ? url : '');

export const link = (url, text) => (webUrl(url)
  ? html`<a href="${url}" target="_blank" rel="noopener noreferrer">${text}</a>` : html`${text}`);

const scripts = new Map();
/** Loads a bundled library the first time it is needed. */
export function loadScript(name) {
  if (!scripts.has(name)) {
    scripts.set(name, new Promise((resolve, reject) => {
      const tag = document.createElement('script');
      tag.src = `/assets/vendor/${name}`;
      tag.onload = resolve;
      tag.onerror = () => { scripts.delete(name); reject(new Error(`Could not load ${name}`)); };
      document.head.append(tag);
    }));
  }
  return scripts.get(name);
}

export async function renderMarkdown(element, markdown) {
  element.textContent = markdown;
  try {
    await Promise.all([loadScript('marked.min.js'), loadScript('purify.min.js')]);
    element.innerHTML = window.DOMPurify.sanitize(window.marked.parse(markdown));
  } catch { /* the plain text stays */ }
}

const DAY = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });
const CLOCK = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', timeZone: 'UTC' });

/** "25 Dec, 19:49 UTC", with the year when it is not the current one. */
export function when(iso) {
  const date = new Date(iso);
  if (!iso || Number.isNaN(+date)) return 'Not recorded';
  const year = date.getUTCFullYear() === new Date().getUTCFullYear() ? '' : ` ${date.getUTCFullYear()}`;
  return `${DAY.format(date)}${year}, ${CLOCK.format(date)} UTC`;
}
export const day = iso => (iso ? DAY.format(new Date(iso)) : 'Not recorded');

/** "4 min ago", measured against `now` so that a replay shows the age at that time. */
export function ago(iso, now = Date.now()) {
  const minutes = Math.round((now - new Date(iso)) / 60000);
  if (!iso || Number.isNaN(minutes)) return 'time not recorded';
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 48 * 60) return `${Math.round(minutes / 60)} h ago`;
  return `${Math.round(minutes / 1440)} days ago`;
}

export const plural = (n, one, many = `${one}s`) => `${Number(n).toLocaleString('en-GB')} ${n === 1 ? one : many}`;

/** "AIR_STRIKE" becomes "Air strike". */
export const words = code => { const text = String(code || '').replaceAll('_', ' ').toLowerCase(); return text.charAt(0).toUpperCase() + text.slice(1); };

export const position = (lat, lon) => `${Math.abs(lat).toFixed(3)}° ${lat < 0 ? 'S' : 'N'}, ${Math.abs(lon).toFixed(3)}° ${lon < 0 ? 'W' : 'E'}`;

export function debounce(fn, wait) {
  let timer;
  return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), wait); };
}
