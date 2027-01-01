(() => {
  const $ = id => document.getElementById(id);
  const form = $('sf-form'), body = $('sf-rows'), panel = $('panel-strategy-families');
  if (!form) return;
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
  const count = v => v.toLocaleString('zh-CN');
  const money = n => `${Number(n).toFixed(2)} U`;
  const date = us => new Date(us / 1000).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai', hour12:false});
  const label = a => `${a.minutes} 分钟 · 偏移 ${a.offset} 分钟 · ${a.word}`;
  const url = params => `/api/strategy-families?${new URLSearchParams(params)}`;
  let page = 1, timer, request, params, active = false;

  async function get(args, signal) {
    const response = await fetch(url(args), {cache:'no-store',signal});
    const data = await response.json();
    if (!response.ok || !data.ready) throw new Error(data.error || data.message || 'T123 账本不可用');
    return data;
  }
  function pager(data, target, unit) {
    const {pages, page:p, total} = data;
    return `<div class="research-pagination" data-pager="${target}">
      <button type="button" data-page="${p-1}" ${p===1?'disabled':''}>上一页</button>
      <span>第 ${p} / ${pages} 页 · 共 ${count(total)} ${unit}</span>
      <button type="button" data-page="${p+1}" ${p===pages?'disabled':''}>下一页</button>
      <label>跳至<input type="number" min="1" max="${pages}" value="${p}"></label><button type="button" data-page="jump">跳转</button></div>`;
  }
  function metrics(a) {
    return `<td>${a.n}</td><td>${a.n ? a.wr.toFixed(1)+'%' : '—'}</td>
      <td class="${a.net>0?'research-positive':a.net<0?'research-negative':''}">${a.n?money(a.net):'—'}
      <span class="inventory-sub">${a.n?a.roi.toFixed(2)+'%':'暂无结算'}</span></td>
      <td>${a.n?money(a.dd):'—'}<span class="inventory-sub">${a.stopped || (a.n?'最多 '+a.longest+' 连亏':'等待信号')}</span></td>`;
  }
  function render(d) {
    page = d.page;
    if ($('sf-interval').options.length === 1) {
      for (const n of d.intervals) $('sf-interval').add(new Option(`${n} 分钟`,n));
    }
    $('sf-status').textContent = `北京时间 · 启用 ${date(d.started)} · 最近采样 ${d.anchor ? date(d.last) : '等待首局'} · ${count(d.total)} 个策略族 · ${count(d.matched)} 个匹配子项 · ${count(d.settled)} 个有结算`;
    const by = {winrate:'胜率最高',drawdown:'回撤最低'}[params.sort] || '净收益最高';
    $('sf-summary').textContent = `族内取${by}的已结算子项展示整行指标。金额单位 U，收益率按初始本金 2,047 U 计算。保档对照从 ${date(d.keepSince)} 开始，之前的断档不追补。${params.funds==='keep'?(params.pair==='pending'?'仅显示旧停单后的独立新样本，非历史复算。':'旧停单的新样本不参加保档排名，选择「历史待复验」单独查看。'):''}`;
    body.innerHTML = d.rows.map(g => `<tr data-family-row="${g.id}">
      <th scope="row"><button type="button" class="strategy-family-open" data-family="${g.id}" aria-expanded="false">${esc(g.name)}</button>
      <span class="inventory-sub">${g.settled ? label(g.best) : '暂无已结算子项'}</span></th>
      <td>${count(g.settled)} / ${count(g.count)}</td>${metrics(g.best)}
      <td><button class="quality-button" data-family="${g.id}" aria-expanded="false">展开子项</button></td></tr>`).join('') || '<tr><td colspan="7">没有同时满足条件的子项</td></tr>';
    $('sf-pagination').innerHTML = pager(d,'main','个策略族');
  }
  async function load(p=1) {
    clearTimeout(timer);
    if (panel.closest('[hidden]') || !form.reportValidity()) return;
    request?.abort();
    ClockDetail.close(body);
    request = new AbortController();
    const fixed=form.elements.track.value.startsWith('fixed');
    form.elements.funds.disabled=form.elements.pair.disabled=fixed;
    params = Object.fromEntries(new FormData(form));
    $('sf-status').textContent = '正在筛选 T123 子项…';
    body.inert = true;
    panel.setAttribute('aria-busy','true');
    const current = request;
    try {
      const d = await get({...params,page:p},current.signal);
      if (current === request) render(d);
    } catch (e) {
      if (current !== request) return;
      $('sf-status').textContent = e.message;
      for (const node of [body,$('sf-pagination'),$('sf-summary')]) node.replaceChildren();
    } finally {
      if (current === request) {panel.removeAttribute('aria-busy'); body.inert = false;}
    }
  }
  function guide(d) {
    const {spec:s,account:a} = d;
    const advance = ['按计划时隙推进，跳过的局也计入','仅成交后推进，未成交保持原位',params.funds==='keep'?'亏损后推进，赢后回首位，断档保留档位':'亏损后推进，赢或断档后回首位'][s.mode];
    const pair=d.pair ? [d.pair.keep,d.pair.reset].map((x,i)=>`<span>${i?'断档重置':'保留档位'} · 已结 ${x.n} 笔 · 净收益 ${money(x.net)} · 最大回撤 ${money(x.dd)} · 最长连亏 ${x.longest} · ${x.stopped||'第 '+(x.step+1)+' 档'}</span>`).join(''):'';
    return `<div class="sf-detail-guide"><strong>${esc(s.name)} · ${label(a)}</strong>
      ${d.pair?.fresh?`<strong>历史待复验 · ${d.pair.keep.observation} · 原账仍停止，保档组从 ${date(d.pair.since)} 后的新场次另起 1U；两组起点不同，不能直接比较收益。</strong>`:''}${pair}
      <details><summary>开仓规则和导出说明</summary>
      <span>${advance}。北京时间每 ${s.minutes} 分钟参与，偏移 ${s.offset} 分钟。${s.ref?'顺反分别表示跟随或反买对应参考方向。':''}</span>
      <span>余时 &gt; 60 秒，全部成交价 &lt; 0.50，盘口 ≤ 2 秒。${s.delayMs}ms 后复核整单深度，含费预算，不足跳过。Poly 官方结果且收盘满 60 秒后结算。</span>
      <span>${s.sizing==='fixed'?'固定 1 U':'1 U 起，输后翻倍，赢后重置，11 连亏停止'} · 胜 ${a.wins} / 负 ${a.n-a.wins} · 当前连续亏损 ${a.across} · ${a.stopped || (s.sizing==='fixed'?'固定金额':'结算后第 '+(a.step+1)+' 档')}</span>
      <span>导出仅含本子项纸上规则，不含资金记录，不可直接用于 V2 实盘。</span></details></div>`;
  }
  function variants(d) {
    return `<div class="sf-detail-heading"><strong>匹配子项 · ${count(d.total)}</strong><span>各自独立记账 · 北京时间</span></div>
      <table class="candidate-table"><thead><tr><th>实际方向 / 间隔 / 偏移</th><th>笔数</th><th>胜率</th><th>净收益 / 收益率</th><th>回撤 / 连亏</th><th>查看与导出</th></tr></thead><tbody>
      ${d.rows.map(a=>`<tr><th scope="row">${esc(a.name)}<span class="inventory-sub">${label(a)}</span></th>${metrics(a)}
      <td><button class="quality-button" data-account="${a.id}" aria-expanded="false">详情</button>
      <a href="${esc(url({id:a.id,track:params.track,funds:params.funds||'reset',export:1}))}" download>导出规则</a></td></tr>`).join('')}</tbody></table>${pager(d,'family','个子项')}`;
  }
  async function expand(tr, id, type, p) {
    let detail = tr.nextElementSibling;
    const opened = detail?.classList.contains('sf-detail-row');
    if (opened) ClockDetail.close(detail);
    tr.querySelectorAll('button').forEach(b=>b.setAttribute('aria-expanded', String(!opened || !!p)));
    if (type==='family') tr.lastElementChild.firstElementChild.textContent = opened&&!p?'展开子项':'收起子项';
    if (opened && !p) {detail.remove(); return;}
    if (!opened) {
      detail = document.createElement('tr'); detail.className = 'sf-detail-row'; tr.after(detail);
    }
    const target = document.createElement('div'); target.className = 'sf-detail-inline';
    target.textContent = '读取中…';
    detail.replaceChildren();
    const td = detail.insertCell(); td.colSpan = tr.cells.length; td.append(target);
    try {
      if (type==='family') {
        const d = await get({...params,family:id,page:p||1},request.signal);
        if (target.isConnected) target.innerHTML = variants(d);
      } else {
        const args={id,track:params.track,funds:params.funds||'reset'};
        await ClockDetail.open(target,args,get,guide);
      }
    } catch (e) {target.textContent = e.message;}
  }
  panel.addEventListener('click', event => {
    const b = event.target.closest('button'); if (!b) return;
    if (b.id==='sf-refresh') return load(page);
    if (b.dataset.family) return expand(b.closest('tr'), b.dataset.family, 'family');
    if (b.dataset.account) return expand(b.closest('tr'), b.dataset.account, 'history');
    if (!b.dataset.page) return;
    const nav = b.closest('[data-pager]'), input = nav.querySelector('input');
    const p = b.dataset.page==='jump'?Number(input.value):Number(b.dataset.page);
    if (!Number.isInteger(p) || p<1 || p>Number(input.max)) return;
    if (nav.dataset.pager==='main') return load(p);
    const tr = nav.closest('tr.sf-detail-row').previousElementSibling;
    expand(tr,tr.dataset.familyRow || tr.querySelector('[data-account]').dataset.account,nav.dataset.pager,p);
  });
  form.addEventListener('input',()=>{clearTimeout(timer); timer=setTimeout(()=>load(),300);});
  form.addEventListener('reset',()=>setTimeout(()=>load(),0));
  form.addEventListener('submit',e=>{e.preventDefault();load();});
  function onTab() {
    const visible = !panel.closest('[hidden]');
    if (visible && !active) load(page);
    if (!visible && active) ClockDetail.close(body);
    active = visible;
  }
  window.addEventListener('monitor-tab-change',onTab);
  // Don't collapse a user's open detail or change the page under their cursor.
  setInterval(() => {
    if (active && !document.hidden && !panel.hasAttribute('aria-busy') &&
        !body.querySelector('.sf-detail-row') && !panel.contains(document.activeElement)) load(page);
  }, 60000);
  onTab();
})();
