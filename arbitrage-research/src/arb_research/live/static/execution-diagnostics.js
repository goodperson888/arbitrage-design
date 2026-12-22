"use strict";

/* Explicit, cancellable reads of the separate execution index; no trading controls. */
((root) => {
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const finite = (v) => (typeof v === 'number' || typeof v === 'string' && v.trim() !== '') && Number.isFinite(Number(v));
  const num = (v, d = 4) => finite(v) ? Number(v).toLocaleString("zh-CN", { maximumFractionDigits: d }) : "—";
  const stamp = (v) => finite(v) && Number(v) > 0 ? new Date(Number(v) / 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "—";
  const status = { attempt: "订单意图", encoded: "已编码 / 待结果", no_fill: "明确未成交", filled: "已成交", unknown: "待核实，不能算零成交", abandoned: "本地放弃" };
  status.venue_rejected = '平台拒绝';
  const basis = { simulated_fill: "纸上模拟成交时点", exchange_execution: "有来源的交易所成交时点", confirmation_observed: "本机首次确认观察时点", matched_observed: "本机首次观察到撮合时点" };
  const shadowStatus = { unknown: '证据不足', insufficient_depth: '当时记录深度不足', would_fill_snapshot: '当时记录盘口可足额承接' };
  const reason = { book_missing: '缺少盘口', sampling_gap: '错过采样窗口', market_ended: '市场已结束', clock_unsynced_at_entry: '入场时未可靠校时', clock_unsynced_at_sample: '采样时未可靠校时', timestamps_missing: '盘口时间缺失', stale_or_future: '盘口陈旧或时间在未来', two_sided_book_missing: '缺少双边报价', crossed_book: '买卖报价交叉', bid_stale_or_missing: '买盘陈旧或缺少时间', process_restarted: '进程中断未采到', sampler_capacity: '采样队列容量不足', invalid_levels: '无效盘口档位' };
  reason.clock_generation_changed = '校时基准已变化';
  function mount(source, account, target = "paper") {
    const key = `${target}:${source}:${account}`;
    return `<details class="panel execution-diagnostics" data-persist-key="execution:${esc(key)}" data-execution-diagnostics data-diagnostic-target="${esc(target)}" data-diagnostic-source="${esc(source)}" data-diagnostic-account="${esc(account)}">
      <summary>执行质量 · 成交筛选与买入后走势</summary>
      <p class="candidate-note">按需读取独立诊断索引。从升级启用后开始积累，不补造历史成交证据；不参与开仓或倍投决策。</p>
      <div data-execution-content role="region" aria-label="执行质量统计"></div><p data-execution-status role="status" aria-live="polite">展开后读取诊断…</p>
      <div class="research-pagination paper-pagination"><button type="button" data-execution-action="prev">上一页</button><span data-execution-page>第1页</span><button type="button" data-execution-action="next">下一页</button><label>跳到页<input data-execution-jump type="number" min="1" value="1" aria-label="执行诊断跳转页数"></label><button type="button" data-execution-action="go">跳转</button><button type="button" data-execution-action="refresh">刷新诊断</button></div></details>`;
  }
  function table(headers, rows, empty = "尚无对应证据") {
    return `<div class="table-scroll" tabindex="0"><table class="candidate-table"><thead><tr>${headers.map((v) => `<th scope="col">${esc(v)}</th>`).join("")}</tr></thead><tbody>${rows.length ? rows.join("") : `<tr><td colspan="${headers.length}">${esc(empty)}</td></tr>`}</tbody></table></div>`;
  }
  const rate = (wins, n) => Number(n) > 0 ? `${num(Number(wins) / Number(n) * 100, 1)}%（${num(wins, 0)}/${num(n, 0)}）` : "—（尚无已结算样本）";
  function study(g) {
    if(g.mode!=='paper') return '';
    const groups = g.entryStudy || {};
    const rows = field => Object.entries(groups[field] || {}).sort(([a],[b])=>field==='level'?Number(a)-Number(b):a.localeCompare(b)).map(([key,v])=>
      `<tr><td>${field==='level'?esc(key)+'U':field.slice(4)+'秒 · '+esc(key)}</td><td>${num(v.opportunities,0)}</td><td>${num(v.submittedOpportunities,0)}</td><td>${rate(v.filledOpportunities,v.opportunities)}</td><td>${rate(v.filledWins,v.filledSettled)}</td><td>${rate(v.unfilledSignalWins,v.unfilledSettled)}</td><td>${num(v.netPnl,3)}</td></tr>`);
    const headers=['分组','机会','进入执行阶段','成交 / 机会','成交后胜率','未成交信号胜率','已结算净收益 U'];
    const depth=Object.entries(groups.level||{}).sort(([a],[b])=>Number(a)-Number(b)).map(([k,v])=>`<tr><td>${esc(k)}U</td><td>${num(v.hasIntent,0)}</td><td>${num(v.resizeRejected,0)}</td><td>${num(v.executionShallow,0)}</td><td>${v.waitCount?num(v.waitUs/1000/v.waitCount,1):'—'}</td></tr>`);
    return `<details><summary>各档承接与未成交结果 · 1U 起投</summary>${table(headers,rows('level'),'暂无升级后 11 档样本')}${depth.length?table(['名义档位','产生意图','放大预算被拒','执行时深度不足','首机会至成交均值 ms'],depth):''}<p>按首次记录的名义档位，仅统计实际到达的档位。只计明确记录的拒绝，一次机会可先失败再成交，列间不可相加。未成交不等于深度不足。</p></details>
      <details><summary>0.30–0.50 入场前走势 · 首机会</summary>${table(headers,['move1','move3','move5'].flatMap(rows),'暂无升级后可归因记录')}<p>按买入侧卖一与 1 / 3 / 5 秒前比较。区间内小幅 &lt;0.03，中幅 0.03 至不足 0.05，大幅 ≥0.05。每个窗口各计一次，不能跨窗口相加。仅作观察，未控制价格、方向与时间。</p></details>`;
  }
  function groupMarkup(g) {
    const c = g.counts || {}, mode = { paper: "纸上模拟", live: "真实下单", observe: "V2观察模式" }[g.mode] || g.mode;
    const strata = Object.entries(g.strata || {}).map(([key, cell]) => {
      const [side, price, remaining] = key.split("|");
      return `<tr><td>${esc(side)}</td><td>${esc(price)}分</td><td>${esc(remaining)}秒</td><td>${rate(cell.filledWins, cell.filledSettled)}</td><td>${rate(cell.unfilledSignalWins, cell.unfilledSettled)}</td></tr>`;
    });
    const marks = Object.entries(g.markouts || {}).map(([key, m]) => {
      const [seconds, timeBasis] = key.split("|");
      return `<tr><td>${esc(seconds)}秒</td><td>${esc(basis[timeBasis] || timeBasis)}</td><td>${num(m.observed, 0)} / ${num(m.missing, 0)}</td><td>${Number(m.midChangeSamples) > 0 ? num(Number(m.midChangeSum) / Number(m.midChangeSamples)) : "—"}</td><td>${rate(m.negative, m.midChangeSamples)}</td></tr>`;
    });
    const stages = table(["独立机会", "模拟编码 / 本机发送边界", "曾拒绝", "曾明确未成交", "最终有成交"],
      [`<tr>${[c.opportunities, c.submittedOpportunities, c.checkRejectedOpportunities, c.noFillOpportunities, c.filledOpportunities].map((v) => `<td>${num(v, 0)}</td>`).join("")}</tr>`]);
    const moneySamples = Number(c.unitPnlSamples) || 0;
    return `<section aria-label="${esc(mode)}执行质量"><h4>${esc(mode)} · ${esc(g.strategyId)}</h4>
      <p class="candidate-note">记录范围 ${stamp(g.firstUs)} 至 ${stamp(g.lastUs)}（北京时间）；同账户不同规则指纹分开统计。</p>${stages}
      <p class="candidate-note">一次机会可经过多个阶段，列数不能相加。重试增加尝试次数，不增加同账户、同场、同方向的机会数。旧策略只覆盖已有首机会/订单事件；不代表所有理论信号。本机发送边界不证明平台已收到订单。</p>
      <p>已结算成交净收益 ${moneySamples > 0 ? num(c.netPnl) : '—'}U；平均每份净收益 ${moneySamples > 0 ? num(Number(c.unitPnl) / moneySamples) : '—'}（${num(c.unitPnlSamples, 0)}笔等权）。未成交只统计信号结果，不虚构利润。</p>
      ${study(g)}<details><summary>同方向、相近入场价与剩余时间的分组对照</summary>${table(["方向", "首机会卖一分桶", "首机会剩余时间", "成交后的结算胜率", "未成交信号结果"], strata)}<p class="candidate-note">这是相关性对照，样本少或环境不同不能据此认定逆向选择。</p></details>
      <details><summary>买入后1 / 3 / 5 / 10秒的走势</summary>${table(["观察间隔", "起算依据", "可观察 / 缺失", "中间价平均变化", "中间价下行占比"], marks)}<p class="candidate-note">中间价变化从入场时中间价起算，避免把点差直接算成逆向选择。缺失、陈旧、校时无效或已收盘均不补成0；观察时点不能代替交易所成交时点。</p></details></section>`;
  }
  function itemMarkup(item) {
    const points = (item.markouts || []).map((p) => `<tr><td>${num(p.horizonSeconds, 0)}秒</td><td>${stamp(p.sampledUs)}</td><td>${p.status === "observed" ? "有报价" : esc((p.flags || []).map((v) => reason[v] || v).join('；') || "无法判断")}</td><td>${num(p.midChange)}</td><td>${num(p.midMinusVwap)}</td><td>${num(p.exitVwap)}</td><td>${num(p.grossExitPnl)}</td></tr>`);
    const outcome = item.outcome || {};
    if (item.move1 || item.venueRate!=null) points.unshift(`<tr><td colspan="7">决策前 1 / 3 / 5 秒：${[1,3,5].map(s=>esc(item['move'+s]||'缺测')).join(' / ')}${item.venueRate!=null?` · 同场参数 ${esc(item.venueRate)} / 指数 ${esc(item.venueExponent)} · 记账费 ${num(item.fee,6)}U${item.venueFeeEstimate!=null?` · 同份数按市场参数估计 ${num(item.venueFeeEstimate,6)}U（未逐笔取整）`:''}`:''}</td></tr>`);
    return `<details><summary>${stamp(item.decisionUs)} · ${esc(item.side)} · ${esc(status[item.status] || item.status)} · VWAP ${num(item.vwap)}</summary><p>市场 ${esc(item.marketId)} · 预算 ${num(item.budget)}U · 原记录档位 ${num(item.step, 0)} · ${esc(item.reason || "无拒绝原因")}</p><p>起算依据：${esc(basis[item.timeBasis] || "尚无成交锚点")}；实际模拟延迟 ${num(item.actualDelayMs, 1)}ms。${outcome.won == null ? "等待官方结果" : `本方向最终${outcome.won ? "胜" : "负"}`}。${item.status === "filled" ? `每份净收益 ${num(outcome.unitPnl)}` : "未成交不计交易收益"}</p>${item.shadowStatus ? `<p>同源发送快照估算：${esc(shadowStatus[item.shadowStatus] || item.shadowStatus)} · VWAP ${num(item.shadowVwap)} · 编码份额 ${num(item.shadowQuantity)} · 含费成本 ${num(item.shadowCost)}U；确认成交份额 ${num(item.quantity)} · 含费成本 ${num(item.cost)}U。${finite(item.vwap) && finite(item.shadowVwap) ? `实际VWAP减快照估算 ${num(Number(item.vwap)-Number(item.shadowVwap))}。` : ''}只反映本机当时盘口，不保证交易所成交。</p>` : ""}${table(["间隔", "实际取样时间", "证据", "中间价变化", "中间价减买价", "足额可卖均价", "退出毛收益U"], points, "尚无买入后的取样")}<p class="candidate-note">退出毛收益含原买入成本，未扣卖出手续费；买盘不足不按买一价假设整仓可卖。确认份额变化时，各时点按其当时已确认的份额估算。</p></details>`;
  }
  function markup(data = {}) {
    const h = data.runtimeHealth || data.health || {};
    if (data.status === "not_started") return `${h.complete === false ? `<p class="paper-detail-error" role="alert">诊断不完整：${esc(h.error || '诊断索引暂不可用')}</p>` : ''}<p>尚未启用或尚未生成这部分执行诊断。旧版数据没有这项证据，不能按0损耗或无逆向选择解释。</p>`;
    const incomplete = h.complete === false || Number(h.dropped) > 0 || Number(h.errors) > 0 || Number(h.invalid) > 0;
    return `${incomplete ? `<p class="paper-detail-error" role="alert">诊断不完整：队列丢弃 ${num(h.dropped, 0)}，错误 ${num(h.errors, 0)}，无效事件 ${num(h.invalid, 0)}，乱序帧 ${num(h.outOfOrderSnapshots, 0)}。${esc(h.error || "请结合覆盖范围查看")}</p>` : ""}${(data.groups || []).map(groupMarkup).join("") || '<p>此账户尚无升级后被识别的机会。原有收益仍以原账本为准。</p>'}<h4>尝试明细 · 共${num(data.total, 0)}次（含订单意图）</h4>${(data.items || []).map(itemMarkup).join("")}`;
  }
  root.ExecutionDiagnostics = { mount, markup, finite, groupMarkup, itemMarkup, paperViewVersion: 1, ready: typeof document === 'undefined' };
  if (typeof module !== "undefined") module.exports = root.ExecutionDiagnostics;
  if (typeof document === "undefined") return;
  const states = new WeakMap();
  async function load(node, page = 1) {
    const previous = states.get(node); previous?.controller.abort();
    const controller = new AbortController(), state = { controller, page, pages: previous?.pages || 1 };
    states.set(node, state);
    const message = node.querySelector('[data-execution-status]'), content = node.querySelector('[data-execution-content]');
    node.setAttribute('aria-busy', 'true'); message.textContent = '正在读取执行诊断索引…';
    node.querySelectorAll('button').forEach((button) => { button.disabled = true; });
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const query = new URLSearchParams({ target: node.dataset.diagnosticTarget, source: node.dataset.diagnosticSource, account: node.dataset.diagnosticAccount, page });
      const response = await fetch(`/api/execution-diagnostics?${query}`, { cache: 'no-store', credentials: 'same-origin', signal: controller.signal });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      if (states.get(node) !== state || !node.isConnected || !node.open) return;
      content.innerHTML = markup(data); state.page = data.page || 1; state.pages = data.totalPages || 1;
      node.querySelector('[data-execution-page]').textContent = `第${state.page} / ${state.pages}页`;
      node.querySelector('[data-execution-jump]').value = state.page;
      node.querySelector('[data-execution-jump]').max = state.pages;
      message.textContent = data.status === 'not_started' ? '可点击「刷新诊断」检查新记录。' : '已读取已保存证据。可点击刷新查看后续新增记录，不扫描旧交易账本。';
    } catch (error) {
      if (states.get(node) === state && node.isConnected && node.open) message.textContent = error.name === 'AbortError' ? '读取已取消或超时，可点击刷新重试。' : `读取失败：${error.message}`;
    } finally {
      clearTimeout(timer);
      if (states.get(node) === state) {
        node.removeAttribute('aria-busy'); node.querySelectorAll('button').forEach((button) => { button.disabled = false; });
        node.querySelector('[data-execution-action="prev"]').disabled = state.page <= 1;
        node.querySelector('[data-execution-action="next"]').disabled = state.page >= state.pages;
      }
    }
  }
  document.addEventListener('toggle', (event) => {
    if (!event.target.matches?.('details[data-execution-diagnostics]')) return;
    if (event.target.open) load(event.target); else states.get(event.target)?.controller.abort();
  }, true);
  document.addEventListener('click', (event) => {
    const button = event.target.closest?.('[data-execution-action]');
    if (!button) return;
    const node = button.closest('[data-execution-diagnostics]'), state = states.get(node) || { page: 1, pages: 1 };
    const action = button.dataset.executionAction;
    const page = action === 'prev' ? state.page-1 : action === 'next' ? state.page+1 : action === 'go' ? Math.trunc(Number(node.querySelector('[data-execution-jump]').value)) : state.page;
    load(node, Math.max(1, Math.min(state.pages, page || 1)));
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && event.target.matches?.('[data-execution-jump]')) event.target.closest('[data-execution-diagnostics]').querySelector('[data-execution-action="go"]').click();
  });
  root.ExecutionDiagnostics.ready = true;
})(typeof globalThis !== "undefined" ? globalThis : window);
