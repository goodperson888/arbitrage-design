import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const UI = require('../../src/arb_research/live/static/paper-ui.js');

test('late details compensate only the remaining shift above the reader', () => {
  const doc = globalThis.document, scroll = globalThis.scrollBy, changes = [];
  globalThis.document = { hidden: false };
  globalThis.scrollBy = ({top}) => changes.push(top);
  let top = -100, height = 180;
  const node = { isConnected: true, getBoundingClientRect: () => ({top, height, bottom: top + height}) };
  try {
    assert.equal(UI.keepReadingPosition(node), undefined, 'account is still visible');
    const comparison = UI.keepReadingPosition(node, 'top');
    top += 300;
    comparison();
    top = -600;
    const chart = UI.keepReadingPosition(node);
    height += 900;
    top -= 250; // Browser already compensated part of the expansion.
    chart();
    top = -1200;
    const anchored = UI.keepReadingPosition(node);
    top -= 60; height += 60;
    anchored();
    const obsolete = UI.keepReadingPosition(node);
    node.isConnected = false; top += 80;
    obsolete();
    assert.deepEqual(changes, [300, 650]);
  } finally { globalThis.document = doc; globalThis.scrollBy = scroll; }
});

test('opening a detail shows the live summary and only its own recent fills and settlements', () => {
  const events = Array.from({ length: 6 }, (_, index) => ({ accountId: 'A', type: 'FILLED', marketId: `m${index}`, cost: 1 }));
  events.push({ accountId: 'B', type: 'SETTLED', marketId: 'other' },
    { accountId: 'A', type: 'NO_FILL', marketId: 'rejected' },
    { accountId: 'A', type: 'SETTLED', marketId: '<last>', pnl: 3 });
  const html = UI.accountMount('inventory', { id: 'A', pnl: 7, wins: 3, losses: 1 }, events);
  assert.match(html, /当前账户快照.*\+7U.*3 胜 1 负/);
  assert.match(html, /&lt;last&gt;.*m5.*m2/);
  assert.doesNotMatch(html, /other|rejected|m0|m1|<last>/);
  assert.equal(events[0].marketId, 'm0');
});

test('batch filters describe old ledgers and execution observations in Chinese without exposing English IDs', () => {
  assert.equal(UI.batchDisplayLabel('existing-inventory'), '原候选81条 · 旧账本');
  assert.equal(UI.batchDisplayLabel('existing-legacy'), '原6条候选 · 旧账本');
  assert.equal(UI.batchDisplayLabel('new-methods-20261206-d300'), '新方法首批 · 300毫秒');
  assert.equal(UI.batchDisplayLabel('new-methods-20261206-d1000'), '新方法首批 · 1秒');
  assert.equal(UI.batchDisplayLabel('unexplained-english', 2), '新增观察批次（第3批）');
  assert.equal(UI.batchDisplayLabel('internal', 0, '客户自选观察批次'), '客户自选观察批次');
});

test('filter dropdown keeps its ledger identifier while displaying a translated batch name', () => {
  const previous = globalThis.document;
  const batch = { value: 'existing-inventory', dataset: {}, innerHTML: '' };
  const nodes = { 'test-failures': {}, 'test-balance': { value: 'active', options: [] }, 'test-batch': batch, 'test-filter-status': {} };
  globalThis.document = { getElementById: (id) => nodes[id] };
  try {
    UI.updateFilterContext('test', [UI.accountMetrics({ batchId: 'existing-inventory', sizing: 'martin11' })], false);
    assert.match(batch.innerHTML, /value="existing-inventory">原候选81条 · 旧账本/);
    assert.equal(batch.value, 'existing-inventory');
    UI.updateFilterContext('test', [UI.accountMetrics({ batchId: 'existing-inventory', sizing: 'martin11', batchLabel: '原策略观察批次' })], false);
    assert.match(batch.innerHTML, />原策略观察批次</);
    assert.equal(batch.value, 'existing-inventory');
  } finally { globalThis.document = previous; }
});

