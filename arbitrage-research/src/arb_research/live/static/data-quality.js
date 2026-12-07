"use strict";

/* Evidence is read separately from financial ledgers; no result is repriced here. */
((root) => {
  const UI = root.PaperUI || (typeof require === "function" ? require("./paper-ui.js") : {});
  const { esc, num, stamp } = UI;
  const statusLabels = {
    clean: "未见已记录异常", observed_anomaly: "发现异常证据", undetermined: "无法判定",
    partial: "证据不完整", unavailable: "尚无证据", disabled: "未启用", ready: "已就绪", waiting: "等待证据", observed_only: "仅运行时观察", invalid: "输入校验未通过",
    open: "尚未观测恢复", recovered: "已观测恢复", interrupted: "连接中断，恢复未知",
    starting: "提交校对中", running: "正在校对", queued: "等待校对", cancelling: "正在停止校对", cancelled: "已停止，校对未完成", completed: "校对完成", failed: "校对失败", idle: "尚未启动校对",
  };
  const labels = {
    rejectedUpdates: "拒绝旧更新", incidentCount: "异常片段", openIncidents: "未恢复片段",
    maxRollbackMs: "最大来源时间回退", maxObservedSpanMs: "最长已观测跨度",
    queueDropped: "证据队列丢弃", writeErrors: "证据写入失败",
    rawRows: "扫描原始帧", outOfOrderUpdates: "观测乱序更新", executionUndetermined: "执行影响无法判定",
    observedOutOfOrderUpdates: "观测乱序更新", affectedDecisions: "时间窗交叠记录",
    inputFiles: "扫描文件数", strategies: "策略 / 账户数", durationSeconds: "扫描耗时（秒）",
    verificationValid: "输入校验有效", frozenPrefixesUnchanged: "输入前缀保持一致", overallConclusion: "结论",
  };
  const ms = (value) => value == null || !Number.isFinite(Number(value)) ? "—" : `${num(value, 3)} ms`;
  const label = (value) => statusLabels[value] || String(value || "无法判定");
  const badge = (value) => `<span class="quality-badge" data-quality-status="${esc(value || "undetermined")}">${esc(label(value))}</span>`;
  const flagLabels = { book_timestamp_missing: "盘口时间戳缺失", book_stale_or_future: "盘口过期或来源时间超前", scheduler_late: "模拟调度迟到", rejected_book_update_during_order: "订单时段出现旧盘口拒绝", open_book_incident: "仍有未观测恢复的盘口异常", clock_not_synced: "时钟尚未校准", simulation_no_fill: "模拟未成交", source_timestamp_missing: "来源时间戳缺失", source_age_exceeded: "来源盘口超过时效", source_clock_ahead: "来源时间超前", receive_age_exceeded: "本地盘口超过时效", log_evidence_incomplete: "异常证据记录不完整", depth_evidence_truncated: "保存的深度证据已截断" };
  const alertLabels = { QUALITY_LOG_GAP: "异常日志存在缺口", BOOK_TIMESTAMP_MISSING: "盘口缺少来源时间", BOOK_SOURCE_DELAYED: "来源盘口超过时效", BOOK_CLOCK_OFFSET: "来源时间超前" };
  const kindLabels = { rejected_update_episode: "旧更新拒绝片段", hypothetical_book_divergence: "假设旧盘口分歧" };
  const table = (headers, rows, empty) => `<div class="table-scroll" tabindex="0"><table class="candidate-table quality-table"><thead><tr>${headers.map((v) => `<th>${v}</th>`).join("")}</tr></thead><tbody>${rows.join("") || `<tr><td colspan="${headers.length}">${esc(empty)}</td></tr>`}</tbody></table></div>`;
  function groupAlerts(alerts = []) {
    const groups = new Map();
    for (const alert of alerts) {
      const key = JSON.stringify([alert.eventType || "unknown", alert.marketId || ""]);
      if (!groups.has(key)) groups.set(key, { key, eventType: alert.eventType, marketId: alert.marketId, records: [], tokens: new Map() });
      const group = groups.get(key), token = String(alert.tokenId || alert.token || "未记录Token");
      group.records.push(alert);
      if (!group.tokens.has(token)) group.tokens.set(token, { token, side: alert.outcome || alert.side || "", count: 0 });
      group.tokens.get(token).count += 1;
    }
    return [...groups.values()];
  }
  function alertsMarkup(alerts = []) {
    if (!alerts.length) return "";
    return `<section data-quality-alerts class="quality-alert-groups"><h3>行情与日志提示 · ${num(alerts.length, 0)}条原始记录</h3><p class="candidate-note">同一类型、同一市场合并展示；UP / DOWN两个Token和多次提示都计入原始条数，证据未删除。来源与接收时间差含时钟偏差，不能视为纯网络延迟，也不等于订单成交错误。</p>${groupAlerts(alerts).map((group) => {
      const error = /LOG_GAP|WRITE|ERROR|DROPPED/.test(group.eventType || ""), records = group.records;
      const times = records.map((a) => Number(a.receivedTimeUs)).filter(Number.isFinite);
      const offsets = records.map((a) => a.sourceReceiveOffsetUs).filter((v) => v != null && Number.isFinite(Number(v))).map(Number);
      const sideName = (side) => ({ UP: "上涨（UP）", DOWN: "下跌（DOWN）" })[String(side).toUpperCase()] || (side ? String(side) : "方向未标注");
      const tokens = [...group.tokens.values()].map((token) => `<li>${esc(sideName(token.side))} · Token ${esc(token.token)} · ${num(token.count, 0)}条</li>`).join("");
      const message = records.find((a) => a.message || a.reason);
      return `<details class="quality-alert-group ${error ? "quality-alert" : "quality-warning"}" data-fold="quality-alert:${esc(group.key)}"><summary>${error ? "证据异常" : "时效提示"}：${esc(alertLabels[group.eventType] || group.eventType || "日志提示")} · ${num(records.length, 0)}条 · ${num(group.tokens.size, 0)}个Token</summary><p>${esc(group.marketId || "未记录市场")}</p><p class="candidate-note">记录时间：${times.length ? `${stamp(Math.min(...times))} 至 ${stamp(Math.max(...times))}` : "未记录"}${offsets.length ? ` · 来源接收差范围 ${ms(Math.min(...offsets) / 1000)} 至 ${ms(Math.max(...offsets) / 1000)}（含时钟偏差）` : ""}</p>${message ? `<p>${esc(message.message || message.reason)}</p>` : ""}<ul class="quality-token-list">${tokens}</ul><details><summary>查看原始提示证据</summary><pre class="quality-json">${esc(JSON.stringify(records, null, 2).slice(0, 12000))}</pre><p class="candidate-note">页面最多显示12000字符；原始日志单独保留。</p></details></details>`;
    }).join("")}</section>`;
  }
  function clockOffset(value) {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    const direction = Number(value) > 0 ? "本机快" : Number(value) < 0 ? "本机慢" : "估计持平";
    return `${ms(value)}（${direction}）`;
  }
  function clockSyncMarkup(data = {}) {
    const summary = data.summary || {}, samples = Array.isArray(data.samples) ? data.samples.slice(0, 50) : [];
    const counts = `成功 ${num(summary.successes, 0)} · 失败 ${num(summary.failures, 0)} · 偏差变化 ${num(summary.offsetJumps, 0)} · 系统时间跨度异常 ${num(summary.wallClockJumps, 0)}`;
    const rows = samples.map((sample) => {
      const success = sample.outcome === "success", failure = sample.outcome === "failure";
      const state = success ? "校时成功" : failure ? "本轮校时失败" : "校时结果未知";
      const flags = [sample.offsetJump === true ? "校时偏差变化较大" : "", sample.wallClockJump === true ? "系统时间跨度异常" : ""].filter(Boolean);
      const error = sample.error || sample.timeSync?.error;
      const attempts = (Array.isArray(sample.attempts) ? sample.attempts : []).slice(0, 6);
      const facts = [
        ["会话 / 校时轮次", `${sample.sessionId || "—"} / ${sample.attemptSequence == null ? "—" : num(sample.attemptSequence, 0)}`],
        ["记录的单调时钟（纳秒，非北京时间）", sample.monotonicNs || "—"],
        ["使用端点 / 本轮耗时", `${sample.endpoint || "—"} / ${ms(sample.roundDurationMs)}`],
        ["估计不确定度（非精确保证）", success ? ms(sample.uncertaintyMs) : "—（本轮未取得有效样本）"],
        ["前次估计 / 本次变化", `${clockOffset(sample.previousLocalAheadMs)} / ${ms(sample.offsetChangeMs)}`],
        ["系统时间跨度差 / 参考时钟修正", `${ms(sample.wallClockStepMs)} / ${ms(sample.clockAdjustmentMs)}`],
        ["当前校时状态 / 样本年龄", `${({ synced: "已校准", pending: "等待首次校时", stale: "校时已过期" })[sample.timeSync?.status] || "—"} / ${sample.timeSync?.sampleAgeSeconds == null ? "—" : `${num(sample.timeSync.sampleAgeSeconds, 3)}秒`}`],
        ["偏差变化提示阈值 / 系统跨度提示阈值", `${ms(sample.jumpThresholdMs)} / ${ms(sample.wallClockJumpThresholdMs)}`],
      ];
      const attemptRows = attempts.map((attempt) => `<tr><td>${esc(attempt.endpoint || "—")}</td><td>${esc(({ valid: "有效", failed: "失败" })[attempt.status] || attempt.status || "—")}${attempt.selected === true ? "（本轮选中）" : ""}</td><td>${ms(attempt.roundTripMs)}</td><td>${esc(attempt.error || "—")}</td></tr>`);
      const detail = `<details class="quality-inline" data-fold="quality-clock:${esc(`${sample.sessionId || ""}:${sample.attemptSequence ?? ""}:${sample.monotonicNs || sample.receivedTimeUs || ""}`)}"><summary>查看校时样本</summary><dl class="quality-facts">${facts.map(([key, value]) => `<div><dt>${esc(key)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>${error ? `<p class="quality-alert">${esc(error)}</p>` : ""}${attemptRows.length ? table(["尝试端点", "结果", "往返耗时", "原因"], attemptRows, "") : ""}<p class="candidate-note">系统时间跨度差是系统时间与单调时钟的变化差；睡眠、唤醒等也可能影响它。参考时钟修正不会修改电脑系统时间。</p></details>`;
      const failedReference = sample.localAheadMs == null ? "尚无可用参考估计，未取得新样本。" : "沿用已有参考估计，未取得新样本。";
      return `<tr><td>${stamp(sample.receivedTimeUs)}</td><td><span class="quality-badge" data-quality-status="${failure || flags.length ? "observed_anomaly" : success ? "clean" : "undetermined"}">${esc(state)}</span>${flags.length ? `<p class="quality-alert">${flags.map(esc).join("；")}</p>` : ""}</td><td>${clockOffset(sample.localAheadMs)}${failure ? `<p class="candidate-note">${failedReference}</p>` : ""}</td><td>${success ? ms(sample.roundTripMs) : "—"}</td><td>${ms(sample.offsetChangeMs)}</td><td>${detail}</td></tr>`;
    });
    return `<details class="quality-clock-history" data-fold="quality-clock-history"><summary>校时历史 · ${esc(counts)}</summary><p class="candidate-note">估计偏差正数表示本机快，负数表示本机慢，参考为币安校时。往返耗时与估计不确定度属于本轮选中样本；失败时不沿用旧值充当新结果。来源与接收时间差仍含时钟偏差，不能作为纯网络延迟。</p>${table(["记录时间（北京时间）", "结果 / 提示", "本机相对参考估计", "本轮选中样本往返", "估计偏差变化", "详情"], rows, "升级后运行自动积累，旧数据无法补录。")}${samples.length ? `<p class="candidate-note">最近读取${num(samples.length, 0)}条（最多50条），内存最多保留${num(data.retainedLimit, 0)}条；档案读取顺序不保证事件实际发生顺序，同会话可按轮次核对。计数仅涵盖已读取日志，完整分段日志仍独立保留，日志缺口会另行提示。</p>` : ""}</details>`;
  }
  function summaryMarkup(data) {
    const s = data.summary || {};
    const metrics = [
      ["拒绝旧更新 / 异常片段", `${num(s.rejectedUpdates, 0)} / ${num(s.incidentCount, 0)}`],
      ["最大来源时间回退", ms(s.maxRollbackMs)],
      ["最长已观测跨度", ms(s.maxObservedSpanMs)],
      ["未观测恢复片段", num(s.openIncidents, 0)],
      ["证据队列丢弃 / 写入失败", `${num(s.queueDropped, 0)} / ${num(s.writeErrors, 0)}`],
      ["证据状态", label(data.meta?.status)],
    ];
    return `<dl class="paper-summary quality-summary">${metrics.map(([title, value]) => `<div><dt>${esc(title)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl><p class="candidate-note">${esc(data.meta?.message || "统计仅覆盖已保存证据；没有异常记录不代表完整行情已被证明。")}</p>${clockSyncMarkup(data.clockSync)}`;
  }
  function incidentDetails(incident) {
    const before = incident.beforeSourceReceiveDeltaMs, after = incident.recoverySourceReceiveDeltaMs;
    const raw = incident.evidence ? `<details><summary>查看有界原始证据</summary><pre class="quality-json">${esc(JSON.stringify(incident.evidence, null, 2).slice(0, 12000))}</pre><p class="candidate-note">页面最多展示12000字符；记录自身的截断标记仍然保留。</p></details>` : "";
    return `<p class="candidate-note">${esc(incident.message || "异常证据与执行影响需分别判断。")}</p><dl class="quality-facts"><div><dt>市场 / Token</dt><dd>${esc(incident.marketId || "—")} / ${esc(incident.token || "—")}</dd></div><div><dt>最后拒绝 / 恢复</dt><dd>${stamp(incident.lastRejectedUs)} / ${stamp(incident.recoveredUs)}</dd></div><div><dt>来源与接收时间差</dt><dd>${ms(incident.sourceReceiveDeltaMs)}（含时钟偏差）</dd></div>${before != null || after != null ? `<div><dt>异常前 / 恢复后的来源接收差</dt><dd>${ms(before)} / ${ms(after)}（含时钟偏差）</dd></div>` : ""}</dl>${raw}`;
  }
  function incidentsMarkup(incidents = []) {
    return table(["首次发现（北京时间）", "类型 / 市场", "拒绝次数", "最大回退", "观测跨度", "状态 / 证据"], incidents.map((i) => `<tr><td>${stamp(i.startedUs)}</td><td>${esc(kindLabels[i.kind] || i.kind || "旧更新拒绝片段")}<br>${esc(i.marketId || "—")}</td><td>${num(i.rejectedUpdates, 0)}</td><td>${ms(i.maxRollbackMs)}</td><td>${ms(i.observedSpanMs)}${i.recoveredUs ? "" : "（未确认恢复）"}</td><td>${badge(i.status)}<details class="quality-inline" data-fold="quality-incident:${esc(i.id || `${i.marketId}:${i.startedUs}:${i.token}:${i.kind}`)}"><summary>查看证据</summary>${incidentDetails(i)}</details></td></tr>`), "尚无已保存异常；旧采样数据的覆盖情况请通过历史校对查看。");
  }
  function reportIncidentsMarkup(incidents = []) {
    const values = incidents.map((i) => ({ ...i, kind: i.incidentType, startedUs: i.startUs, lastRejectedUs: i.lastRejectUs,
      token: i.tokenId, recoveredUs: i.recoveryObserved ? i.endUs : null,
      status: i.recoveryObserved ? "recovered" : "interrupted", rejectedUpdates: i.count,
      observedSpanMs: i.observedDurationUs == null ? null : i.observedDurationUs / 1000,
      maxRollbackMs: i.maxRegressionUs == null ? null : i.maxRegressionUs / 1000,
      sourceReceiveDeltaMs: i.firstSourceToReceiveUs == null ? null : i.firstSourceToReceiveUs / 1000,
      beforeSourceReceiveDeltaMs: i.beforeAcceptedSourceToReceiveUs == null ? null : i.beforeAcceptedSourceToReceiveUs / 1000,
      recoverySourceReceiveDeltaMs: i.recoverySourceToReceiveUs == null ? null : i.recoverySourceToReceiveUs / 1000,
      message: "这是已保存日志内的观测窗口；采样可能遗漏真实起止，不能当作完整实际持续时间。" }));
    return `<p class="candidate-note">拒绝片段与假设旧盘口分歧是同一异常的不同视角，条数不可相加成异常次数。</p>${incidentsMarkup(values)}`;
  }
  function reportsMarkup(reports = []) {
    if (!reports.length) return '<p class="candidate-note">尚无可展示的历史校对报告。</p>';
    return reports.map((r) => {
      const entries = Object.entries(r.summary || {}).filter(([key, value]) => labels[key] && value != null && typeof value !== "object").slice(0, 20);
      const facts = entries.map(([key, value]) => `<div><dt>${esc(labels[key] || key)}</dt><dd>${esc(typeof value === "number" ? num(value, 3) : typeof value === "boolean" ? value ? "是" : "否" : value)}</dd></div>`).join("");
      const limitations = Array.isArray(r.limitations) ? r.limitations : r.limitations ? [r.limitations] : [];
      const timingNames = { sourceRegressionUs: "旧更新来源时间回退", sourceToReceiveUs: "来源至接收时间差（含时钟偏差）", sincePreviousAcceptedReceiveUs: "距前次已接受消息", observedRejectRecoveryUs: "拒绝至恢复的观测间隔", observedBookDivergenceUs: "假设旧盘口分歧观测间隔" };
      const timing = Object.entries(r.summary?.timingStatistics || {}).map(([name, value]) => `<tr><td>${esc(timingNames[name] || name)}</td><td>${num(value.count, 0)}</td><td>${ms(value.p50Us == null ? null : value.p50Us / 1000)}</td><td>${ms(value.p95Us == null ? null : value.p95Us / 1000)}</td><td>${ms(value.maxUs == null ? null : value.maxUs / 1000)}</td></tr>`);
      const readErrors = r.summary?.inputReadProblems || r.summary?.readErrors || r.summary?.inputReadErrors || [];
      const incomplete = r.status === "cancelled" || r.partialReport === true || r.summary?.partialReport === true || r.reportUsable === false;
      const invalid = incomplete ? '<p class="quality-alert" role="alert">本次校对未完成，保留的部分证据不能作为校对通过或数据准确的依据。可重新选择日期开始完整校对。</p>' : r.summary?.verificationValid === false || r.verificationValid === false ? '<p class="quality-alert" role="alert">输入前缀校验未通过：本报告不能作为已验证执行影响的依据。</p>' : "";
      const start = r.start || (r.summary?.selectedStartUs ? stamp(r.summary.selectedStartUs) : "历史校对");
      const end = r.end || (r.summary?.selectedEndExclusiveUs ? stamp(Number(r.summary.selectedEndExclusiveUs) - 1) : "");
      const truncated = r.detailScanComplete === false ? `<p class="quality-alert" role="alert">报告明细达到读取上限（每份明细最多${num(r.detailLimitPerArtifact, 0)}条）；页面关联证据不完整，完整报告仍独立保留。</p>` : "";
      const incidentDetails = r.incidents?.length ? `<details data-fold="quality-report-incidents:${esc(r.id)}"><summary>历史异常的两个观测视角</summary>${reportIncidentsMarkup(r.incidents)}</details>` : "";
      return `<details class="quality-report" data-fold="quality-report:${esc(r.id)}"><summary>${stamp(r.generatedAtUs)} · ${esc(start)} ${end ? `至 ${esc(end)}` : ""} · ${esc(label(r.status))}</summary><p class="candidate-note">报告 ${esc(r.id || "—")} · ${esc(r.message || "结果独立保存，原交易、胜负与收益不变。")}</p>${invalid}${truncated}${facts ? `<dl class="quality-facts">${facts}</dl>` : ""}${timing.length ? table(["时差 / 间隔", "样本数", "中位数", "P95", "最大值"], timing, "尚无时差样本") : ""}${incidentDetails}${Array.isArray(readErrors) && readErrors.length ? `<p class="quality-alert" role="alert">读取异常：${esc(readErrors.map((v) => typeof v === "string" ? v : v.error || v.message || JSON.stringify(v)).join("；"))}</p>` : ""}${limitations.map((v) => `<p class="candidate-note">${esc(v)}</p>`).join("")}</details>`;
    }).join("");
  }
  function accountMount(source, accountId) {
    const key = `quality-account:${source}:${accountId}`;
    return `<details class="quality-account" data-fold="${esc(key)}" data-persist-key="${esc(key)}" data-quality-source="${esc(source)}" data-quality-account-id="${esc(accountId)}"><summary>数据与模拟成交校验</summary><div data-quality-content><p role="status">展开后读取本策略的证据；不改变交易胜负与收益。</p></div></details>`;
  }
  function accountMarkup(data) {
    const coverage = data.coverage || {}, counts = data.counts || {};
    const rows = (data.orders || []).map((order) => {
      const incidents = order.incidents || [];
      const evidence = order.executionEvidence || order.evidence || {};
      const audit = `<p class="candidate-note">历史校对：${esc(order.auditStatus || "未校对 / 无法判定")}${order.auditCompared && !order.auditVerificationValid ? " · 输入校验未通过" : ""}</p>${(order.auditReasons || []).map((r) => `<p class="candidate-note">${esc(typeof r === "string" ? r : r.explanation || r.message || r.description || r.code || JSON.stringify(r))}</p>`).join("")}`;
      const detail = `<details class="quality-inline" data-fold="quality-order:${esc(order.orderId || `${order.marketId}:${order.entryUs}`)}"><summary>查看关联证据与历史校对</summary>${executionMarkup(evidence)}${audit}${incidents.map((i) => `<p>${esc(kindLabels[i.kind] || "异常证据")} · ${badge(i.status)} · 回退 ${ms(i.maxRollbackMs)} · 跨度 ${ms(i.observedSpanMs)}</p>${incidentDetails(i)}`).join("")}</details>`;
      return `<tr><td>${stamp(order.entryUs)}</td><td>${esc(order.marketId || "—")}<small class="quality-order-id">${esc(order.orderId || "")}</small></td><td>${badge(order.status)}</td><td>${esc(order.message || "暂无完整执行证据，无法判定影响。")}${order.historicalLoggingGap ? `<p class="quality-alert">该单所属历史会话日志存在缺口：${esc(loggingGapText(order.historicalLoggingGap))}</p>` : ""}${detail}</td></tr>`;
    });
    const parts = [counts.observed_anomaly != null ? `发现异常 ${num(counts.observed_anomaly, 0)} 笔` : "", counts.undetermined != null ? `无法判定 ${num(counts.undetermined, 0)} 笔` : "", counts.clean != null ? `未见已记录异常 ${num(counts.clean, 0)} 笔` : ""].filter(Boolean).join(" · ");
    const page = data.ordersPage, pagination = page ? `<div class="paper-detail-pages"><span>订单校验第${num(page.page, 0)} / ${num(Math.max(1, page.totalPages || 1), 0)}页 · 共${num(page.total, 0)}笔</span><button type="button" data-quality-page="${Number(page.page) - 1}" ${page.page <= 1 ? "disabled" : ""}>上一页</button><button type="button" data-quality-page="${Number(page.page) + 1}" ${page.page >= page.totalPages ? "disabled" : ""}>下一页</button></div>` : "";
    const diagnostics = (data.diagnostics || []).filter((d) => d.kind !== "FILLED");
    const names = { NO_FILL: "模拟未成交", DATA_GAP: "数据缺口", FAILURE_STOP: "11档失败停止" };
    const diagnosticTable = table(["时间（北京时间）", "事件", "市场", "原因 / 条件"], diagnostics.map((d) => `<tr><td>${stamp(d.atUs)}</td><td>${esc(names[d.kind] || d.kind)}</td><td>${esc(d.marketId || "—")}</td><td>${esc(d.reason || "原记录未提供原因")}${d.executionEvidence ? executionMarkup(d.executionEvidence, true) : ""}</td></tr>`), "近期没有已保存的未成交、缺口或失败停止记录。");
    const h = data.historicalAudit;
    const historical = h ? `<p class="candidate-note">历史校对 ${esc(h.reportId)}：已记录成交 ${num(h.recordedFills, 0)} · 条件性执行变化 ${num(h.verifiedExecutionChanged, 0)} · 条件性执行一致 ${num(h.verifiedExecutionEqual, 0)} · 无法判定 ${num(h.executionUndetermined, 0)}。${h.verificationValid ? "仅验证有完整证据的实际成交单。" : "输入校验未通过，不能作为已验证影响的依据。"}</p>` : "";
    return `<p>${badge(coverage.status)} ${esc(coverage.message || "未检出的异常不代表实盘一定成交；执行质量与交易胜负分开统计。")}</p>${parts ? `<p class="candidate-note">全账本成交证据统计（成交当时分类）：${esc(parts)}。下表按页展示，未与胜负混算；后续历史校对或会话缺口可独立改变订单当前标记。</p>` : ""}${historical}${table(["入场（北京时间）", "市场 / 订单", "执行证据", "说明"], rows, "暂无订单校验记录。")}${pagination}<details data-fold="quality-diagnostics:${esc(data.accountId || "account")}"><summary>近期未成交与运行异常 · ${num(diagnostics.length, 0)}条</summary>${diagnosticTable}<p class="candidate-note">这里展示有限条近期记录；全账本计数：未成交 ${num(counts.NO_FILL, 0)} · 数据缺口 ${num(counts.DATA_GAP, 0)} · 失败停止 ${num(counts.FAILURE_STOP, 0)}。</p></details><p class="candidate-note">${esc(data.executionModel?.message || "纸上成交按既有盘口模型模拟；无法复现交易所排队、真实撮合和网络往返。独立策略没有联合扣减同一份深度。")}</p>${(data.executionModel?.limitations || []).map((v) => `<p class="candidate-note">${esc(v)}</p>`).join("")}`;
  }

  function loggingGapText(gap) {
    return `会话 ${gap.sessionId || "未知"} · 丢弃 ${num(gap.dropped, 0)} · 写入失败 ${num(gap.writeErrors, 0)}${gap.recordingErrors ? ` · 记录错误 ${num(gap.recordingErrors, 0)}` : ""}${gap.drainIncomplete ? " · 队列未完全排空" : ""}${gap.lastError ? ` · ${gap.lastError}` : ""}`;
  }

  function executionMarkup(evidence = {}, folded = false) {
    if (!Object.keys(evidence).length) return '<p class="candidate-note">旧单缺少模拟执行证据，无法判定成交影响。</p>';
    const q = evidence.bookQuality || evidence.quality || {}, fill = evidence.fill || {};
    const sourceAge = evidence.sourceAgeMs ?? (evidence.bookSourceAgeUs == null ? null : evidence.bookSourceAgeUs / 1000);
    const receiveAge = evidence.receivedAgeMs ?? (evidence.bookReceiveAgeUs == null ? null : evidence.bookReceiveAgeUs / 1000);
    const flags = evidence.flags || [];
    const facts = [
      ["决策 / 模拟执行时间", `${stamp(evidence.decisionUs || evidence.decisionTimeUs)} / ${stamp(evidence.executionUs || evidence.executionTimeUs)}`],
      ["来源 / 本地盘口年龄", `${ms(sourceAge)} / ${ms(receiveAge)}`],
      ["本地决策至执行 / 调度迟到", `${ms(evidence.actualDelayMs)} / ${ms(evidence.schedulerLatenessMs)}`],
      ["限价 / 限价内深度", `${num(evidence.priceCap, 4)} / ${num(evidence.depthAtCapShares, 4)}份`],
      ["含费预算 / 请求份额", `${num(evidence.budget, 3)}U / ${num(evidence.requestedQuantity, 4)}份`],
      ["VWAP / 含费单价 / 最坏价", `${num(fill.vwap, 4)} / ${num(fill.effectivePrice, 4)} / ${num(fill.worstPrice, 4)}`],
      ["成交份额 / 成本 / 手续费", `${num(fill.quantity, 4)}份 / ${num(fill.cost, 3)}U / ${num(fill.fee, 4)}U`],
      ["异常日志丢弃 / 写入失败", `${num(q.loggingDropped, 0)} / ${num(q.loggingWriteErrors, 0)}`],
    ];
    const status = evidence.status || (flags.length ? "observed_anomaly" : "undetermined");
    const content = `<p class="candidate-note">当时模拟执行记录；后续历史校对和日志缺口另外标记。</p>${badge(status)}${flags.length ? `<p class="quality-alert">${flags.map((f) => esc(flagLabels[f] || f)).join("；")}</p>` : ""}<dl class="quality-facts">${facts.map(([key, value]) => `<div><dt>${esc(key)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl><p class="candidate-note">这是本地模拟执行观察，无法证明交易所真实成交；来源与接收时间差含时钟偏差。</p>`;
    return folded ? `<details class="quality-inline"><summary>盘口与执行证据 · ${esc(label(status))}</summary>${content}</details>` : content;
  }

  async function loadAccount(node, force = false) {
    if (!node?.isConnected || !node.open || node.closest("[hidden], details:not([open])") || node.dataset.qualityBusy === "true") return;
    if (!force && Date.now() - Number(node.dataset.qualityFetchedAt || 0) < 10000) return;
    node.dataset.qualityBusy = "true";
    const target = node.querySelector("[data-quality-content]");
    try {
      const params = new URLSearchParams({ source: node.dataset.qualitySource, accountId: node.dataset.qualityAccountId, tradePage: node.dataset.qualityTradePage || "1", tradePageSize: "30" });
      const response = await fetch(`/api/paper-quality?${params}`, { cache: "no-store" });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      if (node.isConnected) { target.querySelectorAll("[data-quality-load-error]").forEach((error) => error.remove()); UI.patch(target, accountMarkup(data)); node.dataset.qualityFetchedAt = Date.now(); }
    } catch (error) {
      if (node.isConnected) {
        const previous = target.querySelector("[data-quality-load-error]");
        const markup = `<p data-quality-load-error class="paper-detail-error" role="alert">校验证据暂不可用：${esc(error.message)}。旧结果未被覆盖；关闭后重新展开可重试。</p>`;
        if (previous) previous.outerHTML = markup; else target.insertAdjacentHTML("afterbegin", markup);
      }
    } finally { node.dataset.qualityBusy = "false"; }
  }
  function refreshAccounts(container = typeof document !== "undefined" ? document : null) {
    container?.querySelectorAll("[data-quality-account-id]").forEach((node) => loadAccount(node));
    if (container?.matches?.("[data-quality-account-id]")) loadAccount(container);
  }

  const activeAudit = (audit) => ["queued", "running", "starting", "cancelling"].includes(audit.status);
  function auditControlState(audit = {}, local = {}) {
    const active = activeAudit(audit) || local.startPending || local.requestUnconfirmed;
    const stopping = audit.status === "cancelling" || local.cancelPending || local.cancelAfterStart;
    const message = local.cancelAfterStart && local.startPending ? "正在等待启动请求返回，随后停止本次校对。" : audit.message || "";
    return { active, startDisabled: Boolean(active), cancelDisabled: !active || Boolean(stopping),
      startText: local.startPending ? "正在提交…" : active ? "校对进行中…" : "开始校对",
      cancelText: stopping ? "正在停止…" : "停止校对",
      statusText: `${label(audit.status || "idle")}${message ? `：${message}` : ""}${active ? "。停止仅影响历史校对，实时监控和采集继续运行。" : audit.status === "cancelled" ? "。部分结果不可作为校对通过的依据，可重新开始。" : ""}` };
  }
  function createAuditController(dependencies = {}) {
    const request = dependencies.fetch || ((...args) => root.fetch(...args));
    const changed = dependencies.onChange || (() => {}), problem = dependencies.onError || (() => {});
    let audit = { status: "idle" }, startPending = false, cancelPending = false, cancelAfterStart = false, requestUnconfirmed = false;
    const snapshot = () => ({ audit, startPending, cancelPending, cancelAfterStart, requestUnconfirmed });
    const emit = () => changed(snapshot());
    const reconcile = () => dependencies.refresh?.();
    function receive(next = {}) {
      if (startPending && !activeAudit(next)) return;
      if (audit.status === "cancelling" && next.status === "running" && audit.jobId === next.jobId) return;
      if (["cancelled", "completed", "failed"].includes(audit.status) && audit.jobId && audit.jobId === next.jobId && activeAudit(next)) return;
      audit = next; requestUnconfirmed = false;
      if (!activeAudit(audit) && !startPending) cancelAfterStart = false;
      emit();
      if (cancelAfterStart && !startPending && !cancelPending && activeAudit(audit)) return cancel();
    }
    async function start(dates) {
      if (activeAudit(audit) || startPending || requestUnconfirmed) return;
      startPending = true; cancelAfterStart = false; audit = { status: "starting", message: "正在提交只读校对任务" }; emit();
      try {
        const response = await request("/api/book-audit", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(dates) });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
        startPending = false; await receive(data.audit || data);
      } catch (error) {
        startPending = false; requestUnconfirmed = true;
        audit = { ...audit, message: "提交结果尚未确认，正在向后台查询" }; emit();
        problem(`校对提交结果尚未确认：${error.message}。页面会查询后台状态，请勿重复提交。`);
      } finally { await reconcile(); }
    }
    async function cancel() {
      if (cancelPending || audit.status === "cancelling" || (!activeAudit(audit) && !startPending && !requestUnconfirmed)) return;
      if (startPending || (!audit.jobId && requestUnconfirmed)) { cancelAfterStart = true; emit(); await reconcile(); return; }
      cancelPending = true; cancelAfterStart = false; emit();
      try {
        const response = await request("/api/book-audit/cancel", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(audit.jobId ? { jobId: audit.jobId } : {}) });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
        receive(data.audit || data);
      } catch (error) { problem(`停止请求结果尚未确认：${error.message}。尚不能视为已停止，页面会继续查询；可在恢复连接后重试。`); }
      finally { cancelPending = false; emit(); await reconcile(); }
    }
    return { start, cancel, receive, snapshot };
  }

  let busy = false, auditRunning = false;
  const get = (id) => document.getElementById(id);
  function setAudit({ audit, ...local }) {
    const controls = auditControlState(audit, local); auditRunning = controls.active;
    get("quality-audit-submit").disabled = controls.startDisabled;
    get("quality-audit-submit").textContent = controls.startText;
    get("quality-audit-cancel").disabled = controls.cancelDisabled;
    get("quality-audit-cancel").textContent = controls.cancelText;
    get("quality-audit-start").disabled = controls.active;
    get("quality-audit-end").disabled = controls.active;
    get("quality-audit-form").setAttribute("aria-busy", String(controls.active));
    get("quality-audit-status").textContent = controls.statusText;
  }
  const auditController = createAuditController({ onChange: setAudit, onError: (message) => { const error = get("quality-audit-error"); error.hidden = false; error.textContent = message; }, refresh: () => refresh(true) });
  async function refresh(force = false) {
    if (busy || (!force && get("panel-quality").hidden && !auditRunning)) return;
    busy = true;
    get("quality-refresh").disabled = true;
    try {
      const response = await fetch("/api/paper-quality", { cache: "no-store" });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      const errors = [...(data.meta?.errors || [])];
      const journal = data.runtime?.journal || {};
      if (journal.lastError) errors.push(`异常日志写入：${journal.lastError}`);
      if (journal.evidenceComplete === false) errors.push("本次异常日志证据不完整，请检查丢弃、写入失败或未排空计数。");
      if (journal.drainIncomplete) errors.push("上次日志队列未完全排空，覆盖存在缺口。");
      for (const gap of data.historicalLoggingGaps || []) errors.push(`历史异常日志缺口：${loggingGapText(gap)}`);
      get("quality-error").hidden = errors.length === 0;
      get("quality-error").textContent = errors.map((v) => typeof v === "string" ? v : v.message || v.error || JSON.stringify(v)).join("；");
      get("quality-status").textContent = data.meta?.message || `${label(data.meta?.status)} · 仅反映当前已保存证据`;
      UI.patch(get("quality-summary"), summaryMarkup(data));
      UI.patch(get("quality-incidents"), incidentsMarkup(data.incidents) + alertsMarkup(data.alerts));
      UI.patch(get("quality-reports"), reportsMarkup(data.reports));
      auditController.receive(data.audit);
    } catch (error) {
      const node = get("quality-error"); node.hidden = false;
      node.textContent = `校验数据读取失败：${error.message}。保留上次显示，点击“刷新校验”重试。`;
    } finally { busy = false; get("quality-refresh").disabled = false; }
  }
  async function startAudit(event) {
    event.preventDefault();
    const error = get("quality-audit-error"), start = get("quality-audit-start").value, end = get("quality-audit-end").value;
    error.hidden = true;
    if (!start || !end || start > end) { error.textContent = "请填写日期，且开始日期不能晚于结束日期。"; error.hidden = false; return; }
    await auditController.start({ start, end });
  }
  if (typeof document !== "undefined" && get("panel-quality")) {
    const today = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
    get("quality-audit-start").value = today; get("quality-audit-end").value = today;
    get("quality-refresh").addEventListener("click", () => refresh(true));
    get("quality-audit-form").addEventListener("submit", startAudit);
    get("quality-audit-cancel").addEventListener("click", () => { get("quality-audit-error").hidden = true; void auditController.cancel(); });
    document.addEventListener("toggle", (event) => { if (event.target.matches?.("details[data-quality-account-id][open]")) loadAccount(event.target, true); }, true);
    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-quality-page]");
      const node = button?.closest("[data-quality-account-id]");
      if (node) { node.dataset.qualityTradePage = button.dataset.qualityPage; loadAccount(node, true); }
    });
    root.addEventListener("monitor-tab-change", () => { refresh(); refreshAccounts(); });
    setInterval(() => { refresh(); refreshAccounts(); }, 5000);
  }
  const api = { ms, clockOffset, clockSyncMarkup, label, badge, summaryMarkup, incidentsMarkup, reportsMarkup, reportIncidentsMarkup, accountMount, accountMarkup, executionMarkup, loggingGapText, refreshAccounts, groupAlerts, alertsMarkup, auditControlState, createAuditController };
  root.PaperQuality = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
