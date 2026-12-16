const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const root=process.argv[2]||'.';
const source=fs.readFileSync(root+'/desktop/phonecase_ui.py','utf8');
const review=fs.readFileSync(root+'/desktop/listing_settings_ui.py','utf8');
const bulkSource=fs.readFileSync(root+'/desktop/bulk_publish_ui.py','utf8').split("SCRIPT = r'''")[1];
const script=bulkSource.slice(0,bulkSource.lastIndexOf("'''"));new Function(script);
const historySource=fs.readFileSync(root+'/desktop/listing_history_ui.py','utf8').split("SCRIPT = r'''")[1];
const historyScript=historySource.slice(0,historySource.lastIndexOf("'''"));new Function(historyScript);
const elements=new Map();
function node(tag,text=''){return {tag,textContent:text,children:[],value:'',hidden:false,disabled:false,style:{},append(...xs){this.children.push(...xs)},prepend(...xs){this.children.unshift(...xs)},replaceChildren(...xs){this.children=xs},setAttribute(k,v){this[k]=v},showModal(){this.open=true},close(){this.open=false}}}
const $=id=>{if(!elements.has(id))elements.set(id,node('div'));return elements.get(id)};
const first={id:'failed',product_id:'p-failed',productState:'failed',status:'ready',recordStatus:'listing_failed',canDelete:true};
const state={account:{username:'fixture'},items:[first]},selected=new Set(['failed']),calls=[],storage=new Map();
let seq=0,lost=false,views=[],refreshCount=0;
const context=vm.createContext({$,node,state,selected,selectedItems:()=>state.items.filter(i=>selected.has(i.id)),
 recordLabels:{stock:'库存'},recordValue:(k,v)=>String(v),collectionLogsOpen:new Set(),notify:()=>{},status:i=>i.recordStatus,appendCollectionLog:()=>{},
 button:(label,fn)=>Object.assign(node('button',label),{onclick:fn}),
 localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)},
 crypto:{randomUUID:()=>String(++seq)},refresh:async()=>{refreshCount++},action:fn=>fn(),
 api:async(path,body)=>{calls.push({path,body:structuredClone(body)});if(path.endsWith('preview'))return {items:structuredClone(views)};
   if(lost)throw Error('response lost');return {items:(body.items||[{itemId:'0'}]).map(i=>({itemId:i.itemId,status:'signaled',message:'已发出触发信号，等待影刀领取'}))}}
});
vm.runInContext(source.slice(source.indexOf('function canPublish('),source.indexOf('async function deleteItems(')),context);
vm.runInContext(review.slice(review.indexOf('async function reviewSelected()'),review.indexOf("$('recordSettingsMode').onchange=")),context);
vm.runInContext(source.split('\n').find(l=>l.startsWith("$('publishSelected').onclick=")),context);
vm.runInContext(source.split('\n').find(l=>l.startsWith("$('selectAll').onchange=")),context);
vm.runInContext(script,context);
vm.runInContext(historyScript,context);
(async()=>{
 const states=['failed','success','publishing','pending_verification','queued','cancelled'];
 state.items=states.map((s,i)=>({...first,id:String(i),productState:s,recordStatus:s==='failed'?'listing_failed':s}));
 selected.clear();state.items.forEach(i=>selected.add(i.id));context.updateSelection();assert.equal($('publishSelected').disabled,false);
 views=state.items.map(i=>({itemId:i.id,actualItemId:i.id,generation:1,revision:1,defaultsHash:'hash',action:'publish',differences:[]}));
 await $('publishSelected').onclick();assert.deepEqual(calls[0].body.itemIds,states.map((_,i)=>String(i)),'全部状态应传给服务端');
 assert.equal(calls[1].body.items.length,6);assert.equal($('bulkSubmit').hidden,true);assert.equal(refreshCount,1);
 state.items[2].recordStatus='success';
 context.setRecordFilter('success');selected.add('1');context.updateSelection();calls.length=0;await $('publishSelected').onclick();assert.deepEqual(calls[0].body.itemIds,['1']);
 selected.add('2');context.updateSelection();calls.length=0;await $('publishSelected').onclick();assert.deepEqual(calls[0].body.itemIds,['1','2']);
 selected.clear();$('selectAll').checked=true;$('selectAll').onchange();assert.deepEqual([...selected],['1','2']);calls.length=0;await $('publishSelected').onclick();assert.deepEqual(calls[0].body.itemIds,['1','2']);
 console.log('SUCCESS_SINGLE_SELECT=PASS; SUCCESS_MULTI_SELECT=PASS; SUCCESS_SELECT_ALL=PASS');
 context.setRecordFilter('listing_failed');assert.equal(selected.size,0);$('selectAll').checked=true;$('selectAll').onchange();assert.deepEqual([...selected],['0']);
 state.items[0].recordStatus='queued';context.renderRecords();assert.equal(selected.size,0);assert.equal($('selectAll').checked,false);
 context.setRecordFilter('all');assert.equal(context.visibleItems().length,6);
 assert.equal($('summary').children.length,17,'零计数分类也保留');
 state.items[0].title='ABC 手机壳';state.items[1].title='DEF 手机壳';
 context.setRecordSearch(' abc ');assert.equal(context.visibleItems().length,1);assert.equal(context.visibleItems()[0].id,'0');
 context.setRecordSearch('');assert.equal(context.visibleItems().length,6);
 assert.equal(context.formatTime('2026-11-23T15:14:52+00:00'),'2026/11/23 23:14');
 views=[{...views[0],current:{stock:1},defaults:{stock:4},differences:['stock'],uncertain:true,title:'待核实测试'}];
 calls.length=0;await context.openBulkPublish(['0']);assert.equal(calls.length,1,'有差异应先统一对比');assert.equal($('bulkWarning').hidden,false);
 $('bulkCurrent').onclick();lost=true;await context.submitBulk();const lostId=calls.at(-1).body.requestId;
 assert.equal($('bulkError').hidden,false);lost=false;await context.submitBulk();assert.equal(calls.at(-1).body.requestId,lostId);assert.equal(calls.at(-1).body.items[0].mode,'current');
 await context.openBulkPublish(['0']);await context.submitBulk();assert.notEqual(calls.at(-1).body.requestId,lostId);
 calls.length=0;state.items[0].canCancelListing=true;state.items[0].generation=2;selected.clear();selected.add('0');context.updateSelection();assert.equal($('cancelSelected').disabled,false);
 await $('cancelSelected').onclick();assert.equal(calls[0].path,'items/bulk-cancel');assert.equal(calls[0].body.items[0].generation,2);
 vm.runInContext("historyBatches=[{id:7,createdAt:'2026-11-23T15:14:00Z',finished:1,total:2,counts:{success:1,queued:1},items:[{itemId:'0',actualItemId:'0',title:'ABC',status:'success'},{itemId:'1',actualItemId:'1',title:'DEF',status:'queued'}]}];historyId=7;renderHistory()",context);
 assert.equal($('batchDetail').children.filter(x=>x.tag==='div').length,4);
 $('recordBatch').value='7';$('recordBatch').onchange();assert.equal(context.visibleItems().length,2);assert.equal(selected.size,0);
 $('recordSearch').value='abc';$('recordSearch').oninput();assert.equal(context.visibleItems().length,1);
 $('batchSearch').value='def';$('batchSearch').oninput();assert.equal(vm.runInContext('historyVisible(historyBatches[0]).length',context),1);
 calls.length=0;await context.retryHistory({id:7},['0']);await context.submitBulk();assert.equal(calls.at(-1).body.parentBatchId,7);
 context.resetHistory();assert.equal($('recordSearch').value,'');assert.equal(vm.runInContext('historySelected.size',context),0);
 calls.length=0;const retryItem={id:'0',generation:2,retryTriggerRunId:'old-run'};
 lost=true;await assert.rejects(context.retryTrigger(retryItem));const triggerId=calls.at(-1).body.requestId;
 lost=false;await Promise.all([context.retryTrigger(retryItem),context.retryTrigger(retryItem)]);
 assert.equal(calls.length,2);assert.equal(calls.at(-1).body.requestId,triggerId);assert.equal(calls.at(-1).path,'items/0/retry-trigger');
 vm.runInContext("historyBatches=[{id:8,createdAt:'2026-11-23T15:14:00Z',finished:1,total:1,counts:{listing_failed:1},items:[{itemId:'0',actualItemId:'0',title:'ABC',status:'listing_failed',attempts:[{round:1,status:'timeout',started_at:'2026-11-23T15:14:00Z'},{round:2,status:'listing_failed',started_at:'2026-11-23T15:18:00Z'}]}]}];historyId=8;renderHistory()",context);
 const textTree=n=>[n.textContent,...n.children.map(textTree)].join(' ');const batchText=textTree($('batchDetail'));
 assert.ok(batchText.includes('第一轮：'));assert.ok(batchText.includes('补试轮：'));
 console.log('MANUAL_TRIGGER_DOUBLE_CLICK=PASS; MANUAL_TRIGGER_RESPONSE_REPLAY=PASS; ROUND_HISTORY=PASS');
 console.log('ALL_STATES_SENT=PASS; VISIBLE_SELECT_ALL=PASS; FILTER_REFRESH=PASS; SETTINGS_REVIEW=PASS; UNCERTAIN_NOTICE=PASS; LOST_RESPONSE_REPLAY=PASS; FRESH_CLICK=PASS; BULK_CANCEL=PASS; TITLE_SEARCH=PASS; BATCH_FILTER=PASS; BATCH_SEARCH=PASS; PARENT_RETRY=PASS; SHANGHAI_TIME=PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
