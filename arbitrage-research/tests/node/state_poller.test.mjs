import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
const require = createRequire(import.meta.url);
const { createPoller } = require('../../src/arb_research/live/static/state-poller.js');
const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(options = {}) {
  let next = 0;
  const timers = new Map(), renders = [], errors = [];
  const poller = createPoller({
    url: () => '/api/state?view=overview', render: value => renders.push(value), error: value => errors.push(value),
    later: (fn, delay) => { timers.set(++next, { fn, delay }); return next; }, cancel: id => timers.delete(id),
    ...options,
  });
  const run = delay => {
    const entry = [...timers].find(([, task]) => task.delay === delay);
    assert.ok(entry, `No ${delay}ms timer found`);
    timers.delete(entry[0]); entry[1].fn();
  };
  return { poller, timers, renders, errors, run };
}

test('one active state request coalesces changes and ignores the obsolete source', async () => {
  const calls = [];
  let current = '/api/state?source=a';
  const view = fixture({ url: () => current, fetch: url => new Promise(resolve => calls.push({ url, resolve })) });
  const first = view.poller.refresh();
  current = '/api/state?source=b';
  view.poller.refresh(); view.poller.refresh();
  current = '/api/state?source=c'; view.poller.refresh();
  assert.equal(calls.length, 1);
  calls[0].resolve({ ok: true, json: async () => ({ source: 'a' }) });
  await first;
  assert.equal(view.renders.length, 0);
  view.run(0);
  assert.equal(calls.length, 2);
  assert.equal(calls[1].url, current);
  calls[1].resolve({ ok: true, json: async () => ({ source: 'c' }) });
  await flush();
  assert.deepEqual(view.renders, [{ source: 'c' }]);
  assert.equal([...view.timers.values()][0].delay, 1000);
  view.poller.stop();
});

test('timeout covers a stuck JSON body, aborts it and backs off before retrying', async () => {
  let signal;
  const view = fixture({ fetch: async (_url, options) => {
    signal = options.signal;
    return { ok: true, json: () => new Promise(() => {}) };
  } });
  const active = view.poller.refresh();
  await flush();
  view.run(8000);
  await active;
  assert.ok(signal.aborted);
  assert.equal(view.errors.length, 1);
  assert.match(String(view.errors[0]), /请求超时/);
  assert.equal([...view.timers.values()][0].delay, 2000);
  view.poller.stop();
});

test('hidden pages poll slowly and stop cancels timers and late rendering', async () => {
  let resolve;
  const view = fixture({ hidden: () => true,
    fetch: () => new Promise(done => { resolve = done; }) });
  const first = view.poller.refresh();
  resolve({ ok: true, json: async () => ({ ok: 1 }) }); await first;
  assert.equal([...view.timers.values()][0].delay, 15000);
  const second = view.poller.refresh();
  view.poller.stop();
  resolve({ ok: true, json: async () => ({ late: 1 }) }); await second;
  assert.deepEqual(view.renders, [{ ok: 1 }]);
  assert.equal(view.timers.size, 0);
});

test('HTTP failures back off to fifteen seconds and successful response resets the interval', async () => {
  let ok = false;
  const view = fixture({ fetch: async () => ({ ok, status: 503, json: async () => ({}) }) });
  for (const delay of [2000, 4000, 8000, 15000, 15000]) {
    await view.poller.refresh();
    assert.equal([...view.timers.values()][0].delay, delay);
  }
  ok = true; await view.poller.refresh();
  assert.equal([...view.timers.values()][0].delay, 1000);
  view.poller.stop();
});

test('real monitor requests only the visible scope and skips hidden original rendering', () => {
  const nodes = new Map(), configs = [], listeners = {};
  function node(id) {
    if (!nodes.has(id)) nodes.set(id, { hidden: id.startsWith('panel-') && !['panel-strategies', 'panel-inventory'].includes(id),
      dataset: {}, value: '', addEventListener() {} });
    return nodes.get(id);
  }
  let rendered = 0;
  const window = { addEventListener: (key, fn) => { listeners[key] = fn; }, renderInventory: () => rendered++,
    inventoryStateSource: () => 'new-d1000', MonitorPolling: { createPoller: config => {
      configs.push(config); return { refresh() {}, stop() {} };
    } } };
  const document = { getElementById: node, hidden: false, addEventListener() {} };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/monitor.js', import.meta.url), 'utf8'),
    { window, document, URLSearchParams, queueMicrotask });
  const state = configs.find(config => config.url().startsWith('/api/state'));
  const health = configs.find(config => config.url() === '/api/health');
  assert.match(state.url(), /view=inventory&source=new-d1000/);
  state.render({ service: { status: 'live', runtime: { responsive: true, processUptimeSeconds: 100 } } });
  assert.equal(rendered, 1);
  assert.equal(nodes.has('gate-status'), false);
  assert.equal(node('status-label').textContent, '实时连接');
  document.hidden = true;
  assert.match(state.url(), /view=overview/);
  assert.equal(health.intervalMs, 5000);
  assert.ok(listeners.pagehide);
});

test('rulebook waits until details are requested and shares one lazy load', async () => {
  let requests = 0;
  const window = { dispatchEvent() {} }, document = { addEventListener() {} };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/inventory-rules.js', import.meta.url), 'utf8'), {
    window, document, queueMicrotask, Event,
    fetch: async () => { requests++; return { ok: true, json: async () => ({ fingerprint: 'fixture',
      rules: { A: { name: 'A', rows: [{ label: '条件', text: '真实条件' }] } }, execution: [], sizing: { fixed: [] } }) }; },
  });
  assert.equal(requests, 0);
  window.InventoryRules.rule('A', 'fixture'); window.InventoryRules.rule('A', 'fixture');
  await flush();
  assert.equal(requests, 1);
  assert.match(window.InventoryRules.rule('A', 'fixture'), /真实条件/);
});
