TMALL_SETTINGS = r'''
<h3>淘宝／天猫价格</h3><div class="row"><label>默认售价 <input id="tmallDefaultPrice" type="text" inputmode="decimal" placeholder="最终售价（元）"></label></div>
<p class="muted">未单独改价时使用此售价，不叠加抖音加减价。采集后可按款式或多条链接批量设置价格。</p>
<h3>淘宝／天猫款式排除</h3><div class="row"><input id="excludeKeyword" placeholder="输入要排除的关键词"><button id="addExcludeKeyword" class="secondary">添加关键词</button></div><div id="excludeKeywords" class="row"></div>
<p class="muted">默认保留全部有图款式。名称包含任一关键词的款式会被排除；保存后只影响新采集。</p>
'''

SPEC_DIALOG = r'''
<dialog id="specDialog"><div class="row"><h2>调整款式和机型</h2><span class="spacer"></span><button id="closeSpecs" class="secondary">关闭</button></div>
<p>勾选需要保留的款式和机型，每个款式搭配全部所选机型。保存只更新资料，不触发上架。</p>
<p id="specMessage" role="status"></p><fieldset id="specControls"><div id="specOptions"></div><button id="saveSpecs">保存规格</button></fieldset></dialog>
'''

TMALL_SCRIPT = r'''
let keywordDraft=[],specData=null,specDirty=false,specBusy=false,specOwner=null,specRequest=null,specSerial=0;
function renderKeywords(){$('excludeKeywords').replaceChildren();for(const word of keywordDraft){const label=node('span',word+' ');label.append(button('删除',async()=>{keywordDraft=keywordDraft.filter(k=>k!==word);renderKeywords()},true));$('excludeKeywords').append(label)}}
$('addExcludeKeyword').onclick=()=>action(async()=>{const word=$('excludeKeyword').value.trim();if(!word)throw Error('请输入排除关键词');if(!keywordDraft.includes(word))keywordDraft.push(word);$('excludeKeyword').value='';renderKeywords()});
function closeSpecs(force=false){if(specBusy&&!force)return;if(!force&&specDirty&&!confirm('放弃未保存的规格调整？'))return;specSerial++;$('specDialog').close();specData=null;specDirty=false;specRequest=null}
$('closeSpecs').onclick=()=>closeSpecs();$('specDialog').oncancel=e=>{e.preventDefault();closeSpecs()};
async function openSpecs(pid){if(specBusy)return;specOwner=state.account.username;const serial=++specSerial;specDirty=false;specRequest=null;$('specMessage').textContent='正在读取商品';$('specOptions').replaceChildren();$('saveSpecs').disabled=true;if(!$('specDialog').open)$('specDialog').showModal();try{const data=await api(`products/${pid}/specs`);if(serial!==specSerial||specOwner!==state.account.username)return;specData=data;renderSpecs()}catch(e){$('specMessage').textContent=e.message}}
function renderSpecs(){$('specOptions').replaceChildren();$('specMessage').textContent=specData.reason||'请选择要保留的款式和机型';$('saveSpecs').disabled=!specData.canEdit;for(const dim of specData.dimensions){const section=node('section');section.append(node('h3',dim.name));const all=button('全选／取消全选',async()=>{const values=dim.valueOrder||Object.keys(dim.values);specData.selected[dim.id]=values.every(v=>specData.selected[dim.id].includes(v))?[]:values;specDirty=true;specRequest=null;renderSpecs()},true);all.disabled=!specData.canEdit;section.append(all);for(const id of dim.valueOrder||Object.keys(dim.values)){const name=dim.values[id];const label=node('label');label.style.display='flex';label.style.margin='10px 0';const check=node('input');check.type='checkbox';check.disabled=!specData.canEdit;check.checked=specData.selected[dim.id].includes(id);check.onchange=()=>{const chosen=new Set(specData.selected[dim.id]);check.checked?chosen.add(id):chosen.delete(id);specData.selected[dim.id]=[...chosen];specDirty=true;specRequest=null};label.append(check,node('span',name));section.append(label)}$('specOptions').append(section)}if(specData.excludedStyles?.length){const details=node('details');details.append(node('summary','本次采集已排除的款式'));for(const s of specData.excludedStyles)details.append(node('p',s.name+'：'+s.reason));$('specOptions').append(details)}}
$('saveSpecs').onclick=async()=>{if(specBusy||!specData)return;const data=specData,owner=specOwner;specBusy=true;$('specControls').disabled=true;try{if(owner!==state.account.username)throw Error('账号已变化，请重新打开商品');specRequest=specRequest||crypto.randomUUID();const r=await api(`products/${data.productId}/specs`,{revision:data.revision,generation:data.generation,selected:data.selected,requestId:specRequest});specDirty=false;closeSpecs(true);await refresh();if(owner===state.account.username&&current?.id===data.productId&&$('detail').open)await openProduct(data.productId);notify(`规格已保存，共 ${r.skuCount} 个 SKU`)}catch(e){$('specMessage').textContent=e.message}finally{specBusy=false;$('specControls').disabled=false}};
'''
