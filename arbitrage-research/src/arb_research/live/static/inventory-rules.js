"use strict";

// One read-only rulebook and renderer for inventory details and pair details.
(() => {
  const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  const opened = new Set();
  let book = null, pending = null, error = "", revision = 0;
  const changed = () => window.dispatchEvent(new Event("inventory-rules-updated"));

  function load() {
    if (pending) return pending;
    error = "";
    revision++;
    changed();
    pending = (async () => {
      try {
        let result;
        if (window.AnalysisUI) result = await window.AnalysisUI.readJSON("/api/inventory-rules");
        else {
          const response = await fetch("/api/inventory-rules", { cache: "no-store" });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          result = await response.json();
        }
        if (!result.rules || !result.execution || !result.sizing || !result.fingerprint) throw new Error("说明数据不完整");
        book = result;
      } catch (e) {
        error = e.message;
      } finally {
        pending = null;
        revision++;
        changed();
      }
    })();
    return pending;
  }

  function unavailable(fingerprint) {
    if (!book) return error
      ? `<p class="rules-warning" role="alert">入场说明读取失败：${esc(error)}。<button type="button" class="rules-retry" data-rules-retry>重新读取说明</button></p>`
      : '<p class="candidate-note" role="status">正在读取入场条件说明…</p>';
    if (fingerprint && fingerprint !== book.fingerprint) return '<p class="rules-warning" role="alert">当前账本与程序的规则版本不一致，请使用对应版本核对入场条件。</p>';
    return "";
  }

  function table(rows, caption) {
    return `<table class="candidate-table entry-rule-table"><caption>${esc(caption)}</caption><tbody>${rows.map((r) => `<tr><th scope="row">${esc(r.label)}</th><td>${esc(r.text)}</td></tr>`).join("")}</tbody></table>`;
  }

  function rule(id, fingerprint, label = "") {
    if (!book && !pending && !error) queueMicrotask(() => { if (!book && !pending) load(); });
    const warning = unavailable(fingerprint);
    if (warning) return `<section class="strategy-entry-rules"><h4>${esc(label ? `${label}入场条件` : "本策略入场条件")}</h4>${warning}</section>`;
    const entry = Object.hasOwn(book.rules, id) && book.rules[id];
    if (!entry) return `<p class="rules-warning">策略${esc(id)}暂未提供完整入场说明。</p>`;
    return `<section class="strategy-entry-rules" aria-label="${esc(label || entry.name)}入场条件"><h4>${esc(label ? `${label} · ${entry.name}` : "本策略入场条件")}</h4>${table(entry.rows, "策略专属条件：各项与共同成交规则同时满足才允许下单")}</section>`;
  }

  function shared(sizing, fingerprint, owner) {
    const warning = unavailable(fingerprint);
    if (warning) return ""; // The strategy-specific section already shows the error.
    if (!Object.hasOwn(book.sizing, sizing)) return '<p class="rules-warning">未知下注方式，请核对账户。</p>';
    const key = `${owner}:${sizing}`;
    return `<details class="rules-shared" data-rules-owner="${esc(key)}" ${opened.has(key) ? "open" : ""}><summary data-rules-summary="${esc(key)}">共同成交、退出与资金规则（${sizing === "fixed" ? "固定1U" : "11档倍投"}）</summary>${table([...book.execution, ...book.sizing[sizing]], "共用规则：同一模块供全部候选及组合详情使用")}</details>`;
  }

  document.addEventListener("toggle", (e) => {
    const element = e.target;
    if (!element.isConnected || !element.matches?.("details[data-rules-owner]")) return;
    if (element.open) opened.add(element.dataset.rulesOwner); else opened.delete(element.dataset.rulesOwner);
  }, true);
  document.addEventListener("click", (e) => { if (e.target.closest("[data-rules-retry]")) load(); });
  window.InventoryRules = Object.freeze({ rule, shared, get revision() { return revision; } });
})();
