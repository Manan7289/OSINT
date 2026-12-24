/**
 * frontend/assets/html.js - Safe HTML helpers. Loaded before the other scripts.
 * Names, titles and file names come from public feeds and uploads, so they are never trusted.
 */

const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/** Escapes a value for use in HTML text or a quoted attribute. */
window.esc = value => String(value ?? '').replace(/[&<>"']/g, ch => HTML_ESCAPES[ch]);

/** Shows Markdown in an element. Falls back to plain text if a library did not load. */
window.renderMarkdown = (element, markdown) => {
  if (typeof marked !== 'undefined' && typeof DOMPurify !== 'undefined') {
    element.innerHTML = DOMPurify.sanitize(marked.parse(markdown));
  } else {
    element.textContent = markdown;
  }
};

/** Badge style for a telemetry status, so only current data looks live. */
window.statusClass = status => ({ LIVE: 'live', ORBITAL_PROPAGATED: 'sgp4', HISTORICAL: 'historical' }[status] || 'bootstrap');
