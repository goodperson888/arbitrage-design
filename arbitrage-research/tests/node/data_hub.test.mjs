import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
const require = createRequire(import.meta.url);
const UI = require('../../src/arb_research/live/static/data-hub.js');

test('unknown numeric values stay unknown and cumulative snapshots do not get summed', () => {
  for (const value of [null, undefined, '', false, true, 'bad', NaN, Infinity]) assert.equal(UI.money(value), '—');
  assert.equal(UI.money('0'), '0U');
  assert.equal(UI.money('2.125'), '+2.125U');
  const rows = [
    { sourceId: 'a', rule: 'A5', sizing: 'martin11', pnl: '2', cyclePnl: '-1', completedPnl: '3', maxDrawdown: '1.1' },
    { sourceId: 'b', rule: 'A5', sizing: 'martin11', pnl: '4', cyclePnl: '-2', completedPnl: '6', maxDrawdown: '2.1' },
  ];
  const html = UI.accountsMarkup(rows, [{ id: 'a', label: '电脑A' }, { id: 'b', label: '电脑B' }]);
  assert.match(html, /电脑A/); assert.match(html, /电脑B/);
  assert.equal((html.match(/<tr>/g) || []).length, 2);
  assert.match(html, /\+2U/); assert.match(html, /-1U/);
});

test('conflicts prevent import while missing periods and source warnings remain visible', () => {
  const html = UI.previewMarkup({ source: { id: 'a', label: '采集机' }, selection: { kind: 'market', periods: [5, 15] },
    newRecords: 5, duplicateRecords: 3, conflicts: 1, canImport: false, warningCount: 1,
    warnings: [{ stream: 'raw/x.ndjson', line: 12, message: '尾行未完成' }], missing: ['15分钟目录未找到'] });
  assert.match(html, /已阻止导入/); assert.match(html, /5 \/ 15分钟/);
  assert.match(html, /15分钟目录未找到/); assert.match(html, /尾行未完成/);
});

test('all imported identifiers and errors are escaped', () => {
  const bad = '\"><script>alert(1)</script>';
  const html = UI.previewMarkup({ source: { id: bad, label: bad }, warnings: [{ stream: bad, line: 1, message: bad }],
    conflictExamples: [{ stream: bad, line: 2 }], missing: [bad] })
    + UI.accountsMarkup([{ sourceId: bad, rule: bad, id: bad, sizing: bad, metadata: { definitionVersion: bad } }], [{ id: bad, label: bad }]);
  assert.doesNotMatch(html, /<script>/); assert.match(html, /&lt;script&gt;/);
});

test('job statuses expose progress and keep cancel state distinct', () => {
  assert.equal(UI.busy({ status: 'running' }), true);
  assert.equal(UI.busy({ status: 'cancelling' }), true);
  assert.equal(UI.busy({ status: 'failed' }), false);
  assert.match(UI.jobText({ kind: 'preview', status: 'running', progress: { totalObjects: 5, objects: 2, rows: 10 } }), /分块 2 \/ 5/);
  assert.match(UI.jobText({ kind: 'export', status: 'cancelled' }), /导出已取消/);
});

test('new tab deep links and forms retain accessible labels and shared pagination', () => {
  const html = readFileSync(new URL('../../src/arb_research/live/static/index.html', import.meta.url), 'utf8');
  const tabs = readFileSync(new URL('../../src/arb_research/live/static/candidates.js', import.meta.url), 'utf8');
  const js = readFileSync(new URL('../../src/arb_research/live/static/data-hub.js', import.meta.url), 'utf8');
  assert.match(html, /aria-controls="panel-data-hub"/);
  assert.match(html, /id="panel-data-hub"[^>]+role="tabpanel"/);
  assert.match(tabs, /#data-hub/);
  assert.match(html, /id="dh-period-15"[^>]+checked/);
  assert.match(html, /不是导出日期内的单独收益/);
  assert.match(js, /UI\.bindPager\("dh"/);
  assert.match(js, /queryAbort\?\.abort\(\)/);
  assert.match(js, /document\.hidden/);
});
