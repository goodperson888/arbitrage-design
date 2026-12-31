import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const quality = require('../../src/arb_research/live/static/data-quality.js');
const UI = require('../../src/arb_research/live/static/paper-ui.js');

test('paired token alerts retain all evidence while grouping notices by market and type', () => {
  const alerts = [
    { eventType: 'BOOK_SOURCE_DELAYED', marketId: 'market', tokenId: 'up-token', side: 'UP', receivedTimeUs: 1_000_000, sourceReceiveOffsetUs: 2_010_000 },
    { eventType: 'BOOK_SOURCE_DELAYED', marketId: 'market', tokenId: 'down-token', side: 'DOWN', receivedTimeUs: 1_000_000, sourceReceiveOffsetUs: 2_010_000 },
    { eventType: 'BOOK_SOURCE_DELAYED', marketId: 'market', tokenId: 'up-token', side: 'UP', receivedTimeUs: 2_000_000, sourceReceiveOffsetUs: 5_408_000 },
    { eventType: 'QUALITY_LOG_GAP', marketId: 'market', tokenId: '<unsafe>', receivedTimeUs: 3_000_000, dropped: 4 },
  ];
  const groups = quality.groupAlerts(alerts);
  assert.equal(groups.length, 2);
  assert.equal(groups[0].records.length, 3);
  assert.equal(groups[0].tokens.size, 2);
  assert.equal(groups[0].tokens.get('up-token').count, 2);
  const markup = quality.alertsMarkup(alerts);
  assert.match(markup, /4条原始记录/);
  assert.match(markup, /3条 · 2个Token/);
  assert.match(markup, /上涨（UP）/);
  assert.match(markup, /下跌（DOWN）/);
  assert.match(markup, /2,010 ms 至 5,408 ms/);
  assert.match(markup, /quality-warning/);
  assert.match(markup, /证据异常/);
  assert.match(markup, /&lt;unsafe&gt;/);
  assert.doesNotMatch(markup, /<unsafe>/);
});

test('cancelled partial reports never present their scanned prefix as a passed full audit', () => {
  const markup = quality.reportsMarkup([{ id: 'partial', status: 'cancelled', partialReport: true,
    summary: { verificationValid: true, affectedDecisions: 8 } }]);
  assert.match(markup, /已停止，校对未完成/);
  assert.match(markup, /不能作为校对通过或数据准确的依据/);
  assert.match(markup, /时间窗交叠记录/);
});

test('audit controls distinguish running, cancelling and stopped and allow starting again', () => {
  const running = quality.auditControlState({ status: 'running' });
  assert.equal(running.startDisabled, true);
  assert.equal(running.cancelDisabled, false);
  assert.match(running.statusText, /实时监控和采集继续运行/);
  assert.equal(quality.auditControlState({ status: 'cancelling' }).cancelDisabled, true);
  const stopped = quality.auditControlState({ status: 'cancelled' });
  assert.equal(stopped.startDisabled, false);
  assert.equal(stopped.cancelDisabled, true);
  assert.match(stopped.statusText, /部分结果不可作为校对通过/);
});

test('stop clicked while start is pending cancels the returned job, once, and ignores stale idle polls', async () => {
  let release;
  const calls = [], changes = [];
  const controller = quality.createAuditController({ onChange: (state) => changes.push(state),
    fetch: async (url, options) => {
      calls.push([url, JSON.parse(options.body)]);
      if (url === '/api/book-audit') { await new Promise((resolve) => { release = resolve; }); return { ok: true, json: async () => ({ audit: { status: 'running', jobId: 'returned-job' } }) }; }
      return { ok: true, json: async () => ({ audit: { status: 'cancelled', jobId: 'returned-job', partialReport: true } }) };
    } });
  const started = controller.start({ start: '2026-12-01', end: '2026-12-02' });
  controller.receive({ status: 'idle' });
  assert.equal(controller.snapshot().audit.status, 'starting');
  await controller.cancel();
  assert.equal(controller.snapshot().cancelAfterStart, true);
  await controller.start({ start: '2026-12-01', end: '2026-12-02' });
  release(); await started;
  assert.deepEqual(calls, [
    ['/api/book-audit', { start: '2026-12-01', end: '2026-12-02' }],
    ['/api/book-audit/cancel', { jobId: 'returned-job' }],
  ]);
  assert.equal(controller.snapshot().audit.status, 'cancelled');
  assert.ok(changes.some((state) => state.cancelAfterStart));
});

