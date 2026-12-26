import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const LC = require('../../src/arb_research/live/static/live-comparison.js');
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const deferred = () => { let resolve; const promise = new Promise((done) => { resolve = done; }); return { promise, resolve }; };

test('all seven classifications stay separate and unknown states remain unresolved', () => {
  for (const status of ['matched', 'account_mismatch', 'insufficient_evidence', 'paper_only', 'live_only', 'pending', 'ambiguous']) {
    assert.equal(LC.classification({ status }), status);
    assert.match(LC.rowsMarkup([{ id: status, status }]), new RegExp(`data-status="${status}"`));
  }
  assert.equal(LC.classification({ status: 'new-server-state' }), 'pending');
  assert.equal(LC.classification(), 'pending');
});

test('missing numbers are not zero and differences need the appropriate evidence', () => {
  for (const value of [null, undefined, '', '  ', false, true, NaN, Infinity, 'bad']) {
    assert.equal(LC.number(value), '—');
    assert.equal(LC.amount(value), '—');
    assert.equal(LC.signed(value), '—');
  }
  assert.equal(LC.number(0), '0');
  assert.equal(LC.amount('0'), '0U');
  assert.equal(LC.signed(0), '0');
  const row = { delta: { vwap: 0.01, pnl: -1 }, match: {} };
  assert.equal(LC.delta(row, 'vwap'), '—');
  assert.equal(LC.delta(row, 'pnl'), '—');
  row.match.executionComparable = true;
  assert.equal(LC.delta(row, 'vwap'), '+0.01');
  assert.equal(LC.delta(row, 'pnl'), '—');
  row.match.settledComparable = true;
  assert.equal(LC.delta(row, 'pnl', 'U'), '-1U');
  assert.equal(LC.delta(row, 'fee'), '—');
});

