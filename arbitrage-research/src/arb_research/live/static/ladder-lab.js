/* Local, single-strategy experiment. Expanding only reads an existing result. */
(() => {
  'use strict';
  const {esc, money, num, stamp} = window.PaperUI;
  let followed=null;
  const pct = (n,d) => d ? `${num(100*n/d,1)}%` : '—';
  const cells = (row,tag='td') => `<tr>${row.map(x=>`<${tag}>${esc(x)}</${tag}>`).join('')}</tr>`;
  const table = (labels,rows) => rows.length ? `<div class="table-scroll" tabindex="0"><table class="candidate-table"><thead>${cells(labels,'th')}</thead><tbody>${rows.map(row=>cells(row)).join('')}</tbody></table></div>` : '<p>该分组暂无样本。</p>';
  const mount = (source,rule,id) => `<paper-focus data-key="${esc(source)}:${esc(rule)}" data-persist-key="focus:${esc(source)}:${esc(id)}"></paper-focus>
    <details data-lab="${esc(rule)}" data-lab-source="${esc(source)}" data-persist-key="ladder:${esc(source)}:${esc(id)}">
    <summary>动量与资金管理对照 · 按需计算</summary>
    <p class="candidate-note">新版采样起独立模拟，初始 2047U，首笔 1U，最多 11 档，赢即重置。沿用纸上 0.07 手续费模型与 300ms 延迟，不修改账户，不代表实盘。</p>
    ${source.startsWith('new-methods-')?'<p class="candidate-note">初筛保留原账户历史。新方法只回放有信号采样的时段，不根据旧成交记录补推。</p>':''}
    <button type="button" data-lab-run>计算 / 更新</button> <button type="button" data-lab-read>刷新状态</button>
    <label><input type="checkbox" data-lab-follow> 手动计算后跟踪此策略（页面可见时每分钟更新，收起停止跟踪）</label>
    <p role="status" data-lab-status></p><div data-lab-result></div></details>`;

  function policies(rows) {
    return table(['方案','胜 / 已结','胜率','未成交','拦截 / 其中缺测','重置轮数 / 仍亏','重置净额','截至净额','最大回撤','最大连亏 / 连续段','未完轮已结','断档','打穿','余额或限额停止净额','状态'],
      rows.map(a=>[a.name,`${a.wins} / ${a.wins+a.losses}`,pct(a.wins,a.wins+a.losses),a.noFills,
        `${a.filtered} / ${a.missing}`,`${a.completedRounds} / ${a.negativeWinCycles}`,money(a.completedPnl),money(a.pnl),
        `${num(a.maxDrawdown)}U`,`${a.maxLossStreak} / ${a.maxSegmentLossStreak}`,money(a.cyclePnl),money(a.gapPnl),money(a.failurePnl),money(a.stopPnl),
        a.stopReason || (a.open?'待成交或结算':'观察中')]));
  }
  function gapComparison(pair) {
    if (!pair) return '';
    if (pair.first==null) return '<p>断档对照：等待旧检查点之后的新场次，两组将同时从 1U 起算。</p>';
    const [reset,keep]=pair.paths;
    const affected=reset.gapRounds>0;
    const headline=affected?`保留档位相对重置：净收益差 ${money(keep.pnl-reset.pnl)} · 最大回撤差 ${money(keep.maxDrawdown-reset.maxDrawdown)}（负值代表回撤较小）`:
      '尚无断档中断已亏轮次，不能判断保留档位是否有用。';
    const rows=pair.paths.map(p=>[p.name,`${p.wins} / ${p.wins+p.losses}`,money(p.pnl),`${num(p.maxDrawdown,3)}U`,
      `${p.maxSegmentLossStreak} / ${p.maxLossStreak}`,`${p.gapRounds} / ${money(p.gapPnl)}`,money(p.cyclePnl),
      `${num(p.maxBudget)}U`,p.noFills,p.capLossCycles,p.stopReason||(p.open?'待成交或结算':'观察中')]);
    return `<details><summary>断档后重置还是保留档位 · ${pair.gaps} 次断档 / ${reset.gapRounds} 轮中断</summary>
      <p>${headline}</p>
      ${table(['方案','胜 / 已结','截至净收益','最大回撤','连亏 · 连续段 / 跨断档','断档轮 / 净额','未完轮已结','最高下注','未成交','打穿次数','状态'],rows)}
      <p class="candidate-note">${stamp(pair.first)} 起（北京时间）${pair.after!=null?'，旧缓存从下一场另起两组':''}。两组都取消待执行单、清空旧信号、持仓等结算，再等新信号。只改变断档时是否把已亏轮次重置到 1U。保留档位不补做漏掉的场次，可能更早打穿。此表不改变纸上账户或前向方案。</p></details>`;
  }
  function losses(path,s) {
    const trace=path.trace, entries=trace?.longest||[];
    if (!path.maxLossStreak) return `<p>${esc(path.name)} · 暂无已结亏损</p>`;
    if (!entries.length) return `<p>${esc(path.name)} · ${path.maxLossStreak} 连亏，旧检查点无对应逐笔明细。</p>`;
    const delta=value=>value==null?'缺测':`${value>0?'+':''}${num(value/10000,4)}`;
    const rows=entries.map((item,i)=>{
      const d=item.deltas[{1:0,3:1,5:2}[s]];
      const verdict=[1,5,8].map(n=>item.level<n?'未到档':d==null?'缺测跳过':d>=100?'通过':'拦截');
      return [stamp(item.at),item.market,item.side,item.level,num(item.price,4),...item.deltas.map(delta),
        ...(path.seconds?[]:verdict),i&&entries[i-1].segment!==item.segment?'跨断档':'—'];
    });
    const labels=['成交（北京时间）','场次','方向','档位','成交均价','1秒','3秒','5秒',
      ...(path.seconds?[]:[`首档起 · ${s}秒`,'第5档起','第8档起']),'连续性'];
    const partial=entries.length<path.maxLossStreak?` · 仅末 ${entries.length} 笔有记录`:'';
    return `<details><summary>${esc(path.name)} · 最大 ${path.maxLossStreak} 连亏${partial} · ${stamp(entries[0].at)} 至 ${stamp(entries.at(-1).at)}</summary>${table(labels,rows)}</details>`;
  }
  function attribution(base,paths,s) {
    const t=base.trace;
    if (!t?.filters) return '<p>旧缓存未保存逐笔动量，新增采样完成回放后开始记录，不追填历史。</p>';
    const rows=[1,5,8].map(n=>{
      const a=t.filters[`${s}:${n}`];
      return [`第${n}档起`,a.checked,a.losses,a.wins,a.missing];
    });
    return `<h4>如果对原单加 ${s} 秒动量条件</h4>
      <p>标准翻倍已结单覆盖 ${t.count} / ${base.wins+base.losses} 笔${t.first?`，从 ${stamp(t.first)} 起`:''}。旧检查点没有的记录不补算。</p>
      ${table(['检查起点','到档已结','挡掉亏单','错过赢单','缺测跳过'],rows)}
      <p class="candidate-note">逐笔套用原成交时的档位。缺测单列，不算挡亏或错过。过滤后后续档位和成交可能改变，净收益请看独立回放。</p>
      <h4>最大连亏明细 · 点击展开</h4>
      <p class="candidate-note">按各方案已结顺序，含跨断档；并列保留最近一段，最多展示末 11 笔。动量是决策前同侧卖一变动，标准行显示不同起点会否拦截。</p>
      ${[base,...paths].map(p=>losses(p,s)).join('')}`;
  }
  function motion(node) {
    const {groups} = node.labResult;
    const field = node.querySelector('[data-lab-field]').value;
    const s = node.querySelector('[data-lab-seconds]').value;
    const rows = Object.entries(groups).filter(([k])=>k.startsWith(`${s}|${field}|`)).map(([key,[n,f,t,w,p]])=>
      [key.split('|')[2],n,`${f} / ${pct(f,n)}`,`${w} / ${t}`,pct(w,t),money(p),t ? money(Number(p)/t) : '—']);
    node.querySelector('[data-lab-motion]').innerHTML=table(['卖一走势','机会','成交 / 成交率','胜 / 已结','胜率','已结净额','每笔已结'],rows);
    const [base,...other]=node.labResult.policies;
    const paths=other.filter(a=>a.name.startsWith(`${s}秒`));
    const target=node.querySelector('[data-lab-filters]');
    const opened=[...target.querySelectorAll('details')].map(d=>d.open);
    target.innerHTML=policies([base,...paths])+attribution(base,paths,s);
    target.querySelectorAll('details').forEach((d,i)=>{d.open=!!opened[i];});
  }
  function draw(node,r) {
    const previous=node.querySelector('[data-lab-field]')?.value;
    const seconds=node.querySelector('[data-lab-seconds]')?.value;
    const opened=[...node.querySelectorAll('[data-lab-result] details')].map(d=>d.open);
    const fields = [...new Set(['全部',...Object.keys(r.groups).map(k=>k.split('|')[1])])];
    const [base,...other] = r.policies;
    const reactions=other.filter(a=>a.name.startsWith('现货响应'));
    const opts = fields.map(f=>`<option>${esc(f)}</option>`).join('');
    node.labResult = r;
    node.querySelector('[data-lab-result]').innerHTML=`<p>${stamp(r.first)} 至 ${stamp(r.last)} · ${num(r.grids,0)} 个决策采样点 · 中断 ${r.gaps} 次 · 采集单次运行最多丢弃 ${r.missed} 帧${node.dataset.labSource==='t121-v1'?` · ${r.activations} 场完成形态判定`:''}</p>
      ${gapComparison(r.gapTest)}
      <h4>标准翻倍：决策前走势</h4>
      <label>回看 <select data-lab-seconds><option value="1">1 秒</option><option value="3">3 秒</option><option value="5" selected>5 秒</option></select></label>
      <label>分组 <select data-lab-field>${opts}</select></label><div data-lab-motion></div>
      <p class="candidate-note">比较所买方向的卖一。按决策价、剩余时间、方向、当时档位或价格与时间组合分组，不跨组求和。区间外指当前价格不在 0.30–0.50。机会包含放大金额后被拒的单，不含等资金或已有持仓的信号。</p>
      <h4>只改动量：同一方向卖一至少上涨 0.01</h4>
      <div data-lab-filters></div>
      <p class="candidate-note">动量方案与回看秒数联动，按完整策略回放，不受分组限制。先比较“仅剔除缺测”和“第1档起”，再看后段过滤。指定档位开始检查，不通过或缺测就跳过本场该方向，不升档。未成交、未结算不算输。小样本高胜率不代表回撤更低。</p>
      ${reactions.length?`<details><summary>T094 · 预测市场对币安现货的响应</summary>
        <p>只看原规则已触发的信号。按币安涨跌方向计算 UP 卖一占双方卖一之和的比例变化，和买入方向无关。未跟随或反向 ≤ 0.005，初步跟随 &gt; 0.005 且 &lt; 0.03，明显跟随 ≥ 0.03。各组独立倍投，净额不能相加。原规则已限制响应时，其他组可能没有成交。</p>
        ${policies([base,...reactions])}</details>`:''}
      <details><summary>只改金额 · 7 种方案</summary>${policies(r.policies.slice(0,7))}
      <p>重复 1：1、1、2、4…；重复 4：1、2、4、4、8…；缓升：1、2、4、4、8、8、16、16、32、32、64；后段减速：64 后为 96、144、216、324。动态回本按决策卖盘及轮内已亏估算，单笔上限 1024U。条件重复仅在第 4 档按决策盘口估计 4U 赢了能回本时重复，否则投 8U。执行时盘口会变，赢单仍可能整轮亏损。</p></details>
      <details><summary>延迟盘口容量与费用覆盖</summary>
      ${table(['假设预算','深度足够 / 有效执行盘口','比例'],Object.entries(r.capacity).map(([v,[n,f]])=>[`${v}U`,`${f} / ${n}`,pct(f,n)]))}
      <p>仅在标准方案有效执行盘口上假设换档，不是实际成交率。已取得市场费率的标准机会 ${r.metered} 次，其中 ${r.differing} 次与纸上费率或指数不同。未取得参数不等于一致。</p></details>`;
    if(seconds) node.querySelector('[data-lab-seconds]').value=seconds;
    if(fields.includes(previous)) node.querySelector('[data-lab-field]').value=previous;
    motion(node);
    node.querySelectorAll('[data-lab-result] details').forEach((d,i)=>{d.open=!!opened[i];});
  }
  async function load(node,run=false,incremental=false) {
    if(!node.isConnected || !node.open || node.dataset.loading) return;
    clearTimeout(node.labTimer);
    node.dataset.loading='1';
    const args = {source:node.dataset.labSource,rule:node.dataset.lab};
    const status=node.querySelector('[data-lab-status]'), button=node.querySelector('[data-lab-run]');
    button.disabled=true;
    if(run || !status.textContent) status.textContent=run?'正在提交计算…':'正在读取已有对照…';
    try {
      const request=run?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...args,incremental})}:{};
      const response=await fetch('/api/ladder-lab'+(run?'':'?'+new URLSearchParams(args)),{...request,cache:'no-store',signal:AbortSignal.timeout(10000)});
      const data=await response.json();
      if(!response.ok) throw Error(data.error||'请求未完成');
      const own=data.active===args.rule;
      const {done,target,skipped=0}=data.progress||{};
      const offset=data.skipped||0;
      const error={OverflowError:'达到试运行容量上限',lowDisk:'磁盘可用空间不足 1 GiB'}[data.archiveError]||data.archiveError;
      status.textContent=[data.message,error?`研究采集已暂停：${error}`:'',
        data.lastFlush?`最近写入 ${stamp(data.lastFlush)} · 本次新增压缩数据 ${num(data.written/1048576)} MiB`:'',
        data.dropped?`本次已丢弃 ${data.dropped} 帧`:'',data.total?`共享证据 ${num(data.size/1048576)} / ${num(data.limit/1048576)} MiB`:'',
        data.active?(own?`正在计算 ${done-skipped} / ${target-skipped} 块（${pct(done-skipped,target-skipped)}）`:`正在计算 ${data.active}，请稍后更新`):
        data.total && data.done!=null?`已计算 ${data.done-offset} / ${data.total-offset} 块，每次最多处理 2880 块`:''].filter(Boolean).join(' · ');
      if(!data.active && data.result) draw(node,data.result);
      if(!data.result) node.querySelector('[data-lab-result]').replaceChildren();
      node.labCanFollow=!!data.result && !data.message && !data.active && data.total-data.done<=120;
      button.disabled=!!data.active || !data.total || data.done==null || data.done===data.total;
      if(data.active) node.labTimer=setTimeout(()=>load(node),1200);
    } catch(e) {status.textContent=`未能更新，对照可能过期：${e.message}`;button.disabled=false;}
    finally {delete node.dataset.loading;}
  }
  function unfollow() {
    if(followed) followed.querySelector('[data-lab-follow]').checked=false;
    followed=null;
  }
  document.addEventListener('toggle',e=>{
    if(e.target.matches?.('details[data-lab][open]'))load(e.target);
    else if(e.target===followed)unfollow();
  },true);
  document.addEventListener('change',e=>{
    if(!e.target.matches?.('[data-lab-follow]'))return;
    const check=e.target.checked;
    unfollow();
    if(check){followed=e.target.closest('[data-lab]');e.target.checked=true;}
  });
  setInterval(()=>{
    if(!followed)return;
    if(!followed.isConnected || !followed.open){unfollow();return;}
    if(!document.hidden && followed.getClientRects().length) load(followed,!!followed.labCanFollow,true);
  },60000);
  document.addEventListener('change',e=>{if(e.target.matches?.('[data-lab-field],[data-lab-seconds]'))motion(e.target.closest('[data-lab]'));});
  document.addEventListener('click',e=>{if(e.target.matches?.('[data-lab-run],[data-lab-read]'))load(e.target.closest('[data-lab]'),e.target.hasAttribute('data-lab-run'));});
  window.LadderLab={mount};
})();