test('all AND conditions apply before pagination, including matches beyond the first page', () => {
  const rows = Array.from({ length: 81 }, (_, i) => UI.accountMetrics({ id: String(i), sizing: 'martin11', wins: i, losses: 1,
    pnl: i, maxDrawdown: i % 4, maxLossStreak: i % 5, capLossCycles: i % 7 === 0 ? 1 : 0,
    cash: 2047, batchId: i >= 60 ? 'new-batch' : 'existing-inventory', startedUs: 1 }, 4 * 86400000000));
  const filters = [{ field: 'batchId', op: 'eq', value: 'new-batch' }, { field: 'settledTrades', op: 'gte', value: 65 },
    { field: 'maxDrawdown', op: 'lte', value: 2 }, { field: 'failures', op: 'eq', value: 0 },
    { field: 'observationDays', op: 'gte', value: 3 }];
  const filtered = rows.filter((row) => UI.matchesFilters(row, filters));
  assert.ok(filtered.length > 0);
  assert.ok(filtered.every((row) => Number(row.id) >= 64));
  const page = UI.paginate(filtered, 1, 30);
  assert.equal(page.total, filtered.length);
  assert.deepEqual(page.rows, filtered);
});

test('pagination clamps stale jump values and supports 30, 50 and 100 rows', () => {
  const rows = Array.from({ length: 81 }, (_, id) => ({ id }));
  assert.deepEqual(UI.paginate(rows, 3, 30).rows.map((row) => row.id), rows.slice(60).map((row) => row.id));
  assert.equal(UI.paginate(rows, 99, 50).page, 2);
  assert.equal(UI.paginate(rows, -5, 100).page, 1);
  assert.equal(UI.paginate(rows, 1, 100).rows.length, 81);
  assert.equal(UI.paginate([], 9, 30).totalPages, 1);
});

test('return and drawdown percentages use original capital, not accumulated spending', () => {
  const m = UI.accountMetrics({ sizing: 'martin11', pnl: 20.47, maxDrawdown: 40.94, spent: 9999, initialCapital: 2047 });
  assert.equal(m.roiPct, 1);
  assert.equal(m.maxDrawdownPct, 2);
  assert.equal(m.batchId, 'existing-inventory');
});

test('fixed 1U has no 11-level failure concept and old failed accounts remain addressable', () => {
  const fixed = UI.accountMetrics({ sizing: 'fixed', pnl: 1, capLossCycles: 99, maxLossStreak: 15, source: 'legacy' });
  assert.equal(fixed.failures, null);
  assert.equal(fixed.maxLossStreak, 15);
  assert.equal(fixed.roiPct, 1);
  assert.equal(fixed.batchId, 'existing-legacy');
  assert.equal(UI.accountMetrics({ sizing: 'fixed', source: 'inventory' }).initialCapital, 2047);
  const historical = UI.accountMetrics({ sizing: 'martin11', capLossCycles: 2, cash: 100 });
  assert.equal(historical.balanceStatus, 'historical_failure');
  assert.equal(UI.matchesFilters(historical, []), true);
  assert.equal(UI.matchesFilters(historical, [{ field: 'failures', op: 'eq', value: 0 }]), false);
  assert.equal(UI.accountMetrics({ failureStopped: true, stopped: true, cash: 5 }).balanceStatus, 'failure_stopped');
});

test('microsecond dates render in Asia/Shanghai regardless of machine timezone', () => {
  assert.match(UI.stamp(Date.UTC(2026, 11, 6, 0, 0) * 1000), /2026.*12.*6.*08:00:00/);
  assert.equal(UI.stamp(null), '—');
});

