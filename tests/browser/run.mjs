// Runs the browser checks against a server and prints one JSON line per check. Started by tests/test_browser.py.
import { createRequire } from 'node:module';
import { execSync } from 'node:child_process';
import { checks } from './checks.mjs';

const require = createRequire(import.meta.url);
let playwright;
try { playwright = require('playwright'); } catch { playwright = require(`${execSync('npm root -g').toString().trim()}/playwright`); }

const base = process.argv[2], wanted = process.argv.slice(3), queue = Object.entries(checks).filter(([name]) => !wanted.length || wanted.includes(name));
const browser = await playwright.chromium.launch();

async function run([name, check]) {
  const contexts = [], problems = [], outside = [];
  /** Opens the page. Every console error, script error and request to another host is collected. */
  const open = async ({ sample = true, setup, ...options } = {}) => {
    const context = await browser.newContext({ viewport: { width: 1360, height: 860 }, ...options }); contexts.push(context);
    const page = await context.newPage(); page.setDefaultTimeout(15000);
    page.on('console', m => { if (m.type() === 'error') problems.push(m.text()); });
    page.on('pageerror', e => problems.push(String(e.stack || e)));
    page.on('request', r => { if (!r.url().startsWith(base) && !/^(data|blob):/.test(r.url())) outside.push(r.url()); });
    if (setup) await setup(page);
    await page.goto(base); await page.waitForSelector('body.started');
    if (sample) { await page.click('#btn-menu'); await page.click('#menu-sample'); await page.waitForFunction(async () => (await import('/assets/store.js')).data.events.length > 50); }
    return page;
  };
  try { await check({ open, base, problems, outside }); return { name, ok: true }; } catch (error) { return { name, ok: false, error: `${error.stack || error}\n${problems.join('\n')}` }; } finally { await Promise.all(contexts.map(c => c.close())); }
}
await Promise.all(Array.from({ length: 3 }, async () => { while (queue.length) console.log(JSON.stringify(await run(queue.shift()))); }));
await browser.close();
