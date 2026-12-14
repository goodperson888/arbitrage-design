import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const ED = require('../../src/arb_research/live/static/execution-diagnostics.js');

test('diagnostics keep missing values distinct from measured zero and escape every identity', () => {
  for (const v of [null, undefined, '', ' ', [], {}, true, false, NaN, Infinity, 'NaN']) assert.equal(ED.finite(v), false);
  assert.equal(ED.finite('0'), true);
  const attack = '\"><script>bad</script>';
  const html = ED.mount(attack, attack) + ED.itemMarkup({ side: attack, marketId: attack, reason: attack,
    status: 'unknown', markouts: [{ horizonSeconds: 1, status: 'missing', flags: [attack] }] });
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
  assert.match(html, /待核实，不能算零成交/);
  assert.match(html, /未成交不计交易收益/);
  assert.doesNotMatch(html, /VWAP 0/);
});

test('time basis, missing samples, depth and non-causal comparison remain explicit', () => {
  const html = ED.groupMarkup({ mode: 'live', counts: {}, strata: { 'UP|40-45|030-060': {} },
    markouts: { '1|confirmation_observed': { observed: 1, missing: 2, midChangeSamples: 0 } } });
  assert.match(html, /本机首次确认观察时点/);
  assert.match(html, /相关性对照/);
  assert.match(html, /不代表所有理论信号/);
  const item = ED.itemMarkup({ status: 'filled', markouts: [{ status: 'missing', flags: ['process_restarted'] }] });
  assert.match(item, /进程中断未采到/);
  assert.match(item, /未扣卖出手续费/);
  assert.match(item, /买盘不足不按买一价假设整仓可卖/);
  assert.match(ED.markup({ health: { errors: 1, complete: false } }), /诊断不完整/);
});

test('diagnostics load only when expanded, cancel on close and ignore obsolete responses', async () => {
  const events = {}, pending = [], buttons = [{ disabled: false }, { disabled: false }];
  const fields = {
    '[data-execution-status]': { textContent: '' }, '[data-execution-content]': { innerHTML: '' },
    '[data-execution-page]': { textContent: '' }, '[data-execution-jump]': { value: '1' },
    '[data-execution-action="prev"]': buttons[0], '[data-execution-action="next"]': buttons[1],
  };
  const node = { open: false, isConnected: true, dataset: { diagnosticTarget: 'paper', diagnosticSource: 'batch', diagnosticAccount: 'a' },
    matches: () => true, querySelector: (q) => fields[q], querySelectorAll: () => buttons,
    setAttribute() {}, removeAttribute() {} };
  const context = { module: { exports: {} }, document: { addEventListener: (name, fn) => { events[name] = fn; } },
    URLSearchParams, AbortController, setTimeout, clearTimeout, fetch: (url, options) => {
      assert.match(url, /^\/api\/execution-diagnostics\?/);
      return new Promise((resolve) => pending.push({ resolve, options }));
    } };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/execution-diagnostics.js', import.meta.url), 'utf8'), context);
  assert.equal(pending.length, 0);
  node.open = true; events.toggle({ target: node });
  node.open = false; events.toggle({ target: node });
  assert.equal(pending[0].options.signal.aborted, true);
  node.open = true; events.toggle({ target: node });
  const settle = async (item, text) => {
    item.resolve({ ok: true, json: async () => ({ status: 'ready', groups: [{ mode: 'paper', strategyId: text }], total: 0, page: 1, totalPages: 1 }) });
    await new Promise((resolve) => setImmediate(resolve));
  };
  await settle(pending[1], '最新');
  await settle(pending[0], '过时');
  assert.match(fields['[data-execution-content]'].innerHTML, /最新/);
  assert.doesNotMatch(fields['[data-execution-content]'].innerHTML, /过时/);
  assert.equal(buttons[0].disabled, true);
});
