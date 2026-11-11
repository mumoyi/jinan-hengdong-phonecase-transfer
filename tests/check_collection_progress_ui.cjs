const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const source=fs.readFileSync('desktop/phonecase_ui.py','utf8');
new Function(source.split('<script>')[1].split('</script>')[0]);
function node(tag,text=''){return {tag,textContent:text,children:[],append(...items){this.children.push(...items)},replaceChildren(...items){this.children=items},setAttribute(){}}}
const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,node('div'));return elements.get(id)};
const state={items:[
  {id:'a',url:'https://douyin.com/a',status:'collecting',progressText:'正在采集',canDelete:true,adjustment:'0'},
  {id:'b',url:'https://douyin.com/b',title:'手机壳',status:'downloading',progressText:'下载图片（3/20）',canDelete:true,adjustment:'0'}
]};
const context=vm.createContext({$,node,state,selected:new Set(),status:i=>i.status,button:label=>node('button',label)});
vm.runInContext(source.slice(source.indexOf('function selectedItems()'),source.indexOf('async function loadFlowErrors()')),context);
const text=e=>e.textContent+e.children.map(text).join('');
context.renderRecords();
assert.equal($('progress').children.length,2);
assert(text($('progress').children[0]).includes('https://douyin.com/a正在采集'));
assert(text($('progress').children[1]).includes('手机壳下载图片（3/20）'));
state.items[1].progressText='下载图片（4/20）';context.renderRecords();
assert(text($('progress')).includes('下载图片（4/20）'));
assert(!text($('progress')).includes('下载图片（3/20）'));
assert(text($('items')).includes('下载图片（4/20）'));
state.items=[];context.renderRecords();
assert.equal(text($('progress')),'还没有搬货任务，添加链接即可开始。');
console.log('PER_PRODUCT_STEPS_AND_REFRESH=PASS; RECORDS_MATCH=PASS; EMPTY_STATE=PASS');
