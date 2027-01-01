'use strict';
// Import uses the selected file as an opaque body. Never upload to a non-loopback host.
((root) => {
  const base = '/api/live-comparison/clients';
  const {esc, stamp} = root.PaperUI || (typeof require === 'function' ? require('./paper-ui.js') : {});
  const sizing = name => ({fixed:'固定金额', martin11:'11级倍投'})[name] || name;
  const short = id => (id || '').slice(0,8);
  function instanceLabel(i) {
    const source = {inventory:'原81', 't121-v1':'T121 爆量与锥形'}[i.source] || i.source;
    return `${i.strategyId} · ${sizing(i.sizing)} · ${source} · ${short(i.instanceId)}${i.warning ? '（无法核实）' : ''}`;
  }
  function details(data) {
    const o = data.offline;
    if (!o) return '';
    const d = data.differences, inst = data.instances[0], totals = data.summary;
    const money = n => n == null ? '—' : `${esc(Number(n).toLocaleString('zh-CN',{maximumFractionDigits:6}))} U`;
    const ranges = o.spans.map(s => `${stamp(s.fromUs)} 至 ${stamp(s.toUs)}`).map(esc);
    const list = ranges.length > 3 ? `<details><summary>查看 ${ranges.length} 段覆盖时间</summary>${ranges.join('<br>')}</details>` : ranges.join('；');
    const grid = cards => `<dl class="paper-summary lc-summary">${cards.map(([name,value])=>`<div><dt>${esc(name)}</dt><dd>${esc(String(value ?? '—'))}</dd></div>`).join('')}</dl>`;
    const cards = [['客户订单',d.liveOrders],['同场同方向配对',d.paired],['仅客户记录',d.liveAlone],['仅纸上记录',d.paperAlone],
      ['双方均已成交',d.bothFilled],['可比成交均价不同',d.differentPrice],['配对后仅一侧成交',d.execution],['预算、档位或初始资金不同',d.funds]];
    const scope = [data.filters?.from || data.filters?.to ? `${data.filters.from || '起始'} 至 ${data.filters.to || '结束'}` : '全部导入时段',
      root.LiveComparison?.statusLabels?.[data.filters?.status] || '全部状态'].join(' · ');
    const candle = o.candle;
    let issue = o.warning;
    if (!issue && candle && !candle.available) issue = '未能读取并核实本机 T121 账本。下列仅为客户记录，可先导出，不能判定纸上漏单。';
    if (!issue && data.total === 0) issue = '当前没有对照记录。请核对日期、状态及导出时段。';
    if (!issue && candle?.overlap === false) issue = '客户时段与本机 T121 账本没有交集，请在有同期纸上记录的电脑核对。';
    if (!issue && !data.filters?.status && d.liveOrders && !d.paired && !d.oppositeMarkets) issue = '未找到同场同方向的纸上订单。请核对这台电脑的账本、覆盖时间和下方说明。';
    const stages = [['同秒方向一致',d.same],['同秒方向相反',d.opposite],['纸上方向未达或被拦',d.blocked],['当秒证据不足',d.missing]];
    return `<h3>差异概览 · ${esc(o.alias || '未命名客户')} · ${esc(instanceLabel(inst))}</h3>
      <p>当前筛选：${esc(scope)} · ${esc(String(data.total ?? 0))} 条。导出不限当前页，最多 288 条。</p>
      ${issue ? `<p class="lc-caution">${esc(issue)}</p>` : ''}
      ${root.ComparisonMarkets?.markup(data.marketAnalysis) || ''}
      <h3>逐单记录（按行计数）</h3>
      ${grid(cards)}
      ${d.liveOrders ? `<p>客户订单：成交或部分成交 ${d.liveFilled} 笔，未成交或拒绝 ${d.liveUnfilled} 笔，未确认或证据冲突 ${d.liveUnclear} 笔。</p>` : ''}
      ${d.localUnsent ? `<p>另有本地拦截 ${esc(String(d.localUnsent))} 条，未发送。保留逐条记录，不计入客户订单或平台零成交。</p>` : ''}
      ${d.principalOrders ? `<p class="lc-caution">客户有 ${d.principalOrders} 笔按本金下单，纸上按含费预算。即使金额相同，实际占用也可能不同。</p>` : ''}
      ${d.oppositeMarkets ? `<p class="lc-caution">同场订单方向相反 ${esc(String(d.oppositeMarkets))} 场，分列两侧，不计入配对收益。</p>` : ''}
      <p>可比已结算 ${totals.settledComparable ?? 0} 对，净收益差（客户 − 纸上）${money(totals.pnlDelta)}。独立运行的候选配对，不是纯滑点；单侧记录不等于另一侧没触发。</p>
      <p>客户已结算 ${totals.liveSettledTotal} 笔，净收益 ${money(totals.liveAllSettledPnl)}；纸上已结算 ${totals.paperSettledTotal} 笔，净收益 ${money(totals.paperAllSettledPnl)}。单侧合计分开显示，不是可比收益差。</p>
      ${candle?.available ? `<p>T121 纸上账本起止 ${esc(stamp(candle.startedUs))} 至 ${esc(stamp(candle.lastTickUs))}（不代表连续采样）。按订单核对，历史逐秒盘口不完整。</p>` : ''}
      <details data-fold="lc-client-coverage"><summary>查看覆盖时间、资金口径${candle ? '' : '和同秒统计'}</summary>
      ${candle?.unattributedIssues ? `<p>另有 ${candle.unattributedIssues} 条纸上异常无法核对发生场次，未用于逐笔归因。</p>` : ''}
      <p>V2 ${esc(o.version)} · 最近导出 ${esc(stamp(o.exportedAtUs))} · 批次指纹 ${esc(short(inst.fingerprint) || '缺失')} · 最近配置基础金额 ${esc(o.baseAmount ?? '—')} U，${esc(({principal:'本金',total:'含费'})[o.amountMode] || '口径不明')}。金额差异按每笔记录计算。</p>
      <div>文件覆盖（北京时间，不含结束时刻）：${list}</div>
      ${candle ? '' : `${grid(stages)}<p>仅核对筛选结果中最近 ${d.checked} / ${d.liveDecisions} 条实盘决策的纸上当秒阶段，最多 288 条。方向一致不代表可以成交。</p>`}</details>`;
  }
  function mount(get, change) {
    const customer = get('lc-customer'), instance = get('lc-customer-instance'), alias = get('lc-alias');
    const form = get('lc-client-import'), message = get('lc-client-message'), file = get('lc-client-file');
    if (!customer || !form) return;
    let clients = [], loaded = false, busy = false;
    const current = () => clients.find(c => c.clientId === customer.value);
    function select(iid) {
      const client = current();
      instance.innerHTML = (client?.instances || []).map(i=>`<option value="${esc(i.instanceId)}">${esc(instanceLabel(i))}</option>`).join('');
      if (iid && client?.instances.some(i=>i.instanceId === iid)) instance.value = iid;
      alias.value = client?.alias || '';
      get('lc-client-options').hidden = !client;
      get('lc-machine').hidden = Boolean(client);
      get('lc-local-filter').hidden = Boolean(client);
      get('lc-client-hint').hidden = !client;
      get('lc-local-hint').hidden = Boolean(client);
      change();
    }
    function options(selected) {
      customer.innerHTML = '<option value="">本机 V2 关联</option>' + clients.map(c=>`<option value="${esc(c.clientId)}">${esc(c.alias || '未命名客户')} · ${esc(short(c.clientId))} · ${c.instances.length} 个实例</option>`).join('');
      customer.value = selected || '';
    }
    async function request(suffix='', opts={}) {
      if (!['localhost','127.0.0.1','[::1]'].includes(root.location.hostname)) throw new Error('请在纸上运行机本机打开');
      const response = await root.fetch(base+suffix,{credentials:'same-origin',cache:'no-store',...opts});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || '读取失败');
      return result;
    }
    async function run(task) {
      if (busy) return;
      busy = true;
      const controls = [file,customer,instance,alias,get('lc-import-save'),get('lc-rename'),get('lc-client-refresh')];
      controls.forEach(n=>n.disabled=true);
      try { await task(); } catch(e) { message.textContent = `操作未完成：${e.message}。可以重新选择文件或刷新客户列表。`; }
      finally { busy=false; controls.forEach(n=>n.disabled=false); }
    }
    async function load(force=false) {
      if (loaded && !force) return;
      await run(async()=>{
        const selected=customer.value, iid=instance.value;
        clients = (await request()).clients;
        loaded = true; options(selected);
        if (force) { message.textContent=`已读取 ${clients.length} 台客户设备。`; select(iid); }
      });
    }
    customer.addEventListener('change',()=>{message.textContent=''; select();});
    instance.addEventListener('change',change);
    get('lc-client-refresh').addEventListener('click',()=>void load(true));
    get('lc-rename').addEventListener('click',()=>void run(async()=>{
      const client=current();
      if (!client) return;
      await request('/alias',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({clientId:client.clientId,alias:alias.value})});
      client.alias=alias.value.trim(); options(client.clientId); message.textContent='已保存客户别名。';
      change();
    }));
    form.addEventListener('submit',e=>{
      e.preventDefault();
      const item=file.files?.[0];
      if (!item || !/\.comparison\.json$/i.test(item.name) || !item.size || item.size>16*1024*1024) {
        message.textContent='请选择不超过 16 MiB 的 .comparison.json 文件。旧 entryHistory 请使用临时回放。'; return;
      }
      const label=get('lc-new-alias');
      void run(async()=>{
        message.textContent='正在核对身份、覆盖范围与重复记录…';
        const saved=await request('/import',{method:'POST',headers:{'Content-Type':'application/json','X-Client-Alias':encodeURIComponent(label.value.trim())},body:item});
        clients=(await request()).clients; loaded=true;
        const prev=customer.value === saved.clientId ? instance.value : '';
        options(saved.clientId); select(prev || saved.instanceId);
        file.value=''; label.value='';
        message.textContent=`${saved.duplicate?'重复包，已去重':'已保存'} · 文件含 ${saved.instances} 个实例 · 订单记录（含本地拦截）新增 ${saved.added}，更新 ${saved.updated}，未重复计入 ${saved.unchanged}。${saved.omitted?`另有 ${saved.omitted} 条未采信。`:''}`;
      });
    });
    return {load, selected:()=>customer.value ? {clientId:customer.value,instanceId:instance.value} : null};
  }
  const api={mount,details,instanceLabel};
  root.ComparisonClients=api;
  if (typeof module !== 'undefined') module.exports=api;
})(typeof window !== 'undefined' ? window : globalThis);