test('failed cancellation keeps the live job visible and allows a retry rather than claiming stopped', async () => {
  const errors = [], calls = [];
  const controller = quality.createAuditController({ onError: (message) => errors.push(message), fetch: async (url, options) => {
    calls.push([url, JSON.parse(options.body)]);
    if (calls.length === 1) throw new Error('offline');
    return { ok: true, json: async () => ({ audit: { status: 'cancelling', jobId: 'known-job' } }) };
  } });
  controller.receive({ status: 'running', jobId: 'known-job' });
  await controller.cancel();
  assert.equal(controller.snapshot().audit.status, 'running');
  assert.equal(quality.auditControlState(controller.snapshot().audit, controller.snapshot()).cancelDisabled, false);
  assert.match(errors[0], /尚不能视为已停止/);
  await controller.cancel();
  assert.equal(controller.snapshot().audit.status, 'cancelling');
  controller.receive({ status: 'running', jobId: 'known-job' });
  assert.equal(controller.snapshot().audit.status, 'cancelling');
  assert.equal(calls.length, 2);
});

test('unknown durations stay unknown; measured milliseconds preserve negative clock differences', () => {
  assert.equal(quality.ms(null), '—');
  assert.equal(quality.ms(undefined), '—');
  assert.equal(quality.ms('invalid'), '—');
  assert.equal(quality.ms(0), '0 ms');
  assert.equal(quality.ms(-2.5), '-2.5 ms');
});

test('open incident does not claim a recovered disruption interval', () => {
  const markup = quality.incidentsMarkup([{ id: 'one', marketId: 'market', token: 'up', startedUs: 1_000_000,
    rejectedUpdates: 3, maxRollbackMs: 120, observedSpanMs: 600, sourceReceiveDeltaMs: -5, status: 'open' }]);
  assert.match(markup, /尚未观测恢复/);
  assert.match(markup, /600 ms（未确认恢复）/);
  assert.match(markup, /-5 ms（含时钟偏差）/);
  assert.doesNotMatch(markup, /已观测恢复/);
});

test('quality state does not infer a corrected win, loss, or profit', () => {
  const markup = quality.accountMarkup({ coverage: { status: 'undetermined', message: '旧数据缺少完整消息' },
    counts: { undetermined: 1 }, orders: [{ orderId: 'order', marketId: 'market', entryUs: 2_000_000,
      status: 'undetermined', message: '缺少执行盘口证据', pnl: 9, won: true }] });
  assert.match(markup, /无法判定/);
  assert.match(markup, /缺少执行盘口证据/);
  assert.doesNotMatch(markup, /赢单|9U|已校正/);
  assert.match(markup, /没有联合扣减同一份深度/);
});

test('unknown summary fields are not fabricated as zero', () => {
  const markup = quality.summaryMarkup({ meta: { status: 'undetermined' } });
  assert.match(markup, /— \/ —/);
  assert.doesNotMatch(markup, />0 ms</);
  assert.match(markup, /没有异常记录不代表完整行情已被证明/);
});

test('anomaly and report text are escaped before rendering', () => {
  const markup = quality.accountMarkup({ coverage: { status: 'observed_anomaly', message: '<script>bad()</script>' },
    orders: [{ orderId: '<img src=x>', marketId: '<market>', status: 'observed_anomaly', message: '<b>unsafe</b>' }] });
  assert.doesNotMatch(markup, /<script>|<img|<b>/);
  assert.match(markup, /&lt;script&gt;/);
  const report = quality.reportsMarkup([{ id: '" onclick="bad()', status: 'completed', summary: { rejectedUpdates: 7 },
    limitations: ['<img src=x>'], generatedAtUs: Date.UTC(2026, 11, 6, 0, 0) * 1000 }]);
  assert.match(report, /08:00:00/);
  assert.match(report, /拒绝旧更新/);
  assert.match(report, /&lt;img src=x&gt;/);
  assert.doesNotMatch(report, /" onclick="bad/);
});

test('account evidence mounts have independent identities for new batches', () => {
  const old = quality.accountMount('inventory', 'r:fixed');
  const batch = quality.accountMount('batch-2', 'r:fixed');
  assert.notEqual(old, batch);
  assert.match(batch, /data-quality-source="batch-2"/);
  assert.match(batch, /data-quality-account-id="r:fixed"/);
  assert.doesNotMatch(batch, /data-account-id=/);
});

