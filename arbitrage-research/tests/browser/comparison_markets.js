// Run on a loopback static server only: playwright-cli run-code --filename tests/browser/comparison_markets.js
async page => {
  const origin=new URL(page.url()).origin;
  if (!origin.startsWith('http://127.0.0.1:')) throw Error('Loopback only');
  const api=origin+'/api/**', clientId='1'.repeat(32), instanceId='2'.repeat(32), start=1798218600000000;
  const inst={instanceId,strategyId:'T121_S153_H2',sizing:'martin11',source:'t121-v1'};
  const live={filled:true,status:'settled',level:2,pnl:'-2'},paper={...live,level:1,pnl:'-1'};
  const markets=[{startUs:start,group:'paper',side:'DOWN',flags:['fok_zero'],live:{status:'rejected',level:1},paper,
      forkUs:start,distance:0,follow:{roundIndex:1,horizon:2}},
    {startUs:start+300000000,group:'different',side:'DOWN',flags:['wallet_wait'],live,paper,
      forkUs:start,distance:1,follow:{roundIndex:2,horizon:2,previousOutcome:'fok_zero',waits:{walletUs:1100000}},
      motion:{group:'弱顺势',windows:{'1':{askDelta:0},'10':{askDelta:.03,depthDelta:-100}}}}];
  const response={marketAnalysis:{total:2,limit:288,markets},link:{linked:true},meta:{refreshedAtUs:start},offline:{revision:1,alias:'离线测试',version:'0.3.7',spans:[],candle:{available:true}},
    differences:{liveOrders:2,liveFilled:1,liveUnfilled:1,liveUnclear:0},summary:{liveSettledTotal:1,paperSettledTotal:2},filters:{instanceId},instances:[inst],total:2,rows:[]};
  let queries=0;
  const mock=async route=>{
    const path=new URL(route.request().url()).pathname;
    if(path.endsWith('/clients')) return route.fulfill({json:{clients:[{clientId,alias:'离线测试',instances:[inst]}]}});
    if(path.endsWith('/clients/query')) { queries++; return route.fulfill({json:response}); }
    return route.fulfill({json:{meta:{complete:true},link:{linked:false},instances:[],rows:[],summary:{}}});
  };
  await page.route(api,mock);
  try {
    await page.goto(origin+'/#live-comparison');
    await page.locator('#tab-live-comparison').click();
    await page.locator('#lc-customer').selectOption(clientId,{timeout:5000});
    const section=page.locator('[data-market-view]');
    await section.waitFor({timeout:5000});
    await section.locator('[data-fold="lc-market-path"] summary').click();
    await section.locator('[data-fold="lc-market-filter"] summary').click();
    const select=(k,v)=>section.locator(`[data-slice="${k}"]`).selectOption(v);
    await select('previous','fok_zero'); await select('seconds','10'); await select('depthDelta','down');
    const check=async text=>{if(!(await section.innerText()).includes(text)) throw Error('Missing '+text);};
    for (const t of ['选中 1 / 2 场','分叉后第 1 场','跟随第 2 场','深度 Δ -100']) await check(t);
    await select('seconds','1'); await check('没有可统计场次');
    await section.locator('[data-reset-slice]').click();await check('选中 2 / 2 场');
    if(queries!==1) throw Error('Local filtering triggered more reads');
    await page.locator('#lc-customer').selectOption('');
    if(await section.count()) throw Error('Leaked client filters to local mode');
    return {queries,filters:'passed',switch:'passed'};
  } finally { await page.unroute(api,mock); }
}
