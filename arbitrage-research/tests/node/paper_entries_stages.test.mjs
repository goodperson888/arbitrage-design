import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const {markup} = require('../../src/arb_research/live/static/paper-entries.js');
const row = {marketId:'test',startUs:1797506100000000,attempts:[],reason:'方向达标后 · 盘口来源超过2秒（28次）',status:'anomaly'};
test('direction, missing samples, stale books and actual opportunities stay distinct',()=>{
  const stages = {directions:{UP:42,DOWN:0},firstDirection:{UP:row.startUs+167000000},firstProbe:{},
    samples:225,expected:240,missing:15,gaps:[[row.startUs+31000000,row.startUs+32000000]],
    staleAgeMs:[2840,16487,93],directionBlocks:{'等待ATR距离阈值':181},
    probeBlocks:{'盘口来源超过2秒':28,'盘口缺失':12,'卖一超出上限':2}};
  const html = markup({items:[{...row,stages,bookChecks:{UP:{status:'<img>',side:'UP',atUs:row.startUs}}}]});
  for (const token of ['达标 42 次','首个 1U 有效机会','未记录','盘口缺失 12次','缺记录 15秒',
    '19:15:31–19:15:32','接收年龄最高 93ms','有机会未成交 0 场','仅诊断','&lt;img&gt;']) assert.ok(html.includes(token),token);
  assert.ok(!html.includes('<img>'));
});
test('old records do not imply a complete sample window',()=>{
  const html=markup({items:[row]});
  assert.match(html,/没有逐秒阶段统计/);
  assert.doesNotMatch(html,/缺记录 0秒/);
});

test('continuity analysis distinguishes adjacent fills from skipped markets and missing evidence',()=>{
  const html = markup({
    continuity: {
      filledMarkets: 2, adjacentFillPairs: 0, gappedFillPairs: 1,
      longestConsecutiveRun: 1, signalMarkets: 3, carriedLevelAfterGap: 1,
      skippedMarkets: 4, knownSkippedMarkets: 3, missingEvidenceMarkets: 1,
      causes: {book: 2, strategy: 1, account: 0, feed: 0, execution: 0, unknown: 1},
      evidence: {direct: 3, historical: 0, incomplete: 0, missing: 1},
      note: '缺记录不归因于盘口。', reasonCounts: {'盘口来源超过2秒（4秒）': 1}
    },
    counts: {filled: 2}, items: []
  });
  for (const token of ['连续性分析','相邻成交 0对','最长连续 1场','共跳过 4场','缺少证据 1场','盘口明确拦截 2场','缺记录不归因于盘口']) {
    assert.ok(html.includes(token), token);
  }
});
