"use strict";
(() => {
  const $ = name => document.getElementById('partners-'+name);
  const panel = document.getElementById('panel-partners');
  const {esc,money,stamp,num,renderChart}=window.PaperUI;
  const visible=()=>!panel.hidden&&!document.hidden;
  const modes={smart:'综合推荐',rank:'全局排名 / 自由组合',reverse:'反向对冲',exclusive:'机会互补',loss:'亏损互补',high:'高档错峰',similar:'相似识别',saved:'收藏跟踪'};
  const storage='arb.partners.v1';
  let mode='smart',active='',page=1,batch=0,controller,timer,saved=[];
  let pending=[],legacyRequest=0;
  function readSaved(){
    const data=JSON.parse(localStorage.getItem(storage)??'[]');
    if(!Array.isArray(data)||data.some(x=>typeof x?.pair!=='string'||!Number.isSafeInteger(x.at)||x.at<=0))throw Error();
    return data;
  }
  try {saved=readSaved();} catch {}
  const button=(key,value,text,disabled=false)=>`<button type="button" data-${key}="${esc(value)}" ${disabled?'disabled':''}>${esc(text)}</button>`;
  const label=p=>`${esc(p.name)}<span class="inventory-sub">${esc(p.key)} · ${p.count}笔 · ${money(p.pnl)}${p.stop?' · 已停单':''}${p.gaps?' · 有断档':''}</span>`;
  const table=(headers,rows)=>`<table class="candidate-table"><thead><tr>${headers.map(s=>`<th>${s}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table>`;
  const key=(a,b)=>[a,b].sort().join('|');
  function saveChanges(additions,remove){
    try{
      const next=readSaved().filter(x=>x.pair!==remove);
      const existing=new Set(next.map(x=>x.pair));
      for(const row of additions)if(!existing.has(row.pair)){next.push(row);existing.add(row.pair);}
      localStorage.setItem(storage,JSON.stringify(next));
      saved=next;
      return true;
    }catch{$('status').textContent='无法读取或保存收藏，已保留原记录。';return false;}
  }
  async function legacyFavorites(){
    const id=++legacyRequest,prefix='arb.combinations.v1.favorites';
    pending=[];
    try{
      const keys=Object.keys(localStorage).filter(k=>k===prefix||k.startsWith(prefix+'.'));
      if(!keys.length)return;
      const response=await fetch('/api/partners/legacy',{cache:'no-store'});
      if(!response.ok)throw Error();
      const sources=await response.json();
      if(id!==legacyRequest||mode!=='saved'||!visible())return;
      const known=new Set(saved.map(x=>x.pair));
      let ignored=0;
      for(const k of keys){
        const source=k===prefix?'inventory':k.slice(prefix.length+1);
        const ids=new Set(Object.hasOwn(sources,source)?sources[source]:[]);
        let rows;
        try{rows=JSON.parse(localStorage.getItem(k));}catch{ignored++;continue;}
        if(!rows||typeof rows!=='object'||Array.isArray(rows)){ignored++;continue;}
        for(const [old,at] of Object.entries(rows)){
          const [a,b,...rest]=old.split('~');
          if(rest.length||a===b||!ids.has(a)||!ids.has(b)||!Number.isSafeInteger(at)||at<=0){ignored++;continue;}
          const pair=key(source+'/'+a,source+'/'+b);
          if(!known.has(pair)){pending.push({pair,at});known.add(pair);}
        }
      }
      $('legacy').innerHTML=(pending.length?`<p>旧收藏未区分固定 1U 和倍投。按 11 档倍投导入后沿用原收藏时间，原收藏保留。 ${button('import','all',`导入全部 ${pending.length} 对`)}</p>`+
        pending.map((x,i)=>`<p>${esc(x.pair)} · ${stamp(x.at)} ${button('import',i,'按 11 档导入')}</p>`).join(''):'')+
        (ignored?`<p>已跳过 ${ignored} 条其他延迟、无法匹配或格式异常的旧记录。</p>`:'');
    }catch{if(id===legacyRequest&&mode==='saved')$('legacy').textContent='暂时无法读取本浏览器旧收藏。';}
  }
  let token=null;
  async function maintenance(confirm){
    const body=confirm?{confirm:token}:{action:'preview'};
    token=null;$('clean').hidden=true;$('preview').disabled=true;
    $('files').textContent=confirm?'正在复核文件…':'正在检查旧索引…';
    try{
      const response=await fetch('/api/partners/legacy-cache',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const result=await response.json();
      if(!response.ok)throw Error(result.error);
      const size=bytes=>num(bytes/1048576,3)+' MiB';
      if(confirm){$('files').textContent=`已删除 ${result.removed} 个旧缓存，共 ${size(result.bytes)}。`;return;}
      token=result.token;
      $('files').innerHTML=result.files.map(f=>`<p>${esc(f.name)} · ${size(f.bytes)}</p>`).join('')+
        (token?`<p>共 ${result.files.length} 个文件，可释放 ${size(result.files.reduce((n,f)=>n+f.bytes,0))}。预览两分钟内有效。</p>`:'<p>没有可清理的旧组合缓存。</p>')+
        (result.skipped?`<p>跳过 ${result.skipped} 项，可能被占用或无法校验。</p>`:'');
      $('clean').hidden=!token;
    }catch(e){$('files').textContent=e.message||'操作失败，请重新预览。';}
    finally{$('preview').disabled=false;}
  }
  $('preview').onclick=()=>maintenance(false);
  $('clean').onclick=()=>{if(token)maintenance(true);};
  function cancel(){clearTimeout(timer);controller?.abort();}
  function request(extra,render){
    cancel();
    const current=controller=new AbortController();
    const args={mode,period:$('period').value,...extra};
    if(args.period==='custom')Object.assign(args,{from:$('from').value,to:$('to').value});
    let delay=45;
    async function read(){
      const deadline=setTimeout(()=>current.abort('timeout'),12000);
      try {
        const res=await fetch('/api/partners?'+new URLSearchParams(args),{signal:current.signal,cache:'no-store'});
        const data=await res.json();
        if(current!==controller||!visible())return;
        if(data.error)throw Error(data.error);
        if(data.loading){$('status').textContent='正在读取 · '+data.progress;timer=setTimeout(read,delay);delay=Math.min(1000,delay*2);return;}
        $('status').textContent=`${data.total} 个版本 · ${stamp(data.updated)} 更新`;
        render(data);
      }catch(e){if(current===controller && (!current.signal.aborted||current.signal.reason==='timeout'))$('status').textContent='读取失败，请刷新 · '+(e.message||'请求超时');}
      finally{clearTimeout(deadline);}
    }
    read();
  }
  function list(){
    cancel();if(!visible())return;
    $('modes').innerHTML=Object.entries(modes).map(([v,s])=>`<button type="button" aria-pressed="${mode===v}" data-mode="${v}">${s}</button>`).join('');
    $('order').hidden=mode!=='rank'; $('dates').hidden=$('period').value!=='custom';
    $('choice').innerHTML=(active?`主策略 ${esc(active)} ${button('clear',1,'取消指定')} `:'')+button('refresh',1,'更新');
    $('pages').innerHTML='';$('detail').hidden=true;$('results').innerHTML='';
    if(mode==='saved'){
      $('status').textContent='按收藏时间追踪，保留原账户档位。';
      try{saved=readSaved();}catch{$('status').textContent='暂时无法读取本浏览器收藏，原记录已保留。';return;}
      $('results').innerHTML=(saved.map(x=>`<p>${esc(x.pair)} · ${stamp(x.at)} ${button('pair',x.pair,'区间详情')} ${button('since',x.pair,'收藏后表现')} ${button('remove',x.pair,'移除')}</p>`).join('')||'尚未收藏组合')+'<div id="partners-legacy"></div>';
      legacyFavorites();return;
    }
    const rank=mode==='rank';
    request({a:rank?'':active,q:$('q').value,minimum:$('minimum').value,sort:$('sort').value,page,batch},data=>{
      if(rank){
        page=data.page;
        $('results').innerHTML=table(['策略 / 账本','胜率','本金收益率','最大回撤','最长连亏','启用时间','操作'],data.rows.map(p=>`<tr><th>${label(p)}</th><td>${p.count?num(100*p.wins/p.count)+'%':'—'}</td><td>${num(p.pnl/20.47)}%</td><td>${num(p.dd)}U</td><td>${p.streak}</td><td>${stamp(p.start)}</td><td>${button('anchor',p.key,'寻找搭档')} ${active&&p.key!==active?button('pair',active+'|'+p.key,'与主策略组合'):button('pick',p.key,'选为主策略')}</td></tr>`));
        $('pages').innerHTML=`${data.matched}条 · ${button('page',page-1,'上一页',page===1)} ${page}/${data.pages} ${button('page',page+1,'下一页',page===data.pages)}`;
      }else{
        $('results').innerHTML=table(['主策略','搭档','总场 / 独有','反向 / 同向','同输','互补天数','同时≥5档','同向占比','操作'],data.rows.map(r=>`<tr><th>${label(r.left)}</th><th>${label(r.right)}</th><td>${r.markets} / ${r.only}</td><td>${r.opposite} / ${r.same}</td><td>${r.losses}</td><td>${r.relief}</td><td>${r.high}</td><td>${num(r.similar*100)}%</td><td>${button('pair',r.a+'|'+r.b,'核算详情')}</td></tr>`));
        $('pages').innerHTML=`${data.active} 条可选 · 本批 ${data.anchors} 条主策略 ${active?'':button('batch',batch-1,'上一批',!batch)+` ${batch+1}/${data.batches} `+button('batch',batch+1,'下一批',batch+1>=data.batches)}`;
      }
      if(!data.rows.length)$('results').textContent='当前范围暂无匹配，试试调整时间、批次或条件。';
      timer=setTimeout(list,60000);
    });
  }
  function show(pair,since=0){
    const [a,b]=pair.split('|'),name=key(a,b);
    $('detail').hidden=false;$('detail').textContent='正在核对双方结算时间和金额…';
    $('detail').scrollIntoView({block:'nearest'});
    request({mode:'detail',a,b,since,...(since?{period:'0'}:{})},({detail:d})=>{
      const c=d.counts;
      $('detail').innerHTML=`<div class="panel-heading"><h2>${since?'收藏后表现':'组合核算'} · ${d.markets}场</h2>${button('save',name,saved.some(x=>x.pair===name)?'已收藏':'收藏跟踪')}${button('close',1,'收起')}</div>
        <p>A ${label(d.a)}　B ${label(d.b)}</p><p>${stamp(d.start)} 至 ${stamp(d.end)} · 仅统计已结算交易，以下金额均为共同区间。</p>
        ${d.markets?`<p>合计 ${money(d.pnl[2])} · 本金4094U收益率 ${num(d.returnRate*100)}% · 最大回撤 ${num(d.maxDrawdown)}U · 最大同时占用 ${num(d.maxLocked)}U · 最大单场亏损 ${num(d.maxMarketLoss)}U</p>
        <p>A / B 收益 ${money(d.pnl[0])} / ${money(d.pnl[1])}　最大回撤 ${num(d.dd[0])} / ${num(d.dd[1])}U　独有收益 ${money(d.single[0])} / ${money(d.single[1])}</p>
        <p>重叠反向 ${c.opposite||0} · 同向 ${c.same||0} · 同赢 ${c.won||0} · 同输 ${c.lost||0} · 补回 ${money(d.offset)} (${d.rate===null?'暂无亏损':num(100*d.rate)+'%'})</p>
        <p>同时≥5 / 7 / 9档 ${c.level5||0} / ${c.level7||0} / ${c.level9||0} 场 · A回撤期间B收益 ${money(d.during[0])} · B回撤期间A收益 ${money(d.during[1])}</p>
        <p>最近300个结算时点</p><div id="partners-chart" style="height:270px"></div>`:'暂无共同区间内已结算交易'}`;
      if(d.markets)renderChart($('chart'),'partners',d.curve,{capital:4094,pair:true});
      $('detail').scrollIntoView({block:'nearest'});
    });
  }
  function reset(){page=1;batch=0;list();}
  panel.addEventListener('click',e=>{
    const d=e.target.closest('button')?.dataset;if(!d)return;
    if(e.target.closest('#partners-maintenance'))return;
    if(d.import){
      const rows=d.import==='all'?pending:pending.slice(Number(d.import),Number(d.import)+1);
      if(saveChanges(rows))list();
      return;
    }
    if(d.pair)return show(d.pair);
    if(d.since)return show(d.since,saved.find(x=>x.pair===d.since).at);
    if(d.save||d.remove){
      if(!saveChanges(d.save?[{pair:d.save,at:Date.now()*1000}]:[],d.remove))return;
      if(d.save){e.target.textContent='已收藏';return;}
    }
    if(d.mode)mode=d.mode;
    if(d.clear)active='';
    if(d.anchor||d.pick){active=d.anchor||d.pick;$('q').value='';if(d.anchor)mode='smart';}
    if(d.page||d.batch||d.close||d.refresh){page=Number(d.page||page);batch=Number(d.batch||batch);list();return;}
    reset();
  });
  document.addEventListener('click',e=>{
    const a=e.target.closest('[data-find-partner],[data-partner-rank]');if(!a)return;
    active=a.dataset.findPartner||'';mode=active?'smart':'rank';$('q').value='';page=1;batch=0;
  });
  for(const name of ['period','from','to','sort'])$(name).onchange=reset;
  for(const name of ['q','minimum'])$(name).oninput=()=>{cancel();timer=setTimeout(reset,300);};
  window.addEventListener('monitor-tab-change',list);
  document.addEventListener('visibilitychange',list);
  list();
})();
