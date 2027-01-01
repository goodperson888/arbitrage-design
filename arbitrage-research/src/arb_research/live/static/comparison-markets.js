'use strict';
// Client-side slicing of a bounded, already anonymized market timeline. No fetch/poll.
((root) => {
  const {esc,stamp} = root.PaperUI || (typeof require === 'function' ? require('./paper-ui.js') : {});
  const groups = {same:'双成同档',different:'双成异档',live:'仅实盘成交',paper:'仅纸上成交',neither:'均未成',pending:'未决',
    opposite:'双成异向',no_level:'双成档位缺测',missing:'证据不足',conflict:'关联冲突'};
  const flags = {fok_zero:'平台 FOK 零成交',risk:'风控拦截',risk_check:'风控判断',pre_sign:'签名前拦截',pre_send:'发送前拦截',prepare:'准备失败',
    blocked:'本地拦截',follow_conflict:'窗口证据冲突',position:'持仓或待执行',release:'等待结算或资金释放',wallet_wait:'余额核对',settlement_wait:'结算后复核',
    funds:'本金或预算不同',gap:'纸上数据中断',partial:'覆盖或启用不完整',paper_missing:'纸上记录缺测',live_missing:'实盘记录缺测',
    paper_no_fill:'纸上场内未成（方向未知）',conflict:'证据冲突'};
  const outcomes = {filled:'成交',partial:'部分成交',fok_zero:'FOK 零成交',local_blocked:'本地拦截',rejected:'其他拒绝',pending:'当时未决',
    unknown:'结果不明',no_order_observed:'有判断未见订单',missing:'缺测'};
  const states = {filled:'成交待结算',partial_filled:'部分成交',settled:'已结算',pending:'待确认',unknown:'未知',canceled:'取消',
    cancelled:'取消',blocked:'本地拦截',rejected:'拒绝',no_fill:'未成',missing:'无订单记录'};
  const changes = {up:'上升',down:'下降',flat:'不变',missing:'缺测'};
  const num = n => n == null ? '—' : Number(n).toLocaleString('zh-CN',{maximumFractionDigits:6});
  const delta = n => n == null ? 'missing' : n>0 ? 'up' : n<0 ? 'down' : 'flat';
  const line = values => values.filter(Boolean).map(s=>`<div>${esc(String(s))}</div>`).join('');
  const time = t => t ? stamp(t) : '—';
  function matches(m, f) {
    const w=m.motion?.windows?.[f.seconds || '3'];
    return (!f.group || f.group===m.group) && (!f.flag || m.flags.includes(f.flag)) &&
      (!f.round || f.round===String(m.follow?.roundIndex ?? 'missing')) &&
      (!f.previous || f.previous===(m.follow?.previousOutcome || 'missing')) &&
      (!f.motion || f.motion===(m.motion?.group || '缺测')) &&
      ['btcDelta','askDelta','depthDelta'].every(k=>!f[k] || f[k]===delta(w?.[k]));
  }
  function totals(rows,key) {
    let last, lastIndex, trades=0, tradeMax=0, fills=0, settled=0, wins=0, pnl=0, run=0, longest=0;
    for (const m of rows) {
      const a=m[key];
      if (m.breakBefore || last+300000000!==m.startUs || a.pnl==null) run=0;
      if (m.breakTrades || lastIndex+1!==m.sequence || (a.pnl==null && !['rejected','canceled','cancelled','no_fill','blocked'].includes(a.status))) trades=0;
      lastIndex=m.sequence; last=m.startUs;
      if (a.filled) fills++;
      if (a.pnl==null) continue;
      const v=Number(a.pnl);
      settled++; pnl+=v; if(v>0) wins++;
      trades=v<0 ? trades+1 : 0; tradeMax=Math.max(trades,tradeMax);
      run=v<0 ? run+1 : 0; longest=Math.max(longest,run);
    }
    return [fills,settled,settled ? num(pnl) : '—',settled ? `${(100*wins/settled).toFixed(1)}%` : '—',settled ? longest : '—',settled ? tradeMax : '—'];
  }
  function followText(info) {
    if (!info) return ['跟随与上场证据缺测'];
    const w=info.waits, sec=v=>v==null?'—':`${num(v/1e6)}s`;
    return [info.roundIndex ? `跟随第 ${info.roundIndex} 场 / ${info.horizon===0?'不限':info.horizon ?? '—'}` : '跟随场序缺测',
      `上场：${outcomes[info.previousOutcome] || '缺测'}`,
      info.previousResolvedUs && `上场结算 ${time(info.previousResolvedUs)}`,
      info.previousAvailableUs && `上场释放门槛 ${time(info.previousAvailableUs)}`,
      info.availableUs && `账户释放门槛 ${time(info.availableUs)}`,
      w && `持仓 ${sec(w.positionUs)} · 结算后 ${sec(w.settlementUs)} · 余额 ${sec(w.walletUs)}`,
      w && `采样 ${sec(w.sampledUs)} / ${w.segments ?? '—'} 段`];
  }
  function marketRow(m,seconds) {
    const w=m.motion?.windows?.[seconds];
    const account=k=>{
      const a=m[k], prev=m.priorLevels?.[k];
      return line([`${prev ? prev+' → ' : ''}${a.level ?? '—'} 档 · ${states[a.status] || '缺测'}`,a.pnl!=null && `${num(a.pnl)} U`,
        a.labelReceivedUs && `收到结果 ${time(a.labelReceivedUs)}`,a.availableUs && `释放门槛 ${time(a.availableUs)}`,
        a.resolvedUs && `结算 ${time(a.resolvedUs)}`,a.follow?.roundIndex && `纸上跟随第 ${a.follow.roundIndex} 场`,a['move'+seconds] && `卖一：${a['move'+seconds]}`]);
    };
    const path = m.realigned ? '本场回到同档' : m.forkUs ? (m.distance ? `分叉后第 ${m.distance} 场` : '首次观察到分叉') : '';
    return `<tr><th>${line([time(m.startUs),m.side || '方向分列',groups[m.group]])}</th><td>${account('live')}</td><td>${account('paper')}</td>
      <td>${line([m.breakBefore && '新观察段',path,m.distance && `起点 ${time(m.forkUs)}`,m.levelDelta!=null && `实 − 纸 ${m.levelDelta} 档`,
        m.levelGapChange!=null && (m.levelGapChange===0 ? '档差不变' : `档差${m.levelGapChange>0?'扩大':'缩小'} ${Math.abs(m.levelGapChange)} 档`)])}</td>
      <td>${line([...m.flags.map(k=>flags[k]),...(m.reasons || []),m.lastCheck && `${time(m.lastCheckUs)} 判断：${m.lastCheck}`]) || '—'}</td>
      <td>${line([m.followAtUs && `截至 ${time(m.followAtUs)}`,...followText(m.follow)])}</td><td>${line([m.motion?.group || '缺测',`BTC Δ ${num(w?.btcDelta)}`,
        `卖一 Δ ${num(w?.askDelta)} · 深度 Δ ${num(w?.depthDelta)}`])}</td></tr>`;
  }
  function results(markets,filters) {
    const rows=markets.filter(m=>matches(m,filters)), seconds=filters.seconds || '3';
    if (!rows.length) return '<p>所选条件没有可统计场次。可切到「缺测」或重置本区筛选。</p>';
    const summary=(name,list)=>`<tr><th>${esc(name)}</th>${[list.length,...totals(list,'live'),...totals(list,'paper')].map(v=>`<td>${esc(String(v))}</td>`).join('')}</tr>`;
    const cols='<th>成交</th><th>结算</th><th>净收益 U</th><th>胜率</th><th>相邻场连亏</th><th>最长连亏（笔）</th>';
    const byGroup=Object.entries(groups).map(([k,label])=>{
      const part=rows.filter(m=>m.group===k);
      return part.length || ['same','different','live','paper','neither','pending'].includes(k) ? summary(label,part) : '';
    }).join('');
    const first=rows.find(m=>m.distance===0);
    return `<div class="table-scroll" tabindex="0"><table class="candidate-table"><thead><tr><th rowspan="2">实际结果</th><th rowspan="2">场数</th><th colspan="6">客户实盘</th><th colspan="6">本机纸上</th></tr><tr>${cols}${cols}</tr></thead>
      <tbody>${summary('当前样本',rows)}${byGroup}</tbody></table></div>
      <p>选中 ${rows.length} / ${markets.length} 场 · 平台 FOK 零成交 ${rows.filter(m=>m.flags.includes('fok_zero')).length} 场 · 风控拦截 ${rows.filter(m=>m.flags.includes('risk')).length} 场${first ? ` · 首个可见分叉 ${esc(time(first.startUs))}（${groups[first.group]}）` : ''}</p>
      <details data-fold="lc-market-path"><summary>逐场追踪 · 查看分叉、后续档位和等待证据</summary>
      <p>按北京时间从早到晚。档位箭头只连相邻完整场；跟随场序不是倍投档位。等待为本场截至判断时的采样累计，不是精确阻塞时间；释放门槛不是余额到账。早期拦截与后来成交可同时存在。</p>
      <div class="table-scroll lc-path" tabindex="0"><table class="candidate-table"><thead><tr><th>市场 / 成交</th><th>客户实盘</th><th>本机纸上</th><th>档位轨迹</th><th>场内证据（非因果）</th><th>实盘跟随 / 等待</th><th>实盘动能 · ${esc(seconds)} 秒变化</th></tr></thead>
      <tbody>${rows.map(m=>marketRow(m,seconds)).join('')}</tbody></table></div></details>`;
  }
  function markup(data) {
    if (!data?.total) return '';
    if (data.total>data.limit) return `<p>当前 ${num(data.total)} 场，按场分析最多 ${num(data.limit)} 场。请缩小日期或状态范围，不截取局部冒充全量。</p>`;
    const rows=data.markets;
    const select=(key,label,options,all=true)=>`<label>${label}<select data-slice="${key}">${all?'<option value="">全部</option>':''}${Object.entries(options).map(([k,v])=>`<option value="${esc(k)}">${esc(v)}</option>`).join('')}</select></label>`;
    const rounds=Object.fromEntries(rows.filter(m=>m.follow?.roundIndex).map(m=>[m.follow.roundIndex,`第 ${m.follow.roundIndex} 场`]));
    const motions=Object.fromEntries([...new Set(rows.map(m=>m.motion?.group || '缺测'))].map(v=>[v,v]));
    return `<section data-market-view><h3>按实际成交看差异 · ${rows.length} 场</h3>
      <p>同市场合并看最终成交，部分成交也算成交。单侧表示仅看到该侧成交，不证明另一侧没信号。胜率按已结算正收益场计算；相邻场连亏只计连续五分钟场；按笔连亏可跳过明确未成交，按记录顺序计算。两者均不跨已知缺测、停用或筛掉的记录。</p>
      <details data-fold="lc-market-filter"><summary>按成交、跟随场序、上一场或动能筛选</summary>
      <div class="lc-filters lc-slices">${select('group','实际成交',groups)}${select('flag','场内证据',flags)}${select('round','实盘跟随场序',{...rounds,missing:'缺测'})}
      ${select('previous','实盘紧邻上一场',outcomes)}${select('motion','实盘动能组（3 秒）',motions)}${select('seconds','实盘变化窗口',{1:'1 秒',3:'3 秒',5:'5 秒',10:'10 秒'},false).replace('value="3"','selected value="3"')}
      ${select('btcDelta','BTC 价格',changes)}${select('askDelta','合约卖一',changes)}${select('depthDelta','限价内深度',changes)}<button type="button" data-reset-slice>重置本区</button></div></details>
      <p>本区只筛选已观测样本，保留原轨迹，不重演资金路径。下方逐单和文件仍按外层日期、配对状态选择；按场统计含入选场次的其他记录。</p>
      <div data-market-results>${results(rows,{})}</div></section>`;
  }
  function bind(node,data) {
    const view=node.querySelector?.('[data-market-view]');
    if (!view || !data?.markets) return;
    const inputs=[...view.querySelectorAll('[data-slice]')], panel=view.querySelector('[data-market-results]');
    function update() {
      const open=panel.querySelector('details')?.open;
      panel.innerHTML=results(data.markets,Object.fromEntries(inputs.map(i=>[i.dataset.slice,i.value])));
      if (open && panel.querySelector('details')) panel.querySelector('details').open=true;
    }
    view.onchange=update;
    view.querySelector('[data-reset-slice]').onclick=()=>{ for(const input of inputs) input.value=input.dataset.slice==='seconds'?'3':''; update(); };
  }
  const api={markup,bind,results,matches,totals,followText};
  root.ComparisonMarkets=api;
  if (typeof module!=='undefined') module.exports=api;
})(typeof window!=='undefined'?window:globalThis);
