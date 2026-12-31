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
    if (value === "inventory") return "原有81条候选";
    if (value === "legacy") return "原策略";
    const match = value.match(/^new-methods-\d{8}-d(300|1000)$/);
    if (match) return `新方法首批 · ${match[1] === "1000" ? "1秒" : "300毫秒"}`;
    return value || "未标注来源";
  }
  let page = 1, pageSize = 30, loaded = false, request = 0, detailRequest = 0, pollTimer = null;

  function params(extra = {}) {
    return new URLSearchParams({
      page, pageSize, groupMode: $("sf-group")?.value || "mirror", sort: $("sf-sort")?.value || "variants",
      search: $("sf-search")?.value.trim() || "", minTrades: $("sf-min-trades")?.value || "",
      minWinRate: $("sf-min-win")?.value ? String(Number($("sf-min-win").value) / 100) : "",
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
    const range = row.min_minutes == null ? "" : ` · ${num(row.min_minutes, 0)}–${num(row.max_minutes, 0)}分钟`;
    return `${label}${range}`;
  }

  function render(rows, payload) {
    const body = $("sf-rows"); if (!body) return;
    // A ready response may carry stale=true while a newer paper-ledger
    // snapshot is rebuilt in the background.  Keep the rows visible in that
    // case; only the first build should replace the table with a loading state.
    const building = !payload?.ready && ["building", "queued", "stale"].includes(payload?.index?.status);
    const emptyTitle = building ? "纸上账本索引正在更新" : "没有符合条件的纸上策略族";
    const emptyHint = building ? "只读取纸上交易账本；完成后会自动刷新，不会加载本地回测候选。" : "可放宽最低结算笔数或胜率条件。";
    body.innerHTML = rows.length ? rows.map((row) => `<tr data-family-row="${esc(row.family_id)}">
      <th scope="row"><button type="button" class="strategy-family-open" data-family="${esc(row.family_id)}" aria-expanded="false"><span class="row-chevron">›</span><span class="family-readable-name">${esc(readable(row))}</span></button><span class="inventory-sub">纸上累计 · ${num(row.variant_count, 0)} 个金额版本 · 来源：${esc(sourceLabel(row.paper_source))}</span></th>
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
      panel.innerHTML = `<div class="sf-detail-heading"><div><strong>${esc(payload.variants?.[0]?.display_name || "策略族明细")}</strong><span>${num(payload.total, 0)} 个纸上版本 · 来源：${esc(sourceLabel(source))}</span></div><button type="button" class="quality-button" data-sf-close>收起</button></div>
        ${emptyNote}<div class="table-scroll"><table class="candidate-table sf-detail-table"><thead><tr><th>策略版本</th><th>金额模式</th><th>纸上状态</th><th>已结算</th><th>胜率</th><th>净收益</th><th>最大回撤 / 连亏</th></tr></thead><tbody>${variants.map((row) => `<tr><th scope="row"><span class="family-readable-name">${esc(row.display_name || row.word)}</span><span class="inventory-sub">来源：${esc(sourceLabel(row.paper_source || row.ref))} · 内部账户 ${esc(row.variant_id)}</span></th><td>${esc(row.mode || "—")}</td><td>${esc(row.paper_status || "—")}</td><td>${num(row.settled_trades ?? row.n300, 0)} 笔</td><td>${pct(row.winrate300)}</td><td>${money(row.pnl300)}</td><td>${money(row.max_drawdown)} / ${num(row.longest300, 0)} 次</td></tr>`).join("") || '<tr><td colspan="7">没有纸上子项</td></tr>'}</tbody></table></div>`;
    } catch (error) {
      if (serial === detailRequest) panel.innerHTML = `<div class="sf-detail-error">详情读取失败：${esc(error.message || error)}</div>`;
    }
  }

  function bind() {
    if (!$('panel-strategy-families')) return;
    ["sf-group", "sf-sort", "sf-min-trades", "sf-min-win"].forEach((id) => $(id)?.addEventListener("change", () => { page = 1; load(); }));
    let searchTimer; $("sf-search")?.addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => { page = 1; load(); }, 280); });
    $("sf-reset")?.addEventListener("click", () => {
      $("sf-search").value = "";
      $("sf-min-trades").value = "";
      $("sf-min-win").value = "";
      $("sf-group").value = "mirror";
      $("sf-sort").value = "variants";
      page = 1;
      load();
    });
    $("sf-refresh")?.addEventListener("click", () => { loaded = false; page = 1; load(); });
    document.addEventListener("click", (event) => {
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