test('table and local details escape identifiers, strategy names, notes and unknown statuses', () => {
  const unsafe = '"><script>alert(1)</script>';
  const row = { id: unsafe, strategyName: unsafe, instanceId: unsafe, slug: unsafe, side: unsafe, status: 'matched',
    paper: { status: unsafe }, live: { orderId: unsafe, remoteId: unsafe },
    match: { confidence: 'candidate', missing: [unsafe], reasons: [unsafe] }, notes: [unsafe] };
  const markup = LC.rowsMarkup([row], new Set([unsafe]));
  assert.doesNotMatch(markup, /<script>|" onclick=|id="lc-row-"><script>/);
  assert.match(markup, /&lt;script&gt;/);
  assert.match(markup, /候选关联，非同源影子/);
  assert.match(markup, /不能当作同一决策生成的纸实影子对照/);
  assert.match(markup, /其他状态：&quot;&gt;&lt;script&gt;/);
  assert.match(markup, /aria-expanded="true"/);
  assert.match(markup, /未决、缺失或不可比字段保留“—”/);
  assert.doesNotMatch(LC.rowsMarkup([{ id: 'pending', status: 'pending' }]), /-1U|亏损|判输/);
});

test('local submit, acknowledgement and confirmation evidence never substitutes for exchange execution', () => {
  const row = { paper: {}, live: { submittedUs: 1796601600000000, acknowledgedUs: 1796601600100000, confirmedUs: 1796601600200000 },
    match: { missing: ['quantity', 'fee', 'paperFill'], reasons: ['budget不同', 'step不同', 'definitionHash不同', 'sourceHash不同'] } };
  const markup = LC.detailMarkup(row);
  for (const label of ['本机发送边界', '本机收到回执', '本机确认观察']) assert.match(markup, new RegExp(`<th>${label}</th><td>—</td><td>2026/12/7`));
  assert.match(markup, /实际成交时间（有来源才显示）<\/th><td>—<\/td><td>—<\/td>/);
  assert.match(markup, /不能替代交易所撮合时间/);
  assert.match(markup, /缺少证据：成交份额；费用；纸上成交证据/);
  assert.match(markup, /本笔预算不同/);
  assert.match(markup, /下注档位不同/);
  assert.match(markup, /规则指纹不同/);
  assert.match(markup, /核心指纹不同/);
  assert.match(markup, /执行时间差 —/);
});

test('summary labels explain settled-only totals and preserve missing profits', () => {
  const markup = LC.summaryMarkup({ summary: { total: 0, matched: 0, paperPnl: null, livePnl: null, pnlDelta: null } });
  assert.match(markup, /筛选范围记录<\/dt><dd>0<\/dd>/);
  assert.match(markup, /可比已结算实盘净收益<\/dt><dd>—<\/dd>/);
  assert.match(markup, /单边、未决、歧义及预算或档位不同的记录不混入/);
  assert.match(markup, /本金环境差异单独标注/);
  assert.match(markup, /不能直接称为执行误差/);
  assert.doesNotMatch(markup, /可比已结算实盘净收益<\/dt><dd>0U/);
  assert.match(LC.summaryMarkup({ summary: { settledComparable: 0, livePnl: 0, paperPnl: 0, pnlDelta: 0 } }), /可比已结算实盘净收益<\/dt><dd>—<\/dd>/);
});

test('scope distinguishes snapshot cutoff, record coverage and known activation windows', () => {
  assert.match(LC.scopeMarkup({}), /尚未关联实盘数据/);
  assert.doesNotMatch(LC.scopeMarkup({}), /0U/);
  const data = { link: { linked: true }, filters: { instanceId: 'chosen', from: '2026-12-01', to: '2026-12-07' },
    instances: [{ instanceId: 'chosen', coverageKnown: false }], meta: { coverage: { cutoffUs: 1796601600000000,
      paper: { inventory: { firstDecisionUs: 1796601600000000, lastDecisionUs: 1796601610000000 } },
      live: { firstDecisionUs: null, lastDecisionUs: null }, overlap: {} } } };
  const markup = LC.scopeMarkup(data);
  assert.match(markup, /本次对照快照截止/);
  assert.match(markup, /实盘决策 尚无可确认/);
  assert.match(markup, /不能把纸上单直接判为实盘漏单/);
  data.instances[0] = { instanceId: 'chosen', coverageKnown: true, activeIntervals: [{ fromUs: 1796601600000000, toUs: null }] };
  assert.match(LC.scopeMarkup(data), /实盘启用范围：.*仍在启用/);
});

test('filters validate real inclusive dates and permit simultaneous criteria', async () => {
  assert.match(LC.validateFilters({ from: '2026-02-30' }), /有效日期/);
  assert.match(LC.validateFilters({ from: '2026-12-07', to: '2026-12-06' }), /晚于/);
  assert.equal(LC.validateFilters({ from: '2025-12-07', to: '2026-12-07' }), '');
  assert.match(LC.validateFilters({ from: '2025-12-06', to: '2026-12-07' }), /366天/);
  const calls = [];
  const controller = LC.createController({ fetch: async (...args) => { calls.push(args); return response({ rows: [] }); } });
  const filters = { instanceId: '测试:固定', from: '2026-12-01', to: '2026-12-07', status: 'insufficient_evidence', page: 2, pageSize: 50 };
  assert.equal((await controller.refresh(filters)).ok, true);
  assert.deepEqual(Object.fromEntries(new URL(calls[0][0], 'http://localhost').searchParams), { ...filters, page: '2', pageSize: '50' });
  assert.equal(calls[0][1].cache, 'no-store');
});

test('HTTP and malformed responses preserve the last good data and restore loading state', async () => {
  const good = { total: 1, rows: [{ id: 'saved' }] }, seen = [], errors = [];
  const responses = [response(good), response({ error: '<local path unavailable>' }, 400), { ok: true, status: 200, json: async () => { throw new Error('bad json'); } }];
  const controller = LC.createController({ fetch: async () => responses.shift(), onData: (value) => seen.push(value), onError: (message) => errors.push(message) });
  await controller.refresh();
  assert.equal((await controller.refresh()).ok, false);
  assert.equal((await controller.refresh()).ok, false);
  assert.deepEqual(seen, [good]);
  assert.equal(controller.snapshot().lastData, good);
  assert.equal(controller.snapshot().loading, false);
  assert.match(errors[0], /local path unavailable/);
  assert.match(errors[1], /有效JSON/);
});

test('out-of-order responses never replace newer results and invalidation suppresses hidden-page reads', async () => {
  const old = deferred(), current = deferred(), hidden = deferred(), seen = [];
  const requests = [old, current, hidden];
  const controller = LC.createController({ fetch: () => requests.shift().promise, onData: (value) => seen.push(value) });
  const first = controller.refresh({ page: 1 });
  const second = controller.refresh({ page: 2 });
  current.resolve(response({ page: 2 })); await second;
  old.resolve(response({ page: 1 })); assert.equal((await first).stale, true);
  const third = controller.refresh(); controller.invalidate(); hidden.resolve(response({ page: 3 }));
  assert.equal((await third).stale, true);
  assert.deepEqual(seen, [{ page: 2 }]);
  assert.equal(controller.snapshot().loading, false);
});

test('link and unlink send only local association fields and serialize duplicate mutations', async () => {
  const held = deferred(), calls = [], linked = [];
  const controller = LC.createController({ fetch: async (url, options) => {
    calls.push([url, options]);
    if (calls.length === 1) return held.promise;
    return response({ link: { linked: !url.endsWith('unlink') }, rows: [] });
  }, onLinked: (_data, action) => linked.push(action), getParameters: () => ({ page: 1, instanceId: 'selected' }) });
  const action = controller.link(' /tmp/local/live-v2.sqlite3 ');
  assert.equal(controller.snapshot().mutating, true);
  assert.equal((await controller.link('/tmp/other')).skipped, true);
  assert.equal((await controller.refresh()).skipped, true);
  held.resolve(response({ linked: true })); await action;
  assert.deepEqual(JSON.parse(calls[0][1].body), { path: '/tmp/local/live-v2.sqlite3' });
  assert.equal(calls[0][1].method, 'POST');
  await controller.unlink();
  assert.deepEqual(JSON.parse(calls[2][1].body), {});
  assert.deepEqual(linked, ['link', 'unlink']);
  assert.equal(controller.snapshot().mutating, false);
});

test('failed association reports validation clearly and always restores controls', async () => {
  const errors = [];
  const controller = LC.createController({ fetch: async () => response({ error: '只支持本机绝对路径' }, 400), onError: (message) => errors.push(message) });
  assert.equal((await controller.link('')).ok, false);
  assert.equal((await controller.link('relative')).ok, false);
  assert.equal(controller.snapshot().mutating, false);
  assert.match(errors[1], /数据连接失败：只支持本机绝对路径/);
  assert.doesNotMatch(errors[1], /结果未确认/);
});

function navigationView(hash) {
  const nodes = new Map(), events = new Map(), microtasks = [];
  const controls = {
    'tab-original': 'panel-original', 'tab-strategies': 'panel-strategies', 'tab-partners': 'panel-partners',
    'tab-quality': 'panel-quality', 'tab-live-comparison': 'panel-live-comparison', 'tab-data-hub': 'panel-data-hub', 'tab-inventory': 'panel-inventory', 'tab-candidates': 'panel-candidates',
  };
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, { hidden: true, listeners: {}, attrs: { 'aria-controls': controls[id] },
      addEventListener(type, handler) { this.listeners[type] = handler; }, setAttribute(key, value) { this.attrs[key] = value; },
      getAttribute(key) { return this.attrs[key]; }, removeAttribute(key) { delete this.attrs[key]; },
      focus() { this.focused = true; }, querySelectorAll: () => [], contains: () => false });
    return nodes.get(id);
  };
  const location = { hash }, window = { PaperUI: { bindFilters() {}, pagerMarkup: () => '', bindPager: () => () => {} },
    addEventListener(type, handler) { events.set(type, handler); }, dispatchEvent() {} };
  const document = { getElementById: node, querySelectorAll: () => [], addEventListener() {} };
  const history = { replaceState(_state, _title, value) { location.hash = value; } };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/candidates.js', import.meta.url), 'utf8'), {
    window, document, location, history, queueMicrotask: (callback) => microtasks.push(callback),
    CustomEvent: class { constructor(type) { this.type = type; } }, clearTimeout() {}, setTimeout() {},
  });
  microtasks.forEach((callback) => callback());
  return { node, location, events };
}

