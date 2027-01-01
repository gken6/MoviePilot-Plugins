import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const mounted=[],unmounted=[],listeners={};
const Vue={h:(type,props,children)=>Array.isArray(props)||typeof props==='string'||typeof props==='number'?({type,props:{},children:props}):({type,props:props||{},children}),ref:value=>({value}),reactive:value=>value,
 computed:fn=>({get value(){return fn();}}),onMounted:fn=>mounted.push(fn),onUnmounted:fn=>unmounted.push(fn),watch:()=>{},resolveComponent:name=>({name}),defineComponent:component=>component};
globalThis.__federation_shared__={default:{vue:{'3':{get:async()=>()=>Vue}}}};
globalThis.window={addEventListener:(name,fn)=>listeners[name]=fn,removeEventListener:()=>{},dispatchEvent:()=>{}};
const {Config,Dashboard,Page}=await import(pathToFileURL(new URL('../../../plugins.v2/doubanwatchsync/frontend/dist/assets/watch.js', import.meta.url).pathname));
const rows=Array.from({length:11},(_,i)=>({component:'VRow',content:[{component:'VSwitch',props:{model:'enabled',label:'row-'+i}}]}));
rows[7]={component:'VRow',content:['use_cookiecloud','onlyonce','rescan'].map(model=>({component:'VCol',content:[{component:'VSwitch',props:{model,label:model}}]}))};
rows[8]={component:'VRow',content:['pc_month','pc_num','mobile_month','mobile_num'].map(model=>(
  {component:'VCol',content:[{component:'VTextField',props:{model,label:model}}]}))};
rows.push({component:'VRow',content:[{component:'VSwitch',props:{model:'auto_login',label:'Cookie 过期自动重新登录'}}]},
 {component:'VRow',content:[{component:'VTextField',props:{model:'douban_username',label:'豆瓣账号'}},{component:'VTextField',props:{model:'douban_password',label:'豆瓣密码',type:'password'}}]});
const calls=[];
const props={pluginId:'DoubanWatchSync',initialConfig:{enabled:true},api:{get:async path=>{calls.push(path);return {success:true,data:{conf:[{component:'VForm',content:rows}],model:{enabled:false}}};}}};
const render=Config.setup(props,{emit:()=>{}});
await mounted.pop()();
const tree=render();
function flatten(node){if(!node||typeof node!=='object')return[];let children=node.children;if(children?.default)children=children.default();return [node,...(Array.isArray(children)?children:[children]).flatMap(flatten)];}
const fields=flatten(tree).filter(n=>n.type?.name==='VSwitch'&&n.props.label?.startsWith('row-'));
assert.equal(fields.length,6);assert.ok(fields.every(n=>n.props.modelValue===true));
assert.ok(fields.every(n=>!['row-4','row-5','row-10'].includes(n.props.label)));
for(const title of ['豆瓣登录','同步操作','仪表盘显示']) assert.ok(flatten(tree).some(n=>n.type==='h3'&&n.children===title));
for(const label of ['use_cookiecloud','onlyonce','rescan']) assert.equal(flatten(tree).filter(n=>n.props.label===label).length,1);
assert.equal(calls[0],'plugin/form/DoubanWatchSync');
const displaySections=flatten(tree).filter(n=>n.type==='section'&&n.props.class?.split(' ').includes('dw-dashboard-settings'));
assert.equal(displaySections.length,1);
const [heading,help,grid]=displaySections[0].children;
assert.equal(heading.children,'仪表盘显示');
assert.equal(help.props.class,'dw-subtle');
assert.equal(grid.type.name,'VRow');
assert.deepEqual(flatten(grid).filter(n=>n.type?.name==='VTextField').map(n=>n.props.label),
  ['pc_month','pc_num','mobile_month','mobile_num']);
