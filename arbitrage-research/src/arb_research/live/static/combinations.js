"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const num = (v, d = 2) => v == null ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: d });
  const money = (v) => v == null ? "—" : `${v >= 0 ? "+" : ""}${num(v, 3)}U`;
  const pct = (v, d = 1) => v == null ? "—" : `${num(v * 100, d)}%`;
  const stamp = (us) => us ? new Date(us / 1000).toLocaleString("zh-CN", { timeZone: "Asia/Jakarta", hour12: false }) : "—";
  const pnl = (v) => `<span class="${v < 0 ? "research-negative" : "research-positive"}">${money(v)}</span>`;
  const storageKey = "arb.combinations.v1.favorites";
  let favorites = {}, mode = "reverse", offset = 0, selected = null, scope = "all";
  let request = 0, busy = false, renderedRows = "", optionsKey = "", lastFetch = 0, debounce;
  const detailVersions = new WeakMap();
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) || "{}");
    if (saved && typeof saved === "object" && !Array.isArray(saved)) {
      favorites = Object.fromEntries(Object.entries(saved).filter(([id, at]) => id.includes("~") && Number.isFinite(at) && at > 0));
    }
  } catch { /* A restricted browser can still show all live results. */ }

  function showError(text) {
    $("combination-error").hidden = !text;
    $("combination-error").textContent = text || "";
  }

  function params() {
    const q = new URLSearchParams({ mode, sizing: $("combination-sizing").value,
      sort: $("combination-sort").value, search: $("combination-search").value.trim(),
      rule: $("combination-rule").value, peer: $("combination-peer").value,
      offset, limit: 30 });
    if ($("combination-favorites").checked) q.set("favorites", Object.keys(favorites).join(","));
    return q;
  }

  function badges(r) {
    return [r.markets < 20 ? "少于20场" : "", r.oppositeMarkets < 5 ? "反向不足5场" : "",
      r.sameSideMarkets ? `同向${r.sameSideMarkets}场` : "", r.pendingMarkets ? `待结算${r.pendingMarkets}场` : "",
      r.failures ? `11档失败${r.failures}轮` : "", r.stopped ? "余额停止" : ""]
      .filter(Boolean).map((text) => `<span class="research-badge warning">${esc(text)}</span>`).join("") || '<span class="research-badge">继续观察</span>';
  }

  function renderRows(data) {
    const meta = data.meta || {};
    const statuses = { ready: "已同步", replaying: "回读账本中", waiting: "等待候选账本", error: "汇总暂停", disabled: "组合观察未启用" };
    $("combination-health").textContent = `${meta.definitions || 0}条策略 · ${num(meta.totalPairs || 0, 0)}组自动比较 · 有反向${num(meta.reversePairs || 0, 0)}组 / 有独有订单${num(meta.exclusivePairs || 0, 0)}组 · ${statuses[meta.status] || "等待"}`;
    $("combination-coverage").textContent = `纸上记录：${stamp(meta.firstUs)} 至 ${stamp(meta.lastUs)}（UTC+7） · 成交${meta.fills || 0} / 结算${meta.settlements || 0}条（含两种账本） · 最近后台汇总${num(meta.updateMs)}ms · 不包含研究回测收益`;
    showError(meta.error);
    const titles = { reverse: "反向对冲榜", exclusive: "机会互补榜", all: "全部组合" };
    $("combination-count").textContent = `${titles[mode]} · ${num(data.total || 0, 0)}组`;
    $("combination-page").textContent = data.total ? `${offset + 1}–${Math.min(offset + 30, data.total)} / ${data.total}` : "暂无匹配组合";
    $("combination-prev").disabled = offset === 0;
    $("combination-next").disabled = offset + 30 >= (data.total || 0);
    const rows = (data.rows || []).map((r) => {
      const open = selected === r.id, detailId = `combination-detail-${r.id}`;
      return `<tr class="${open ? "is-expanded" : ""}"><th scope="row"><button type="button" class="combination-rule" data-pair="${esc(r.id)}" aria-expanded="${open}" aria-controls="${esc(detailId)}"><span class="row-chevron" aria-hidden="true">›</span>A ${esc(r.nameA)}<br>B ${esc(r.nameB)}</button><span class="inventory-sub">${esc(r.ruleA)}<br>${esc(r.ruleB)}</span></th>
        <td>${r.markets} / ${r.legAMarkets} / ${r.legBMarkets}</td><td>${r.oppositeMarkets} / ${r.sameSideMarkets}<span class="inventory-sub">反向覆盖${pct(r.oppositeRate)}</span></td><td>${r.onlyAMarkets} / ${r.onlyBMarkets}</td>
        <td>${pnl(r.onlyAPnl)}<br>${pnl(r.onlyBPnl)}</td><td>${money(r.offsetAmount)}<br>${pct(r.offsetRate)}</td><td>${pnl(r.aPnl)}<br>${pnl(r.bPnl)}</td>
        <td>${pnl(r.pnl)}<span class="inventory-sub">本金收益率 ${pct(r.returnRate, 3)}</span></td>
        <td>单场 ${num(r.maxMarketLoss, 3)}U<span class="inventory-sub">累计净亏 ${num(r.maxNetLoss, 3)}U</span></td>
        <td>当前 ${num(r.currentDrawdown, 3)}U<br>最大 ${num(r.maxDrawdown, 3)}U<span class="inventory-sub">单腿最大 ${num(r.aMaxDrawdown)} / ${num(r.bMaxDrawdown)}U</span></td>
        <td>${badges(r)}</td><td><button class="research-favorite" type="button" data-favorite="${esc(r.id)}" aria-pressed="${Boolean(favorites[r.id])}" aria-label="${favorites[r.id] ? "取消收藏" : "收藏"} ${esc(r.nameA)} 与 ${esc(r.nameB)}">${favorites[r.id] ? "已收藏" : "收藏"}</button></td></tr>
        <tr id="${esc(detailId)}" class="detail-row" ${open ? "" : "hidden"}><td colspan="12">${open ? '<section class="row-detail"><p role="status">正在读取组合详情…</p></section>' : ""}</td></tr>`;
    }).join("") || `<tr><td colspan="12">${mode === "reverse" ? "当前筛选下尚无实际反向持仓。可切换“机会互补榜”或“全部组合”，不会把没有反向记录的组隐藏在全部列表之外。" : "暂无匹配组合，请调整筛选或等待新的纸上交易记录。"}</td></tr>`;
    if (rows !== renderedRows) {
      const focus = $("combination-rows").contains(document.activeElement) ? document.activeElement : null;
      const focusPair = focus?.dataset.pair, focusFavorite = focus?.dataset.favorite;
      $("combination-rows").innerHTML = rows;
      renderedRows = rows;
      if (focusPair || focusFavorite) [...$("combination-rows").querySelectorAll("button")].find((b) =>
        focusPair ? b.dataset.pair === focusPair : b.dataset.favorite === focusFavorite)?.focus({ preventScroll: true });
    }
  }

  function curveMarkup(points) {
    if (!points.length) return '<p class="candidate-note">暂无已结算订单；持仓不会提前计入收益曲线。</p>';
    const start = points[0].atUs, end = points.at(-1).atUs;
    const values = [0, ...points.flatMap((p) => [p.a, p.b, p.combined])];
    const low = Math.min(...values), high = Math.max(...values), span = high - low || 1;
    const x = (p) => 55 + (p.atUs - start) / (end - start || 1) * 625;
    const y = (v) => 180 - (v - low) / span * 150;
    const lines = [["a", "var(--color-primary)"], ["b", "var(--color-accent)"], ["combined", "var(--color-success)"]]
      .map(([key, color]) => `<polyline points="${points.map((p) => `${x(p).toFixed(2)},${y(p[key]).toFixed(2)}`).join(" ")}" fill="none" stroke="${color}" stroke-width="2" />${points.length === 1 ? `<circle cx="${x(points[0])}" cy="${y(points[0][key])}" r="3" fill="${color}"/>` : ""}`).join("");
    return `<p class="chart-legend"><span class="leg-a">A收益</span><span class="leg-b">B收益</span><span class="combined">组合收益</span></p><svg class="combination-chart" viewBox="0 0 710 210" role="img" aria-label="按实际结算时间绘制A、B和组合累计净收益，单位U"><title>A、B和组合累计净收益（U）</title><path d="M55 25V185H685" fill="none" stroke="var(--color-secondary-text)"/><path d="M55 ${y(0)}H685" stroke="var(--color-border)"/><text x="3" y="35" fill="var(--color-secondary-text)" font-size="12">${num(high, 1)}U</text><text x="3" y="180" fill="var(--color-secondary-text)" font-size="12">${num(low, 1)}U</text>${lines}</svg><p class="candidate-note">${stamp(start)} 至 ${stamp(end)} · 曲线最多显示400个点，金额与回撤使用完整记录计算。</p>`;
  }

  function detailMarkup(data) {
    const r = data.pair, d = data.detail, accounts = d.accounts || [];
    const tradeText = (t) => t ? `${esc(t.side)} · ${num(t.quantity)}份 · 成本${num(t.cost, 3)}U<br>${t.pnl == null ? "待结算" : pnl(t.pnl)}` : "未参与";
    const roundFields = [["已结算总收益", "pnl"], ["赢后重置轮收益", "completedPnl"], ["断档中断轮收益", "gapPnl"],
      ["11档失败轮收益", "failurePnl"], ["余额停止轮收益", "stopPnl"], ["未完成轮已结算", "cyclePnl"]];
    return `<section class="row-detail" aria-label="组合详情"><h3>A ${esc(r.nameA)} ＋ B ${esc(r.nameB)}</h3>
      <div class="detail-scope" role="group" aria-label="详情统计范围"><button type="button" data-scope="all" aria-pressed="${scope === "all"}">完整纸上账本</button><button type="button" data-scope="new" aria-pressed="${scope === "new"}" ${favorites[r.id] ? "" : "disabled"}>收藏后的新入场</button></div>
      <p>${scope === "new" ? `仅统计${stamp(favorites[r.id])}后新入场的订单，沿用各自当时倍投档位；不是新建1U账户。` : "完整范围来自现有纸上账本，不包含旧研究回测。"} 该范围已结算净收益${pnl(d.pnl)}，本金收益率${pct(d.returnRate, 3)}（按原组合本金${num(d.capital, 0)}U计算，非年化）。</p>
      ${window.InventoryRules.rule(r.ruleA, data.meta.fingerprint, "A策略")}
      ${window.InventoryRules.rule(r.ruleB, data.meta.fingerprint, "B策略")}
      ${window.InventoryRules.shared(r.sizing, data.meta.fingerprint, `pair:${r.id}`)}
      ${curveMarkup(d.curve)}
      <div class="table-scroll"><table class="candidate-table"><tbody>
      <tr><th>当前范围最大亏损</th><td>单场净亏损最大${num(d.maxMarketLoss, 3)}U（该场参与订单全部结算后净额）；累计净亏损最高${num(d.maxNetLoss, 3)}U（累计收益低于0的最大金额）</td></tr>
      <tr><th>当前范围回撤</th><td>当前${num(d.currentDrawdown, 3)}U / 最大${num(d.maxDrawdown, 3)}U；按该范围已结算收益的历史高点计算，持仓浮盈亏未计入</td></tr>
      <tr><th>完整账本参与情况</th><td>总${r.markets}场；A ${r.legAMarkets}场 / B ${r.legBMarkets}场；共同${r.bothMarkets}场；仅A ${r.onlyAMarkets}场 / 仅B ${r.onlyBMarkets}场；待结算${r.pendingMarkets}场</td></tr>
      <tr><th>完整账本共同胜负</th><td>同赢${r.bothWon}场 / 同输${r.bothLost}场 / A赢B输${r.aWonBLost}场 / A输B赢${r.aLostBWon}场；未结算不算输赢</td></tr>
      <tr><th>完整账本亏损补偿</th><td>B补回A ${money(r.aOffset)} / A全部净亏${num(r.aLoss)}U（${pct(r.aOffsetRate)}）；A补回B ${money(r.bOffset)} / B全部净亏${num(r.bLoss)}U（${pct(r.bOffsetRate)}）</td></tr>
      <tr><th>等份额反向配对</th><td>${num(r.matchedQuantity)}份；配对部分含费净额${money(r.pairedNetPnl)}（包含尚未兑付部分）；已结算反向场的全部仓位合计${money(r.oppositeNetPnl)}</td></tr>
      <tr><th>资金与连亏</th><td>原账户合计虚拟本金${r.capital}U；当前持仓成本${num(r.lockedCost)}U；最大同时占用${num(r.maxLockedCost)}U；两腿最长连亏${accounts.map((a) => a.maxLossStreak || 0).join(" / ")}；11档失败${r.failures}轮${r.stopped ? "；有账户余额停止" : ""}</td></tr>
      </tbody></table></div>
      <h4>原账户全程轮次（不随收藏范围截断）</h4>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>项目</th><th>A</th><th>B</th></tr></thead><tbody>${roundFields.map(([label, key]) => `<tr><th>${label}</th>${accounts.map((a) => `<td>${money(Number(a[key] || 0))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>
      <h4>当前范围最近成交市场（显示${d.markets.length} / ${d.marketCount}场）</h4>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>入场时间（UTC+7）/ 市场</th><th>关系</th><th>A</th><th>B</th><th>已结算合计</th></tr></thead><tbody>${d.markets.map((m) => `<tr><td>${stamp(m.atUs)}<br>${esc(m.marketId)}</td><td>${esc(m.kind)}</td><td>${tradeText(m.a)}</td><td>${tradeText(m.b)}</td><td>${pnl(m.pnl)}${m.pending ? "<br>还有待结算" : ""}</td></tr>`).join("") || '<tr><td colspan="5">当前范围暂无成交。</td></tr>'}</tbody></table></div></section>`;
  }

  async function loadDetail(token) {
    if (!selected) return;
    const pair = selected, q = params();
    q.set("pair", pair);
    if (scope === "new" && favorites[pair]) q.set("since", favorites[pair]);
    const response = await fetch(`/api/combinations?${q}`, { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    if (token !== request || pair !== selected) return;
    const row = document.getElementById(`combination-detail-${pair}`);
    if (row && !row.hidden) {
      const container = row.firstElementChild, version = JSON.stringify([data.pair, data.detail, scope, favorites[pair], window.InventoryRules.revision]);
      if (detailVersions.get(container) === version) return;
      const focusedScope = row.contains(document.activeElement) ? document.activeElement.dataset.scope : null;
      const focusedSummary = row.contains(document.activeElement) ? document.activeElement.dataset.rulesSummary : null;
      container.innerHTML = detailMarkup(data);
      detailVersions.set(container, version);
      if (focusedScope) [...row.querySelectorAll("button[data-scope]")].find((b) => b.dataset.scope === focusedScope)?.focus({ preventScroll: true });
      if (focusedSummary) [...row.querySelectorAll("summary[data-rules-summary]")].find((s) => s.dataset.rulesSummary === focusedSummary)?.focus({ preventScroll: true });
    }
  }

  async function refresh(force = false) {
    if ($("panel-combinations").hidden || (busy && !force)) return;
    const token = ++request;
    busy = true;
    lastFetch = Date.now();
    try {
      const response = await fetch(`/api/combinations?${params()}`, { cache: "no-store" });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      if (token !== request) return;
      renderRows(data);
      await loadDetail(token);
    } catch (error) {
      if (token === request) showError(`组合读取失败：${error.message}。保留上次结果，稍后自动重试。`);
    } finally { if (token === request) busy = false; }
  }

  function changeFilter() { offset = 0; selected = null; scope = "all"; refresh(true); }
  document.querySelectorAll("[data-combination-mode]").forEach((button) => button.addEventListener("click", () => {
    mode = button.dataset.combinationMode;
    document.querySelectorAll("[data-combination-mode]").forEach((b) => b.setAttribute("aria-pressed", String(b === button)));
    $("combination-sort").value = mode === "exclusive" ? "exclusivePnl" : "offsetRate";
    changeFilter();
  }));
  ["sizing", "sort", "rule", "peer", "favorites"].forEach((id) => $("combination-" + id).addEventListener("change", changeFilter));
  $("combination-search").addEventListener("input", () => { clearTimeout(debounce); debounce = setTimeout(changeFilter, 200); });
  $("combination-prev").addEventListener("click", () => { offset = Math.max(0, offset - 30); selected = null; refresh(true); });
  $("combination-next").addEventListener("click", () => { offset += 30; selected = null; refresh(true); });
  $("combination-rows").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.pair) {
      selected = selected === button.dataset.pair ? null : button.dataset.pair;
      scope = "all";
      refresh(true);
    } else if (button.dataset.favorite) {
      const id = button.dataset.favorite;
      if (favorites[id]) delete favorites[id]; else favorites[id] = Date.now() * 1000;
      try { localStorage.setItem(storageKey, JSON.stringify(favorites)); }
      catch { showError("浏览器不允许保存收藏，本次页面内仍可使用；关闭页面后不会保留。"); }
      if (selected === id) scope = "all";
      refresh(true);
    } else if (button.dataset.scope) {
      scope = button.dataset.scope;
      refresh(true);
    }
  });
  window.renderCombinations = (state) => {
    const definitions = state.candidateInventory?.definitions || [];
    const key = definitions.map((d) => d.id).join("|");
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
  window.addEventListener("monitor-tab-change", () => refresh(true));
  window.addEventListener("inventory-rules-updated", () => refresh(true));
  setInterval(() => refresh(), 5000);
})();
