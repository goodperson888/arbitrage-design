import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const { exportMount, exportFilename, downloadStrategy, handleExport, batchLabel, observationCohorts, resolveCohortSource, executionLabel, executionRows, isNewMethods, retryRows, opportunityComparison } = require('../../src/arb_research/live/static/inventory.js');

test('retry detail distinguishes checks, encoded submissions, zero fills and resumed results in Chinese', () => {
  assert.equal(retryRows({}, {}), '');
  const html = retryRows({ batchId: 'retry', retryPolicy: 'resume', retryPolicyLabel: '条件恢复后重试' }, {
    id: 'a', retryStats: { checks: 100, submissions: 3, zeroFills: 2, rejectedChecks: 97, filledMarkets: 1 },
    retry: { phase: 'filled', marketId: '<market>', side: 'UP', segment: 2, attempts: 3,
      firstOpportunityUs: Date.UTC(2026, 11, 6, 0, 0)*1000, filledUs: Date.UTC(2026, 11, 6, 0, 0, 5)*1000,
      firstAsk: '.4', lastAsk: '.42', filledVwap: '.42', lastReason: '<invalid>' },
    retryAttribution: { resumed: { fills: 1, wins: 1, losses: 0, pnl: '1.2', maxDrawdown: '0', maxLossStreak: 0 } },
  });
  assert.match(html, /有效条件检查100次/);
  assert.match(html, /已编码提交3次/);
  assert.match(html, /明确零成交2次/);
  assert.match(html, /被拒97次/);
  assert.match(html, /条件失效恢复后成交/);
  assert.match(html, /100%/);
  assert.match(html, /等待5秒/);
  assert.match(html, /08:00:05/);
  assert.match(html, /&lt;market&gt;/);
  assert.doesNotMatch(html, /<invalid>|<market>|undefined|NaN/);
});

test('opportunity comparison uses only compatible cohort metrics and preserves independent returns', () => {
  const metrics = { rule: 's', sizing: 'martin11', fills: 2, wins: 1, losses: 1, pnl: '-.2', maxDrawdown: '1', maxLossStreak: 1 };
  const batches = [
    { batchId: 'first', opportunityGroup: 'inventory', executionDelayMs: 300, comparisonAccounts: [metrics] },
    { batchId: 'retry', opportunityGroup: 'inventory', retryPolicyLabel: '连续满足时重试', executionDelayMs: 300, comparisonAccounts: [metrics] },
    { batchId: 'other', opportunityGroup: 'methods', retryPolicyLabel: '不可混合', comparisonAccounts: [metrics] },
  ];
  const html = opportunityComparison(batches[0], batches, 's', 'martin11');
  assert.match(html, /首次机会，不补单/);
  assert.match(html, /连续满足时重试/);
  assert.match(html, /50%/);
  assert.match(html, /-0.2U/);
  assert.doesNotMatch(html, /不可混合|NaN/);
  assert.equal(opportunityComparison({}, batches, 's', 'martin11'), '');
});

test('V2 execution cohort explains fees and zero-fill stake without classifying old signals as new methods', () => {
  const batch = { executionProfile: 'v2-fok-v1', exportSupported: false,
    executionMetadata: { status: 'ready', rate: '0.05', exponent: '1' } };
  assert.equal(isNewMethods(batch), false);
  assert.equal(isNewMethods({ ...batch, newFamily: true }), true);
  assert.equal(executionRows({}, {}), '');
  const html = executionRows(batch, { lastExecutionRejection: { reason: '<small>不足5份</small>', stepBefore: 3, stepAfter: 3 } });
  assert.match(html, /FOK整单成交或零成交/);
  assert.match(html, /费率参数0.05/);
  assert.match(html, /无额外80%余量/);
  assert.match(html, /档位4→4（未推进）/);
  assert.match(html, /&lt;small&gt;/);
  assert.doesNotMatch(html, /<small>/);
});

