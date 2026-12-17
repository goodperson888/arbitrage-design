import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

test('traffic details count shared feeds once, defer projections and stop polling when hidden', () => {
  const nodes = {}, handlers = {}, polls = [];
  const listen = (key, fn) => { handlers[key] = fn; };
  const $ = id => nodes[id] ??= { open: false, addEventListener: listen };
  const document = { hidden: false, addEventListener: listen };
  const window = { addEventListener: listen, MonitorPolling: { createPoller(config) {
    const poll = { ...config, refresh() { this.active = true; }, stop() { this.active = false; } };
    polls.push(poll);
    return poll;
  } } };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/traffic.js', import.meta.url), 'utf8'),
    { $, document, window, number: String, escapeHtml: String });
  assert.equal(polls.length, 0);
  $('traffic-diagnostics').open = true;
  handlers.toggle();
  const poll = polls[0];
  assert.equal(poll.url(), '/api/traffic');
  assert.equal(poll.intervalMs, 5000);
  const state = { shared: true, workers: ['5m', '15m'], rows: [
    { source: 'BINANCE', recent: 1000000, total: 9300000, seconds: 61, scope: 'shared' },
    { source: 'EXECUTION', recent: 0, total: 700000, seconds: 5, scope: 'paper' },
  ] };
  poll.render(state);
  assert.equal($('traffic-minute').textContent, '1 MB');
  assert.equal($('traffic-total').textContent, '10 MB');
  assert.match($('traffic-hour').textContent, /采样未满/);
  assert.match($('traffic-rows').innerHTML, /5 \+ 15 分钟共用/);
  state.rows[1].seconds = 60;
  poll.render(state);
  assert.equal($('traffic-hour').textContent, '60 MB');
  document.hidden = true;
  handlers.visibilitychange();
  assert.equal(poll.active, false);
  document.hidden = false;
  handlers.visibilitychange();
  assert.equal(polls[1].active, true);
  $('traffic-diagnostics').open = false;
  handlers.toggle();
  assert.equal(polls[1].active, false);
});
