"use strict";

/* Shared paper research controls. All dates are rendered in Asia/Shanghai.
   This module never writes to the original paper ledgers. */
((root) => {
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const num = (v, d = 2) => v == null || !Number.isFinite(Number(v)) ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: d });
  const money = (v) => v == null ? "—" : `${Number(v) >= 0 ? "+" : ""}${num(v, 3)}U`;
  const stamp = (us) => Number(us) > 0 ? new Date(Number(us) / 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "—";
  const pct = (v) => v == null ? "—" : `${num(v, 3)}%`;
  const finite = (v, fallback = 0) => Number.isFinite(Number(v)) ? Number(v) : fallback;

  function accountMetrics(a, generatedAtUs) {
    const capital = finite(a.initialCapital ?? a.capital, a.sizing === "fixed" && a.source === "legacy" ? 100 : 2047);
    const start = a.enabledAtUs || a.startedUs;
    const failures = a.sizing === "fixed" ? null : finite(a.failures ?? a.capLossCycles);
    return { ...a, initialCapital: capital, settledTrades: finite(a.settledTrades, finite(a.wins) + finite(a.losses)),
      roiPct: a.roiPct ?? (capital ? finite(a.pnl) / capital * 100 : null),
      maxDrawdown: finite(a.maxDrawdown), maxDrawdownPct: a.maxDrawdownPct ?? (capital ? finite(a.maxDrawdown) / capital * 100 : null),
      observationDays: a.observationSpanDays ?? a.observationDays ?? (start && generatedAtUs ? Math.max(0, generatedAtUs - start) / 86400000000 : null),
      failures, balanceStatus: a.balanceStatus || (a.failureStopped ? "failure_stopped" : a.stopped ? finite(a.cash) <= 0 ? "depleted" : "insufficient_balance" : failures > 0 ? "historical_failure" : "active"),
      maxLossStreak: finite(a.maxLossStreak), batchId: a.batchId || (a.source === "legacy" ? "existing-legacy" : "existing-inventory") };
  }

  function matchesFilters(row, filters) {
    return filters.every(({ field, op, value }) => {
      const actual = row[field];
      if (actual == null) return false;
      if (op === "eq") return String(actual) === String(value);
      if (op === "gte") return Number(actual) >= Number(value);
      if (op === "lte") return Number(actual) <= Number(value);
      return false;
    });
  }

  function paginate(rows, page = 1, pageSize = 30) {
    pageSize = [30, 50, 100].includes(Number(pageSize)) ? Number(pageSize) : 30;
    const total = rows.length, totalPages = Math.max(1, Math.ceil(total / pageSize));
    page = Math.max(1, Math.min(totalPages, Math.trunc(Number(page)) || 1));
    return { rows: rows.slice((page - 1) * pageSize, page * pageSize), page, pageSize, total, totalPages };
  }

  function filterMarkup(prefix) {
    const input = (id, label, step = "any") => `<label>${label}<input id="${prefix}-${id}" data-paper-filter type="number" min="0" step="${step}" inputmode="decimal" placeholder="不限"></label>`;
    return `<details class="paper-filters panel" open><summary>筛选账户 · 所有条件同时满足</summary><div class="paper-filter-grid">
      <label>最大回撤上限<div class="paper-input-pair"><input id="${prefix}-drawdown" data-paper-filter type="number" min="0" step="any" placeholder="不限" aria-label="最大回撤上限"><select id="${prefix}-drawdown-unit" data-paper-filter aria-label="回撤单位"><option value="maxDrawdown">U</option><option value="maxDrawdownPct">本金 %</option></select></div></label>
      <label>本金收益率至少 %<input id="${prefix}-roi" data-paper-filter type="number" step="any" placeholder="不限"></label>
      ${input("samples", "最少已结算样本", "1")}${input("days", "观察跨度至少（天，含中断）")}
      <label>11档失败轮<select id="${prefix}-failures" data-paper-filter><option value="none">无失败（默认）</option><option value="all">全部，含失败</option><option value="has">有失败</option></select></label>
      <label>账户状态<select id="${prefix}-balance" data-paper-filter><option value="active">观察中（默认）</option><option value="all">全部状态</option><option value="historical_failure">旧账曾失败仍观察</option><option value="failure_stopped">11档失败停止</option><option value="insufficient_balance">余额不足停止</option><option value="depleted">余额耗尽</option></select></label>
      ${input("streak", prefix === "combination" ? "单腿最大连亏 ≤" : "最长连亏上限", "1")}
      <label ${prefix === 'inventory' ? 'hidden' : ''}>观察批次<select id="${prefix}-batch" data-paper-filter><option value="">全部批次</option></select></label>
      <button type="button" data-paper-reset="${prefix}">清空条件 · 查看全部</button>
      </div><p id="${prefix}-filter-status" class="candidate-note" role="status">默认观察中、无11档失败；可随时查看全部。固定1U没有11档失败概念。</p></details>`;
  }

  function readFilters(prefix, fixed = false) {
    const get = (id) => document.getElementById(`${prefix}-${id}`);
    const filters = [];
    const addNumber = (id, field, op) => { const raw = get(id).value.trim(); if (raw !== "" && Number.isFinite(Number(raw))) filters.push({ field, op, value: Number(raw) }); };
    addNumber("drawdown", get("drawdown-unit").value, "lte");
    addNumber("roi", "roiPct", "gte"); addNumber("samples", "settledTrades", "gte");
    addNumber("days", "observationDays", "gte"); addNumber("streak", "maxLossStreak", "lte");
    if (!fixed && get("failures").value !== "all") filters.push({ field: "failures", op: get("failures").value === "has" ? "gte" : "eq", value: get("failures").value === "has" ? 1 : 0 });
    if (get("balance").value !== "all") filters.push({ field: "balanceStatus", op: "eq", value: get("balance").value });
    if (prefix !== 'inventory' && get("batch").value) filters.push({ field: "batchId", op: "eq", value: get("batch").value });
    return filters;
  }

  function bindFilters(prefix, onChange) {
    const container = document.getElementById(`${prefix}-filters`);
    container.innerHTML = filterMarkup(prefix);
    let timer;
    container.addEventListener("input", (event) => {
      if (!event.target.matches("input[data-paper-filter]")) return;
      clearTimeout(timer); timer = setTimeout(onChange, 160);
    });
    container.addEventListener("change", (event) => { if (event.target.matches("select[data-paper-filter]")) onChange(); });
    container.querySelector("[data-paper-reset]").addEventListener("click", () => {
      container.querySelectorAll("input").forEach((input) => { input.value = ""; });
      for (const id of ["failures", "balance"]) document.getElementById(`${prefix}-${id}`).value = "all";
      document.getElementById(`${prefix}-batch`).value = "";
      if (prefix === 'inventory') document.getElementById('inventory-search').value = '';
      onChange('reset');
    });
  }

  function batchDisplayLabel(id, index = 0, name = "") {
    if (/[\u4e00-\u9fff]/.test(String(name))) return String(name);
    if (["inventory", "existing-inventory"].includes(id)) return "原候选81条 · 旧账本";
    if (["legacy", "existing-legacy"].includes(id)) return "原6条候选 · 旧账本";
    const newMethods = String(id || "").match(/^new-methods-\d{8}-d(300|1000)$/);
    if (newMethods) return `新方法首批 · ${newMethods[1] === "1000" ? "1秒" : "300毫秒"}`;
    return /[\u4e00-\u9fff]/.test(String(id)) ? String(id) : `新增观察批次（第${index + 1}批）`;
  }

  function updateFilterContext(prefix, rows, fixed, principal = false) {
    const failure = document.getElementById(`${prefix}-failures`);
    failure.disabled = fixed;
    failure.title = fixed ? "固定1U没有11档失败概念；最长连亏仍可筛选" : "失败账户保留在完整账本中";
    const balance = document.getElementById(`${prefix}-balance`);
    for (const option of balance.options) option.disabled = fixed && ["historical_failure", "failure_stopped"].includes(option.value);
    if (fixed && ["historical_failure", "failure_stopped"].includes(balance.value)) balance.value = "all";
    const batch = document.getElementById(`${prefix}-batch`), chosen = batch.value;
    const batches = [...new Set(rows.map((a) => a.batchId).filter(Boolean))].sort();
    const names = new Map(rows.filter((row) => row.batchId && row.batchLabel).map((row) => [row.batchId, row.batchLabel]));
    const key = JSON.stringify(batches.map((id) => [id, names.get(id)]));
    if (batch.dataset.options !== key) {
      batch.innerHTML = '<option value="">全部批次</option>' + batches.map((v, index) => `<option value="${esc(v)}">${esc(batchDisplayLabel(v, index, names.get(v)))}</option>`).join("");
      batch.value = batches.includes(chosen) ? chosen : ""; batch.dataset.options = key;
    }
    const excluded = rows.filter((a) => finite(a.failures) > 0).length;
    document.getElementById(`${prefix}-filter-status`).textContent = fixed
      ? `固定1U：${principal ? "每笔本金1U，手续费另计" : "每笔预算1U"}，没有11档失败概念；回撤和最长连亏照常统计。筛选覆盖完整当前来源账户。`
      : `当前来源共有${rows.length}本账户，其中${excluded}本有11档失败记录。默认隐藏失败和停止账户；“清空条件 · 查看全部”可恢复全部样本。筛选覆盖完整列表。`;
  }

  function pagerMarkup(prefix) {
    return `<div class="research-pagination paper-pagination"><span id="${prefix}-page-label" aria-live="polite"></span><label>每页<select id="${prefix}-page-size" aria-label="每页条数"><option>30</option><option>50</option><option>100</option></select></label><button id="${prefix}-prev" type="button">上一页</button><button id="${prefix}-next" type="button">下一页</button><label>跳至<input id="${prefix}-jump" type="number" min="1" value="1" inputmode="numeric" aria-label="跳转页码"></label><button id="${prefix}-go" type="button">跳页</button></div>`;
  }

  function bindPager(prefix, onChange) {
    let page = 1, totalPages = 1;
    const get = (id) => document.getElementById(`${prefix}-${id}`);
    const change = (next) => { page = Math.max(1, Math.min(totalPages, Math.trunc(Number(next)) || 1)); onChange(page, Number(get("page-size").value)); };
    get("prev").addEventListener("click", () => change(page - 1));
    get("next").addEventListener("click", () => change(page + 1));
    get("go").addEventListener("click", () => change(get("jump").value));
    get("jump").addEventListener("keydown", (event) => { if (event.key === "Enter") change(event.target.value); });
    get("page-size").addEventListener("change", () => change(1));
    return (data) => {
      page = data.page; totalPages = Math.max(1, data.totalPages);
      get("page-label").textContent = `第 ${page} / ${totalPages} 页 · 共 ${num(data.total, 0)} 条`;
      get("prev").disabled = page <= 1; get("next").disabled = page >= totalPages;
      get("jump").max = totalPages;
      if (document.activeElement !== get("jump")) get("jump").value = page;
    };
  }

  // Moving a focused control through a detached template closes its native
  // picker even if the very same node is reinserted. Keep the matching panel
  // and its ancestor path connected; update siblings, including reordered rows.
  function patchAround(container, content, panel, slot) {
    const path = [];
    while (panel !== container) {
      if (!slot || panel.nodeName !== slot.nodeName || panel.id !== slot.id) return false;
      path.push([panel, slot]);
      panel = panel.parentNode;
      slot = slot.parentNode;
    }
    if (slot !== content) return false;
    for (const [current, next] of path) {
      const siblings = [...next.parentNode.childNodes], index = siblings.indexOf(next);
      while (current.previousSibling) current.previousSibling.remove();
      while (current.nextSibling) current.nextSibling.remove();
      current.before(...siblings.slice(0, index));
      current.after(...siblings.slice(index + 1));
    }
    return true;
  }

  // Measure immediately before a synchronous paint, never when the request
  // starts. Only compensate for an offscreen block above the reader, and only
  // for the displacement the browser's own scroll anchoring didn't absorb.
  function keepReadingPosition(node, edge = 'bottom') {
    if (!node?.isConnected || document.hidden || !root.scrollBy) return;
    const before = node.getBoundingClientRect();
    if (!before.height || before[edge] > 0) return;
    return () => {
      if (!node.isConnected) return;
      const after = node.getBoundingClientRect();
      const shift = Math.round(after[edge] - before[edge]);
      if (after.height && shift) root.scrollBy({ top: shift, behavior: 'instant' });
    };
  }

  function patch(container, markup) {
    if (container.dataset.markup === markup) return;
    const template = document.createElement("template"); template.innerHTML = markup;
    const active = document.activeElement;
    // An open but unfocused panel must not be patched around when the focused
    // element is a sibling: that would remove the sibling partway through.
    const panel = active?.closest?.('[data-paper-entries], [data-execution-diagnostics]')
      || (!container.contains(active) && container.querySelector('[data-paper-entries][open]'));
    let slot;
    // Keep the old row at its full height until the browser has removed its
    // focused button. Moving the account into the template first makes Chrome
    // lay out a shorter table on blur, pulling the scrollbar back every tick.
    const transfers = [];
    const opened = new Set([...container.querySelectorAll("details[data-fold][open]")].map((node) => node.dataset.fold));
    for (const selector of ["[data-persist-key]", "[data-chart-key]"]) {
      const attribute = selector.includes("persist") ? "data-persist-key" : "data-chart-key";
      const old = new Map([...container.querySelectorAll(selector)].map((node) => [node.getAttribute(attribute), node]));
      template.content.querySelectorAll(selector).forEach((placeholder) => {
        const node = old.get(placeholder.getAttribute(attribute));
        if (!node) return;
        if (node === panel) slot = placeholder;
        else {
          const marker = document.createComment('persist');
          placeholder.replaceWith(marker);
          transfers.push([marker, node]);
        }
      });
    }
    template.content.querySelectorAll("details[data-fold]").forEach((node) => { node.open = opened.has(node.dataset.fold); });
    if (!slot || !patchAround(container, template.content, panel, slot)) {
      if (slot) slot.replaceWith(panel);
      container.replaceChildren(template.content);
    }
    for (const [marker, node] of transfers) marker.replaceWith(node);
    container.dataset.markup = markup;
    for (const [key, record] of charts) if (!record.node.isConnected) { record.chart.dispose(); charts.delete(key); }
  }

  const charts = new Map();
  function releaseChart(key) {
    charts.get(key)?.chart.dispose();
    charts.delete(key);
  }
  function renderChart(node, key, points, options = {}) {
    if (!node) return;
    if (!root.echarts) {
      node.classList.add("paper-chart-unavailable");
      node.textContent = "图表资源缺失：本地 ECharts 5.6.0 未加载。数值摘要与账本表格仍可查看，请检查 /vendor/echarts-5.6.0.min.js。";
      return;
    }
    if (!points?.length) { node.textContent = "暂无已结算记录，曲线将在官方结算后出现。"; return; }
    node.classList.remove("paper-chart-unavailable");
    let record = charts.get(key);
    if (record && record.node !== node) { record.chart.dispose(); charts.delete(key); record = null; }
    if (!record) { node.textContent = ""; record = { node, chart: root.echarts.init(node, null, { renderer: "canvas" }) }; charts.set(key, record); }
    const chart = record.chart, previous = chart.getOption() || {};
    const style = getComputedStyle(document.documentElement), token = (name, fallback) => style.getPropertyValue(name).trim() || fallback;
    const colors = [token("--color-primary", "#62a5ff"), token("--color-accent", "#d8a8ff"), token("--color-success", "#54cfa0"), token("--color-danger", "#fb8181")];
    const text = token("--color-secondary-text", "#b0b8c5"), border = token("--color-border", "#3a4250");
    const at = (p) => Number(p.ts ?? p.atUs) / 1000;
    const pair = Boolean(options.pair), capital = finite(options.capital);
    let peak = 0;
    const drawdowns = points.map((p) => { const pnl = finite(pair ? p.combined : p.pnl ?? finite(p.equity) - capital); peak = Math.max(peak, pnl); return [at(p), p.drawdown ?? Math.max(0, peak - pnl)]; });
    const line = (name, keyName, color) => ({ name, type: "line", showSymbol: false, symbolSize: 5, animation: false, lineStyle: { width: 2, color }, itemStyle: { color }, data: points.map((p) => [at(p), finite(p[keyName])]) });
    const series = pair ? [line("A 累计收益", "a", colors[0]), line("B 累计收益", "b", colors[1]), line("组合累计收益", "combined", colors[2])]
      : [{ ...line("已结算净值", "equity", colors[0]), data: points.map((p) => [at(p), p.equity ?? capital + finite(p.pnl)]) }];
    series.push({ name: "回撤 U", type: "line", xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, animation: false, lineStyle: { width: 1.5, color: colors[3] }, areaStyle: { color: colors[3], opacity: 0.13 }, itemStyle: { color: colors[3] }, data: drawdowns });
    const axisLabel = (v) => new Date(v).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
    const zoom = previous.dataZoom?.[0] || {};
    chart.setOption({ animation: false, aria: { enabled: true }, color: colors, backgroundColor: "transparent",
      legend: { top: 0, textStyle: { color: text }, selected: previous.legend?.[0]?.selected || {} },
      tooltip: { trigger: "axis", confine: true, axisPointer: { type: "cross" }, formatter: (items) => `${esc(axisLabel(items[0]?.value?.[0]))} 北京时间<br>${items.map((item) => `${item.marker}${esc(item.seriesName)}：${num(item.value[1], 3)}U`).join("<br>")}` },
      axisPointer: { link: [{ xAxisIndex: "all" }] }, toolbox: { right: 12, top: 24, feature: { restore: { title: "重置视图" }, saveAsImage: { title: "保存曲线", name: "纸上账户曲线" } }, iconStyle: { borderColor: text } },
      grid: [{ left: 72, right: 26, top: 58, height: "47%" }, { left: 72, right: 26, top: "67%", height: "16%" }],
      xAxis: [0, 1].map((gridIndex) => ({ type: "time", gridIndex, axisLine: { lineStyle: { color: border } }, axisLabel: { show: gridIndex===1, color: text, formatter: axisLabel, hideOverlap: true }, splitLine: { show: false } })),
      yAxis: [{ type: "value", name: pair ? "累计收益 U" : "已结算净值 U", scale: true, nameTextStyle: { color: text }, axisLabel: { color: text }, splitLine: { lineStyle: { color: border } } }, { type: "value", name: "回撤 U", gridIndex: 1, inverse: true, min: 0, nameTextStyle: { color: text }, axisLabel: { color: text }, splitLine: { lineStyle: { color: border } } }],
      dataZoom: [{ type: "inside", xAxisIndex: [0, 1], start: zoom.start ?? 0, end: zoom.end ?? 100, filterMode: "none" }, { type: "slider", xAxisIndex: [0, 1], bottom: 0, height: 22, start: zoom.start ?? 0, end: zoom.end ?? 100, borderColor: border, textStyle: { color: text }, filterMode: "none" }], series
    }, { notMerge: false, lazyUpdate: true });
    chart.resize();
  }

  function summaryMarkup(metrics, fixed) {
    return `<dl class="paper-summary"><div><dt>已结算净收益</dt><dd>${money(metrics.pnl)}</dd></div><div><dt>本金收益率</dt><dd>${pct(metrics.roiPct ?? finite(metrics.returnRate) * 100)}</dd></div><div><dt>最大回撤 / 本金</dt><dd>${num(metrics.maxDrawdown, 3)}U / ${pct(metrics.maxDrawdownPct)}</dd></div><div><dt>已结算样本 / 观察跨度</dt><dd>${num(metrics.settledTrades, 0)} / ${num(metrics.observationSpanDays ?? metrics.observationDays, 2)}天</dd></div><div><dt>${esc(metrics.lossStreakLabel || "最长连亏")}</dt><dd>${num(metrics.maxLossStreak, 0)}笔</dd></div><div><dt>${fixed ? "固定预算" : "11档失败 / 状态"}</dt><dd>${fixed ? "1U · 失败轮不适用" : `${num(metrics.failures, 0)}轮 / ${esc({ active: "观察中", historical_failure: "旧账曾失败仍观察", insufficient_balance: "余额停止", depleted: "余额耗尽", failure_stopped: "失败停止" }[metrics.balanceStatus] || metrics.balanceStatus || "—")}`}</dd></div></dl>`;
  }

  function recentMarkup(events) {
    if (!events?.length) return '';
    const rows = events.slice(0, 5).map(e => `<tr><td>${stamp(e.atUs)}</td><td>${e.type === 'FILLED' ? '成交' : '结算'}</td><td>${esc(e.marketId)} · ${esc(e.side)}</td><td>${e.type === 'FILLED' ? `成本 ${num(e.cost, 3)}U` : `净收益 ${money(e.pnl)}`}</td></tr>`);
    return `<p class="candidate-note">近期成交与结算预览 · 仅显示最近记录中的本账户事件，同一订单可能有两条记录。</p>${table(['北京时间', '事件', '市场与方向', '金额'], rows, '')}`;
  }

  // These are independent, lazy views. A script failure must never masquerade
  // as an account with no records or prevent the other view from mounting.
  const inspections = [
    { key: 'PaperEntries', file: 'paper-entries.js', title: '入场与未成交记录', selector: '[data-paper-entries]' },
    { key: 'ExecutionDiagnostics', file: 'execution-diagnostics.js', title: '执行质量 · 成交筛选与买入后走势', selector: '[data-execution-diagnostics]' },
  ];
  const scriptErrors = new Map();
  function inspectionMount(tool, source, account) {
    const fail = reason => `<p class="paper-detail-error" role="status" data-tool-error="${tool.key}">${esc(tool.title)} · ${tool.file}：${esc(reason)}。这不代表没有记录，请刷新页面；仍未恢复请按 Ctrl+F5 并确认使用同一完整版本。</p>`;
    const api = root[tool.key];
    if (!api) return fail(scriptErrors.get(tool.file) || '脚本未加载或未成功执行');
    if (api.paperViewVersion !== 1 || typeof api.mount !== 'function') return fail('与账户详情的组件版本不匹配');
    if (!api.ready) return fail('脚本初始化未完成');
    try {
      const html = api.mount(source, account);
      return typeof html === 'string' && html.trim() ? html : fail('未生成查看入口');
    } catch (error) { return fail(`生成查看入口失败：${error.message || '未知错误'}`); }
  }

  // Check only on an existing visible-account status update. Never open a
  // panel, read the journal or start another poll to diagnose presentation.
  function checkInspections(node) {
    const hint = node.nextElementSibling;
    if (!hint?.hasAttribute('data-inspection-check') || !node.getClientRects().length) return;
    const parent = node.parentElement;
    const hidden = inspections.filter(tool => {
      if (parent.querySelector(`[data-tool-error="${tool.key}"]`)) return false;
      const summary = parent.querySelector(`${tool.selector} > summary`);
      return !summary?.getClientRects().length || getComputedStyle(summary).visibility === 'hidden';
    }).map(tool => tool.title).join('、');
    if (hint.dataset.problem !== hidden) {
      hint.dataset.problem = hidden;
      hint.hidden = !hidden;
      hint.textContent = hidden ? `${hidden} · 入口被隐藏或移除。请先刷新页面；仍未恢复可用无痕窗口检查扩展影响。` : '';
    }
  }

  function accountMount(source, a, events = []) {
    const key = `${source}:${a.id}`;
    const recent = events.filter(e => e.accountId === a.id && ['FILLED','SETTLED'].includes(e.type)).reverse();
    const snapshot = `<div class="paper-preview"><p class="candidate-note">当前账户快照 · 已结算 ${money(a.pnl)} · ${num(a.wins, 0)} 胜 ${num(a.losses, 0)} 负 · 最大回撤 ${num(a.maxDrawdown, 3)}U · 可用 ${num(a.cash, 3)}U</p><div class="paper-live-events">${recentMarkup(recent)}</div></div>`;
    const lab = source === 'inventory' || (/^new-methods-\d{8}-d300$/.test(source) && a.sizing==='martin11');
    const tools = (lab && a.rule ? root.LadderLab?.mount(source,a.rule,a.id) || '' : '') +
      inspections.map(tool => inspectionMount(tool, source, a.id)).join('');
    return `${snapshot}<section class="paper-account-detail" data-persist-key="${esc(key)}" data-account-source="${esc(source)}" data-account-id="${esc(a.id)}" aria-label="完整纸上账本分析"><p class="paper-detail-error" role="status">正在查询本账户的历史统计…</p><div data-analysis-progress>${root.AnalysisUI?.progressMarkup({}, '本批次历史同步') || ''}</div></section><p hidden data-inspection-check data-persist-key="inspection:${esc(key)}" class="paper-detail-error" role="status"></p>${tools}`;
  }

  function table(headers, rows, empty) {
    return `<div class="table-scroll" tabindex="0"><table class="candidate-table"><thead><tr>${headers.map((v) => `<th>${v}</th>`).join("")}</tr></thead><tbody>${rows.join("") || `<tr><td colspan="${headers.length}">${empty}</td></tr>`}</tbody></table></div>`;
  }

  function pendingNotice(meta) {
    if (meta.status === 'error') return '账本统计已暂停，原因见下方。上方为实时账户快照。';
    if (meta.detailPending) return '正在为本账户整理曲线与连亏明细。';
    if (meta.status === 'ready') return '等待该账户的首条账本记录。';
    return '下方进度覆盖本批次所有账户。读到本账户记录后会先展示已核对的历史。';
  }
  function riskMarkup(data, key) {
    const {metrics:m, risk:r}=data;
    if (!r) return '';
    if (!r.verified) return '<p class="paper-detail-error">轮次与已结算流水未对齐，暂不展示回撤拆分。</p>';
    const event=m.maxDrawdownEvent, recovery=m.recovery;
    const kinds={gap:'断档中断',failure:'11档打穿',stop:'余额停止',shortfall:'赢后未回本',win:'赢后回本（含持平）',
      partial:'跨峰值的轮次片段',openAtLow:'谷底时尚未结束'};
    const rows=Object.entries(r.breakdown).map(([k,g])=>`<tr><td>${esc(kinds[k]||k)}</td><td>${g.rounds}</td><td>${g.trades}</td><td>${money(g.pnl)}</td></tr>`);
    const range=event.endTs!=null?`${stamp(event.startTs)} → ${stamp(event.endTs)}`:'尚无已结算回撤';
    return `<dl class="paper-summary">
      <div><dt>当前连亏（跨断档） / 本轮已结</dt><dd>${m.currentLossStreak} 笔 / ${r.openTrades} 笔</dd></div>
      <div><dt>历史单轮内最大亏损</dt><dd>${num(r.maxRoundLoss,3)}U</dd></div>
      <div><dt>当前回撤 / 历史最大回撤</dt><dd>${num(m.currentDrawdown,3)}U / ${num(m.maxDrawdown,3)}U</dd></div>
    </dl>
    <p class="candidate-note">全程：赢后未回本 ${recovery.negative} 轮（${money(recovery.shortfall)}） · 断档中断 ${r.gapRounds} 轮（${money(r.gapPnl)}） · 未完轮已结 ${money(r.openPnl)}</p>
    <details data-fold="${esc(key)}:drawdown"><summary>最大回撤拆分 · ${range}</summary>
      ${rows.length?`<p>从已结算收益峰值之后到谷底（北京时间），${r.wins} 胜 ${r.losses} 负，合计 ${money(-event.lossU)}。只计这段时间发生的结算。</p>
        ${table(['谷底时的轮次状态','轮数','已结笔数','区间净损益'],rows)}
        <p class="candidate-note">赢单会结束连亏，但未必补足整轮亏损。断档可能重置档位，不会抹掉亏损。谷底之后才发生的赢单或重置不算进这次回撤。</p>`:''}
      ${r.maxRoundLoss?`<p>单轮内最深亏损 ${num(r.maxRoundLoss,3)}U：${stamp(r.roundStart)} 开始，第 ${r.roundTrades} 笔结算时（${stamp(r.roundLow)}）触底。该轮${r.roundKind==='unfinished'?'尚未结束，已结':'最终'}净损益 ${money(r.roundNet)}。</p>`:''}
      <p>单轮最大净亏损 ${num(Math.abs(r.worstNet),3)}U（未完轮只算已结部分）。赢单重置 ${recovery.resets} 轮，盈利 ${recovery.profitable}、持平 ${recovery.flat}、仍亏 ${recovery.negative}。${recovery.negative?`其中亏损最多的一轮为 ${money(recovery.worst)}。`:''}</p>
    </details>`;
  }

  function analyticsMarkup(data, node) {
    if (data.meta?.accountPending) {
      return `<div class="paper-tail-events">${recentMarkup(data.recentEvents)}</div><p class="paper-detail-error" role="status"></p><div data-analysis-progress></div>`;
    }
    const m = data.metrics || {}, fixed = m.sizing === "fixed" || node.dataset.accountId.endsWith(":fixed");
    const key = `account:${node.dataset.accountSource}:${node.dataset.accountId}`;
    const histogram = Object.entries(data.lossRunSummary?.countsByLength || {}).map(([length, count]) => `${num(length, 0)}连亏 × ${num(count, 0)}段`).join(" · ");
    const runRows = (data.lossRuns || []).map((r) => `<tr><td>${stamp(r.startTs ?? r.startUs)}</td><td>${stamp(r.endTs ?? r.endUs)}</td><td>${num(r.length, 0)}笔</td><td>${money(-Math.abs(finite(r.lossU)))}</td><td>${r.accountStopped ? "账户已停止（末段）" : r.open ? "进行中" : "已结束"}${r.crossesGap ? ` · 跨明确断档${num(r.gapCount, 0)}次` : r.possibleGap ? " · 可能跨断档（检查点区间）" : ""}</td></tr>`);
    const trades = (data.trades || []).map((t) => `<tr><td>${stamp(t.executionUs ?? t.entryTs ?? t.atUs ?? t.entryUs)}${t.retry ? `<br>首机会 ${stamp(t.retry.firstOpportunityUs)} · 第${num(t.retry.attemptNo, 0)}次提交<br>${esc(({ first: "首次即成交", continuous: "连续满足时重试成交", resumed: "条件恢复后成交" })[t.retry.group] || "重试观察")}` : ""}</td><td>${esc(t.marketId)}</td><td>${esc(t.side)}</td><td>${num(t.cost ?? t.budget, 3)}U${t.principalPlan ? `<br>编码本金 ${num(t.principalPlan.principal,2)}U ＋ 预留 ${num(t.principalPlan.feeReserve,2)}U${t.principalPlan.minimumWarning ? '<br>低于标注份额，假设平台接受' : ''}` : ''}</td><td>${t.pnl == null ? "待结算" : money(t.pnl)}</td></tr>`);
    const roundLabels = { unfinished: "进行中", completed: "赢单重置", gap: "断档中断", failure: "11档失败", stop: "余额停止", win: "赢单重置" };
    const recovery = m.recovery;
    const rounds = (data.rounds || []).map((r) => `<tr><td>${stamp(r.startTs ?? r.startUs)}</td><td>${stamp(r.endTs ?? r.endUs)}</td><td>${esc(r.reason ?? roundLabels[r.kind] ?? r.kind ?? r.type ?? "—")}${r.kind==='win' && r.pnl < -1e-10 ? ' · 未回本' : ''}</td><td>${num(r.trades ?? r.length, 0)}</td><td>${money(r.pnl)}${r.payout != null ? `<details><summary>核对末单</summary>${esc(r.lastMarket)}<br>此前 ${money(r.before)} ＋ 兑付 ${num(r.payout,5)}U − 含费支出 ${num(r.lastCost,5)}U（其中手续费 ${r.lastFee==null?'未知':num(r.lastFee,5)+'U'}）</details>`:''}</td></tr>`);
    const auditRows = (data.trades || []).map((t,i) => {
      const a = data.feeAudits?.[i];
      return `<tr><td>${stamp(t.executionUs)}</td><td>${a ? num(a.fee,6) : '未知'}</td><td>${a ? num(a.effective,6) : '—'}</td><td>${a?.rate==null?'未留存':esc(a.rate)+' / '+esc(a.exponent)}</td><td>${a?.referenceFee==null?'—':num(a.referenceFee,6)}</td><td>${a?.costMatches===false || a?.feeMatches===false?'需复核':a?.feeMatches===true?'单档费率相符':a?.costMatches===true?'成本相符 · 费率待核':'证据不足'}</td></tr>`;
    });
    const pages = (kind, page) => page && !data.meta?.overview ? `<div class="paper-detail-pages"><span>第${page.page} / ${Math.max(1, page.totalPages)}页 · 共${num(page.total, 0)}条</span><button type="button" data-account-page="${kind}" data-page="${page.page - 1}" ${page.page <= 1 ? "disabled" : ""}>上一页</button><button type="button" data-account-page="${kind}" data-page="${page.page + 1}" ${page.page >= page.totalPages ? "disabled" : ""}>下一页</button></div>` : "";
    return `<p class="paper-detail-error" role="status" ${data.meta?.complete === false ? "" : "hidden"}>${data.meta?.complete === false ? "账本回读中，当前统计尚未完整；页面会继续刷新。" : ""}</p>${summaryMarkup(m, fixed)}${riskMarkup(data,key)}<p class="candidate-note">记录起点 ${stamp(m.observationStartUs)} · 截止 ${stamp(m.lastObservedAtUs || m.observationEndUs)}（北京时间） · 观察跨度包含中断，不代表有效完整覆盖；${m.gapCoverageComplete === false ? "旧账缺少精确断档事件，断档总数未知" : `明确断档${num(m.dataGapCount, 0)}次`}。</p><div class="paper-chart-toolbar"><span>已结算净值与回撤联动 · 北京时间</span><button type="button" data-chart-reset="${esc(key)}">重置缩放</button></div><div class="paper-chart" data-chart-key="${esc(key)}" role="img" aria-label="已结算净值和回撤交互曲线"></div><p class="candidate-note">滚轮或拖动底部滑块缩放，悬停查看时间与数值，点击图例开关系列。指标按上述截止时间内的记录计算，曲线最多${num(data.curveInfo?.returnedPoints ?? 400, 0)}个展示点。</p>
      <details data-fold="${esc(key)}:loss"><summary>连亏起止日期与长度 · ${num(data.lossRunsPage?.total ?? runRows.length, 0)}段</summary><p class="candidate-note">${esc(histogram || "尚无已结算亏损")}。按完整连续段计数，包含当前未结束段。</p>${table(["开始（北京时间）", "最近亏损（北京时间）", "长度", "净亏损", "状态"], runRows, "尚无连亏段；未结算订单不算亏损。")}${pages("loss", data.lossRunsPage)}</details>
      ${recovery && !fixed && !data.risk ? `<p>赢单归 1U 共 ${num(recovery.resets,0)} 轮 · 盈利 ${num(recovery.profitable,0)} · 持平 ${num(recovery.flat,0)} · 仍亏 ${num(recovery.negative,0)}（合计 ${money(recovery.shortfall)}，最差 ${money(recovery.worst)}）</p>` : ''}
      <details data-fold="${esc(key)}:rounds"><summary>全程轮次拆分${fixed ? " · 固定1U无11档失败轮" : ""}</summary>${table(["开始", "结束", "结束原因", "结算笔数", "轮净收益"], rounds, "暂无已结束轮次。")}${pages("round", data.roundsPage)}</details>
      <details data-fold="${esc(key)}:fees"><summary>手续费核对 · 累计 ${recovery?.fees==null?'未知':num(recovery.fees,5)+'U'}</summary><p class="candidate-note">按本页成交对比；0.05 是固定份数、指数 1 的情景估算，不代表历史实际费率，不改余额。缺少逐档证据不核定多档费率。</p>${table(['入场','记账费 U','含费单价','市场参数 / 指数','0.05 对照 U','核对结果'],auditRows)}${pages('trade',data.tradesPage)}</details>
      <details data-fold="${esc(key)}:trades"><summary>成交与结算明细 · ${num(data.tradesPage?.total ?? trades.length, 0)}笔</summary>${table(["入场（北京时间）", "市场", "方向", "成本", "已结算净收益"], trades, "暂无成交记录。")}${pages("trade", data.tradesPage)}</details>
      ${root.PaperQuality?.accountMount(node.dataset.accountSource, node.dataset.accountId) || ""}
      <p class="candidate-note">批次 ${esc(m.batchId || "原有账本")} · 规则 ${esc(m.definitionVersion || "原有冻结版本")} · 执行模型 ${esc(m.executionModelVersion || "原有冻结模型")} · 启用 ${stamp(m.enabledAtUs || m.startedUs || m.observationStartUs)} · 费用 ${esc(m.feeModelVersion || "冻结系数0.07")}</p>`;
  }

  const accountRequests = new WeakMap();
  const recentAccounts = new Map();
  function showSnapshot(node, data) {
    patch(node, analyticsMarkup(data, node));
    if (data.meta?.overview) node.querySelectorAll('details[data-fold] > .table-scroll').forEach(section=>{
      if (/:(loss|rounds|fees|trades)$/.test(section.parentElement.dataset.fold)) section.textContent='按需加载明细中…';
    });
    const chart = node.querySelector('[data-chart-key]');
    if (chart) renderChart(chart, chart.dataset.chartKey, data.curve || [], {capital:data.metrics?.initialCapital});
    node.dataset.overview = String(!!data.meta?.overview);
  }
  const accountTimers = new WeakMap();
  function accountProgress(node, status) {
    checkInspections(node);
    if (status.progressDelayed || status.error || status.threadAlive === false || !status.pid || !status.committedBytes) return;
    const ds = node.dataset;
    const changed = ds.pid && Number(ds.pid) !== status.pid;
    ds.pid = status.pid;
    if (ds.busy === 'true' || ds.retrying) return;
    // The existing status poll tells us when the SQLite transaction became
    // visible. Do not fetch the same complete chart every five seconds.
    if (changed || status.committedBytes !== Number(ds.cursor) || (ds.analysisReady === 'partial' && status.phase === 'ready')) {
      loadAccount(node, true);
    } else if (ds.analysisReady === 'true' && status.phase === 'ready' && status.totalBytes === status.committedBytes) {
      ds.fetchedAt = Date.now();
    }
  }
  function retryAccount(node, delay) {
    clearTimeout(accountTimers.get(node));
    accountTimers.set(node, setTimeout(() => {
      if (!document.hidden && node.isConnected && node.dataset.busy !== 'true') loadAccount(node, true);
    }, delay));
  }
  async function loadAccount(node, force = false) {
    if (!node?.isConnected || document.hidden || node.closest("[hidden], details:not([open])") || (!force && node.dataset.busy === "true")) return;
    if (!force && Date.now() - finite(node.dataset.fetchedAt) < 5000) return;
    clearTimeout(accountTimers.get(node));
    accountRequests.get(node)?.abort();
    const request = new AbortController(); accountRequests.set(node, request);
    node.dataset.busy = "true";
    const params = new URLSearchParams({ source: node.dataset.accountSource, accountId: node.dataset.accountId, lossPage: node.dataset.lossPage || 1, roundPage: node.dataset.roundPage || 1, tradePage: node.dataset.tradePage || 1, lossPageSize: 30, tradePageSize: 30, roundPageSize: 30, async: "1", compact: '1' });
    if (!node.dataset.wantRows) params.set('overview','1');
    let restorePosition;
    try {
      const url = `/api/paper-analytics?${params}`;
      const previous = recentAccounts.get(url);
      if (previous && !node.dataset.analysisReady) {
        showSnapshot(node, previous);
        node.dataset.analysisReady = 'partial';
        const notice = node.querySelector('.paper-detail-error');
        notice.hidden=false;
        notice.textContent=`上次统计截至 ${stamp(previous.meta.lastUs)}，正在核对更新…`;
      }
      const sent = Date.now();
      const requestURL = previous?.meta?.viewId ? `${url}&knownView=${encodeURIComponent(previous.meta.viewId)}` : url;
      let data;
      if (root.AnalysisUI) data = await root.AnalysisUI.readJSON(requestURL, { signal: request.signal });
      else { const response = await fetch(requestURL, { cache: "no-store", signal: request.signal }); data = await response.json(); if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`); }
      if (!node.isConnected || accountRequests.get(node) !== request) return;
      restorePosition = keepReadingPosition(node);
      if (data.meta?.unchanged) {
        if (!previous || previous.meta.viewId!==data.meta.viewId) throw Error('缓存标识不一致');
        data={...previous,...data};
      }
      delete node.dataset.retrying;
      node.querySelector('[data-account-retry]')?.remove();
      node.dataset.cursor = data.meta?.sourceBytes ?? data.meta?.progress?.committedBytes ?? 0;
      node.dataset.fetchedAt = Date.now();
      // The first saved slice can arrive just after the tail preview. Do not
      // wait two seconds for it merely because that preview was already cached.
      const fast = data.meta?.detailPending || data.meta?.previewPending ||
        (data.meta?.accountPending && data.meta.status !== 'ready' && !node.dataset.analysisReady && data.meta.progress?.totalBytes > 0);
      const count = fast ? finite(node.dataset.pollCount) + 1 : 0;
      node.dataset.pollCount = count;
      const keepPrevious = data.meta?.accountPending && node.dataset.analysisReady;
      if (keepPrevious) node.dataset.analysisReady = 'partial';
      else {
        if (data.meta?.complete && !data.meta.accountPending) {
          recentAccounts.delete(url);
          recentAccounts.set(url, data);
          if (recentAccounts.size>16) recentAccounts.delete(recentAccounts.keys().next().value);
        }
        showSnapshot(node, data);
        const t = data.meta?.timingMs;
        if (t) {
          const hint = node.querySelector('[data-query-time]') || document.createElement('small');
          hint.dataset.queryTime='1';
          hint.className='candidate-note';
          const stages = [['排队',t.queue],['索引',t.index],['汇总',t.aggregate]]
            .filter(([,ms])=>Number.isFinite(ms)).map(([label,ms])=>`${label} ${ms}`).join(' / ');
          hint.textContent=`本次读取及显示 ${Date.now()-sent} ms${stages?` · 生成统计时：${stages} ms`:''}`;
          node.append(hint);
        }
      }
      if (!data.meta?.accountPending) {
        node.dataset.analysisReady = data.meta?.complete === false ? 'partial' : 'true';
        let progress = node.querySelector("[data-analysis-progress]");
        if (!progress) { progress = document.createElement("div"); progress.dataset.analysisProgress = ""; node.prepend(progress); }
      }
      root.AnalysisUI?.showAccountProgress(node, data.meta?.progress);
      const status = node.querySelector(".paper-detail-error");
      if (status) {
        status.hidden = data.meta?.complete !== false;
        if (data.meta?.accountPending) status.textContent = pendingNotice(data.meta) + (keepPrevious ? ' 保留上次统计，请留意截止时间。' : '');
        else status.textContent = data.meta?.complete === false ? `以下统计仅截至 ${stamp(data.meta.lastUs)}（北京时间），后续记录仍在同步。上方为实时账户。` : "";
      }
      if (data.meta?.accountPending) {
        const delay = fast && count <= 2 ? 200 : fast && count <= 5 ? 600 : 2000;
        if (data.meta.status !== 'error') retryAccount(node, data.meta.status === 'ready' && !fast ? 5000 : delay);
        return;
      }
      delete node.dataset.pollCount;
      if (data.meta?.complete === false) retryAccount(node, 5000);
      root.PaperQuality?.refreshAccounts(node);
    } catch (error) {
      if (!node.isConnected || accountRequests.get(node) !== request) return;
      if (node.dataset.analysisReady) node.dataset.analysisReady = 'partial';
      const reason = error.message.replace(/，稍后自动重试$/, '');
      const message = `本次详情未更新：${reason}。${node.dataset.analysisReady ? '保留上次统计，请留意截止时间。' : '上方为实时账户快照。'}5 秒后自动重试。`;
      const status = node.querySelector(".paper-detail-error");
      if (status) { status.hidden = false; status.textContent = message; }
      if (!node.querySelector('[data-account-retry]')) status?.insertAdjacentHTML('afterend', '<button type="button" data-account-retry>立即重试</button>');
      node.dataset.retrying = 'true';
      node.dataset.fetchedAt = Date.now();
      retryAccount(node, 5000);
    } finally {
      if (accountRequests.get(node) === request) {
        node.dataset.busy = "false";
        accountRequests.delete(node);
        restorePosition?.();
      }
    }
  }

  function refreshAccounts(container = document) { container.querySelectorAll("[data-account-id]").forEach((node) => loadAccount(node)); }
  const rulebooks = new Map();
  async function refreshRules(container = document) {
    for (const node of container.querySelectorAll("[data-rule-source]")) {
      if (node.closest("[hidden], details:not([open])") || node.dataset.loaded || node.dataset.busy) continue;
      const source = node.dataset.ruleSource;
      node.dataset.busy = "true";
      try {
        if (!rulebooks.has(source)) {
          const url = `/api/inventory-rules?${new URLSearchParams({ source })}`;
          const reading = root.AnalysisUI ? root.AnalysisUI.readJSON(url) : fetch(url, { cache: "no-store" }).then(async (response) => {
            const book = await response.json(); if (!response.ok) throw new Error(book.error || `HTTP ${response.status}`); return book;
          });
          rulebooks.set(source, reading.catch((error) => { rulebooks.delete(source); throw error; }));
        }
        const book = await rulebooks.get(source), rule = book.rules?.[node.dataset.ruleId];
        if (!rule) throw new Error("该批次没有返回此策略的冻结规则");
        const rows = [...(rule.rows || []), ...(book.execution || []), ...(book.sizing?.[node.dataset.ruleSizing] || [])];
        node.innerHTML = `<p>${esc(batchDisplayLabel(source, 0, book.label))}</p>${table(["规则", "本批次冻结定义"], rows.map((r) => `<tr><th>${esc(r.label)}</th><td>${esc(r.text)}</td></tr>`), "尚无规则说明")}<details><summary>规则版本标识</summary><p class="candidate-note">内部批次：${esc(source)} · 指纹：${esc(book.fingerprint)}</p></details>`;
        node.dataset.loaded = "true";
      } catch (error) { node.innerHTML = `<p class="rules-warning">该批次规则暂不可用：${esc(error.message)}。请关闭后重新展开；不会用旧参数说明替代。</p>`; }
      finally { delete node.dataset.busy; }
    }
  }
  if (typeof document !== "undefined") {
    root.addEventListener('error', event => {
      const url = event.filename || event.target?.src;
      if (!url) return;
      const tool = inspections.find(item => url.split('?')[0].endsWith(`/${item.file}`));
      if (tool) scriptErrors.set(tool.file, event.filename ? '脚本执行失败' : '脚本加载失败');
    }, true);
    document.addEventListener("toggle", (event) => { if (event.target.matches?.("details[open]")) {
      const node = event.target.closest('.paper-account-detail');
      if (node && node.dataset.overview==='true' && !node.dataset.wantRows && /:(loss|rounds|fees|trades)$/.test(event.target.dataset.fold||'')) {
        node.dataset.wantRows='1';
        loadAccount(node,true);
      }
      refreshAccounts(event.target); refreshRules(event.target);
    } }, true);
    document.addEventListener("click", (event) => {
      const button = event.target.closest("button"); if (!button) return;
      if (button.dataset.chartReset) { const chart = charts.get(button.dataset.chartReset)?.chart; if (chart) chart.dispatchAction({ type: "dataZoom", start: 0, end: 100 }); }
      const node = button.closest("[data-account-id]");
      if (node && button.dataset.accountPage) { node.dataset[`${button.dataset.accountPage}Page`] = button.dataset.page; loadAccount(node, true); }
      if (node && button.hasAttribute("data-account-retry")) loadAccount(node, true);
    });
    root.addEventListener("resize", () => charts.forEach(({ chart }) => chart.resize()));
    root.addEventListener("monitor-tab-change", () => { charts.forEach(({ chart }) => chart.resize()); refreshAccounts(); });
  }
  const api = { esc, num, money, stamp, pct, accountMetrics, matchesFilters, paginate, filterMarkup, readFilters, bindFilters, batchDisplayLabel, updateFilterContext, pagerMarkup, bindPager, patch, keepReadingPosition, renderChart, summaryMarkup, accountMount, accountProgress, refreshAccounts, refreshRules };
  api.releaseChart = releaseChart;
  root.PaperUI = api;
  root.document?.getElementById?.('paper-ui-check')?.setAttribute('hidden', '');
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