test('data hub extends navigation while preserving all prior hashes and keyboard navigation', () => {
  for (const [hash, main, source] of [
    ['#original', 'original'], ['#inventory', 'strategies', 'inventory'], ['#candidates', 'strategies', 'candidates'],
    ['#strategies', 'strategies', 'inventory'], ['#combinations', 'partners'], ['#partners', 'partners'], ['#quality', 'quality'], ['#live-comparison', 'live-comparison'], ['#data-hub', 'data-hub'],
  ]) {
    const view = navigationView(hash);
    if (hash === '#combinations') assert.equal(view.location.hash, '#partners');
    assert.equal(view.node(`panel-${main}`).hidden, false, hash);
    assert.equal(view.node(`tab-${main}`).attrs['aria-selected'], 'true', hash);
    if (source) assert.equal(view.node(`panel-${source}`).hidden, false, hash);
  }
  const view = navigationView('#original');
  view.node('tab-original').listeners.keydown({ key: 'End', preventDefault() {} });
  assert.equal(view.location.hash, '#data-hub');
  assert.equal(view.node('tab-data-hub').focused, true);
  view.node('tab-data-hub').listeners.keydown({ key: 'ArrowRight', preventDefault() {} });
  assert.equal(view.location.hash, '#original');
  view.node('tab-quality').listeners.click();
  assert.equal(view.location.hash, '#quality');
});

