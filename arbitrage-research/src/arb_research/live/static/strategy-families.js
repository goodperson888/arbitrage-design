"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const num = (v, digits = 2) => v == null || Number.isNaN(Number(v)) ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: digits });
  const pct = (v) => v == null ? "—" : `${(Number(v) * 100).toFixed(1)}%`;
  const money = (v) => v == null ? "—" : `${Number(v) >= 0 ? "+" : ""}${Number(v).toFixed(2)}U`;
  function sourceLabel(source) {
    const value = String(source || "");
    if (value === "current") return "当前策略批次";
    if (value === "inventory") return "原有81条候选";
    if (value === "legacy") return "原策略";
    if (value === "t121-v1") return "爆量与锥形";
    const sourceNames = [
      [/^principal-fok-methods-v2/, "本金·首次FOK"],
      [/^principal-continuous-methods-v2/, "本金·连续重试"],
      [/^principal-resume-methods-v2/, "本金·恢复重试"],
      [/^principal-fok-inventory-v2/, "本金·首次FOK·原81条"],
      [/^principal-continuous-inventory-v2/, "本金·连续重试·原81条"],
      [/^principal-resume-inventory-v2/, "本金·恢复重试·原81条"],
      [/^fok-continuous-methods/, "连续满足重试"],
      [/^fok-resume-methods/, "条件恢复重试"],
      [/^fok-continuous-inventory/, "连续满足重试·原81条"],
      [/^fok-resume-inventory/, "条件恢复重试·原81条"],
      [/^v2-execution-new-methods/, "V2成交对照·新63"],
      [/^v2-execution-inventory/, "V2成交对照·原81条"],
      [/^new-methods-\d{8}/, "新方法首批"],
    ];
    const delay = value.match(/-d(300|1000)$/)?.[1];
    const named = sourceNames.find(([pattern]) => pattern.test(value));
    if (named) return `${named[1]}${delay ? ` · ${delay === "1000" ? "1秒" : "300毫秒"}` : ""}`;
    const match = value.match(/^new-methods-\d{8}-d(300|1000)$/);
    if (match) return `新方法首批 · ${match[1] === "1000" ? "1秒" : "300毫秒"}`;
    if (value.includes("methods")) {
      const delay = value.match(/-d(300|1000)$/)?.[1];
      const base = value.replace(/-d(?:300|1000)$/, "").replace(/-methods-v2$/, "").replaceAll("-", " · ");
      return `新增方法 · ${base}${delay ? ` · ${delay === "1000" ? "1秒" : "300毫秒"}` : ""}`;
    }
    return value || "未标注来源";
  }
  let page = 1, pageSize = 30, loaded = false, request = 0, detailRequest = 0, pollTimer = null;

  function params(extra = {}) {
    return new URLSearchParams({
      page, pageSize, groupMode: $("sf-group")?.value || "mirror", sort: $("sf-sort")?.value || "variants",
      search: $("sf-search")?.value.trim() || "", minTrades: $("sf-min-trades")?.value || "",
      minWinRate: $("sf-min-win")?.value ? String(Number($("sf-min-win").value) / 100) : "",
      paperSource: $("sf-source")?.value || "",
      bothDelayOnly: "0", ...extra,
    });
  }

  function setStatus(text, tone = "") {
    const node = $("sf-status"); if (!node) return;
    node.textContent = text; node.dataset.tone = tone;
  }

  function pager(total, pages) {
    const node = $("sf-pagination"); if (!node) return;
    node.innerHTML = `<div class="research-pagination"><button type="button" data-sf-page="prev" ${page <= 1 ? "disabled" : ""}>上一页</button><span>第 ${page} / ${pages || 1} 页 · 共 ${num(total, 0)} 个策略族</span><button type="button" data-sf-page="next" ${page >= pages ? "disabled" : ""}>下一页</button><label>跳转<input data-sf-jump type="number" min="1" max="${pages || 1}" value="${page}"></label><button type="button" data-sf-page="jump">跳转</button></div>`;
  }

  function readable(row) {
    const label = row.family_label || "未命名策略";
    const source = row.paper_source ? ` · ${sourceLabel(row.paper_source)}` : "";
    const range = row.min_minutes == null ? "" : ` · ${num(row.min_minutes, 0)}–${num(row.max_minutes, 0)}分钟`;
    return `${label}${source}${range}`;
  }

  function syncSourceOptions(payload) {
    const select = $("sf-source");
    if (!select || select.disabled) return;
    const sources = (payload.sources || []).filter((row) => row?.source);
    const signature = sources.map((row) => `${row.source}:${row.variants}`).join("|");
    if (select.dataset.optionsKey === signature) return;
    const selected = select.value || "current";
    select.innerHTML = `<option value="current">当前策略批次（仅当前）</option><option value="">全部纸上来源（分开显示）</option>${sources.map((row) => `<option value="${esc(row.source)}">${esc(sourceLabel(row.source))} · ${num(row.variants, 0)}个子项</option>`).join("")}`;
    select.value = selected === "current" || selected === "" || sources.some((row) => row.source === selected) ? selected : "current";
    select.dataset.optionsKey = signature;
  }

  function render(rows, payload) {
    const body = $("sf-rows"); if (!body) return;
    syncSourceOptions(payload);
    // A ready response may carry stale=true while a newer paper-ledger
    // snapshot is rebuilt in the background.  Keep the rows visible in that
    // case; only the first build should replace the table with a loading state.
    const building = !payload?.ready && ["building", "queued", "stale"].includes(payload?.index?.status);
    const emptyTitle = building ? "纸上账本索引正在更新" : "没有符合条件的纸上策略族";
    const emptyHint = building ? "只读取纸上交易账本；完成后会自动刷新，不会加载本地回测候选。" : "可放宽最低结算笔数或胜率条件。";
    body.innerHTML = rows.length ? rows.map((row) => `<tr data-family-row="${esc(row.family_id)}">
      <th scope="row"><button type="button" class="strategy-family-open" data-family="${esc(row.family_id)}" aria-expanded="false"><span class="row-chevron">›</span><span class="family-readable-name">${esc(readable(row))}</span></button><span class="inventory-sub">规则 ${esc(row.family_code || "—")} · 纸上累计 · ${num(row.variant_count, 0)} 个金额版本</span></th>
      <td>${num(row.variant_count, 0)} / ${num(row.core_count, 0)}</td>
      <td>${num(row.passed_count, 0)} / ${num(row.variant_count, 0)}</td>
      <td>${row.trades_min_300 == null ? "—" : `${num(row.trades_min_300, 0)} 笔`}<span class="inventory-sub">族内最低结算笔数</span></td>
      <td>${pct(row.winrate_best_300)}</td>
      <td>${money(row.pnl_best_300)}<span class="inventory-sub">最大回撤 ${money(row.drawdown_best)}</span></td>
      <td><button type="button" class="quality-button strategy-family-open" data-family="${esc(row.family_id)}" aria-expanded="false">展开子项</button></td>
    </tr>`).join("") : `<tr><td colspan="7"><div class="sf-empty"><strong>${emptyTitle}</strong><span>${emptyHint}</span></div></td></tr>`;
    const refreshHint = payload.index?.rebuilding ? " · 正在后台更新（当前仍显示最近完整统计）" : "";
    $("sf-summary").textContent = `数据源：${payload.index?.paperMode ? "纸上交易账本" : "离线研究文件（仅开发测试）"} · 子策略 ${num(payload.index?.rows, 0)} · 策略族 ${num(payload.total, 0)} · 仅加载当前页${refreshHint}`;
    pager(payload.total || 0, payload.totalPages || 0);
  }

  async function load() {
    if (!$('panel-strategy-families') || $('panel-strategy-families').hidden) return;
    const serial = ++request;
    setStatus("正在读取纸上账本索引…");
    try {
      const response = await fetch(`/api/strategy-families?${params()}`, { cache: "no-store" });
      const payload = await response.json();
      if (serial !== request) return;
      if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
      if (!payload.ready) {
        render([], { ...payload, total: 0 });
        const status = payload.index?.status || "building";
        const progress = payload.index?.totalBytes ? ` · ${num(payload.index?.bytesRead / payload.index.totalBytes * 100, 1)}%` : "";
        setStatus(status === "unavailable" ? (payload.index?.error || "没有找到纸上交易账本") : `纸上索引${status === "queued" ? "排队构建" : "正在构建"}… 已处理 ${num(payload.index?.accountsSeen ?? payload.index?.rowsBuilt, 0)} 个账户${progress}`, status);
        clearTimeout(pollTimer); pollTimer = setTimeout(load, 1200);
        return;
      }
      loaded = true;
      if (payload.index?.rebuilding) {
        setStatus(`显示最近一次纸上统计 · 正在后台更新 · ${num(payload.total, 0)} 个策略族`, "updating");
        clearTimeout(pollTimer); pollTimer = setTimeout(load, 2500);
      } else {
        setStatus(`已按纸上累计统计筛选 · ${num(payload.total, 0)} 个策略族`, "ready");
        clearTimeout(pollTimer);
      }
      render(payload.rows || [], payload);
    } catch (error) {
      if (serial !== request) return;
      setStatus(`读取失败：${error.message || error}`, "error");
    }
  }

  function detailRow(open) {
    const row = open.closest("tr[data-family-row]");
    if (!row) return null;
    const existing = row.nextElementSibling;
    if (existing?.classList.contains("sf-detail-row")) return existing;
    const detail = document.createElement("tr");
    detail.className = "sf-detail-row";
    detail.innerHTML = `<td colspan="7"><div class="sf-detail-inline" aria-live="polite"></div></td>`;
    row.after(detail);
    return detail;
  }

  function accountSnapshot(row) {
    return {
      id: row.paper_account_id,
      rule: row.word,
      name: row.display_name || row.word,
      sizing: row.mode,
      source: row.paper_source,
      pnl: row.pnl300,
      wins: row.paper_wins ?? (row.winrate300 != null && row.settled_trades != null ? Math.round(Number(row.winrate300) * Number(row.settled_trades)) : 0),
      losses: row.paper_losses ?? 0,
      cash: row.paper_cash,
      initialCapital: row.paper_initial_capital,
      maxDrawdown: row.max_drawdown,
      maxLossStreak: row.longest300,
      startedUs: row.paper_started_us,
      capLossCycles: row.paper_failures,
      balanceStatus: row.paper_balance_status,
      stopped: row.paper_status === "余额停止",
      failureStopped: Boolean(row.paper_failure_stopped) || row.paper_status === "11档失败停止",
    };
  }

  function exportMarkup(row) {
    const api = window.InventoryStrategyExport;
    if (!row.paper_source || !row.word || !api?.exportMount) return `<span class="candidate-note">暂无可导出的规则来源</span>`;
    // New-method batches are intentionally paper-only until their independent
    // live execution adapter is approved.  Do not render an action that the
    // backend will reject after the user clicks it.
    if (row.mode === "NEW" || String(row.paper_source).startsWith("new-methods-")) {
      return `<span class="candidate-note">仅纸上观察 · 暂不支持实盘导出</span>`;
    }
    return api.exportMount(row.paper_source, row.word, row.mode === "martin11" ? "martin11" : "fixed");
  }

  function variantMarkup(row) {
    const accountId = String(row.paper_account_id || "");
    const variantName = `${row.display_name || row.word || "未命名策略"}${row.paper_source ? ` · ${sourceLabel(row.paper_source)}` : ""}`;
    const detailButton = accountId
      ? `<button type="button" class="quality-button sf-account-detail-button" data-sf-account-detail="${esc(row.variant_id)}" aria-expanded="false"><span class="sf-variant-chevron">›</span>查看完整账户</button>`
      : `<span class="candidate-note">没有纸上账户 ID</span>`;
    return `<article class="sf-variant-card" data-sf-variant-row="${esc(row.variant_id)}">
      <div class="sf-variant-head"><div><div class="sf-variant-name">${esc(variantName)}</div><div class="sf-variant-subtitle">规则：${esc(row.word || "—")} · ${esc(accountId ? "已关联纸上账户" : "未关联纸上账户")}</div></div><div class="sf-variant-actions">${detailButton}${exportMarkup(row)}</div></div>
      <div class="sf-variant-meta"><span class="sf-source-chip">${esc(sourceLabel(row.paper_source || row.ref))}</span><span class="sf-status-chip">${esc(row.paper_status || "—")}</span><span>${esc(row.mode || "—")}</span></div>
      <div class="sf-variant-metrics"><div><span>已结算</span><strong>${num(row.settled_trades ?? row.n300, 0)} 笔</strong></div><div><span>胜率</span><strong>${pct(row.winrate300)}</strong></div><div><span>净收益</span><strong class="${Number(row.pnl300) >= 0 ? "is-positive" : "is-negative"}">${money(row.pnl300)}</strong></div><div><span>最大回撤</span><strong>${money(row.max_drawdown)}</strong></div><div><span>最大连亏</span><strong>${num(row.longest300, 0)} 次</strong></div><div><span>当前余额</span><strong>${money(row.paper_cash)}</strong></div></div>
    </article>`;
  }

  function mountAccountDetail(button) {
    const row = button.closest(".sf-variant-card[data-sf-variant-row]");
    if (!row) return;
    const existing = row.querySelector(":scope > .sf-account-detail-row");
    if (existing) {
      existing.remove();
      button.setAttribute("aria-expanded", "false");
      button.querySelector(".sf-variant-chevron")?.classList.remove("is-open");
      return;
    }
    const parent = row.closest(".sf-detail-inline");
    const variant = parent?._sfVariants?.get(button.dataset.sfAccountDetail);
    if (!variant) return;
    const detail = document.createElement("section");
    detail.className = "sf-account-detail-row";
    detail.innerHTML = `<div class="sf-account-detail-inline" aria-live="polite"></div>`;
    row.append(detail);
    const panel = detail.querySelector(".sf-account-detail-inline");
    const paper = window.PaperUI;
    if (!paper?.accountMount) {
      panel.innerHTML = `<div class="sf-detail-error">账户详情组件未加载。请按 Ctrl+F5 强制刷新完整目录。</div>`;
      return;
    }
    const ruleKey = `${variant.paper_source}:${variant.paper_account_id}:rules`;
    const ruleBlock = `<details class="sf-account-rules" data-fold="${esc(ruleKey)}"><summary>策略规则、成交口径与历史参考</summary><div data-persist-key="sf-rules:${esc(ruleKey)}" data-rule-source="${esc(variant.paper_source)}" data-rule-id="${esc(variant.word)}" data-rule-sizing="${esc(variant.mode || "fixed")}"><p role="status">展开后读取该批次冻结规则…</p></div></details>`;
    panel.innerHTML = ruleBlock + paper.accountMount(variant.paper_source, accountSnapshot(variant), []);
    button.setAttribute("aria-expanded", "true");
    button.querySelector(".sf-variant-chevron")?.classList.add("is-open");
    paper.refreshAccounts?.(panel);
    paper.refreshRules?.(panel);
  }

  async function loadDetail(open) {
    const familyId = open.dataset.family;
    const existing = open.closest("tr")?.nextElementSibling;
    if (existing?.classList.contains("sf-detail-row")) {
      existing.remove(); open.setAttribute("aria-expanded", "false"); open.querySelector(".row-chevron")?.classList.remove("is-open"); return;
    }
    const detail = detailRow(open); if (!detail) return;
    const panel = detail.querySelector(".sf-detail-inline");
    open.setAttribute("aria-expanded", "true"); open.querySelector(".row-chevron")?.classList.add("is-open");
    panel.innerHTML = `<div class="sf-detail-loading">正在加载纸上累计明细…</div>`;
    const serial = ++detailRequest;
    try {
      // The detail endpoint intentionally has a smaller allow-list than the
      // family-list endpoint.  `params()` also carries the list-page search
      // term, which used to make every expand request fail with HTTP 400.
      const query = params({ page: 1, pageSize: 200 });
      query.delete("sort");
      query.delete("search");
      query.set("includeFailed", "1");
      const response = await fetch(`/api/strategy-family/${encodeURIComponent(familyId)}?${query}`, { cache: "no-store" });
      const payload = await response.json();
      if (serial !== detailRequest) return;
      if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
      if (!payload.ready) { panel.innerHTML = `<div class="sf-detail-loading">索引仍在构建，请稍后重试。</div>`; return; }
      const source = payload.variants?.[0]?.paper_source || payload.variants?.[0]?.ref;
      const variants = payload.variants || [];
      const emptyNote = variants.length && variants.every((row) => Number(row.settled_trades ?? row.n300 ?? 0) === 0)
        ? `<p class="candidate-note sf-no-trades">该来源下的纸上版本目前尚未成交，所以胜率、收益和回撤显示为“—/0”；这不是明细丢失。</p>` : "";
      const detailName = payload.variants?.[0]?.display_name || "策略族明细";
      panel.innerHTML = `<div class="sf-detail-heading"><div><strong>${esc(detailName)} · ${esc(sourceLabel(source))}</strong><span>${num(payload.total, 0)} 个纸上版本 · 每个版本独立统计</span></div><button type="button" class="quality-button" data-sf-close>收起</button></div>
        <div class="sf-detail-guide"><strong>先看这里</strong><span>每个卡片对应一个独立纸上账户；点击“查看完整账户”展开曲线、轮次、连亏、手续费、成交诊断和冻结规则。旧批次不会并入新批次，只会在“来源”中单独显示。</span></div>
        ${emptyNote}<div class="sf-variant-list">${variants.map(variantMarkup).join("") || '<div class="sf-empty"><strong>没有纸上子项</strong><span>该策略族暂时没有可展示的纸上账户。</span></div>'}</div>`;
      panel._sfVariants = new Map(variants.map((row) => [String(row.variant_id), row]));
    } catch (error) {
      if (serial === detailRequest) panel.innerHTML = `<div class="sf-detail-error">详情读取失败：${esc(error.message || error)}</div>`;
    }
  }

  function bind() {
    if (!$('panel-strategy-families')) return;
    ["sf-group", "sf-sort", "sf-source", "sf-min-trades", "sf-min-win"].forEach((id) => $(id)?.addEventListener("change", () => { page = 1; load(); }));
    let searchTimer; $("sf-search")?.addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => { page = 1; load(); }, 280); });
    $("sf-reset")?.addEventListener("click", () => {
      $("sf-search").value = "";
      $("sf-min-trades").value = "";
      $("sf-min-win").value = "";
      $("sf-source").value = "current";
      $("sf-group").value = "mirror";
      $("sf-sort").value = "variants";
      page = 1;
      load();
    });
    $("sf-refresh")?.addEventListener("click", () => { loaded = false; page = 1; load(); });
    document.addEventListener("click", (event) => {
      const exportButton = event.target.closest?.("button[data-export-strategy]");
      if (exportButton) {
        window.InventoryStrategyExport?.handleExport?.(exportButton);
        return;
      }
      const accountButton = event.target.closest?.("[data-sf-account-detail]");
      if (accountButton) { mountAccountDetail(accountButton); return; }
      const open = event.target.closest?.(".strategy-family-open");
      if (open) { loadDetail(open); return; }
      if (event.target.closest?.("[data-sf-close]")) { event.target.closest(".sf-detail-row")?.remove(); return; }
      const button = event.target.closest?.("[data-sf-page]");
      if (button && !button.disabled) {
        page = button.dataset.sfPage === "prev" ? page - 1 : button.dataset.sfPage === "next" ? page + 1 : Math.max(1, Number($("sf-pagination [data-sf-jump]")?.value || 1));
        load();
      }
    });
    window.addEventListener("monitor-tab-change", () => { if (!$("panel-strategy-families")?.hidden && !loaded) load(); });
    if (!$("panel-strategy-families")?.hidden) load();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind, { once: true }); else bind();
})();
