const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const root=process.argv[2]||'.';
const source=fs.readFileSync(root+'/desktop/phonecase_ui.py','utf8');
const review=fs.readFileSync(root+'/desktop/listing_settings_ui.py','utf8');
const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,{});return elements.get(id)};
const failed={id:'failed',product_id:'p-failed',productState:'failed',status:'ready',mediaState:'available',canEditSettings:true,canDelete:true,canTrigger:false};
const state={items:[failed]},selected=new Set(['failed']),calls=[];
const context=vm.createContext({$,state,selected,selectedItems:()=>state.items.filter(i=>selected.has(i.id)),reviewedPublish:async ids=>calls.push({review:Array.from(ids)}),api:async(path,body)=>calls.push({path,ids:Array.from(body.itemIds)}),refresh:async()=>{},action:fn=>fn()});
vm.runInContext(source.slice(source.indexOf('function canPublish('),source.indexOf('function renderRecords(')),context);
vm.runInContext(review.slice(review.indexOf('async function reviewSelected()'),review.indexOf("$('recordSettingsMode').onchange=")),context);
vm.runInContext(source.split('\n').find(line=>line.startsWith("$('publishSelected').onclick=")),context);
(async()=>{
 context.updateSelection();assert.equal($('publishSelected').disabled,false,'勾选明确失败商品后，批量上架应可点击');
 await $('publishSelected').onclick();assert.deepEqual(calls.splice(0),[{review:['p-failed']}]);
 for(const protectedItem of [{...failed,canEditSettings:false},{...failed,mediaState:'restoring',canEditSettings:false},{...failed,productState:'pending_verification',canEditSettings:false},{...failed,productState:'success',canEditSettings:false}]){
  state.items=[protectedItem];context.updateSelection();assert.equal($('publishSelected').disabled,true);await context.reviewSelected();assert.equal(calls.length,0);
 }
 const draft={...failed,id:'draft',product_id:'p-draft',productState:'draft'};
 const queued={...failed,id:'queued',product_id:'p-queued',productState:'queued',canEditSettings:false,canTrigger:true};
 state.items=[failed,draft,queued];selected.add('draft');selected.add('queued');context.updateSelection();await context.reviewSelected();
 assert.deepEqual(calls,[{review:['p-failed','p-draft']},{path:'items/start',ids:['queued']}]);
 console.log('FAILED_ONLY_BUTTON=PASS; FAILED_BULK_REVIEW=PASS; MIXED_BATCH=PASS; PROTECTED_STATES=PASS; EXISTING_SIGNAL=PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
