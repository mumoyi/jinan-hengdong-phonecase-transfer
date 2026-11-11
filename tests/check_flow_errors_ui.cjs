const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
const source=fs.readFileSync('desktop/phonecase_ui.py','utf8');
const code=source.slice(source.indexOf('async function loadFlowErrors()'),source.indexOf("$('refreshErrors').onclick"));
function node(tag,text=''){return {tag,textContent:text,children:[],append(...items){this.children.push(...items)},replaceChildren(...items){this.children=items}}}
const items=node('div');
let events=[{createdAt:'2026-11-11',productTitle:'测试手机壳',data:{stage:'A6 填写属性',product:'dy-123',message:'未找到材质\n<img src=x onerror=alert(1)>'}}];
const context=vm.createContext({node,$:()=>items,api:async()=>({events})});
vm.runInContext(code,context);
(async()=>{
  await context.loadFlowErrors();
  assert.equal(items.children.length,1);
  const row=items.children[0];
  assert.equal(row.children[1].textContent,'测试手机壳');
  assert.equal(row.children[2].textContent,'出错步骤：A6 填写属性');
  assert.equal(row.children[4].textContent,events[0].data.message);
  assert.equal(row.children[4].innerHTML,undefined);
  events=[];await context.loadFlowErrors();
  assert.equal(items.children.length,1);
  assert.equal(items.children[0].textContent,'暂无流程报错');
  console.log('ERROR_DETAILS_AND_EMPTY_STATE=PASS');
})().catch(e=>{console.error(e);process.exitCode=1});
