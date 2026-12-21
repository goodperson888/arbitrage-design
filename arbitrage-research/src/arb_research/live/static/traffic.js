"use strict";

(() => {
  const $ = id => document.getElementById(id);
  const panel = $("traffic-diagnostics");
  if (!panel) return;
  const status = $("traffic-status");
  const number = (value, digits) => value.toLocaleString("zh-CN", { maximumFractionDigits: digits });
  const escapeHtml = text => String(text).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  const tasks = { paper: "纸上交易", "5m": "5 分钟验证", "15m": "15 分钟验证", gate: "Gate 监控" };
  const labels = {
    POLYMARKET_CLOB: "Polymarket 盘口", EXECUTION: "Polymarket 执行参数", GAMMA: "Polymarket 市场与结算",
    POLYMARKET_RTDS: "Polymarket 参考价", BINANCE: "币安现货", BINANCE_FUTURES: "币安合约",
    KLINES: "币安 K 线预热", HYPERLIQUID: "Hyperliquid", DERIBIT: "Deribit", GATE: "Gate（估算）",
  };
  const bytes = value => {
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (value >= 1000 && i < units.length - 1) { value /= 1000; i++; }
    return `${number(value, 2)} ${units[i]}`;
  };
  const elapsed = seconds => seconds >= 3600 ? `${number(seconds / 3600, 1)} 小时`
    : seconds >= 60 ? `${number(seconds / 60, 1)} 分钟` : `${Math.floor(seconds)} 秒`;

  let hasResults = false;
  function renderTraffic({ rows, workers, shared, restoring }) {
    if (!Array.isArray(rows) || !Array.isArray(workers)) throw new Error("统计数据格式不匹配");
    if (restoring || !rows.length) {
      hasResults = false;
      for (const id of ["traffic-minute", "traffic-hour", "traffic-total"]) $(id).textContent = "—";
      $("traffic-rows").innerHTML = "";
      status.textContent = restoring ? "正在恢复账户，完成后会自动读取流量，无需刷新。"
        : "已连接，等待第一批行情流量统计，每 5 秒自动更新。";
      return;
    }
    const paired = workers.includes("5m") && workers.includes("15m");
    const common = paired ? "5 + 15 分钟共用" : "跨市场验证";
    const mode = paired ? (shared ? "两套验证共用行情，重复来源只计一次" : "两套验证独立采集")
      : workers.length ? `另有${workers.map(key => tasks[key]).join("、")}上报` : "仅收到纸上交易进程的统计";
    const recent = rows.reduce((sum, item) => sum + item.recent, 0);
    const total = rows.reduce((sum, item) => sum + item.total, 0);
    $("traffic-minute").textContent = bytes(recent);
    $("traffic-hour").textContent = rows.length && rows.every(item => item.seconds >= 60)
      ? bytes(recent * 60) : "采样未满 1 分钟";
    $("traffic-total").textContent = bytes(total);
    status.textContent = `${mode} · 按近 60 秒下载量排序 · 更新于 ${new Date().toLocaleTimeString("zh-CN", {hour12: false})}`;
    $("traffic-rows").innerHTML = rows.map(row => {
      const share = recent ? 100 * row.recent / recent : 0;
      const ratio = share > 0 && share < 1 ? "&lt;1" : Math.round(share);
      const scope = row.scope === "shared" ? common : tasks[row.scope];
      return `<tr><th scope="row">${escapeHtml(labels[row.source] || row.source)}</th>
        <td>${escapeHtml(scope)}</td><td>${bytes(row.recent)} <span>${ratio}%</span></td>
        <td>${bytes(row.total)}</td><td>${elapsed(row.seconds)}</td></tr>`;
    }).join("");
    hasResults = true;
  }
  let poller;
  function update() {
    poller?.stop();
    if (!panel.open || document.hidden) return;
    if (!window.MonitorPolling?.createPoller) {
      status.textContent = "流量刷新组件未加载，请按 Ctrl + F5 强制刷新。";
      return;
    }
    if (!hasResults) status.textContent = "正在读取本次运行的行情下载量…";
    poller = window.MonitorPolling.createPoller({
      url: () => "/api/traffic", intervalMs: 5000, render: renderTraffic,
      error(problem) {
        status.textContent = `流量读取失败（${problem.message}），${hasResults ? "保留上次结果，" : ""}正在自动重试。`;
      },
    });
    poller.refresh();
  }
  panel.addEventListener("toggle", update);
  document.addEventListener("visibilitychange", update);
  window.addEventListener("pagehide", () => poller?.stop());
  window.addEventListener("pageshow", event => { if (event.persisted) update(); });
  if (panel.open) update();
})();
