import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const helpers = require('../../src/arb_research/live/static/inventory.js');
const analysis = require('../../src/arb_research/live/static/analysis-ui.js');

function combinationView({ fetchResponse, timers = {} } = {}) {
  const nodes = new Map(), calls = [], storage = new Map();
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, { dataset: {}, listeners: {}, hidden: id === 'panel-combinations', checked: false,
      value: id === 'combination-sizing' ? 'martin11' : id === 'combination-sort' ? 'offsetRate' : '', innerHTML: '', textContent: '',
      addEventListener(type, handler) { this.listeners[type] = handler; }, querySelectorAll: () => [], querySelector: () => null, contains: () => false });
    return nodes.get(id);
  };
  const contexts = [], signals = [], listeners = {};
  const window = { addEventListener(type, handler) { listeners[type] = handler; }, InventoryStrategyExport: helpers, InventoryRules: { revision: 1 }, PaperUI: {
    stamp: (value) => String(value || '—'), bindFilters() {}, pagerMarkup: () => '', bindPager: () => () => {},
    readFilters: () => ({}), accountMetrics: (account) => account, updateFilterContext: (_id, rows) => contexts.push(rows),
    patch: (target, markup) => { target.innerHTML = markup; },
  } };
  const document = { getElementById: node, querySelectorAll: () => [], activeElement: null };
  const fetch = async (url, options) => {
    calls.push(new URL(url, 'http://localhost'));
    signals.push(options?.signal);
    if (fetchResponse) return fetchResponse(url, options);
    return { ok: true, json: async () => ({ meta: { status: 'ready' }, rows: [], total: 0 }) };
  };
  window.AnalysisUI = { ...analysis, createReader: options => analysis.createReader({ ...options, fetch,
    later: timers.setTimeout || setTimeout, cancel: timers.clearTimeout || clearTimeout }) };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/combinations.js', import.meta.url), 'utf8'), {
    window, document, fetch, URLSearchParams, console, setInterval() {},
    setTimeout: timers.setTimeout || setTimeout, clearTimeout: timers.clearTimeout || clearTimeout,
    localStorage: { getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value) },
  });
  return { window, node, calls, storage, contexts, signals, listeners };
}

const state = {
  candidateInventory: { definitions: [{ id: 'old-rule', name: '旧策略' }], accounts: [{ id: 'old-account', sizing: 'martin11' }] },
  paperBatches: { batches: [300, 1000].map((delay) => ({ batchId: `new-methods-20261206-d${delay}`, executionGroupId: 'new-methods-20261206', executionDelayMs: delay,
    definitions: [{ id: 'new-rule', name: '新策略', family: 'new_methods' }], accounts: [{ id: `new-${delay}`, sizing: 'martin11' }] })) },
};
const settled = () => new Promise((resolve) => setImmediate(resolve));

test('combination selection queries the selected execution ledger and uses only its definitions', async () => {
  const view = combinationView(); view.window.renderCombinations(state);
  assert.match(view.node('combination-source').innerHTML, /原候选81条/);
  assert.match(view.node('combination-source').innerHTML, /新方法63条 · 300毫秒/);
  assert.match(view.node('combination-source').innerHTML, /新方法63条 · 1秒/);
  view.node('panel-combinations').hidden = false;
  view.node('combination-source').value = 'new-methods-20261206-d1000'; view.node('combination-source').listeners.change();
  await settled();
  assert.equal(view.calls.at(-1).searchParams.get('source'), 'new-methods-20261206-d1000');
  assert.match(view.node('combination-rule').innerHTML, /新策略/);
  assert.doesNotMatch(view.node('combination-rule').innerHTML, /旧策略/);
  assert.equal(view.contexts.at(-1)[0].id, 'new-1000');
  assert.match(view.node('combination-coverage').textContent, /不跨批次或执行延迟混算/);
});

test('favorite records retain the original inventory key and are isolated across execution observations', async () => {
  const view = combinationView(); view.window.renderCombinations(state);
  const favorite = () => view.node('combination-rows').listeners.click({ target: { closest: () => ({ dataset: { favorite: 'A~B' } }) } });
  favorite();
  const old = view.storage.get('arb.combinations.v1.favorites');
  assert.ok(JSON.parse(old)['A~B']);
  view.node('combination-source').value = 'new-methods-20261206-d300'; view.node('combination-source').listeners.change(); favorite();
  assert.equal(view.storage.get('arb.combinations.v1.favorites'), old);
  assert.ok(JSON.parse(view.storage.get('arb.combinations.v1.favorites.new-methods-20261206-d300'))['A~B']);
  view.node('combination-source').value = 'new-methods-20261206-d1000'; view.node('combination-source').listeners.change(); favorite();
  assert.ok(JSON.parse(view.storage.get('arb.combinations.v1.favorites.new-methods-20261206-d1000'))['A~B']);
  await settled();
});