test('actual comparison view loads a visible deep link, preserves expansion on refresh and stops hidden polling', async () => {
  const nodes = new Map(), events = new Map(), intervals = [], calls = [];
  const node = (id) => {
    if (!nodes.has(id)) nodes.set(id, { hidden: false, value: '', dataset: {}, listeners: {}, attrs: {},
      addEventListener(type, handler) { this.listeners[type] = handler; }, setAttribute(key, value) { this.attrs[key] = value; } });
    return nodes.get(id);
  };
  const data = { link: { linked: true, path: '/tmp/local/live-v2.sqlite3' }, meta: { status: 'ready' },
    summary: { total: 1 }, instances: [], filters: {}, page: 1, total: 1, totalPages: 1,
    rows: [{ id: 'preserved', status: 'pending', slug: 'fixture-only', paper: { status: 'pending' } }] };
  const document = { getElementById: node, hidden: false, activeElement: null, addEventListener() {} };
  const window = { PaperUI: { ...require('../../src/arb_research/live/static/paper-ui.js'),
    patch: (target, markup) => { target.innerHTML = markup; }, pagerMarkup: () => '', bindPager: () => () => {} },
    fetch: async (...args) => {
      calls.push(args);
      if (!args[0].endsWith('/export')) return response(data);
      const decisionWindow = {basis:'live',side:'DOWN',anchorUs:1798218725001378,seconds:[{
        offset:0,secondUs:1798218725000000,paper:{stage:{state:'observed',reason:'卖一超出上限'}},live:[]}]};
      return {ok:true, blob:async () => new Blob([JSON.stringify({records:[{diagnostics:[{decisionWindow}]}]})])};
    },
    addEventListener(type, handler) { events.set(type, handler); } };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/live-comparison.js', import.meta.url), 'utf8'), {
    window, document, URLSearchParams, setInterval: (callback) => intervals.push(callback), Date,
  });
  await new Promise(setImmediate);
  assert.equal(calls.length, 1);
  assert.equal(node('lc-unlink').disabled, false);
  node('lc-rows').listeners.click({ target: { closest: () => ({ dataset: { lcRow: 'preserved' } }) } });
  assert.match(node('lc-rows').innerHTML, /aria-expanded="true"/);
  node('lc-refresh').listeners.click(); await new Promise(setImmediate);
  assert.match(node('lc-rows').innerHTML, /aria-expanded="true"/);
  assert.equal(calls.length, 2);
  const read = () => node('lc-rows').listeners.click({ target: { closest: () => ({ dataset: { lcWindow: 'preserved' } }) } });
  read(); read();
  assert.match(node('lc-rows').innerHTML, /正在读取本机证据/);
  await new Promise(setImmediate);
  assert.deepEqual(JSON.parse(calls[2][1].body), {ids:['preserved']});
  assert.match(node('lc-rows').innerHTML, /纸上当秒：卖一超出上限/);
  node('lc-refresh').listeners.click(); await new Promise(setImmediate);
  assert.match(node('lc-rows').innerHTML, /重新核对同秒/);
  assert.equal(calls.filter(([url]) => url.endsWith('/export')).length, 1);
  data.rows[0].paperAccountId = 'different';
  node('lc-refresh').listeners.click(); await new Promise(setImmediate);
  assert.doesNotMatch(node('lc-rows').innerHTML, /重新核对同秒|卖一超出上限/);
  node('panel-live-comparison').hidden = true;
  events.get('monitor-tab-change')(); intervals[0](); await new Promise(setImmediate);
  assert.equal(calls.length, 5);
});