test('batch labels explain internal English identifiers and execution variants share one cohort', () => {
  assert.equal(batchLabel({ batchId: 'old-english-internal-name', label: 'batch-v1' }, 2), '新增观察批次（第3批）');
  const cohorts = observationCohorts([
    { batchId: 'new-methods-20261206-d1000', executionGroupId: 'new-methods-20261206', executionDelayMs: 1000 },
    { batchId: 'new-methods-20261206-d300', executionGroupId: 'new-methods-20261206', executionDelayMs: 300 },
  ]);
  assert.equal(cohorts.length, 2);
  assert.equal(cohorts[1].label, '新方法首批 · 63条候选');
  assert.equal(cohorts[1].batches.length, 2);
  assert.equal(resolveCohortSource(cohorts, cohorts[1].id, 300), 'new-methods-20261206-d300');
  assert.equal(resolveCohortSource(cohorts, cohorts[1].id, 1000), 'new-methods-20261206-d1000');
  assert.equal(resolveCohortSource(cohorts, 'inventory', 1000), 'inventory');
  assert.equal(executionLabel(300), '300毫秒');
  assert.equal(executionLabel(1000), '1秒');
});

function downloadEnvironment(response) {
  const calls = [], anchors = [], revoked = [];
  return { calls, anchors, revoked, dependencies: {
    fetch: async (...args) => { calls.push(args); return response; },
    document: { createElement: () => { const anchor = { click() { this.clicked = true; }, remove() { this.removed = true; } }; anchors.push(anchor); return anchor; }, body: { appendChild(anchor) { anchor.appended = true; } } },
    URL: { createObjectURL(blob) { assert.ok(blob instanceof Blob); return 'blob:strategy-test'; }, revokeObjectURL(url) { revoked.push(url); } },
    setTimeout(callback) { callback(); },
  } };
}

function successResponse(disposition = 'attachment; filename="selected.strategy.json"') {
  return { ok: true, headers: new Headers({ 'Content-Type': 'application/json; charset=utf-8', 'Content-Disposition': disposition }),
    blob: async () => new Blob(['{"packageType":"arbitrage.strategy"}'], { type: 'application/json' }) };
}

function exportControl(source = 'inventory', sizing = 'martin11') {
  const classes = new Set(), status = { textContent: '', classList: { add(value) { classes.add(value); }, remove(value) { classes.delete(value); } }, setAttribute(key, value) { this[key] = value; } };
  const area = { dataset: { exportSource: source, exportStrategyId: 'T071_D1', exportSizing: sizing }, querySelector: () => status };
  const button = { disabled: false, textContent: '导出实盘策略包', closest: () => area };
  return { area, button, status, classes };
}

test('bundle download requests only selected strategy and amount mode, without navigating to JSON', async () => {
  const env = downloadEnvironment(successResponse());
  const filename = await downloadStrategy({ source: 'new batch', strategyId: 'T071_D1', sizing: 'fixed', cash: '9999', step: 7 }, env.dependencies);
  const url = new URL(env.calls[0][0], 'http://localhost');
  assert.equal(url.pathname, '/api/strategy-export');
  assert.deepEqual(Object.fromEntries(url.searchParams), { source: 'new batch', strategyId: 'T071_D1', sizing: 'fixed' });
  assert.equal(env.calls[0][1].cache, 'no-store');
  assert.equal(filename, 'selected.strategy.json');
  assert.deepEqual(env.anchors.map(({ href, download, clicked, removed, appended }) => ({ href, download, clicked, removed, appended })), [
    { href: 'blob:strategy-test', download: filename, clicked: true, removed: true, appended: true },
  ]);
  assert.deepEqual(env.revoked, ['blob:strategy-test']);
});

test('download filenames preserve safe attachment names and remove paths or executable extensions', () => {
  assert.equal(exportFilename("attachment; filename*=UTF-8''chosen-martin11.strategy.json", 'ignored', 'fixed'), 'chosen-martin11.strategy.json');
  assert.equal(exportFilename('attachment; filename="../../evil.exe"', 'safe', 'fixed'), 'evil.exe.strategy.json');
  assert.equal(exportFilename("attachment; filename*=UTF-8''%ZZ", 'T071_D1', 'fixed'), 'T071_D1-fixed.strategy.json');
  assert.equal(exportFilename(null, '../T071_D1', 'fixed'), 'T071_D1-fixed.strategy.json');
  assert.ok(exportFilename(`attachment; filename="${'a'.repeat(500)}.json"`, 'safe', 'fixed').length <= 124);
});

