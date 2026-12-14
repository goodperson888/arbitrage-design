"use strict";

/* Shared read-only loading controls; unrelated views never share a busy flag. */
((root) => {
  const esc = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const bytes = value => value == null ? "—" : Number(value) < 1048576 ? `${(Number(value) / 1024).toFixed(1)} KB` : `${(Number(value) / 1048576).toFixed(1)} MB`;
  async function readJSON(url, options = {}, dependencies = {}) {
    const request = dependencies.fetch || ((...args) => root.fetch(...args));
    const later = dependencies.later || root.setTimeout, cancel = dependencies.cancel || root.clearTimeout;
    const controller = new AbortController(), outer = options.signal;
    const abort = () => controller.abort();
    const aborted = () => Object.assign(new Error("读取已取消"), { name: "AbortError" });
    if (outer?.aborted) throw aborted();
    outer?.addEventListener("abort", abort, { once: true });
    let timer, abortListener;
    try {
      const expired = new Promise((_, reject) => {
        abortListener = () => reject(aborted());
        controller.signal.addEventListener("abort", abortListener, { once: true });
        timer = later(() => { reject(new Error("请求超时，请重试；后台统计继续进行")); controller.abort(); }, options.timeoutMs || 10000);
      });
      const value = (async () => {
        const response = await request(url, { cache: "no-store", ...options, signal: controller.signal });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
        return data;
      })();
      return await Promise.race([value, expired]);
    } finally {
      if (timer != null) cancel(timer);
      outer?.removeEventListener("abort", abort);
      if (abortListener) controller.signal.removeEventListener("abort", abortListener);
    }
  }

  function createReader(options = {}) {
    let revision = 0, active;
    return {
      async read(url, context) {
        const token = ++revision;
        active?.abort();
        const controller = new AbortController(); active = controller;
        options.state?.(true, context);
        try {
          const value = await readJSON(url, { signal: controller.signal, timeoutMs: options.timeoutMs }, options);
          if (token !== revision) return { stale: true };
          options.render?.(value, context);
          return { ok: true, value };
        } catch (error) {
          if (token !== revision) return { stale: true };
          options.error?.(error, context);
          return { ok: false };
        } finally {
          if (token === revision) { active = null; options.state?.(false, context); }
        }
      },
      cancel() { ++revision; active?.abort(); active = null; options.state?.(false); },
      get busy() { return Boolean(active); },
    };
  }

  function progressMarkup(progress = {}, label = "历史统计") {
    const labels = { waiting: "等待读取", restoring_index: "恢复独立索引", reading: "读取新增记录", summarizing: "更新统计汇总", saving_index: "提交独立索引", ready: "已同步", error: "统计暂停" };
    const behind = progress.totalBytes > (progress.readBytes || 0);
    const phase = progress.phase === "ready" && behind ? "reading" : progress.phase;
    let stage = labels[phase] || "准备读取";
    if (phase === "reading" && progress.indexFormat === "sqlite-v2") {
      stage = progress.indexMode === "indexed" || progress.resumedBytes > 0 ? "从已保存位置继续" : "建立历史索引";
      if (progress.throttled) stage += "（优先保障行情）";
    }
    const percent = progress.percent == null ? null : Math.max(0, Math.min(100, Number(progress.percent)));
    const parts = [];
    if (progress.totalBytes > 0) parts.push(`${bytes(progress.readBytes || 0)} / ${bytes(progress.totalBytes)}`);
    if (percent != null) parts.push(`${percent.toFixed(1)}%`);
    if (progress.events != null) parts.push(`已处理 ${Number(progress.events).toLocaleString("zh-CN")} 条`);
    if (progress.bytesPerSecond > 0 && phase !== "ready") parts.push(`${bytes(progress.bytesPerSecond)}/秒`);
    if (progress.elapsedSeconds > 0 && phase !== "ready") parts.push(`已用 ${Math.round(progress.elapsedSeconds)} 秒`);
    if (progress.remainingSeconds > 0 && phase === "reading" && progress.elapsedSeconds >= 10 &&
        (progress.readBytes - (progress.resumedBytes || 0)) >= 1024 * 1024) {
      const seconds = progress.remainingSeconds;
      const duration = seconds >= 3600 ? `${Math.floor(seconds / 3600)} 小时 ${Math.floor(seconds % 3600 / 60)} 分钟` :
        seconds >= 60 ? `${Math.ceil(seconds / 60)} 分钟` : `${seconds} 秒`;
      parts.push(`预计剩余约 ${duration}`);
    }
    const complete = phase === "ready";
    const warning = progress.error || progress.indexError;
    return `<div class="analysis-progress" role="status" aria-live="polite"><div><strong>${esc(label)} · ${esc(stage)}</strong><span>${esc(parts.join(" · "))}</span></div>${complete ? "" : `<progress max="100" ${percent == null ? "" : `value="${percent}"`} aria-label="${esc(label)}读取进度"></progress>`}${warning ? `<small>${esc(warning)}</small>` : ""}${complete || phase === 'error' ? "" : '<small>当前为部分统计，历史同步期间仍可查看实时账户。</small>'}</div>`;
  }

  const api = { readJSON, createReader, progressMarkup };
  root.AnalysisUI = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;

  if (typeof document !== "undefined") {
    let busy = false, last;
    const visible = id => document.getElementById(id) && !document.getElementById(id).hidden;
    async function refresh() {
      const details = [...document.querySelectorAll("[data-account-source]")].filter(node => !node.closest("[hidden], details:not([open])"));
      if (busy || document.hidden || !(visible("panel-combinations") || visible("panel-quality") || details.length)) return;
      busy = true;
      try {
        last = await readJSON("/api/analysis-status", { timeoutMs: 4000 });
        root.dispatchEvent(new CustomEvent("analysis-progress", { detail: last }));
        for (const node of details) {
          const status = last.accounts?.[node.dataset.accountSource];
          const target = node.querySelector("[data-analysis-progress]");
          if (target && status) target.innerHTML = progressMarkup(status, "本批次历史同步");
        }
        const quality = document.getElementById("quality-progress");
        if (quality && visible("panel-quality")) quality.innerHTML = progressMarkup(last.quality, "异常证据");
      } catch (_) { /* The owning view reports request errors; retain its last progress. */ }
      finally { busy = false; }
    }
    root.addEventListener("monitor-tab-change", refresh);
    document.addEventListener("toggle", refresh, true);
    root.setInterval(refresh, 1500);
  }
})(typeof window !== "undefined" ? window : globalThis);
