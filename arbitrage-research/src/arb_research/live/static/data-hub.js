"use strict";

(() => {
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const finite = (v) => (typeof v === "number" || typeof v === "string" && v.trim() !== "") && Number.isFinite(Number(v));
  const num = (v, digits = 0) => finite(v) ? Number(v).toLocaleString("zh-CN", { maximumFractionDigits: digits }) : "—";
  const money = (v, signed = true) => finite(v) ? `${signed && Number(v) > 0 ? "+" : ""}${num(v, 4)}U` : "—";
  const stamp = (v) => finite(v) ? new Date(Number(v) / 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "—";
  const bytes = (v) => !finite(v) ? "—" : Number(v) < 1024 ? `${num(v)} B` : Number(v) < 1024 ** 2 ? `${num(Number(v) / 1024, 2)} KiB` : Number(v) < 1024 ** 3 ? `${num(Number(v) / 1024 ** 2, 2)} MiB` : `${num(Number(v) / 1024 ** 3, 2)} GiB`;
  const busy = (job) => ["running", "cancelling"].includes(job?.status);
  const kindLabel = (kind) => ({ statistics: "统计包", market: "行情包" }[kind] || "数据包");
  const id = (v) => /^[a-f0-9]{32}$/.test(String(v));
  function notesMarkup(result = {}) {
    const notes = [...(result.missing || []), ...(result.warnings || []).slice(0, 5).map((w) => `${w.stream} 第${w.line}行：${w.message}`)];
    return `${result.warningCount ? `<p class="rules-warning">共${num(result.warningCount)}条质量提示；以下最多显示5条例子。缺失或损坏内容未计作有效记录。</p>` : ""}${notes.map((v) => `<p class="candidate-note">${esc(v)}</p>`).join("")}`;
  }
  function previewMarkup(preview) {
    if (!preview) return '<p class="candidate-note">选择文件后，在这里核对来源、周期与新增记录。</p>';
    const counts = [["新增", preview.newRecords], ["重复", preview.duplicateRecords], ["冲突", preview.conflicts]];
    return `<p><strong>${esc(preview.source?.label)}</strong> · ${esc(kindLabel(preview.selection?.kind))} · ${esc((preview.selection?.periods || []).join(" / "))}分钟</p><p class="candidate-note">范围：${esc(preview.selection?.from || "全部起日")} 至 ${esc(preview.selection?.to || "全部止日")}（北京）。来源 ${esc(preview.source?.id)}。</p><dl class="dh-preview-counts">${counts.map(([label, count]) => `<div><dt>${label}</dt><dd>${num(count)}</dd></div>`).join("")}</dl><p>${preview.canImport ? "预览完成，可确认归集。重复记录不会重复统计。" : "发现历史冲突，已阻止导入。请核对是否复制或修改了同一设备的历史文件。"}</p>${notesMarkup(preview)}${(preview.conflictExamples || []).slice(0, 5).map((r) => `<p class="rules-warning">冲突：${esc(r.stream)} 第${num(r.line)}行</p>`).join("")}`;
  }
  function accountsMarkup(accounts = [], sources = []) {
    const names = new Map(sources.map((source) => [source.id, source.label]));
    if (!accounts.length) return '<tr><td colspan="10">没有符合条件的归集账户。请导入统计包，或调整来源与策略筛选。</td></tr>';
    return accounts.map((a) => `<tr><th>${esc(a.rule || a.id)}<span class="dh-meta">${esc(names.get(a.sourceId) || a.sourceId)} · ${esc(a.sourceId?.slice(0, 8))}</span><span class="dh-meta">版本 ${esc(a.metadata?.definitionVersion || a.versionKey?.slice(0, 8) || "未标明")} · ${esc(a.id)}${a.startedUs ? ` · 起始 ${stamp(a.startedUs)}` : ""}</span></th><td>${esc(a.sizing === "martin11" ? "11档倍投" : a.sizing === "fixed" ? "固定金额" : a.sizing)}</td><td>${money(a.pnl)}</td><td>${money(a.completedPnl)}</td><td>${money(a.cyclePnl)}</td><td>${num(a.wins)} / ${num(a.losses)}</td><td>${num(a.maxLossStreak)}</td><td>${num(a.step)}${a.stopped || a.failureStopped ? '<span class="dh-meta">已停止开仓</span>' : ""}</td><td>${money(a.maxDrawdown, false)}</td><td>${stamp(a.snapshotAtUs)}</td></tr>`).join("");
  }
  function jobText(job) {
    if (!job) return "尚无任务。导出、校验和生成目录会在后台执行。";
    const kind = { export: "导出", preview: "上传与预览", import: "归集", materialize: "生成回测目录" }[job.kind] || "任务";
    const status = { running: "进行中", cancelling: "正在取消", completed: "已完成", cancelled: "已取消", failed: "失败" }[job.status] || job.status;
    const p = job.progress || {}, parts = [];
    if (p.totalBytes) parts.push(`上传 ${bytes(p.uploadedBytes)} / ${bytes(p.totalBytes)}`);
    if (p.totalFiles != null) parts.push(`文件 ${num(p.files)} / ${num(p.totalFiles)}`);
    if (p.totalObjects != null) parts.push(`分块 ${num(p.objects)} / ${num(p.totalObjects)}`);
    if (p.rows != null || p.records != null) parts.push(`已处理 ${num(p.rows ?? p.records)} 条`);
    return `${kind}${status}${parts.length ? " · " + parts.join(" · ") : ""}${job.error ? "：" + job.error : ""}`;
  }
  const api = { esc, num, money, bytes, busy, previewMarkup, accountsMarkup, jobText };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (typeof window === "undefined") return;
  window.DataHubUI = api;
  const get = (name) => document.getElementById(`dh-${name}`);
  const panel = document.getElementById("panel-data-hub");
  if (!panel) return;
  const UI = window.PaperUI;
  let state = null, preview = null, sending = false, page = 1, pageSize = 30;
  let timer = null, statusAbort = null, queryAbort = null, renderedJob = "", queryVersion = 0, statusVersion = 0, labelDirty = false;
  const visible = () => !document.hidden && !panel.hidden;
  const setError = (error) => { get("error").hidden = !error; get("error").textContent = error || ""; };
  function controls() {
    const locked = sending || busy(state?.job) || state?.available === false;
    panel.querySelectorAll("[data-dh-mutation]").forEach((button) => { button.disabled = locked; });
    get("confirm").disabled = locked || !preview?.canImport;
    get("discard").disabled = locked || !preview;
    get("cancel").disabled = !busy(state?.job) || state?.job?.status === "cancelling";
    get("export-form").setAttribute("aria-busy", String(locked && state?.job?.kind === "export"));
    get("import-form").setAttribute("aria-busy", String(sending || busy(state?.job) && ["preview", "import"].includes(state.job.kind)));
  }
  async function request(path, body, signal) {
    if (body === undefined && window.AnalysisUI) return window.AnalysisUI.readJSON(`/api/data-hub${path}`, { signal });
    const response = await fetch(`/api/data-hub${path}`, body === undefined ? { signal } : {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal,
    });
    let result;
    try { result = await response.json(); } catch { throw new Error("服务未返回有效归集数据，请刷新后重试。"); }
    if (!response.ok) throw new Error(result.error || `请求失败（${response.status}）`);
    return result;
  }
  async function records() {
    if (!visible()) return;
    queryAbort?.abort(); queryAbort = new AbortController();
    const version = ++queryVersion;
    const query = new URLSearchParams({ source: get("source-filter").value, search: get("search").value.trim(), sizing: get("sizing").value, page, pageSize });
    get("refresh").disabled = true;
    try {
      const data = await request(`/records?${query}`, undefined, queryAbort.signal);
      if (version !== queryVersion || !visible()) return;
      const selected = get("source-filter").value;
      get("source-filter").innerHTML = '<option value="">全部来源</option>' + data.sources.map((s) => `<option value="${esc(s.id)}">${esc(s.label)} · ${esc(s.id.slice(0, 8))}</option>`).join("");
      if (data.sources.some((s) => s.id === selected)) get("source-filter").value = selected;
      get("summary").textContent = `共${num(data.summary.sources)}个来源、${num(data.summary.records)}条去重后的来源记录，覆盖${num(data.summary.uniqueMarkets)}个不同市场。当前电脑的运行账户不自动加入归集。`;
      get("accounts").innerHTML = accountsMarkup(data.accounts, data.sources);
      updatePager(data.pagination); page = data.pagination.page;
      get("sources").innerHTML = data.sources.map((s) => `<div class="dh-source-row"><div><strong>${esc(s.label)}</strong><span class="dh-meta">${esc(s.id)} · ${num(s.records)}条 · ${num(s.markets)}场</span><span class="dh-meta">${stamp(s.firstUs)} 至 ${stamp(s.lastUs)}（仅已有记录覆盖）</span></div><button type="button" data-materialize="${esc(s.id)}" data-dh-mutation>生成回测目录</button></div>`).join("") || '<p class="candidate-note">还没有已归集来源。</p>';
      const names = new Map(data.sources.map((s) => [s.id, s.label]));
      get("history").innerHTML = data.imports.map((r) => `<div class="dh-history-row"><div>${esc(names.get(r.source) || r.source)} · ${esc(kindLabel(r.kind))}<span class="dh-meta">${stamp(r.atUs)} · 新增${num(r.added)} / 重复${num(r.duplicates)} · ${r.active ? "已归集" : "已撤销"}</span><span class="dh-meta">${esc(r.id)}</span></div>${r.active && id(r.id) ? `<button type="button" data-undo="${esc(r.id)}" data-dh-mutation>撤销本次归集</button>` : ""}</div>`).join("") || '<p class="candidate-note">还没有导入记录。最多显示最近100次。</p>';
      controls();
    } catch (error) { if (error.name !== "AbortError" && version === queryVersion) setError(error.message); }
    finally { if (version === queryVersion) get("refresh").disabled = false; }
  }
  get("pagination").innerHTML = UI.pagerMarkup("dh");
  const updatePager = UI.bindPager("dh", (next, size) => { page = next; pageSize = size; records(); });
  function result(job) {
    if (!job || busy(job)) return;
    const key = `${job.id}:${job.status}`;
    if (renderedJob === key) return;
    renderedJob = key;
    const r = job.result;
    if (job.status !== "completed" || !r) return;
    if (job.kind === "preview") {
      preview = r; get("preview").innerHTML = previewMarkup(r);
      get("result").textContent = "预览完成。请在上方核对后确认归集。";
    } else if (job.kind === "export") {
      get("result").innerHTML = `<p>已生成${esc(kindLabel(r.kind))}：${num(r.records)}条数据记录，另有${num(r.contextRecords)}条策略上下文，${bytes(r.bytes)}。${r.incremental ? "这是增量包，请保留此前已导出的包。" : "这是所选范围的完整包。"}</p>${id(r.packageId) ? `<p class="dh-downloads"><a href="/api/data-hub/download?id=${r.packageId}">下载数据包</a></p>` : ""}${notesMarkup(r)}`;
    } else if (job.kind === "import") {
      preview = null; get("preview").innerHTML = previewMarkup(null);
      get("result").textContent = r.alreadyImported ? "这个数据包已归集，未重复统计。" : `归集完成：新增${num(r.newRecords)}条，跳过${num(r.duplicateRecords)}条重复记录。原始账本未改动。`;
      records();
    } else if (job.kind === "materialize") {
      get("result").innerHTML = `<p>已生成研究目录，共${num(r.records)}条记录：</p><p><code>${esc(r.path)}</code></p><p class="candidate-note">目录含COLLECTION.json完成标记；按来源使用，不能作为运行账户恢复目录。</p>`;
    }
    controls();
  }
  async function refreshState() {
    clearTimeout(timer);
    if (!visible()) return;
    statusAbort?.abort(); statusAbort = new AbortController();
    const version = ++statusVersion;
    try {
      const next = await request("", undefined, statusAbort.signal);
      if (!visible() || version !== statusVersion) return;
      state = next;
      if (!labelDirty && document.activeElement !== get("label")) get("label").value = state.identity?.label || "";
      get("directory").textContent = state.available ? `归集存储：${state.directory}。设备标识 ${state.identity.id.slice(0, 8)}。` : "此服务未配置数据目录，不能归集。";
      get("job").textContent = jobText(state.job);
      get("exports").innerHTML = state.exports?.length ? `<p class="candidate-note">最近生成的包（${state.exports.length}个以内，重启后仍可下载）：</p>${state.exports.filter((r) => id(r.id)).map((r) => `<a href="/api/data-hub/download?id=${r.id}">${stamp(r.createdAtUs)} · ${bytes(r.bytes)}</a>`).join("")}` : "";
      result(state.job); controls();
    } catch (error) { if (error.name !== "AbortError" && version === statusVersion) setError(error.message); }
    finally { if (visible() && version === statusVersion) timer = setTimeout(refreshState, busy(state?.job) || sending ? 1500 : 15000); }
  }
  async function action(run) {
    setError(""); sending = true; controls();
    try {
      const value = await run();
      if (value?.status && value?.kind) state = { ...state, job: value };
      await refreshState();
      return value;
    } catch (error) { setError(error.message); return null; }
    finally { sending = false; controls(); }
  }
  get("label").addEventListener("input", () => { labelDirty = true; });
  get("source-form").addEventListener("submit", (e) => { e.preventDefault(); action(async () => { const result = await request("/source", { label: get("label").value }); labelDirty = false; return result; }); });
  get("export-form").addEventListener("submit", (e) => {
    e.preventDefault();
    if (get("from").value && get("to").value && get("from").value > get("to").value) { setError("开始日期不能晚于结束日期。"); return; }
    const periods = [5, 15].filter((p) => get(`period-${p}`).checked);
    if (!periods.length) { setError("至少选择一个市场周期。"); return; }
    action(() => request("/export", { kind: get("kind").value, from: get("from").value, to: get("to").value, periods, incremental: get("incremental").checked }));
  });
  get("import-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const file = get("file").files[0];
    if (!file) { setError("请先选择数据包。"); return; }
    action(async () => {
      if (preview) await request("/discard", { previewId: preview.previewId });
      preview = null; get("preview").innerHTML = '<p>正在上传并预览，请等待后台检查完成。</p>';
      const response = await fetch("/api/data-hub/upload", { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file });
      const value = await response.json();
      if (!response.ok) throw new Error(value.error || "上传失败，请重新选择文件。");
      return value;
    });
  });
  get("confirm").addEventListener("click", () => { if (preview?.canImport) action(() => request("/import", { previewId: preview.previewId })); });
  get("discard").addEventListener("click", () => action(async () => { await request("/discard", { previewId: preview.previewId }); preview = null; get("preview").innerHTML = previewMarkup(null); }));
  get("cancel").addEventListener("click", () => { if (state?.job) action(() => request("/cancel", { jobId: state.job.id })); });
  get("filter-form").addEventListener("submit", (e) => { e.preventDefault(); setError(""); page = 1; records(); });
  get("refresh").addEventListener("click", () => { setError(""); records(); refreshState(); });
  get("sources").addEventListener("click", (e) => { const button = e.target.closest("[data-materialize]"); if (button) action(() => request("/materialize", { sourceId: button.dataset.materialize })); });
  get("history").addEventListener("click", (e) => { const button = e.target.closest("[data-undo]"); if (button) action(async () => { await request("/undo", { packageId: button.dataset.undo }); await records(); }); });
  function visibility() {
    clearTimeout(timer);
    if (visible()) { refreshState(); records(); }
    else { statusAbort?.abort(); queryAbort?.abort(); }
  }
  window.addEventListener("monitor-tab-change", visibility);
  document.addEventListener("visibilitychange", visibility);
  visibility();
})();
