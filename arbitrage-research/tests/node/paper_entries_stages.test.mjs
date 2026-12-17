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
