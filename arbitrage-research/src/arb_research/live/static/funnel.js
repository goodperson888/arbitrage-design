(() => {
  'use strict';
  const {esc, money, num, stamp} = window.PaperUI;
  const panel = document.getElementById('panel-funnel');
  const el = key => document.getElementById(`fn-${key}`);
  const steps = {all:'全部版本',survived:'生存通过',sample:'样本达标',passed:'质量通过',
    research:'已有对照',forward:'前向记录',review:'待复核'};
  const pools = {focus:'重点监控',renew:'重新观察池',growing:'积累中',queue:'优先队列',risk:'连亏超限',quality:'质量待改善',
    failed:'失败池',stopped:'资金暂停',error:'待核对',rescue:'挽救池',single:'单组停止',archived:'双组归档',pending:'旧账待核对',recheck:'断档复验',reconsider:'重新入选待复核'};
  let pool='all', page=1, data, requestId=0, timer, initialized=false, saving=false;
  const views=new Map();
  const visible = () => !panel.hidden && !document.hidden;
  const amount = n => `<span class="${n>0?'fn-profit':n<0?'fn-loss':''}">${money(n)}</span>`;
  const percent = (n,total) => total ? `${num(n*100/total,1)}%` : '—';

  async function api(query,body) {
    const options = body ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {};
    const res = await fetch('/api/funnel'+(query?'?'+new URLSearchParams(query):''),
      {...options,cache:'no-store',signal:AbortSignal.timeout(10000)});
    const value = await res.json();
    if (!res.ok) throw Error(value.error || '读取失败');
    return value;
  }
  let focusInfo, focusRequest, focusAt=0, focusDirty=false;
  function syncFocus(info) {
    focusInfo=info;
    focusAt=Date.now();
    document.querySelectorAll('paper-focus').forEach(node=>node.render());
  }
  // One small configuration read shared by all open versions, never a request per list row.
  customElements.define('paper-focus',class extends HTMLElement {
    async connectedCallback() {
      if (Date.now()-focusAt<15000) return this.render();
      if (!this.childElementCount) this.textContent='读取重点监控设置…';
      if (!focusRequest) {
        const previous=focusInfo;
        focusRequest=api({focus:1}).then(info=>{if(previous===focusInfo) syncFocus(info);})
          .finally(()=>{focusRequest=null;});
      }
      try {await focusRequest; this.render();}
      catch(e) {this.textContent=`重点监控暂不可用：${e.message}`; this.signature=null;}
    }
    render() {
      if (!this.isConnected || !focusInfo) return;
      const {items,limit,enabled,labels}=focusInfo, current=items[this.dataset.key];
      const count=Object.keys(items).length;
      const signature=JSON.stringify([current,limit,enabled,count]);
      if (this.signature===signature) return;
      this.signature=signature;
      this.innerHTML=`<label>重点监控 · 11档基准 <select aria-label="重点监控标签">${labels.map(s=>`<option ${s===current?'selected':''}>${esc(s)}</option>`).join('')}</select></label>
        <button type="button" data-pin>${current?'更新标签':'加入重点监控'}</button>
        ${current?'<button type="button" data-unpin>移出重点监控</button>':''}
        <span role="status">${current?`已加入 · ${esc(current)} · `:''}${count}/${limit} · ${enabled?'后台开启':'重点调度暂停'} · 仅研究，不下单</span>`;
      this.onclick=async e=>{
        const b=e.target.closest('button');
        if (!b || b.disabled) return;
        const key=this.dataset.key, focus=b.hasAttribute('data-unpin')?null:this.querySelector('select').value;
        const message=this.querySelector('span');
        this.querySelectorAll('button,select').forEach(x=>x.disabled=true);
        message.textContent='保存中…';
        try {
          const result=await api(null,{key,focus});
          this.signature=null;
          syncFocus(result.focus);
          if (panel.contains(this)) await load(key);
        } catch(err) {message.textContent=err.message;}
        finally {this.querySelectorAll('button,select').forEach(x=>x.disabled=false);}
      };
    }
  });
  function buttons(labels) {
    return Object.entries(labels).map(([id,title])=>`<button data-pool="${id}" aria-pressed="${pool===id}">${title} <b>${data.counts[id]||0}</b></button>`).join('');
  }
  function status(r) {
    if(pool==='recheck'||pool==='reconsider')return esc(r.recheckStatus)+(r.recheck?`<br>${r.recheck.done} / ${r.recheck.total} 块`:'');
    if (r.focus) {
      const progress=r.problem?esc(r.problem):data.active===r.rule?'计算中':r.total?`${r.done} / ${r.total} 块`:'等待调度';
      return `${esc(r.focus)} · ${esc(r.reason)}<br>${r.error?'数据异常，暂缓':!data.focus.enabled?'重点调度暂停':progress}`;
    }
    if (r.review) return '前向待复核';
    if (r.stage!=='ready') return esc(r.reason);
    if (!data.rules.automatic) return '自动研究已暂停';
    if (data.active===r.rule) return '计算中';
    if (r.problem) return esc(r.problem);
    if (r.slot) return `优先位 ${r.slot} · ${r.total?`${r.done} / ${r.total} 块`:'等待调度'}`;
    return r.results ? '已有对照 · 暂不更新' : '等待优先位';
  }
  function row(r,index,count) {
    if(pool==='renew') {
      const w=r.renewal;
      return `<tr><td><button class="fn-title" data-group="${index}" aria-expanded="false">${esc(r.name)}</button></td>
        <td>${esc(w.status)}<br>${w.manual?'手动':'复验通过'} · ${stamp(w.at)}</td><td>${w.n||0} · ${percent(w.wins,w.n)}</td>
        <td>${w.loss??'—'}</td><td>${w.stopped?'已停':(w.step??0)+1}</td><td>${amount(w.completed)}</td><td>${amount(w.pnl)}</td><td>${amount(w.dd)}</td><td>${amount(r.pnl)}</td></tr>`;
    }
    const m=r.motion;
    return `<tr><td><button class="fn-title" data-group="${index}" aria-expanded="false">${esc(r.name)}${count>1?` <small>${count} 个匹配版本</small>`:''}</button></td>
      <td>${status(r)}</td><td>${r.trades} · ${percent(r.wins,r.trades)}</td><td>${r.streak} / ${r.segment}</td>
      <td>${r.level||'—'}</td><td>${amount(r.completed)}</td><td>${amount(r.pnl)}</td><td>${num(r.drawdown)}U</td>
      <td>${m?`${amount(m.pnl)}<br>${m.control} → ${m.filtered} 笔${m.stopped?' · 已停':''}`:'—'}</td></tr>`;
  }
  function render() {
    const d=data;
    if (!initialized) {
      for (const [k,v] of Object.entries(d.rules)) {
        const input=el('rules').elements[k];
        if (input.type==='checkbox') input.checked=v; else input.value=v??'';
      }
      initialized=true;
    }
    const markup=(id,html)=>{if(views.get(id)!==html){views.set(id,html);el(id).innerHTML=html;}};
    markup('steps',buttons(steps));
    markup('pools',buttons(pools));
    syncFocus(d.focus);
    el('focus').hidden=pool!=='focus';
    if (!focusDirty) {
      el('focus-form').elements.enabled.checked=d.focus.enabled;
      el('focus-form').elements.limit.value=d.focus.limit;
    }
    el('focus-count').textContent=`占用 ${Object.keys(d.focus.items).length} / ${d.focus.limit} 个位置`;
    markup('unavailable',d.unavailable.map(key=>`<p>${esc(key)} · 批次不可用，保留设置 <button data-drop="${esc(key)}">移出重点监控</button></p>`).join(''));
    const offset=d.progress?.skipped||0;
    const progress=d.active?`计算 ${d.active}：${d.progress.done-offset} / ${d.progress.target-offset} 块`:d.notice;
    const archive={OverflowError:'研究库容量已满',lowDisk:'磁盘可用不足 1 GiB'}[d.archiveError]||d.archiveError;
    el('status').textContent=[`至少 ${d.rules.minTrades} 笔 · 连亏 ≤ ${d.rules.maxStreak} 次`,
      d.rules.automatic?`自动研究 ${d.rules.slots} 位`:'自动研究已暂停',
      d.focus.enabled?`重点监控 ${Object.keys(d.focus.items).length}/${d.focus.limit}`:'重点监控已暂停',progress,
      d.lastFlush?`最近采样 ${stamp(d.lastFlush)}`:'',archive?`采集暂停：${archive}`:'',
      d.errors.length?`批次异常：${d.errors.join('、')}`:''].filter(Boolean).join('　');
    el('total').textContent=`${steps[pool]||pools[pool]} · ${d.groups} 组`;
    const note={renew:'按重新观察的新样本排序，末列保留原账净额。新场次从 1U 起，满 100 笔仅供复核。间隔循环另见「保留档位 → 历史待复验」。',
      recheck:'仅原候选、新方法 300ms 基准及爆量锥形的历史中断轮。表内是原账，展开看复验；关闭自动研究将暂停派发。',
      reconsider:'原账停止，复验重置组汇总与其一致且保档组未停。需人工核对，不解封、不自动晋级。',rescue:'与失败、风险及质量池重叠。可手动对照或加入重点监控，不重启原账户。',
      focus:'每行一个版本。左侧为原纸上账户，动量列为独立回放。点击名称可改标签、移出或查看连亏。',
      research:'仅表示已有回放结果，含部分进度，不代表动量有效。',
      forward:'独立模拟记录，含已结束观察；不随筛选条件删除。',
      review:'前向样本达到冻结门槛、截至净额为正且未超风险线，仅供复核。'}[pool];
    markup('table',(note?`<p class="candidate-note">${note}</p>`:'')+(d.rows.length?
      `<table class="candidate-table"><thead><tr><th>策略 / 展开</th><th>当前进度</th><th>已结 · 胜率</th><th>${pool==='renew'?'最大连亏':'连亏 / 连续段'}</th><th>${pool==='renew'?'当前档':'最高档'}</th><th>重置净额</th><th>截至净额</th><th>最大回撤</th><th>${pool==='renew'?'原账净额':'5秒动量净额差'}</th></tr></thead>
      <tbody>${d.rows.map((g,i)=>row(g[0],i,g.length)).join('')}</tbody></table>`:
      `<p>${d.counts.all?'当前条件没有匹配版本。':'暂无可用的 11 档账户，请核对纸上策略是否启用。'}</p>`));
    page=d.page;
    el('page').value=page; el('page').max=d.pages;
    el('max').textContent=`共 ${d.pages} 页`;
    el('prev').disabled=page===1; el('next').disabled=page===d.pages;
  }
  async function load(reopen=null) {
    if (!visible()) return;
    const id=++requestId;
    el('message').textContent='';
    el('refresh').disabled=true;
    el('status').textContent='正在读取摘要…';
    try {
      const d=await api({pool,page,q:el('search').value,sort:el('sort').value});
      if (id!==requestId) return;
      data=d;
      render();
      if (reopen) {
        const i=d.rows.findIndex(g=>g.some(r=>r.key===reopen));
        if (i>=0) await expand(panel.querySelector(`[data-group="${i}"]`),reopen);
      }
    } catch (e) {if(id===requestId) el('status').textContent='摘要可能过期：'+e.message;}
    finally {if(id===requestId) el('refresh').disabled=false;}
  }
  function renewal(r) {
    const w=r.renewal;
    if(w) return `<h4>独立重新观察 · ${esc(w.status)}</h4><p>${stamp(w.at)} 后的新场次 · ${w.manual?'手动加入，历史证据不足':'断档复验通过'} · 1U 起投，断档保留档位 · 第 1 次观察</p>
      <p>新样本 ${w.n||0} 笔 · 胜率 ${percent(w.wins,w.n)} · 净收益 ${amount(w.pnl)} · 最大回撤 ${num(w.dd)}U · 最大连亏 ${w.loss??'—'} · ${esc(w.stopped||'未停止')}</p>
      <p>原账停单时间 ${stamp(r.failedAt)} · 新样本采样截至 ${stamp(w.last)} · ${esc(w.problem||'不覆盖原账，不自动进入实盘')}</p>`;
    if(r.canRenew) return `<p>历史断档证据待核对。可从下一场另起 1U 保档观察，限一次，不覆盖旧失败。</p><button data-renew ${data.rules.automatic?'':'disabled'}>加入重新观察池</button>`;
    return '';
  }
  function observation(r) {
    const w=r.watch, f=r.forward;
    if (w) {
      const comparison=(f.paths||[]).map(p=>`<p>${esc(p.name)} · ${p.wins} 胜 / ${p.n} 已结 · ${amount(p.pnl)} · 回撤 ${num(p.dd)}U · 最大连亏 ${p.loss} ${esc(p.stopped||'')}</p>`).join('');
      return `<h4>前向观察 · ${esc(w.name)}</h4><p>冻结于 ${stamp(w.at)}，从下一场独立起算。最低 ${w.minimum} 笔，连亏 ≤ ${w.maxStreak}，回撤上限 ${w.maxDrawdown??'不限'}。</p>
        ${comparison || '<p>等待冻结后的新场次及调度。</p>'}<p>${esc(f.message||'')}${f.total?` · 进度 ${f.done-(f.skipped||0)}/${f.total-(f.skipped||0)} 块`:''}</p>
        ${w.ended?`结束于 ${stamp(w.ended)}`:`<button data-end="${esc(w.id)}">结束观察并保留记录</button>`}`;
    }
    if (r.stage!=='ready') return '';
    const l=r.lab;
    if (!l?.paths.length || l.message || l.total-l.done>2) return '<p>回放追至最新且有已结样本后，可冻结一个方案做前向观察。</p>';
    const opts=l.paths.map((p,i)=>p.n&&!p.stopped?`<option value="${i}">${esc(p.name)} · ${p.n} 笔 · ${money(p.pnl)}</option>`:'').join('');
    return opts?`<p>每个版本限一次。冻结后从下一场重新模拟，最多同时观察 5 条，不会真实下单。</p>
      <label>前向方案 <select data-plan>${opts}</select></label> <button data-freeze ${data.rules.automatic?'':'disabled'}>冻结并开始观察</button>`:'<p>暂无已结且未停止的方案。</p>';
  }
  async function expand(button,selected) {
    const current=panel.querySelector('.fn-open');
    const wasOpen=button.getAttribute('aria-expanded')==='true';
    current?.remove();
    panel.querySelector('.fn-title[aria-expanded=true]')?.setAttribute('aria-expanded','false');
    if (wasOpen && !selected) return;
    button.setAttribute('aria-expanded','true');
    const group=data.rows[Number(button.dataset.group)];
    const key=selected||group[0].key;
    const tr=document.createElement('tr');
    tr.className='fn-open';
    views.delete('table');
    tr.innerHTML='<td colspan="9"><div class="fn-details" role="status">读取该版本…</div></td>';
    button.closest('tr').after(tr);
    const box=tr.querySelector('div');
    box.dataset.key=key;
    try {
      const r=await api({detail:key});
      if (!box.isConnected) return;
      const byName=new Map((r.lab?.paths||[]).map(p=>[p.name,p]));
      const before=byName.get('5秒 · 仅剔除缺测'), after=byName.get('5秒正向 · 第1档起');
      const switches=group.length<2?'':group.map((v,i)=>`<button data-version="${i}" aria-pressed="${v.key===key}">${esc(v.name.split(' · ').slice(0,2).join(' · '))}</button>`).join('');
      box.innerHTML=`${switches}<h4>${esc(r.name)} · ${esc(r.rule)}</h4><p>${esc(r.reason)} · ${stamp(r.started)} 起 ${num(r.days)} 天 · ${r.trades} 笔已结 · 胜率 ${percent(r.wins,r.trades)}</p>
        <p>重置 ${r.rounds} 轮 ${amount(r.completed)}（赢后整轮仍亏 ${r.negative} 次） · 截至 ${amount(r.pnl)} · 每百笔 ${amount(r.per100)} · 日均 ${amount(r.daily)}</p>
        <p>回撤 ${num(r.drawdown)}U · 最大连亏 ${r.streak} / 连续段 ${r.segment} · 打穿 ${r.broken} 次 · 断档轮 ${r.gaps} · 最高成交档 ${r.level||'—'} · 8档以上成交 ${r.high??'未记录'} · 未成交率 ${percent(r.noFills,r.fills+r.noFills)}</p>
        ${before&&after?`<p>5秒动量对照 · 已结 ${before.n} → ${after.n} 笔 · 净额 ${amount(before.pnl)} → ${amount(after.pnl)} · 回撤 ${num(before.dd)} → ${num(after.dd)}U · 最大连亏 ${before.loss} → ${after.loss}</p>`:''}
        ${r.recheckStatus?`<p>历史断档复验 · ${esc(r.recheckStatus)} ${r.recheck?`${stamp(r.recheck.first)} 至 ${stamp(r.recheck.last)} · ${r.recheck.done} / ${r.recheck.total} 块`:''}</p>`:''}
        ${(r.recheck?.paths||[]).map((p,i)=>`<p>${i?'保留档位':'重置至 1U'} · 已结 ${p.wins+p.losses} 笔 · ${amount(+p.pnl)} · 回撤 ${num(+p.maxDrawdown)}U · 最大连亏 ${p.maxLossStreak} · ${esc(p.stopReason||'未停止')}</p>`).join('')}
        ${renewal(r)}${r.supported?window.LadderLab.mount(r.source,r.rule,r.key)+observation(r):''}`;
    } catch (e) { box.textContent=e.message; }
  }
  async function save(body) {
    if (saving) return;
    saving=true;
    el('message').textContent='保存中…';
    try {
      const result=await api(null,body);
      syncFocus(result.focus);
      if(body.focusSettings) focusDirty=false;
      if(body.rules) { page=1; initialized=false; el('config').open=false; }
      await load(body.key);
    } catch (e) { el('message').textContent=e.message; }
    finally {saving=false;}
  }
  panel.addEventListener('click',e=>{
    const b=e.target.closest('button');
    if (!b) return;
    const {pool:chosen,group,version,end}=b.dataset;
    if (b.dataset.drop) save({key:b.dataset.drop,focus:null});
    if (chosen) {pool=chosen;page=1;load();}
    if (group!=null) expand(b);
    if (version!=null) {
      const title=panel.querySelector('.fn-title[aria-expanded=true]');
      expand(title,data.rows[title.dataset.group][version].key);
    }
    const box=b.closest('.fn-details');
    if(b.hasAttribute('data-renew') && confirm('从下一场独立观察一次，保留原失败记录，确认加入？')) save({key:box.dataset.key,renew:true});
    if (b.hasAttribute('data-freeze') && confirm('每个版本限冻结一次，确认使用所选方案独立观察？'))
      save({key:box.dataset.key,freeze:Number(box.querySelector('[data-plan]').value)});
    if (end && confirm('结束后不再更新，本次记录保留且不可重开。确认结束？')) save({key:box.dataset.key,end});
  });
  el('focus-form').oninput=()=>{focusDirty=true;};
  el('focus-form').onsubmit=async e=>{
    e.preventDefault();
    const form=e.target, button=form.querySelector('button');
    button.disabled=true;
    try {await save({focusSettings:{enabled:form.elements.enabled.checked,limit:Number(form.elements.limit.value)}});}
    finally {button.disabled=false;}
  };
  el('rules').addEventListener('submit',e=>{
    e.preventDefault();
    if (!initialized) return;
    const rules={};
    for (const k of Object.keys(data.rules)) {
      const input=e.target.elements[k];
      rules[k]=input.type==='checkbox'?input.checked:input.value===''?null:Number(input.value);
    }
    save({rules});
  });
  el('search').oninput=()=>{clearTimeout(timer);timer=setTimeout(()=>{page=1;load();},300);};
  el('sort').onchange=()=>{page=1;load();};
  el('prev').onclick=()=>{page--;load();};
  el('next').onclick=()=>{page++;load();};
  el('pages').onsubmit=e=>{e.preventDefault();page=Number(el('page').value);load();};
  el('refresh').onclick=()=>load(panel.querySelector('.fn-details')?.dataset.key);
  const resume=()=>{if (visible()&&!panel.querySelector('.fn-open')) load();};
  window.addEventListener('monitor-tab-change',resume);
  document.addEventListener('visibilitychange',resume);
  setInterval(()=>{if (!panel.contains(document.activeElement) && !panel.querySelector('button:hover') && !el('refresh').disabled) resume();},20000);
  resume();
})();
