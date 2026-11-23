const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const root=process.argv[2]||'.';
const source=fs.readFileSync(root+'/desktop/phonecase_ui.py','utf8');
const review=fs.readFileSync(root+'/desktop/listing_settings_ui.py','utf8');
const bulkSource=fs.readFileSync(root+'/desktop/bulk_publish_ui.py','utf8').split("SCRIPT = r'''")[1];
const script=bulkSource.slice(0,bulkSource.lastIndexOf("'''"));new Function(script);
const elements=new Map();
function node(tag,text=''){return {tag,textContent:text,children:[],value:'',hidden:false,disabled:false,style:{},append(...xs){this.children.push(...xs)},replaceChildren(...xs){this.children=xs},setAttribute(k,v){this[k]=v},showModal(){this.open=true},close(){this.open=false}}}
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
   if(lost)throw Error('response lost');return {items:body.items.map(i=>({itemId:i.itemId,status:'signaled',message:'已发出触发信号，等待影刀领取'}))}}
});
vm.runInContext(source.slice(source.indexOf('function canPublish('),source.indexOf('async function deleteItems(')),context);
vm.runInContext(review.slice(review.indexOf('async function reviewSelected()'),review.indexOf("$('recordSettingsMode').onchange=")),context);
vm.runInContext(source.split('\n').find(l=>l.startsWith("$('publishSelected').onclick=")),context);
vm.runInContext(source.split('\n').find(l=>l.startsWith("$('selectAll').onchange=")),context);
vm.runInContext(script,context);
(async()=>{
 const states=['failed','success','publishing','pending_verification','queued','cancelled'];
 state.items=states.map((s,i)=>({...first,id:String(i),productState:s,recordStatus:s==='failed'?'listing_failed':s}));
 selected.clear();state.items.forEach(i=>selected.add(i.id));context.updateSelection();assert.equal($('publishSelected').disabled,false);
 views=state.items.map(i=>({itemId:i.id,actualItemId:i.id,generation:1,revision:1,defaultsHash:'hash',action:i.productState==='success'?'skipped':'publish',differences:[]}));
 await $('publishSelected').onclick();assert.deepEqual(calls[0].body.itemIds,states.map((_,i)=>String(i)),'全部状态应传给服务端');
 assert.equal(calls[1].body.items.length,6);assert.equal($('bulkSubmit').hidden,true);assert.equal(refreshCount,1);
 context.setRecordFilter('listing_failed');assert.equal(selected.size,0);$('selectAll').checked=true;$('selectAll').onchange();assert.deepEqual([...selected],['0']);
 state.items[0].recordStatus='queued';context.renderRecords();assert.equal(selected.size,0);assert.equal($('selectAll').checked,false);
 context.setRecordFilter('all');assert.equal(context.visibleItems().length,6);
 views=[{...views[0],current:{stock:1},defaults:{stock:4},differences:['stock'],uncertain:true,title:'待核实测试'}];
 calls.length=0;await context.openBulkPublish(['0']);assert.equal(calls.length,1,'有差异应先统一对比');assert.equal($('bulkWarning').hidden,false);
 $('bulkCurrent').onclick();lost=true;await context.submitBulk();const lostId=calls.at(-1).body.requestId;
 assert.equal($('bulkError').hidden,false);lost=false;await context.submitBulk();assert.equal(calls.at(-1).body.requestId,lostId);assert.equal(calls.at(-1).body.items[0].mode,'current');
 await context.openBulkPublish(['0']);await context.submitBulk();assert.notEqual(calls.at(-1).body.requestId,lostId);
 calls.length=0;state.items[0].canCancelListing=true;state.items[0].generation=2;selected.clear();selected.add('0');context.updateSelection();assert.equal($('cancelSelected').disabled,false);
 await $('cancelSelected').onclick();assert.equal(calls[0].path,'items/bulk-cancel');assert.equal(calls[0].body.items[0].generation,2);
 console.log('ALL_STATES_SENT=PASS; VISIBLE_SELECT_ALL=PASS; FILTER_REFRESH=PASS; SETTINGS_REVIEW=PASS; UNCERTAIN_NOTICE=PASS; LOST_RESPONSE_REPLAY=PASS; FRESH_CLICK=PASS; BULK_CANCEL=PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
