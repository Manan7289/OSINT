// Browser and API benchmark. Runs one identical scenario against any version of the interface.
//   node scripts/benchmark/bench.mjs --repo <checkout> --out result.json [--sizes 1000,5000,10000] [--vendor <npm-dir>] [--grouping off]
// --grouping off makes the new interface draw every asset one by one, as the old one does.
// --vendor serves the pinned unpkg.com files from disk when the machine cannot reach unpkg.com.
import { spawn, spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const { chromium } = require('playwright');
const arg = (name, fallback) => { const i = process.argv.indexOf(`--${name}`); return i > 0 ? process.argv[i + 1] : fallback; };
const repo = path.resolve(arg('repo', '.'));
const sizes = arg('sizes', '1000,5000,10000').split(',').map(Number);
const vendor = arg('vendor');
const port = Number(arg('port', 8765));
const base = `http://127.0.0.1:${port}`;
const here = path.dirname(fileURLToPath(import.meta.url));
const sleep = ms => new Promise(r => setTimeout(r, ms));
const quantile = (xs, q) => { const s = [...xs].sort((a, b) => a - b); return +s[Math.min(s.length - 1, Math.floor(q * s.length))].toFixed(1); };

async function api(url, n = 12) {
  const times = []; let bytes = 0;
  for (let i = 0; i < n; i++) {
    const t = performance.now();
    const body = await (await fetch(base + url)).arrayBuffer();
    times.push(performance.now() - t); bytes = body.byteLength;
  }
  return { p50_ms: quantile(times, 0.5), p95_ms: quantile(times, 0.95), kilobytes: Math.round(bytes / 1024) };
}

async function run(size) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'lo-bench-'));
  const seeded = spawnSync('python3', [path.join(here, 'seed_db.py'), dir, String(size)], { encoding: 'utf8' });
  if (seeded.status) throw new Error(seeded.stderr);
  const env = { ...process.env, LOCALOSINT_SKIP_DOTENV: '1', LOCALOSINT_DATA_DIR: dir, LOCALOSINT_DB_PATH: path.join(dir, 'localosint.db'), OFFLINE_MODE: 'true', LOCALOSINT_PORT: String(port) };
  const started = performance.now();
  const server = spawn('python3', ['run.py'], { cwd: repo, env, stdio: 'ignore' });
  const out = { features: size, db_insert: seeded.stdout.trim() };
  let browser;
  try {
    for (;;) { try { if ((await fetch(`${base}/api/health`)).ok) break; } catch { /* not up yet */ } await sleep(25); }
    out.server_start_ms = Math.round(performance.now() - started);
    await fetch(`${base}/api/v1/sweeps/auto/toggle?enabled=false`, { method: 'POST' });
    out.api_layers = await api('/api/v1/geospatial/layers?limit=10000');
    out.api_replay = await api(`/api/v1/geospatial/replay?timestamp_iso=${encodeURIComponent(new Date().toISOString())}&window_minutes=30`);
    out.api_proximity = await api('/api/v1/geospatial/proximity?lat=50&lon=10&radius_km=300');

    browser = await chromium.launch({ args: ['--enable-precise-memory-info', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const net = { requests: 0, kilobytes: 0, external: 0 }; const errors = [];
    page.on('request', r => { net.requests++; if (!r.url().startsWith(base) && /^http/.test(r.url())) net.external++; });
    page.on('response', async r => { try { net.kilobytes += (await r.body()).length / 1024; } catch { /* aborted */ } });
    page.on('console', m => { if (m.type() === 'error' && !/ERR_FAILED|ERR_BLOCKED/.test(m.text())) errors.push(m.text().slice(0, 200)); });
    page.on('pageerror', e => errors.push(String(e).slice(0, 200)));
    await page.route(/^https?:\/\/(?!127\.0\.0\.1)/, route => {
      const m = /unpkg\.com\/([^/]+)\/(.+)$/.exec(route.request().url());
      const file = vendor && m && path.join(vendor, m[1], m[2]);
      return file && fs.existsSync(file) ? route.fulfill({ path: file, headers: { 'access-control-allow-origin': '*' } }) : route.abort();
    });
    // The original page silently caps the request at 5000 features. Ask for all of them so the scenarios match.
    await page.route(/\/api\/v1\/geospatial\/layers/, route => {
      const u = new URL(route.request().url()); if (!u.searchParams.has('limit')) u.searchParams.set('limit', '10000');
      return route.continue({ url: String(u) });
    });

    const t0 = performance.now();
    await page.goto(base);
    await page.waitForFunction(n => (window.globeMap?.layersData?.features?.length || 0) >= n, Math.floor(size * 0.9), { timeout: 60000 });
    await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
    out.page_ready_ms = Math.round(performance.now() - t0);
    await sleep(1500);
    out.network_at_load = { requests: net.requests, external: net.external, kilobytes: Math.round(net.kilobytes) };

    if (arg('grouping') === 'off') { await page.evaluate(async () => { (await import('/assets/store.js')).set({ overlays: { grouping: false } }); }); await sleep(300); }
    Object.assign(out, await page.evaluate(async () => {
      const frame = () => new Promise(r => requestAnimationFrame(r));
      const timed = async fn => { const t = performance.now(); fn(); await frame(); await frame(); return performance.now() - t; };
      const median = xs => +xs.sort((a, b) => a - b)[Math.floor(xs.length / 2)].toFixed(1);
      const g = window.globeMap, result = {};
      const many = async fn => { const xs = []; for (let i = 0; i < 5; i++) xs.push(await timed(() => fn(i))); return median(xs); };
      result.refresh_render_ms = await many(() => (g.setLayers ? g.setLayers(g.layersData) : g.renderLayers()));
      result.toggle_layer_ms = await many(i => g.toggleLayer('VESSEL', i % 2 === 1));
      g.toggleLayer('VESSEL', true);
      result.dom_nodes = document.getElementsByTagName('*').length;
      const pan = async ms => {
        const xs = []; const end = performance.now() + ms; let last = performance.now(), i = 0;
        while (performance.now() < end) {
          g.map2D.panBy([Math.sin(i / 10) * 24, Math.cos(i / 10) * 12], { animate: false }); i++;
          await frame(); const n = performance.now(); xs.push(n - last); last = n;
        }
        const s = [...xs].sort((a, b) => a - b);
        return { fps: +(1000 * xs.length / xs.reduce((a, b) => a + b, 0)).toFixed(1), frame_p95_ms: +s[Math.floor(s.length * 0.95)].toFixed(1) };
      };
      result.pan_2d = await pan(3000);
      return result;
    }));
    out.zoom_2d = await page.evaluate(async () => {
      const xs = []; let last = performance.now(); const end = last + 2500; const g = window.globeMap;
      g.map2D.setZoom(g.map2D.getZoom() + 2, { animate: true }); setTimeout(() => g.map2D.setZoom(g.map2D.getZoom() - 2, { animate: true }), 1200);
      while (performance.now() < end) { await new Promise(r => requestAnimationFrame(r)); const n = performance.now(); xs.push(n - last); last = n; }
      return { fps: +(1000 * xs.length / xs.reduce((a, b) => a + b, 0)).toFixed(1), longest_frame_ms: +Math.max(...xs).toFixed(0) };
    });
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('HeapProfiler.collectGarbage');
    out.heap_2d_mb = +(await page.evaluate(() => performance.memory.usedJSHeapSize / 1048576)).toFixed(1);
    if (arg('no3d') === undefined) {
      const t = performance.now();
      await page.evaluate(async () => { await window.globeMap.switchMode('3D'); });
      await page.waitForFunction(() => document.querySelector('#globe-3d canvas'), null, { timeout: 60000 });
      await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
      out.first_switch_to_3d_ms = Math.round(performance.now() - t);
      await sleep(1500);
      out.globe_3d = await page.evaluate(async () => {
        const g = window.globeMap.globe3D; const xs = []; const calls = [];
        window.globeMap.globe?.wake?.(6000);      // the new globe rests when nothing moves
        let last = performance.now(), i = 0; const end = last + 4000;
        while (performance.now() < end) {
          g.pointOfView({ lat: 20, lng: (i++ * 2) % 360 - 180, altitude: 2 });
          await new Promise(r => requestAnimationFrame(r)); const n = performance.now(); xs.push(n - last); last = n;
          calls.push(g.renderer().info.render.calls);
        }
        return { fps: +(1000 * xs.length / xs.reduce((a, b) => a + b, 0)).toFixed(1), draw_calls: Math.max(...calls) };
      });
      await cdp.send('HeapProfiler.collectGarbage');
      out.heap_3d_mb = +(await page.evaluate(() => performance.memory.usedJSHeapSize / 1048576)).toFixed(1);
    }
    out.console_errors = [...new Set(errors)];
  } finally {
    await browser?.close(); server.kill();
    await new Promise(r => (server.exitCode !== null || server.signalCode ? r() : server.once('exit', r)));
    fs.rmSync(dir, { recursive: true, force: true });
  }
  return out;
}

const report = {
  environment: { cpu: os.cpus()[0].model, cores: os.cpus().length, memory_gb: Math.round(os.totalmem() / 2 ** 30), renderer: 'headless Chromium, software WebGL (SwiftShader)', node: process.version },
  runs: [],
};
for (const size of sizes) { report.runs.push(await run(size)); fs.writeFileSync(arg('out', 'bench.json'), JSON.stringify(report, null, 2)); }
console.log(JSON.stringify(report, null, 1));
