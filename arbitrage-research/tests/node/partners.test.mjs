import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {readFileSync} from 'node:fs';

const old='arb.combinations.v1.favorites', current='arb.partners.v1';
const flush=()=>new Promise(resolve=>setImmediate(resolve));
function view(storage){
  const elements={},calls=[];
  const get=id=>elements[id]??={hidden:true,innerHTML:'',addEventListener(key,handler){this[key]=handler;}};
  const localStorage={...storage,getItem(k){return this[k]??null;},setItem(k,v){this[k]=v;}};
  const document={getElementById:get,addEventListener(){}};
  const window={PaperUI:{stamp:String,esc:String,num:String},addEventListener(){}};
  const fetch=async(url,args)=>{
    calls.push([url,args?.body]);
    const data=url.endsWith('/legacy')?{inventory:['A','B','C'],d300:['A','B']}:
      JSON.parse(args.body).confirm?{removed:1,bytes:15}:{files:[{name:'old.sqlite3',bytes:15}],token:'token'};
    return {ok:true,json:async()=>data};
  };
  vm.runInNewContext(readFileSync(new URL('../../src/arb_research/live/static/partners.js',import.meta.url),'utf8'),
    {document,window,localStorage,fetch,clearTimeout,setTimeout});
  assert.equal(calls.length,0);
  const panel=get('panel-partners');panel.hidden=false;
  const click=dataset=>panel.click({target:{closest:q=>q==='button'?{dataset}:null}});
  return {get:id=>get('partners-'+id),click,localStorage,calls};
}

test('importing old pairs is explicit, deduplicated and preserves original times and sources',async()=>{
  const original=JSON.stringify({'B~A':100,'A~B':101,'C~A':110,'A~A':4,'B~C':-1});
  const existing={pair:'inventory/A|inventory/C',at:10};
  const {click,get,localStorage,calls}=view({[old]:original,[old+'.d300']:'{"A~B":12}',[old+'.d1000']:'{"A~B":70}',[current]:JSON.stringify([existing])});
  click({mode:'saved'});await flush();
  assert.deepEqual(JSON.parse(localStorage[current]),[existing]);
  assert.match(get('legacy').innerHTML,/未区分固定 1U/);
  assert.match(get('legacy').innerHTML,/导入全部 2 对/);
  assert.doesNotMatch(get('legacy').innerHTML,/d1000/);
  click({import:'0'});await flush();
  assert.deepEqual(JSON.parse(localStorage[current]),[existing,{pair:'inventory/A|inventory/B',at:100}]);
  click({import:'all'});await flush();
  assert.equal(JSON.parse(localStorage[current])[2].at,12);
  assert.equal(localStorage[old],original);
  click({remove:'inventory/A|inventory/B'});await flush();
  assert.equal(JSON.parse(localStorage[current]).length,2);
  assert.ok(calls.every(([url])=>url==='/api/partners/legacy'));
});

test('damaged saved pairs are not overwritten and cleanup only posts an explicit preview and token',async()=>{
  const {click,get,localStorage,calls}=view({[current]:'{broken'});
  click({save:'inventory/A|inventory/B'});
  assert.equal(localStorage[current],'{broken');
  await get('preview').onclick();
  assert.equal(get('clean').hidden,false);
  assert.match(get('files').innerHTML,/old.sqlite3/);
  get('clean').onclick();await flush();
  assert.equal(get('clean').hidden,true);
  assert.deepEqual(calls.map(c=>JSON.parse(c[1])),[{action:'preview'},{confirm:'token'}]);
});