test('expanded evidence survives a parent refresh which moves its persistent DOM node', () => {
  const previousDocument = globalThis.document;
  let committed = false, rendered;
  const details = { dataset: { fold: 'quality-account:batch:rule' }, open: true,
    getAttribute: () => 'quality-account:batch:rule' };
  const marker = { replaceWith(node) {
    assert.ok(committed, 'moving evidence before the focused row is removed collapses the table');
    rendered = node;
  } };
  const placeholder = { getAttribute: () => details.getAttribute(), replaceWith(node) { assert.equal(node, marker); } };
  const content = { querySelectorAll(selector) {
    if (selector === '[data-persist-key]') return [placeholder];
    return [];
  } };
  const container = { dataset: {}, contains: () => true, querySelectorAll(selector) {
    if (selector === '[data-persist-key]' || selector === 'details[data-fold][open]') return [details];
    return [];
  }, replaceChildren() { committed = true; } };
  globalThis.document = { activeElement: {}, createElement: () => ({ content }), createComment: () => marker };
  try {
    UI.patch(container, '<details data-fold="quality-account:batch:rule"></details>');
    assert.equal(rendered, details);
    assert.equal(rendered.open, true);
  } finally { globalThis.document = previousDocument; }
});

test('real candidate execution schema shows latency, depth, fees and anomalous conditions', () => {
  const markup = quality.executionMarkup({ decisionUs: 1_000_000, executionUs: 1_400_000, status: 'observed_anomaly',
    sourceAgeMs: 2100, receivedAgeMs: 50, actualDelayMs: 400, schedulerLatenessMs: 100,
    priceCap: '0.5', depthAtCapShares: '18', budget: '4', flags: ['book_stale_or_future', 'open_book_incident'],
    fill: { vwap: '0.45', effectivePrice: '0.46', worstPrice: '0.48', quantity: '8', cost: '3.6', fee: '0.036' },
    bookQuality: { loggingDropped: 2, loggingWriteErrors: 1 } });
  assert.match(markup, /盘口过期或来源时间超前/);
  assert.match(markup, /仍有未观测恢复的盘口异常/);
  assert.match(markup, /400 ms \/ 100 ms/);
  assert.match(markup, /0\.5 \/ 18份/);
  assert.match(markup, /3\.6U \/ 0\.036U/);
  assert.match(markup, />2 \/ 1</);
});

test('mature execution observations convert microseconds but never invent fill evidence', () => {
  const markup = quality.executionMarkup({ schemaVersion: 1, instrumentationVersion: 1, decisionTimeUs: 1_000_000,
    executionTimeUs: 1_002_000, bookSourceAgeUs: 2_500_000, bookReceiveAgeUs: 50_000,
    requestedQuantity: '10', priceCap: '0.85', flags: ['source_age_exceeded', 'log_evidence_incomplete'],
    quality: { loggingDropped: 3, loggingWriteErrors: 0 } }, true);
  assert.match(markup, /2,500 ms \/ 50 ms/);
  assert.match(markup, /来源盘口超过时效/);
  assert.match(markup, /异常证据记录不完整/);
  assert.match(markup, /— \/ — \/ —/);
});

test('historical invalid evidence and no-fill diagnostics stay visible apart from settled outcomes', () => {
  const markup = quality.accountMarkup({ accountId: 'test', ordersPage: { page: 2, totalPages: 3, total: 70 },
    counts: { undetermined: 70, NO_FILL: 9, DATA_GAP: 2, FAILURE_STOP: 1 },
    orders: [{ orderId: 'one', auditStatus: '无法判定', auditCompared: true, auditVerificationValid: false,
      auditReasons: [{ code: 'prefix_changed', explanation: '原始输入前缀发生变化' }] }],
    diagnostics: [{ kind: 'NO_FILL', reason: 'insufficient_depth', marketId: 'btc' }, { kind: 'FAILURE_STOP', reason: '11loss' }],
    executionModel: { limitations: ['交易所真实排队未验证'] } });
  assert.match(markup, /输入校验未通过/);
  assert.match(markup, /原始输入前缀发生变化/);
  assert.match(markup, /insufficient_depth/);
  assert.match(markup, /失败停止/);
  assert.match(markup, /全账本成交证据统计/);
  assert.match(markup, /订单校验第2 \/ 3页 · 共70笔/);
  assert.match(markup, /交易所真实排队未验证/);
});

