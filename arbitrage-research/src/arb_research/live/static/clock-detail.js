/* One selected T123 account. The monitor never materializes 457,004 event streams. */
(() => {
  'use strict';
  const cache=new Map(), active=new Map();
  const tabs={curve:'收益曲线',trades:'成交记录',losses:'连亏明细',levels:'档位分布',rounds:'投注轮次',issues:'异常记录',slots:'计划时隙'};
  const total=rows=>rows.reduce((n,r)=>n+r.pnl,0);
  const level=r=>Math.log2(r.budget)+1;
  const rate=(w,n)=>n?`${(100*w/n).toFixed(1)}%`:'—';
  const won=r=>r.side===r.winner;
  const round=n=>Math.round(n*1e10)/1e10;

  // Rows are newest first. Only settled fills move a ladder. A losing streak
  // across a reset and the actually funded rounds are separate observations.
  function analyse(rows,d,keep,complete) {
    const fixed=d.spec.sizing==='fixed', a=d.account;
    const levels=Array.from({length:fixed?1:11},(_,i)=>({budget:2**i,n:0,w:0,negative:0,pnl:0,miss:0}));
    const fills=rows.filter(r=>r.settled).reverse(), rounds=[], losses=[], curve=[];
    const split=(a,b)=>a.generation!==b.generation && !(keep && a.generation>=d.keepFrom);
    let net=round(a.net-total(fills)), peak=net, chain=[], streak=[], segment=0, maxSegment=0;
    function finish(kind) {
      if (!chain.length) return;
      const partial=chain[0].budget!==1;
      const pnl=round(total(chain));
      rounds.push({kind:partial?'起点不全':kind,items:chain,pnl});
      if (!partial && kind==='赢后重置' && pnl<0) levels[level(chain.at(-1))-1].negative++;
      chain=[];
    }
    function endLoss(kind) {
      if (!streak.length) return;
      const gap=streak[0].generation!==streak.at(-1).generation;
      const partial=!complete && streak[0]===fills[0];
      losses.push({kind,items:streak,gap,partial,pnl:round(total(streak))});
      streak=[];
    }
    for (const r of rows) {
      if (r.triggered && r.reason && r.budget && levels[level(r)-1]) levels[level(r)-1].miss++;
    }
    for (const r of fills) {
      net=round(net+r.pnl); peak=Math.max(net,peak);
      curve.push({atUs:r.settled,pnl:net,drawdown:peak-net});
      const l=levels[level(r)-1];
      if (l) {l.n++; l.w+=Number(won(r)); l.pnl+=r.pnl;}
      if (streak.length && streak.at(-1).generation!==r.generation) segment=0;
      if (won(r)) {endLoss('随后获胜');segment=0;}
      else {streak.push(r);maxSegment=Math.max(maxSegment,++segment);}
      if (fixed) continue;
      if (chain.length && split(chain.at(-1),r)) finish('断档中断');
      chain.push(r);
      if (!l) finish('超档待核对');
      else if (won(r)) finish('赢后重置');
      else if (r.budget===1024) finish('11档失败');
    }
    endLoss(a.stopped||'截至未赢');
    if (chain.length) finish(a.stopped||(!a.step?'断档中断':'未完成'));
    const issues=rows.filter((r,i)=>(r.triggered && r.reason) || r.budget>1024 ||
      (rows[i+1] && rows[i+1].generation!==r.generation));
    return {curve,levels,rounds:rounds.reverse(),losses:losses.reverse(),maxSegment,issues,
      trades:rows.filter(r=>r.fill),slots:rows};
  }

  // Preserve endpoints, equity extremes and the worst drawdown in every bucket.
  function sample(points) {
    if (points.length<=600) return points;
    const indices=new Set([0,points.length-1]), step=Math.ceil(points.length/199);
    for (let i=0;i<points.length;i+=step) {
      let low=i,high=i,dd=i;
      for (let j=i+1;j<Math.min(points.length,i+step);j++) {
        if(points[j].pnl<points[low].pnl) low=j;
        if(points[j].pnl>points[high].pnl) high=j;
        if(points[j].drawdown>points[dd].drawdown) dd=j;
      }
      indices.add(low).add(high).add(dd);
    }
    return [...indices].sort((a,b)=>a-b).map(i=>points[i]);
  }
  function recent(rows) {
    let n=0;
    for(let i=0;i<rows.length;i++) {
      if(rows[i].settled) n++;
      if(n===200 || i===959) return rows.slice(0,i+1);
    }
    return rows;
  }
  if(typeof module!=='undefined') {module.exports={analyse,sample,recent};return;}
  const {esc,stamp,money,num,renderChart}=window.PaperUI;
  function event(r) {
    const f=r.fill;
    const price=f?`均价 ${num(f.vwap,4)} · ${num(f.quantity,3)} 份 · 费用 ${num(f.fee,5)} U · ${Math.round((r.execution-r.decision)/1000)}ms`:'';
    const status=r.reason || (r.settled?`${won(r)?'胜':'负'} ${money(r.pnl)}`:f?'待结算':r.due?'待执行':'等待盘口');
    return `<div>${stamp(r.execution||r.start)}　${r.side?`${r.side==='UP'?'涨':'跌'} · 第${level(r)}档 · ${r.budget}U`:''} ${price}　<strong>${esc(status)}</strong> · ${esc(r.market)}</div>`;
  }
  function sequence(x,loss) {
    const list=x.items;
    return `<details><summary>${stamp(list[0].execution)} → ${stamp(list.at(-1).execution)}　${x.partial?'至少':''}${list.length}${loss?'连亏':'笔'} · ${x.kind}${x.gap?' · 跨断档':''} · ${money(x.pnl)}</summary><div data-seq></div></details>`;
  }
  function summary(d) {
    const a=d.account;
    return `<dl class="paper-summary">${[['已结算 / 胜率',`${a.n} 笔 · ${rate(a.wins,a.n)}`],['净收益 / 本金收益率',`${money(a.net)} · ${num(a.roi)}%`],['已结算权益（含初始本金）',money(2047+a.net)],['最大回撤',money(a.dd)],['当前 / 最长连亏（跨断档）',`${a.across} / ${a.longest}`],['当前状态',a.stopped||(d.spec.sizing==='fixed'?'固定 1U':`第 ${a.step+1} 档 · ${2**a.step}U`)]].map(([k,v])=>`<div><dt>${k}</dt><dd>${v}</dd></div>`).join('')}</dl>`;
  }
  function levelTable(levels) {
    return `<div class="table-scroll"><table class="candidate-table"><thead><tr><th>档位 / 预算</th><th>已结</th><th>胜率</th><th>净收益</th><th>明确未成</th><th>赢后整轮仍亏</th></tr></thead><tbody>${levels.map((l,i)=>`<tr><th>${i+1} · ${l.budget}U</th><td>${l.n}</td><td>${rate(l.w,l.n)}</td><td>${money(l.pnl)}</td><td>${l.miss}</td><td>${levels.length===1?'—':l.negative}</td></tr>`).join('')}</tbody></table></div>`;
  }
  function groupNote(list,loss) {
    const groups=new Map();
    for (const x of list) {
      const key=loss?`${x.partial?'≥':''}${x.items.length}连亏`:x.kind;
      const g=groups.get(key)||{n:0,sum:0};g.n++;g.sum+=x.pnl;groups.set(key,g);
    }
    return [...groups].map(([k,g])=>`${k} ${g.n} 次 · ${money(g.sum)}`).join('　');
  }
  function show(node,tab,data,page,chartKey) {
    const list=data[tab];
    if (tab==='curve') {
      node.innerHTML='<div class="paper-chart"></div>';
      renderChart(node.firstChild,chartKey,sample(list),{capital:2047});return;
    }
    if (tab==='levels') {node.innerHTML=levelTable(list);return;}
    const loss=tab==='losses', grouped=loss||tab==='rounds';
    let note=grouped?groupNote(list,loss):'';
    if(loss) note=`段内最长 ${data.maxSegment} 连亏 · 下方按跨断档连续结果分组，非实际打穿次数。${note}`;
    if(tab==='issues') note='仅列有记录的未成原因、超档和代次变化；缺少逐秒证据时无法推断确切中断时长。';
    const part=list.slice((page-1)*20,page*20), pages=Math.max(1,Math.ceil(list.length/20));
    const entry=r=>tab==='issues' && !r.reason ? `<div>${stamp(r.start)} · ${r.budget>1024?'旧账超档，需核对':'与上一计划时隙之间发生断档'}</div>`:event(r);
    node.innerHTML=`<p class="candidate-note">${note}</p><div class="t121-events">${part.map(r=>grouped?sequence(r,loss):entry(r)).join('')||'本范围暂无记录'}</div>
      ${pages>1?`<div class="research-pagination"><button data-turn="${page-1}" ${page===1?'disabled':''}>上一页</button>第 ${page} / ${pages} 页 · 共 ${list.length} 条<button data-turn="${page+1}" ${page===pages?'disabled':''}>下一页</button><input aria-label="明细页码" type="number" min="1" max="${pages}" value="${page}"><button data-turn="jump">跳转</button></div>`:''}`;
    node.querySelectorAll('[data-seq]').forEach((el,i)=>{
      el.parentNode.ontoggle=()=>{if(el.parentNode.open && !el.childElementCount) el.innerHTML=part[i].items.map(event).join('');};
    });
  }
  function close(parent) {
    for(const [node,ctrl] of active) if(parent.contains(node)) {
      ctrl.abort(); active.delete(node); node.onclick=null;
      PaperUI.releaseChart(node.dataset.chart);
    }
  }
  let serial=0;
  async function open(node,args,get,guide) {
    const ctrl=new AbortController();active.set(node,ctrl);
    const chartKey=node.dataset.chart=`clock-${++serial}`;
    const d=await get({...args,brief:1},ctrl.signal);
    if(ctrl.signal.aborted || !node.isConnected) return;
    const key=JSON.stringify([args,d.started,d.pair?.since,d.pair?.fresh]);
    const fixed=d.spec.sizing==='fixed', keep=args.funds==='keep';
    const saved=cache.get(key);
    let rows=[],complete=false,tab='curve',data,scan,paused=false;
    node.innerHTML=guide(d)+summary(d)+`<div class="t121-tabs">${Object.entries(tabs).filter(([id])=>!fixed||id!=='rounds').map(([id,t])=>`<button data-section="${id}">${t}</button>`).join('')}</div>
      <div class="sf-scope"><span role="status"></span><button data-range="all">加载全部历史</button><button data-range="cancel">暂停</button></div><div class="sf-report"></div>`;
    const text=node.querySelector('[role=status]'), report=node.querySelector('.sf-report');
    const cancel=node.querySelector('[data-range=cancel]'), all=node.querySelector('[data-range=all]');
    function render(page=1) {
      if(!data) return;
      node.querySelectorAll('[data-section]').forEach(b=>b.setAttribute('aria-pressed',String(tab===b.dataset.section)));
      PaperUI.releaseChart(chartKey);
      show(report,tab,data,page,chartKey);
    }
    function publish(full) {
      const visible=full?rows:recent(rows);
      const allRead=complete && visible.length===rows.length;
      data=analyse(visible,d,keep,allRead);
      const n=data.curve.length;
      text.textContent=`${paused?'已暂停 · ':''}${allRead?'全部历史':'最近区间'} · ${visible.length} 个时隙 · 已结 ${n} / ${d.account.n} 笔 · 北京时间 ${stamp(d.asOf)} 截止${allRead?'':' · 仅统计已读区间，回撤自区间起点计算'}`;
      cancel.hidden=true;all.hidden=allRead;
      render();
      // Only a contiguous sealed suffix is reusable. Outstanding markets and
      // late settlements are always read again. Do not retain long raw ledgers.
      const start=rows.findLastIndex(r=>!r.closed)+1;
      const sealed=rows.slice(start,start+3000);
      cache.delete(key);
      if(sealed.length) cache.set(key,{rows:sealed,complete:complete&&start+sealed.length===rows.length});
      if(cache.size>6) cache.delete(cache.keys().next().value);
    }
    async function read(full) {
      scan=new AbortController();paused=false;
      cancel.hidden=false;all.hidden=true;
      let n=rows.reduce((n,r)=>n+Number(!!r.settled),0);
      const target=Math.min(200,d.account.n);
      let tail=!rows.length && saved?.rows[0].start<=d.asOf?saved:null;
      try {
        while(!complete && !scan.signal.aborted) {
          text.textContent=`读取中 · ${rows.length} 个时隙 · 已结 ${n} / ${d.account.n} 笔`;
          const query={...args,scan:1,before:rows.at(-1)?.start||d.asOf+1};
          if(tail) query.after=tail.rows[0].start;
          const next=await get(query,scan.signal);
          if(ctrl.signal.aborted) return;
          if(scan.signal.aborted) {paused=true;break;}
          if(next.account.n!==d.account.n || next.account.stopped!==d.account.stopped || next.generation!==d.generation || next.started!==d.started)
            throw Error('读取期间结算或断档状态变化，请重新展开更新。');
          const h=next.history;
          rows.push(...h.rows);n+=h.rows.filter(r=>r.settled).length;
          if(!h.more && tail) {
            rows.push(...tail.rows);n+=tail.rows.filter(r=>r.settled).length;
            complete=tail.complete;tail=null;
          } else complete=!h.more;
          if(complete || (!full && (n>=target || rows.length>=960))) break;
        }
        if(complete && (n!==d.account.n || Math.abs(total(rows.filter(r=>r.settled))-d.account.net)>1e-5))
          throw Error('明细与账户汇总未对齐，请刷新后核对。');
        if(!ctrl.signal.aborted) publish(full);
      } catch(e) {
        if(ctrl.signal.aborted) return;
        if(scan.signal.aborted) {paused=true;publish(full);}
        else {text.textContent=e.message;cancel.hidden=all.hidden=true;cache.delete(key);}
      }
    }
    ctrl.signal.addEventListener('abort',()=>scan?.abort(),{once:true});
    node.onclick=e=>{
      const b=e.target.closest('button');if(!b) return;
      if(b.dataset.range==='cancel') scan.abort();
      if(b.dataset.range==='all') read(true);
      if(b.dataset.section) {tab=b.dataset.section;render();}
      if(b.dataset.turn) {
        const p=Number(b.dataset.turn==='jump'?report.querySelector('input').value:b.dataset.turn);
        if(Number.isInteger(p)&&p>=1&&p<=Math.ceil(data[tab].length/20)) render(p);
      }
    };
    await read(false);
  }
  window.ClockDetail={open,close};
})();
