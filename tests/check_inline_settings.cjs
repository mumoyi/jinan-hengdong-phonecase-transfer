const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(process.argv[2],'utf8');
const baseline=process.argv[3]==='baseline';
new Function(source.split('<script>')[1].split('</script>')[0]);
const code=source.slice(source.indexOf('function loadSettings(d)'),source.indexOf('async function refresh()'));
const elements=new Map();
const $=id=>{if(!elements.has(id))elements.set(id,{hidden:id==='settingsEditor',value:'',textContent:'',disabled:false});return elements.get(id)};
let tab='move',fail=false,submitted;
const mode={value:'auto',checked:true};
const context=vm.createContext({$,state:{defaults:{priceAdjustment:'10.00',stock:888,confirmBeforePublish:false}},
  document:{querySelector:()=>mode},crypto:{randomUUID:()=> 'next-request'},requestId:'initial',
  showTab:name=>{tab=name},notify:()=>{},refresh:async()=>{},
  action:async fn=>{try{await fn()}catch(e){$('message').textContent=e.message}},
  api:async(path,body)=>{assert.equal(path,'settings');if(fail)throw Error('保存失败');submitted=body;return {...body,priceAdjustment:Number(body.priceAdjustment).toFixed(2)}}
});
vm.runInContext(code,context);
(async()=>{
  $('links').value='https://v.douyin.com/nfNrBOoyNIE/';
  $('editSettings').onclick();
  if(baseline){assert.equal(tab,'settings');console.log('OPENS_SETTINGS_TAB=true');return}
  assert.equal(tab,'move');assert.equal($('settingsEditor').hidden,false);assert.equal($('settingsOverview').hidden,true);
  assert.equal($('amount').value,10);
  $('amount').value='12';fail=true;await $('saveSettings').onclick();
  assert.equal($('settingsEditor').hidden,false);assert.equal($('amount').value,'12');assert.equal($('saveSettings').disabled,false);
  fail=false;await $('saveSettings').onclick();
  assert.equal(submitted.priceAdjustment,'12');assert.equal(submitted.stock,888);
  assert.equal($('settingsEditor').hidden,true);assert.equal($('settingsOverview').hidden,false);assert.equal(tab,'move');
  assert.equal($('settingsSummary').textContent,'加价 12.00 元 · 库存 888 · 自动上架');
  assert.equal($('links').value,'https://v.douyin.com/nfNrBOoyNIE/');
  $('editSettings').onclick();assert.equal($('amount').value,12);
  assert(source.indexOf('id="settingsEditor"')<source.indexOf('<section id="records"'));
  console.log('INLINE_EDITOR=true\nSAVE_COLLAPSES=true\nFAILURE_RETAINS_INPUT=true\nLINKS_PRESERVED=true');
})().catch(e=>{console.error(e);process.exitCode=1});