test('audit timing uses report microseconds and preserves invalid/read-error warnings', () => {
  const markup = quality.reportsMarkup([{ id: 'report', status: 'invalid', summary: { verificationValid: false,
    inputReadProblems: [{ path: 'input', error: '读取被中断' }],
    timingStatistics: { sourceRegressionUs: { count: 7, p50Us: 2500, p95Us: 9000, maxUs: 12000 } } } }]);
  assert.match(markup, /输入前缀校验未通过/);
  assert.match(markup, /读取被中断/);
  assert.match(markup, /旧更新来源时间回退/);
  assert.match(markup, /2\.5 ms/);
  assert.match(markup, /12 ms/);
});

test('historical logging gaps remain explicit regardless of current-session counters', () => {
  const gap = { sessionId: 'old-session', dropped: 2, writeErrors: 1, evidenceComplete: false, lastError: 'old write failure' };
  const text = quality.loggingGapText(gap);
  assert.match(text, /old-session/);
  assert.match(text, /丢弃 2 · 写入失败 1/);
  const markup = quality.accountMarkup({ counts: { clean: 1 }, orders: [{ status: 'undetermined', historicalLoggingGap: gap,
    executionEvidence: { status: 'clean', bookQuality: { loggingDropped: 0, loggingWriteErrors: 0 } } }] });
  assert.match(markup, /该单所属历史会话日志存在缺口/);
  assert.match(markup, /全账本成交证据统计（成交当时分类）/);
  assert.match(markup, /后续历史校对或会话缺口可独立改变订单当前标记/);
  assert.match(markup, /当时模拟执行记录/);
  assert.match(markup, /old write failure/);
});

test('historical rejected episodes and hypothetical divergence stay separate with before/after clock differences', () => {
  const markup = quality.reportIncidentsMarkup([
    { incidentType: 'rejected_update_episode', startUs: 1_000_000, lastRejectUs: 1_001_000,
      endUs: 1_149_331, recoveryObserved: true, observedDurationUs: 149331, maxRegressionUs: 15000,
      beforeAcceptedSourceToReceiveUs: 175314, firstSourceToReceiveUs: 178307, recoverySourceToReceiveUs: 183000 },
    { incidentType: 'hypothetical_book_divergence', startUs: 1_000_000, lastRejectUs: 1_001_000,
      observedDurationUs: 1739339, recoveryObserved: false },
  ]);
  assert.match(markup, /条数不可相加成异常次数/);
  assert.match(markup, /旧更新拒绝片段/);
  assert.match(markup, /假设旧盘口分歧/);
  assert.match(markup, /149\.331 ms/);
  assert.match(markup, /1,739\.339 ms（未确认恢复）/);
  assert.match(markup, /175\.314 ms \/ 183 ms（含时钟偏差）/);
});

test('partial report detail scans do not present page associations as complete evidence', () => {
  const markup = quality.reportsMarkup([{ id: 'large-report', detailScanComplete: false, detailLimitPerArtifact: 2000,
    status: 'completed', summary: { verificationValid: true } }]);
  assert.match(markup, /报告明细达到读取上限/);
  assert.match(markup, /页面关联证据不完整/);
  assert.match(markup, /完整报告仍独立保留/);
});

test('clock history starts empty without fabricating past calibration samples', () => {
  const markup = quality.clockSyncMarkup();
  assert.match(markup, /升级后运行自动积累，旧数据无法补录/);
  assert.match(markup, /成功 — · 失败 —/);
  assert.match(markup, /data-fold="quality-clock-history"/);
  assert.doesNotMatch(markup, />0 ms</);
  assert.match(quality.summaryMarkup({ clockSync: { summary: { successes: 2, failures: 1 } } }), /成功 2 · 失败 1/);
});

