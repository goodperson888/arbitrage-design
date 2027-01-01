"use strict";

/* Read-only views of persisted paper and V2 records. No trading credentials. */
((root) => {
  const UI = root.PaperUI || (typeof require === "function" ? require("./paper-ui.js") : {});
  const { esc, stamp } = UI;
  const statusLabels = { matched: "已配对", account_mismatch: "账户状态不同", insufficient_evidence: "缺少证据", paper_only: "纸上仅记录", live_only: "实盘仅记录", pending: "未决", ambiguous: "无法唯一配对",
    budget_mismatch: "预算不同", step_mismatch: "倍投档位不同", initial_capital_mismatch: "初始分配不同", strategy_hash_mismatch: "策略/核心哈希不同",
    live_pre_sign_blocked: "实盘签名前拦截", live_pre_send_blocked: "发送前拦截", live_prepare_blocked: "本地准备订单失败",
    live_risk_blocked: "本地风控拦截", live_venue_rejected: "平台拒绝", live_reject_unknown: "拒绝阶段证据不足",
    live_fok_zero_fill: "平台FOK零成交", live_unknown: "UNKNOWN未确认" };
  const orderLabels = { anomaly: "数据异常", idle: "未触发或受限", blocked: "有信号未提交", ongoing: "本场进行中", pending: "等待结果", filled: "已成交", settled: "已结算", no_fill: "未成交", rejected: "已拒绝", canceled: "已取消", cancelled: "已取消", unknown: "状态未知", partial_filled: "部分成交" };
  const confidenceLabels = { decision_id: "同源决策标识配对", candidate: "候选关联，非同源影子", unmatched: "尚无对应记录", ambiguous: "存在多条候选，不能唯一配对" };
  const evidenceLabels = { budget: "本笔预算", step: "下注档位", initialCapital: "账户初始本金", initialCapital不同: "初始分配不同", quantity: "成交份额", vwap: "成交VWAP", fee: "费用", cost: "成本", pnl: "已结算净收益", decisionUs: "决策时间", executionUs: "实际成交时间", paperFill: "纸上成交证据", definitionHash: "规则指纹", sourceHash: "核心指纹" };
  const finite = (value) => value != null && typeof value !== "boolean" && String(value).trim() !== "" && Number.isFinite(Number(value));
  const number = (value, digits = 3) => finite(value) ? Number(value).toLocaleString("zh-CN", { maximumFractionDigits: digits }) : "—";
  const amount = (value, unit = "U", digits = 3) => finite(value) ? `${number(value, digits)}${unit}` : "—";
  const signed = (value, unit = "", digits = 4) => finite(value) ? `${Number(value) > 0 ? "+" : ""}${number(value, digits)}${unit}` : "—";
  const text = (value) => typeof value === "string" ? value : value == null ? "" : value.message || value.reason || value.code || JSON.stringify(value);
  const evidenceText = (value) => { const raw = text(value); return evidenceLabels[raw] || raw.replace(/^(budget|step|definitionHash|sourceHash)(不同)$/, (_all, field, suffix) => evidenceLabels[field] + suffix); };
  const classification = (row = {}) => Object.hasOwn(statusLabels, row.statusDetail) ? row.statusDetail : Object.hasOwn(statusLabels, row.status) ? row.status : "pending";
  const badge = (row) => `<span class="lc-badge" data-status="${esc(classification(row))}">${esc(statusLabels[classification(row)])}</span>`;
  const sideLabel = (side) => ({ UP: "上涨（UP）", DOWN: "下跌（DOWN）" })[side] || (side ? String(side) : "方向未记录");
  const orderStatus = (status) => orderLabels[status] || (status ? `其他状态：${status}` : "—");
  function delta(row, key, unit = "", digits = 4) {
    const comparable = key === "pnl" ? row.match?.settledComparable === true : row.match?.executionComparable === true;
    return comparable ? signed(row.delta?.[key], unit, digits) : "—";
  }
  function summaryMarkup(data = {}) {
    const s = data.summary || {};
    const cards = [["筛选范围记录", s.total], ["已配对", s.matched], ["账户状态不同", s.accountMismatch], ["缺少证据", s.insufficientEvidence],
      ["仅纸上", s.paperOnly], ["仅实盘", s.liveOnly], ["未决", s.pending], ["无法唯一配对", s.ambiguous]];
    const details = Object.entries(s.statusDetails || {}).filter(([, value]) => Number(value) > 0);
    const detailCards = details.map(([key, value]) => [statusLabels[key] || key, value]);
    const settled = finite(s.settledComparable) && Number(s.settledComparable) > 0;
    const financial = [["可比已结算纸上净收益", amount(settled ? s.paperPnl : null)], ["可比已结算实盘净收益", amount(settled ? s.livePnl : null)], ["可比已结算收益差（实 − 纸）", signed(settled ? s.pnlDelta : null, "U", 3)]];
    return `<dl class="paper-summary lc-summary">${cards.map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${number(value, 0)}</dd></div>`).join("")}</dl>${detailCards.length ? `<p class="candidate-note">细分原因（同一条记录可能有多个）：</p><dl class="paper-summary lc-summary lc-detail-summary">${detailCards.map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${number(value, 0)}</dd></div>`).join("")}</dl>` : ""}<p class="candidate-note">执行证据可比${number(s.comparable, 0)}条，其中结算可比${number(s.settledComparable, 0)}条。以下金额只包含同预算、同档位且双侧已结算的可比配对；单边、未决、歧义及预算或档位不同的记录不混入。本金环境差异单独标注。</p><dl class="paper-summary lc-financial">${financial.map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl><p class="lc-caution">收益差可能包含决策时点、价格、数量、费用和结算差异；需要逐单查看依据，不能直接称为执行误差，也不代表策略保证收益。</p>`;
  }
  function scopeMarkup(data = {}) {
    if (data.link?.linked !== true) return '<p>尚未关联实盘数据。连接后才会展示实际数据范围；当前没有可确认的实盘收益。</p>';
    const coverage = data.meta?.coverage || {}, filters = data.filters || {};
    const paper = Object.values(coverage.paper || {}), first = paper.map((item) => item.firstDecisionUs).filter(finite), last = paper.map((item) => item.lastDecisionUs).filter(finite);
    const range = (start, end) => finite(start) && finite(end) ? `${stamp(start)} 至 ${stamp(end)}` : "尚无可确认的决策时间范围";
    const selected = (data.instances || []).find((instance) => instance.instanceId === filters.instanceId);
    const window = selected ? selected.coverageKnown === true
      ? `<p>所选实例实盘启用范围：${(selected.activeIntervals || []).map((interval) => `${stamp(interval.fromUs)} 至 ${interval.toUs == null ? "仍在启用" : stamp(interval.toUs)}`).map(esc).join("；") || "没有启用区间"}。</p>`
      : '<p class="lc-caution">所选实例缺少实盘启用范围证据，不能把纸上单直接判为实盘漏单。</p>'
      : '<p>逐单对照按各实例实际启用范围判断；缺少启用证据时会标为缺少证据。</p>';
    if (data.offline) return `<p>当前客户实例筛选结果（北京时间）：纸上决策 ${range(coverage.matchedPaper?.firstDecisionUs, coverage.matchedPaper?.lastDecisionUs)}；实盘决策 ${range(coverage.live?.firstDecisionUs, coverage.live?.lastDecisionUs)}。起止只表示保存的记录，不代表每秒都有证据。</p>${window}`;
    return `<p>当前筛选日期：${esc(filters.from || "未指定起日")} 至 ${esc(filters.to || "未指定止日")}（北京时间，含结束日）。本次对照快照截止：${stamp(coverage.cutoffUs)}。</p><p>关联源已有记录覆盖（全部实例，未按筛选缩小）：纸上决策 ${range(first.length ? Math.min(...first) : null, last.length ? Math.max(...last) : null)}；实盘决策 ${range(coverage.live?.firstDecisionUs, coverage.live?.lastDecisionUs)}。</p><p>双方记录重叠范围：${range(coverage.overlap?.firstDecisionUs, coverage.overlap?.lastDecisionUs)}。数据起止只表示已保存记录范围，不代表期间每一秒都有完整证据。</p>${window}`;
  }
  const instant = us => finite(us) ? `${stamp(us)}.${String(Number(us)%1000000).padStart(6,'0')}` : '—';
  const millis = us => finite(us) ? `${number(us / 1000, 3)} ms` : '—';
  function localBlock(block) {
    const label = {pre_sign:'签名前', prepare:'准备订单时', pre_send:'发送前', risk:'风控阶段'}[block.stage] || '阶段不明';
    const why = block.reasons?.join('；') || block.reason || '未记录可公开原因';
    return `本地${label} · ${why} · 未发送${block.atUs ? ' · ' + instant(block.atUs) : ''}`;
  }
  function traceReason(t) {
    return [t.reasonLabel || t.reasonCode, t.recoveryStage && `恢复阶段：${t.recoveryLabel || t.recoveryStage}`].filter(Boolean).join(' · ');
  }
  function rejection(row, live) {
    const block = row.blocking;
    if (live.rejectOrigin === 'conflict') return '本地与回执证据冲突，无法判定';
    if (block) return localBlock(block);
    if (live.rejectOrigin === 'venue') return `${live.rejectionReason || '平台拒绝'} · ${live.rejectionCode}`;
    if (live.status === 'rejected') return [live.rejectionReason, '拒绝阶段证据不足，不能判为平台零成交'].filter(Boolean).join(' · ');
    return '—';
  }
  function orderFacts(p, l) {
    const facts = [], timing = l.executionTiming || {}, motion = l.entryMotion;
    for (const [label, book] of [['决策盘口', l.decisionBook], ['发送前盘口', l.submissionBook]]) {
      if (book) facts.push([label, '—', `${instant(book.atUs)} · ${bookFacts(book, book.atUs)}`]);
    }
    for (const [label, d] of [['本地拦截时盘口', l.localDepth], ['发送前深度复查', l.sendLiquidity]]) {
      if (!d) continue;
      const review = {entry:'只在入场', final:'最终复查', both:'两次复查'}[d.depthReview];
      const test = d.advisoryOnly ? '仅记录，不作拦截' : d.allowed === true ? '通过' : d.allowed === false ? '未通过' : '';
      facts.push([label, '—', [review, test, d.source && phaseNames[d.source],
        finite(d.bestAsk) && `卖一 ${number(d.bestAsk,4)}`, `限价 ${number(d.cap,4)} 内可见 ${amount(d.availableShares,'份',4)}`,
        `订单 ${amount(d.quantity,'份',4)}`, finite(d.requiredShares) && `需 ${amount(d.requiredShares,'份',4)}`,
        finite(d.requiredBudget) && `需 ${amount(d.requiredBudget)} / 可用 ${amount(d.availableBudget)}`,
        finite(d.rawAgeUs) && `原始年龄 ${millis(d.rawAgeUs)} / 接收 ${millis(d.receiptAgeUs)}`].filter(Boolean).join(' · ')]);
    }
    const post = l.rejectionDepth;
    if (post) facts.push(['拒绝前后本机观察', '—', `卖一 ${number(post.send?.bestAsk,4)} → ${number(post.response?.bestAsk,4)} · 可见份额 ${number(post.beforeShares)} → ${number(post.availableShares)} · ${({updated:'已更新', no_update:'无新版本'})[post.status] || '复查不可用'}，非平台撮合时盘口`]);
    if (l.metadataReview) facts.push(['市场参数复查','—',({failed:'失败', blocked:'拦截', unverified:'未验证', rechecking:'复查中', conflict:'冲突', verified:'已验证'})[l.metadataReview] || '—']);
    if (l.transportCallStartedUs || l.transportReturnedUs) facts.push(['本机请求开始 / 返回', '—', `${instant(l.transportCallStartedUs)} / ${instant(l.transportReturnedUs)}`]);
    if (l.executionTiming) facts.push(['本机耗时', '—', `识别至拦截 ${millis(timing.recognitionToBlockUs)} · 识别至发送 ${millis(timing.recognitionToSendUs)} · 最终复查 ${millis(timing.finalReviewUs)} · 请求往返 ${millis(timing.httpResponseUs)}`]);
    facts.push(['观察动能（不参与交易）', '合约卖一分组 · 仅限已核对的纸上采样', motion ? `${instant(motion.atUs)} · ${motion.side} · BTC ${motion.group} · 卖一 ${number(motion.bestAsk,4)} · 限价内 ${amount(motion.depth,'份')}` : '未保存或无法核对']);
    if (motion || p.move1 || p.move3 || p.move5) {
      for (const sec of [1,3,5,10]) {
        const w = motion?.windows?.[sec];
        facts.push([`${sec} 秒变化`, sec === 10 ? '纸上无此窗口' : p[`move${sec}`] || '缺测', w ? `BTC ${signed(w.btcDelta)} · 合约卖一 ${signed(w.askDelta)}（${w.askGroup || '缺测'}） · 深度 ${signed(w.depthDelta,'份')}` : '缺测']);
      }
    }
    return facts;
  }
  const secondsCache = new Map();
  function wall(us) {
    if (!finite(us) || !Number.isSafeInteger(Number(us)) || us <= 0) return '—';
    const clock = new Date(Math.floor(Number(us)/1000) + 8*3600000).toISOString().slice(11,19);
    return `${clock}.${String(Number(us)%1000000).padStart(6,'0')}`;
  }
  const probeText = value => value === true ? '首探允许' : value === false ? '首探未允许' : '首探结果未知';
  function stageText(stage = {}) {
    const unavailable = {not_saved:'无当秒阶段记录', outside_window:'不在记录窗口', gap:'该秒缺采'};
    const direction = stage.side ? `方向 ${stage.side}` : stage.reason ? '' : '方向未记录';
    return [stage.state === 'observed' ? direction : unavailable[stage.state] || '阶段缺测', stage.reason,
      stage.probeAtUs && `${stage.probe === 'first' ? '本秒' : '此前'}首个 1U 探测 ${wall(stage.probeAtUs)}（${probeText(stage.probeAllowed)}）`,
      stage.accountReason && `账户检查 ${wall(stage.checkUs)}：${stage.accountReason}`].filter(Boolean).join(' · ');
  }
  function inputsText(value, book = value.book || {}) {
    const score = finite(value.score) || !finite(value.inferred?.score) ? ` · 分数 ${number(value.score,6)}` : '';
    const lines = [`BTC ${number(value.spot,4)} · 开盘锚 ${number(value.anchor,4)} · ATR ${number(value.atr,6)}${score}`];
    if (value.barEndUs || value.spotSourceUs) lines.push(`指标收盘 ${wall(value.barEndUs)} · BTC 来源 ${wall(value.spotSourceUs)}`);
    const state = ({missing_time:'时间缺失', invalid:'记录不完整', not_saved:'盘口缺测'})[book.state] || phaseNames[book.state];
    const cap = book.strictCap ? '< 0.50' : '≤ ' + (book.cap || value.strategyCap || '—');
    lines.push([value.bookSide || value.side, phaseNames[book.freshnessSource] || '来源未知', state,
      `卖一 ${number(book.bestAsk,4)} · ${cap} 可见 ${amount(book.availableShares,'份',4)}`].filter(Boolean).join(' · '));
    const age = key => finite(book[key+'AgeUs']) ? `（${number(book[key+'AgeUs']/1000,3)} ms）` : '';
    lines.push(`盘口来源 ${wall(book.sourceUs)}${age('source')} · 接收 ${wall(book.receivedUs)}${age('received')}`);
    if (book.freshnessSource === 'clob_rest_snapshot') lines.push(`REST 核验 ${wall(book.verifiedUs)} · 原版本 ${wall(book.rawSourceUs)} · WS 来源 ${wall(book.wsSourceUs)}`);
    return lines;
  }
  const lineList = lines => lines.filter(Boolean).map(line => `<div>${esc(line)}</div>`).join('');
  function paperCell(p) {
    if (p.source === 'candle_ledger') return lineList([
      p.atUs && `${p.side} 决策 · ${wall(p.atUs)}（${p.decisionDerived ? '按成交时间减延迟还原' : '账户记录'}）`,
      p.executionUs && `${p.side} 模拟成交 · ${wall(p.executionUs)}`,
      p.gridUs && `T121 研究帧 · ${wall(p.gridUs)}${p.gridSynced ? '' : ' · 未确认校时'}${p.gridGap ? ' · 数据断点' : ''}`,
      p.gridSignalSide && `该策略信号组命中 · ${p.gridSignalSide}（不代表账户可开仓）`,
      ...(p.gridBook ? inputsText(p,p.gridBook).slice(1) : []), p.issue]);
    const label = {inventory_snapshot:'原始快照', research_grid:'研究决策帧', first_direction:'首次方向证据', paper_decision:'纸上决策证据'}[p.source];
    const inferred = p.inferred;
    const lines = [p.atUs && `直接记录 · ${wall(p.atUs)} · ${label || '纸上采样'}`, `阶段记录 · ${stageText(p.stage)}`];
    if (p.probeAtUs) lines.push(`探测记录 · ${wall(p.probeAtUs)} · ${probeText(p.probeAllowed)}`);
    if (p.atUs) lines.push(...inputsText(p));
    else if (!p.issue) lines.push('逐秒行情缺测，不能据此判定未触发');
    lines.push(p.issue);
    const replay = inferred && ['回放推算', inferred.side, finite(inferred.score) && `分数 ${number(inferred.score,6)}`,
      inferred.reason, inferred.quote1U === true && '本秒理论 1U 报价通过（非发单）'].filter(Boolean).join(' · ');
    return lineList(lines) + (replay ? `<div class="lc-inferred">${esc(replay)}</div>` : '') +
      (p.conflict ? `<div class="lc-caution">${esc(p.conflict)}</div>` : '');
  }
  function liveCell(item) {
    const lines = [];
    if (item.liveDecisionUs) lines.push(`实盘决策 · ${wall(item.liveDecisionUs)}`);
    if (item.liveDecisionBook) lines.push(`订单快照 · ${bookFacts(item.liveDecisionBook, item.liveDecisionUs)} · 来源 ${wall(item.liveDecisionBook.sourceUs)} · 接收 ${wall(item.liveDecisionBook.receivedUs)}`);
    for (const block of item.liveBlocks || []) lines.push(`独立事件 · ${localBlock(block)}`);
    if (!item.live?.length) lines.push('当秒决策轨迹缺测，不代表未触发');
    for (const t of item.live || []) {
      if (t.follow && root.ComparisonMarkets) lines.push(...root.ComparisonMarkets.followText(t.follow));
      const relation = {opposite:'反方向，仅供对照', unknown_side:'方向未记录', same_instant:'同向同刻'}[t.relation];
      lines.push([t.secondsOnly ? '旧事件 · 仅秒级' : `直接记录 · ${wall(t.atUs)}`, t.side, relation, phaseNames[t.stage], traceReason(t),
        t.probeAtUs && `首个 1U ${wall(t.probeAtUs)}`, t.probeQuotePassed === true ? '1U 报价通过' : t.probeQuotePassed === false ? '1U 深度不足' : '',
        typeof t.probeAllowed === 'boolean' ? probeText(t.probeAllowed) : '',
        finite(t.paperMinusLiveUs) && `纸上 − 此条 ${signed(t.paperMinusLiveUs/1000, ' ms', 3)}`].filter(Boolean).join(' · '));
      lines.push(...inputsText(t));
    }
    if (item.truncated) lines.push('本秒记录过多，仅列前 12 条');
    return lineList(lines);
  }
  function windowMarkup(window) {
    if (!window?.seconds?.length) return '<p class="lc-caution">没有可归属的决策秒，不能推断漏单。</p>';
    const center = window.seconds.find(s => s.offset === 0), diff = center?.paperMinusLiveUs;
    const p = center?.paper || {}, stage = p.stage;
    const summary = p.source === 'candle_ledger' ? (p.gridUs ? '有共享研究帧，账户阶段仍须独立核对。' : '有订单记录，但没有完整的逐秒阶段和盘口。') : [stageText(stage), p.conflict,
      stage?.state !== 'observed' && !stage?.accountReason && '不能用首次或整场原因代替当秒结论'].filter(Boolean).join(' · ');
    const offset = window.basis === 'live' && finite(diff) ? ` · ${p.source === 'candle_ledger' ? '纸上决策' : '纸上采样'}${diff > 0 ? '晚' : diff < 0 ? '早' : '相差'} ${number(Math.abs(diff)/1000,3)} ms` : '';
    return `<section class="lc-seconds"><strong>${esc(window.basis === 'live' ? '实盘决策秒' : '仅纸上决策秒')} ${esc(instant(window.anchorUs))} · ${esc(window.side)}${esc(offset)}</strong>
      <p>纸上当秒：${esc(summary)}</p><p class="candidate-note">北京时间 · 差值为纸上减实盘，同秒不等于同时。后续行情不回填。回放只核对信号和理论报价，不证明账户能下单。缺测不是零。</p>
      <div class="table-scroll"><table class="candidate-table lc-fact-table"><thead><tr><th>相对秒</th><th>纸上 · 当秒记录与回放</th><th>实盘 · 已保存的轨迹</th></tr></thead><tbody>${window.seconds.map(s => `<tr class="${s.offset===0 ? 'is-anchor' : ''}"><th scope="row">${s.offset === 0 ? '决策秒' : esc(signed(s.offset,' 秒',0))}<span class="lc-sub">${esc(wall(s.secondUs).slice(0,8))}</span></th><td>${paperCell(s.paper)}</td><td>${liveCell(s)}</td></tr>`).join('')}</tbody></table></div></section>`;
  }
  function windowKey(row) {
    return JSON.stringify([row.id, row.side, row.instanceIds, row.paperAccountId, row.startUs, row.live?.decisionUs, row.paper?.decisionUs]);
  }
  function windowMount(row) {
    const state = secondsCache.get(windowKey(row));
    return `<div class="lc-window"><button type="button" class="quality-button" data-lc-window="${esc(row.id || '')}" ${state?.busy ? 'disabled' : ''}>${state?.busy ? '正在读取本机证据…' : state ? '重新核对同秒' : '查看同秒诊断 ±3 秒'}</button>
      <span class="candidate-note" role="status">${esc(state?.message || '')}</span>${state?.view || ''}</div>`;
  }
  function detailMarkup(row = {}) {
    const p = row.paper || {}, l = row.live || {}, match = row.match || {};
    const level = step => finite(step) ? `第 ${number(Number(step) + 1, 0)} 档（step ${number(step,0)}）` : '—';
    const facts = [
      ["记录状态", orderStatus(p.status), orderStatus(l.status)],
      ["决策时间（北京时间）", instant(p.decisionUs) + (p.decisionDerived ? '（按成交时间减延迟还原）' : ''), instant(l.decisionUs)],
      ["实际成交时间（有来源才显示）", instant(p.executionUs), instant(l.executionUs)],
      ["本机发送边界", stamp(p.submittedUs), stamp(l.submittedUs)],
      ["本机收到回执", stamp(p.acknowledgedUs), stamp(l.acknowledgedUs)],
      ["本机确认观察", stamp(p.confirmedUs), stamp(l.confirmedUs)],
      ["本笔预算", amount(p.budget), amount(l.budget)],
      ["预算口径", row.paper && ['inventory','t121-v1'].includes(row.source) ? '含费' : '—', ({principal:'本金',total:'含费',fee_inclusive:'含费'})[l.amountMode] || '未记录'],
      row.sizing === 'martin11' ? ['下注档位', level(p.step), level(l.step)] : ['下注档位（原记录值）', number(p.step,0), number(l.step,0)],
      ["账户初始本金", amount(p.initialCapital), amount(l.initialCapital)],
      ["订单类型", "纸上模拟", l.typeConflict ? "类型证据冲突" : l.orderType || "未记录"],
      ["阻断阶段 / 原因", "—", rejection(row,l)],
      ...(row.priorLocalBlock ? [['同场此前的独立记录', '—', localBlock(row.priorLocalBlock)]] : []),
      ...orderFacts(p,l),
      ["成交份额", amount(p.quantity, "份", 4) + (p.quantityDerived ? '（按成本扣费后除以均价还原）' : ''), amount(l.quantity, "份", 4)],
      ["成交VWAP", number(p.vwap, 4), number(l.vwap, 4)],
      ["费用", amount(p.fee, "U", 5), amount(l.fee, "U", 5)],
      ["成本", amount(p.cost), amount(l.cost)],
      ["已结算净收益", amount(p.pnl,"U",6), amount(l.pnl,"U",6)],
    ];
    const reasons = [...(match.reasons || []), ...(row.notes || [])];
    const issues = {NO_FILL:'未成交',BANKROLL_STOP:'余额不足停用',FAILURE_STOP:'失败停用',DATA_GAP:'数据中断'};
    for (const i of row.paperIssues || []) reasons.push(`纸上本场 ${instant(i.atUs)} · ${issues[i.kind] || '异常'}${i.reason ? '：'+i.reason : ''}（未保存方向，不判为同笔拦截）`);
    const missing = (match.missing || []).map(evidenceText).filter(Boolean);
    return `<section class="row-detail lc-detail" aria-label="订单对照详情"><h3>${esc(row.strategyName || row.strategyId || "策略实例")} · ${esc(sideLabel(row.side))}</h3><p>${badge(row)} · ${esc(confidenceLabels[match.confidence] || "关联依据尚未确认")} <button type="button" class="quality-button" data-lc-export-row="${esc(row.id || '')}">导出本场脱敏诊断</button><span class="candidate-note" data-lc-export-row-status></span></p>${windowMount(row)}${match.confidence === "candidate" ? '<p class="lc-caution">这是旧独立账本的候选关联，不能当作同一决策生成的纸实影子对照。</p>' : ""}<dl class="lc-facts"><div><dt>策略实例 / 金额模式</dt><dd>${esc(row.instanceId || "—")} / ${esc(row.sizing === "martin11" ? "11档倍投" : row.sizing === "fixed" ? "固定金额" : row.sizing || "—")}</dd></div><div><dt>纸上来源 / 账户</dt><dd>${esc(row.source ? UI.batchDisplayLabel?.(row.source) || row.source : "—")} / ${esc(row.paperAccountId || "—")}</dd></div><div><dt>市场 / Condition ID</dt><dd>${esc(row.slug || row.marketId || "—")} / ${esc(row.conditionId || "—")}</dd></div><div><dt>本场起止（北京时间）</dt><dd>${stamp(row.startUs)} 至 ${stamp(row.endUs)}</dd></div><div><dt>实盘本地订单 / 平台订单</dt><dd>${esc(l.orderId || "—")} / ${esc(l.remoteId || "—")}</dd></div><div><dt>可比范围</dt><dd>账户${match.accountComparable === true ? "一致" : match.accountComparable === false ? "不同或不可比" : "尚未确认"} · 执行${match.executionComparable === true ? "可比" : "不可比 / 未确认"} · 结算${match.settledComparable === true ? "可比" : "不可比 / 未完成"}</dd></div></dl>${missing.length ? `<p class="lc-caution">缺少证据：${missing.map(esc).join("；")}</p>` : ""}${reasons.length ? `<ul class="lc-reasons">${reasons.map((reason) => `<li>${esc(evidenceText(reason))}</li>`).join("")}</ul>` : '<p class="candidate-note">当前没有附加说明；仍需结合关联依据及可比范围理解。</p>'}<div class="table-scroll"><table class="candidate-table lc-fact-table"><caption>全部时间为北京时间。本机发送、回执和确认属于本机观察时间，不能替代交易所撮合时间。</caption><thead><tr><th>核对项目</th><th>纸上原记录</th><th>实盘原记录</th></tr></thead><tbody>${facts.map(([label, paper, live]) => `<tr><th>${esc(label)}</th><td>${esc(paper)}</td><td>${esc(live)}</td></tr>`).join("")}</tbody></table></div><p class="candidate-note">决策时间差 ${delta(row, "decisionMs", " ms", 3)} · 执行时间差 ${delta(row, "executionMs", " ms", 3)} · 成本差 ${delta(row, "cost", "U", 3)}。未决、缺失或不可比字段保留“—”，不会计作0或判输。</p></section>`;
  }
  function fillMarkup(value) {
    if (!value) return "—";
    if (value.rejectOrigin === 'local') return '本地拦截 · 未发送';
    return `${esc(orderStatus(value.status))}<span class="lc-sub">${amount(value.quantity, "份", 4)}${value.quantityDerived ? '（还原）' : ''} · VWAP ${number(value.vwap, 4)}<br>费用 ${amount(value.fee, "U", 5)}</span>`;
  }
  async function exportRequest(parameters = {}, ids = [], dependencies = {}) {
    const request = dependencies.fetch || ((...args) => root.fetch(...args));
    const response = await request(parameters.clientId ? '/api/live-comparison/clients/export' : '/api/live-comparison/export', {
      method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({...parameters, ids}),
    });
    if (!response.ok) {
      let message = `HTTP ${response.status}`;
      try { message = (await response.json()).error || message; } catch (_) {}
      throw new Error(message);
    }
    const blob = await response.blob();
    const disposition = response.headers?.get?.('content-disposition') || '';
    const match = disposition.match(/filename="?([^";]+)"?/i);
    return {blob, filename: match?.[1] || 'paper-live-comparison.json'};
  }

  function rowsMarkup(rows = [], expanded = new Set()) {
    return rows.map((row) => {
      const id = String(row.id || ""), open = expanded.has(id), detailId = `lc-row-${id}`;
      return `<tr class="${open ? "is-expanded" : ""}"><th scope="row"><button type="button" class="lc-row-toggle" data-lc-row="${esc(id)}" aria-expanded="${open}" aria-controls="${esc(detailId)}"><span class="row-chevron" aria-hidden="true">›</span>${esc(row.slug || row.marketId || "市场未记录")}</button><span class="lc-sub">${esc(sideLabel(row.side))}<br>${stamp(row.paper?.decisionUs || row.live?.decisionUs || row.startUs)}</span></th><td>${esc(row.strategyName || row.strategyId || "—")}<span class="lc-sub">${esc(row.instanceId || "—")}</span></td><td>${badge(row)}${row.oppositeOrder ? '<span class="lc-sub">同场方向相反</span>' : ''}${row.paperIssues?.length ? '<span class="lc-sub">有纸上异常记录</span>' : ''}${row.match?.confidence === "candidate" ? '<span class="lc-sub">候选关联</span>' : ""}</td><td>${fillMarkup(row.paper)}</td><td>${fillMarkup(row.live)}</td><td>${delta(row, "vwap")}</td><td>${delta(row, "quantity", "份")}</td><td>${delta(row, "fee", "U", 5)}</td><td>${delta(row, "executionMs", " ms", 3)}</td><td>${delta(row, "pnl", "U", 3)}</td></tr><tr id="${esc(detailId)}" class="detail-row" ${open ? "" : "hidden"}><td colspan="10">${open ? detailMarkup(row) : ""}</td></tr>`;
    }).join("") || '<tr><td colspan="10">当前筛选没有对照记录。请核对策略实例、日期范围和数据关联状态。</td></tr>';
  }
  function validateFilters(filters) {
    if ((filters.from && !/^\d{4}-\d{2}-\d{2}$/.test(filters.from)) || (filters.to && !/^\d{4}-\d{2}-\d{2}$/.test(filters.to))) return "请填写有效日期。";
    for (const value of [filters.from, filters.to].filter(Boolean)) {
      const parsed = new Date(`${value}T00:00:00Z`);
      if (!Number.isFinite(parsed.valueOf()) || parsed.toISOString().slice(0, 10) !== value) return "请填写有效日期。";
    }
    if (filters.from && filters.to) {
      if (filters.from > filters.to) return "开始日期不能晚于结束日期。";
      if ((Date.parse(`${filters.to}T00:00:00Z`) - Date.parse(`${filters.from}T00:00:00Z`)) / 86400000 >= 366) return "一次最多查看366天，请缩小日期范围。";
    }
    return "";
  }
  function createController(dependencies = {}) {
    const request = dependencies.fetch || ((...args) => root.fetch(...args));
    const onData = dependencies.onData || (() => {}), onState = dependencies.onState || (() => {}), onError = dependencies.onError || (() => {});
    let version = 0, loading = false, mutating = false, lastData = null, activeRead;
    const snapshot = () => ({ loading, mutating, lastData });
    const emit = () => onState(snapshot());
    async function readJson(url, options = {}, controller) {
      const later = dependencies.setTimeout || root.setTimeout, clear = dependencies.clearTimeout || root.clearTimeout;
      const timer = controller && later ? later(() => controller.abort(), dependencies.timeoutMs || 20000) : null;
      try {
        const response = await request(url, { cache: "no-store", credentials: "same-origin", ...options, ...(controller ? { signal: controller.signal } : {}) });
        let data;
        try { data = await response.json(); } catch (_) { throw new Error(`服务器未返回有效JSON（HTTP ${response.status || "未知"}）`); }
        if (!response.ok) { const error = new Error(data.error || data.message || `HTTP ${response.status}`); error.status = response.status; throw error; }
        return data;
      } finally { if (timer != null) clear(timer); }
    }
    const abortController = () => typeof root.AbortController === "function" ? new root.AbortController() : null;
    async function refresh(parameters = {}, internal = false) {
      if (mutating && !internal) return { skipped: true };
      const validation = validateFilters(parameters);
      if (validation) { onError(validation, "filters"); return { ok: false }; }
      const token = ++version; activeRead?.abort();
      const controller = abortController(); activeRead = controller;
      loading = true; emit();
      try {
        const endpoint = parameters.clientId ? '/api/live-comparison/clients/query' : '/api/live-comparison';
        const data = await readJson(`${endpoint}?${new URLSearchParams(parameters)}`, {}, controller);
        if (token !== version) return { stale: true };
        lastData = data; onData(data); return { ok: true, data };
      } catch (error) {
        if (token !== version) return { stale: true };
        onError(`对照读取失败：${error.name === "AbortError" ? "请求超时" : error.message}。保留上次结果，请按其刷新时间理解；可点击“刷新对照”重试。`, "refresh");
        return { ok: false };
      } finally { if (token === version) { loading = false; activeRead = null; emit(); } }
    }
    async function mutate(action, payload) {
      if (mutating) return { skipped: true };
      if (action === "link" && !String(payload.path || "").trim()) { onError("请填写本机V2数据目录或数据库绝对路径。", "link"); return { ok: false }; }
      ++version; activeRead?.abort(); loading = false; mutating = true; emit();
      try {
        const data = await readJson(`/api/live-comparison/${action}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }, abortController());
        dependencies.onLinked?.(data, action);
        const refreshed = await refresh(dependencies.getParameters?.() || {}, true);
        return { ok: refreshed.ok === true, linked: true };
      } catch (error) {
        onError(error.status >= 400 && error.status < 500
          ? `${action === "link" ? "数据连接" : "解除关联"}失败：${error.message}。请检查后重试。`
          : `${action === "link" ? "数据连接" : "解除关联"}结果未确认：${error.name === "AbortError" ? "请求超时" : error.message}。请刷新查询当前关联状态；原交易记录未由本页修改。`, action);
        return { ok: false };
      } finally { mutating = false; emit(); }
    }
    return { refresh, link: (path) => mutate("link", { path: String(path || "").trim() }), unlink: () => mutate("unlink", {}), snapshot,
      invalidate: () => { ++version; activeRead?.abort(); activeRead = null; loading = false; emit(); } };
  }
  const phaseNames = { signal:'信号', probe:'探测', resize:'金额调整', intent:'订单意图', preflight:'预检', observe:'观察', risk:'风控', retry:'重试', hold:'等待', unknown:'旧记录',
    future:'时戳超前，未回放', missing:'盘口缺失', stale:'过期', empty:'空卖盘', below_min:'低于下限', above_cap:'高于上限', in_range:'价内', market_stream:'WS 推送', clob_rest_snapshot:'REST 完整快照',
    ORDER_SUBMITTING:'进入发送阶段', ORDER_ACK:'收到回执', FILL_CONFIRMED:'确认成交', ATTEMPT:'订单意图', RISK_REJECTED:'风控拒绝', RESIZE_REJECTED:'调整拒绝', PROBE_SEEN:'理论探测' };
  const listFacts = (o, format = String) => Object.entries(o || {}).map(([k,v]) => `${phaseNames[k] || k} ${format(v)}`).join(' · ') || '未记录';
  function bookFacts(book = {}, at) {
    const age = (k) => {
      const a = book[k+'AgeUs'] ?? (finite(at) && finite(book[k+'Us']) ? at-book[k+'Us'] : null);
      return finite(a) ? `${number(a/1000,3)}ms` : '—';
    };
    return [phaseNames[book.freshnessSource] || '来源未知', phaseNames[book.state], `卖一 ${book.bestAsk ?? '—'}`,
      `来源年龄 ${age('source')} / 接收 ${age('received')}`, book.freshnessSource === 'clob_rest_snapshot' && `原版本 ${age('rawSource')} / WS ${age('wsSource')}`,
      book.cap && `限价 ${book.cap} 内可见 ${book.availableShares ?? '—'} 份（不保证成交）`].filter(Boolean).join(' · ');
  }
  function roundsMarkup(rows = []) {
    if (!rows.length) return '<p class="candidate-note">当前无已核对的场次。可关联历史数据库，或在下方单独回放脱敏报告。</p>';
    const probe = (v) => `${instant(v[0])}（${probeText(v[1])}）`;
    return rows.map(r => {
      const p = r.paper || {}, t = r.trace || {}, a = p.attempt || {}, o = r.order || {};
      const first = p.firstEvidence?.[t.side] || Object.values(p.firstEvidence || {})[0];
      const sample = p.sample || first;
      const paperBook = sample?.book || a.decisionBook;
      const candle = r.source === 't121-v1';
      const facts = [
        ['已保存样本', finite(p.samples) ? `窗口 ${p.samples}/${p.expected} · 缺 ${p.missing} 秒` : '无阶段计数', r.observationSeconds ? `有逐秒证据 ${r.observationSeconds} 秒（非全量）` : '仅事件，无逐秒证据'],
        ['首见方向', listFacts(p.firstDirection, stamp), listFacts(r.firstDirection, stamp)],
        ...(candle ? [] : [['首个 1U 探测', listFacts(p.firstProbe, probe), listFacts(r.firstProbe, probe)],
        ['本次 1U 报价', '见方向后的拦截记录', t.probeQuotePassed === false ? '理论报价深度不足' : t.probeQuotePassed === true ? '理论报价通过，非发单' : '无回调证据']]),
        ['费率系数 / 指数', '以所选纸上规则为准', `${t.feeRate ?? '—'} / ${t.feeExponent ?? '—'}`],
        ['核对时刻', r.sameSecond || '同秒证据不足', `${t.secondsOnly ? stamp(t.atUs) : instant(t.atUs)} ${t.side || '—'} · ${phaseNames[t.stage] || '阶段未知'}`],
        ...(traceReason(t) ? [['该次检查原因 / 恢复阶段', '—', traceReason(t)]] : []),
        ['盘口样本', paperBook ? `${p.sample ? '同秒' : first ? '首次方向' : '决策'} ${stamp(sample?.atUs || a.decisionUs)} · ${bookFacts(paperBook,sample?.atUs || a.decisionUs)}` : '缺少原始盘口证据',bookFacts(t.book,t.atUs)],
        ['分数 / ATR（各自样本）',`${number(sample?.score,6)} / ${number(sample?.atr,6)}`,`${number(t.score,6)} / ${number(t.atr,6)}`],
        ['拦截 / 状态（秒）',listFacts(p.probeBlocks && Object.keys(p.probeBlocks).length ? p.probeBlocks : p.directionBlocks),listFacts(r.bookStates)],
        ['档位 / 预算',`${finite(p.step ?? p.ledger?.step) ? Number(p.step ?? p.ledger.step)+1 : '—'} / ${amount(p.budget ?? p.ledger?.budget)}`,`${t.level ?? '—'} / ${amount(t.budget)} · ${t.amountMode === 'principal' ? '本金' : t.amountMode === 'total' ? '含费' : '口径不明'}`],
        ['检查与风控',p.reason || '缺少账户记录', listFacts(r.phases)],
        ['纸上决策 / V2 提交',`${stamp(p.ledger?.decisionUs || a.decisionUs)}${p.ledger?.decisionDerived ? '（延迟还原）' : ''} · ${orderStatus(p.ledger?.status || a.status || p.status)}`,o.rejectOrigin === 'local' ? '本地拦截 · 未发送' : r.order ? `${stamp(o.submittedUs)} · ${orderStatus(o.status)}` : '无唯一归属订单'],
        ['成交 / 回执', `模拟成交 ${instant(p.ledger?.executionUs || (a.status === 'filled' ? a.atUs : null))}`, `回执 ${instant(o.acknowledgedUs)} · 确认 ${instant(o.confirmedUs)}`],
        ['执行证据', a.executionBook ? bookFacts(a.executionBook,a.atUs) : '未记录',listFacts(r.events,stamp)]
      ];
      if (o.entryMotion || a.move1 || a.move3 || a.move5) facts.push(...orderFacts(a, o));
      if (Object.keys(r.marketEvents || {}).length) facts.push(['报告同场事件','不绑定账户',listFacts(r.marketEvents,stamp)]);
      const label = `${stamp(r.startUs)} · ${r.strategyId} · ${r.mode === 'live' ? '实盘' : r.mode === 'observe' ? '观察' : '模式未知'} · ${t.side || '方向未记录'}`;
      return `<details data-fold="${esc(`round:${r.instanceId}:${r.mode}:${r.startUs}`)}"><summary>${esc(label)}<span class="lc-sub">${esc(r.reasons?.join('；') || '证据不足，展开查看')}</span></summary>
        <p class="lc-caution">${esc((r.warnings || []).join('；'))}</p><div class="table-scroll"><table class="candidate-table lc-fact-table"><thead><tr><th>核对项</th><th>纸上 · ${esc(r.sizing)}</th><th>V2 · ${esc(r.instanceId || '脱敏报告')}</th></tr></thead><tbody>${facts.map(([k,x,y])=>`<tr><th>${esc(k)}</th><td>${esc(x)}</td><td>${esc(y)}</td></tr>`).join('')}</tbody></table></div></details>`;
    }).join('');
  }
  const api = { windowMarkup, roundsMarkup, finite, number, amount, signed, classification, statusLabels, delta, summaryMarkup, scopeMarkup, detailMarkup, rowsMarkup, validateFilters, createController, exportRequest };
  root.LiveComparison = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (typeof document === "undefined" || !document.getElementById("panel-live-comparison")) return;

  const get = (id) => document.getElementById(id), expanded = new Set();
  let page = 1, pageSize = 30, lastData, instanceOptions = "", lastReadAt = 0;
  const visible = () => !get("panel-live-comparison").hidden && !document.hidden;
  const clients = root.ComparisonClients?.mount(get, changeSource);
  const selection = () => clients?.selected();
  const exportScope = () => selection() ? {...selection(),revision:lastData?.offline?.revision} : {};
  function changeSource() {
    controller.invalidate(); expanded.clear(); secondsCache.clear(); lastData = null; page = 1;
    for (const id of ['lc-instance','lc-from','lc-to','lc-filter-status']) get(id).value = '';
    for (const id of ['lc-rounds','lc-scope','lc-execution-diagnostics','lc-rows','lc-summary','lc-warnings','lc-offline-summary']) UI.patch(get(id), '');
    get('lc-count').textContent = '正在切换来源…'; get('lc-status').textContent = '正在读取所选来源…';
    get('lc-export-status').textContent = ''; get('lc-export').disabled = true;
    if (get('lc-client-results')) {
      get('lc-client-results').hidden = true; get('lc-client-export-status').textContent = '';
    }
    updatePager({page:1,pageSize,total:0,totalPages:1});
    void controller.refresh(parameters());
  }
  const parameters = () => ({ instanceId: get("lc-instance").value, ...selection(), from: get("lc-from").value, to: get("lc-to").value, status: get("lc-filter-status").value, page, pageSize });
  function error(message) { get("lc-error").hidden = !message; get("lc-error").textContent = message || ""; }
  async function loadWindow(id) {
    const row = lastData?.rows?.find(r => r.id === id);
    if (!row || !expanded.has(id)) return;
    const key = windowKey(row), state = {busy:true};
    if (secondsCache.get(key)?.busy) return;
    const paint = () => { if (lastData) UI.patch(get('lc-rows'), rowsMarkup(lastData.rows, expanded)); };
    secondsCache.set(key, state);
    paint();
    try {
      // Same local, redacted projection as the one-row download. No read on polling.
      const {blob} = await exportRequest(exportScope(), [id]);
      const record = JSON.parse(await blob.text()).records?.[0];
      const view = record?.diagnostics?.[0]?.decisionWindow;
      if (view) state.view = windowMarkup(view);
      else state.message = record?.diagnostics?.length ? '没有确切决策时刻，或服务版本不支持。' : record?.evidenceBoundary || '证据不足，不能归属';
    } catch (problem) { state.message = `读取失败：${problem.message}，可重试。`; }
    finally { state.busy = false; if (secondsCache.get(key) === state) paint(); }
  }
  async function downloadExport(ids = [], statusNode = get('lc-export-status'), button = get('lc-export')) {
    // Export the results on screen, not an unsubmitted date/status draft.
    const parameters = selection() ? {...lastData.filters,...exportScope()} :
      {instanceId: get('lc-instance').value, from: get('lc-from').value, to: get('lc-to').value, status: get('lc-filter-status').value};
    if (button) button.disabled = true;
    if (statusNode) statusNode.textContent = ids.length ? '正在导出本场诊断…' : '正在按当前日期和实例导出…';
    try {
      const result = await exportRequest(parameters, ids);
      if ((parameters.clientId || '') !== (selection()?.clientId || '') ||
          (parameters.clientId && parameters.instanceId !== selection()?.instanceId)) return;
      const url = URL.createObjectURL(result.blob), anchor = document.createElement('a');
      anchor.href = url; anchor.download = result.filename; anchor.hidden = true;
      document.body.append(anchor); anchor.click(); anchor.remove(); URL.revokeObjectURL(url);
      if (statusNode) statusNode.textContent = `已生成 ${result.filename}，可直接发送此文件分析（仍含策略、时间和金额）。`;
    } catch (problem) {
      if (statusNode) statusNode.textContent = `导出失败：${problem.message}。未修改原始数据。`;
    } finally { if (button) button.disabled = false; }
  }
  get('lc-export')?.addEventListener('click', () => void downloadExport());
  get('lc-client-export')?.addEventListener('click', () => void downloadExport([],get('lc-client-export-status'),get('lc-client-export')));
  get('lc-client-rows')?.addEventListener('click', () => {
    get('lc-row-panel').focus({preventScroll:true}); get('lc-row-panel').scrollIntoView();
  });
  get('lc-client-filter')?.addEventListener('click', () => {
    get('lc-from').focus({preventScroll:true}); get('lc-filter-form').scrollIntoView();
  });
  get('lc-replay')?.addEventListener('submit', async e => {
    e.preventDefault();
    const form = e.currentTarget, button = form.querySelector('button'), status = get('lc-replay-progress');
    const file = form.elements.report.files[0], strategyId = form.elements.rule.value.trim(), sizing = form.elements.sizing.value;
    button.disabled = true; status.textContent = '正在读取脱敏报告…'; get('lc-report').replaceChildren();
    try {
      if (!['localhost','127.0.0.1','[::1]'].includes(location.hostname)) throw new Error('请在纸上运行机本机打开页面');
      if (!file || file.size > 32*1024*1024) throw new Error('请选择不超过32 MiB的报告');
      const report = JSON.parse(await file.text());
      if (report.application !== 'arbitrage-live-v2' || report.reportType !== 'entryHistory' || !Array.isArray(report.slots) || !report.slots.length || report.slots.length > 288) throw new Error('需要 V2 entryHistory 报告，最多288场');
      const rows = [];
      for (let i=0; i<report.slots.length; i+=8) {
        status.textContent = `正在核对 ${i+1}–${Math.min(i+8,report.slots.length)} / ${report.slots.length} 场…`;
        const {application,reportType,schemaVersion} = report;
        const body = JSON.stringify({strategyId,sizing,report:{application,reportType,schemaVersion,slots:report.slots.slice(i,i+8)}});
        if (new Blob([body]).size > 4*1024*1024) throw new Error('报告过大，请缩小导出范围');
        const response = await fetch('/api/live-comparison/replay',{method:'POST',headers:{'Content-Type':'application/json'},body,signal:AbortSignal.timeout(20000)});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || '读取失败');
        rows.push(...data.rounds);
      }
      status.textContent = `已核对 ${report.slots.length} 场 · ${strategyId} · ${sizing}。脱敏报告不参与逐单统计。`;
      get('lc-report').innerHTML = roundsMarkup(rows);
    } catch (error) { status.textContent = `回放失败：${error.message}，请检查后重试。`; }
    finally { button.disabled = false; }
  });
  function render(data) {
    if (Boolean(selection()) !== Boolean(data.offline)) return;
    if (data.offline && data.filters?.instanceId !== selection()?.instanceId) return;
    if (data.offline && lastData?.offline?.revision !== data.offline.revision) secondsCache.clear();
    const offline = get('lc-offline-summary'), results = get('lc-client-results');
    const showResults = data.offline && !lastData && results;
    if (results) {
      results.hidden = !data.offline;
      get('lc-client-export').disabled = !data.total || data.total > 288;
      get('lc-client-export-status').textContent = data.total > 288 ? '超过 288 条，请先缩小日期或状态范围。' : '';
    }
    if (offline) {
      offline.hidden = !data.offline;
      UI.patch(offline, data.offline ? root.ComparisonClients.details(data) : '');
      root.ComparisonMarkets?.bind(offline,data.marketAnalysis);
    }
    if (get('lc-rounds')) {
      const count = data.rounds?.length || 0;
      const body = data.offline && !count ? '<p class="candidate-note">所选实例在此日期范围内没有保存的决策轨迹，不代表未触发。</p>' : roundsMarkup(data.rounds);
      UI.patch(get('lc-rounds'), count > 3 ? `<details data-fold="lc-history"><summary>展开最近 ${count} 组（当前筛选共 ${number(data.roundCount,0)} 组）</summary>${body}</details>` : body);
    }
    const visibleKeys = new Set((data.rows || []).filter(r => expanded.has(r.id)).map(windowKey));
    for (const key of secondsCache.keys()) if (!visibleKeys.has(key) || data.link?.path !== lastData?.link?.path) secondsCache.delete(key);
    lastData = data; lastReadAt = Date.now(); error(data.meta?.error || "");
    const linked = data.link?.linked === true, states = { unlinked: "尚未关联实盘数据", waiting: "已关联，等待可读取记录", ready: "已读取", incomplete: "证据或覆盖不完整", error: "读取异常，结果可能已过期" };
    get("lc-status").textContent = data.offline ? `客户脱敏包 · 独立于本机关联，已保存 · 读取时间 ${stamp(data.meta.refreshedAtUs)}。仅按需读取，不自动轮询。` : `${states[data.meta?.status] || "读取状态尚未确认"}${linked && data.link.path ? ` · ${data.link.path}` : ""} · 最近读取 ${stamp(data.meta?.refreshedAtUs)}（北京时间）${data.meta?.refreshing ? " · 后台正在整理，请稍后刷新" : ""}。仅本页可见时每10秒读取。`;
    if (!data.offline && linked && document.activeElement !== get("lc-path")) get("lc-path").value = data.link.path || "";
    get("lc-unlink").disabled = Boolean(data.offline) || !linked;
    const warnings = data.meta?.warnings || [];
    UI.patch(get("lc-warnings"), warnings.map((warning) => `<p class="lc-caution">${esc(text(warning))}</p>`).join(""));
    UI.patch(get("lc-scope"), scopeMarkup(data));
    const options = '<option value="">全部实例</option>' + (data.instances || []).map((instance) => `<option value="${esc(instance.instanceId)}">${esc(instance.strategyName || instance.strategyId || "策略")} · ${esc(instance.instanceId)}${instance.sizing ? ` · ${esc(instance.sizing === "martin11" ? "11档倍投" : instance.sizing === "fixed" ? "固定金额" : instance.sizing)}` : ""}</option>`).join("");
    if (!data.offline && options !== instanceOptions) { const selected = get("lc-instance").value; get("lc-instance").innerHTML = options; get("lc-instance").value = selected; instanceOptions = options; }
    UI.patch(get("lc-summary"), linked ? summaryMarkup(data) : '<p class="candidate-note">请先连接本机V2数据。没有关联记录不等于收益为0或没有差异。</p>');
    const diagnosticMount = get('lc-execution-diagnostics');
    if (diagnosticMount && data.offline) UI.patch(diagnosticMount, '');
    else if (diagnosticMount) {
      const instance = get('lc-instance').value;
      UI.patch(diagnosticMount, linked && instance ? root.ExecutionDiagnostics?.mount('v2', instance, 'live') || '' : '<p class="candidate-note">选择一个实盘策略实例后，可展开执行质量诊断。</p>');
    }
    const empty = data.offline ? '所选客户实例在当前范围没有可显示的对照记录。请核对文件覆盖时段、筛选状态和启用区间；缺测不等于未触发或零收益。' : '当前范围没有可显示的对照记录。已连接不代表已有实盘成交；请核对策略实例、筛选日期和V2保存情况。缺少记录不能按0收益或判输处理。';
    UI.patch(get("lc-rows"), linked ? (data.rows || []).length ? rowsMarkup(data.rows, expanded) : `<tr><td colspan="10">${empty}</td></tr>` : '<tr><td colspan="10">请先连接本机V2数据。尚未读取实盘订单，不能判断收益和差异。</td></tr>');
    page = data.page || 1;
    get("lc-count").textContent = linked ? `${number(data.total, 0)}条记录 · 只读对照` : "尚未关联 · 等待数据";
    if (get('lc-export')) get('lc-export').disabled = !linked || !data.total;
    updatePager({ page, pageSize, total: data.total || 0, totalPages: data.totalPages || 1 });
    if (showResults && visible()) results.scrollIntoView?.({block:'nearest'});
  }
  const controller = createController({ getParameters: parameters, onData: render, onError: error,
    onState: (state) => {
      if (clients) get('lc-customer').disabled = state.mutating || get('lc-import-save').disabled;
      get("lc-refresh").disabled = state.loading || state.mutating;
      get("lc-refresh").textContent = state.loading ? "读取中…" : "刷新对照";
      get("lc-link").disabled = state.mutating; get("lc-link").textContent = state.mutating ? "处理中…" : "连接数据";
      get("lc-path").disabled = state.mutating;
      get("lc-unlink").disabled = Boolean(selection()) || state.mutating || !lastData?.link?.linked;
      get("lc-link-form").setAttribute("aria-busy", String(state.mutating));
      get("lc-summary").setAttribute("aria-busy", String(state.loading));
    },
    onLinked: (_data, action) => { error(""); expanded.clear(); secondsCache.clear(); get("lc-instance").value = ""; if (action === "unlink") { lastData = null; get("lc-path").value = ""; } page = 1; },
  });
  get("lc-pagination").innerHTML = UI.pagerMarkup("lc");
  const updatePager = UI.bindPager("lc", (next, size) => { page = next; pageSize = size; expanded.clear(); void controller.refresh(parameters()); });
  get("lc-link-form").addEventListener("submit", (event) => { event.preventDefault(); error(""); void controller.link(get("lc-path").value); });
  get("lc-unlink").addEventListener("click", () => { error(""); void controller.unlink(); });
  get("lc-refresh").addEventListener("click", () => { error(""); void controller.refresh(parameters()); });
  get("lc-filter-form").addEventListener("submit", (event) => { event.preventDefault(); page = 1; expanded.clear(); error(""); void controller.refresh(parameters()); });
  get("lc-filter-reset").addEventListener("click", () => { for (const id of ["lc-instance", "lc-from", "lc-to", "lc-filter-status"]) get(id).value = ""; page = 1; expanded.clear(); error(""); void controller.refresh(parameters()); });
  get("lc-rows").addEventListener("click", (event) => {
    const windowButton = event.target.closest('button[data-lc-window]');
    if (windowButton?.dataset?.lcWindow) { void loadWindow(windowButton.dataset.lcWindow); return; }
    const exportButton = event.target.closest("button[data-lc-export-row]");
    if (exportButton?.dataset?.lcExportRow) { event.preventDefault?.(); event.stopPropagation?.(); void downloadExport([exportButton.dataset.lcExportRow], exportButton.parentElement.querySelector('[data-lc-export-row-status]'), exportButton); return; }
    const button = event.target.closest("button[data-lc-row]"); if (!button) return;
    const id = button.dataset.lcRow; if (expanded.has(id)) {
      expanded.delete(id);
      const row = lastData?.rows?.find(r => r.id === id);
      if (row) secondsCache.delete(windowKey(row));
    } else expanded.add(id);
    if (lastData) UI.patch(get("lc-rows"), rowsMarkup(lastData.rows, expanded));
  });
  function openView() {
    if (!visible()) { controller.invalidate(); return; }
    void clients?.load();
    if (!selection() || !lastData) void controller.refresh(parameters());
  }
  root.addEventListener("monitor-tab-change", openView);
  document.addEventListener("visibilitychange", () => { if (visible() && Date.now() - lastReadAt >= 10000) openView(); else if (!visible()) controller.invalidate(); });
  setInterval(() => { const state = controller.snapshot(); if (visible() && !selection() && !state.loading && !state.mutating && Date.now() - lastReadAt >= 10000) void controller.refresh(parameters()); }, 10000);
  if (visible()) openView();
})(typeof window !== "undefined" ? window : globalThis);