test('failed or unsupported exports report errors in their own detail and restore the button', async () => {
  const control = exportControl('unsupported-batch', 'fixed');
  const env = downloadEnvironment({ ok: false, status: 400, json: async () => ({ error: '未适配此模板 <script>unsafe</script>' }) });
  await handleExport(control.button, env.dependencies);
  assert.equal(control.button.disabled, false);
  assert.equal(control.area.dataset.exportBusy, 'false');
  assert.equal(control.status.role, 'alert');
  assert.equal(control.status.textContent, '导出失败：未适配此模板 <script>unsafe</script>。本策略和纸上账户未改变，可重试。');
  assert.equal(env.anchors.length, 0);
  assert.equal(control.status.innerHTML, undefined);
  assert.ok(control.classes.has('paper-detail-error'));
});

test('a pending export cannot be submitted twice, and retry clears a prior error', async () => {
  const control = exportControl();
  let release;
  const env = downloadEnvironment(successResponse());
  const readyFetch = env.dependencies.fetch;
  env.dependencies.fetch = async (...args) => { await new Promise((resolve) => { release = resolve; }); return readyFetch(...args); };
  control.classes.add('paper-detail-error');
  const first = handleExport(control.button, env.dependencies);
  assert.equal(control.button.disabled, true);
  assert.equal(control.area.dataset.exportBusy, 'true');
  assert.ok(!control.classes.has('paper-detail-error'));
  await handleExport(control.button, env.dependencies);
  release(); await first;
  assert.equal(env.calls.length, 1);
  assert.equal(control.status.role, 'status');
  assert.match(control.status.textContent, /已发起下载.*实盘尚未启用/);
  assert.equal(control.button.disabled, false);
});

test('unexpected HTML, empty and oversized responses never create a download', async () => {
  for (const response of [
    { ok: true, headers: new Headers({ 'Content-Type': 'text/html' }), blob: async () => new Blob(['<html>not a bundle</html>']) },
    { ok: true, headers: new Headers({ 'Content-Type': 'application/json' }), blob: async () => new Blob([]) },
    { ok: true, headers: new Headers({ 'Content-Type': 'application/json' }), blob: async () => new Blob(['a'.repeat(256 * 1024 + 1)]) },
  ]) {
    const env = downloadEnvironment(response);
    await assert.rejects(downloadStrategy({ source: 'inventory', strategyId: 'r', sizing: 'fixed' }, env.dependencies));
    assert.equal(env.anchors.length, 0);
  }
});

test('export mounts isolate persisted status by source, strategy and sizing and escape all identifiers', () => {
  const first = exportMount('inventory', 'r', 'fixed');
  assert.match(first, /data-persist-key="strategy-export:inventory:r:fixed"/);
  assert.notEqual(first, exportMount('batch', 'r', 'fixed'));
  assert.notEqual(first, exportMount('inventory', 'r', 'martin11'));
  assert.match(first, /不含纸上余额、持仓或当前档位，不会自动开启实盘/);
  assert.match(first, /role="status" aria-live="polite"/);
  assert.doesNotMatch(exportMount('" onclick="bad()', '<script>', 'fixed'), /" onclick="bad|<script>/);
});

