"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const num = (v, digits = 2) => v == null || Number.isNaN(Number(v)) ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: digits });
  const pct = (v) => v == null ? "—" : `${(Number(v) * 100).toFixed(1)}%`;
  const money = (v) => v == null ? "—" : `${Number(v) >= 0 ? "+" : ""}${Number(v).toFixed(2)}U`;
  let page = 1, pageSize = 30, loaded = false, request = 0, detailRequest = 0, pollTimer = null;

  function params(extra = {}) {
    const query = new URLSearchParams({
      page, pageSize, groupMode: $("sf-group")?.value || "mirror", sort: $("sf-sort")?.value || "variants",
      search: $("sf-search")?.value.trim() || "", minTrades: $("sf-min-trades")?.value || "",
      minWinRate: $("sf-min-win")?.value ? String(Number($("sf-min-win").value) / 100) : "",
      bothDelayOnly: $("sf-both-delay")?.checked === false ? "0" : "1", ...extra,
    });
    return query;
  }

  function setStatus(text, tone = "") {
    const node = $("sf-status"); if (!node) return;
    node.textContent = text; node.dataset.tone = tone;
  }

  function pager(total, pages) {
    const node = $("sf-pagination");
    if (!node) return;
    node.innerHTML = `<div class="research-pagination"><button type="button" data-sf-page="prev" ${page <= 1 ? "disabled" : ""}>上一页</button><span>第 ${page} / ${pages || 1} 页 · 共 ${num(total, 0)} 个族</span><button type="button" data-sf-page="next" ${page >= pages ? "disabled" : ""}>下一页</button><label>跳转<input data-sf-jump type="number" min="1" max="${pages || 1}" value="${page}"></label><button type="button" data-sf-page="jump">跳转</button></div>`;
  }

  function render(rows, payload) {
    const body = $("sf-rows");
    if (!body) return;
    body.innerHTML = rows.length ? rows.map((row) => `<tr>
      <th scope="row"><button type="button" class="strategy-family-open" data-family="${esc(row.family_id)}"><span class="row-chevron">›</span>${esc(row.family_id)}</button><span class="inventory-sub">展示族，不是可直接下单账户</span></th>
      <td>${num(row.variant_count, 0)} / ${num(row.core_count, 0)}</td>
      <td>${num(row.passed_count, 0)} / ${num(row.variant_count, 0)}</td>
      <td>${row.min_minutes == null ? "—" : `${num(row.min_minutes, 0)}–${num(row.max_minutes, 0)} 分钟`}</td>
      <td>${pct(row.winrate_best_300)} / ${pct(row.winrate_best_1s)}</td>
      <td>${money(row.pnl_best_300)} / ${money(row.pnl_best_1s)}</td>
      <td><button type="button" class="quality-button strategy-family-open" data-family="${esc(row.family_id)}">展开子项</button></td>
    </tr>`).join("") : '<tr><td colspan="7">没有符合条件的策略族；可关闭“两延迟都满足”或放宽筛选。</td></tr>';
    $("sf-summary").textContent = `索引 ${payload.index?.status || "—"} · 子策略 ${num(payload.index?.rows, 0)} · 展示族 ${num(payload.total, 0)} · 当前只传输本页族汇总`;
    pager(payload.total || 0, payload.totalPages || 0);
  }

  async function load() {
    if (!$("panel-strategy-families") || $("panel-strategy-families").hidden) return;
    const serial = ++request;
    setStatus("正在读取族级索引，不扫描逐笔账本…");
    try {
      const response = await fetch(`/api/strategy-families?${params()}`, { cache: "no-store" });
      const payload = await response.json();
      if (serial !== request) return;
      if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
      if (!payload.ready) {
        render([], { ...payload, total: 0 });
        const status = payload.index?.status || "building";
        setStatus(status === "unavailable" ? (payload.index?.error || "没有找到 T123 研究结果") : `独立索引${status === "queued" ? "排队构建" : "正在构建"}… 已完成 ${num(payload.index?.rowsBuilt, 0)} 条`, status);
        clearTimeout(pollTimer); pollTimer = setTimeout(load, 1800);
        return;
      }
      loaded = true;
      setStatus(`已按子策略筛选 · ${num(payload.total, 0)} 个展示族`, "ready");
      render(payload.rows || [], payload);
    } catch (error) {
      if (serial !== request) return;
      setStatus(`读取失败：${error.message || error}`, "error");
    }
  }

  async function loadDetail(familyId) {
    const detail = $("sf-detail"); if (!detail) return;
    const serial = ++detailRequest;
    detail.hidden = false; detail.innerHTML = `<p class="candidate-note">正在按需加载 ${esc(familyId)} 的子策略…</p>`;
    try {
      const query = params({ page: 1, pageSize: 200 }); query.delete("sort"); query.set("includeFailed", "1");
      const response = await fetch(`/api/strategy-family/${encodeURIComponent(familyId)}?${query}`, { cache: "no-store" });
      const payload = await response.json();
      if (serial !== detailRequest) return;
      if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
      if (!payload.ready) { detail.innerHTML = `<p class="candidate-note">索引仍在构建，请稍后重试。</p>`; return; }
      detail.innerHTML = `<div class="panel-heading compact"><h3>${esc(familyId)} · 子策略详情</h3><button type="button" class="quality-button" data-sf-close>收起</button></div>
        <p class="candidate-note">${num(payload.total, 0)} 个子项；每个子项仍保留自己的间隔、偏移、序列和两种延迟结果。</p>
        <div class="table-scroll"><table class="candidate-table"><thead><tr><th>规则版本</th><th>间隔 / 偏移</th><th>序列 / 模式</th><th>300ms</th><th>1秒</th><th>收益 300ms / 1秒</th><th>最长连亏</th></tr></thead><tbody>${(payload.variants || []).map((row) => `<tr><th scope="row">${esc(row.variant_id)}<span class="inventory-sub">${esc(row.category || "未分类")}</span></th><td>${num(row.minutes, 0)}m / ${num(row.offset, 2)}</td><td>${esc(row.word)} / ${esc(row.mode)}</td><td>${num(row.n300, 0)} 笔 · ${pct(row.winrate300)}</td><td>${num(row.n1s, 0)} 笔 · ${pct(row.winrate1s)}</td><td>${money(row.pnl300)} / ${money(row.pnl1s)}</td><td>${num(row.longest300, 0)} / ${num(row.longest1s, 0)}</td></tr>`).join("") || '<tr><td colspan="7">没有子项</td></tr>'}</tbody></table></div>`;
    } catch (error) { if (serial === detailRequest) detail.innerHTML = `<p class="candidate-note">详情读取失败：${esc(error.message || error)}</p>`; }
  }

  function bind() {
    if (!$('panel-strategy-families')) return;
    ["sf-group", "sf-sort", "sf-min-trades", "sf-min-win", "sf-both-delay"].forEach((id) => $(id)?.addEventListener("change", () => { page = 1; load(); }));
    let searchTimer; $("sf-search")?.addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => { page = 1; load(); }, 280); });
    $("sf-refresh")?.addEventListener("click", () => { loaded = false; page = 1; load(); });
    document.addEventListener("click", (event) => {
      const open = event.target.closest?.(".strategy-family-open");
      if (open) { loadDetail(open.dataset.family); return; }
      if (event.target.closest?.("[data-sf-close]")) { $("sf-detail").hidden = true; return; }
      const button = event.target.closest?.("[data-sf-page]");
      if (button && !button.disabled) { page = button.dataset.sfPage === "prev" ? page - 1 : button.dataset.sfPage === "next" ? page + 1 : Math.max(1, Number($("sf-pagination [data-sf-jump]")?.value || 1)); load(); }
    });
    window.addEventListener("monitor-tab-change", () => { if (!$("panel-strategy-families")?.hidden && !loaded) load(); });
    if (!$("panel-strategy-families")?.hidden) load();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind, { once: true }); else bind();
})();
