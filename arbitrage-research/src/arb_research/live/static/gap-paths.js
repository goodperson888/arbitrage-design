(() => {
  'use strict';
  const {money,stamp,esc}=window.PaperUI;
  const names={both:'双方未停',keep_only:'仅连续组未停',reset_only:'仅重置组未停',both_stop:'双组停止',pending:'历史待复验'};
  function bind(id, change){
    const node=document.getElementById(id+'-gap');
    node.innerHTML=`<label>断档资金<select><option value="keep">保留档位</option><option value="reset">原账本</option></select></label>
      <label>双组状态<select><option value="">全部</option>${Object.entries(names).map(([v,n])=>`<option value="${v}">${n}</option>`).join('')}</select></label>
      <span class="candidate-note">分轨前共用原账 · 历史重置不追补 · 仅看双组状态时排除单轨策略</span>`;
    const [mode,pair]=node.querySelectorAll('select');
    node.onchange=()=>change();
    return {read:()=>({funds:mode.value,pair:pair.value}),reset:()=>{mode.value='keep';pair.value='';},
      fixed:flag=>{mode.disabled=pair.disabled=flag;}};
  }
  function select(a,mode){
    const p=a.gapPair, b=p?.keep;
    if(!b || mode!=='keep')return a;
    const n=b.wins+b.losses;
    return {...a,...b,failureStopped:!!b.capLossCycles,failures:b.capLossCycles,settledTrades:n,
      nextBudget:2**b.step,winRate:n?b.wins/n:null,unfinishedPnl:b.cyclePnl,
      roiPct:null,maxDrawdownPct:null,balanceStatus:null,lastExecutionRejection:null,conditionalFills:null,
      reason:b.stopReason||'保留档位对照'};
  }
  function render(a){
    const pair=a?.gapPair;
    if(!pair)return '';
    const line=(name,v)=>`<tr><th>${name}</th><td>${v.wins+v.losses} / ${v.wins}</td><td>${money(v.pnl)}</td><td>${money(v.completedPnl)}</td><td>${money(v.maxDrawdown)}</td><td>${v.maxSegmentLossStreak} / ${v.maxLossStreak}</td><td>${v.stopped?esc(v.stopReason||'已停'):v.position?'待结算':v.pending?'待执行':2**v.step+' U'}</td></tr>`;
    return `<section class="row-detail"><strong>断档资金对照 · ${names[pair.state]}</strong>
      <p class="candidate-note">${pair.fork?`${stamp(pair.fork)} 从第 ${pair.level} 档分轨`:'尚未分轨，共用同一账户'}${pair.prior?` · 之前已重置 ${pair.prior} 轮，保档结果不追补历史`:''}</p>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>方式</th><th>已结 / 胜</th><th>净收益</th><th>完成轮</th><th>最大回撤</th><th>段内 / 跨断档连亏</th><th>预算或状态</th></tr></thead><tbody>${line('重置 · 原账',a)}${pair.keep?line('保留档位',pair.keep):''}</tbody></table></div>
      <p class="candidate-note">下方交易明细、组合和导出仍对应原账规则，不含保档对照。双组独立停止，不合并收益。</p></section>`;
  }
  window.GapPaths={bind,select,render,names};
})();