function inventoryView() {
  const nodes = new Map(), inputs = ['fixed', 'martin11'].map((value) => ({ value, listeners: {}, addEventListener(type, handler) { this.listeners[type] = handler; } }));
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, { dataset: {}, value: id === 'inventory-sort' ? 'pnl' : '', innerHTML: '', textContent: '', listeners: {},
      addEventListener(type, handler) { this.listeners[type] = handler; }, querySelectorAll: () => [], setAttribute() {}, removeAttribute() {}, contains: () => false });
    return nodes.get(id);
  };
  const window = { addEventListener() {}, InventoryRules: { rule: () => '', shared: () => '' }, PaperUI: {
    bindFilters() {}, pagerMarkup: () => '', bindPager: () => () => {}, accountMount: () => '',
    accountMetrics: (account) => account, updateFilterContext() {}, readFilters: () => ({}), matchesFilters: () => true,
    paginate: (rows) => ({ rows, page: 1 }), pct: () => '—', patch: (target, markup) => { target.innerHTML = markup; }, refreshAccounts() {}, refreshRules() {},
  } };
  const document = { getElementById: node, querySelectorAll: (selector) => selector.includes('inventory-sizing') ? inputs : [], activeElement: null };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/inventory.js', import.meta.url), 'utf8'), { window, document, URLSearchParams, console });
  const expand = (rule) => node('inventory-rows').listeners.click({ target: { closest: (selector) => selector === 'button[data-rule]' ? { dataset: { rule } } : null } });
  return { window, node, inputs, expand };
}

test('actual inventory renderer exports the selected account mode and the selected batch definition', () => {
  const view = inventoryView();
  const module = (id) => ({ enabled: true, definitions: [{ id, name: id }], accounts: ['fixed', 'martin11'].map((sizing) => ({ id: `${id}:${sizing}`, rule: id, name: id, sizing })) });
  const state = { candidateInventory: module('original-rule'), paperBatches: { batches: [{ batchId: 'new-batch', ...module('batch-rule') }] } };
  view.window.renderInventory(state); view.expand('original-rule');
  assert.match(view.node('inventory-rows').innerHTML, /data-export-source="inventory" data-export-strategy-id="original-rule" data-export-sizing="martin11"/);
  view.inputs[0].listeners.change(); view.expand('original-rule');
  assert.match(view.node('inventory-rows').innerHTML, /data-export-strategy-id="original-rule" data-export-sizing="fixed"/);
  view.node('inventory-source').value = 'new-batch'; view.node('inventory-source').listeners.change(); view.expand('batch-rule');
  assert.match(view.node('inventory-rows').innerHTML, /data-export-source="new-batch" data-export-strategy-id="batch-rule" data-export-sizing="fixed"/);
  assert.doesNotMatch(view.node('inventory-rows').innerHTML, /data-export-strategy-id="original-rule"/);
});

test('new-method cohort lists each rule once and directs detail requests to the selected execution ledger', () => {
  const view = inventoryView();
  const batch = (delay) => ({ enabled: true, batchId: `new-methods-20261206-d${delay}`, executionGroupId: 'new-methods-20261206', executionDelayMs: delay,
    definitions: [{ id: 'new-rule', family: 'new_methods', name: '新规则' }], accounts: ['fixed', 'martin11'].map((sizing) => ({
      id: `new-rule:${sizing}`, rule: 'new-rule', name: '新规则', sizing, fills: delay === 300 ? 3 : 1, wins: 1, losses: 0, pnl: delay === 300 ? 2 : 1, maxDrawdown: 0,
    })) });
  const state = { candidateInventory: { accounts: [], definitions: [] }, paperBatches: { batches: [batch(300), batch(1000)] } };
  view.window.renderInventory(state);
  assert.equal((view.node('inventory-source').innerHTML.match(/新方法首批/g) || []).length, 1);
  view.node('inventory-source').value = 'new-methods-20261206'; view.node('inventory-source').listeners.change();
  assert.match(view.node('inventory-count').textContent, /匹配1 \/ 1条/);
  view.expand('new-rule');
  let markup = view.node('inventory-rows').innerHTML;
  assert.match(markup, /data-rule-source="new-methods-20261206-d300"/);
  assert.match(markup, /同一策略的300毫秒 \/ 1秒对照/);
  assert.match(markup, /暂不提供实盘策略包导出/);
  assert.doesNotMatch(markup, /data-export-strategy/);
  view.node('inventory-execution').value = 'new-methods-20261206-d1000'; view.node('inventory-execution').listeners.change(); view.expand('new-rule');
  markup = view.node('inventory-rows').innerHTML;
  assert.match(markup, /data-rule-source="new-methods-20261206-d1000"/);
  assert.match(view.node('inventory-count').textContent, /1秒/);
});

