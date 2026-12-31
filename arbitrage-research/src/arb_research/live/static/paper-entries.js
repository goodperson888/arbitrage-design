"use strict";
((root) => {
  const esc = v => String(v ?? '—').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
  const groups = { depth:'盘口深度', price:'价格限制', book:'盘口状态', market:'交易规则', feed:'行情或指标数据', clock:'时钟校验', system:'系统异常', account:'账户限制', strategy:'策略条件', retry:'重试限制', filled:'已成交' };
  const states = { filled:'已成交', rejected:'提交前拒绝', no_fill:'未成交', blocked:'有信号未提交', idle:'未触发或受限', anomaly:'数据异常', unknown:'无法判定', ongoing:'本场进行中' };
  const time = (us, ms=false) => !us ? '—' : new Date(Number(us)/1000 + 28800000).toISOString().slice(11, ms ? 23 : 16);
  const unit = (v, suffix='') => v == null ? '—' : esc(v) + suffix;
  const options = obj => Object.entries(obj).map(([k,v]) => `<option value="${k}">${v}</option>`).join('');
  const rate = (n, d) => d ? `${(n*100/d).toFixed(1)}%` : '—';
  function mount(source, account) {
    return `<details class="panel execution-diagnostics" data-paper-entries data-persist-key="entries:${esc(source)}:${esc(account)}" data-source="${esc(source)}" data-account="${esc(account)}">
      <summary>入场与未成交记录</summary>
      <form class="paper-filter-grid"><label>日期（北京时间）<input type="date" name="date"></label>
      <label>场内时间（留空看全天）<input type="time" name="minute"></label>
      <label>状态<select name="status">${options({recent:'机会与异常',all:'全部场次',filled:'已成交',unfilled:'有机会未成交',idle:'未触发或受限',anomaly:'数据异常',unknown:'无法判定',ongoing:'本场进行中'})}</select></label>
      <label>主要原因<select name="group"><option value="">全部原因</option>${options(Object.fromEntries(Object.entries(groups).filter(([k])=>k!=='filled')))}</select></label>
      <button type="submit">查询 / 刷新</button></form>
      <p class="candidate-note">按本机策略账户和五分钟市场统计。输入场内任意一分钟即可定位该场。普通检查按原因合并，每分钟保存变化，换场时补存。</p>
      <p role="status" data-message></p><div data-results></div>
      <div class="paper-detail-pages paper-pagination"><span data-count></span><button type="button" data-move="prev">上一页</button><button type="button" data-move="next">下一页</button>
      <label>页码<input type="number" min="1" value="1" data-jump></label><button type="button" data-move="go">跳转</button></div></details>`;
  }
  function table(head, rows) {
    return `<div class="table-scroll" tabindex="0"><table class="candidate-table"><thead><tr>${head.map(h=>`<th scope="col">${h}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
  }
  function cost(s) {
    if (!s?.slowestBatch) return '';
    return ` · 最慢计算 ${esc(s.slowestBatch)} ${unit(s.slowestBatchMs,'ms')} · 等待写盘及发布 ${unit(s.journalWaitMs,'ms')} · 线程等待 ${unit(s.workerWaitMs,'ms')} · 诊断 ${unit(s.diagnosticsMs,'ms')} · 卖盘增量来源最大落后 ${unit(s.sellSourceLagMs,'ms')} · 本机单帧处理最高 ${unit(s.wsMaxWorkMs,'ms')}`;
  }
  function origin(proof, at) {
    if (!proof) return '未记录';
    if (proof.freshnessSource === 'missing') return '缺失';
    const age = t => unit(at && t ? (at-t)/1000 : null,'ms');
    return proof.freshnessSource === 'clob_rest_snapshot' ? `REST 完整快照 · 服务端年龄 ${age(proof.sourceUs)} · 版本年龄 ${age(proof.rawSourceUs)} · 同侧推送年龄 ${age(proof.wsSourceUs)}` : `WS 推送 · 来源年龄 ${age(proof.sourceUs)}`;
  }
  function stages(r) {
    const s = r.stages;
    if (!s) return '<p>此记录没有逐秒阶段统计。旧记录或其他执行方式只能查看已有证据，无法还原方向达标次数和缺秒。</p>';
    const blocks = values => Object.entries(values || {}).map(([why,n]) => `${esc(why)} ${unit(n,'次')}`).join('　');
    const sides = Object.entries(s.directions).filter(([,n])=>n).map(([side,n])=>`${esc(side)} ${unit(n,'次')}（首次 ${time(s.firstDirection[side],true)}）`);
    const probes = Object.entries(s.firstProbe).map(([side,[at,ok]])=>`${esc(side)} ${time(at,true)}${ok ? '' : '（EMA拒绝）'}`);
    const second = us => time(us,true).slice(0,8);
    const gaps = s.gaps.map(([a,b])=>second(a)+(a===b ? '' : `–${second(b)}`));
    const ages = s.staleAgeMs;
    return `<p><strong>规则窗口</strong>　采样 ${unit(s.samples,'次')} · 已过整秒 ${unit(s.expected)} · 缺记录 ${unit(s.missing,'秒')}${r.partialTrace ? ' · 部分时段缺少阶段统计' : ''}</p>
      <p><strong>方向达标</strong>　${sides.join('　') || '已采样内未达标'}　<strong>首个 1U 有效机会</strong>　${probes.join('　') || '未记录'}（按方向检查，独立于账户下单）</p>
      ${blocks(s.probeBlocks) ? `<p>方向达标后，等待 1U 机会　${blocks(s.probeBlocks)}</p>` : ''}
      ${ages ? `<p>来源过期样本　来源年龄 ${unit(ages[0])}–${unit(ages[1],'ms')} · 接收年龄最高 ${unit(ages[2],'ms')}</p>` : ''}
      ${blocks(s.directionBlocks) ? `<p>方向未达标或无法判断　${blocks(s.directionBlocks)}</p>` : ''}
      ${gaps.length ? `<details data-entry-fold="gaps:${esc(r.startUs)}"><summary>缺记录区间（含两端，未运行时段也可能缺记录）</summary><p>${gaps.join('　')}</p>
        ${(r.gapSamples||[]).map(g=>`<p>${time(g.atUs,true)} 采样恢复 · 间隔 ${unit(g.intervalMs,'ms')} · 唤醒超时 ${unit(g.wakeLateMs,'ms')} · 等待行情锁 ${unit(g.lockWaitMs,'ms')} · 校时时间与单调时间差 ${unit(g.clockShiftMs,'ms')} · 行情与诊断 ${unit(g.snapshotMs,'ms')} · 原81 ${unit(g.inventoryMs,'ms')} · 其他批次 ${unit(g.batchesMs,'ms')} · 账本累计（可重叠） ${unit(g.journalMs,'ms')}${cost(g)} · 指标保存等 ${unit(g.checkpointMs,'ms')} · 推送 ${unit(g.wsMessages,'条')} / ${esc(g.wsStatus)}</p>`).join('')}</details>` : ''}
      ${r.recovery ? `<p>${time(r.recovery.atUs,true)} ${esc(r.recovery.reason)} ${unit(r.recovery.durationMs,'ms')}，已触发重新订阅。</p>` : ''}
      ${Object.values(r.bookChecks || {}).map(b=>`<p>REST 独立核验（仅诊断） ${time(b.atUs,true)} ${esc(b.side)} · ${esc(b.status)}${b.sourceUs ? ` · 版本年龄 ${unit((b.atUs-b.sourceUs)/1000,'ms')} · 快照卖一 ${unit(b.ask)} / 推送卖一 ${unit(b.wsAsk)} · 推送来源年龄 ${unit(b.wsSourceUs ? (b.atUs-b.wsSourceUs)/1000 : null,'ms')}` : ''}</p>`).join('')}`;
  }
  function detail(r) {
    const checks = Object.entries(r.checks || {}).sort((a,b)=>a[1][0]-b[1][0]);
    const signal = r.signal;
    const attempts = r.attempts.map((a,i)=>`<tr><td>${i+1} · ${time(a.decisionUs,true)} · ${esc(a.side)}</td><td>${unit(a.ask)} / ${unit(a.priceCap ?? a.cap)}</td><td>${unit(a.depthAtCapShares,'份')}</td><td>${unit(a.sourceAgeMs,'ms')} / ${unit(a.actualDelayMs,'ms')}</td><td>${a.synced === false ? '未校准' : unit(a.localAheadMs,'ms')}</td><td>${a.status === 'filled' ? `成交均价 ${unit(a.vwap)}` : esc(a.reason || (a.status==='no_fill' ? '未成交' : '等待确认'))}</td></tr>`);
    const continuity = r.fillContinuity ? `<p><strong>成交连续性</strong>　${esc(r.fillContinuity)}${r.fillGapMarkets == null ? '' : ` · 中间跳过 ${unit(r.fillGapMarkets,'场')}`}</p>` : '';
    const ce = r.candidateEvidence;
    const book = ce?.bookSummary;
    const evidenceText = ce ? `<p><strong>候选对照证据</strong>　${ce.wouldSend === true ? '会生成模拟订单意图' : ce.wouldSend === false ? `未生成订单意图：${esc(ce.blockReason || '原因缺测')}` : '是否生成订单意图缺测'}${book ? ` · 盘口 ${esc(book.state || '缺测')} · 卖一 ${unit(book.bestAsk)} · 限价内可见深度 ${unit(book.availableShares,'份')} · 来源 ${book.sourceUs ? time(book.sourceUs,true) : '未知'} · 接收 ${book.receivedUs ? time(book.receivedUs,true) : '未知'}` : ' · 盘口摘要缺测'}</p>` : '<p class="candidate-note">旧记录没有 v0.3.6 候选对照字段，不能回填。</p>';
    return `<p>${esc(r.marketId)} · ${r.step == null ? '档位未知' : `第${Number(r.step)+1}档`} · ${r.firstUs ? `账户首个机会 ${time(r.firstUs,true)}` : '未记录账户机会'} · 市场结果 ${esc(r.winner || '待确认')}</p>
      ${continuity}
      ${evidenceText}
      ${stages(r)}
      ${signal ? `<p>信号时卖一 ${unit(signal.ask)} · 盘口年龄 ${unit(signal.sourceAgeMs,'ms')} · 本机时差 ${unit(signal.localAheadMs,'ms')} · 校时${signal.synced ? '正常' : '未确认'}</p>` : ''}
      ${r.attempts[0]?.score != null ? `<p>首次下单时策略分数 ${unit(r.attempts[0].score)}</p>` : ''}
      ${checks.length ? `<p>账户检查按类别汇总（显示首次示例，同类可含不同原因）</p>${checks.map(([key,[us,text,side]])=>{
        const stats = r.checkStats?.[key];
        return `<p>${time(us,true)}　${esc(side || '')} ${esc(text)}${stats ? ` · 记录${unit(stats[0],'次')}，末次 ${time(stats[1],true)}` : ''}</p>`;
      }).join('')}` : ''}
      ${r.attempts.map((a,i)=>{
        const s=a.loopSample;
        return (a.decisionBook || a.executionBook ? `<p>第${i+1}次决策：${origin(a.decisionBook,a.decisionUs)}；执行检查：${origin(a.executionBook,a.atUs)}</p>` : '') +
          (a.barEndUs ? `<p>第${i+1}次决策采用的K线收盘 ${time(a.barEndUs,true)} · 收到 ${a.barReceivedUs ? time(a.barReceivedUs,true) : '未知'}</p>` : '') +
          (a.plannedDelayMs != null ? `<p>第${i+1}次计划 ${unit(a.plannedDelayMs,'ms')} · 超计划 ${unit(a.schedulerLatenessMs,'ms')} · 盘口接收年龄 ${unit(a.receivedAgeMs,'ms')}${a.sourceAgeMs > 2000 || a.receivedAgeMs > 2000 ? ' · 盘口已超过2秒' : ''}</p>` : '') +
          (s ? `<p>上轮采样间隔 ${unit(s.intervalMs,'ms')} · 行情与诊断 ${unit(s.snapshotMs,'ms')} · 原81计算 ${unit(s.inventoryMs,'ms')} · 其余批次 ${unit(s.batchesMs,'ms')}（账本累计可重叠 ${unit(s.journalMs,'ms')}）${cost(s)}· 指标保存等 ${unit(s.checkpointMs,'ms')}</p>` : '');
      }).join('')}
      ${attempts.length ? table(['尝试 / 决策时间','决策卖一 / 限价','执行时限价内深度','盘口年龄 / 执行延迟','本机时差','结果'],attempts) : '<p>没有已保存的下单尝试。</p>'}`;
  }
  function continuityMarkup(c) {
    if (!c) return '';
    const causes = c.causes || {};
    const evidence = c.evidence || {};
    const reasonRows = Object.entries(c.reasonCounts || {}).map(([reason, count]) => `<li>${esc(reason)} ${unit(count,'场')}</li>`).join('');
    const fillText = `${unit(c.filledMarkets,'场')}，相邻成交 ${unit(c.adjacentFillPairs,'对')}，最长连续 ${unit(c.longestConsecutiveRun,'场')}`;
    const gapText = `${unit(c.skippedMarkets,'场')}（已有该账户记录 ${unit(c.knownSkippedMarkets,'场')}，缺少证据 ${unit(c.missingEvidenceMarkets,'场')}）`;
    return `<details class="paper-continuity" data-entry-fold="continuity" open>
      <summary>连续性分析（只读，不改变当前策略规则）</summary>
      <p class="candidate-note">按当前日期和账户的所有已加载记录计算，不受下方状态、原因和分页筛选影响。</p>
      <p><strong>实际成交连续性</strong>　${fillText} · 方向/机会证据 ${unit(c.signalMarkets,'场')} · 跨跳场后仍沿用高档 ${unit(c.carriedLevelAfterGap,'次')}</p>
      <p><strong>成交之间的跳场</strong>　${unit(c.gappedFillPairs,'段')} 段，共跳过 ${gapText}。这里的“连续”按相邻五分钟市场计算，不是倍投档位连续。</p>
      <p><strong>已有证据的原因</strong>　盘口明确拦截 ${unit(causes.book,'场')} · 策略条件未达标 ${unit(causes.strategy,'场')} · 账户/结算等待 ${unit(causes.account,'场')} · 行情/指标/时钟 ${unit(causes.feed,'场')} · 已尝试未成交 ${unit(causes.execution,'场')} · 无法判定 ${unit(causes.unknown,'场')}</p>
      ${reasonRows ? `<p>代表性原因（只列已保存证据）</p><ul>${reasonRows}</ul>` : ''}
      <p class="candidate-note">直接证据 ${unit(evidence.direct,'场')}；历史代表性检查 ${unit(evidence.historical,'场')}；不完整 ${unit(evidence.incomplete,'场')}；没有该账户记录 ${unit(evidence.missing,'场')}。${esc(c.note || '')}</p>
    </details>`;
  }

  function markup(data) {
    const c = data.counts || {}, fill=c.filled||0, missed=c.unfilled||0;
    const h = data.health || {};
    const warning = h.complete===false || h.invalid || h.dropped || h.errors ? '<p class="paper-detail-error">诊断有缺口，部分场次可能缺少记录。</p>' : '';
    if (!data.items.length && !Object.keys(c).length) {
      return warning + '<p>本机此账户在所选时段没有可用的入场记录。请核对北京时间、策略批次和金额模式。未启用诊断或采集中断也会缺记录，不能据此判断没有信号。</p>';
    }
    const breakdown = Object.entries(data.breakdown || {}).map(([k,v])=>`<tr><td>${esc(groups[k]||k)}</td><td>${v.total}</td><td>${v.known}</td><td>${v.wins}</td><td>${rate(v.wins,v.known)}</td></tr>`);
    return warning + `<p>所选时段 · 已成交 ${fill} 场　有机会未成交 ${missed} 场　成交率 ${rate(fill,fill+missed)}　数据异常 ${c.anomaly||0} 场　无法判定 ${c.unknown||0} 场</p>
      ${continuityMarkup(data.continuity)}
      ${breakdown.length ? `<details data-entry-fold="breakdown"><summary>按主要原因看方向正确率</summary>${table(['成交或未成交原因','场次','已有结果','方向正确','正确率'],breakdown)}<p>每场只计一次，重试成功归入成交。未成交只比较方向，不计收益或连亏。状态和原因筛选只影响下方明细。</p></details>` : ''}
      ${data.items.length ? data.items.map(r=>`<details class="entry-event" data-entry-fold="market:${esc(r.startUs)}"><summary><strong>${time(r.startUs)}　${esc(states[r.status])}</strong><span>${esc(r.side)} · ${unit(r.budget,'U')} · 尝试 ${r.attempts.length} 次</span><span>${esc(r.reason)}${r.stages ? ` · 达标 ${unit(r.stages.directions.UP + r.stages.directions.DOWN)} 次 · 缺 ${unit(r.stages.missing)} 秒` : ''}</span><span>${r.won==null?'—':r.won?'方向正确':'方向错误'}</span></summary>${detail(r)}</details>`).join('') : '<p>未找到匹配记录。可选择「全部场次」查看普通检查。升级前或采集中断的场次可能无法判定。</p>'}`;
  }
  root.PaperEntries = {mount, markup, paperViewVersion: 1, ready: typeof document === 'undefined'};
  if (typeof module !== 'undefined') module.exports = root.PaperEntries;
  if (typeof document === 'undefined') return;
  const active = new WeakMap();
  async function load(node, page=1) {
    active.get(node)?.abort();
    const controller = new AbortController(); active.set(node,controller);
    const timer = setTimeout(()=>controller.abort(),15000);
    const get = selector => node.querySelector(selector), msg = get('[data-message]');
    const form = get('form'), date = get('[name=date]'), jump = get('[data-jump]'), results = get('[data-results]');
    const params = new URLSearchParams(new FormData(form));
    // Only fill untouched defaults. A native date editor can still report an
    // empty value while the user is entering the first part of the date.
    let dateEdited = false, pageEdited = false;
    function edited(event) {
      if (event.target === date) dateEdited = true;
      if (event.target === jump) pageEdited = true;
    }
    node.addEventListener('input', edited);
    params.set('source', node.dataset.source); params.set('account', node.dataset.account); params.set('page',page);
    msg.textContent = '正在读取本机记录…';
    results.hidden = true; get('[data-count]').textContent = '';
    try {
      const response = await fetch(`/api/paper-entries?${params}`, {cache:'no-store',signal:controller.signal});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      if (active.get(node)!==controller || !node.open || !node.isConnected) return;
      if (!dateEdited && !params.get('date') && !date.value && document.activeElement !== date) date.value = data.date;
      const opened = new Set([...results.querySelectorAll('[data-entry-fold][open]')].map(d => d.dataset.entryFold));
      results.innerHTML = markup(data);
      results.querySelectorAll('[data-entry-fold]').forEach(d => { if (opened.has(d.dataset.entryFold)) d.open = true; });
      results.hidden = false;
      get('[data-count]').textContent = `第 ${data.page} / ${data.totalPages} 页 · 共 ${data.total} 场`;
      node.dataset.page = data.page;
      if (!pageEdited && document.activeElement !== jump) jump.value = data.page;
      jump.max = data.totalPages;
      get('[data-move=prev]').disabled = data.page <= 1;
      get('[data-move=next]').disabled = data.page >= data.totalPages;
      const changed = [...new FormData(form)].some(([key, value]) => value !== (key === 'date' ? data.date : params.get(key)));
      msg.textContent = changed ? `下方为上次查询的结果（${data.date}）。筛选已修改，请点「查询 / 刷新」应用。` : '';
    } catch (e) {
      if (active.get(node)===controller && node.open) msg.textContent = `本机记录读取失败：${e.name === 'AbortError' ? '请求超时' : e.message}。请点「查询 / 刷新」重试。`;
    } finally { clearTimeout(timer); node.removeEventListener('input', edited); }
  }
  document.addEventListener('toggle', e=>{
    const node=e.target;
    if (!node.matches?.('[data-paper-entries]')) return;
    if (node.open) load(node); else active.get(node)?.abort();
  },true);
  document.addEventListener('submit', e=>{
    const node=e.target.closest('[data-paper-entries]');
    if (node) { e.preventDefault(); load(node); }
  });
  document.addEventListener('click', e=>{
    const button=e.target.closest?.('[data-paper-entries] [data-move]');
    if (!button) return;
    const node=button.closest('[data-paper-entries]'), move=button.dataset.move;
    const page=move==='go' ? Math.trunc(Number(node.querySelector('[data-jump]').value)) : Number(node.dataset.page)+(move==='prev'?-1:1);
    load(node, Math.max(1,page||1));
  });
  root.PaperEntries.ready = true;
})(globalThis);
