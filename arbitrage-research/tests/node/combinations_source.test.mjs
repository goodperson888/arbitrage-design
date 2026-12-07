import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const helpers = require('../../src/arb_research/live/static/inventory.js');

function combinationView() {
  const nodes = new Map(), calls = [], storage = new Map();
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, { dataset: {}, listeners: {}, hidden: id === 'panel-combinations', checked: false,
      value: id === 'combination-sizing' ? 'martin11' : id === 'combination-sort' ? 'offsetRate' : '', innerHTML: '', textContent: '',
      addEventListener(type, handler) { this.listeners[type] = handler; }, querySelectorAll: () => [], contains: () => false });
    return nodes.get(id);
  };
  const contexts = [];
  const window = { addEventListener() {}, InventoryStrategyExport: helpers, InventoryRules: { revision: 1 }, PaperUI: {
    stamp: (value) => String(value || '—'), bindFilters() {}, pagerMarkup: () => '', bindPager: () => () => {},
    readFilters: () => ({}), accountMetrics: (account) => account, updateFilterContext: (_id, rows) => contexts.push(rows),
    patch: (target, markup) => { target.innerHTML = markup; },
  } };
  const document = { getElementById: node, querySelectorAll: () => [], activeElement: null };
  const fetch = async (url) => { calls.push(new URL(url, 'http://localhost')); return { ok: true, json: async () => ({ meta: { status: 'ready' }, rows: [], total: 0 }) }; };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/combinations.js', import.meta.url), 'utf8'), {
    window, document, fetch, URLSearchParams, console, setInterval() {}, setTimeout, clearTimeout,
    localStorage: { getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value) },
  });
  return { window, node, calls, storage, contexts };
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