test('ranking separates six execution controls from the two strategy families and expands one rule', () => {
  const { window, node, expand } = inventoryView();
  const ledger = rule => ({ definitions: [{ id: rule, name: rule }], accounts: [{ id: `${rule}-id`,
    rule, name: rule, sizing: 'martin11', wins: 0, losses: 0, fills: 0, noFills: 1 }] });
  const batches = [300, 1000].map(delay => ({ ...ledger('new'), batchId: `new-methods-20261206-d${delay}`,
    executionDelayMs: delay, newFamily: true, executionGroupId: 'new-methods-20261206' }));
  for (const newFamily of [false, true]) for (const retryPolicy of [undefined, 'continuous', 'resume']) {
    const rule = newFamily ? 'new' : 'old';
    batches.push({ batchId: `fok-${rule}-${retryPolicy}`, executionProfile: 'v2-fok-v1', retryPolicy, newFamily,
      executionMetadata: { status: 'failed', reason: '参数缺失' }, comparisonAccounts: [{ rule, sizing: 'martin11',
        wins: 0, losses: 0, fills: 0, noFills: 1, rejectionCounts: { minimum_shares: 1 },
        lastExecutionRejection: {reason: '编码低于最小份额'} }] });
  }
  const state = { candidateInventory: ledger('old'), paperBatches: { batches } };
  window.renderInventory(state);
  assert.equal(window.inventoryStateSource(), 'rank:base:martin11:');
  assert.equal(node('inventory-source').innerHTML.match(/<option/g).length, 3);
  assert.match(node('inventory-count').textContent, /匹配2 \/ 2条/);
  assert.doesNotMatch(node('inventory-rows').innerHTML, /执行方式对照/);
  expand('new');
  assert.equal(window.inventoryStateSource(), 'rank:base:martin11:new');
  const html = node('inventory-rows').innerHTML;
  for (const label of ['原模拟 · 1秒', 'V2首次FOK', '连续满足重试', '恢复后重试', '低于最小份额', '暂无结算', '参数缺失']) assert.ok(html.includes(label));
  assert.doesNotMatch(html, /data-export-strategy-id="new"/);
});

for (const empty of [false, true]) test(`loading does not mask an identical ${empty ? 'filtered empty result' : 'ranking'} after switching sizing`, () => {
  const { window, node, inputs } = inventoryView();
  window.PaperUI.patch = (target, html) => {
    if (target.dataset.markup === html) return;
    target.dataset.markup = target.innerHTML = html;
  };
  window.PaperUI.matchesFilters = () => !empty;
  const render = sizing => window.renderInventory({stateView: {source: `rank:base:${sizing}:`},
    candidateInventory: {definitions: [{id:'s'}], accounts: [{rule:'s', name:'same', sizing}]}});
  render('martin11');
  const html = node('inventory-rows').innerHTML;
  assert.match(html, empty ? /没有匹配账户/ : /same/);
  inputs[0].listeners.change();
  assert.match(node('inventory-rows').innerHTML, /正在加载/);
  render('fixed');
  assert.equal(node('inventory-rows').innerHTML, html);
});

test('a background overview never replaces open ranking details or the last inventory state', () => {
  const { window, node, expand } = inventoryView();
  const rule = 'T073_A5_NONE';
  window.PaperUI.accountMount = (source, a) => `<details data-account="${source}:${a.id}"></details>`;
  const candidateInventory = {definitions:[{id:rule, name:'A5'}], accounts:[{id:'a', rule, name:'A5', sizing:'martin11'}]};
  const ranking = () => window.renderInventory({stateView:{view:'inventory', source:window.inventoryStateSource()}, candidateInventory});
  ranking(); expand(rule);
  const rows = node('inventory-rows');
  assert.match(rows.innerHTML, /<section class="row-detail"[^>]*><p role="status">正在加载本策略/);
  ranking();
  const full = rows.innerHTML;
  assert.match(full, /<section class="row-detail"[^>]*><h3>/);
  assert.match(full, /data-account="inventory:a"/);
  window.renderInventory({stateView:{view:'overview', source:'inventory'}});
  assert.equal(rows.innerHTML, full);
  node('inventory-search').listeners.input();
  assert.equal(rows.innerHTML, full);
});