test('decision replay distinguishes missing callbacks, depth, EMA, receipt and anonymous events', () => {
  const row = { strategyId:'<unsafe>', sizing:'martin11', mode:'live', startUs:1797640500000000,
    reasons:['<script>'], trace:{atUs:1797640711000000, stage:'probe', side:'DOWN', feeRate:'0.07', feeExponent:'1',
      book:{state:'in_range',freshnessSource:'clob_rest_snapshot',availableShares:'1.1',cap:'.50',rawSourceAgeUs:7000000}},
    firstProbe:{DOWN:[1797640711000000,false]}, marketEvents:{ORDER_SUBMITTING:1797640711000000},
    paper:{missing:18, samples:222, expected:240, status:'anomaly'} };
  const old = LC.roundsMarkup([row]);
  assert.match(old,/无回调证据/); assert.doesNotMatch(old,/理论报价深度不足|<script>|<unsafe>/);
  assert.match(old,/首探未允许/); assert.match(old,/不绑定账户/); assert.match(old,/进入发送阶段/);
  assert.match(old,/可见 1.1 份/); assert.match(old,/0.07 \/ 1/); assert.match(old,/缺 18 秒/);
  row.trace.probeQuotePassed=false;
  assert.match(LC.roundsMarkup([row]), /理论报价深度不足/);
});

test('export request sends only selected filters and uses server attachment name', async () => {
  const calls = [];
  const blob = new Blob(['{}'], { type: 'application/json' });
  const result = await LC.exportRequest({ instanceId: 'live-instance', from: '2026-12-22', to: '2026-12-22', status: 'paper_only' }, ['row-1'], {
    fetch: async (url, options) => {
      calls.push([url, JSON.parse(options.body)]);
      return { ok: true, status: 200, blob: async () => blob,
        headers: { get: (name) => name === 'content-disposition' ? 'attachment; filename="paper-live-comparison-20261222-0945.json"' : null } };
    },
  });
  assert.equal(calls[0][0], '/api/live-comparison/export');
  assert.deepEqual(calls[0][1], { instanceId: 'live-instance', from: '2026-12-22', to: '2026-12-22', status: 'paper_only', ids: ['row-1'] });
  assert.equal(result.filename, 'paper-live-comparison-20261222-0945.json');
  assert.equal(await result.blob.text(), '{}');
});

test('V2 local gate is not a platform refusal; motion buckets preserve missing and zero', () => {
  const row = {status:'live_only', statusDetail:'live_pre_send_blocked', paper:{move1:'小幅回落'},
    blocking:{stage:'pre_send',reason:'盘口余量不足'},
    live:{orderType:'FOK', status:'rejected',rejectOrigin:'local', localDepth:{availableShares:'2.55',cap:'0.50'},
      executionTiming:{recognitionToBlockUs:98000}, entryMotion:{side:'UP', atUs:1796608801000000, group:'短期反转',
        windows:{'1':{btcDelta:0,askDelta:0.03,askGroup:'中幅上涨',depthDelta:null}}}}};
  const html = LC.detailMarkup(row);
  assert.match(html, /本地发送前 · 盘口余量不足/);
  assert.equal(html.split('本地发送前 · 盘口余量不足').length, 2);
  assert.match(html, /识别至拦截 98 ms/);
  assert.match(html, /限价 0.5 内可见 2.55份/);
  assert.match(html, /小幅回落/);
  assert.match(html, /BTC 短期反转/);
  assert.match(html, /BTC 0 · 合约卖一 \+0.03（中幅上涨） · 深度 —/);
  assert.match(html, /纸上无此窗口/);
  assert.doesNotMatch(html, /平台FOK零成交/);
});

