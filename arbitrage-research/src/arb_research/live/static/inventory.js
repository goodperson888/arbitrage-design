"use strict";

((root) => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  function exportMount(exportSource, strategyId, exportSizing) {
    const key = `strategy-export:${exportSource}:${strategyId}:${exportSizing}`;
    return `<div class="strategy-export" data-persist-key="${esc(key)}" data-strategy-export data-export-source="${esc(exportSource)}" data-export-strategy-id="${esc(strategyId)}" data-export-sizing="${esc(exportSizing)}"><button type="button" class="quality-button" data-export-strategy>导出实盘策略包</button><p class="candidate-note">只导出本策略规则；不含纸上余额、持仓或当前档位，不会自动开启实盘。</p><p class="strategy-export-status" data-export-status role="status" aria-live="polite"></p></div>`;
  }
  function exportFilename(disposition, strategyId, exportSizing) {
    const encoded = String(disposition || "").match(/filename\*\s*=\s*UTF-8''([^;]+)/i);
    const plain = String(disposition || "").match(/filename\s*=\s*(?:"([^"]*)"|([^;]+))/i);
    let filename = plain?.[1] || plain?.[2] || `${strategyId}-${exportSizing}`;
    if (encoded) { try { filename = decodeURIComponent(encoded[1].trim()); } catch (_) { /* Use the plain header or local fallback. */ } }
    const basename = String(filename).trim().split(/[\\/]/).pop().replace(/\.strategy\.json$/i, "");
    const safe = basename.replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^\.+/, "").slice(0, 110);
    return `${safe || "selected-strategy"}.strategy.json`;
  }
  async function downloadStrategy(parameters, dependencies = {}) {
    const fetchBundle = dependencies.fetch || root.fetch, doc = dependencies.document || root.document;
    const urls = dependencies.URL || root.URL, later = dependencies.setTimeout || root.setTimeout;
    if (!parameters.source || !parameters.strategyId || !["fixed", "martin11"].includes(parameters.sizing)) throw new Error("策略来源或金额模式无效，请重新选择。");
    const query = new URLSearchParams({ source: parameters.source, strategyId: parameters.strategyId, sizing: parameters.sizing });
    const response = await fetchBundle(`/api/strategy-export?${query}`, { cache: "no-store", credentials: "same-origin", headers: { Accept: "application/json" } });
    if (!response.ok) {
      let message = `HTTP ${response.status}`;
      try { const problem = await response.json(); message = String(problem.error || problem.message || message); } catch (_) { /* Keep the HTTP status when the server does not return JSON. */ }
      throw new Error(message);
    }
    if (!/^application\/json(?:\s*;|$)/i.test(response.headers.get("content-type") || "")) throw new Error("服务器未返回JSON策略包，请稍后重试。");
    const blob = await response.blob();
    if (!blob.size || blob.size > 256 * 1024) throw new Error("策略包为空或超过256KiB，未下载。");
    const filename = exportFilename(response.headers.get("content-disposition"), parameters.strategyId, parameters.sizing);
    const objectUrl = urls.createObjectURL(blob), anchor = doc.createElement("a");
    try {
      anchor.href = objectUrl; anchor.download = filename; anchor.hidden = true;
      doc.body.appendChild(anchor); anchor.click();
    } finally { anchor.remove(); later(() => urls.revokeObjectURL(objectUrl), 1000); }
    return filename;
  }
  async function handleExport(button, dependencies = {}) {
    const area = button.closest("[data-strategy-export]");
    if (!area || area.dataset.exportBusy === "true") return;
    const status = area.querySelector("[data-export-status]");
    area.dataset.exportBusy = "true"; button.disabled = true; button.textContent = "正在生成策略包…";
    status.classList.remove("paper-detail-error"); status.setAttribute("role", "status"); status.textContent = "正在导出当前选中的规则与金额模式…";
    try {
      const filename = await downloadStrategy({ source: area.dataset.exportSource, strategyId: area.dataset.exportStrategyId, sizing: area.dataset.exportSizing }, dependencies);
      status.textContent = `已发起下载：${filename}。请在实盘程序中导入核对；实盘尚未启用。`;
    } catch (error) {
      status.classList.add("paper-detail-error"); status.setAttribute("role", "alert");
      status.textContent = `导出失败：${error.message || error}。本策略和纸上账户未改变，可重试。`;
    } finally { area.dataset.exportBusy = "false"; button.disabled = false; button.textContent = "导出实盘策略包"; }
  }
  function batchLabel(batch = {}, index = 0) {
    if (/[\u4e00-\u9fff]/.test(String(batch.label || ""))) return String(batch.label);
    if (/^new-methods-20261206(?:-|$)/.test(batch.batchId || "")) return "新方法首批 · 63条候选";
    return `新增观察批次（第${index + 1}批）`;
  }
  function observationCohorts(batches = []) {
    const groups = [{ id: "inventory", label: "原81条保留参数 · 旧账本", batches: [] }], byId = new Map();
    batches.forEach((batch, index) => {
      if (batch.executionProfile || batch.retryPolicy) return;
      const id = batch.executionGroupId || batch.batchId;
      if (!id) return;
      if (!byId.has(id)) { const cohort = { id, label: batchLabel(batch, index), batches: [] }; byId.set(id, cohort); groups.push(cohort); }
      byId.get(id).batches.push(batch);
    });
    for (const cohort of groups) cohort.batches.sort((a, b) => Number(a.executionDelayMs || 0) - Number(b.executionDelayMs || 0));
    return groups;
  }
  function executionLabel(delay) {
    if (delay == null || !Number.isFinite(Number(delay))) return "原执行模型";
    return Number(delay) >= 1000 ? `${Number(delay) / 1000}秒` : `${Number(delay)}毫秒`;
  }
  function resolveCohortSource(cohorts, cohortId, delay = 300) {
    const cohort = cohorts.find((item) => item.id === cohortId);
    if (!cohort || cohort.id === "inventory") return "inventory";
    return (cohort.batches.find((batch) => Number(batch.executionDelayMs) === Number(delay)) || cohort.batches[0])?.batchId || "inventory";
  }
  function isNewMethods(batch = {}, definition = {}) {
    return Boolean(batch.newFamily || batch.family === "new_methods" || definition.family === "new_methods" || definition.mode === "NEW" || /^new-methods-20261206(?:-|$)/.test(batch.batchId || ""));
  }
  const principalMode = b => b?.executionProfile === 'v2-fok-principal-v2';
  const principalNote = '新版按固定本金模拟，手续费另计，2047U 不保证覆盖全部 11 档；假设最低编码本金 1U。低于盘口最小份额的成交以平台接受为前提，非实盘确认。';
  function strictBlock(spec, meta) {
    // Only fixed-cap families admit a bound before a signal. T093 is dynamic.
    if (!spec || spec.family === 'T093' || typeof spec.strictCap !== 'boolean' || meta?.status !== 'ready') return '';
    const sides = ['UP','DOWN'].map(side => meta.limits?.[side]);
    const bounds = sides.map(b => {
      const tick = Number(b?.tickSize), minimum = Number(b?.minShares);
      if (!([.1,.01,.005,.0025,.001,.0001].includes(tick) && Number.isFinite(minimum) && minimum > 0)) return null;
      const cap = (Math.round(.5 / tick) - Number(spec.strictCap)) * tick;
      return cap * minimum > 1 + 1e-9 ? {cap, minimum} : null;
    });
    if (!bounds.every(Boolean)) return '';
    const amounts = [...new Set(bounds.map(({cap, minimum}) => `限价 ${cap.toFixed(4).replace(/0{1,2}$/, '')} × ${minimum} 份 = ${Number((cap*minimum).toFixed(6))}U`))];
    return `旧版严格检查：本场双侧首档 1U 均无法通过。${amounts.join(' / ')}（尚未计费）。拒绝不升档，重试也无法跨过门槛。`;
  }
  function executionRows(batch = {}, account = {}) {
    if (!principalMode(batch) && batch.executionProfile !== "v2-fok-v1") return "";
    const metadata = batch.executionMetadata || {}, order = account.position?.executionOrder || account.pending?.executionOrder;
    const rules = order?.rules || metadata, rejection = account.lastExecutionRejection;
    const state = { ready: "已就绪", waiting: "等待参数", expired: "参数已过期", failed: "读取失败" }[metadata.status] || "等待参数";
    return `<tr><th>本批次执行条件</th><td>FOK整单成交或零成交 · 限价内足额深度 · 无额外80%余量 · 无独立最大滑点限制</td></tr>
      ${principalMode(batch) ? `<tr><th>金额口径</th><td>${principalNote}${order ? ` 编码本金 ${esc(order.principal)}U ＋ 费用预留 ${esc(order.feeReserve)}U，合计上限 ${esc(order.budget)}U。` : ''}</td></tr>` : ''}
      <tr><th>公开执行参数</th><td>${esc(state)} · 费率参数${esc(rules.rate ?? "—")} / 指数${esc(rules.exponent ?? "—")}${order ? ` · 价格步长${esc(rules.tickSize)} · 最小${esc(rules.minShares)}份 · 原编码${esc(order.shares)}份` : ""}${metadata.reason ? ` · ${esc(metadata.reason)}` : ""}</td></tr>
      <tr><th>最近执行拒绝</th><td>${rejection ? `${esc(rejection.reason)} · 档位${Number(rejection.stepBefore) + 1}→${Number(rejection.stepAfter) + 1}（未推进）` : "暂无执行拒绝"}。未成交不计胜负、不扣本金。</td></tr>
      ${rejection?.rules ? `<tr><th>拒绝时的参数</th><td>${esc(rejection.side)} · 步长 ${esc(rejection.rules.tickSize)} · 最小 ${esc(rejection.rules.minShares)}份 · 费率系数 ${esc(rejection.rules.rate)} / 指数 ${esc(rejection.rules.exponent)}</td></tr>` : ''}`;
  }
  function retryRows(batch = {}, account = {}) {
    if (!batch.retryPolicy) return "";
    const s = account.retryStats || {}, r = account.retry, groups = account.retryAttribution || {};
    const n = (v, d = 0) => v == null ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: d });
    const at = (us) => us ? new Date(Number(us) / 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "—";
    const phase = { active: "等待新盘口或执行", paused: "条件失效，等待恢复", ended: "本场重试结束", filled: "本场已成交" }[r?.phase] || "等待本场首次信号";
    return `<p class="candidate-note">${esc(batch.retryPolicyLabel)} · ${esc(phase)} · 有效条件检查${n(s.checks)}次 · ${principalMode(batch) ? "已模拟编码" : "已编码提交"}${n(s.submissions)}次 · ${principalMode(batch) ? "编码后未模拟成交" : "明确零成交"}${n(s.zeroFills)}次 · 成交${n(s.filledMarkets)}场</p>
      <details data-fold="${esc(batch.batchId + ':' + account.id)}:retry"><summary>重试进度与成交归因</summary><p class="candidate-note">同方向重新验证全部条件，至少间隔1秒且有新盘口才再次尝试。未成交不计胜负、不升档；本场最多成交一单。深度或编码检查被拒${n(s.rejectedChecks)}次，与提交后零成交分开统计。</p>
      <div class="table-scroll"><table class="candidate-table"><tbody>
      <tr><th>本次机会</th><td>${r ? `${esc(r.marketId)} · ${esc(r.side)} · 第${n(r.segment)}段 · 已提交${n(r.attempts)}次${r.lastReason ? ` · ${esc(r.lastReason)}` : ""}` : "尚未出现有效机会"}</td></tr>
      <tr><th>首机会 → 成交</th><td>${at(r?.firstOpportunityUs)} → ${at(r?.filledUs)}${r?.filledUs ? ` · 等待${n((r.filledUs-r.firstOpportunityUs)/1000000, 3)}秒` : ""}</td></tr>
      <tr><th>价格变化</th><td>首机会卖一${esc(r?.firstAsk ?? "—")} → 最近检查卖一${esc(r?.lastAsk ?? "—")} · 成交VWAP ${esc(r?.filledVwap ?? "—")}</td></tr></tbody></table></div>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>成交来源</th><th>成交 / 胜负</th><th>胜率</th><th>已结算净收益</th><th>最长连亏</th><th>最大回撤</th></tr></thead><tbody>${[["first", "首次即成交"], ["continuous", "连续满足时重试成交"], ["resumed", "条件失效恢复后成交"]].map(([key, label]) => { const g = groups[key] || {}, settled = Number(g.wins || 0)+Number(g.losses || 0); return `<tr><td>${label}</td><td>${n(g.fills)}场 · ${n(g.wins)}胜 / ${n(g.losses)}负</td><td>${settled ? `${n(100*Number(g.wins)/settled, 2)}%` : "—"}</td><td>${n(g.pnl, 3)}U</td><td>${n(g.maxLossStreak)}</td><td>${n(g.maxDrawdown, 3)}U</td></tr>`; }).join("")}</tbody></table></div><p class="candidate-note">归因按成交来源拆分，使用共享账户当时的实际下注金额。分组回撤和连亏只统计该组已结算交易；账户整体指标见上方。</p></details>`;
  }
  function opportunityComparison(batch, batches, rule, sizing) {
    if (!batch.opportunityGroup) return "";
    const peers = batches.filter((b) => b.opportunityGroup === batch.opportunityGroup);
    if (peers.length < 2) return "";
    const n = (v, d = 0) => v == null ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: d });
    const rows = peers.map((b) => {
      const a = (b.accounts || b.comparisonAccounts || []).find((a) => a.rule === rule && a.sizing === sizing);
      const settled = Number(a?.wins || 0)+Number(a?.losses || 0);
      const started = a?.startedUs ? `<br>启用：${esc(new Date(Number(a.startedUs)/1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }))}` : "";
      return `<tr><td>${esc(b.retryPolicyLabel || "首次机会，不补单")} · ${esc(executionLabel(b.executionDelayMs))}${started}</td>${a ? `<td>${n(a.fills)}场 · ${n(a.wins)}胜 / ${n(a.losses)}负</td><td>${settled ? `${n(100*Number(a.wins)/settled, 2)}%` : "—"}</td><td>${n(a.pnl, 3)}U</td><td>${n(a.maxLossStreak)}</td><td>${n(a.maxDrawdown, 3)}U</td>` : '<td colspan="5">等待该观察数据</td>'}</tr>`;
    }).join("");
    return `<details data-fold="${esc(batch.opportunityGroup + ':' + rule + ':' + sizing)}:opportunities"><summary>首次机会 / 连续重试 / 条件恢复对照</summary><p class="candidate-note">各批次独立记账，从各自启用时开始观察；启用时间不同会影响样本数。新方法重试版从检查点起逐秒重新计算，是独立规则。</p><div class="table-scroll"><table class="candidate-table"><thead><tr><th>机会规则</th><th>成交 / 胜负</th><th>胜率</th><th>已结算净收益</th><th>最长连亏</th><th>最大回撤</th></tr></thead><tbody>${rows}</tbody></table></div></details>`;
  }
  const exportAPI = { exportMount, exportFilename, downloadStrategy, handleExport, batchLabel, observationCohorts, executionLabel, resolveCohortSource, isNewMethods, strictBlock, executionRows, retryRows, opportunityComparison };
  root.InventoryStrategyExport = exportAPI;
  if (typeof module !== "undefined" && module.exports) module.exports = exportAPI;
  if (typeof document === "undefined" || !$("inventory-rows")) return;
  const num = (v, digits = 2) => v == null ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: digits });
  const money = (v) => v == null ? "—" : `${Number(v) >= 0 ? "+" : ""}${num(v, 3)}U`;
  const stamp = (us) => us ? new Date(Number(us) / 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "—";
  const UI = window.PaperUI;
  let latest, group = "all", sizing = "martin11", cohortId = "all", method = "base", page = 1, pageSize = 30, renderedGroups = "", renderedRows = "";
  const expanded = new Set();
  const gaps=window.GapPaths?.bind('inventory',()=>{page=1;if(latest)render(latest);});
  const methods = { base: '原模拟 · 300毫秒', slow: '原模拟 · 1秒（新方法）',
    'principal-fok': '新版 · 本金首次FOK', 'principal-continuous': '新版 · 本金连续满足重试', 'principal-resume': '新版 · 本金恢复后重试',
    fok: '旧版严格 · V2首次FOK', continuous: '旧版严格 · 连续满足重试', resume: '旧版严格 · 恢复后重试' };
  methods.reserve = 'WS优先 · REST备用首次FOK（原81）';
  const methodOf = b => principalMode(b) ? `principal-${b.retryPolicy || 'fok'}` : b.bookPolicy === 'paper-rest-fok-v1' ? 'reserve' : b.retryPolicy || (b.executionProfile ? 'fok' : Number(b.executionDelayMs) === 1000 ? 'slow' : 'base');
  window.inventoryStateSource = () => `rank:${method}:${sizing}:${[...expanded].join(',')}`;
  function refresh() { if (window.dispatchEvent) window.dispatchEvent(new CustomEvent('monitor-tab-change')); }
  const labels = { ACCOUNT_STARTED: "账户启用", ATTEMPT: "生成订单意图", ORDER_ENCODED: "FOK份额编码", FILLED: "成交", NO_FILL: "未成交", RESIZE_REJECTED: "金额深度不足", SETTLED: "结算", DATA_GAP: "数据断档", TRIGGER_SEEN: "触发信号", WINDOW_ENDED: "跟随窗口结束", BANKROLL_STOP: "余额停止", RETRY_STARTED: "本场重试观察开始", RETRY_PAUSED: "条件失效暂停", RETRY_RESUMED: "条件恢复", RETRY_ENDED: "本场重试结束" };

  function chooseGroup(key, focus = false) {
    group = key;
    page = 1;
    document.querySelectorAll("#inventory-categories button").forEach((button) => {
      button.setAttribute("aria-selected", String(button.dataset.group === group));
      button.tabIndex = button.dataset.group === group ? 0 : -1;
      if (button.dataset.group === group) {
        $("inventory-group-panel").setAttribute("aria-labelledby", button.id);
        $("inventory-group-panel").removeAttribute("aria-label");
        if (focus) button.focus();
      }
    });
    if (latest) render(latest);
  }

  $("inventory-categories").addEventListener("click", (e) => {
    const button = e.target.closest("button[data-group]");
    if (button) chooseGroup(button.dataset.group);
  });
  $("inventory-categories").addEventListener("keydown", (e) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
    const buttons = [...$("inventory-categories").querySelectorAll("button")];
    const index = buttons.indexOf(e.target);
    if (index < 0) return;
    e.preventDefault();
    const next = e.key === "Home" ? 0 : e.key === "End" ? buttons.length - 1 : (index + (e.key === "ArrowRight" ? 1 : -1) + buttons.length) % buttons.length;
    chooseGroup(buttons[next].dataset.group, true);
  });
  document.querySelectorAll('input[name="inventory-sizing"]').forEach((input) => input.addEventListener("change", () => {
    sizing = input.value; page = 1; expanded.clear();
    refresh();
    if (latest) render(latest);
  }));
  $("inventory-search").addEventListener("input", () => { page = 1; if (latest) render(latest); });
  $("inventory-sort").addEventListener("change", () => { page = 1; if (latest) render(latest); });
  $("inventory-source").addEventListener("change", () => {
    cohortId = $("inventory-source").value;
    if (cohortId === 'inventory' && method === 'slow') method = 'base';
    if (!['all','inventory'].includes(cohortId) && method === 'reserve') method = 'base';
    group = 'all'; page = 1; expanded.clear(); renderedGroups = '';
    refresh(); if (latest) render(latest);
  });
  $("inventory-execution").addEventListener("change", () => {
    const value = $("inventory-execution").value;
    method = Object.hasOwn(methods, value) ? value : methodOf(latest.paperBatches.batches.find(b => b.batchId === value) || {});
    page = 1; expanded.clear(); refresh(); if (latest) render(latest);
  });
  UI.bindFilters("inventory", (action) => {
    if (action === 'reset') { group = 'all'; renderedGroups = ''; gaps?.reset(); }
    page = 1; if (latest) render(latest);
  });
  $("inventory-pagination").innerHTML = UI.pagerMarkup("inventory");
  const updatePager = UI.bindPager("inventory", (next, size) => { page = next; pageSize = size; expanded.clear(); if (latest) render(latest); });
  $("inventory-rows").addEventListener("click", (e) => {
    const exportButton = e.target.closest("button[data-export-strategy]");
    if (exportButton) { handleExport(exportButton); return; }
    const button = e.target.closest("button[data-rule]");
    if (!button) return;
    const rule = button.dataset.rule;
    if (expanded.has(rule)) expanded.delete(rule); else expanded.add(rule);
    refresh();
    if (latest) render(latest);
  });

  function familyOf(b) {
    if (!b.executionProfile) return b.executionGroupId || b.batchId;
    return isNewMethods(b) ? 'new-methods-20261206' : 'inventory';
  }
  function ledgers(state) {
    return [{ ...state.candidateInventory, batchId: 'inventory', label: '原81条保留参数' }, ...(state.paperBatches?.batches || [])];
  }
  function metadataText(m) {
    if (m?.status !== 'ready') return `FOK参数${({failed:'读取失败',expired:'过期'})[m?.status] || '等待中'}${m?.reason ? ` · ${m.reason}` : ''}`;
    const limits = Object.entries(m.limits || {}).map(([s, b]) => `${s} 步长 ${b.tickSize} / 最小 ${b.minShares}份`);
    return `本场FOK参数 · 费率系数 ${m.rate} / 指数 ${m.exponent} · ${limits.join(' · ')} · 采集于 ${stamp(m.atUs)}`;
  }
  const rejectionLabels = { minimum_principal:'低于假设最低本金', reserve_balance:'余额不足以覆盖手续费预留', minimum_shares:'低于最小份额', insufficient_depth:'深度不足', metadata_unavailable:'参数不可用',
    metadata_stale:'参数过期或晚于决策', invalid_metadata:'参数无效', unsupported_tick:'步长不支持', rules_changed:'执行参数变化',
    encoding_precision:'编码精度', budget_exceeded:'超过预算', fok_not_filled:'FOK未能整单成交', execution_rejected:'执行检查未通过' };
  function rejectionSummary(rows) {
    const counts = {};
    for (const a of rows) for (const [k,v] of Object.entries(a.rejectionCounts || {})) counts[k] = (counts[k] || 0) + Number(v);
    return Object.entries(counts).sort((a,b) => b[1]-a[1]).map(([code,n]) => `${rejectionLabels[code] || code} ${n}次`).join(' · ');
  }
  function comparisonTable(c, rule) {
    const peers = ledgers(latest).filter(b => familyOf(b) === familyOf(c));
    const hasPrincipal = peers.some(principalMode);
    const keys = ['base', ...(isNewMethods(c) ? ['slow'] : []),
      ...(hasPrincipal ? ['principal-fok','principal-continuous','principal-resume'] : []), 'fok', 'continuous', 'resume'];
    if (peers.some(b => methodOf(b) === 'reserve')) keys.push('reserve');
    const rows = keys.map(key => {
      const b = peers.find(b => methodOf(b) === key);
      const a = (b?.accounts || b?.comparisonAccounts || []).find(a => a.rule === rule && a.sizing === sizing);
      const error = b?.runtimeError || b?.failure || latest.paperBatches?.errors?.[b?.batchId];
      const name = `<th scope="row">${methods[key]}${key === method ? '（当前）' : ''}</th>`;
      if (!a) return `<tr>${name}<td colspan="6">${esc(error || (b ? '无账户数据' : '未配置该对照'))}</td></tr>`;
      const settled = Number(a.wins || 0) + Number(a.losses || 0);
      const r = a.lastExecutionRejection, meta = b.executionMetadata;
      const notes = [error, a.conditionalFills && `其中 ${num(a.conditionalFills,0)} 笔低于标注份额，假设平台接受`, a.reason, r && !a.reason?.includes(r.reason) && `最近拒绝 ${stamp(r.atUs)} · ${r.reason}`, rejectionSummary([a]),
        a.retryStats && `检查被拒 ${a.retryStats.rejectedChecks}次，编码后零成交 ${a.retryStats.zeroFills}次`,
        b.executionProfile && meta?.status !== 'ready' && metadataText(meta)].filter(Boolean);
      return `<tr>${name}<td>${stamp(a.startedUs)}<br>至 ${stamp(b.observedAtUs)}</td>
        <td>${num(a.fills,0)}笔 · ${num(a.wins,0)}胜 / ${num(a.losses,0)}负<br>未成交 ${num(a.noFills,0)}次</td>
        <td>${settled ? money(a.pnl) : '暂无结算'}</td><td>${settled ? `${num(a.maxDrawdown,3)}U` : '—'}</td><td>${settled ? num(a.maxLossStreak,0) : '—'}</td>
        <td>${notes.map(esc).join('<br>') || '暂无原因记录'}</td></tr>`;
    }).join('');
    const meta = peers.find(b => b.executionProfile && b.executionMetadata)?.executionMetadata;
    const blocked = peers.some(b => b.executionProfile === 'v2-fok-v1') && strictBlock(c.definitions?.find(d => d.id === rule), meta);
    return `<section class="execution-comparison"><h4>执行方式对照${isNewMethods(c) ? ' · 同一策略的300毫秒 / 1秒对照' : ''}</h4>
      ${blocked ? `<p class="execution-warning"><strong>${esc(blocked)}</strong></p>` : ''}
      ${hasPrincipal ? `<p class="candidate-note">${principalNote} 原有账户不变，不自动补资。</p>` : ''}
      ${meta ? `<p class="candidate-note">${esc(metadataText(meta))}。最小份额取自本场盘口，用作模拟检查，历史拒绝以当时记录为准。</p>` : ''}
      <p class="candidate-note">每行独立记账，观察期可能不同。未成交不计胜负，不推进档位。新方法重试从检查点起逐秒重验条件。</p>
      <div class="table-scroll" tabindex="0"><table class="candidate-table"><thead><tr><th>方式</th><th>启用 / 截止（北京）</th><th>成交 / 未成交</th><th>已结算收益</th><th>最大回撤</th><th>最长连亏</th><th>当前状态与拒绝原因</th></tr></thead><tbody>${rows}</tbody></table></div></section>`;
  }

  function hasComparison(rule) {
    return !latest.stateView || latest.stateView.source.split(':')[3]?.split(',').includes(rule);
  }

  function detailMarkup(c, selected) {
    const source = c.batchId;
    const a = (c.accounts || []).find((x) => x.rule === selected && x.sizing === sizing);
    const d = (c.definitions || []).find((x) => x.id === selected);
    const pending = !hasComparison(selected);
    const section = `<section class="row-detail" aria-label="${esc(d?.name || a?.name || selected)}详情"${pending ? ` data-waiting-comparison="${esc(selected)}"` : ''}>`;
    if (pending) {
      // Start the independent history read in parallel with the richer SSE
      // projection. The persistent account node survives its arrival.
      return `${section}<p role="status">正在加载本策略的独立执行对照…</p>${a?.id ? UI.accountMount(source, a) : ''}</section>`;
    }
    if (!a || !d) return "";
    const h = d.historical || {}, p = a.position, up = a.byOutcome?.UP || {}, down = a.byOutcome?.DOWN || {};
    const events = (c.recentEvents || []).filter((e) => e.accountId === a.id).reverse().slice(0, 12);
    const historical = h.n != null ? `${num(h.n, 0)}笔 · 历史净收益${money(h.netPnl)} · 连续段最长连亏${num(h.maxSegmentLosses, 0)} / 跨断档${num(h.maxLosses, 0)}。仅为历史参数筛选，未计入上表新统计。` : "历史筛选依据保留在本批次冻结规则中；回测结果未写入本页账户。";
    return `${section}<h3>${esc(d.name)} · ${sizing === "fixed" ? "固定1U" : "11级倍投"}</h3>
      ${window.GapPaths?.render(a)||''}
      ${c.executionProfile ? `<p class="candidate-note">${esc(c.exportDisabledReason)} 不发送真实订单，执行结果仍是盘口快照模拟。</p>` : isNewMethods(c, d) ? '<p class="candidate-note">新方法候选目前用于纸上验证；接入实盘前仍需独立适配并验证执行，暂不提供实盘策略包导出。</p>' : exportMount(source, d.id, sizing)}
      ${comparisonTable(c, selected)}
      ${UI.accountMount(source, a, c.recentEvents)}
      ${retryRows(c, a)}
      ${sizing==='martin11' && (source==='inventory'||source.startsWith('new-methods-')&&source.endsWith('-d300'))?`<a href="#partners" data-find-partner="${esc(source+'/'+d.id)}">寻找搭档</a>`:''}
      <details data-fold="${esc(source + ':' + a.id)}:rules"><summary>策略规则、成交口径与历史参考</summary>
      ${source === "inventory" ? window.InventoryRules.rule(d.id, c.fingerprint) + window.InventoryRules.shared(sizing, c.fingerprint, `inventory:${d.id}`) : `<div data-persist-key="rules:${esc(source + ':' + a.id)}" data-rule-source="${esc(source)}" data-rule-id="${esc(d.id)}" data-rule-sizing="${esc(sizing)}"><p role="status">正在读取该批次冻结规则…</p></div>`}
      <p>UP / DOWN共享本账户；账户启用：${stamp(a.startedUs)}。</p>
      <div class="table-scroll"><table class="candidate-table"><tbody>
      <tr><th>收益核对</th><td>赢单重置 ${money(a.completedPnl)} ＋ 断档 ${money(a.gapPnl)} ＋ 失败轮 ${money(a.failurePnl)} ＋ 余额停止 ${money(a.stopPnl)} ＋ 未完成已结算 ${money(a.unfinishedPnl)} ＝ ${money(a.pnl)}</td></tr>
      <tr><th>轮次</th><td>赢单重置${a.completedRounds}轮，其中整轮仍亏${a.negativeWinCycles}轮；断档中断${a.gapRounds}轮；${sizing === "fixed" ? "固定1U不适用11档失败轮" : `11档失败${a.capLossCycles}轮`}</td></tr>
      <tr><th>资金 / 费用</th><td>可用 ${num(a.cash)}U · 累计投入 ${num(a.spent)}U · 模拟费 ${num(a.fees, 4)}U · 已结算最大回撤 ${num(a.maxDrawdown)}U</td></tr>
      ${executionRows(c, a)}
      <tr><th>方向拆分</th><td>UP ${num(up.wins, 0)}胜${num(up.losses, 0)}负 ${money(up.pnl)}；DOWN ${num(down.wins, 0)}胜${num(down.losses, 0)}负 ${money(down.pnl)}</td></tr>
      <tr><th>当前持仓</th><td>${p ? `${esc(p.side)} ${num(p.quantity)}份 · 投入${num(p.cost)}U · VWAP ${num(p.vwap, 4)} · 最坏价${num(p.worstPrice, 4)} · 滑点${num(p.slippage, 4)} · 实际延迟${num(p.actualDelayMs)}ms` : a.pending ? "模拟执行等待中" : "无未结算持仓"}</td></tr>
      <tr><th>历史筛选参考</th><td>${historical}</td></tr>
      </tbody></table></div>
      <p>当前原因：${esc(a.reason)}</p></details><details data-fold="${esc(source + ':' + a.id)}:events"><summary>最近账户事件（完整成交记录见上方账本明细）</summary>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>北京时间</th><th>最近事件</th><th>方向 / 市场</th><th>数值 / 原因</th></tr></thead><tbody>${events.length ? events.map((e) => `<tr><td>${stamp(e.atUs)}</td><td>${esc(labels[e.type] || e.type)}</td><td>${esc(e.side || "—")}<br>${esc(e.marketId || "—")}</td><td>${e.pnl != null ? money(e.pnl) : e.vwap != null ? `VWAP ${num(e.vwap, 4)} · 滑点${num(e.slippage, 4)}` : esc(e.reason || (e.budget ? `${e.budget}U` : "—"))}${e.retry ? `<br>第${num(e.retry.attemptNo, 0)}次提交 · 第${num(e.retry.segment, 0)}段条件` : ""}</td></tr>`).join("") : '<tr><td colspan="4">暂无本账户最近事件；完整记录保存在独立账本。</td></tr>'}</tbody></table></div></details></section>`;
  }

  function render(state) {
    // Hidden tabs poll an overview without ranking rows. It is not a switch
    // to another ledger and must not tear down the open account forms.
    if (state.stateView?.view === 'overview') return;
    latest = state;
    const batches = state.paperBatches?.batches || [], cohorts = observationCohorts(batches);
    const books = ledgers(state);
    const options = [{ id: 'all', label: '全部策略' }, ...cohorts];
    const sourceName = options.find(o => o.id === cohortId)?.label || '所选批次';
    const setOptions = (node, list, selected) => {
      const html = list.map(o => `<option value="${esc(o.id)}">${esc(o.label)}</option>`).join('');
      if (node.dataset.options !== html) { node.innerHTML = html; node.dataset.options = html; }
      node.value = selected;
    };
    setOptions($('inventory-source'), options, cohortId);
    setOptions($('inventory-execution'), Object.entries(methods).filter(([id]) => id !== 'slow' || cohortId !== 'inventory')
      .filter(([id]) => !id.startsWith('principal-') || books.some(b => methodOf(b) === id))
      .filter(([id]) => id !== 'reserve' || ['all','inventory'].includes(cohortId))
      .map(([id,label]) => ({id,label})), method);
    const selected = books.filter(b => methodOf(b) === method && (cohortId === 'all'
      ? ['inventory', 'new-methods-20261206'].includes(familyOf(b)) : familyOf(b) === cohortId));
    const scope = state.stateView?.source;
    const loading = scope && !scope.startsWith(`rank:${method}:${sizing}:`);
    const errors = [...Object.entries(state.paperBatches?.errors || {}).map(([k,v]) => `${k} · ${v}`),
      state.candidateInventory?.runtimeError, ...selected.map(b => b.failure || b.runtimeError)].filter(Boolean);
    $('inventory-error').hidden = !errors.length;
    $('inventory-error').textContent = [...new Set(errors)].join(' / ');
    if (loading) {
      $('inventory-health').textContent = '正在切换执行方式或金额模式…';
      // Use the same cache as the final rows. Switching ledgers can yield
      // identical visible rows (including two empty filter results).
      UI.patch($('inventory-rows'), '<tr><td colspan="11">正在加载所选账户…</td></tr>');
      $('inventory-count').textContent = '正在加载';
      $('inventory-outcomes').textContent = $('inventory-coverage').textContent = '';
      renderedRows = ''; return;
    }
    const groups = { all: '全部' }, specs = new Map(), owners = new Map(), allAccounts = [];
    gaps?.fixed(sizing==='fixed');
    const funding=gaps?.read()||{};
    const coverage = [];
    for (const b of selected) {
      const source = b.batchId, name = familyOf(b) === 'inventory' ? '原81条' : isNewMethods(b) ? '新方法63条' : batchLabel(b);
      if (b.accounts?.length) Object.assign(groups, b.groups);
      for (const d of b.definitions || []) { specs.set(d.id, d); owners.set(d.id, b); }
      for (const a of b.accounts || []) if (a.sizing === sizing) {
        const account=window.GapPaths?.select(a,funding.funds)||a;
        const tag=a.gapPair && gaps ? ' · '+window.GapPaths.names[a.gapPair.state] : '';
        allAccounts.push(UI.accountMetrics({...account, source, batchId: source, batchLabel: name+tag}, b.observedAtUs || state.generatedAtUs));
      }
      const v = b.coverage || {};
      if (b.bookPolicy && b.accounts?.length) coverage.push(`REST 备用被选作盘口样本：UP ${num(v.reserveUPSeconds || 0,0)} 秒 · DOWN ${num(v.reserveDOWNSeconds || 0,0)} 秒（不代表下单或成交）`);
      coverage.push(!b.accounts?.length ? `${name} · ${b.failure || b.runtimeError || '无账户数据'}` :
        `${name} · ${stamp(b.firstRecordedUs)} 至 ${stamp(b.observedAtUs)} · 已记录${num(v.ticks,0)}秒 · 双边新鲜${num(v.freshBothBookSeconds,0)}秒 · 漏秒${num(v.missedSeconds,0)} · 断档${num(v.gaps,0)}次${state.generatedAtUs - b.observedAtUs > 60000000 ? ' · 最后记录超过60秒' : ''}`);
    }
    const feed = state.candidateFeed || {}, statuses = {live:'已连接',warming:'预热中',reconnecting:'重连中',synced:'有效',stale:'过期'};
    const indicator = state.candidateInventory?.indicators || {};
    const meta = selected.find(b => b.executionProfile && b.executionMetadata)?.executionMetadata;
    $('inventory-source-description').textContent = `${sourceName} · ${methods[method]} · 每条策略仅展示所选金额模式的独立账户。按各自启用时间统计，不回填历史成交。`;
    $('inventory-health').textContent = `Binance ${statuses[feed.status] || '等待行情'} · 校时${statuses[feed.timeSync?.status] || '等待'} · 多周期指标${statuses[indicator.status] || '等待'}${indicator.error ? ` · ${indicator.error}` : ''}${selected.some(b => b.executionProfile) ? ` · ${metadataText(meta)}` : ''}`;
    const slow = state.inventoryTiming?.lastSlow;
    if (slow) coverage.push(`本次运行采样间隔超过300ms共${state.inventoryTiming.slowCount}次，最近 ${stamp(slow.atUs)} · 间隔${slow.intervalMs}ms · 原81计算${slow.inventoryMs}ms · 其他批次${slow.batchesMs}ms · 各账本写盘累计${slow.journalMs}ms（可重叠）`);
    const gap = state.inventoryTiming?.lastGap, health = state.paperBookHealth;
    if (method === 'reserve') {
      coverage.push(selected.length ? '独立账本：卖盘推送新鲜时不挑价；缺失或过期才用已核验完整快照。仍按含费预算、整单和原风控检查。' : '未启用。需在纸上批次配置中开启 rest-fok-inventory-v1 并重启，会增加公开盘口查询流量。');
      if (health?.reserve) coverage.push([`本次备用查询 ${health.reserve.requests} 次`, ...Object.entries(health.reserve.checks).map(([s,x]) => `${s} ${stamp(x.atUs)} ${x.status}`)].join(' · '));
    }
    if (gap) coverage.push(`最近缺采 ${stamp(gap.atUs)} · 跳过${gap.missedSeconds}秒 · 唤醒超时${gap.wakeLateMs}ms · 校时时间与单调时间差${gap.clockShiftMs}ms · 推送${gap.wsMessages}条`);
    if (gap?.slowestBatch) coverage.push(`缺采前最慢计算 ${gap.slowestBatch} ${gap.slowestBatchMs}ms · 等待写盘及发布 ${gap.journalWaitMs}ms · 锁等待 ${gap.lockWaitMs}ms · 工作线程等待 ${gap.workerWaitMs}ms · 诊断 ${gap.diagnosticsMs}ms · 指标存盘 ${gap.checkpointMs}ms`);
    if (health?.lastRecovery) coverage.push(`行情恢复重订${health.lastRecovery.count}次 · 最近 ${stamp(health.lastRecovery.atUs)} · ${health.lastRecovery.reason}，持续${health.lastRecovery.durationMs}ms`);
    const checks = Object.values(health?.rest || {});
    if (checks.length) coverage.push('最近完整盘口核验（仅诊断） · ' + checks.map(x=>`${stamp(x.atUs)} ${x.side} ${x.status}`).join(' · '));
    $('inventory-coverage').textContent = coverage.join('\n');
    const sum = field => allAccounts.reduce((n,a) => n + Number(a[field] || 0), 0);
    const retrySum = field => allAccounts.reduce((n,a) => n + Number(a.retryStats?.[field] || 0), 0);
    const fills = sum('fills'), noFills = sum('noFills');
    const reasons = rejectionSummary(allAccounts);
    const notes = [`筛选前 ${allAccounts.length}本账户`, `成交 ${fills}笔`, `未成交 ${noFills}次`];
    if (selected.some(b => b.retryPolicy)) {
      notes.push(`检查被拒 ${retrySum('rejectedChecks')}次`, `已编码 ${retrySum('submissions')}次`, `编码后零成交 ${retrySum('zeroFills')}次`);
    }
    if (reasons) notes.push(reasons);
    const principal = selected.some(principalMode);
    if (principal) notes.push(principalNote, `其中 ${sum('conditionalFills')} 笔低于标注份额`);
    if (!fills && allAccounts.some(a => a.rejectionCounts?.minimum_shares)) notes.push('旧版严格检查会在模拟提交前拒绝不足份额的订单，不是平台零成交。展开策略查看首档门槛。');
    if (!fills && !noFills && !retrySum('rejectedChecks')) notes.push('尚无成交或明确拒单，查看各账户当前等待条件');
    $('inventory-outcomes').textContent = allAccounts.length ? notes.join(' · ') : '所选方式无可用账户，请检查批次配置与加载状态。';
    const definitions = [...specs.values()];
    if (!groups[group]) group = 'all';
    const groupsKey = JSON.stringify([groups, definitions.length]);
    if (groupsKey !== renderedGroups) {
      $("inventory-categories").innerHTML = Object.entries(groups).map(([key, label]) => `<button id="inventory-group-${esc(key)}" type="button" role="tab" aria-controls="inventory-group-panel" aria-selected="${key === group}" tabindex="${key === group ? 0 : -1}" data-group="${esc(key)}">${esc(label)}${key === "all" ? "" : ` · ${definitions.filter((d) => d.group === key).length}`}</button>`).join("");
      $("inventory-group-panel").setAttribute("aria-labelledby", `inventory-group-${group}`);
      renderedGroups = groupsKey;
    }
    const query = $("inventory-search").value.trim().toLowerCase();
    UI.updateFilterContext("inventory", allAccounts, sizing === "fixed", principal);
    const filters = UI.readFilters("inventory", sizing === "fixed");
    let shown = allAccounts.filter((a) => (sizing==='fixed'||!funding.pair||a.gapPair?.state===funding.pair) && (group === "all" || a.group === group) && `${a.rule} ${a.name}`.toLowerCase().includes(query) && UI.matchesFilters(a, filters));
    const order = $("inventory-sort").value;
    if (order === "pnl") shown.sort((a, b) => Number(b.pnl) - Number(a.pnl));
    if (order === "fills") shown.sort((a, b) => b.fills - a.fills);
    if (order === "streak") shown.sort((a, b) => a.maxSegmentLossStreak - b.maxSegmentLossStreak);
    $("inventory-count").textContent = `${sourceName} · ${methods[method]} · ${groups[group]} · ${sizing === "fixed" ? "固定1U" : "11级倍投"} · 匹配${shown.length} / ${allAccounts.length}条`;
    const capitals = [...new Set(allAccounts.map((a) => num(a.initialCapital, 0)))].join(" / ") || "—";
    $("inventory-capital").textContent = `${sizing === "fixed" ? `固定1U每本原账户本金${capitals}U，失败轮不适用。` : `11档每本原账户本金${capitals}U；失败账户始终保留，可切换查看全部。`}收益、回撤按已结算统计，策略间不合并收益。`;
    const paged = UI.paginate(shown, page, pageSize); page = paged.page; updatePager(paged);
    const rows = paged.rows.map((a) => {
      const d = specs.get(a.rule), p = a.position, c = owners.get(a.rule);
      const error = c?.failure || c?.runtimeError || state.paperBatches?.errors?.[a.source];
      const why = a.lastExecutionRejection;
      const open = expanded.has(a.rule), detailId = `inventory-detail-${a.rule}`;
      const ranges = d?.askMin != null && d?.askMax != null ? `卖一${num(d.askMin)}–${num(d.askMax)} · 余${num(d.maxRemaining)}–${num(d.minRemaining)}s` : "入场条件详见本策略冻结规则";
      const ladder = sizing !== "fixed";
      return `<tr class="${open ? "is-expanded" : ""}"><th scope="row"><button type="button" class="inventory-rule" data-rule="${esc(a.rule)}" aria-expanded="${open}" aria-controls="${esc(detailId)}"><span class="row-chevron" aria-hidden="true">›</span>${esc(a.name)}</button><span class="inventory-sub">${esc(a.rule)}${d?.classification === "conditional" ? " · 条件候选" : ""}<br>${esc(ranges)}<br>${esc(a.batchLabel)} · ${methods[method]}</span></th><td>${a.fills}笔${a.conditionalFills ? `<span class="inventory-sub">其中条件模拟 ${num(a.conditionalFills,0)}笔</span>` : ""}<br>${a.wins}胜 / ${a.losses}负</td><td>${a.winRate == null ? "—" : `${num(a.winRate * 100, 1)}%`}</td>
        <td>${money(a.completedPnl)}<span class="inventory-sub">${a.completedRounds}轮${ladder && a.negativeWinCycles ? ` · 仍亏${a.negativeWinCycles}轮` : ""}</span></td>
        <td>${money(a.gapPnl)}${ladder && a.gapRounds ? `<span class="inventory-sub">中断 ${a.gapRounds} 轮</span>` : ""}</td>
        <td>${money(a.unfinishedPnl)}${ladder && a.cycleTrades ? `<span class="inventory-sub">本轮已结 ${a.cycleTrades} 笔</span>` : ""}</td>
        <td>${money(a.pnl)}<span class="inventory-sub">本金收益率 ${UI.pct(a.roiPct)}<br>最大回撤 ${num(a.maxDrawdown, 3)}U / ${UI.pct(a.maxDrawdownPct)}</span></td>
        <td>${a.maxSegmentLossStreak} / ${a.maxLossStreak}${a.lossStreak==null?"":`<span class="inventory-sub">当前连亏 ${num(a.lossStreak,0)} 笔</span>`}</td>
        <td>${a.stopped || a.failureStopped ? "已停" : `${num(a.nextBudget)}U${principal ? "本金" : ""}`}<br>${num(a.maxBudget)}U${principal ? "含预留" : ""}</td>
        <td>${num(a.noFills,0)}${why ? `<span class="inventory-sub">${esc(rejectionLabels[why.code] || "有拒绝记录")}</span>` : ""}</td><td>${a.failureStopped ? "11档失败停止" : a.stopped ? "余额停止" : p ? `持有${esc(p.side)} · ${num(p.cost)}U` : a.pending ? "待执行" : "等待信号"}<span class="inventory-sub">${esc(error ? "模块暂停" : a.reason)}${why && !a.fills && !a.reason?.includes(why.reason) ? `<br>最近拒绝 · ${esc(why.reason)}` : ""}</span></td></tr><tr id="${esc(detailId)}" class="detail-row" ${open ? "" : "hidden"}><td colspan="11">${open && c ? detailMarkup(c, a.rule) : ""}</td></tr>`;
    }).join("") || `<tr><td colspan="11">${allAccounts.length ? '没有匹配账户。搜索、分类和联合条件会保留，可点击“清空条件 · 查看全部”。' : '未加载到所选账户，请查看上方批次状态。'}</td></tr>`;
    if (rows !== renderedRows) {
      const active = $("inventory-rows").contains(document.activeElement) ? document.activeElement : null;
      const focusedRule = active?.dataset.rule, focusedSummary = active?.dataset.rulesSummary;
      // The execution comparison arrives independently above the account.
      // Anchor only the last arriving section the user has scrolled past.
      let restorePosition;
      for (const waiting of $("inventory-rows").querySelectorAll('[data-waiting-comparison]')) {
        if (hasComparison(waiting.dataset.waitingComparison)) {
          restorePosition = UI.keepReadingPosition?.(waiting.querySelector('[data-account-id]'), 'top') || restorePosition;
        }
      }
      UI.patch($("inventory-rows"), rows);
      renderedRows = rows;
      if (focusedRule) [...$("inventory-rows").querySelectorAll("button[data-rule]")].find((b) => b.dataset.rule === focusedRule)?.focus({ preventScroll: true });
      if (focusedSummary) [...$("inventory-rows").querySelectorAll("summary[data-rules-summary]")].find((s) => s.dataset.rulesSummary === focusedSummary)?.focus({ preventScroll: true });
      restorePosition?.();
    }
    UI.refreshAccounts($("inventory-rows"));
    UI.refreshRules($("inventory-rows"));
    $("inventory-version").textContent = selected.map(b => `${b.label} · ${b.version || "—"} · 指纹 ${b.fingerprint || "—"}`).join(" / ");
  }
  window.renderInventory = render;
  window.addEventListener("inventory-rules-updated", () => { if (latest) render(latest); });
  window.inventoryConnectionLost = () => { $("inventory-health").textContent = "页面加载异常，表格可能为上次收到的状态，正在重试。"; };
})(typeof window !== "undefined" ? window : globalThis);