assert.ok(!flatten(tree).some(n=>n.props.label==='豆瓣密码'));
assert.ok(!flatten(tree).some(n=>n.props.label==='使用 MP 智能助手尝试滑块验证'));
flatten(tree).find(n=>n.props.label==='Cookie 过期自动重新登录').props['onUpdate:modelValue'](true);
const password=flatten(render()).find(n=>n.props.label==='豆瓣密码');
assert.equal(password.props.type,'password');
password.props['onUpdate:modelValue']('simulated-password');
assert.equal(flatten(render()).find(n=>n.props.label==='豆瓣密码').props.modelValue,'simulated-password');
const dashboardProps={pluginId:'DoubanWatchSync',api:{get:async()=>({success:true,data:{attrs:{subtitle:'共 2 部'},elements:[{component:'VCardText',props:{text:'correct title'}}]}})},config:{elements:[]},allowRefresh:true};
const dashboard=Dashboard.setup(dashboardProps);
await mounted.pop()();await listeners['douban-watch-updated']();
assert.ok(flatten(dashboard()).some(n=>n.children?.default?.()==='correct title'));
for (const type of ['MOV', '电影', 'TV', '电视剧']) {
  const writes=[];
  const record={key:'record',title:'test',type,status:'do',subject_id:'200'};
  const management={servers:[],archive:[record],pending:[],unmatched:[]};
  const pageRender=Page.setup({pluginId:'DoubanWatchSync',api:{get:async()=>management,post:async(path,body)=>{writes.push(body);return {success:true,data:{success:true,message:'已提交'}};}}},{emit:()=>{}});
  for(const fn of mounted.splice(0))await fn();
  await flatten(pageRender()).find(n=>n.props['aria-label']==='修正 / 重新同步').props.onClick();
  const dialog=flatten(pageRender()).find(n=>n.props.role==='dialog');
  const choices=flatten(dialog).find(n=>n.props['aria-label']==='同步状态');
  const labels=flatten(choices).filter(n=>n.type==='button').map(n=>n.props['aria-label']);
  assert.deepEqual(labels,/^(TV|电视剧)/.test(type)?['在看','看过']:['看过']);
  flatten(choices).find(n=>n.props['aria-label']==='看过').props.onClick();
  await flatten(pageRender()).find(n=>n.props['aria-label']==='重新同步').props.onClick();
  assert.equal(writes[0].status,'collect');
}
const failedPage=Page.setup({api:{get:async()=>({servers:[],archive:[{key:'r',title:'test',type:'MOV',status:'collect',subject_id:'200'}],pending:[],unmatched:[]}),post:async()=>({success:true,data:{success:false,message:'明确失败'}})}},{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
flatten(failedPage()).find(n=>n.props['aria-label']==='修正 / 重新同步').props.onClick();
await flatten(failedPage()).find(n=>n.props['aria-label']==='重新同步').props.onClick();
assert.ok(flatten(failedPage()).some(n=>n.props.role==='alert'&&n.children==='明确失败'));
const posterPage=Page.setup({api:{get:async()=>({servers:[],archive:[{key:'poster',title:'海报测试',expected_episodes:2,watched_episodes:[15],image:'data:image/jpeg;base64,cached',type:'MOV',status:'collect'}],pending:[],unmatched:[]})}},{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
assert.ok(flatten(posterPage()).some(n=>n.type==='span'&&n.children==='已看 1/2 集'));
const poster=flatten(posterPage()).find(n=>n.props.class==='dw-record-poster');
assert.ok(flatten(poster).some(n=>n.type==='span'&&n.children==='海报'));
const image=flatten(poster).find(n=>n.type==='img');
assert.equal(image.props.src,'data:image/jpeg;base64,cached');
const event={target:{style:{}}};
image.props.onError(event);assert.equal(event.target.style.display,'none');
image.props.onLoad(event);assert.equal(event.target.style.display,'');
const unknownPage=Page.setup({api:{get:async()=>({servers:[],archive:[{key:'unknown',title:'show',type:'TV',expected_episodes:0}],pending:[],unmatched:[]})}},{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
assert.ok(flatten(unknownPage()).some(n=>n.children==='总集数待获取'));

for (const [progress, expected] of [
  [{work_episodes:[], watched_episodes:[], progress_servers:[]}, '进度待获取 · 共 8 集'],
  [{type:'TV'}, '进度待获取 · 共 8 集'],
  [{work_episodes:[1,2]}, '进度待获取 · 共 8 集'],
  [{work_episodes:[1,2], watched_episodes:[], progress_unavailable:true}, '进度待获取 · 共 8 集'],
  [{work_episodes:[1,2], watched_episodes:[], progress_servers:['a']}, '已看 0/8 集'],
  [{watched_episodes:[1,2]}, '已看 2/8 集'],
  [{watched_episodes:[1,2], progress_unavailable:true}, '已看 2/8 集（上次记录）'],
]) {
  const record={key:'show',title:'剧集',type:'电视剧',episode:2,expected_episodes:8,...progress};
  const page=Page.setup({api:{get:async()=>({servers:[],archive:[record],pending:[],unmatched:[]})}},{emit:()=>{}});
  for(const fn of mounted.splice(0))await fn();
  const labels=flatten(page()).filter(n=>n.type==='span' && /^(进度待获取|已看 )/.test(n.children));
  assert.deepEqual(labels.map(n=>n.children),[expected]);
}

const combinedPage=Page.setup({api:{get:async()=>({servers:[],archive:[{key:'combined',title:'剧集',type:'TV',status:'collect',server_name:'a',expected_episodes:4,watched_episodes:[1,2,3,4],progress_servers:['a','b']}],pending:[],unmatched:[]})}},{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
assert.ok(flatten(combinedPage()).some(n=>n.type==='span'&&n.children==='合并已看 4/4 集'));
assert.ok(flatten(combinedPage()).some(n=>n.type==='span'&&n.children==='2 台服务器合并进度'&&n.props.title==='a、b'));

const movieInSeason=Page.setup({api:{get:async()=>({servers:[],archive:[{key:'s00-movie',title:'前篇',type:'电影',season:1,expected_episodes:0,status:'collect'}],pending:[],unmatched:[]})}},{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
assert.ok(!flatten(movieInSeason()).some(n=>n.children==='第1季'||n.children==='总集数待获取'));
const targetWrites=[];
const targetProps={pluginId:'DoubanWatchSync',initialConfig:{},api:{get:async path=>path.includes('/form/')?{conf:[{content:rows}],model:{}}:{servers:[],archive:[],pending:[],unmatched:[],cookie_target:{url:'http://configured.test',username:'admin',password_saved:true,status:'未同步'}},post:async(path,body)=>{targetWrites.push({path,body});return {success:true,message:'已保存'};}}};
const targetConfig=Config.setup(targetProps,{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
let nodes=flatten(targetConfig());
assert.ok(nodes.some(n=>n.type==='h3'&&n.children==='神医助手 Cookie 同步'));
for(const [label,value] of [['Emby 地址','http://current-form.test:8096'],['Emby 管理员用户名','admin'],['Emby 管理员密码','simulated-secret']]) {
 const input=nodes.find(n=>n.props['aria-label']===label);
 assert.ok(input); if(label.includes('密码')) assert.equal(input.props.type,'password');
 input.props.onInput({target:{value}});
}
nodes.find(n=>n.props['aria-label']==='自动同步新 Cookie').props.onChange({target:{checked:true}});
await flatten(targetConfig()).find(n=>n.props['aria-label']==='立即同步 Cookie').props.onClick();
assert.equal(targetWrites[0].path,'plugin/DoubanWatchSync/cookie-target');
assert.deepEqual(targetWrites[0].body,{action:'sync',url:'http://current-form.test:8096',username:'admin',password:'simulated-secret',enabled:true});
assert.equal(flatten(targetConfig()).find(n=>n.props['aria-label']==='Emby 管理员密码').props.value,'');
const segmentWrites=[];
const splitPage=Page.setup({pluginId:'DoubanWatchSync',api:{get:async()=>({servers:[],archive:[{key:'show',title:'剧集',source_title:'剧集',type:'电视剧',season:2,episode:25,status:'do',subject_id:'100'}],pending:[],unmatched:[]}),post:async(path,body)=>{segmentWrites.push(body);return{success:true,data:{success:true,message:'分段已提交'}};}}},{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
flatten(splitPage()).find(n=>n.props['aria-label']==='修正 / 重新同步').props.onClick();
flatten(splitPage()).find(n=>n.props['aria-label']==='按集数分段匹配').props.onChange({target:{checked:true}});
assert.equal(flatten(splitPage()).find(n=>n.props['aria-label']==='起始集（Emby）').props.value,'25');
flatten(splitPage()).find(n=>n.props['aria-label']==='豆瓣编号').props.onInput({target:{value:'200'}});
await flatten(splitPage()).find(n=>n.props['aria-label']==='保存分段并同步').props.onClick();
assert.equal(segmentWrites[0].episode_start,'25');assert.equal(segmentWrites[0].episode_end,'');assert.equal(segmentWrites[0].subject_id,'200');
const cancelWrites=[];
const cancelPage=Page.setup({api:{get:async()=>({servers:[],archive:[{key:'old',title:'show',type:'TV',operation:'旧标记待撤销',can_cancel:true,processing:false}],pending:[],unmatched:[]}),post:async(path,body)=>{cancelWrites.push(body);return {success:true,data:{success:true}};}}},{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
await flatten(cancelPage()).find(n=>n.props['aria-label']==='取消旧修正').props.onClick();
assert.deepEqual(cancelWrites[0],{action:'cancel',key:'old'});
const retryWrites=[];
const retryPage=Page.setup({api:{get:async()=>({servers:[],archive:[],pending:[
  {key:'pending',title:'待同步',type:'MOV',operation:''},
  {key:'gap',title:'缺少分段',type:'TV',operation:'需设置分段',range_unmapped:true},
  {key:'busy',title:'正在处理',type:'TV',operation:'正在匹配',processing:true},
],unmatched:[]}),post:async(path,body)=>{retryWrites.push(body);return {success:true,data:{success:true}};}}},{emit:()=>{}});
for(const fn of mounted.splice(0))await fn();
flatten(retryPage()).find(n=>n.type==='button'&&n.children?.[0]==='待同步').props.onClick();
const retryButtons=flatten(retryPage()).filter(n=>n.props['aria-label']==='重试');
assert.equal(retryButtons.length,1);
await retryButtons[0].props.onClick();
assert.deepEqual(retryWrites,[{action:'retry',key:'pending',pending:true}]);
for(const fn of unmounted)fn();
console.log('前端配置、登录、海报、跨服务器合并进度和仪表盘刷新：通过');
