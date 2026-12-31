import assert from 'node:assert/strict';
import test from 'node:test';
import {createRequire} from 'node:module';
const require=createRequire(import.meta.url);
const clients=require('../../src/arb_research/live/static/comparison-clients.js');
const live=require('../../src/arb_research/live/static/live-comparison.js');

test('client evidence and local observations use different read and download routes', async()=>{
  const requests=[];
  const fetch=async(url,opts)=>{
    requests.push([url,opts]);
    return {ok:true,json:async()=>({}),blob:async()=>new Blob(['{}'])};
  };
  const scope={clientId:'a'.repeat(32),instanceId:'b'.repeat(32)};
  const controller=live.createController({fetch});
  await controller.refresh(scope);
  await live.exportRequest({...scope,revision:7},['one'],{fetch});
  await controller.refresh({});
  await live.exportRequest({},['one'],{fetch});
  assert.match(requests[0][0],/^\/api\/live-comparison\/clients\/query\?clientId=/);
  assert.equal(requests[1][0],'/api/live-comparison/clients/export');
  assert.deepEqual(JSON.parse(requests[1][1].body),{...scope,revision:7,ids:['one']});
  assert.equal(requests[2][0],'/api/live-comparison?');
  assert.equal(requests[3][0],'/api/live-comparison/export');
});

test('auto-detected client identity, coverage, one-sided amounts and gaps stay explicit',()=>{
  const html=clients.details({offline:{alias:'<client>',version:'0.2.42',baseAmount:'2',amountMode:'principal',
    spans:[{fromUs:1798218600000000,toUs:1798218900000000}]},instances:[{strategyId:'T073_A5_NONE',sizing:'martin11',source:'inventory',instanceId:'b'.repeat(32)}],
    summary:{liveAllSettledPnl:'1.1664',liveSettledTotal:1,paperSettledTotal:0,paperAllSettledPnl:null},
    differences:{same:1,opposite:0,blocked:0,missing:2,execution:1,funds:1,checked:3,liveDecisions:3}});
  for(const s of ['&lt;client&gt;','T073_A5_NONE','11级倍投','原81','1.1664 U','当秒证据不足','净收益 —','不含结束时刻','本金']) assert.ok(html.includes(s),s);
  assert.doesNotMatch(html,/<client>|undefined|NaN/);
  assert.equal(clients.details({}),'');
});

test('T121 highlights actual orders and omissions instead of inventory signal probes',()=>{
  const instance={strategyId:'T121_S351_H2',sizing:'martin11',source:'t121-v1',instanceId:'f'.repeat(32)};
  const data={offline:{version:'0.2.42',spans:[],candle:{available:true,startedUs:1798218600000000,lastTickUs:1798218900000000}},
    instances:[instance],summary:{settledComparable:1,pnlDelta:'-0.234',liveSettledTotal:1,paperSettledTotal:2},total:18,
    differences:{liveOrders:18,liveFilled:10,liveUnfilled:6,liveUnclear:2,paired:1,oppositeMarkets:1,principalOrders:4,
      liveAlone:17,paperAlone:1,bothFilled:1,differentPrice:1,funds:0,execution:0}};
  const html=clients.details(data);
  for(const s of ['差异概览','T121_S351_H2','客户订单','可比成交均价不同','同场订单方向相反 1 场','-0.234 U','4 笔按本金','成交或部分成交 10 笔','历史逐秒盘口不完整']) assert.ok(html.includes(s),s);
  assert.doesNotMatch(html,/同秒方向一致|首个 1U|undefined|NaN/);
  data.offline.candle.available=false;
  assert.match(clients.details(data),/仅为客户记录，可先导出/);
  const rounds=live.roundsMarkup([{...instance,paper:{ledger:{step:2,decisionDerived:true}},mode:'live'}]);
  assert.doesNotMatch(rounds,/首个 1U|本次 1U/);
  assert.match(rounds,/延迟还原/);
});

test('T121 recovered decision is never called a direct market snapshot or a proven block',()=>{
  const us=1798218725023000;
  const html=live.windowMarkup({basis:'live',side:'UP',anchorUs:us,seconds:[{secondUs:us-23000,offset:0,
    paper:{atUs:us,source:'candle_ledger',decisionDerived:true,side:'UP',issue:'未保存盘口'},live:[]}]});
  assert.match(html,/按成交时间减延迟还原/);
  assert.doesNotMatch(html,/直接记录|首次方向证据|报价通过/);
  const detail=live.detailMarkup({source:'t121-v1',paper:{decisionUs:us,decisionDerived:true,quantityDerived:true,quantity:'4.12'},
    paperIssues:[{kind:'NO_FILL',atUs:us,reason:'<bad>'}]});
  assert.match(detail,/按成本扣费后除以均价还原/);
  assert.match(detail,/未保存方向，不判为同笔拦截/);
  assert.doesNotMatch(detail,/<bad>/);
});

test('0.3.4 wait, recovery and local risk stay with the exact check, not an order or the next second',()=>{
  const at=1798218725001378, block={atUs:at+1000000, stage:'risk', reasons:['全局分配资金投影','总风险敞口投影']};
  const trace={atUs:at,relation:'unknown_side',stage:'hold',reasonCode:'clock',reasonLabel:'等待可靠校时',
    recoveryStage:'wallet',recoveryLabel:'等待余额、授权和外部挂单复核'};
  const html=live.windowMarkup({basis:'paper',side:'DOWN',anchorUs:at,seconds:[
    {offset:0,secondUs:at-1378,paper:{},live:[trace]},
    {offset:1,secondUs:at-1378+1000000,paper:{},live:[],liveBlocks:[block]},
  ]});
  const [first,second]=html.split('</tr>').slice(1);
  assert.match(first,/方向未记录.*等待可靠校时.*恢复阶段：等待余额、授权和外部挂单复核/);
  assert.doesNotMatch(first,/风控阶段|未发送/);
  assert.match(second,/本地风控阶段 · 全局分配资金投影；总风险敞口投影 · 未发送/);
  assert.match(second,/当秒决策轨迹缺测/);
  assert.doesNotMatch(second,/等待可靠校时|平台FOK/);
  assert.match(live.roundsMarkup([{mode:'live',trace}]),/该次检查原因.*等待可靠校时/);
  const stopped={status:'live_only', live:{rejectOrigin:'local',status:'rejected'}, blocking:block};
  assert.match(live.rowsMarkup([stopped]),/本地拦截 · 未发送/);
  assert.match(live.detailMarkup({priorLocalBlock:block}),/同场此前的独立记录.*总风险敞口投影/);
  const stats=clients.details({offline:{spans:[]},instances:[{source:'t121-v1'}],summary:{},
    differences:{liveOrders:1,localUnsent:1,liveFilled:1,liveUnfilled:0,liveUnclear:0}});
  assert.match(stats,/成交或部分成交 1 笔，未成交或拒绝 0 笔/);
  assert.match(stats,/本地拦截 1 条，未发送/);
});
