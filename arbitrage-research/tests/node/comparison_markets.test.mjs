import assert from 'node:assert/strict';
import test from 'node:test';
import {createRequire} from 'node:module';
const require=createRequire(import.meta.url);
const markets=require('../../src/arb_research/live/static/comparison-markets.js');
const live=require('../../src/arb_research/live/static/live-comparison.js');
const start=1798218600000000;
const side={level:2,status:'settled',filled:true,pnl:'-1.10'};
const record={startUs:start,group:'same',flags:['wallet_wait'],live:side,paper:side,
  motion:{group:'弱顺势',windows:{'1':{askDelta:0,depthDelta:null},'10':{askDelta:.05,btcDelta:-1,depthDelta:2}}},
  follow:{roundIndex:1,horizon:0,previousOutcome:'fok_zero',waits:{positionUs:0,walletUs:1200000,segments:2}}};

test('market filters distinguish flat, missing, previous outcome and round vs level',()=>{
  assert.ok(markets.matches(record,{seconds:'1',depthDelta:'missing',askDelta:'flat',previous:'fok_zero',round:'1',flag:'wallet_wait'}));
  assert.ok(!markets.matches(record,{seconds:'1',depthDelta:'flat'}));
  assert.ok(!markets.matches(record,{round:'2'}));
  assert.ok(markets.matches(record,{seconds:'10',depthDelta:'up',askDelta:'up',btcDelta:'down',motion:'弱顺势'}));
  assert.ok(!markets.matches(record,{seconds:'3',askDelta:'up'}));
  const html=markets.markup({total:1,limit:288,markets:[record]});
  for(const name of ['按实际成交','双成同档','仅实盘成交','均未成','最长连亏','跟随第 1 场 / 不限','FOK 零成交','余额 1.2s','2 档','不重演']) assert.ok(html.includes(name),name);
  assert.doesNotMatch(html,/undefined|NaN/);
  assert.match(markets.results([record],{group:'paper'}),/没有可统计/);
  assert.match(markets.markup({total:300,limit:288,markets:[]}),/缩小日期/);
  assert.equal(markets.markup(), '');
});
test('loss streaks do not connect across filters, data gaps or an unsettled fill',()=>{
  const rows=[record,{...record,startUs:start+300000000},{...record,startUs:start+900000000}];
  assert.deepEqual(markets.totals(rows,'paper'),[3,3,'-3.3','0.0%',2,1]);
  rows[1].breakBefore=true;
  assert.equal(markets.totals(rows,'paper')[4],1);
  rows[1].paper={filled:true,status:'filled'};
  assert.deepEqual(markets.totals(rows,'paper'),[3,2,'-2.2','0.0%',1,1]);
});
test('T121 shared grid and live follow are distinct in the same-second viewer',()=>{
  const html=live.windowMarkup({basis:'live',side:'UP',anchorUs:start,seconds:[{secondUs:start,offset:0,
    paper:{gridUs:start+2000,gridBook:{bestAsk:'.41',strictCap:true,availableShares:'19'},source:'candle_ledger',side:'UP'},
    live:[{atUs:start,side:'UP',stage:'intent',follow:record.follow}]}]});
  assert.match(html,/T121 研究帧/);assert.match(html,/卖一 0.41/);assert.match(html,/跟随第 1 场/);
  assert.doesNotMatch(html,/按成交时间减延迟还原/);
});
