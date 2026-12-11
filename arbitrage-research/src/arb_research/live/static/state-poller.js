"use strict";

((root) => {
  function createPoller({ url, render, error, fetch: fetcher = root.fetch.bind(root),
    later = root.setTimeout.bind(root), cancel = root.clearTimeout.bind(root),
    hidden = () => root.document?.hidden === true, Controller = root.AbortController,
    timeoutMs = 8000, intervalMs = 1000 }) {
    let active = false, queued = false, stopped = false, timer = null, controller, failures = 0;
    async function refresh() {
      if (stopped) return;
      if (active) { queued = true; return; }
      cancel(timer);
      active = true;
      const requested = url();
      const current = new Controller();
      controller = current;
      let timeout;
      try {
        const expired = new Promise((_, reject) => {
          timeout = later(() => { current.abort(); reject(new Error("页面请求超时，稍后自动重试")); }, timeoutMs);
        });
        const payload = (async () => {
          const response = await fetcher(requested, { cache: "no-store", signal: current.signal });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          return response.json();
        })();
        const state = await Promise.race([payload, expired]);
        failures = 0;
        if (!stopped && requested === url()) render(state);
        else if (!stopped) queued = true;
      } catch (problem) {
        if (!stopped) { failures += 1; error(problem); }
      } finally {
        cancel(timeout);
        active = false;
        if (!stopped) {
          if (queued) { queued = false; timer = later(refresh, 0); }
          else timer = later(refresh, hidden() ? 15000 : Math.min(15000, intervalMs * 2 ** Math.min(failures, 4)));
        }
      }
    }
    function stop() { stopped = true; cancel(timer); controller?.abort(); }
    return { refresh, stop };
  }
  const api = { createPoller };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.MonitorPolling = api;
})(typeof window !== "undefined" ? window : globalThis);