const response = (total = 0) => ({ ok: true, json: async () => ({ meta: { status: 'ready' }, rows: [], total }) });

test('rapid filter changes abort old requests and only the latest controls can render', async () => {
  const pending = [];
  const view = combinationView({ fetchResponse: () => new Promise((resolve) => pending.push(resolve)) });
  view.window.renderCombinations(state);
  view.node('panel-combinations').hidden = false;
  view.node('combination-sort').listeners.change();
  for (const search of ['A', 'AT', 'ATR', 'ATR10']) {
    view.node('combination-search').value = search;
    view.node('combination-sort').listeners.change();
  }
  view.node('combination-sizing').value = 'fixed';
  view.node('combination-sizing').listeners.change();
  assert.equal(view.calls.length, 6);
  assert.ok(view.signals.slice(0, -1).every(signal => signal.aborted));
  assert.equal(view.signals.at(-1).aborted, false);
  for (const resolve of pending.slice(0, -1)) resolve(response(999));
  await settled();
  assert.equal(view.calls.at(-1).searchParams.get('search'), 'ATR10');
  assert.equal(view.calls.at(-1).searchParams.get('sizing'), 'fixed');
  assert.doesNotMatch(view.node('combination-count').textContent, /999/);
  pending.at(-1)(response(12));
  await settled();
  assert.match(view.node('combination-count').textContent, /12组/);
  assert.equal(view.calls.length, 6);
});

test('debounced search never piles up requests while the server is busy', async () => {
  const pending = [], timers = new Map();
  let nextTimer = 0;
  const view = combinationView({
    fetchResponse: () => new Promise((resolve) => pending.push(resolve)),
    timers: { setTimeout(fn, ms) { timers.set(++nextTimer, { fn, ms }); return nextTimer; }, clearTimeout(id) { timers.delete(id); } },
  });
  view.node('panel-combinations').hidden = false;
  for (const search of ['A', 'AT', 'ATR', 'ATR10']) {
    view.node('combination-search').value = search;
    view.node('combination-search').listeners.input();
  }
  assert.equal(view.calls.length, 0);
  for (const [id, { fn, ms }] of timers) if (ms === 300) { timers.delete(id); fn(); }
  assert.equal(view.calls.length, 1);
  assert.equal(view.calls[0].searchParams.get('search'), 'ATR10');
  pending.shift()(response());
  await settled();
  assert.equal(view.calls.length, 1);
});

test('switching batches while busy skips stale results and fetches the latest source', async () => {
  const pending = [];
  const view = combinationView({ fetchResponse: () => new Promise((resolve) => pending.push(resolve)) });
  view.window.renderCombinations(state);
  view.node('panel-combinations').hidden = false;
  view.node('combination-sort').listeners.change();
  for (const delay of [300, 1000]) {
    view.node('combination-source').value = `new-methods-20261206-d${delay}`;
    view.node('combination-source').listeners.change();
  }
  assert.equal(view.calls.length, 3);
  assert.ok(view.signals.slice(0, -1).every(signal => signal.aborted));
  pending.shift()({ ok: false, status: 500, json: async () => ({ error: '旧批次错误' }) });
  await settled();
  assert.equal(view.calls.at(-1).searchParams.get('source'), 'new-methods-20261206-d1000');
  assert.doesNotMatch(view.node('combination-error').textContent, /旧批次错误/);
  pending.at(-1)(response(5));
  await settled();
  assert.match(view.node('combination-coverage').textContent, /1秒/);
});

test('leaving the combination panel prevents queued work and a later change resumes normally', async () => {
  const pending = [];
  const view = combinationView({ fetchResponse: () => new Promise((resolve) => pending.push(resolve)) });
  view.node('panel-combinations').hidden = false;
  view.node('combination-sort').listeners.change();
  view.node('combination-sort').listeners.change();
  view.node('panel-combinations').hidden = true;
  view.listeners['monitor-tab-change']();
  assert.ok(view.signals.every(signal => signal.aborted));
  pending.forEach(resolve => resolve(response()));
  await settled();
  assert.equal(view.calls.length, 2);
  view.node('panel-combinations').hidden = false;
  view.node('combination-sort').listeners.change();
  assert.equal(view.calls.length, 3);
  pending.at(-1)(response());
  await settled();
});
