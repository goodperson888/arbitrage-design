import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { readJSON, createReader, progressMarkup, diagnostics } = require('../../src/arb_research/live/static/analysis-ui.js');
const response = value => ({ ok: true, json: async () => value });

test('diagnostics distinguish sleep, pause, backlog and stalled progress', () => {
  const idle = { phase: 'ready', active: false, policy: 'demand' };
  const paused = { ...idle, policy: 'paused', remainingSeconds: 100 };
  const html = diagnostics({ labels: { foo: '<foo>' }, combinations: { foo: idle, bar: paused },
    accounts: { foo: { phase: 'reading', lastProgressSeconds: 60, backlogBytes: 2048 } } });
  assert.match(html, /按需休眠/);
  assert.match(html, /已暂停/);
  assert.match(html, /60 秒未读取新记录/);
  assert.match(html, /2.0 KB/);
  assert.match(html, /&lt;foo&gt;/);
  assert.doesNotMatch(progressMarkup(paused), /预计剩余|已同步/);
});

test('deadline covers a stalled JSON body and clears its timer', async () => {
  let signal, canceled = 0;
  await assert.rejects(readJSON('/slow', { timeoutMs: 5 }, {
    fetch: async (_url, options) => { signal = options.signal; return { ok: true, json: () => new Promise(() => {}) }; },
    cancel(timer) { ++canceled; clearTimeout(timer); },
  }), /请求超时/);
  assert.ok(signal.aborted);
  assert.equal(canceled, 1);
});

test('an already aborted request never starts network work', async () => {
  const controller = new AbortController(); controller.abort();
  await assert.rejects(readJSON('/old', { signal: controller.signal }, {
    fetch: () => assert.fail('aborted request must not start'),
  }), { name: 'AbortError' });
});

test('latest reader ignores stale results even if fetch ignores cancellation', async () => {
  const pending = [], rendered = [], errors = [], signals = [];
  const reader = createReader({ fetch: (_url, options) => { signals.push(options.signal); return new Promise(resolve => pending.push(resolve)); },
    render: value => rendered.push(value), error: error => errors.push(error) });
  const old = reader.read('/old');
  const latest = reader.read('/latest');
  assert.ok(signals[0].aborted);
  pending[1](response('latest')); await latest;
  pending[0](response('old')); await old;
  assert.deepEqual(rendered, ['latest']);
  assert.deepEqual(errors, []);
  assert.equal(reader.busy, false);
});

test('pending details do not block list requests or cancellation', async () => {
  const detail = createReader({ fetch: () => new Promise(() => {}) });
  const pending = detail.read('/detail');
  const list = createReader({ fetch: async () => response({ total: 32 }) });
  assert.equal((await list.read('/list')).value.total, 32);
  assert.equal(detail.busy, true);
  detail.cancel();
  assert.deepEqual(await pending, { stale: true });
});

test('progress reports real bytes and stages, escapes warnings and marks incomplete history', () => {
  const partial = progressMarkup({ phase: 'saving_index', readBytes: 512, totalBytes: 1024, percent: 50, events: 3,
    indexError: '<unsafe>', remainingSeconds: 30 });
  assert.match(partial, /提交独立索引/);
  assert.match(partial, /50.0%/);
  assert.match(partial, /当前为部分统计/);
  assert.match(partial, /&lt;unsafe&gt;/);
  assert.doesNotMatch(partial, /预计剩余/);
  assert.doesNotMatch(progressMarkup({ phase: 'ready' }), /当前为部分统计|<progress/);
  assert.match(progressMarkup({ phase: 'ready', readBytes: 1, totalBytes: 2 }), /当前为部分统计/);
});

test('batch synchronization distinguishes initial indexing from resumed work and waits for a useful ETA', () => {
  const progress = { phase: 'reading', indexFormat: 'sqlite-v2', indexMode: 'full',
    readBytes: 4 * 1024 ** 2, totalBytes: 787 * 1024 ** 2, elapsedSeconds: 35, remainingSeconds: 6332 };
  assert.match(progressMarkup(progress), /建立历史索引/);
  assert.match(progressMarkup(progress), /1 小时 45 分钟/);
  assert.doesNotMatch(progressMarkup({ ...progress, elapsedSeconds: 1 }), /预计剩余/);
  const resumed = progressMarkup({ ...progress, resumedBytes: progress.readBytes - 1, throttled: true });
  assert.match(resumed, /从已保存位置继续.*优先保障行情/);
  assert.doesNotMatch(resumed, /预计剩余/);
});
