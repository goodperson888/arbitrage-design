// Run against the same loopback static server as paper_entries.js:
// playwright-cli run-code --filename tests/browser/paper_scroll.js
async page => {
  const origin = new URL(page.url()).origin;
  if (!origin.startsWith('http://127.0.0.1:')) throw Error('Use a loopback static server only');
  const rule = 'T073_A5_NONE', api = `${origin}/api/**`;
  const check = (ok, message) => { if (!ok) throw Error(message); };
  const frame = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  let tick = 0, releaseComparison, releaseChart;
  const comparison = new Promise(resolve => { releaseComparison = resolve; });
  const chart = new Promise(resolve => { releaseChart = resolve; });
  const mock = async route => {
    const {pathname, searchParams} = new URL(route.request().url());
    if (pathname === '/api/state') {
      const source = searchParams.get('source');
      if (source.includes(rule)) await comparison;
      tick++;
      const accounts = Array.from({length:30}, (_, i) => {
        const id = i ? `other-${i}` : rule;
        return {id:`inventory-paper-v1:${id}:martin11`, rule:id, name:id, sizing:'martin11', reason:`更新 #${tick}`};
      });
      return route.fulfill({json:{stateView:{view:searchParams.get('view'), source},
        candidateInventory:{accounts, definitions:accounts.map(a => ({id:a.rule, name:a.name}))}}});
    }
    if (pathname === '/api/paper-analytics') {
      await chart;
      return route.fulfill({json:{meta:{complete:true, overview:true}, metrics:{pnl:2}, curve:[{ts:1000000,pnl:1},{ts:2000000,pnl:2}]}});
    }
    if (pathname === '/api/funnel') return route.fulfill({json:{items:{}, limit:20, enabled:true, labels:['观察']}});
    if (pathname === '/api/paper-entries') return route.fulfill({json:{date:'2026-12-29',items:[],total:0,page:1,totalPages:1}});
    return route.fulfill({json:{meta:{complete:true}}});
  };
  const size = page.viewportSize();
  await page.route(api, mock);
  try {
    await page.setViewportSize({width:1400, height:720});
    await page.goto(`${origin}/#inventory`);
    const button = page.locator(`button[data-rule="${rule}"]`), entries = page.locator('[data-paper-entries]');
    await button.click();
    const readEntries = async () => {
      await entries.evaluate(el => scrollBy(0, el.getBoundingClientRect().top - 50));
      await frame();
    };
    const entryY = () => entries.evaluate(el => Math.round(el.getBoundingClientRect().top));
    const verifyPolling = async () => {
      const goal = tick + 2, start = await page.evaluate(() => scrollY);
      await page.waitForFunction(n => Number(document.querySelector('#inventory-rows')?.textContent.match(/更新 #(\d+)/)?.[1]) >= n, goal, {timeout:5000});
      await frame();
      const end = await page.evaluate(() => scrollY);
      check(Math.abs(end-start) <= 1, `ranking refresh changed scrollY: ${start} → ${end}`);
      check(await button.evaluate(b => b === document.activeElement), 'strategy button lost keyboard focus');
    };
    await readEntries();
    releaseComparison();
    await page.locator('.row-detail > h3').waitFor();
    await frame();
    const afterComparison = await entryY();
    check(Math.abs(afterComparison-50) <= 2, `comparison displaced entries: ${afterComparison}`);
    // Scroll well past the still-loading account. A focused button used to
    // force layout halfway through each ranking refresh, shrinking the table.
    await page.mouse.move(1320, 620);
    await page.mouse.wheel(0, 1100);
    await page.waitForFunction(() => document.querySelector('[data-paper-entries]').getBoundingClientRect().top < -800);
    await verifyPolling();
    await readEntries();
    releaseChart();
    await page.locator('[data-chart-key] canvas').waitFor({state:'attached'});
    await frame();
    const afterChart = await entryY();
    check(Math.abs(afterChart-50) <= 2, `chart displaced entries: ${afterChart}`);
    // Opening the panel without changing focus also exercises patchAround's fallback.
    await entries.evaluate(el => { el.open = true; });
    await entries.locator('[data-count]').filter({hasText:'第 1 /'}).waitFor();
    await page.evaluate(() => scrollTo(0, document.documentElement.scrollHeight));
    await frame();
    await verifyPolling();
    check(await entries.evaluate(el => el.open), 'entries closed during refresh');
    return {tick, afterComparison, afterChart};
  } finally {
    releaseComparison(); releaseChart();
    await page.goto(`${origin}/monitor.css`);
    await page.unroute(api, mock);
    if (size) await page.setViewportSize(size);
  }
}
