const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const source=fs.readFileSync('desktop/phonecase_ui.py','utf8');
new Function(source.split('<script>')[1].split('</script>')[0]);
function node(tag,text=''){return {tag,textContent:text,children:[],hidden:false,append(...items){this.children.push(...items)},replaceChildren(...items){this.children=items},cloneNode(){return node(this.tag,this.textContent)},setAttribute(){}}}
const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,node('div'));return elements.get(id)};
const item=(id,productState,canDelete,canTrigger)=>({id,product_id:'p-'+id,productState,canDelete,canTrigger,status:'ready',adjustment:'10.00'});
const state={items:[item('waiting','queued',true,true),item('confirm','draft',true,false),item('running','claimed',false,false),item('done','success',true,false)]};
state.items[2].canCancel=true;state.items[2].cancelRunId='run-test';
const selected=new Set(),calls=[];let confirmed=false;
const context=vm.createContext({$,node,state,selected,status:i=>i.productState,button:(label,fn)=>Object.assign(node('button',label),{onclick:fn}),openProduct:()=>{},publish:()=>{},notify:()=>{},showTab:()=>{},requestId:'old',crypto:{randomUUID:()=> 'next'},confirm:()=>confirmed,action:fn=>fn(),refresh:async()=>{},api:async(path,body)=>{calls.push({path,body});return {items:body?.itemIds?.map(id=>({id,deleted:true}))||[],message:'已通知上架助手'}}});
vm.runInContext(source.slice(source.indexOf('function selectedItems()'),source.indexOf('async function loadFlowErrors()')),context);
vm.runInContext(source.split('\n').find(line=>line.startsWith("$('publishSelected').onclick=")),context);
(async()=>{
  context.renderRecords();const rows=$('items').children;
  const buttons=row=>row.children.find(child=>child.className==='actions').children;
  assert(buttons(rows[0]).some(b=>b.textContent==='立即上架'));
  assert(buttons(rows[2]).find(b=>b.textContent==='删除').disabled);
  assert(!buttons(rows[3]).some(b=>b.textContent==='立即上架'));
  await buttons(rows[2]).find(b=>b.textContent==='取消运行').onclick();assert.equal(calls[0].path,'items/running/cancel');assert.equal(calls[0].body.runId,'run-test');calls.length=0;
  $('selectAll').checked=true;$('selectAll').onchange();assert.equal(selected.size,3);
  assert.equal($('publishSelected').disabled,false);assert.equal($('deleteSelected').disabled,false);
  await $('publishSelected').onclick();assert.equal(calls[0].path,'items/start');assert.deepEqual(Array.from(calls[0].body.itemIds),['waiting','confirm']);calls.length=0;
  $('selectAll').checked=true;$('selectAll').onchange();
  await context.deleteItems(['waiting']);assert.equal(calls.length,0);
  confirmed=true;await $('deleteSelected').onclick();assert.equal(calls[0].path,'items/delete');assert.equal(calls[0].body.itemIds.length,3);
  await buttons(rows[0]).find(b=>b.textContent==='立即上架').onclick();assert.equal(calls[1].path,'items/waiting/trigger');
  console.log('ROW_ACTIONS_BULK_SELECTION_AND_CONFIRMATION=PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
