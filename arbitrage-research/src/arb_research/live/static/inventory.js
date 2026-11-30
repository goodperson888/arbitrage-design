"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const num = (v, digits = 2) => v == null ? "—" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: digits });
  const money = (v) => v == null ? "—" : `${Number(v) >= 0 ? "+" : ""}${num(v, 3)}U`;
  const stamp = (us) => us ? new Date(Number(us) / 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false }) : "—";
  let latest, group = "all", sizing = "martin11", selected = null, renderedGroups = "", renderedRows = "", renderedDetail = "";
  const labels = { ACCOUNT_STARTED: "账户启用", ATTEMPT: "提交", FILLED: "成交", NO_FILL: "未成交", RESIZE_REJECTED: "金额深度不足", SETTLED: "结算", DATA_GAP: "数据断档", TRIGGER_SEEN: "触发信号", WINDOW_ENDED: "跟随窗口结束", BANKROLL_STOP: "余额停止" };

  function chooseGroup(key, focus = false) {
    group = key;
    document.querySelectorAll("#inventory-categories button").forEach((button) => {
      button.setAttribute("aria-selected", String(button.dataset.group === group));
      button.tabIndex = button.dataset.group === group ? 0 : -1;
      if (button.dataset.group === group) {
        $("inventory-group-panel").setAttribute("aria-labelledby", button.id);
        $("inventory-group-panel").removeAttribute("aria-label");
        if (focus) button.focus();
      }
    });
    selected = null;
    if (latest) render(latest);
  }

  $("inventory-categories").addEventListener("click", (e) => {
    const button = e.target.closest("button[data-group]");
    if (button) chooseGroup(button.dataset.group);
  });
  $("inventory-categories").addEventListener("keydown", (e) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
    const buttons = [...$("inventory-categories").querySelectorAll("button")];
    const index = buttons.indexOf(e.target);
    if (index < 0) return;
    e.preventDefault();
    const next = e.key === "Home" ? 0 : e.key === "End" ? buttons.length - 1 : (index + (e.key === "ArrowRight" ? 1 : -1) + buttons.length) % buttons.length;
    chooseGroup(buttons[next].dataset.group, true);
  });
  document.querySelectorAll('input[name="inventory-sizing"]').forEach((input) => input.addEventListener("change", () => {
    sizing = input.value;
    if (latest) render(latest);
  }));
  $("inventory-search").addEventListener("input", () => { if (latest) render(latest); });
  $("inventory-sort").addEventListener("change", () => { if (latest) render(latest); });
  $("inventory-rows").addEventListener("click", (e) => {
    const button = e.target.closest("button[data-rule]");
    if (!button) return;
    selected = button.dataset.rule;
    renderDetail(latest.candidateInventory);
    $("inventory-detail-title").focus();
  });

  function ruleText(d) {
    if (["window", "engulfing"].includes(d.mode)) {
      const trigger = d.mode === "engulfing" ? "首次换向且实体吞没前根" : `首次连续${d.threshold}局同向（此前一局反向）`;
      return `${trigger}后${d.reverse ? "反买" : "跟随"}触发方向，${d.horizon ? `最多${d.horizon}局` : "持续到赢一次"}；窗口中一直使用触发时的方向，赢一单停止等待下次信号。窗口按连续市场时间计数，未成交也会消耗局数。`;
    }
    const trend = `${d.timeframe}分钟Supertrend ATR${d.period}×${d.factor}`;
    const mode = {
      S1: `${trend}真实翻转，翻多选UP、翻空选DOWN。`,
      F: `${trend}真实翻转后选同向。`,
      P: `${trend}已确认方向，线上UP、线下DOWN。`,
      C: `${trend}方向与1分钟同倍数Supertrend真实翻转一致。`,
      D1: `|Spot－本场Binance开盘价| ÷ [1分钟ATR${d.period} × √(剩余秒数÷60)] ≥1；高于开盘选UP，低于选DOWN。`,
      S3: `距离时间分数≥1，再要求${trend}方向一致。距离分母使用本参数的ATR${d.period}。`,
      S13: "距离时间分数≥1，并且Supertrend真实翻转方向一致。",
      A5: "ln(Spot÷本场Binance开盘价) ÷ (1分钟ATR14÷Spot) ≥1买UP，≤−1买DOWN。",
      A6: "ln(Spot÷本场Binance开盘价) ÷ (1分钟ATR14÷Spot) ≥1.5买UP，≤−1.5买DOWN。",
      A7: "本场最近60秒Spot对数变动 ÷ (1分钟ATR14÷Spot)，达到±1时选择同向。",
    }[d.mode];
    return `${mode || d.mode}${d.emaMinutes ? ` 叠加${d.emaMinutes}分钟EMA20方向过滤，只检查首个可成交机会，不在同场另找更好的EMA时点。` : ""}`;
  }

  function renderDetail(c) {
    const a = (c.accounts || []).find((x) => x.rule === selected && x.sizing === sizing);
    const d = (c.definitions || []).find((x) => x.id === selected);
    $("inventory-detail").hidden = !a || !d;
    if (!a || !d) return;
    $("inventory-detail-title").textContent = `${d.name} · ${sizing === "fixed" ? "固定1U" : "11级倍投"}`;
    const h = d.historical || {}, p = a.position, up = a.byOutcome.UP, down = a.byOutcome.DOWN;
    const events = (c.recentEvents || []).filter((e) => e.accountId === a.id).reverse().slice(0, 12);
    const detail = `<p>${esc(ruleText(d))}</p>
      <p>入场卖一${d.askMin}–${d.askMax}${d.strictCap ? "（严格小于上限）" : "（含上限）"}；剩余${d.maxRemaining}–${d.minRemaining}秒。已收盘指标至少延后${d.lagMs}ms且实际收到后使用。</p>
      <p>断档：${d.gapReset ? "结束未完成轮并回到1U，损失计入断档中断轮" : "保留原加仓档位与轮次损益"}。UP / DOWN共享本账户；账户启用：${stamp(a.startedUs)}。</p>
      <div class="table-scroll"><table class="candidate-table"><tbody>
      <tr><th>收益核对</th><td>赢单重置 ${money(a.completedPnl)} ＋ 断档 ${money(a.gapPnl)} ＋ 失败轮 ${money(a.failurePnl)} ＋ 余额停止 ${money(a.stopPnl)} ＋ 未完成已结算 ${money(a.unfinishedPnl)} ＝ ${money(a.pnl)}</td></tr>
      <tr><th>轮次</th><td>赢单重置${a.completedRounds}轮，其中整轮仍亏${a.negativeWinCycles}轮；断档中断${a.gapRounds}轮；11档失败${a.capLossCycles}轮</td></tr>
      <tr><th>资金 / 费用</th><td>可用 ${num(a.cash)}U · 累计投入 ${num(a.spent)}U · 模拟费 ${num(a.fees, 4)}U · 已结算最大回撤 ${num(a.maxDrawdown)}U</td></tr>
      <tr><th>方向拆分</th><td>UP ${up.wins}胜${up.losses}负 ${money(up.pnl)}；DOWN ${down.wins}胜${down.losses}负 ${money(down.pnl)}</td></tr>
      <tr><th>当前持仓</th><td>${p ? `${esc(p.side)} ${num(p.quantity)}份 · 投入${num(p.cost)}U · VWAP ${num(p.vwap, 4)} · 最坏价${num(p.worstPrice, 4)} · 滑点${num(p.slippage, 4)} · 实际延迟${num(p.actualDelayMs)}ms` : a.pending ? "模拟执行等待中" : "无未结算持仓"}</td></tr>
      <tr><th>历史筛选参考</th><td>${num(h.n, 0)}笔 · 历史净收益${money(h.netPnl)} · 连续段最长连亏${h.maxSegmentLosses} / 跨断档${h.maxLosses}。仅为历史参数筛选，未计入上表新统计。</td></tr>
      </tbody></table></div>
      <p>当前原因：${esc(a.reason)}</p>
      <div class="table-scroll"><table class="candidate-table"><thead><tr><th>北京时间</th><th>最近事件</th><th>方向 / 市场</th><th>数值 / 原因</th></tr></thead><tbody>${events.length ? events.map((e) => `<tr><td>${stamp(e.atUs)}</td><td>${esc(labels[e.type] || e.type)}</td><td>${esc(e.side || "—")}<br>${esc(e.marketId || "—")}</td><td>${e.pnl != null ? money(e.pnl) : e.vwap != null ? `VWAP ${num(e.vwap, 4)} · 滑点${num(e.slippage, 4)}` : esc(e.reason || (e.budget ? `${e.budget}U` : "—"))}</td></tr>`).join("") : '<tr><td colspan="4">暂无本账户最近事件；完整记录保存在独立账本。</td></tr>'}</tbody></table></div>`;
    if (detail !== renderedDetail) { $("inventory-detail-body").innerHTML = detail; renderedDetail = detail; }
  }

  function render(state) {
    latest = state;
    const c = state.candidateInventory || {}, definitions = c.definitions || [], accounts = c.accounts || [];
    const error = c.runtimeError || c.failure;
    $("inventory-error").hidden = !error;
    $("inventory-error").textContent = error || "";
    const feed = state.candidates?.feed || {}, clock = feed.timeSync || {}, indicator = c.indicators || {};
    const statuses = { live: "已连接", warming: "预热中", reconnecting: "重连中", starting: "连接中", synced: "有效", stale: "过期", pending: "等待" };
    $("inventory-health").textContent = !c.enabled ? "新增模块尚未启用" : `${definitions.length}条参数 / ${accounts.length}本独立账户 · Binance ${statuses[feed.status] || "等待行情"} · 多周期指标${statuses[indicator.status] || "等待"} · 校时${statuses[clock.status] || "等待"}${indicator.error ? ` · ${indicator.error}` : ""}`;
    const v = c.coverage || {};
    $("inventory-coverage").textContent = `开始：${stamp(c.firstRecordedUs)} · 已观察${num(v.ticks || 0, 0)}秒 · 双边新鲜盘口${num(v.freshBothBookSeconds || 0, 0)}秒 · 漏秒${num(v.missedSeconds || 0, 0)} · 断档${num(v.gaps || 0, 0)}次 · 最近计算及写盘${num(v.lastTickMs)}ms`;
    const groups = { all: "全部", ...(c.groups || {}) }, groupsKey = JSON.stringify(groups);
    if (groupsKey !== renderedGroups) {
      $("inventory-categories").innerHTML = Object.entries(groups).map(([key, label]) => `<button id="inventory-group-${esc(key)}" type="button" role="tab" aria-controls="inventory-group-panel" aria-selected="${key === group}" tabindex="${key === group ? 0 : -1}" data-group="${esc(key)}">${esc(label)}${key === "all" ? "" : ` · ${definitions.filter((d) => d.group === key).length}`}</button>`).join("");
      $("inventory-group-panel").setAttribute("aria-labelledby", `inventory-group-${group}`);
      renderedGroups = groupsKey;
    }
    const query = $("inventory-search").value.trim().toLowerCase();
    const specs = new Map(definitions.map((d) => [d.id, d]));
    let shown = accounts.filter((a) => a.sizing === sizing && (group === "all" || a.group === group) && `${a.rule} ${a.name}`.toLowerCase().includes(query));
    const order = $("inventory-sort").value;
    if (order === "pnl") shown.sort((a, b) => Number(b.pnl) - Number(a.pnl));
    if (order === "fills") shown.sort((a, b) => b.fills - a.fills);
    if (order === "streak") shown.sort((a, b) => a.maxSegmentLossStreak - b.maxSegmentLossStreak);
    $("inventory-count").textContent = `${groups[group]} · ${sizing === "fixed" ? "固定1U" : "11级倍投"} · ${shown.length}条${shown.some((a) => a.stopped) ? " · 有余额停止账户" : ""}`;
    const rows = shown.map((a) => {
      const d = specs.get(a.rule), p = a.position;
      return `<tr><th><button type="button" class="inventory-rule" data-rule="${esc(a.rule)}">${esc(a.name)}</button><span class="inventory-sub">${esc(a.rule)}${d.classification === "strict" ? "" : d.study === "T086" && d.threshold === 4 && d.horizon === 2 ? " · 条件候选" : ""}<br>卖一${d.askMin}–${d.askMax} · 余${d.maxRemaining}–${d.minRemaining}s</span></th><td>${a.fills}笔<br>${a.wins}胜 / ${a.losses}负</td><td>${a.winRate == null ? "—" : `${num(a.winRate * 100, 1)}%`}</td><td>${money(a.completedPnl)}<br><span class="inventory-sub">${a.completedRounds}轮</span></td><td>${money(a.gapPnl)}</td><td>${money(a.unfinishedPnl)}</td><td>${money(a.pnl)}</td><td>${a.maxSegmentLossStreak} / ${a.maxLossStreak}</td><td>${num(a.nextBudget)}U<br>${num(a.maxBudget)}U</td><td>${a.noFills}</td><td>${a.stopped ? "余额停止" : p ? `持有${esc(p.side)} · ${num(p.cost)}U` : a.pending ? "待执行" : "等待信号"}<span class="inventory-sub">${esc(error ? "模块暂停" : a.reason)}</span></td></tr>`;
    }).join("") || '<tr><td colspan="11">没有匹配账户</td></tr>';
    if (rows !== renderedRows) {
      const focusedRule = $("inventory-rows").contains(document.activeElement) ? document.activeElement.dataset.rule : null;
      $("inventory-rows").innerHTML = rows;
      renderedRows = rows;
      if (focusedRule) [...$("inventory-rows").querySelectorAll("button[data-rule]")].find((b) => b.dataset.rule === focusedRule)?.focus({ preventScroll: true });
    }
    renderDetail(c);
    $("inventory-version").textContent = c.version ? `版本：${c.version} · 指纹：${c.fingerprint}` : "";
  }
  window.renderInventory = render;
  window.inventoryConnectionLost = () => { $("inventory-health").textContent = "页面连接中断，表格为上次收到的状态。"; };
})();
