const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const source=fs.readFileSync('desktop/phonecase_ui.py','utf8');
new Function(source.split('<script>')[1].split('</script>')[0]);
function node(tag,text=''){return {tag,textContent:text,children:[],hidden:false,disabled:false,open:false,append(...xs){this.children.push(...xs)},replaceChildren(...xs){this.children=xs},showModal(){this.open=true},close(){this.open=false}}}
const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,node('div'));return elements.get(id)};
const item={id:'one',product_id:'p-one',url:'https://douyin.com/one',generation:1,resetRunId:'old-run',resetModes:['recollect','republish'],productState:'claimed',canCancel:true};
const state={account:{username:'test'},items:[item]},storage=new Map(),calls=[],notices=[];
let lost=true;
const context=vm.createContext({$,node,state,status:()=>'',openProduct:()=>{},button:(label,fn)=>Object.assign(node('button',label),{onclick:fn}),
  localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)},crypto:{randomUUID:()=> 'operation-'+storage.size},
  closePrice:()=>{},closeSpecs:()=>{},closeRecordSettings:()=>{},reviewedPublish:async(ids,operation)=>calls.push({path:'review',ids,operation}),notify:m=>notices.push(m),requestId:'batch',refresh:async()=>{},action:fn=>fn(),
  api:async(path,body)=>{calls.push({path,body});if(lost)throw Error('response lost');return {message:'已重新排队上架'}}});
const code=source.slice(source.indexOf('let resetContext='),source.indexOf('async function loadFlowErrors()'));
vm.runInContext(code,context);
(async()=>{
  context.renderSubmission({items:[{...item,submission:'existing'}]});
  const notice=$('submissionResults').children[0];assert.equal(notice.children[1].textContent,'该商品已有记录，上次上架未结束');
  assert.equal(notice.children[2].textContent,'重置任务');notice.children[2].onclick();
  assert($('resetDialog').open);assert(!$('resetCollect').hidden);assert(!$('resetPublish').hidden);
  await assert.rejects(context.performReset('recollect'),/response lost/);
  assert($('resetDialog').open);assert(!$('resetPublish').disabled);
  lost=false;await context.performReset('recollect');
  assert.equal(calls[0].body.requestId,calls[1].body.requestId);assert.equal(calls[1].body.runId,'old-run');
  assert.equal(calls[1].body.generation,1);assert(!$('resetDialog').open);
  context.openReset(item);await context.performReset('republish');assert.equal(calls.at(-1).path,'review');assert.equal(calls.at(-1).operation,'republish');
  context.openReset({...item,resetModes:['recollect']});assert($('resetPublish').hidden);
  $('resetClose').onclick();assert(!$('resetDialog').open);
  context.renderSubmission({items:[{...item,submission:'new'}]});assert.equal($('submissionResults').children.length,0);
  assert.equal(notices.at(-1),'已新增 1 个商品，等待采集');
  state.items=[{...item,productState:'pending_verification',resetModes:[]}];
  context.renderSubmission({items:[{...item,submission:'existing'}]});
  assert.equal($('submissionResults').children[0].children[2].textContent,'核实结果');
  console.log('RESET_DIALOG=PASS; LOST_RESPONSE_SAME_REQUEST=PASS; DUPLICATE_NOTICE=PASS; STATE_ACTIONS=PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