test('an engine error stays visible when the selected execution ledger is unavailable', () => {
  const { window, node } = inventoryView();
  const state = {paperBatches: {errors:{failed:'清单与规则不符'}, batches: [{ batchId:'failed', executionProfile:'v2-fok-v1', failure:'启动失败' }]}};
  window.renderInventory(state);
  node('inventory-execution').value = 'fok'; node('inventory-execution').listeners.change();
  assert.equal(node('inventory-error').hidden, false);
  assert.match(node('inventory-error').textContent, /清单与规则不符/);
  assert.match(node('inventory-rows').innerHTML, /未加载到所选账户/);
});

test('strict first-rung bound requires both known books and a fixed strategy cap', () => {
  const { strictBlock } = require('../../src/arb_research/live/static/inventory.js');
  const limit = { tickSize: '.01', minShares: '5' };
  const meta = { status: 'ready', limits: { UP: limit, DOWN: limit } };
  assert.match(strictBlock({strictCap: false}, meta), /限价 0.50 × 5 份 = 2.5U/);
  assert.match(strictBlock({strictCap: true}, meta), /限价 0.49 × 5 份 = 2.45U/);
  for (const spec of [{}, {strictCap: true, family: 'T093'}]) assert.equal(strictBlock(spec, meta), '');
  for (const DOWN of [null, {tickSize: '.03', minShares: '5'}, {...limit, minShares: '2'}]) {
    assert.equal(strictBlock({strictCap: false}, {...meta, limits: {UP: limit, DOWN}}), '');
  }
  assert.equal(strictBlock({strictCap: true}, {...meta, status: 'expired'}), '');
});

test('principal cohorts add execution choices, not strategies, and keep conditional fills distinct', () => {
  const {window, node, expand} = inventoryView();
  const rule = 'T073_A7_15m-E';
  const ledger = {definitions:[{id:rule, name:rule, strictCap:false}], accounts:[{id:'a', name:rule, rule,
    sizing:'martin11', wins:0, losses:0, fills:0, noFills:0}]};
  const limit = {tickSize:'.01', minShares:'5'};
  const executionMetadata = {status:'ready', rate:'.05', exponent:'1', limits:{UP:limit, DOWN:limit}};
  const batches = [];
  for (const retryPolicy of [undefined, 'continuous', 'resume']) {
    for (const principal of [true,false]) {
      batches.push({...ledger, batchId:`${principal}-${retryPolicy}`, retryPolicy, executionMetadata,
        executionProfile: principal ? 'v2-fok-principal-v2' : 'v2-fok-v1',
        accounts:[{...ledger.accounts[0], fills:principal ? 1 : 0, conditionalFills:principal ? 1 : 0,
          rejectionCounts: principal ? {} : {minimum_shares:27}}]});
    }
  }
  window.renderInventory({candidateInventory:ledger, paperBatches:{batches}});
  expand(rule);
  const html = node('inventory-rows').innerHTML;
  assert.match(html, /双侧首档 1U 均无法通过/);
  assert.equal(html.match(/其中 1 笔低于标注份额，假设平台接受/g).length, 3);
  assert.match(html, /非实盘确认/);
  assert.match(html, /旧版严格 · V2首次FOK/);
  assert.equal(node('inventory-source').innerHTML.match(/<option/g).length, 2);
  for (const method of ['principal-fok','principal-continuous','principal-resume']) {
    assert.ok(node('inventory-execution').innerHTML.includes(method));
    node('inventory-execution').value = method;
    node('inventory-execution').listeners.change();
    assert.equal(window.inventoryStateSource(),`rank:${method}:martin11:`);
    assert.match(node('inventory-outcomes').textContent, /其中 1 笔低于标注份额/);
    assert.match(node('inventory-rows').innerHTML, /其中条件模拟 1笔/);
    assert.match(node('inventory-count').textContent, /匹配1 \/ 1条/);
  }
});