test('clock samples show signed offsets, Beijing time and distinct change observations', () => {
  const markup = quality.clockSyncMarkup({ summary: { successes: 2, failures: 1, offsetJumps: 1, wallClockJumps: 1 }, retainedLimit: 500,
    samples: [{ sessionId: 'clock', attemptSequence: 4, monotonicNs: '12345', outcome: 'success',
      receivedTimeUs: Date.UTC(2026, 11, 6, 0, 0) * 1000, localAheadMs: -125, previousLocalAheadMs: 15,
      offsetChangeMs: -140, roundTripMs: 30, uncertaintyMs: 16, roundDurationMs: 95,
      wallClockStepMs: -135, clockAdjustmentMs: 5, offsetJump: true, wallClockJump: true, jumpThresholdMs: 120,
      wallClockJumpThresholdMs: 100, attempts: [{ endpoint: 'https://clock.example/time', status: 'valid', selected: true }],
      timeSync: { status: 'synced', sampleAgeSeconds: 0.05 }, endpoint: 'https://clock.example/time' }] });
  assert.match(markup, /08:00:00/);
  assert.match(markup, /-125 ms（本机慢）/);
  assert.match(markup, /15 ms（本机快）/);
  assert.match(markup, /-140 ms/);
  assert.match(markup, /30 ms/);
  assert.match(markup, /估计不确定度（非精确保证）/);
  assert.match(markup, /校时偏差变化较大/);
  assert.match(markup, /系统时间跨度异常/);
  assert.match(markup, /120 ms \/ 100 ms/);
  assert.match(markup, /有效（本轮选中）/);
  assert.match(markup, /data-fold="quality-clock:clock:4:12345"/);
  assert.match(markup, /记录的单调时钟（纳秒，非北京时间）/);
  assert.match(markup, />clock \/ 4</);
  assert.match(markup, /不能作为纯网络延迟/);
  assert.equal(quality.clockOffset(0), '0 ms（估计持平）');
});

test('failed clock rounds never present retained RTT or uncertainty as a new successful measurement', () => {
  const markup = quality.clockSyncMarkup({ samples: [{ outcome: 'failure', localAheadMs: -10, roundTripMs: 999,
    uncertaintyMs: 500.5, error: '校时请求超时', timeSync: { status: 'stale', roundTripMs: 888,
      uncertaintyMs: 445, sampleAgeSeconds: 190 } }] });
  assert.match(markup, /本轮校时失败/);
  assert.match(markup, /沿用已有参考估计，未取得新样本/);
  assert.match(markup, /本轮未取得有效样本/);
  assert.match(markup, /校时已过期/);
  assert.match(markup, /校时请求超时/);
  assert.doesNotMatch(markup, /999 ms|888 ms|500\.5 ms|445 ms/);
  const firstFailure = quality.clockSyncMarkup({ samples: [{ outcome: 'failure', localAheadMs: null }] });
  assert.match(firstFailure, /尚无可用参考估计/);
  assert.doesNotMatch(firstFailure, /沿用已有参考估计/);
});

test('clock endpoints and errors are escaped and attempt rows remain bounded', () => {
  const sample = { outcome: 'failure', endpoint: '<img src=x>', sessionId: '" onclick="bad()',
    error: '<script>bad()</script>', attempts: Array.from({ length: 10 }, (_, index) => ({
      endpoint: `endpoint-${index}`, status: '<unsafe>', error: '<b>error</b>', roundTripMs: 100 + index })) };
  const markup = quality.clockSyncMarkup({ samples: [sample] });
  assert.match(markup, /&lt;img src=x&gt;/);
  assert.match(markup, /&lt;script&gt;/);
  assert.match(markup, /&lt;b&gt;error&lt;\/b&gt;/);
  assert.doesNotMatch(markup, /<img|<script>|<b>|" onclick="bad/);
  assert.match(markup, /endpoint-5/);
  assert.doesNotMatch(markup, /endpoint-6/);
});

test('clock history limits rendered samples while preserving archive-count wording', () => {
  const markup = quality.clockSyncMarkup({ retainedLimit: 500, summary: { successes: 60, failures: 0 },
    samples: Array.from({ length: 60 }, (_, index) => ({ sessionId: 's', attemptSequence: index,
      receivedTimeUs: 1_000_000 + index, outcome: 'success', endpoint: `unique-clock-${index}` })) });
  assert.match(markup, /unique-clock-49/);
  assert.doesNotMatch(markup, /unique-clock-50/);
  assert.match(markup, /最近读取50条（最多50条）/);
  assert.match(markup, /档案读取顺序不保证事件实际发生顺序/);
  assert.match(markup, /内存最多保留500条/);
  assert.match(markup, /计数仅涵盖已读取日志/);
  assert.match(quality.loggingGapText({ recordingErrors: 2 }), /记录错误 2/);
});
