import assert from 'node:assert/strict';

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const globe = async page => { await page.click('#btn-mode-3d'); await page.waitForFunction(() => window.globeMap.globe?.hits?.length > 0); };
/** Runs in the page with the modules of the page. */
const inPage = (page, fn, arg) => page.evaluate(`(async () => { const { data, state, set } = await import('/assets/store.js'); return (${fn})({ data, state, set }, ${JSON.stringify(arg ?? null)}); })()`);
/** Names of everything drawn inside a box of the map, with groups taken apart. */
const drawn = (page, box) => inPage(page, ({ state }, [w, s, e, n]) => {
  const { flat, globe } = window.globeMap, view = state.mode === '3D' ? globe : flat;
  const ids = view.hits.flatMap(h => (h.records || [h.record]).map(r => ({ id: r.event_id || r.entity_id || r.id, lat: r.lat ?? h.lat, lon: r.lon ?? h.lng })));
  return [...new Set(ids.filter(r => r.lon > w && r.lon < e && r.lat > s && r.lat < n).map(r => r.id))].sort();
}, box);

export const checks = {
  async loads_without_errors_or_outside_requests({ open, problems, outside }) {
    const page = await open({ sample: false });
    for (const name of ['events', 'news', 'claims', 'watch', 'sweeps', 'sources', 'saved', 'layers']) { await page.click(`[data-panel=${name}]`); await page.waitForSelector(`#panel-${name}:not(.hidden)`); }
    await page.click('#btn-mode-3d'); await page.waitForFunction(() => window.globeMap.globe?.shown); await page.click('#btn-mode-2d');
    await page.keyboard.press('b'); await page.waitForSelector('#modal-briefing[open] .lead');
    assert.deepEqual(problems, []); assert.deepEqual(outside, []);
  },

  async live_view_says_that_nothing_is_known_and_holds_no_samples({ open }) {
    const page = await open({ sample: false });
    assert.match(await page.textContent('#status'), /Offline/);
    assert.ok(await page.isHidden('#sample-banner'));
    assert.equal(await inPage(page, ({ data }) => data.events.filter(e => /sample/i.test(e.event_id + e.title)).length), 0);
    assert.match(await page.textContent('#inspector-body'), /Nothing can be said|No source/);
  },

  async reports_known_only_by_country_get_no_marker({ open, base }) {
    const add = async (title, extra) => { const r = await fetch(`${base}api/v1/intel/events`, { method: 'POST', headers: { 'Content-Type': 'application/json', Origin: base.slice(0, -1) }, body: JSON.stringify({ category: 'POLITICAL', title, event_time: new Date(Date.now() - 3600000).toISOString(), severity: 0.5, evidence: [{ source_name: 'Test', url: 'https://example.org/p', title, reliability: 'C' }], ...extra }) }); assert.ok(r.ok, await r.text()); };
    await add('Somewhere in Peru', { lat: -9.2, lon: -75, precision: 'COUNTRY' }); await add('In Lima', { lat: -12.05, lon: -77.04, precision: 'CITY' });
    const page = await open({ sample: false }); await page.waitForFunction(() => window.globeMap.scene.events.length >= 2);
    const titles = await page.evaluate(() => window.globeMap.scene.eventItems.map(i => i.e.title)); assert.ok(titles.includes('In Lima')); assert.ok(!titles.includes('Somewhere in Peru'));
    await page.click('[data-panel=events]'); await page.click('#event-list button:has-text("Somewhere in Peru")'); await page.waitForFunction(() => /Only the country is known/.test(document.querySelector('#inspector-body').textContent));
    assert.equal(await page.locator('#inspector [data-act=fly]').count(), 0); assert.equal(await page.evaluate(() => window.globeMap.scene.selected), 'PE');
  },

  async reports_left_out_are_counted_and_can_be_read({ open }) {
    const lead = { event_id: 'gdelt:x', category: 'CONFLICT', event_type: 'ARMED_CLASH', title: 'Fighting reported: Copenhagen, Denmark', event_time: new Date(Date.now() - 7200000).toISOString(), severity: 0.65, severity_basis: 'Fixed', lat: 55.68, lon: 12.57, precision: 'CITY', country: 'DK', place: 'Copenhagen, Denmark', status: 'ENDED',
      confidence: { level: 'LOW', score: 0.4, independent_sources: 1, contradicting_sources: 0 }, freshness: { level: 'FRESH', decay: 1, age_hours: 2 }, lead: true, check: { rule: 'KIND', text: 'No article behind this report names armed conflict in its address.' }, evidence: [], reports: [], revisions: [], nearby: [], state: 'LIVE' };
    const page = await open({ sample: false }), json = body => ({ contentType: 'application/json', body: JSON.stringify(body) });
    await page.route('**/intel/leads?**', r => r.fulfill(json({ leads: [lead], total: 1, by_category: { CONFLICT: 1 } }))); await page.route('**/intel/events/gdelt*', r => r.fulfill(json(lead)));
    await page.route('**/intel/events?**', async r => { const answer = await r.fetch(), body = await answer.json(); body.leads = { total: 1, by_category: { CONFLICT: 1 } }; await r.fulfill(json(body)); });
    await page.click('[data-panel=events]'); await page.click('[data-hours="72"]'); await page.waitForSelector('#event-leads button'); assert.match(await page.textContent('#event-leads'), /1 machine-read report left out/);
    await page.click('#event-leads button'); await page.click('#inspector-body .row:has-text("Copenhagen")'); await page.waitForSelector('#inspector-body .notice');
    assert.match(await page.textContent('#inspector-body .notice'), /not counted as an event.*names armed conflict/s);
    assert.ok(!(await page.evaluate(() => window.globeMap.scene.events.some(e => e.event_id === 'gdelt:x'))));
  },

  async map_and_globe_draw_the_same_set_for_every_filter({ open }) {
    const page = await open(), box = [22, 2, 48, 28];
    const settings = [{}, { hidden: { CONFLICT: true } }, { filters: { minSeverity: 0.6 } }, { filters: { minSeverity: 0, confidence: 'HIGH' } }, { filters: { confidence: 'LOW', violence: 'REPORTED' } }, { hidden: { CONFLICT: false }, layers: { SATELLITE: false, VESSEL: false } }, { overlays: { events: false } }];
    const look = async () => { await page.evaluate(() => window.globeMap.flyTo(15, 35, 5)); await sleep(1700); };
    const flat = [], round = [];
    await look(); for (const s of settings) { await inPage(page, ({ set }, v) => set(v), s); await sleep(150); flat.push(await drawn(page, box)); }
    await page.evaluate(() => window.globeMap.switchMode('3D')); await inPage(page, ({ set }) => set({ hidden: { CONFLICT: false }, overlays: { events: true }, layers: { SATELLITE: true, VESSEL: true }, filters: { minSeverity: 0, confidence: 'LOW', violence: 'ANY' } }));
    await look(); for (const s of settings) { await inPage(page, ({ set }, v) => set(v), s); await sleep(250); round.push(await drawn(page, box)); }
    assert.ok(flat[0].length > 8); assert.notDeepEqual(flat[0], flat[1]);
    assert.ok(await page.evaluate(async () => { const { eventCircles } = await import('/assets/circles.js'), e = window.globeMap.scene.events; return eventCircles(e, 4) === eventCircles(e, 4.1); }), 'both views get the same circles');
    flat.forEach((ids, i) => assert.deepEqual(round[i], ids, `filter ${JSON.stringify(settings[i])}`));
  },

  async events_are_points_or_circles_and_no_country_is_filled({ open }) {
    const page = await open(); await page.click('[data-hours="168"]'); await inPage(page, ({ data }) => new Promise(done => { const look = () => (data.events.length > 100 && !data.loading ? setTimeout(done, 300) : setTimeout(look, 50)); look(); }));
    const circles = zoom => page.evaluate(async z => (await import('/assets/circles.js')).eventCircles(window.globeMap.scene.events, z).map(c => ({ lat: c.lat, lon: c.lon, km: c.km, n: c.events.length, places: c.events.map(e => [e.lat, e.lon, e.precision]) })), zoom);
    const wide = await circles(2.6), close = await circles(8); assert.ok(wide.length > 5);
    for (const c of [...wide, ...close]) {
      assert.ok(c.n > 1); assert.ok(c.places.every(p => ['EXACT', 'CITY', 'AREA'].includes(p[2])));
      for (const [lat, lon] of c.places) assert.ok(Math.hypot((lat - c.lat) * 111.2, (lon - c.lon) * 111.2 * Math.cos(c.lat * Math.PI / 180)) <= c.km * 1.05, 'the circle encloses its events');
    }
    assert.ok(close.every(c => c.km < 135)); assert.ok(Math.max(...wide.map(c => c.km)) > 300);
    // The colour of the ground in Ukraine far from any circle is the same with and without the layer
    await page.evaluate(() => window.globeMap.flyTo(49, 32, 5.5)); await sleep(1500);
    const tones = on => page.evaluate(async v => { (await import('/assets/store.js')).set({ overlays: { regions: v } }); await new Promise(r => setTimeout(r, 300)); const { map, areas, view } = window.globeMap.flat, { eventCircles } = await import('/assets/circles.js'), all = eventCircles(window.globeMap.scene.events, view.zoom);
      const seen = { inside: [], outside: [] }, far = (a, b) => Math.hypot((a[0] - b.lat) * 111.2, (a[1] - b.lon) * 111.2 * Math.cos(a[0] * Math.PI / 180));
      for (let lat = 46.7; lat < 51.4; lat += 0.35) for (let lon = 25; lon < 39; lon += 0.45) { const near = Math.min(...all.map(c => far([lat, lon], c) - c.km)), p = map.latLngToLayerPoint([lat, lon]).subtract(view.corner);
        if (Math.abs(near) > 12) seen[near < 0 ? 'inside' : 'outside'].push([...areas.getImageData(Math.round(p.x * view.ratio), Math.round(p.y * view.ratio), 1, 1).data].join()); }
      return seen; }, on);
    const shown = await tones(true), bare = await tones(false);
    assert.ok(shown.inside.length > 3 && shown.outside.length > 30); assert.deepEqual(shown.outside, bare.outside); assert.notDeepEqual(shown.inside, bare.inside);
    const badge = await inPage(page, ({ data }) => import('/assets/store.js').then(m => m.areaBadges(data.regions.get('IR')).map(c => c.category))); assert.ok(badge.includes('CONNECTIVITY'));
  },

  async overlapping_categories_are_all_shown({ open }) {
    const page = await open();
    await page.evaluate(() => window.globeMap.flyTo(-10, -52, 3.6)); await sleep(1400);
    const views = await inPage(page, ({ data }) => data.regions.get('BR').categories.map(c => c.category));
    assert.ok(views.includes('MISINFORMATION') && views.includes('ENVIRONMENT'));
    const at = await page.evaluate(() => { const p = window.globeMap.map2D.latLngToContainerPoint([-14, -44]), b = document.querySelector('#map-2d').getBoundingClientRect(); return [b.x + p.x, b.y + p.y]; });
    await page.mouse.move(at[0] - 3, at[1]); await page.mouse.move(...at); await page.waitForSelector('#hover-card:not(.hidden)');
    const card = await page.textContent('#hover-card'); assert.match(card, /Brazil/); assert.match(card, /Misinformation/); assert.match(card, /Wildfires/);
    await page.mouse.click(...at); await page.waitForFunction(() => document.querySelector('#inspector-title').textContent === 'Brazil' && /Developments/.test(document.querySelector('#inspector-body').textContent));
    const text = await page.textContent('#inspector-body');
    for (const part of [/Summary/, /By category/, /Developments/, /independent/, /Confidence/, /Freshness/, /before/i, /against [\d.]+ expected/]) assert.match(text, part);
  },

  async replay_shows_nothing_from_the_future({ open }) {
    const page = await open();
    for (const back of [6000, 2880, 700]) {
      await page.evaluate(v => { const s = document.querySelector('#scrubber-slider'); s.value = -v; s.dispatchEvent(new Event('input')); s.dispatchEvent(new Event('change')); }, back);
      await page.waitForFunction(v => import('/assets/store.js').then(({ data, state }) => state.at && Math.abs((Date.now() - new Date(state.at)) / 60000 - v) < 60 && data.shownAt === state.at), back);
      const late = await inPage(page, ({ data, state }) => ({ events: data.events.length, late: data.events.filter(e => e.event_time > state.at).length, before: state.at }));
      assert.ok(late.events > 0); assert.equal(late.late, 0);
    }
    assert.match(await page.textContent('#timeline-status-badge'), /only what was known/);
    await page.click('#btn-timeline-live'); await page.waitForFunction(() => import('/assets/store.js').then(({ state }) => !state.at));
  },

  async a_late_answer_never_replaces_a_newer_one({ open }) {
    const page = await open(); let n = 0;
    await page.route(/\/intel\/(regions|events)\?|geospatial\/replay/, async route => { const wait = [900, 700, 500, 300, 200, 100][Math.floor(n++ / 3)] ?? 50; await sleep(wait); await route.continue().catch(() => {}); });
    const targets = [9000, 7000, 5000, 3000, 2000, 1000];
    for (const v of targets) { await inPage(page, ({ set }, minutes) => set({ at: new Date(Date.now() - minutes * 60000).toISOString() }), v); await sleep(45); }
    await sleep(1800);
    const end = await inPage(page, ({ data, state }) => ({ at: state.at, shown: data.shownAt, newest: data.events.map(e => e.event_time).sort().at(-1), loading: data.loading }));
    assert.equal(end.shown, end.at); assert.ok(end.newest <= end.at); assert.ok(!end.loading);
    assert.ok(new Date(end.at) - new Date(end.newest) < 86400000 * 1.5, 'the events belong to the last chosen moment');
  },

  async the_inspector_keeps_what_was_opened_last({ open }) {
    const page = await open(), title = () => page.textContent('#inspector-title');
    const show = id => page.evaluate(v => { import('/assets/inspector.js').then(m => { m.open({ type: 'region', id: v }); }); }, id);
    await page.route('**/intel/regions/BR?**', async route => { await sleep(500); await route.continue().catch(() => {}); });
    await show('BR'); await sleep(80); await show('JP');
    await page.waitForFunction(() => /Coverage/.test(document.querySelector('#inspector-body').textContent)); await sleep(700);
    assert.equal(await title(), 'Japan');
    // New data that arrives while an area is loading must not bring the former one back
    await show('BR'); await sleep(80); await page.evaluate(() => import('/assets/store.js').then(m => m.announce('summary')));
    await page.waitForFunction(() => /Coverage/.test(document.querySelector('#inspector-body').textContent)); assert.equal(await title(), 'Brazil');
  },

  async an_outage_is_shown_and_the_last_data_stays({ open, problems }) {
    const page = await open(), before = await inPage(page, ({ data }) => data.events.length);
    await page.route('**/api/**', route => route.abort()); await page.click('[data-hours="72"]');
    await page.waitForSelector('#error-banner:not(.hidden)'); assert.match(await page.textContent('#error-text'), /does not answer/);
    assert.equal(await inPage(page, ({ data }) => data.events.length), before); assert.match(await page.textContent('#status'), /not reachable/);
    await page.unroute('**/api/**'); await page.click('#btn-retry'); await page.waitForSelector('#error-banner', { state: 'hidden' });
    assert.ok(problems.every(p => /ERR_FAILED/.test(p)));
  },

  async a_server_error_is_shown_as_an_error({ open }) {
    const page = await open();
    await page.route('**/intel/regions/**', route => route.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"Database is locked"}' }));
    await page.click('#inspector-body [data-act=region]'); await page.waitForFunction(() => /locked/.test(document.querySelector('#inspector-body').textContent));
    await page.unroute('**/intel/regions/**'); await page.click('#inspector-body [data-act=retry]'); await page.waitForFunction(() => /By category/.test(document.querySelector('#inspector-body').textContent));
  },

  async many_assets_and_repeated_mode_switches({ open, problems }) {
    const page = await open({ sample: false });
    const load = count => inPage(page, (_, n) => window.globeMap.setLayers({ features: Array.from({ length: n }, (_, i) => ({ geometry: { type: 'Point', coordinates: [(i * 137.508) % 360 - 180, Math.asin(2 * (i + 0.5) / n - 1) * 57.29] }, properties: { entity_id: `aircraft:${i}`, layer_type: i % 3 ? 'AIRCRAFT' : 'VESSEL', display_label: `A${i}`, heading: i % 360, telemetry_status: 'LIVE', observed_at: new Date().toISOString() } })) }), count);
    await page.route('**/geospatial/**', route => route.fulfill({ json: { features: [] } }).catch(() => {})); await inPage(page, () => { window.globeMap.fetchLayers = async () => {}; });
    await load(10000); await sleep(200); const total = () => page.evaluate(() => { const { flat, globe } = window.globeMap, v = document.querySelector('#map-2d').classList.contains('hidden') ? globe : flat; return v.hits.reduce((a, h) => a + (h.type === 'assets' ? h.records.length : h.type === 'asset' ? 1 : 0), 0); });
    assert.ok(await total() > 2000); await globe(page); const nodes = await page.evaluate(() => [document.querySelectorAll('*').length, document.querySelectorAll('canvas').length]);
    for (let i = 0; i < 5; i++) { await page.click('#btn-mode-2d'); await sleep(80); await page.click('#btn-mode-3d'); await sleep(120); }
    await page.waitForFunction(() => window.globeMap.globe.shown); assert.ok(await total() > 2000);
    const after = await page.evaluate(() => [document.querySelectorAll('*').length, document.querySelectorAll('canvas').length]);
    assert.equal(after[1], nodes[1]); assert.ok(Math.abs(after[0] - nodes[0]) < 60); assert.ok(nodes[0] < 2500, 'markers are not page elements');
    await load(1); await sleep(200); assert.equal(await page.evaluate(() => window.globeMap.items.size), 1); assert.deepEqual(problems, []);
  },

  async text_from_feeds_is_never_run({ open, base }) {
    const title = 'Test <img src=x onerror="window.hacked=1"><script>window.hacked=1</script>';
    const answer = await fetch(`${base}api/v1/intel/events`, { method: 'POST', headers: { 'Content-Type': 'application/json', Origin: base.slice(0, -1) }, body: JSON.stringify({ category: 'INFRASTRUCTURE', title, event_time: new Date(Date.now() - 3600000).toISOString(), lat: 48.2, lon: 16.4, precision: 'CITY', severity: 0.5, violence: 'NOT_APPLICABLE', evidence: [{ source_name: '<b>x</b>', url: 'https://example.org/1', title, reliability: 'C' }] }) });
    assert.ok(answer.ok, await answer.text());
    const page = await open({ sample: false }); await page.click('[data-panel=events]'); await page.click('#event-list button:has-text("Test <img")'); await page.waitForFunction(() => /Evidence/.test(document.querySelector('#inspector-body').textContent));
    assert.equal(await page.evaluate(() => window.hacked), undefined); assert.equal(await page.locator('#inspector-body img, #event-list img, #inspector-body b >> text=x').count(), 0);
  },

  async preferences_and_layout_survive_a_reload({ open }) {
    const page = await open({ sample: false });
    await inPage(page, ({ set }) => set({ hours: 720, hidden: { WEATHER: true }, theme: 'light', layout: { left: 400 } })); await sleep(500); await page.reload(); await page.waitForSelector('body.started');
    assert.deepEqual(await inPage(page, ({ state }) => [state.hours, state.hidden.WEATHER, state.theme, state.layout.left, state.dataset]), [720, true, 'light', 400, 'live']);
    assert.equal(await page.evaluate(() => document.documentElement.dataset.theme), 'light');
  },

  async asset_is_added_to_the_case_with_real_figures({ open }) {
    const page = await open(); await page.fill('#global-search-input', '273385760'); await page.waitForSelector('#search-results-list [data-index]:has-text("PEGAS")'); await page.click('#search-results-list [data-index]:has-text("PEGAS")');
    await page.waitForFunction(() => /Matches a sanctions record/.test(document.querySelector('#inspector-body').textContent));
    assert.match(await page.textContent('#inspector-body'), /RUSSIA-EO14024/); assert.match(await page.textContent('#inspector-body'), /no confidence rating/);
    await page.click('#inspector-actions button:has-text("Add to case")'); await page.waitForFunction(() => /Supported/.test(document.querySelector('#inspector-body').textContent));
    await page.waitForSelector('#graph-section:not(.hidden)'); assert.doesNotMatch(await page.textContent('#inspector-body'), /85%|Admiralty: A1/);
  },

  async keyboard_search_and_shortcuts({ open }) {
    const page = await open();
    await page.keyboard.press('Control+k'); await page.keyboard.type('Sudan'); await page.waitForSelector('#search-results-list .group:has-text("Places")');
    while (!/Country/.test(await page.textContent('#search-results-list [aria-selected=true]'))) await page.keyboard.press('ArrowDown');
    await page.keyboard.press('Enter'); await page.waitForFunction(() => document.querySelector('#inspector-title').textContent.includes('Sudan'));
    await page.keyboard.press('['); assert.ok(await page.evaluate(() => document.body.classList.contains('left-closed'))); await page.keyboard.press('2'); assert.ok(await page.isVisible('#panel-events'));
    await page.keyboard.press('h'); assert.ok(await page.isHidden('.topbar')); await page.keyboard.press('Escape'); assert.ok(await page.isVisible('.topbar'));
    await page.keyboard.press('?'); assert.ok(await page.isVisible('#modal-help')); await page.keyboard.press('Escape'); assert.ok(await page.isHidden('#modal-help'));
    await page.keyboard.press('Control+k'); await page.keyboard.type('15.5, 32.5'); await page.keyboard.press('Enter'); await sleep(1300);
    const c = await page.evaluate(() => window.globeMap.camera()); assert.ok(Math.abs(c.lat - 15.5) < 0.1 && Math.abs(c.lon - 32.5) < 0.1);
  },

  async fits_every_screen({ open }) {
    for (const [width, height] of [[1920, 1080], [1280, 720], [900, 1100], [390, 800]]) {
      const page = await open({ viewport: { width, height }, isMobile: width < 500, hasTouch: width < 1000 });
      const cut = () => page.evaluate(() => { const bad = []; if (document.documentElement.scrollWidth > innerWidth) bad.push('page scrolls sideways'); for (const el of document.querySelectorAll('.topbar button, .topbar select, #zone-5-dock button, .map-buttons button')) { const r = el.getBoundingClientRect(); if (r.width && getComputedStyle(el).visibility === 'visible' && (r.right > innerWidth + 1 || r.left < -1 || r.bottom > innerHeight + 1)) bad.push(el.id || el.textContent); } return bad; });
      assert.deepEqual(await cut(), [], `${width} wide`);
      await page.click('[data-panel=events]');
      await page.click('#event-list button'); await page.waitForFunction(() => /Evidence/.test(document.querySelector('#inspector-body').textContent)); assert.ok(await page.isVisible('#inspector-title')); assert.deepEqual(await cut(), [], `${width} wide with panels`);
    }
  },

  async can_be_read_and_used_by_everyone({ open }) {
    const page = await open({ reducedMotion: 'reduce' });
    for (const panel of ['events', 'claims', 'watch', 'sources', 'layers']) {
      await page.click(`[data-panel=${panel}]`); if (await page.evaluate(() => document.body.classList.contains('left-closed'))) await page.click(`[data-panel=${panel}]`); await sleep(150);
      const nameless = await page.evaluate(() => [...document.querySelectorAll('button, a[href], input, select, textarea, [role=separator]')].filter(el => el.checkVisibility() && !(el.getAttribute('aria-label') || el.textContent.trim() || el.labels?.length || el.title)).map(el => el.outerHTML.slice(0, 120)));
      assert.deepEqual(nameless, []);
    }
    for (const theme of ['dark', 'light']) {
      await inPage(page, ({ set }, t) => set({ theme: t }), theme); await sleep(100);
      const weak = await page.evaluate(() => {
        const value = css => { const c = document.createElement('canvas').getContext('2d'); c.fillStyle = css; c.fillRect(0, 0, 1, 1); return [...c.getImageData(0, 0, 1, 1).data]; };
        const light = ([r, g, b]) => [r, g, b].map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }).reduce((a, v, i) => a + v * [0.2126, 0.7152, 0.0722][i], 0);
        const behind = el => { for (; el; el = el.parentElement) { const c = value(getComputedStyle(el).backgroundColor); if (c[3] > 250) return c; } return [0, 0, 0]; };
        return [...document.querySelectorAll('.topbar *, .rail *, .side *, #zone-5-dock *, #legend *')].filter(el => el.checkVisibility() && !el.closest(':disabled, svg, select') && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())).map(el => { const a = light(value(getComputedStyle(el).color)), b = light(behind(el)); return [(Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05), el.textContent.trim().slice(0, 40)]; }).filter(([ratio]) => ratio < 4.5);
      });
      assert.deepEqual(weak, [], `${theme} theme`);
    }
    await page.evaluate(() => document.querySelector('#btn-menu').focus()); await page.keyboard.press('Enter'); await page.keyboard.press('Tab'); assert.equal(await page.evaluate(() => document.activeElement.closest('#menu')?.id), 'menu');
    await page.evaluate(() => window.globeMap.flyTo(0, 0, 5)); assert.equal(await page.evaluate(() => window.globeMap.camera().zoom), 5);
  },

  async watch_zone_and_watchlist({ open }) {
    const page = await open({ sample: false }); await page.click('[data-panel=watch]'); await page.click('#btn-draw-geofence');
    const box = await page.locator('#map-2d').boundingBox(); for (const [x, y] of [[120, 150], [260, 150], [260, 280]]) { await page.mouse.click(box.x + x, box.y + y); await sleep(60); }
    await page.click('#draw-done'); await page.fill('#f-name', 'Zone one'); await page.click('dialog[open] .primary'); await page.waitForSelector('#zone-list [data-zone]:has-text("Zone one")');
    await page.click('#new-watchlist'); await page.fill('#f-name', 'List one'); await page.fill('#f-regions', 'Atlantis'); await page.click('dialog[open] .primary'); await page.waitForSelector('dialog[open] .notice:not(.hidden)');
    await page.fill('#f-regions', 'Sudan'); await page.click('dialog[open] .primary'); await page.waitForSelector('#watchlist-list li:has-text("List one")');
    await page.click('[data-delete-zone]'); await page.click('dialog[open] .primary'); await page.waitForSelector('#zone-list .empty');
  },
};
