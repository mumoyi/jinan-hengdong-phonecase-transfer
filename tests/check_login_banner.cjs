// Reproduce a failed login followed by successful login through another client.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[2], 'utf8');
const refresh = source.slice(source.indexOf('async function refresh()'), source.indexOf('\nfunction renderRecords()'));
assert(refresh.startsWith('async function refresh()'));
const elements = new Map();
const get = id => {
  if (!elements.has(id)) elements.set(id, {hidden:false, textContent:'', value:'', close(){}});
  return elements.get(id);
};
const next = {
  account:{authorized:true, username:'azhu', message:''},
  assistant:{status:'unverified', triggerDirectory:'test-only'},
  defaults:{priceAdjustment:'0.00',stock:1,confirmBeforePublish:false}
};
const context = vm.createContext({
  $:get, state:{account:{authorized:false,username:'azhu'}}, lastAccount:'azhu',
  api:async()=>next, selected:new Set(), tab:'move',
  document:{querySelector:()=>({checked:false})},
  notify(text){get('message').hidden=false;get('message').textContent=text;},
  renderRecords(){},showTab(){}
});
vm.runInContext(refresh,context);
(async()=>{
  get('message').textContent='采集服务尚未升级，请联系维护人员完成更新';
  await context.refresh();
  const staleVisible=!get('message').hidden;
  assert.equal(staleVisible,process.argv[3]==='baseline');
  if (process.argv[3]!=='baseline') {
    assert.equal(get('message').textContent,'');
    get('message').hidden=false;get('message').textContent='请输入正确的调价金额';
    await context.refresh();
    assert.equal(get('message').hidden,false);
    assert.equal(get('message').textContent,'请输入正确的调价金额');
    next.account={authorized:false,username:'azhu',message:'登录已失效，请重新登录'};
    await context.refresh();
    assert.equal(get('message').textContent,'登录已失效，请重新登录');
  }
  console.log(`STALE_BANNER_VISIBLE=${staleVisible}`);
  if(process.argv[3]!=='baseline')console.log('UNRELATED_ERRORS_PRESERVED=true');
})().catch(error=>{console.error(error);process.exitCode=1;});
