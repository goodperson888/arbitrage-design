"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const num = (v, d = 2) => v == null ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: d });
  const money = (v) => v == null ? "—" : `${v >= 0 ? "+" : ""}${num(v, 3)}U`;
  const pct = (v, d = 1) => v == null ? "—" : `${num(v * 100, d)}%`;
  const UI = window.PaperUI, stamp = UI.stamp;
  const pnl = (v) => `<span class="${v < 0 ? "research-negative" : "research-positive"}">${money(v)}</span>`;
  const storageKey = "arb.combinations.v1.favorites";
  let favorites = {}, source = "inventory", latestState, mode = "reverse", page = 1, pageSize = 30, selected = null, scope = "all", lossPage = 1;
  let renderedRows = "", optionsKey = "", lastFetch = 0, debounce, lastData, detailTimer;
  const Analysis = window.AnalysisUI;
  const detailVersions = new WeakMap();
  UI.bindFilters("combination", changeFilter);
  $("combination-pagination").innerHTML = UI.pagerMarkup("combination");
  const updatePager = UI.bindPager("combination", (next, size) => { page = next; pageSize = size; selected = null; refresh(true); });
  const favoriteStorageKey = () => source === "inventory" ? storageKey : `${storageKey}.${source}`;
  function readFavorites() {
    favorites = {};
    try { const saved = JSON.parse(localStorage.getItem(favoriteStorageKey()) || "{}");
      if (saved && typeof saved === "object" && !Array.isArray(saved)) favorites = Object.fromEntries(Object.entries(saved).filter(([id, at]) => id.includes("~") && Number.isFinite(at) && at > 0));
    } catch { /* A restricted browser can still show all live results. */ }
  }
  readFavorites();
  const sourceLabel = () => source === "inventory" ? "原候选81条" : `${window.InventoryStrategyExport.batchLabel((latestState?.paperBatches?.batches || []).find((batch) => batch.batchId === source))} · ${window.InventoryStrategyExport.executionLabel((latestState?.paperBatches?.batches || []).find((batch) => batch.batchId === source)?.executionDelayMs)}`;

  function showError(text) {
    $("combination-error").hidden = !text;
    $("combination-error").textContent = text || "";
  }

  function params() {
    const q = new URLSearchParams({ source, mode, sizing: $("combination-sizing").value,
      sort: $("combination-sort").value, search: $("combination-search").value.trim(),
      rule: $("combination-rule").value, peer: $("combination-peer").value,
      page, pageSize, filters: JSON.stringify(UI.readFilters("combination", $("combination-sizing").value === "fixed")) });
    if ($("combination-favorites").checked) q.set("favorites", Object.keys(favorites).join(","));
    return q;
  }

  function badges(r) {
    return [r.markets < 20 ? "少于20场" : "", r.oppositeMarkets < 5 ? "反向不足5场" : "",
      r.sameSideMarkets ? `同向${r.sameSideMarkets}场` : "", r.pendingMarkets ? `待结算${r.pendingMarkets}场` : "",
      r.sizing === "fixed" ? "固定1U · 失败轮不适用" : r.failures ? `11档失败${r.failures}轮` : "", r.stopped ? "账户停止" : ""]
      .filter(Boolean).map((text) => `<span class="research-badge warning">${esc(text)}</span>`).join("") || '<span class="research-badge">继续观察</span>';
  }

  function renderRows(data) {
    const meta = data.meta || {};
    const statuses = { ready: "已同步", replaying: "回读账本中", waiting: "等待候选账本", error: "汇总暂停", disabled: "组合观察未启用" };
    const policy = $('combination-policy');
    if (policy && !policy.disabled) policy.value = meta.policy || 'demand';
    if (meta.policy === 'paused') statuses[meta.status] = '已暂停，仅展示上次汇总';
    $("combination-health").textContent = `${meta.definitions || 0}条策略 · ${num(meta.totalPairs || 0, 0)}组自动比较 · 有反向${num(meta.reversePairs || 0, 0)}组 / 有独有订单${num(meta.exclusivePairs || 0, 0)}组 · ${statuses[meta.status] || "等待"}`;
    $("combination-coverage").textContent = `纸上记录：${stamp(meta.firstUs)} 至 ${stamp(meta.lastUs)}（北京时间） · 成交${meta.fills || 0} / 结算${meta.settlements || 0}条（含两种账本） · 最近后台汇总${num(meta.updateMs)}ms · ${sourceLabel()}内组合，不包含研究回测收益，不跨批次或执行延迟混算`;
    showError(meta.error);
    if ($("combination-progress")) $("combination-progress").innerHTML = Analysis.progressMarkup(meta.progress, "组合历史");
    const titles = { reverse: "反向对冲榜", exclusive: "机会互补榜", all: "全部组合" };
    $("combination-count").textContent = `${titles[mode]} · ${num(data.total || 0, 0)}组`;
    page = data.page || page;
    $("combination-page").textContent = data.total ? `第${page} / ${Math.max(1, data.totalPages || Math.ceil(data.total / pageSize))}页` : "暂无匹配组合";
    updatePager({ page, pageSize, total: data.total || 0, totalPages: data.totalPages || Math.max(1, Math.ceil((data.total || 0) / pageSize)) });
    const fixed = $("combination-sizing").value === "fixed";
    $("combination-failures").disabled = fixed;
    $("combination-filter-status").textContent = fixed ? "固定1U没有11档失败概念，最长连亏仍可筛选。所有条件由后台在完整组合集中同时筛选后分页。" : `默认观察中、无11档失败；全量组合中${num(meta.failedPairs ?? meta.failurePairs, 0)}组含历史失败${meta.failedPairs == null && meta.failurePairs == null ? "（待汇总）" : ""}。可“清空条件 · 查看全部”恢复所有样本。筛选先覆盖完整组合集，再分页。`;
    let rows = (data.rows || []).map((r) => {
      const open = selected === r.id, detailId = `combination-detail-${r.id}`;
      return `<tr class="${open ? "is-expanded" : ""}"><th scope="row"><button type="button" class="combination-rule" data-pair="${esc(r.id)}" aria-expanded="${open}" aria-controls="${esc(detailId)}"><span class="row-chevron" aria-hidden="true">›</span>A ${esc(r.nameA)}<br>B ${esc(r.nameB)}</button><span class="inventory-sub">${esc(r.ruleA)}<br>${esc(r.ruleB)}</span></th>
        <td>${r.markets} / ${r.legAMarkets} / ${r.legBMarkets}</td><td>${r.oppositeMarkets} / ${r.sameSideMarkets}<span class="inventory-sub">反向覆盖${pct(r.oppositeRate)}</span></td><td>${r.onlyAMarkets} / ${r.onlyBMarkets}</td>
        <td>${pnl(r.onlyAPnl)}<br>${pnl(r.onlyBPnl)}</td><td>${money(r.offsetAmount)}<br>${pct(r.offsetRate)}</td><td>${pnl(r.aPnl)}<br>${pnl(r.bPnl)}</td>
        <td>${pnl(r.pnl)}<span class="inventory-sub">本金收益率 ${pct(r.returnRate, 3)}</span></td>
        <td>单场 ${num(r.maxMarketLoss, 3)}U<span class="inventory-sub">累计净亏 ${num(r.maxNetLoss, 3)}U</span></td>
        <td>当前 ${num(r.currentDrawdown, 3)}U<br>最大 ${num(r.maxDrawdown, 3)}U<span class="inventory-sub">单腿最大 ${num(r.aMaxDrawdown)} / ${num(r.bMaxDrawdown)}U</span></td>
        <td>${badges(r)}</td><td><button class="research-favorite" type="button" data-favorite="${esc(r.id)}" aria-pressed="${Boolean(favorites[r.id])}" aria-label="${favorites[r.id] ? "取消收藏" : "收藏"} ${esc(r.nameA)} 与 ${esc(r.nameB)}">${favorites[r.id] ? "已收藏" : "收藏"}</button></td></tr>
        <tr id="${esc(detailId)}" class="detail-row" ${open ? "" : "hidden"}><td colspan="12">${open ? `<section class="row-detail" data-persist-key="pair:${esc(source + ':' + r.id)}"><p role="status">正在读取组合详情…</p></section>` : ""}</td></tr>`;
    }).join("") || `<tr><td colspan="12">${mode === "reverse" ? "当前筛选下尚无实际反向持仓。可切换“机会互补榜”或“全部组合”，不会把没有反向记录的组隐藏在全部列表之外。" : "暂无匹配组合，请调整筛选或等待新的纸上交易记录。"}</td></tr>`;
    if (!(data.rows || []).length && meta.status !== "ready") rows = '<tr><td colspan="12" role="status">历史统计尚未完整，当前条件下暂未读到匹配组合；页面会继续更新。</td></tr>';
    if (rows !== renderedRows) {
      const focus = $("combination-rows").contains(document.activeElement) ? document.activeElement : null;
      const focusPair = focus?.dataset.pair, focusFavorite = focus?.dataset.favorite;
      UI.patch($("combination-rows"), rows);
      renderedRows = rows;
      if (focusPair || focusFavorite) [...$("combination-rows").querySelectorAll("button")].find((b) =>
        focusPair ? b.dataset.pair === focusPair : b.dataset.favorite === focusFavorite)?.focus({ preventScroll: true });
    }
  }

  function curveMarkup(points) {
    const key = `pair:${source}:${selected}`;
    return `<div class="paper-chart-toolbar"><span>A / B / 组合累计收益与回撤 · 北京时间</span><button type="button" data-chart-reset="${esc(key)}">重置缩放</button></div><div class="paper-chart" data-chart-key="${esc(key)}" role="img" aria-label="A、B、组合累计收益与回撤联动图"></div><p class="candidate-note">${points.length ? `${stamp(points[0].atUs)} 至 ${stamp(points.at(-1).atUs)} ·` : "尚无已结算订单 ·"} 滚轮、底部滑块缩放，点击图例开关系列。展示最多400点，指标按完整账本计算。</p>`;
  }

  function lossMarkup(d) {
    const p = d.lossRunsPage || { page: 1, totalPages: 1, total: (d.lossRuns || []).length };
    const table = (runs) => `<div class="table-scroll"><table class="candidate-table"><thead><tr><th>开始（北京时间）</th><th>最近亏损</th><th>连续长度</th><th>段净亏损</th><th>状态</th></tr></thead><tbody>${(runs || []).map((r) => `<tr><td>${stamp(r.startTs)}</td><td>${stamp(r.endTs)}</td><td>${r.length}笔</td><td>${money(-Math.abs(r.lossU))}</td><td>${r.accountStopped ? "账户已停止（末段）" : r.open ? "进行中" : "已结束"}${r.crossesGap ? " · 跨明确断档" : r.possibleGap ? " · 可能跨断档（检查点区间）" : ""}</td></tr>`).join("") || '<tr><td colspan="5">暂无已结算连亏段</td></tr>'}</tbody></table></div>`;
    return `<details data-fold="pair:${esc(selected)}:loss"><summary>组合净亏损连续段 · 最长${num(d.netMaxLossStreak ?? d.lossRunSummary?.maxLength, 0)}笔</summary>
      <p class="candidate-note">按完整结算市场的两腿合计净收益判断连亏，以该市场最后一腿结算时间排序；未结算市场不计亏损。两条单腿另列。</p>${table(d.lossRuns)}
      <div class="paper-detail-pages"><span>第${p.page} / ${Math.max(1, p.totalPages)}页 · 共${p.total}段</span><button type="button" data-combination-loss-page="${p.page - 1}" ${p.page <= 1 ? "disabled" : ""}>上一页</button><button type="button" data-combination-loss-page="${p.page + 1}" ${p.page >= p.totalPages ? "disabled" : ""}>下一页</button></div>
      ${(d.perLeg || []).map((leg, i) => `<h4>单腿${i ? "B" : "A"} · 最长${num(leg.lossRunSummary?.maxLength, 0)}连亏</h4>${table(leg.lossRuns)}<p class="candidate-note">显示${(leg.lossRuns || []).length} / ${leg.lossRunsPage?.total || 0}段；完整分页可在策略观察中打开该账户。</p>`).join("")}</details>`;
  }

  function detailMarkup(data) {
    const r = data.pair, d = data.detail, accounts = d.accounts || [];
    const tradeText = (t) => t ? `${esc(t.side)} · ${num(t.quantity)}份 · 成本${num(t.cost, 3)}U<br>${t.pnl == null ? "待结算" : pnl(t.pnl)}` : "未参与";
    const roundFields = [["已结算总收益", "pnl"], ["赢后重置轮收益", "completedPnl"], ["断档中断轮收益", "gapPnl"],
      ["11档失败轮收益", "failurePnl"], ["余额停止轮收益", "stopPnl"], ["未完成轮已结算", "cyclePnl"]];
    const metrics = { ...r, ...d, roiPct: d.returnRate * 100, maxDrawdownPct: d.capital ? d.maxDrawdown / d.capital * 100 : null, maxLossStreak: d.netMaxLossStreak ?? d.lossRunSummary?.maxLength, lossStreakLabel: "组合净连亏", balanceStatus: r.balanceStatus, settledTrades: r.settledTrades ?? d.settledTrades };
    return `<h3>A ${esc(r.nameA)} ＋ B ${esc(r.nameB)}</h3>
      <div class="detail-scope" role="group" aria-label="详情统计范围"><button type="button" data-scope="all" aria-pressed="${scope === "all"}">完整纸上账本</button><button type="button" data-scope="new" aria-pressed="${scope === "new"}" ${favorites[r.id] ? "" : "disabled"}>收藏后的新入场</button></div>
      <p>${scope === "new" ? `仅统计${stamp(favorites[r.id])}后新入场的订单，沿用各自当时倍投档位；不是新建1U账户。` : "完整范围来自现有纸上账本，不包含旧研究回测。"} 该范围已结算净收益${pnl(d.pnl)}，本金收益率${pct(d.returnRate, 3)}（按原组合本金${num(d.capital, 0)}U计算，非年化）。</p>
      ${UI.summaryMarkup(metrics, r.sizing === "fixed")}
      <p class="candidate-note">本组合记录起点 ${stamp(r.observationStartUs)} · 截止 ${stamp(r.lastObservedAtUs || r.observationEndUs)}（北京时间）；观察跨度含中断，不代表有效完整覆盖。筛选的最长连亏按单腿上限，下面另列组合市场净连亏。</p>
      ${curveMarkup(d.curve)}
      ${lossMarkup(d)}
      <details data-fold="pair:${esc(source + ':' + r.id)}:rules"><summary>两腿冻结规则与共同执行口径</summary>${source === "inventory" ? `${window.InventoryRules.rule(r.ruleA, data.meta.fingerprint, "A策略")}${window.InventoryRules.rule(r.ruleB, data.meta.fingerprint, "B策略")}${window.InventoryRules.shared(r.sizing, data.meta.fingerprint, `pair:${r.id}`)}` : [r.ruleA, r.ruleB].map((rule, index) => `<h4>${index ? "B策略" : "A策略"}</h4><div data-persist-key="pair-rule:${esc(source + ':' + r.id + ':' + rule)}" data-rule-source="${esc(source)}" data-rule-id="${esc(rule)}" data-rule-sizing="${esc(r.sizing)}"><p role="status">正在读取本批次冻结规则…</p></div>`).join("")}</details>
      <details data-fold="pair:${esc(r.id)}:participation"><summary>参与、亏损补偿与资金明细</summary>
      <div class="table-scroll"><table class="candidate-table"><tbody>
      <tr><th>当前范围最大亏损</th><td>单场净亏损最大${num(d.maxMarketLoss, 3)}U（该场参与订单全部结算后净额）；累计净亏损最高${num(d.maxNetLoss, 3)}U（累计收益低于0的最大金额）</td></tr>
      <tr><th>当前范围回撤</th><td>当前${num(d.currentDrawdown, 3)}U / 最大${num(d.maxDrawdown, 3)}U；按该范围已结算收益的历史高点计算，持仓浮盈亏未计入</td></tr>
      <tr><th>完整账本参与情况</th><td>总${r.markets}场；A ${r.legAMarkets}场 / B ${r.legBMarkets}场；共同${r.bothMarkets}场；仅A ${r.onlyAMarkets}场 / 仅B ${r.onlyBMarkets}场；待结算${r.pendingMarkets}场</td></tr>
      <tr><th>完整账本共同胜负</th><td>同赢${r.bothWon}场 / 同输${r.bothLost}场 / A赢B输${r.aWonBLost}场 / A输B赢${r.aLostBWon}场；未结算不算输赢</td></tr>
      <tr><th>完整账本亏损补偿</th><td>B补回A ${money(r.aOffset)} / A全部净亏${num(r.aLoss)}U（${pct(r.aOffsetRate)}）；A补回B ${money(r.bOffset)} / B全部净亏${num(r.bLoss)}U（${pct(r.bOffsetRate)}）</td></tr>
      <tr><th>等份额反向配对</th><td>${num(r.matchedQuantity)}份；配对部分含费净额${money(r.pairedNetPnl)}（包含尚未兑付部分）；已结算反向场的全部仓位合计${money(r.oppositeNetPnl)}</td></tr>
      <tr><th>资金与连亏</th><td>原账户合计虚拟本金${r.capital}U；当前持仓成本${num(r.lockedCost)}U；最大同时占用${num(r.maxLockedCost)}U；两腿最长连亏${accounts.map((a) => a.maxLossStreak || 0).join(" / ")}；${r.sizing === "fixed" ? "固定1U没有11档失败概念" : `11档失败${r.failures}轮`}${r.stopped ? "；有账户停止" : ""}</td></tr>
      </tbody></table></div></details>
      <details data-fold="pair:${esc(r.id)}:rounds"><summary>原账户全程轮次（不随收藏范围截断）</summary>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>项目</th><th>A</th><th>B</th></tr></thead><tbody>${roundFields.filter(([, key]) => r.sizing !== "fixed" || key !== "failurePnl").map(([label, key]) => `<tr><th>${label}</th>${accounts.map((a) => `<td>${money(Number(a[key] || 0))}</td>`).join("")}</tr>`).join("")}</tbody></table></div></details>
      <details data-fold="pair:${esc(r.id)}:trades"><summary>当前范围最近成交市场（显示${d.markets.length} / ${d.marketCount}场）</summary>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>入场（北京时间）/ 市场</th><th>关系</th><th>A</th><th>B</th><th>已结算合计</th></tr></thead><tbody>${d.markets.map((m) => `<tr><td>${stamp(m.atUs)}<br>${esc(m.marketId)}</td><td>${esc(m.kind)}</td><td>${tradeText(m.a)}</td><td>${tradeText(m.b)}</td><td>${pnl(m.pnl)}${m.pending ? "<br>还有待结算" : ""}</td></tr>`).join("") || '<tr><td colspan="5">当前范围暂无成交。</td></tr>'}</tbody></table></div></details>`;
  }

  function renderDetail(data, context) {
    if (context.pair !== selected || context.source !== source) return;
    const row = document.getElementById(`combination-detail-${context.pair}`);
    if (!row || row.hidden) return;
    const container = row.querySelector("[data-persist-key]");
    if (!container) return;
    if (data.detailPending) {
      if (data.meta?.policy === 'paused') {
        if (!container.dataset.detailReady) container.innerHTML = '<p role="status">组合同步已暂停，切换到按需或持续计算后可查看详情。</p>';
        return;
      }
      container.querySelector("[data-detail-updating]")?.remove();
      if (container.dataset.detailReady) container.insertAdjacentHTML("afterbegin", '<p role="status" data-detail-updating>正在更新详情；下方保留上次计算结果，请留意统计截止时间。列表筛选仍可使用。</p>');
      if (!container.dataset.detailReady) container.innerHTML = `<p role="status">正在后台计算这两条策略的曲线与连亏明细，列表筛选仍可使用。</p>${Analysis.progressMarkup(data.meta?.progress, "组合历史")}`;
      clearTimeout(detailTimer); detailTimer = setTimeout(() => loadDetail(), 1500);
      return;
    }
    const version = JSON.stringify([data.pair, data.detail, scope, favorites[context.pair], window.InventoryRules.revision]);
    if (detailVersions.get(container) === version) { container.querySelector("[data-detail-updating]")?.remove(); return; }
    const focusedScope = row.contains(document.activeElement) ? document.activeElement.dataset.scope : null;
    UI.patch(container, detailMarkup(data)); UI.refreshRules(container);
    const chartNode = container.querySelector("[data-chart-key]");
    UI.renderChart(chartNode, chartNode.dataset.chartKey, data.detail.curve, { pair: true, capital: data.detail.capital });
    container.dataset.detailReady = "true"; detailVersions.set(container, version);
    if (focusedScope) [...row.querySelectorAll("button[data-scope]")].find((button) => button.dataset.scope === focusedScope)?.focus({ preventScroll: true });
  }
  const detailReader = Analysis.createReader({ render: renderDetail, error(error, context) {
    if (context?.pair === selected && context.source === source) showError(`组合详情暂不可用：${error.message}。列表仍可筛选，稍后自动重试。`);
  } });
  const listReader = Analysis.createReader({
    render(data) {
      lastData = data; renderRows(data); loadDetail();
      if ($("combination-request-status")) $("combination-request-status").textContent = "当前筛选已应用。统计范围以历史同步进度与截止时间为准。";
    },
    state(loading) {
      if (loading && $("combination-request-status")) $("combination-request-status").textContent = lastData
        ? "正在应用当前筛选，表格暂时保留上次条件的结果…" : "正在读取组合汇总…";
    },
    error(error) {
      showError(`组合读取失败：${error.message}。保留上次结果，稍后自动重试。`);
      if ($("combination-request-status")) $("combination-request-status").textContent = "本次筛选尚未完成；表格仍是上次条件的结果。";
    },
  });
  function loadDetail() {
    clearTimeout(detailTimer);
    if (!selected || $("panel-combinations").hidden || document.hidden) return;
    const pair = selected, q = params();
    q.set("pair", pair); q.set("async", "1");
    q.set("lossPage", lossPage); q.set("lossPageSize", 30);
    if (scope === "new" && favorites[pair]) q.set("since", favorites[pair]);
    return detailReader.read(`/api/combinations?${q}`, { pair, source });
  }
  function refresh(force = false) {
    if ($("panel-combinations").hidden || document.hidden || (listReader.busy && !force)) return;
    lastFetch = Date.now();
    return listReader.read(`/api/combinations?${params()}`);
  }
  function changeFilter() {
    page = 1; selected = null; scope = "all"; lossPage = 1;
    detailReader.cancel(); clearTimeout(detailTimer); refresh(true);
  }
  $('combination-policy')?.addEventListener('change', async event => {
    const control = event.target, target = source;
    control.disabled = true;
    listReader.cancel(); detailReader.cancel(); clearTimeout(detailTimer);
    try {
      await Analysis.readJSON('/api/combination-policy', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({source: target, policy: control.value}) });
    } catch (error) {
      if (source === target) { control.value = lastData?.meta?.policy || 'demand'; showError(`切换失败，${error.message}`); }
      return;
    } finally { control.disabled = false; }
    refresh(true);
  });
  document.querySelectorAll("[data-combination-mode]").forEach((button) => button.addEventListener("click", () => {
    mode = button.dataset.combinationMode;
    document.querySelectorAll("[data-combination-mode]").forEach((b) => b.setAttribute("aria-pressed", String(b === button)));
    $("combination-sort").value = mode === "exclusive" ? "exclusivePnl" : "offsetRate";
    changeFilter();
  }));
  ["sizing", "sort", "rule", "peer", "favorites"].forEach((id) => $("combination-" + id).addEventListener("change", changeFilter));
  $("combination-search").addEventListener("input", () => { clearTimeout(debounce); debounce = setTimeout(changeFilter, 300); });
  $("combination-rows").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.pair) {
      selected = selected === button.dataset.pair ? null : button.dataset.pair;
      scope = "all"; lossPage = 1;
      detailReader.cancel(); clearTimeout(detailTimer);
      if (lastData) renderRows(lastData);
      loadDetail();
    } else if (button.dataset.favorite) {
      const id = button.dataset.favorite;
      if (favorites[id]) delete favorites[id]; else favorites[id] = Date.now() * 1000;
      try { localStorage.setItem(favoriteStorageKey(), JSON.stringify(favorites)); }
      catch { showError("浏览器不允许保存收藏，本次页面内仍可使用；关闭页面后不会保留。"); }
      if (selected === id) scope = "all";
      refresh(true);
    } else if (button.dataset.scope) {
      scope = button.dataset.scope; lossPage = 1;
      loadDetail();
    } else if (button.dataset.combinationLossPage) {
      lossPage = Number(button.dataset.combinationLossPage);
      loadDetail();
    }
  });
  $("combination-source")?.addEventListener("change", () => {
    source = $("combination-source").value; readFavorites(); optionsKey = ""; renderedRows = "";
    listReader.cancel(); detailReader.cancel(); clearTimeout(detailTimer); lastData = null;
    $("combination-rule").value = ""; $("combination-peer").value = "";
    UI.patch($("combination-rows"), '<tr><td colspan="12" role="status">正在读取所选批次组合…</td></tr>');
    if (latestState) window.renderCombinations(latestState);
    changeFilter();
  });
  window.renderCombinations = (state) => {
    latestState = state;
    const batches = state.paperBatches?.batches || [], selector = $("combination-source");
    const sources = [{ batchId: "inventory", label: "原候选81条" }, ...batches.filter((batch) => window.InventoryStrategyExport.isNewMethods(batch)).map((batch) => ({ ...batch, label: `新方法63条 · ${window.InventoryStrategyExport.executionLabel(batch.executionDelayMs)}` }))];
    const sourceOptions = sources.map((item) => `<option value="${esc(item.batchId)}">${esc(item.label)}</option>`).join("");
    if (selector && selector.dataset.options !== sourceOptions) { selector.innerHTML = sourceOptions; selector.dataset.options = sourceOptions; selector.value = source; }
    const current = source === "inventory" ? state.candidateInventory || {} : batches.find((batch) => batch.batchId === source) || {};
    const sourceRows = (current.accounts || []).filter((a) => a.sizing === $("combination-sizing").value).map((a) => UI.accountMetrics({ ...a, source, batchLabel: sourceLabel() }, state.generatedAtUs));
    UI.updateFilterContext("combination", sourceRows, $("combination-sizing").value === "fixed");
    const definitions = current.definitions || [];
    const key = source + ':' + definitions.map((d) => d.id).join("|");
    if (key !== optionsKey) {
      for (const id of ["combination-rule", "combination-peer"]) {
        const value = $(id).value;
        $(id).innerHTML = `<option value="">${id.endsWith("rule") ? "全部策略" : "自动全量比较"}</option>` + definitions.map((d) => `<option value="${esc(d.id)}">${esc(d.name)} · ${esc(d.id)}</option>`).join("");
        $(id).value = value;
      }
      optionsKey = key;
    }
    if (Date.now() - lastFetch > 5000) refresh();
  };
  window.addEventListener("monitor-tab-change", () => {
    if ($("panel-combinations").hidden) { listReader.cancel(); detailReader.cancel(); clearTimeout(detailTimer); }
    else refresh(true);
  });
  window.addEventListener("analysis-progress", (event) => {
    if ($("panel-combinations").hidden) return;
    const value = event.detail.combinations?.[source];
    if (value && $("combination-progress")) $("combination-progress").innerHTML = Analysis.progressMarkup(value, "组合历史");
  });
  window.addEventListener("inventory-rules-updated", () => refresh(true));
  setInterval(() => refresh(), 5000);
})();
