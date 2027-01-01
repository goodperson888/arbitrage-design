"use strict";
(() => {
  const ui = window.PaperUI, {esc, money, pct, num, stamp} = ui;
  const el = key => document.getElementById(`t121-${key}`);
  const visible = () => !document.hidden && !document.getElementById('panel-strategies').hidden && !document.getElementById('panel-t121').hidden;
  const label = v => `${v.signal} · ${v.action}向 · ${v.horizon ? v.horizon+'局' : '至赢'}`;
  const compatibility = v => v.liveCompatible ? '实盘兼容 · T121' : '仅纸上';
  const rate = a => a.settledTrades ? pct(100*a.wins/a.settledTrades) : '—';
  const buttons = (items,selected,field) => items.map(([value,text]) =>
    `<button type="button" data-${field}="${esc(value)}" aria-pressed="${value===selected}">${esc(text)}</button>`).join('');
  let page=1, size=30, latest, expanded='', id='', tab='summary', detailPage=1, req, pending, timer, version=0;
  let detailRevision;
  const recent = new Map();
  const gaps=window.GapPaths.bind('t121',()=>reset());
  const groupRevision=()=>latest?.rows.find(g=>g.id===expanded)?.revision ?? latest?.revision;
  el('pagination').innerHTML=ui.pagerMarkup('t121');
  const pager=ui.bindPager('t121',(next,n)=>{page=next;size=n;reset(false);});
  ui.bindFilters('t121',event=>{
    if(event==='reset'){gaps.reset(); for(const k of ['q','pool','action','h']) el(k).value='';}
    reset();
  });
  el('batch').parentElement.hidden=true;
  el('filters').querySelector('details').open=false;
  for(const name of ['pool','action','h','sort']) el(name).onchange=()=>reset();
  el('q').oninput=()=>{clearTimeout(timer);timer=setTimeout(reset,180);};
  function reset(first=true){
    if(first) page=1;
    expanded=id=''; pending?.abort(); refresh();
  }
  async function get(args,controller){
    const timeout=setTimeout(()=>controller.abort('timeout'),10000);
    try{
      const response=await fetch('/api/t121?'+new URLSearchParams(args),{signal:controller.signal,cache:'no-store'});
      const data=await response.json();
      if(!response.ok) throw Error(data.error||'加载失败');
      return data;
    }finally{clearTimeout(timeout);}
  }
  function draw(){
    ui.patch(el('rows'),latest.rows.map(group=>{
      const a=group.best, open=expanded===group.id;
      return `<tr data-group="${group.id}"><td><button type="button" aria-expanded="${open}">${open?'▾':'▸'} ${esc(group.name)}</button></td>
        <td>${group.matched.length} / ${group.total}</td><td>${label(a)} · ${a.pool}<br><small>${compatibility(a)}</small></td><td>${a.fills} / ${rate(a)}</td>
        <td>${money(a.pnl)}</td><td>${pct(a.roiPct)}</td><td>${num(a.maxDrawdown)}U</td><td>${a.maxLossStreak}</td><td>${esc(a.status)}<span class="inventory-sub">${window.GapPaths.names[a.gapPair.state]}</span></td></tr>
        ${open?`<tr><td class="t121-expanded" colspan="9"><div id="t121-detail" data-persist-key="t121-${group.id}"></div></td></tr>`:''}`;
    }).join('') || '<tr><td colspan="9">没有符合条件的版本</td></tr>');
  }
  async function refresh(){
    req?.abort();
    if(!visible()) return;
    const current=req=new AbortController();
    try{
      const data=await get({page,size,...gaps.read(),filters:JSON.stringify(ui.readFilters('t121')),
        ...Object.fromEntries(['q','pool','action','h','sort'].map(k=>[k,el(k).value]))},current);
      if(current!==req || !visible())return;
      if(latest && (latest.start!==data.start || latest.session!==data.session)) {detailRevision=undefined;recent.clear();}
      latest=data; page=data.page; pager(data);
      el('count').textContent=`${data.total} 组 · ${data.versions} 个匹配版本`;
      el('health').textContent=`${data.ready?'本局信号已计算':`等待完整收盘数据或校时 · ${data.bars}/105 根分钟线`}　最近更新 ${stamp(data.tick)}　启用 ${stamp(data.start)}`;
      if(!data.rows.some(g=>g.id===expanded)){ expanded=id='';pending?.abort(); }
      draw();
      if(expanded && detailRevision!==groupRevision() && !pending) loadDetail(true);
    }catch(error){
      if(current===req && current.signal.reason==='timeout')el('health').textContent='读取超时，稍后自动重试';
      else if(!current.signal.aborted)el('health').textContent=`读取失败，稍后自动重试 · ${error.message}`;
    }
    finally{if(current===req)req=null;}
  }
  const tabs=[['summary','收益曲线'],['trades','成交记录'],['losses','连亏明细'],['levels','档位分布'],['issues','异常记录']];
  function history(data){
    const {events,account:a}=data;
    if(tab==='summary')return `<p>最近200笔已结算交易 · 最大完整轮盈利 ${money(a.bestRound)} · 扣除此轮后 ${money(Number(a.pnl)-Number(a.bestRound))}</p><div id="t121-chart" style="height:${events.length?300:42}px"></div>${motionTable(events)}`;
    if(tab==='levels')return `<div class="t121-levels">${a.levels.map((n,i)=>`<span>第${i+1}档 · ${2**i}U <strong>${n}笔</strong></span>`).join('')}</div>`;
    const text=events.map(x=>{
      const info=tab==='issues'?esc(x.reason):`${x.side} · 第${x.level}档 · ${tab==='losses'?`本轮第${x.streak}次亏损`:`${x.budget}U · 成交均价 ${num(x.vwap,4)} · ${num(x.delay)}ms · ${x.won?'胜':'负'}`} · ${money(x.pnl)}`;
      return `<div>${stamp(x.at)}　${info}　${esc(x.marketId||x.market)}${tab==='trades'?` · 手续费 ${num(x.fee,5)}U${x.before!=null && x.won?` · 整轮 ${money(Number(x.before)+Number(x.pnl))}`:''} · 1/3/5秒 ${[1,3,5].map(s=>esc(x.moves?.['move'+s]||'缺测')).join('/')}`:''}</div>`;
    }).join('');
    return `<div class="t121-events">${text||'暂无记录'}</div><button data-move="-1" ${detailPage===1?'disabled':''}>上一页</button> 第 ${detailPage} 页 <button data-move="1" ${data.more?'':'disabled'}>下一页</button>`;
  }
  function motionTable(events){
    const groups=new Map();
    for(const x of events) for(const s of [1,3,5]){
      const key=`${s}秒 · ${x.moves?.['move'+s]||'缺测'}`;
      const r=groups.get(key)||{n:0,w:0,p:0};r.n++;r.w+=Number(x.won);r.p+=Number(x.pnl);groups.set(key,r);
    }
    return `<details data-fold="motion"><summary>入场前走势 · 仅最近 ${events.length} 笔已结算</summary><p>按购买方向卖一与决策前报价比较。每笔分别进入三个回看窗口，不可相加。只观察，不过滤。</p><div class="table-scroll"><table class="candidate-table"><thead><tr><th>回看 · 0.30–0.50</th><th>胜 / 笔数</th><th>胜率</th><th>净收益</th></tr></thead><tbody>${[...groups].sort(([a],[b])=>a.localeCompare(b)).map(([key,r])=>`<tr><td>${esc(key)}</td><td>${r.w} / ${r.n}</td><td>${pct(100*r.w/r.n)}</td><td>${money(r.p)}</td></tr>`).join('')}</tbody></table></div></details>`;
  }
  async function loadDetail(quiet=false){
    pending?.abort();
    const node=el('detail'), current=pending=new AbortController(), serial=++version;
    const revision=groupRevision();
    const cacheKey=[latest.session,latest.start,expanded,id,tab,detailPage,revision].join(':');
    detailRevision=undefined;
    if(!quiet && !recent.has(cacheKey)) ui.patch(node,'正在读取该版本…');
    try{
      const data=recent.get(cacheKey)||await get({id,tab,page:detailPage},current);
      if(serial!==version || current.signal.aborted || !node.isConnected)return;
      recent.delete(cacheKey);recent.set(cacheKey,data);
      if(recent.size>12)recent.delete(recent.keys().next().value);
      const v=data.versions.find(x=>x.id===id), a=data.account;
      const matched=latest.rows.find(g=>g.id===expanded).matched;
      const dirs=[...new Set(data.versions.map(x=>x.action))];
      const windows=data.versions.filter(x=>x.action===v.action);
      const exporter=window.InventoryStrategyExport;
      const download=!v.liveCompatible ? '<p class="candidate-note">未确认兼容的冻结版本，仅可导出纸上规则。</p>' :
        exporter?.exportMount && exporter?.handleExport ? exporter.exportMount('t121-v1',id,'martin11') :
        '<p role="alert">策略导出组件未就绪，请用 Ctrl + F5 刷新。</p>';
      const desc={P1:'实体小于振幅1/3',P2:'实体小于振幅1/4',P3:'实体小于主影线1/3',P4:'实体小于主影线1/4',大:'实体占振幅至少70%',中:'实体占振幅30%至不足70%',小:'实体占振幅不足30%'}[data.params[2]];
      ui.patch(node,`<div class="t121-tabs">${buttons(dirs.map(d=>[d,d==='顺'?'顺向跟随':'反向投注']),v.action,'dir')}
        ${buttons(windows.map(x=>[x.id,(x.horizon?x.horizon+'局':'至首次获胜')+(matched.includes(x.id)?' ✓':'')]),id,'version')}
        <a href="/api/t121?id=${encodeURIComponent(id)}&amp;export=1" download>纸上规则备份 (.paper.json)</a> <a href="#partners" data-find-partner="t121-v1/${esc(id)}">寻找搭档</a></div>
        <p><strong>${esc(id)} · ${esc(data.name)} · ${label(v)} · ${v.pool}组</strong>　${compatibility(v)}　${matched.includes(id)?'✓ 符合筛选':'当前版本未命中筛选'}　${v.historicalGapStreak>9?`历史跨缺口拼接 ${v.historicalGapStreak} 连亏，缺口胜负未知`:''}</p>
        ${window.GapPaths.render({...v,...a})}
        ${download}
        ${window.LadderLab?.mount('t121-v1',id,id)||''}
        <p class="candidate-note">对照批次：爆量与锥形（${esc(data.comparisonBatch || 't121-v1')}）→ ${esc(id)} → 11档倍投。按同场、方向和实际档位核对本页成交记录，不用原81的 FOK / REST 账本。未成交或无逐秒证据时不能推断两端一致。</p>
        <details data-fold="rules"><summary>开仓规则和导出说明</summary>币安 BTCUSDT 上一根已收盘5分钟线。${desc||''}。${data.params[2].startsWith('P')?'实体整体高于中点为涨锥，低于中点为跌锥。涨锥比较前低，跌锥比较前高。':'按阳线涨、阴线跌。'}量倍数参照此前20根。顺向跟随信号，反向取相反方向，窗口内方向不变，赢一次停止。窗口到期保留档位。所有成交价须低于0.50，末60秒不入场，盘口不超过2秒，300毫秒后全额模拟成交或取消。等当前档完整报价，不做首个1U探测；同场首次提交后不补单。采样间隔超过10秒或切场不连续才按断档处理；持仓等结算后处理。11档失败停止。实盘端需支持相同 T121 核心及源码哈希，只导入 .strategy.json；.paper.json 仅供纸上备份。两端独立采集，不保证成交和收益一致。</details>
        <div class="t121-comparison">${data.versions.map(x=>`<button data-version="${x.id}" data-action="${x.action}" aria-pressed="${x.id===id}">${label(x)} · ${compatibility(x)} · ${x.fills}笔 · ${rate(x)} · ${money(x.pnl)} · 回撤${num(x.maxDrawdown)}U</button>`).join('')}</div>
        <p>胜 / 负 ${a.wins} / ${a.losses}　归1U ${a.completedRounds}轮 ${money(a.completedPnl)}　断档 ${money(a.gapPnl)}　未完成 ${money(a.cyclePnl)}　失败 ${money(a.failurePnl)}　余额停止 ${money(a.stopPnl)}　${a.stopped?'已停止':`当前档预算 ${2**a.step}U`}　未成交 ${a.noFills} 次　余额 ${num(a.cash)}U</p>
        <p>赢单归 1U 后整轮仍亏 ${a.negativeWinCycles} 轮 · 累计手续费 ${num(a.fees,5)}U（已计入成本） · 统计截至 ${stamp(latest.tick)}</p>
        <div class="t121-tabs">${buttons(tabs,tab,'view')}</div>${history(data)}`);
      if(tab==='summary')ui.renderChart(el('chart'),'t121',data.events.slice().reverse().map(x=>({atUs:x.at,pnl:x.total,drawdown:x.drawdown})),{capital:2047});
      detailRevision=revision;
    }catch(error){
      if(current===pending && current.signal.reason==='timeout')node.textContent='详情读取超时，稍后自动重试';
      else if(!current.signal.aborted)node.textContent=error.message;
    }
    finally{if(current===pending)pending=null;}
  }
  el('rows').onclick=event=>{
    const button=event.target.closest('button[data-export-strategy]');
    if(button){window.InventoryStrategyExport.handleExport(button);return;}
    const row=event.target.closest('[data-group]');
    if(row){
      pending?.abort();expanded=expanded===row.dataset.group?'':row.dataset.group;draw();
      if(!expanded)return;
      id=latest.rows.find(g=>g.id===expanded).best.id;
    }else{
      const b=event.target.closest('button')?.dataset;
      if(!b)return;
      if(b.move){detailPage+=Number(b.move);loadDetail();return;}
      if(b.view){tab=b.view;detailPage=1;loadDetail();return;}
      if(b.dir)id=el('detail').querySelector(`[data-action="${b.dir}"]`).dataset.version;
      else if(b.version)id=b.version;else return;
    }
    tab='summary';detailPage=1;loadDetail();
  };
  function activate(){if(visible())refresh();else{req?.abort();pending?.abort();}}
  window.addEventListener('monitor-tab-change',activate);
  document.addEventListener('visibilitychange',activate);
  setInterval(()=>{if(visible()&&!req)refresh();},5000);
  activate();
})();