test('explicit venue rejection, missing evidence and escaped details remain distinct', () => {
  const venue = LC.detailMarkup({statusDetail:'live_venue_rejected', live:{rejectOrigin:'venue',
    rejectionCode:'market_buy_minimum', rejectionReason:'费前本金低于最低金额',
    sendLiquidity:{advisoryOnly:true,allowed:false}, rejectionDepth:{status:'updated',send:{bestAsk:0.48},response:{bestAsk:0.55}}}});
  assert.match(venue, /费前本金低于最低金额 · market_buy_minimum/);
  assert.match(venue, /仅记录，不作拦截/);
  assert.match(venue, /0.48 → 0.55/);
  const unknown = LC.detailMarkup({statusDetail:'live_reject_unknown', live:{status:'rejected',fok:null,rejectionReason:'<script>'}});
  assert.match(unknown, /拒绝阶段证据不足/);
  assert.doesNotMatch(unknown, /<script>|平台FOK零成交|非FOK/);
});

test('decision window keeps both microsecond clocks and probe permission independent of EMA', () => {
  const at = 1798218725001378, paperAt = at + 21622;
  const row = { id: 'one', side: 'DOWN', live: {decisionUs:at} };
  assert.match(LC.detailMarkup(row), /data-lc-window="one"[^>]*>查看同秒诊断 ±3 秒/);
  const paper = {source:'inventory_snapshot', atUs:paperAt, spot:49517.19, anchor:49553.15, atr:35.25112565,
    bookSide:'DOWN', book:{cap:'0.50',bestAsk:'.48',availableShares:'2.25',sourceUs:paperAt-20000,receivedUs:paperAt-3},
    inferred:{score:-1.019739,side:'DOWN',quote1U:true},stage:{state:'observed',side:'DOWN',probe:'first',probeAtUs:paperAt,probeAllowed:true}};
  const live = [{atUs:at,relation:'same_instant',side:'DOWN',probeAllowed:true,probeQuotePassed:true,paperMinusLiveUs:21622,
    book:{freshnessSource:'clob_rest_snapshot',bestAsk:'0.48',availableShares:'1346.49',verifiedUs:at-1, cap:'0.50'}}];
  const html = LC.windowMarkup({basis:'live',side:'DOWN',anchorUs:at,seconds:[
    {offset:-1,secondUs:at-1000000,paper:{source:'missing',stage:{state:'gap'}},live:[]},
    {offset:0,secondUs:at-1378,paper,live,paperMinusLiveUs:21622},
    {offset:1,secondUs:at+1000000,paper:{source:'research_grid',atUs:paperAt+1000000,probeAllowed:false,probeAtUs:paperAt+1000000},live:[]},
  ]});
  for (const word of ['决策秒','01:12:05.001378','01:12:05.023000','晚 21.622 ms','同向同刻','回放推算','-1.019739',
    '直接记录','REST 完整快照','1,346.49份','首探允许','首探未允许','该秒缺采','缺测，不代表未触发']) assert.ok(html.includes(word), word);
  assert.equal((html.match(/class="is-anchor"/g) || []).length, 1);
  assert.doesNotMatch(html,/EMA|NaN|undefined/);
});

test('missing or conflicting samples are not substituted by a prior reason or another side', () => {
  const html = LC.windowMarkup({basis:'live',side:'DOWN',anchorUs:1798218725001378,seconds:[{
    offset:0,secondUs:1798218725000000,paper:{source:'missing',issue:'<bad>',stage:{state:'not_saved'}},
    live:[{atUs:1798218725008000,side:'UP',relation:'opposite',stage:'signal',book:{cap:'<unsafe>'}}],
  }]});
  assert.match(html,/不能用首次或整场原因代替当秒结论/);
  assert.match(html,/反方向，仅供对照/); assert.match(html,/&lt;bad&gt;/);
  assert.doesNotMatch(html,/<bad>|<unsafe>|采样晚|采样早|首探允许/);
  assert.match(LC.windowMarkup(null), /不能推断漏单/);
});
