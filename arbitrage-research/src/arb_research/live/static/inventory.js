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
  const exportAPI = { exportMount, exportFilename, downloadStrategy, handleExport };
  root.InventoryStrategyExport = exportAPI;
  if (typeof module !== "undefined" && module.exports) module.exports = exportAPI;
  if (typeof document === "undefined" || !$("inventory-rows")) return;
  const num = (v, digits = 2) => v == null ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: digits });
  const money = (v) => v == null ? "—" : `${Number(v) >= 0 ? "+" : ""}${num(v, 3)}U`;
  const stamp = (us) => us ? new Date(Number(us) / 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "—";
  const UI = window.PaperUI;
  let latest, group = "all", sizing = "martin11", source = "inventory", page = 1, pageSize = 30, renderedGroups = "", renderedRows = "";
  const expanded = new Set();
  const labels = { ACCOUNT_STARTED: "账户启用", ATTEMPT: "提交", FILLED: "成交", NO_FILL: "未成交", RESIZE_REJECTED: "金额深度不足", SETTLED: "结算", DATA_GAP: "数据断档", TRIGGER_SEEN: "触发信号", WINDOW_ENDED: "跟随窗口结束", BANKROLL_STOP: "余额停止" };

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
    if (latest) render(latest);
  }));
  $("inventory-search").addEventListener("input", () => { page = 1; if (latest) render(latest); });
  $("inventory-sort").addEventListener("change", () => { page = 1; if (latest) render(latest); });
  $("inventory-source").addEventListener("change", () => { source = $("inventory-source").value; group = "all"; page = 1; expanded.clear(); renderedGroups = ""; if (latest) render(latest); });
  UI.bindFilters("inventory", () => { page = 1; if (latest) render(latest); });
  $("inventory-pagination").innerHTML = UI.pagerMarkup("inventory");
  const updatePager = UI.bindPager("inventory", (next, size) => { page = next; pageSize = size; expanded.clear(); if (latest) render(latest); });
  $("inventory-rows").addEventListener("click", (e) => {
    const exportButton = e.target.closest("button[data-export-strategy]");
    if (exportButton) { handleExport(exportButton); return; }
    const button = e.target.closest("button[data-rule]");
    if (!button) return;
    const rule = button.dataset.rule;
    if (expanded.has(rule)) expanded.delete(rule); else expanded.add(rule);
    if (latest) render(latest);
  });

  function detailMarkup(c, selected) {
    const a = (c.accounts || []).find((x) => x.rule === selected && x.sizing === sizing);
    const d = (c.definitions || []).find((x) => x.id === selected);
    if (!a || !d) return "";
    const h = d.historical || {}, p = a.position, up = a.byOutcome?.UP || {}, down = a.byOutcome?.DOWN || {};
    const events = (c.recentEvents || []).filter((e) => e.accountId === a.id).reverse().slice(0, 12);
    return `<section class="row-detail" aria-label="${esc(d.name)}详情"><h3>${esc(d.name)} · ${sizing === "fixed" ? "固定1U" : "11级倍投"}</h3>
      ${exportMount(source, d.id, sizing)}
      ${UI.accountMount(source, a)}
      <details data-fold="${esc(source + ':' + a.id)}:rules"><summary>策略规则、成交口径与历史参考</summary>
      ${source === "inventory" ? window.InventoryRules.rule(d.id, c.fingerprint) + window.InventoryRules.shared(sizing, c.fingerprint, `inventory:${d.id}`) : `<div data-persist-key="rules:${esc(source + ':' + a.id)}" data-rule-source="${esc(source)}" data-rule-id="${esc(d.id)}" data-rule-sizing="${esc(sizing)}"><p role="status">正在读取该批次冻结规则…</p></div>`}
      <p>UP / DOWN共享本账户；账户启用：${stamp(a.startedUs)}。</p>
      <div class="table-scroll"><table class="candidate-table"><tbody>
      <tr><th>收益核对</th><td>赢单重置 ${money(a.completedPnl)} ＋ 断档 ${money(a.gapPnl)} ＋ 失败轮 ${money(a.failurePnl)} ＋ 余额停止 ${money(a.stopPnl)} ＋ 未完成已结算 ${money(a.unfinishedPnl)} ＝ ${money(a.pnl)}</td></tr>
      <tr><th>轮次</th><td>赢单重置${a.completedRounds}轮，其中整轮仍亏${a.negativeWinCycles}轮；断档中断${a.gapRounds}轮；${sizing === "fixed" ? "固定1U不适用11档失败轮" : `11档失败${a.capLossCycles}轮`}</td></tr>
      <tr><th>资金 / 费用</th><td>可用 ${num(a.cash)}U · 累计投入 ${num(a.spent)}U · 模拟费 ${num(a.fees, 4)}U · 已结算最大回撤 ${num(a.maxDrawdown)}U</td></tr>
      <tr><th>方向拆分</th><td>UP ${up.wins}胜${up.losses}负 ${money(up.pnl)}；DOWN ${down.wins}胜${down.losses}负 ${money(down.pnl)}</td></tr>
      <tr><th>当前持仓</th><td>${p ? `${esc(p.side)} ${num(p.quantity)}份 · 投入${num(p.cost)}U · VWAP ${num(p.vwap, 4)} · 最坏价${num(p.worstPrice, 4)} · 滑点${num(p.slippage, 4)} · 实际延迟${num(p.actualDelayMs)}ms` : a.pending ? "模拟执行等待中" : "无未结算持仓"}</td></tr>
      <tr><th>历史筛选参考</th><td>${num(h.n, 0)}笔 · 历史净收益${money(h.netPnl)} · 连续段最长连亏${h.maxSegmentLosses} / 跨断档${h.maxLosses}。仅为历史参数筛选，未计入上表新统计。</td></tr>
      </tbody></table></div>
      <p>当前原因：${esc(a.reason)}</p></details><details data-fold="${esc(source + ':' + a.id)}:events"><summary>最近账户事件（完整成交记录见上方账本明细）</summary>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>北京时间</th><th>最近事件</th><th>方向 / 市场</th><th>数值 / 原因</th></tr></thead><tbody>${events.length ? events.map((e) => `<tr><td>${stamp(e.atUs)}</td><td>${esc(labels[e.type] || e.type)}</td><td>${esc(e.side || "—")}<br>${esc(e.marketId || "—")}</td><td>${e.pnl != null ? money(e.pnl) : e.vwap != null ? `VWAP ${num(e.vwap, 4)} · 滑点${num(e.slippage, 4)}` : esc(e.reason || (e.budget ? `${e.budget}U` : "—"))}</td></tr>`).join("") : '<tr><td colspan="4">暂无本账户最近事件；完整记录保存在独立账本。</td></tr>'}</tbody></table></div></details></section>`;
  }

  function render(state) {
    latest = state;
    const batches = state.paperBatches?.batches || [];
    const sourceOptions = '<option value="inventory">原81条保留参数 · 旧账本</option>' + batches.map((b) => `<option value="${esc(b.batchId)}">${esc(b.label || b.batchId)} · 独立批次</option>`).join("");
    if ($("inventory-source").dataset.options !== sourceOptions) { $("inventory-source").innerHTML = sourceOptions; $("inventory-source").value = source; $("inventory-source").dataset.options = sourceOptions; }
    const c = source === "inventory" ? state.candidateInventory || {} : batches.find((b) => b.batchId === source) || {};
    const definitions = c.definitions || [], accounts = c.accounts || [];
    $("inventory-source-description").textContent = source === "inventory" ? "原81条保留参数（80条严格筛选＋4／2条件候选）沿用原账本；从各自启用时开始统计，历史回测收益未写入账户。" : `${c.label || source} · ${definitions.length}条冻结参数 / ${accounts.length}本独立账户。与原81条保留参数分别统计，参数与执行模型请展开查看本批次规则。`;
    const error = c.runtimeError || c.failure;
    $("inventory-error").hidden = !error;
    $("inventory-error").textContent = error || "";
    const feed = state.candidates?.feed || {}, clock = feed.timeSync || {}, indicator = c.indicators || {};
    const statuses = { live: "已连接", warming: "预热中", reconnecting: "重连中", starting: "连接中", synced: "有效", stale: "过期", pending: "等待" };
    $("inventory-health").textContent = !c.enabled ? "新增模块尚未启用" : `${definitions.length}条参数 / ${accounts.length}本独立账户 · Binance ${statuses[feed.status] || "等待行情"} · 多周期指标${statuses[indicator.status] || "等待"} · 校时${statuses[clock.status] || "等待"}${indicator.error ? ` · ${indicator.error}` : ""}`;
    const v = c.coverage || {};
    $("inventory-coverage").textContent = `开始：${stamp(c.firstRecordedUs)} · 截止：${stamp(c.observedAtUs)}（北京时间） · 已记录${num(v.ticks || 0, 0)}秒 · 双边新鲜盘口${num(v.freshBothBookSeconds || 0, 0)}秒 · 漏秒${num(v.missedSeconds || 0, 0)} · 断档${num(v.gaps || 0, 0)}次 · 最近计算及写盘${num(v.lastTickMs)}ms${c.observedAtUs && state.generatedAtUs - c.observedAtUs > 60000000 ? " · 此来源最后记录已超过60秒，请按截止时间理解数据" : ""}`;
    const groups = { all: "全部", ...(c.groups || {}) }, groupsKey = JSON.stringify(groups);
    if (groupsKey !== renderedGroups) {
      $("inventory-categories").innerHTML = Object.entries(groups).map(([key, label]) => `<button id="inventory-group-${esc(key)}" type="button" role="tab" aria-controls="inventory-group-panel" aria-selected="${key === group}" tabindex="${key === group ? 0 : -1}" data-group="${esc(key)}">${esc(label)}${key === "all" ? "" : ` · ${definitions.filter((d) => d.group === key).length}`}</button>`).join("");
      $("inventory-group-panel").setAttribute("aria-labelledby", `inventory-group-${group}`);
      renderedGroups = groupsKey;
    }
    const query = $("inventory-search").value.trim().toLowerCase();
    const specs = new Map(definitions.map((d) => [d.id, d]));
    const allAccounts = accounts.filter((a) => a.sizing === sizing).map((a) => UI.accountMetrics({ ...a, source }, c.observedAtUs || state.generatedAtUs));
    UI.updateFilterContext("inventory", allAccounts, sizing === "fixed");
    const filters = UI.readFilters("inventory", sizing === "fixed");
    let shown = allAccounts.filter((a) => (group === "all" || a.group === group) && `${a.rule} ${a.name}`.toLowerCase().includes(query) && UI.matchesFilters(a, filters));
    const order = $("inventory-sort").value;
    if (order === "pnl") shown.sort((a, b) => Number(b.pnl) - Number(a.pnl));
    if (order === "fills") shown.sort((a, b) => b.fills - a.fills);
    if (order === "streak") shown.sort((a, b) => a.maxSegmentLossStreak - b.maxSegmentLossStreak);
    $("inventory-count").textContent = `${c.label || "原81条保留参数"} · ${groups[group]} · ${sizing === "fixed" ? "固定1U" : "11级倍投"} · 匹配${shown.length} / ${allAccounts.length}条`;
    const capitals = [...new Set(allAccounts.map((a) => num(a.initialCapital, 0)))].join(" / ") || "—";
    $("inventory-capital").textContent = `${sizing === "fixed" ? `固定1U每本原账户本金${capitals}U，失败轮不适用。` : `11档每本原账户本金${capitals}U；失败账户始终保留，可切换查看全部。`}收益、回撤按已结算统计，策略间不合并收益。`;
    const paged = UI.paginate(shown, page, pageSize); page = paged.page; updatePager(paged);
    const rows = paged.rows.map((a) => {
      const d = specs.get(a.rule), p = a.position;
      const open = expanded.has(a.rule), detailId = `inventory-detail-${a.rule}`;
      return `<tr class="${open ? "is-expanded" : ""}"><th scope="row"><button type="button" class="inventory-rule" data-rule="${esc(a.rule)}" aria-expanded="${open}" aria-controls="${esc(detailId)}"><span class="row-chevron" aria-hidden="true">›</span>${esc(a.name)}</button><span class="inventory-sub">${esc(a.rule)}${d?.classification === "conditional" ? " · 条件候选" : ""}<br>卖一${num(d?.askMin)}–${num(d?.askMax)} · 余${num(d?.maxRemaining)}–${num(d?.minRemaining)}s<br>批次 ${esc(a.batchId)}</span></th><td>${a.fills}笔<br>${a.wins}胜 / ${a.losses}负</td><td>${a.winRate == null ? "—" : `${num(a.winRate * 100, 1)}%`}</td><td>${money(a.completedPnl)}<br><span class="inventory-sub">${a.completedRounds}轮</span></td><td>${money(a.gapPnl)}</td><td>${money(a.unfinishedPnl)}</td><td>${money(a.pnl)}<span class="inventory-sub">本金收益率 ${UI.pct(a.roiPct)}<br>回撤 ${num(a.maxDrawdown, 3)}U / ${UI.pct(a.maxDrawdownPct)}</span></td><td>${a.maxSegmentLossStreak} / ${a.maxLossStreak}</td><td>${num(a.nextBudget)}U<br>${num(a.maxBudget)}U</td><td>${a.noFills}</td><td>${a.failureStopped ? "11档失败停止" : a.stopped ? "余额停止" : p ? `持有${esc(p.side)} · ${num(p.cost)}U` : a.pending ? "待执行" : "等待信号"}<span class="inventory-sub">${esc(error ? "模块暂停" : a.reason)}</span></td></tr><tr id="${esc(detailId)}" class="detail-row" ${open ? "" : "hidden"}><td colspan="11">${open ? detailMarkup(c, a.rule) : ""}</td></tr>`;
    }).join("") || '<tr><td colspan="11">没有匹配账户</td></tr>';
    if (rows !== renderedRows) {
      const active = $("inventory-rows").contains(document.activeElement) ? document.activeElement : null;
      const focusedRule = active?.dataset.rule, focusedSummary = active?.dataset.rulesSummary;
      UI.patch($("inventory-rows"), rows);
      renderedRows = rows;
      if (focusedRule) [...$("inventory-rows").querySelectorAll("button[data-rule]")].find((b) => b.dataset.rule === focusedRule)?.focus({ preventScroll: true });
      if (focusedSummary) [...$("inventory-rows").querySelectorAll("summary[data-rules-summary]")].find((s) => s.dataset.rulesSummary === focusedSummary)?.focus({ preventScroll: true });
    }
    UI.refreshAccounts($("inventory-rows"));
    UI.refreshRules($("inventory-rows"));
    $("inventory-version").textContent = c.version ? `版本：${c.version} · 指纹：${c.fingerprint}` : "";
  }
  window.renderInventory = render;
  window.addEventListener("inventory-rules-updated", () => { if (latest) render(latest); });
  window.inventoryConnectionLost = () => { $("inventory-health").textContent = "页面连接中断，表格为上次收到的状态。"; };
})(typeof window !== "undefined" ? window : globalThis);
