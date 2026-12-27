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
