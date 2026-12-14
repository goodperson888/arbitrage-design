"use strict";

/* Read-only views of persisted paper and V2 records. No trading credentials. */
((root) => {
  const UI = root.PaperUI || (typeof require === "function" ? require("./paper-ui.js") : {});
  const { esc, stamp } = UI;
  const statusLabels = { matched: "已配对", account_mismatch: "账户状态不同", insufficient_evidence: "缺少证据", paper_only: "仅纸上", live_only: "仅实盘", pending: "未决", ambiguous: "无法唯一配对" };
  const orderLabels = { pending: "等待结果", filled: "已成交", settled: "已结算", no_fill: "未成交", rejected: "已拒绝", canceled: "已取消", cancelled: "已取消", unknown: "状态未知", partial_filled: "部分成交" };
  const confidenceLabels = { decision_id: "同源决策标识配对", candidate: "候选关联，非同源影子", unmatched: "尚无对应记录", ambiguous: "存在多条候选，不能唯一配对" };
  const evidenceLabels = { budget: "本笔预算", step: "下注档位", initialCapital: "账户初始本金", quantity: "成交份额", vwap: "成交VWAP", fee: "费用", cost: "成本", pnl: "已结算净收益", decisionUs: "决策时间", executionUs: "实际成交时间", paperFill: "纸上成交证据", definitionHash: "规则指纹", sourceHash: "核心指纹" };
  const finite = (value) => value != null && typeof value !== "boolean" && String(value).trim() !== "" && Number.isFinite(Number(value));
  const number = (value, digits = 3) => finite(value) ? Number(value).toLocaleString("zh-CN", { maximumFractionDigits: digits }) : "—";
  const amount = (value, unit = "U", digits = 3) => finite(value) ? `${number(value, digits)}${unit}` : "—";
  const signed = (value, unit = "", digits = 4) => finite(value) ? `${Number(value) > 0 ? "+" : ""}${number(value, digits)}${unit}` : "—";
  const text = (value) => typeof value === "string" ? value : value == null ? "" : value.message || value.reason || value.code || JSON.stringify(value);
  const evidenceText = (value) => { const raw = text(value); return evidenceLabels[raw] || raw.replace(/^(budget|step|definitionHash|sourceHash)(不同)$/, (_all, field, suffix) => evidenceLabels[field] + suffix); };
  const classification = (row = {}) => Object.hasOwn(statusLabels, row.status) ? row.status : "pending";
  const badge = (row) => `<span class="lc-badge" data-status="${esc(classification(row))}">${esc(statusLabels[classification(row)])}</span>`;
  const sideLabel = (side) => ({ UP: "上涨（UP）", DOWN: "下跌（DOWN）" })[side] || (side ? String(side) : "方向未记录");
  const orderStatus = (status) => orderLabels[status] || (status ? `其他状态：${status}` : "—");
  function delta(row, key, unit = "", digits = 4) {
    const comparable = key === "pnl" ? row.match?.settledComparable === true : row.match?.executionComparable === true;
    return comparable ? signed(row.delta?.[key], unit, digits) : "—";
  }
  function summaryMarkup(data = {}) {
    const s = data.summary || {};
    const cards = [["筛选范围记录", s.total], ["已配对", s.matched], ["账户状态不同", s.accountMismatch], ["缺少证据", s.insufficientEvidence],
      ["仅纸上", s.paperOnly], ["仅实盘", s.liveOnly], ["未决", s.pending], ["无法唯一配对", s.ambiguous]];
    const settled = finite(s.settledComparable) && Number(s.settledComparable) > 0;
    const financial = [["可比已结算纸上净收益", amount(settled ? s.paperPnl : null)], ["可比已结算实盘净收益", amount(settled ? s.livePnl : null)], ["可比已结算收益差（实 − 纸）", signed(settled ? s.pnlDelta : null, "U", 3)]];
    return `<dl class="paper-summary lc-summary">${cards.map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${number(value, 0)}</dd></div>`).join("")}</dl><p class="candidate-note">执行证据可比${number(s.comparable, 0)}条，其中结算可比${number(s.settledComparable, 0)}条。以下金额只包含同预算、同档位且双侧已结算的可比配对；单边、未决、歧义及预算或档位不同的记录不混入。本金环境差异单独标注。</p><dl class="paper-summary lc-financial">${financial.map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl><p class="lc-caution">收益差可能包含决策时点、价格、数量、费用和结算差异；需要逐单查看依据，不能直接称为执行误差，也不代表策略保证收益。</p>`;
  }
  function scopeMarkup(data = {}) {
    if (data.link?.linked !== true) return '<p>尚未关联实盘数据。连接后才会展示实际数据范围；当前没有可确认的实盘收益。</p>';
    const coverage = data.meta?.coverage || {}, filters = data.filters || {};
    const paper = Object.values(coverage.paper || {}), first = paper.map((item) => item.firstDecisionUs).filter(finite), last = paper.map((item) => item.lastDecisionUs).filter(finite);
    const range = (start, end) => finite(start) && finite(end) ? `${stamp(start)} 至 ${stamp(end)}` : "尚无可确认的决策时间范围";
    const selected = (data.instances || []).find((instance) => instance.instanceId === filters.instanceId);
    const window = selected ? selected.coverageKnown === true
      ? `<p>所选实例实盘启用范围：${(selected.activeIntervals || []).map((interval) => `${stamp(interval.fromUs)} 至 ${interval.toUs == null ? "仍在启用" : stamp(interval.toUs)}`).map(esc).join("；") || "没有启用区间"}。</p>`
      : '<p class="lc-caution">所选实例缺少实盘启用范围证据，不能把纸上单直接判为实盘漏单。</p>'
      : '<p>逐单对照按各实例实际启用范围判断；缺少启用证据时会标为缺少证据。</p>';
    return `<p>当前筛选日期：${esc(filters.from || "未指定起日")} 至 ${esc(filters.to || "未指定止日")}（北京时间，含结束日）。本次对照快照截止：${stamp(coverage.cutoffUs)}。</p><p>关联源已有记录覆盖（全部实例，未按筛选缩小）：纸上决策 ${range(first.length ? Math.min(...first) : null, last.length ? Math.max(...last) : null)}；实盘决策 ${range(coverage.live?.firstDecisionUs, coverage.live?.lastDecisionUs)}。</p><p>双方记录重叠范围：${range(coverage.overlap?.firstDecisionUs, coverage.overlap?.lastDecisionUs)}。数据起止只表示已保存记录范围，不代表期间每一秒都有完整证据。</p>${window}`;
  }
  function detailMarkup(row = {}) {
    const p = row.paper || {}, l = row.live || {}, match = row.match || {};
    const facts = [
      ["记录状态", orderStatus(p.status), orderStatus(l.status)],
      ["决策时间（北京时间）", stamp(p.decisionUs), stamp(l.decisionUs)],
      ["实际成交时间（有来源才显示）", stamp(p.executionUs), stamp(l.executionUs)],
      ["本机发送边界", stamp(p.submittedUs), stamp(l.submittedUs)],
      ["本机收到回执", stamp(p.acknowledgedUs), stamp(l.acknowledgedUs)],
      ["本机确认观察", stamp(p.confirmedUs), stamp(l.confirmedUs)],
      ["本笔预算", amount(p.budget), amount(l.budget)],
      ["下注档位（原记录值）", number(p.step, 0), number(l.step, 0)],
      ["账户初始本金", amount(p.initialCapital), amount(l.initialCapital)],
      ["成交份额", amount(p.quantity, "份", 4), amount(l.quantity, "份", 4)],
      ["成交VWAP", number(p.vwap, 4), number(l.vwap, 4)],
      ["费用", amount(p.fee, "U", 5), amount(l.fee, "U", 5)],
      ["成本", amount(p.cost), amount(l.cost)],
      ["已结算净收益", amount(p.pnl), amount(l.pnl)],
    ];
    const reasons = [...(match.reasons || []), ...(row.notes || [])];
    const missing = (match.missing || []).map(evidenceText).filter(Boolean);
    return `<section class="row-detail lc-detail" aria-label="订单对照详情"><h3>${esc(row.strategyName || row.strategyId || "策略实例")} · ${esc(sideLabel(row.side))}</h3><p>${badge(row)} · ${esc(confidenceLabels[match.confidence] || "关联依据尚未确认")}</p>${match.confidence === "candidate" ? '<p class="lc-caution">这是旧独立账本的候选关联，不能当作同一决策生成的纸实影子对照。</p>' : ""}<dl class="lc-facts"><div><dt>策略实例 / 金额模式</dt><dd>${esc(row.instanceId || "—")} / ${esc(row.sizing === "martin11" ? "11档倍投" : row.sizing === "fixed" ? "固定金额" : row.sizing || "—")}</dd></div><div><dt>纸上来源 / 账户</dt><dd>${esc(row.source ? UI.batchDisplayLabel?.(row.source) || row.source : "—")} / ${esc(row.paperAccountId || "—")}</dd></div><div><dt>市场 / Condition ID</dt><dd>${esc(row.slug || row.marketId || "—")} / ${esc(row.conditionId || "—")}</dd></div><div><dt>本场起止（北京时间）</dt><dd>${stamp(row.startUs)} 至 ${stamp(row.endUs)}</dd></div><div><dt>实盘本地订单 / 平台订单</dt><dd>${esc(l.orderId || "—")} / ${esc(l.remoteId || "—")}</dd></div><div><dt>可比范围</dt><dd>账户${match.accountComparable === true ? "一致" : match.accountComparable === false ? "不同或不可比" : "尚未确认"} · 执行${match.executionComparable === true ? "可比" : "不可比 / 未确认"} · 结算${match.settledComparable === true ? "可比" : "不可比 / 未完成"}</dd></div></dl>${missing.length ? `<p class="lc-caution">缺少证据：${missing.map(esc).join("；")}</p>` : ""}${reasons.length ? `<ul class="lc-reasons">${reasons.map((reason) => `<li>${esc(evidenceText(reason))}</li>`).join("")}</ul>` : '<p class="candidate-note">当前没有附加说明；仍需结合关联依据及可比范围理解。</p>'}<div class="table-scroll"><table class="candidate-table lc-fact-table"><caption>全部时间为北京时间。本机发送、回执和确认属于本机观察时间，不能替代交易所撮合时间。</caption><thead><tr><th>核对项目</th><th>纸上原记录</th><th>实盘原记录</th></tr></thead><tbody>${facts.map(([label, paper, live]) => `<tr><th>${esc(label)}</th><td>${esc(paper)}</td><td>${esc(live)}</td></tr>`).join("")}</tbody></table></div><p class="candidate-note">决策时间差 ${delta(row, "decisionMs", " ms", 3)} · 执行时间差 ${delta(row, "executionMs", " ms", 3)} · 成本差 ${delta(row, "cost", "U", 3)}。未决、缺失或不可比字段保留“—”，不会计作0或判输。</p></section>`;
  }
  function fillMarkup(value) {
    if (!value) return "—";
    return `${esc(orderStatus(value.status))}<span class="lc-sub">${amount(value.quantity, "份", 4)} · VWAP ${number(value.vwap, 4)}<br>费用 ${amount(value.fee, "U", 5)}</span>`;
  }
  function rowsMarkup(rows = [], expanded = new Set()) {
    return rows.map((row) => {
      const id = String(row.id || ""), open = expanded.has(id), detailId = `lc-row-${id}`;
      return `<tr class="${open ? "is-expanded" : ""}"><th scope="row"><button type="button" class="lc-row-toggle" data-lc-row="${esc(id)}" aria-expanded="${open}" aria-controls="${esc(detailId)}"><span class="row-chevron" aria-hidden="true">›</span>${esc(row.slug || row.marketId || "市场未记录")}</button><span class="lc-sub">${esc(sideLabel(row.side))}<br>${stamp(row.paper?.decisionUs || row.live?.decisionUs || row.startUs)}</span></th><td>${esc(row.strategyName || row.strategyId || "—")}<span class="lc-sub">${esc(row.instanceId || "—")}</span></td><td>${badge(row)}${row.match?.confidence === "candidate" ? '<span class="lc-sub">候选关联</span>' : ""}</td><td>${fillMarkup(row.paper)}</td><td>${fillMarkup(row.live)}</td><td>${delta(row, "vwap")}</td><td>${delta(row, "quantity", "份")}</td><td>${delta(row, "fee", "U", 5)}</td><td>${delta(row, "executionMs", " ms", 3)}</td><td>${delta(row, "pnl", "U", 3)}</td></tr><tr id="${esc(detailId)}" class="detail-row" ${open ? "" : "hidden"}><td colspan="10">${open ? detailMarkup(row) : ""}</td></tr>`;
    }).join("") || '<tr><td colspan="10">当前筛选没有对照记录。请核对策略实例、日期范围和数据关联状态。</td></tr>';
  }
  function validateFilters(filters) {
    if ((filters.from && !/^\d{4}-\d{2}-\d{2}$/.test(filters.from)) || (filters.to && !/^\d{4}-\d{2}-\d{2}$/.test(filters.to))) return "请填写有效日期。";
    for (const value of [filters.from, filters.to].filter(Boolean)) {
      const parsed = new Date(`${value}T00:00:00Z`);
      if (!Number.isFinite(parsed.valueOf()) || parsed.toISOString().slice(0, 10) !== value) return "请填写有效日期。";
    }
    if (filters.from && filters.to) {
      if (filters.from > filters.to) return "开始日期不能晚于结束日期。";
      if ((Date.parse(`${filters.to}T00:00:00Z`) - Date.parse(`${filters.from}T00:00:00Z`)) / 86400000 >= 366) return "一次最多查看366天，请缩小日期范围。";
    }
    return "";
  }
  function createController(dependencies = {}) {
    const request = dependencies.fetch || ((...args) => root.fetch(...args));
    const onData = dependencies.onData || (() => {}), onState = dependencies.onState || (() => {}), onError = dependencies.onError || (() => {});
    let version = 0, loading = false, mutating = false, lastData = null, activeRead;
    const snapshot = () => ({ loading, mutating, lastData });
    const emit = () => onState(snapshot());
    async function readJson(url, options = {}, controller) {
      const later = dependencies.setTimeout || root.setTimeout, clear = dependencies.clearTimeout || root.clearTimeout;
      const timer = controller && later ? later(() => controller.abort(), dependencies.timeoutMs || 20000) : null;
      try {
        const response = await request(url, { cache: "no-store", credentials: "same-origin", ...options, ...(controller ? { signal: controller.signal } : {}) });
        let data;
        try { data = await response.json(); } catch (_) { throw new Error(`服务器未返回有效JSON（HTTP ${response.status || "未知"}）`); }
        if (!response.ok) { const error = new Error(data.error || data.message || `HTTP ${response.status}`); error.status = response.status; throw error; }
        return data;
      } finally { if (timer != null) clear(timer); }
    }
    const abortController = () => typeof root.AbortController === "function" ? new root.AbortController() : null;
    async function refresh(parameters = {}, internal = false) {
      if (mutating && !internal) return { skipped: true };
      const validation = validateFilters(parameters);
      if (validation) { onError(validation, "filters"); return { ok: false }; }
      const token = ++version; activeRead?.abort();
      const controller = abortController(); activeRead = controller;
      loading = true; emit();
      try {
        const data = await readJson(`/api/live-comparison?${new URLSearchParams(parameters)}`, {}, controller);
        if (token !== version) return { stale: true };
        lastData = data; onData(data); return { ok: true, data };
      } catch (error) {
        if (token !== version) return { stale: true };
        onError(`对照读取失败：${error.name === "AbortError" ? "请求超时" : error.message}。保留上次结果，请按其刷新时间理解；可点击“刷新对照”重试。`, "refresh");
        return { ok: false };
      } finally { if (token === version) { loading = false; activeRead = null; emit(); } }
    }
    async function mutate(action, payload) {
      if (mutating) return { skipped: true };
      if (action === "link" && !String(payload.path || "").trim()) { onError("请填写本机V2数据目录或数据库绝对路径。", "link"); return { ok: false }; }
      ++version; activeRead?.abort(); loading = false; mutating = true; emit();
      try {
        const data = await readJson(`/api/live-comparison/${action}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }, abortController());
        dependencies.onLinked?.(data, action);
        const refreshed = await refresh(dependencies.getParameters?.() || {}, true);
        return { ok: refreshed.ok === true, linked: true };
      } catch (error) {
        onError(error.status >= 400 && error.status < 500
          ? `${action === "link" ? "数据连接" : "解除关联"}失败：${error.message}。请检查后重试。`
          : `${action === "link" ? "数据连接" : "解除关联"}结果未确认：${error.name === "AbortError" ? "请求超时" : error.message}。请刷新查询当前关联状态；原交易记录未由本页修改。`, action);
        return { ok: false };
      } finally { mutating = false; emit(); }
    }
    return { refresh, link: (path) => mutate("link", { path: String(path || "").trim() }), unlink: () => mutate("unlink", {}), snapshot,
      invalidate: () => { ++version; activeRead?.abort(); activeRead = null; loading = false; emit(); } };
  }
  const api = { finite, number, amount, signed, classification, statusLabels, delta, summaryMarkup, scopeMarkup, detailMarkup, rowsMarkup, validateFilters, createController };
  root.LiveComparison = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (typeof document === "undefined" || !document.getElementById("panel-live-comparison")) return;

  const get = (id) => document.getElementById(id), expanded = new Set();
  let page = 1, pageSize = 30, lastData, instanceOptions = "", lastReadAt = 0;
  const visible = () => !get("panel-live-comparison").hidden && !document.hidden;
  const parameters = () => ({ instanceId: get("lc-instance").value, from: get("lc-from").value, to: get("lc-to").value, status: get("lc-filter-status").value, page, pageSize });
  function error(message) { get("lc-error").hidden = !message; get("lc-error").textContent = message || ""; }
  function render(data) {
    lastData = data; lastReadAt = Date.now(); error(data.meta?.error || "");
    const linked = data.link?.linked === true, states = { unlinked: "尚未关联实盘数据", waiting: "已关联，等待可读取记录", ready: "已读取", incomplete: "证据或覆盖不完整", error: "读取异常，结果可能已过期" };
    get("lc-status").textContent = `${states[data.meta?.status] || "读取状态尚未确认"}${linked && data.link.path ? ` · ${data.link.path}` : ""} · 最近读取 ${stamp(data.meta?.refreshedAtUs)}（北京时间）${data.meta?.refreshing ? " · 后台正在整理，请稍后刷新" : ""}。仅本页可见时每10秒读取。`;
    if (linked && document.activeElement !== get("lc-path")) get("lc-path").value = data.link.path || "";
    get("lc-unlink").disabled = !linked;
    const warnings = data.meta?.warnings || [];
    UI.patch(get("lc-warnings"), warnings.map((warning) => `<p class="lc-caution">${esc(text(warning))}</p>`).join(""));
    UI.patch(get("lc-scope"), scopeMarkup(data));
    const options = '<option value="">全部实例</option>' + (data.instances || []).map((instance) => `<option value="${esc(instance.instanceId)}">${esc(instance.strategyName || instance.strategyId || "策略")} · ${esc(instance.instanceId)}${instance.sizing ? ` · ${esc(instance.sizing === "martin11" ? "11档倍投" : instance.sizing === "fixed" ? "固定金额" : instance.sizing)}` : ""}</option>`).join("");
    if (options !== instanceOptions) { const selected = get("lc-instance").value; get("lc-instance").innerHTML = options; get("lc-instance").value = selected; instanceOptions = options; }
    UI.patch(get("lc-summary"), linked ? summaryMarkup(data) : '<p class="candidate-note">请先连接本机V2数据。没有关联记录不等于收益为0或没有差异。</p>');
    const diagnosticMount = get('lc-execution-diagnostics');
    if (diagnosticMount) {
      const instance = get('lc-instance').value;
      UI.patch(diagnosticMount, linked && instance ? root.ExecutionDiagnostics?.mount('v2', instance, 'live') || '' : '<p class="candidate-note">选择一个实盘策略实例后，可展开执行质量诊断。</p>');
    }
    UI.patch(get("lc-rows"), linked ? (data.rows || []).length ? rowsMarkup(data.rows, expanded) : '<tr><td colspan="10">当前范围没有可显示的对照记录。已连接不代表已有实盘成交；请核对策略实例、筛选日期和V2保存情况。缺少记录不能按0收益或判输处理。</td></tr>' : '<tr><td colspan="10">请先连接本机V2数据。尚未读取实盘订单，不能判断收益和差异。</td></tr>');
    page = data.page || 1;
    get("lc-count").textContent = linked ? `${number(data.total, 0)}条记录 · 只读对照` : "尚未关联 · 等待数据";
    updatePager({ page, pageSize, total: data.total || 0, totalPages: data.totalPages || 1 });
  }
  const controller = createController({ getParameters: parameters, onData: render, onError: error,
    onState: (state) => {
      get("lc-refresh").disabled = state.loading || state.mutating;
      get("lc-refresh").textContent = state.loading ? "读取中…" : "刷新对照";
      get("lc-link").disabled = state.mutating; get("lc-link").textContent = state.mutating ? "处理中…" : "连接数据";
      get("lc-path").disabled = state.mutating;
      get("lc-unlink").disabled = state.mutating || !lastData?.link?.linked;
      get("lc-link-form").setAttribute("aria-busy", String(state.mutating));
      get("lc-summary").setAttribute("aria-busy", String(state.loading));
    },
    onLinked: (_data, action) => { error(""); expanded.clear(); get("lc-instance").value = ""; if (action === "unlink") { lastData = null; get("lc-path").value = ""; } page = 1; },
  });
  get("lc-pagination").innerHTML = UI.pagerMarkup("lc");
  const updatePager = UI.bindPager("lc", (next, size) => { page = next; pageSize = size; expanded.clear(); void controller.refresh(parameters()); });
  get("lc-link-form").addEventListener("submit", (event) => { event.preventDefault(); error(""); void controller.link(get("lc-path").value); });
  get("lc-unlink").addEventListener("click", () => { error(""); void controller.unlink(); });
  get("lc-refresh").addEventListener("click", () => { error(""); void controller.refresh(parameters()); });
  get("lc-filter-form").addEventListener("submit", (event) => { event.preventDefault(); page = 1; expanded.clear(); error(""); void controller.refresh(parameters()); });
  get("lc-filter-reset").addEventListener("click", () => { for (const id of ["lc-instance", "lc-from", "lc-to", "lc-filter-status"]) get(id).value = ""; page = 1; expanded.clear(); error(""); void controller.refresh(parameters()); });
  get("lc-rows").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-lc-row]"); if (!button) return;
    const id = button.dataset.lcRow; if (expanded.has(id)) expanded.delete(id); else expanded.add(id);
    if (lastData) UI.patch(get("lc-rows"), rowsMarkup(lastData.rows, expanded));
  });
  root.addEventListener("monitor-tab-change", () => { if (visible()) void controller.refresh(parameters()); else controller.invalidate(); });
  document.addEventListener("visibilitychange", () => { if (visible() && Date.now() - lastReadAt >= 10000) void controller.refresh(parameters()); else if (!visible()) controller.invalidate(); });
  setInterval(() => { const state = controller.snapshot(); if (visible() && !state.loading && !state.mutating && Date.now() - lastReadAt >= 10000) void controller.refresh(parameters()); }, 10000);
  if (visible()) void controller.refresh(parameters());
})(typeof window !== "undefined" ? window : globalThis);
