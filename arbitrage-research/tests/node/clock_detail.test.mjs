import {test} from 'node:test';
import assert from 'node:assert/strict';
import detail from '../../src/arb_research/live/static/clock-detail.js';

const fill=(i,g,budget,pnl)=>({generation:g,start:i,settled:i+1,fill:{},side:'UP',winner:pnl>0?'UP':'DOWN',budget,pnl});
test('default range is bounded by both settled trades and planned slots',()=>{
  const slots=Array.from({length:3000},(_,i)=>({settled:i%3===0}));
  assert.equal(detail.recent(slots).length,598);
  assert.equal(detail.recent(Array(2000).fill({})).length,960);
  assert.equal(slots.length,3000);
});
function report(rows,step,keep=false,complete=true,stopped='') {
  return detail.analyse([...rows].reverse(),{account:{step,stopped,net:rows.reduce((n,r)=>n+(r.pnl||0),0)},
    spec:{sizing:'martin11'},keepFrom:0},keep,complete);
}
test('a stitched streak is not a funded 11-level loss',()=>{
  const rows=Array.from({length:11},(_,i)=>fill(i,+(i>=6),2**(i%6),-(2**(i%6))));
  const d=report(rows,5);
  assert.equal(d.maxSegment,6);
  assert.equal(d.losses[0].items.length,11);
  assert.equal(d.losses[0].gap,true);
  assert.deepEqual(d.rounds.map(r=>r.kind),['未完成','断档中断']);
  const k=report(rows.map((r,i)=>({...r,budget:2**i,pnl:-(2**i)})),11,true,true,'11 连亏停单');
  assert.deepEqual(k.rounds.map(r=>r.kind),['11档失败']);
  assert.equal(k.curve.at(-1).pnl,-2047);
});
test('rejects and pending fills do not advance, negative winning rounds and incomplete windows stay separate',()=>{
  const rows=[fill(0,0,1,-1),{budget:2,triggered:true,reason:'深度不足',generation:0},fill(2,1,2,.8),{fill:{},generation:1}];
  const d=report(rows,0,true);
  assert.equal(d.trades.length,3);
  assert.equal(d.curve.length,2);
  assert.equal(d.rounds[0].pnl,-.2);
  assert.deepEqual(d.levels[1],{n:1,w:1,miss:1,budget:2,negative:1,pnl:.8});
  const partial=report(rows.slice(1),0,true,false);
  assert.equal(partial.rounds[0].kind,'起点不全');
  assert.equal(partial.levels[1].negative,0);
});
test('chart bounds its points while preserving trough, peak and maximum drawdown',()=>{
  const data=Array.from({length:12000},(_,i)=>({pnl:i===42?-200:i===43?200:0,drawdown:i===44?400:0}));
  const points=detail.sample(data);
  assert.ok(points.length<=600);
  for(const i of [0,42,43,44,11999]) assert.ok(points.includes(data[i]));
});
