"use strict";
(() => {
  const ui = window.PaperUI, {esc, money, pct, num, stamp} = ui;
  const el = key => document.getElementById(`t121-${key}`);
  const visible = () => !document.hidden && !document.getElementById('panel-strategies').hidden && !document.getElementById('panel-t121').hidden;
  const label = v => `${v.signal} · ${v.action}向 · ${v.horizon ? v.horizon+'局' : '至赢'}`;
  const rate = a => a.settledTrades ? pct(100*a.wins/a.settledTrades) : '—';
  const buttons = (items,selected,field) => items.map(([value,text]) =>
    `<button type="button" data-${field}="${esc(value)}" aria-pressed="${value===selected}">${esc(text)}</button>`).join('');
  let page=1, size=30, latest, expanded='', id='', tab='summary', detailPage=1, req, pending, timer, version=0;
  let detailRevision;
  el('pagination').innerHTML=ui.pagerMarkup('t121');
  const pager=ui.bindPager('t121',(next,n)=>{page=next;size=n;reset(false);});
  ui.bindFilters('t121',event=>{
    if(event==='reset') for(const k of ['q','pool','action','h']) el(k).value='';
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
        <td>${group.matched.length} / ${group.total}</td><td>${label(a)} · ${a.pool}</td><td>${a.fills} / ${rate(a)}</td>
        <td>${money(a.pnl)}</td><td>${pct(a.roiPct)}</td><td>${num(a.maxDrawdown)}U</td><td>${a.maxLossStreak}</td><td>${esc(a.status)}</td></tr>
        ${open?`<tr><td class="t121-expanded" colspan="9"><div id="t121-detail" data-persist-key="t121-${group.id}"></div></td></tr>`:''}`;
    }).join('') || '<tr><td colspan="9">没有符合条件的版本</td></tr>');
  }
  async function refresh(){
    req?.abort();
    if(!visible()) return;
    const current=req=new AbortController();
    try{
      const data=await get({page,size,filters:JSON.stringify(ui.readFilters('t121')),
        ...Object.fromEntries(['q','pool','action','h','sort'].map(k=>[k,el(k).value]))},current);
      if(current!==req || !visible())return;
      if(latest && latest.start!==data.start) detailRevision=undefined;
      latest=data; page=data.page; pager(data);
      el('count').textContent=`${data.total} 组 · ${data.versions} 个匹配版本`;
      el('health').textContent=`${data.ready?'本局信号已计算':`等待完整收盘数据或校时 · ${data.bars}/105 根分钟线`}　最近更新 ${stamp(data.tick)}　启用 ${stamp(data.start)}`;
      if(!data.rows.some(g=>g.id===expanded)){ expanded=id='';pending?.abort(); }
      draw();
      if(expanded && detailRevision!==data.revision && !pending) loadDetail(true);
    }catch(error){
      if(current===req && current.signal.reason==='timeout')el('health').textContent='读取超时，稍后自动重试';
      else if(!current.signal.aborted)el('health').textContent=`读取失败，稍后自动重试 · ${error.message}`;
    }
    finally{if(current===req)req=null;}
  }
  const tabs=[['summary','收益曲线'],['trades','成交记录'],['losses','连亏明细'],['levels','档位分布'],['issues','异常记录']];
  function history(data){
    const {events,account:a}=data;
    if(tab==='summary')return `<p>最近200笔已结算交易 · 最大完整轮盈利 ${money(a.bestRound)} · 扣除此轮后 ${money(Number(a.pnl)-Number(a.bestRound))}</p><div id="t121-chart" style="height:${events.length?300:42}px"></div>`;
    if(tab==='levels')return `<div class="t121-levels">${a.levels.map((n,i)=>`<span>第${i+1}档 · ${2**i}U <strong>${n}笔</strong></span>`).join('')}</div>`;
    const text=events.map(x=>{
      const info=tab==='issues'?esc(x.reason):`${x.side} · 第${x.level}档 · ${tab==='losses'?`本轮第${x.streak}次亏损`:`${x.budget}U · 成交均价 ${num(x.vwap,4)} · ${num(x.delay)}ms · ${x.won?'胜':'负'}`} · ${money(x.pnl)}`;
      return `<div>${stamp(x.at)}　${info}　${esc(x.marketId||x.market)}</div>`;
    }).join('');
    return `<div class="t121-events">${text||'暂无记录'}</div><button data-move="-1" ${detailPage===1?'disabled':''}>上一页</button> 第 ${detailPage} 页 <button data-move="1" ${data.more?'':'disabled'}>下一页</button>`;
  }
  async function loadDetail(quiet=false){
    pending?.abort();
    const node=el('detail'), current=pending=new AbortController(), serial=++version;
    const revision=latest.revision;
    detailRevision=undefined;
    if(!quiet) ui.patch(node,'正在读取该版本…');
    try{
      const data=await get({id,tab,page:detailPage},current);
      if(serial!==version || current.signal.aborted || !node.isConnected)return;
      const v=data.versions.find(x=>x.id===id), a=data.account;
      const matched=latest.rows.find(g=>g.id===expanded).matched;
      const dirs=[...new Set(data.versions.map(x=>x.action))];
      const windows=data.versions.filter(x=>x.action===v.action);
      const desc={P1:'实体小于振幅1/3',P2:'实体小于振幅1/4',P3:'实体小于主影线1/3',P4:'实体小于主影线1/4',大:'实体占振幅至少70%',中:'实体占振幅30%至不足70%',小:'实体占振幅不足30%'}[data.params[2]];
      ui.patch(node,`<div class="t121-tabs">${buttons(dirs.map(d=>[d,d==='顺'?'顺向跟随':'反向投注']),v.action,'dir')}
        ${buttons(windows.map(x=>[x.id,(x.horizon?x.horizon+'局':'至首次获胜')+(matched.includes(x.id)?' ✓':'')]),id,'version')}
        <a href="/api/t121?id=${id}&amp;export=1" download>导出当前纸上策略</a> <a href="#partners" data-find-partner="t121-v1/${esc(id)}">寻找搭档</a></div>
        <p><strong>${esc(data.name)} · ${label(v)} · ${v.pool}组</strong>　${matched.includes(id)?'✓ 符合筛选':'当前版本未命中筛选'}　${v.historicalGapStreak>9?`历史跨缺口拼接 ${v.historicalGapStreak} 连亏，缺口胜负未知`:''}</p>
        <details data-fold="rules"><summary>开仓规则和导出说明</summary>币安 BTCUSDT 上一根已收盘5分钟线。${desc||''}。${data.params[2].startsWith('P')?'实体整体高于中点为涨锥，低于中点为跌锥。涨锥比较前低，跌锥比较前高。':'按阳线涨、阴线跌。'}量倍数参照此前20根。顺向跟随信号，反向取相反方向，窗口内方向不变，赢一次停止。窗口到期保留档位。所有成交价须低于0.50，末60秒不入场，盘口不超过2秒，300毫秒后全额模拟成交或取消。11档失败停止。导出文件仅含当前版本规则，现有实盘端不支持导入。</details>
        <div class="t121-comparison">${data.versions.map(x=>`<button data-version="${x.id}" data-action="${x.action}" aria-pressed="${x.id===id}">${label(x)} · ${x.fills}笔 · ${rate(x)} · ${money(x.pnl)} · 回撤${num(x.maxDrawdown)}U</button>`).join('')}</div>
        <p>胜 / 负 ${a.wins} / ${a.losses}　归1U ${a.completedRounds}轮 ${money(a.completedPnl)}　断档 ${money(a.gapPnl)}　未完成 ${money(a.cyclePnl)}　失败 ${money(a.failurePnl)}　余额停止 ${money(a.stopPnl)}　${a.stopped?'已停止':`当前档预算 ${2**a.step}U`}　未成交 ${a.noFills} 次　余额 ${num(a.cash)}U</p>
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
