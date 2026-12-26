/** Requests. A newer request with the same key cancels the older one, so a slow answer never replaces a newer one. */
import { announce, data, state } from './store.js';

const running = new Map();

export class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

async function explain(response) {
  let detail = '';
  try { const body = await response.json(); detail = typeof body.detail === 'string' ? body.detail : body.detail?.[0]?.msg || body.message || ''; } catch { /* not JSON */ }
  return new ApiError(detail || `The server answered ${response.status}`, response.status);
}

function connection(down) {
  if (data.serverDown !== down) { data.serverDown = down; announce('serverDown'); }
}

export function address(path, params = {}) {
  const query = new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== ''));
  return String(query) ? `${path}?${query}` : path;
}

/** Adds the dataset and the replayed moment, so nothing recorded later than that moment is returned. */
export const intel = (path, params = {}) => address(`/api/v1/intel${path}`, { dataset: state.dataset === 'live' ? undefined : state.dataset, at: state.at, ...params });

/** Resolves to undefined when a newer request with the same key took over. */
export async function get(key, url) {
  running.get(key)?.abort();
  const control = new AbortController();
  running.set(key, control);
  try {
    const response = await fetch(url, { signal: control.signal });
    connection(false);
    if (!response.ok) throw await explain(response);
    const body = await response.json();
    return running.get(key) === control ? body : undefined;
  } catch (error) {
    if (control.signal.aborted) return undefined;
    if (error instanceof ApiError) throw error;
    connection(true);
    throw new ApiError('The local server does not answer. Check that it is still running.', 0);
  } finally {
    if (running.get(key) === control) running.delete(key);
  }
}
export const cancel = key => { running.get(key)?.abort(); running.delete(key); };

export async function send(method, url, body) {
  let response;
  try {
    response = await fetch(url, { method, headers: body === undefined ? {} : { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch { connection(true); throw new ApiError('The local server does not answer. Check that it is still running.', 0); }
  if (!response.ok) throw await explain(response);
  return response.json();
}
