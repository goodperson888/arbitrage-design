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

  const labels = { idle: '按需休眠', paused: '已暂停', waiting: "等待读取", restoring_index: "恢复独立索引", reading: "读取新增记录", summarizing: "更新统计汇总", saving_index: "提交独立索引", ready: "已同步", error: "统计暂停" };
  const steps = { restore: '校验已存索引', rounds: '整理账户轮次', execution_diagnostics: '整理执行记录', trades: '整理新增成交', sqlite: '写入本机数据库' };
  function delayNote(p) {
    const operation = { query: '账户查询', execution: '执行证据查询', status: '进度查询' }[p.workerOperation];
    const previous = p.sampleAgeSeconds == null ? '还没有收到有效读数' : `保留 ${Math.ceil(p.sampleAgeSeconds)} 秒前的读数`;
    const reason = operation ? `统计进程仍在响应${operation}（${p.operationSeconds} 秒）` : p.delayReason || '未收到新的进度';
    return `${reason}。${previous}，稍后自动重试。`;
  }
  function phaseOf(progress) {
    if (progress.error || progress.threadAlive === false) return 'error';
    if (progress.policy === 'paused') return 'paused';
    if (progress.active === false) return 'idle';
    const behind = progress.totalBytes > (progress.readBytes || 0);
    return progress.phase === 'ready' && behind ? 'reading' : progress.phase;
  }
  function diagnostics(data) {
    const rows = [];
    for (const [key, p] of Object.entries(data.accounts || {})) {
      const phase = phaseOf(p), reading = phase === 'reading';
      const note = p.progressDelayed ? delayNote(p) : p.error || p.indexError || (p.threadAlive === false ? '统计线程已退出' :
        reading && p.lastProgressSeconds >= 30 ? `${Math.floor(p.lastProgressSeconds)} 秒未读取新记录` :
        steps[p.indexStep] || (p.indexMode === 'indexed' ? '已复用索引' : p.phase === 'idle' ? '尚未启动' : '—'));
      const cells = [`账户 · ${data.labels?.[key] || key}`, p.progressDelayed ? '进度更新延迟' : labels[phase] || '等待', p.pid || '—',
        `${bytes(p.readBytes)} / ${bytes(p.totalBytes)}`, bytes(p.backlogBytes),
        reading && p.bytesPerSecond ? `${bytes(p.bytesPerSecond)}/秒` : '—', bytes(p.committedBytes), bytes(p.indexBytes), note];
      rows.push(`<tr>${cells.map(value => `<td>${esc(value)}</td>`).join('')}</tr>`);
    }
    return rows.join('');
  }
  function progressMarkup(progress = {}, label = "历史统计") {
    const phase = phaseOf(progress);
    const delayed = progress.progressDelayed, restoring = phase === 'restoring_index';
    let stage = labels[phase] || "等待统计进程响应";
    if (phase === 'idle' || phase === 'paused') return `<p class="candidate-note">${esc(label)} · ${stage}，仅展示已有结果，请留意统计截止时间。</p>`;
    if (phase === "reading" && progress.indexFormat === "sqlite-v2") {
      stage = progress.indexMode === "indexed" || progress.resumedBytes > 0 ? "从已保存位置继续" : "建立历史索引";
      if (progress.throttled) stage += "（优先保障行情）";
    }
    if (phase === 'ready' && progress.indexMode === 'indexed') stage += ' · 已复用索引';
    if (delayed) stage = '进度更新延迟' + (progress.sampleAgeSeconds == null ? '' : ` · 上次：${stage}`);
    const unknown = restoring || phase === 'waiting' || progress.readBytes == null;
    const percent = unknown || progress.percent == null ? null : Math.max(0, Math.min(100, Number(progress.percent)));
    const parts = [];
    if (progress.totalBytes > 0) parts.push(unknown ? `本机账本 ${bytes(progress.totalBytes)}` : `已读 ${bytes(progress.readBytes)} / ${bytes(progress.totalBytes)}`);
    if (percent != null) parts.push(`${percent.toFixed(1)}%`);
    if (progress.committedBytes > 0 && phase !== 'ready') parts.push(`已保存 ${bytes(progress.committedBytes)}`);
    if (!unknown && progress.events != null) parts.push(`已处理 ${Number(progress.events).toLocaleString("zh-CN")} 条`);
    if (!delayed && progress.bytesPerSecond > 0 && phase === 'reading') parts.push(`${bytes(progress.bytesPerSecond)}/秒`);
    if (progress.elapsedSeconds > 0 && phase !== "ready") parts.push(`已用 ${Math.round(progress.elapsedSeconds)} 秒`);
    if (!delayed && progress.remainingSeconds > 0 && phase === "reading" && progress.elapsedSeconds >= 10 &&
        (progress.readBytes - (progress.resumedBytes || 0)) >= 1024 * 1024) {
      const seconds = progress.remainingSeconds;
      const duration = seconds >= 3600 ? `${Math.floor(seconds / 3600)} 小时 ${Math.floor(seconds % 3600 / 60)} 分钟` :
        seconds >= 60 ? `${Math.ceil(seconds / 60)} 分钟` : `${seconds} 秒`;
      parts.push(`预计剩余约 ${duration}`);
    }
    const notes = [];
    if (delayed) notes.push(delayNote(progress));
    else if (phase === 'error') notes.push(progress.error || (progress.threadAlive === false ? '统计线程已退出' : '统计已暂停'));
    else if (phase !== 'ready') {
      const task = steps[progress.indexStep];
      if (task) notes.push(`${task}${progress.stepTotal ? ` ${progress.stepDone} / ${progress.stepTotal}` : ''} · 本阶段 ${Math.floor(progress.phaseSeconds || 0)} 秒`);
      if (phase === 'reading' && progress.lastProgressSeconds >= 30) notes.push(`已 ${Math.floor(progress.lastProgressSeconds)} 秒没有读到新记录`);
      if (phase === 'waiting' && progress.totalBytes === 0) notes.push('尚无可读取的本机账本记录。');
      else if (restoring) notes.push('先核对上次保存的位置，校验通过后只读取新增记录。');
      else if (phase === 'saving_index') notes.push('当前为部分统计，保存完成后更新详情。');
      else if (!unknown) notes.push('当前为部分统计，历史同步期间仍可查看实时账户。');
    }
    if (progress.indexError) notes.push(progress.indexError);
    const value = restoring && progress.stepTotal ? 100 * progress.stepDone / progress.stepTotal : percent;
    const bar = phase === 'ready' || phase === 'error' || (delayed && value == null) ? '' :
      `<progress max="100" ${value == null ? '' : `value="${value}"`} aria-label="${esc(label)}${restoring ? '校验' : '读取'}进度"></progress>`;
    return `<div class="analysis-progress" role="status" aria-live="polite"><div><strong>${esc(label)} · ${esc(stage)}</strong><span>${esc(parts.join(" · "))}</span></div>${bar}${notes.map(note => `<small>${esc(note)}</small>`).join('')}</div>`;
  }

  const samples = new WeakMap();
  function showAccountProgress(node, status) {
    const target = node.querySelector('[data-analysis-progress]');
    if (!target || !node.isConnected) return;
    const last = samples.get(node);
    if (status?.progressDelayed && status.sampleAgeSeconds == null && last) {
      status = { ...last.status, ...status, phase: last.status.phase, sampleAgeSeconds: (Date.now() - last.time) / 1000 };
    } else if (status && !status.progressDelayed && status.phase !== 'idle') {
      samples.set(node, { status, time: Date.now() });
    }
    if (!status || status.phase === 'idle') return;
    target.innerHTML = progressMarkup(status, '本批次历史同步');
  }
  const api = { readJSON, createReader, progressMarkup, diagnostics, showAccountProgress };
  root.AnalysisUI = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;

  if (typeof document !== "undefined") {
    let busy = false, last;
    const visible = id => document.getElementById(id) && !document.getElementById(id).hidden;
    async function refresh() {
      const details = [...document.querySelectorAll("[data-account-source]")].filter(node => !node.closest("[hidden], details:not([open])"));
      const open = document.getElementById('analysis-diagnostics')?.open;
      if (busy || document.hidden || !(open || visible("panel-quality") || details.length)) return;
      busy = true;
      try {
        last = await readJSON("/api/analysis-status", { timeoutMs: 4000 });
        if (open) {
          const rt = last.runtime || {};
          document.getElementById('analysis-runtime').textContent = `主循环延迟 ${rt.eventLoopLagMs ?? '—'} ms · 心跳距今 ${rt.heartbeatAgeSeconds ?? '—'} 秒 · ${rt.stale ? '主循环响应延迟' : '刷新于 ' + new Date().toLocaleTimeString('zh-CN')}`;
          document.getElementById('analysis-workers').innerHTML = diagnostics(last);
        }
        root.dispatchEvent(new CustomEvent("analysis-progress", { detail: last }));
        for (const node of details) {
          const status = last.accounts?.[node.dataset.accountSource];
          showAccountProgress(node, status);
          if (status && node.isConnected) root.PaperUI?.accountProgress(node, status);
        }
        const quality = document.getElementById("quality-progress");
        if (quality && visible("panel-quality")) quality.innerHTML = progressMarkup(last.quality, "异常证据");
      } catch (_) {
        if (open) document.getElementById('analysis-runtime').textContent = '诊断暂时不可用，保留上次结果，稍后自动重试。';
        for (const node of details) showAccountProgress(node, { progressDelayed: true, delayReason: '进度请求未返回' });
      }
      finally { busy = false; }
    }
    root.addEventListener("monitor-tab-change", refresh);
    document.addEventListener("toggle", refresh, true);
    root.setInterval(refresh, 1500);
  }
})(typeof window !== "undefined" ? window : globalThis);