test('chart refresh reuses one instance and retains zoom and legend while linking drawdown', () => {
  const oldDocument = globalThis.document, oldStyle = globalThis.getComputedStyle, oldEcharts = globalThis.echarts;
  let initCount = 0, previous, options;
  const chart = { getOption: () => previous, setOption: (next) => { options = next; }, resize: () => {}, dispose: () => {} };
  globalThis.document = { documentElement: {} };
  globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' });
  globalThis.echarts = { init: () => { initCount++; return chart; } };
  const node = { classList: { add() {}, remove() {} }, textContent: '' };
  try {
    const points = [{ ts: 1_000_000, equity: 100, pnl: 0, drawdown: 0 }, { ts: 2_000_000, equity: 99, pnl: -1, drawdown: 1 }];
    UI.renderChart(node, 'test-chart', points, { capital: 100 });
    previous = { dataZoom: [{ start: 25, end: 70 }], legend: [{ selected: { '回撤 U': false } }] };
    UI.renderChart(node, 'test-chart', [...points, { ts: 3_000_000, equity: 101, pnl: 1, drawdown: 0 }], { capital: 100 });
    assert.equal(initCount, 1);
    assert.equal(options.dataZoom[0].start, 25);
    assert.equal(options.dataZoom[0].end, 70);
    assert.equal(options.legend.selected['回撤 U'], false);
    assert.deepEqual(options.dataZoom[0].xAxisIndex, [0, 1]);
    assert.deepEqual(options.axisPointer.link, [{ xAxisIndex: 'all' }]);
    assert.equal(options.series[1].yAxisIndex, 1);
  } finally { globalThis.document = oldDocument; globalThis.getComputedStyle = oldStyle; globalThis.echarts = oldEcharts; }
});

test('missing local chart resource gives a clear degradation message', () => {
  const oldEcharts = globalThis.echarts;
  delete globalThis.echarts;
  const node = { classList: { add() {} }, textContent: '' };
  UI.renderChart(node, 'missing-chart', [{ ts: 1, equity: 100 }]);
  assert.match(node.textContent, /本地 ECharts 5\.6\.0 未加载/);
  assert.match(node.textContent, /数值摘要与账本表格仍可查看/);
  globalThis.echarts = oldEcharts;
});

test('account inspection panels fail independently and a subsequent render can recover', () => {
  const entries = require('../../src/arb_research/live/static/paper-entries.js');
  const quality = require('../../src/arb_research/live/static/execution-diagnostics.js');
  const mount = () => UI.accountMount('inventory', { id: 'inventory-paper-v1:T073_A5_NONE:martin11' });
  try {
    delete globalThis.PaperEntries;
    delete globalThis.ExecutionDiagnostics;
    const missing = mount();
    assert.match(missing, /入场与未成交记录.*paper-entries\.js.*不代表没有记录.*Ctrl\+F5/);
    assert.match(missing, /执行质量.*execution-diagnostics\.js.*刷新/);
    globalThis.ExecutionDiagnostics = quality;
    for (const [component, reason] of [
      [{ mount: entries.mount }, /版本不匹配/],
      [{ ...entries, ready: false }, /初始化未完成/],
      [{ ...entries, mount: () => '' }, /未生成查看入口/],
      [{ ...entries, mount() { throw new Error('<bad>'); } }, /生成查看入口失败.*&lt;bad&gt;/],
    ]) {
      globalThis.PaperEntries = component;
      const partial = mount();
      assert.match(partial, reason);
      assert.match(partial, /data-execution-diagnostics/);
      assert.doesNotMatch(partial, /<bad>|data-paper-entries/);
    }
  } finally {
    globalThis.PaperEntries = entries;
    globalThis.ExecutionDiagnostics = quality;
  }
  const normal = mount();
  assert.match(normal, /data-paper-entries.*data-persist-key="entries:inventory:inventory-paper-v1:T073_A5_NONE:martin11"/);
  assert.match(normal, /data-persist-key="execution:paper:inventory:inventory-paper-v1:T073_A5_NONE:martin11"/);
  assert.doesNotMatch(normal, /data-tool-error|Ctrl\+F5/);
  assert.match(entries.markup({ items: [], counts: {} }), /没有可用的入场记录.*不能据此判断没有信号/);
  assert.match(entries.markup({ items: [], counts: { idle: 5 } }), /未找到匹配记录.*全部场次/);
});
