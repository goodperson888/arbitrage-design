// Offline Chromium regression. Serve src/arb_research/live/static on loopback
// (python -m http.server 8766 --bind 127.0.0.1 --directory src/arb_research/live/static).
// playwright-cli open http://127.0.0.1:8766/monitor.css --browser=chrome
// playwright-cli run-code --filename tests/browser/paper_entries.js
async page => {
  const origin = new URL(page.url()).origin;
  if (!origin.startsWith('http://127.0.0.1:')) throw Error('Use a loopback static server only');
  const check = (ok, message) => { if (!ok) throw Error(message); };
  const rule = 'T073_A5_NONE', queries = [];
  let tick = 0, releaseDetail, releaseEntries;
  const detail = new Promise(resolve => { releaseDetail = resolve; });
  const entries = new Promise(resolve => { releaseEntries = resolve; });
  const mock = async route => {
    const {pathname, searchParams: q} = new URL(route.request().url());
    if (pathname === '/api/funnel') return route.fulfill({json:{items:{}, limit:20, enabled:true, labels:['观察']}});
    if (pathname === '/api/state') {
      const source = q.get('source'), sizing = source.split(':')[2] || 'martin11';
      if (source.includes(rule)) await detail;
      const account = {rule, sizing, name:'A5', id:`inventory-paper-v1:${rule}:${sizing}`, reason:`轮询 #${++tick}`, fills:1};
      return route.fulfill({json:{stateView:{view:q.get('view'), source},
        candidateInventory:{definitions:[{id:rule, name:'A5'}], accounts:[account]}}});
    }
    if (pathname === '/api/paper-entries') {
      queries.push(Object.fromEntries(q));
      if (queries.length === 1) await entries;
      const date = q.get('date') || '2026-12-24', startUs = Date.parse(date+'T09:50:00+08:00')*1000;
      const row = {startUs, marketId:`test:${startUs}`, attempts:[], status:'no_fill', reason:'测试未成交',
        stages:{directions:{UP:1,DOWN:0},firstDirection:{},firstProbe:{},gaps:[[startUs,startUs]]}};
      return route.fulfill({json:{date, items:[row], page:Number(q.get('page')), total:2, totalPages:2}});
    }
    return route.fulfill({json:{meta:{complete:true}}});
  };
  const api = `${origin}/api/**`;
  await page.route(api, mock);
  try {
    await page.goto(`${origin}/#inventory`);
    const button = page.locator(`button[data-rule="${rule}"]`), panel = page.locator('[data-paper-entries]');
    const field = name => panel.locator(`[name=${name}]`);
    const waitTicks = async count => {
      const goal = tick + count;
      await page.waitForFunction(n => Number(document.querySelector('#inventory-rows')?.textContent.match(/轮询 #(\d+)/)?.[1]) >= n, goal, {timeout:6000});
    };
    await button.click();
    await panel.locator(':scope > summary').click();
    await panel.locator('[data-message]').filter({hasText:'正在读取'}).waitFor();
    await field('date').fill('2026-12-22');
    await field('minute').fill('09:52');
    const checkFocus = async (control, release) => {
      await control.focus();
      await control.evaluate(el => {
        window.editor = el; window.blurs = 0;
        el.addEventListener('blur', () => window.blurs++, {once:true});
      });
      release?.();
      await waitTicks(2);
      check(await control.evaluate(el => el === window.editor && el === document.activeElement && !window.blurs), 'editor lost focus');
    };
    await checkFocus(field('minute'), () => { releaseDetail(); releaseEntries(); });
    check(await field('date').inputValue() === '2026-12-22', 'late default date replaced draft');
    check(await panel.locator('[data-message]').innerText().then(s=>s.includes('筛选已修改')), 'unapplied filters not identified');
    // First check the production select without overriding its native style.
    await checkFocus(field('status'));
    // Headless Chrome dismisses platform popups even on a static page. Use its
    // in-page select picker so :open can be asserted across live state polls.
    await page.addStyleTag({content:'[data-paper-entries] select, [data-paper-entries] select::picker(select) { appearance:base-select }'});
    for (const [name, value] of [['status','unfilled'], ['group','book']]) {
      await field(name).click();
      await waitTicks(2);
      check(await field(name).evaluate(el => el.matches(':open') && el.contains(document.activeElement)), `${name} picker closed`);
      await field(name).locator(`option[value="${value}"]`).click();
    }
    check(queries.length === 1, 'state updates reissued the entries query');
    const query = panel.locator('button[type=submit]');
    await query.click();
    await panel.locator('[data-message]:empty').waitFor({state:'attached'});
    const last = queries.at(-1);
    check(last.date === '2026-12-22' && last.minute === '09:52' && last.status === 'unfilled' && last.group === 'book', 'wrong query');
    await panel.locator('.entry-event > summary').click();
    await panel.locator('.entry-event details > summary').click();
    await query.click();
    await waitTicks(2);
    await page.evaluate(() => window.renderInventory({stateView:{source:'inventory',view:'overview'}}));
    check(await panel.locator('.entry-event[open] details[open]').isVisible(), 'folds lost on refresh');
    await panel.locator('[data-move=next]').click();
    await panel.locator('[data-count]').filter({hasText:'第 2 /'}).waitFor();
    await waitTicks(1);
    check(queries.length === 4 && queries.at(-1).page === '2' && await field('group').inputValue() === 'book', 'page or filter lost');
    await page.locator('[name=inventory-sizing][value=fixed]').check();
    await button.click();
    check(await panel.evaluate(el => !el.open && el.dataset.account.endsWith(':fixed')), 'account panel leaked');
    await panel.locator(':scope > summary').click();
    await panel.locator('[data-count]').filter({hasText:'第 1 /'}).waitFor();
    const other = queries.at(-1);
    check(other.account.endsWith(':fixed') && !other.date && !other.minute && other.status === 'recent' && !other.group, 'filters leaked');
    return {ticks:tick, queries:queries.length, accounts:[last.account,other.account]};
  } finally {
    releaseDetail(); releaseEntries();
    await page.goto(`${origin}/monitor.css`);
    await page.unroute(api, mock);
  }
}
