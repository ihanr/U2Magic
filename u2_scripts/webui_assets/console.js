'use strict';
(() => {
  const $ = selector => document.querySelector(selector);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const num = value => Number(value || 0).toLocaleString('zh-CN');
  const state = {page:'overview',draft:null,qbs:[],maps:[],process:{running:false},snapshot:null,records:[],
    dirty:false,busy:false,statusUnavailable:false,node:0,qb:0,nodePage:0,qbPage:0,recordPage:0,logPage:0,
    filter:'all',raw:new Set(),recordOpen:new Set(),tests:new Map(),notice:'',error:false};
  const pageNames = {overview:'运行总览',regular:'常规放魔',map:'地图炮',nodes:'qB 节点',records:'放魔记录',logs:'中文日志'};
  const mapFields = [['interval','检查间隔 / 秒',1],['torrent_num','本 qB 每轮最多种子数',1],
    ['max_seeder_num','最大做种人数',0],['hours','魔法持续 / 小时',1],['min_rm_hr','已有 2.33x 剩余 / 小时',0]];
  const defaults = {interval:86400,torrent_num:5,max_seeder_num:5,hours:24,min_rm_hr:0,'233_all':true};
  const modeLabels = {regular:'常规放魔',map:'地图炮'};
  const modeStates = {stopped:'已停止',starting:'启动中',running:'运行中',stopping:'停止中',error:'异常',unknown:'状态未知'};
  const chip = (text,kind='') => `<span class="chip ${kind}">${esc(text)}</span>`;
  const button = (text,action,cl='') => `<button type="button" class="${cl}" data-action="${action}">${text}</button>`;
  const pageLink = (text,page) => `<button type="button" class="quiet" data-page="${page}">${text}</button>`;
  function message(text,error=false){state.notice=text;state.error=error;$('#message').textContent=text;$('#message').classList.toggle('error',error);$('#message').setAttribute('role',error?'alert':'status');}
  async function api(path,options={}){
    const controller=(options.method||'GET').toUpperCase()==='GET'?new AbortController():null;
    const timeout=controller?setTimeout(()=>controller.abort(),5000):null;
    try{
      const response=await fetch(path,{cache:'no-store',...options,...(controller?{signal:controller.signal}:{})});
      if(response.status===401)throw new Error('登录已失效，请重新打开页面登录。');
      let data;try{data=await response.json();}catch{throw new Error(`服务器返回无法识别的数据（HTTP ${response.status}）。`);}
      if(!response.ok||data.ok===false)throw new Error(data.error||`请求失败（HTTP ${response.status}）`);
      return data;
    }catch(error){
      throw controller?.signal.aborted?new Error('读取超时，请稍后重试。'):error;
    }finally{clearTimeout(timeout);}
  }
  const post=(path,payload)=>api(path,{method:'POST',...(payload===undefined?{}:{headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})});
  function parseList(raw){const items=JSON.parse(raw||'[]');return Array.isArray(items)?items:[items];}
  function newMap(){const rules={...defaults};for(const key of Object.keys(defaults)){const val=state.draft['MAGIC_ALL_'+key.toUpperCase()];if(val!==undefined&&val!=='')rules[key]=key==='233_all'?val==='1':Number(val);}return {name:`地图炮 qB ${state.maps.length+1}`,host:'',port:8080,username:'',password:'',rules};}
  function acceptConfig(config){state.draft={...config};state.qbs=parseList(config.QB_TARGETS);state.maps=parseList(config.MAGIC_ALL_QB_TARGETS);state.dirty=false;state.node=Math.max(0,Math.min(state.node,state.maps.length-1));state.qb=Math.max(0,Math.min(state.qb,state.qbs.length-1));}
  function payload(){return {...state.draft,QB_TARGETS:JSON.stringify(state.qbs.filter(q=>q.host.trim())),MAGIC_ALL_QB_TARGETS:JSON.stringify(state.maps.filter(q=>q.host.trim()))};}
  function markDirty(){state.dirty=true;controls();}
  function modeState(mode){const status=state.process.modes?.[mode];return status&&Object.hasOwn(modeStates,status.state)?status:{state:'unknown',requested:false};}
  function pendingConfigNote(mode){
    if(state.statusUnavailable)return '';
    if(state.process.shared_config_pending??state.process.config_pending)return '共享配置待生效。先停止两组任务，待全部停止后再启动需要运行的组';
    const pending=(mode?[mode]:Object.keys(modeLabels)).filter(name=>state.process.modes?.[name]?.config_pending);
    if(pending.length===2)return '常规放魔和地图炮配置待生效。两组可分别停止并重新启动';
    if(!pending.length)return '';
    const label=modeLabels[pending[0]];
    return `${label}配置待生效。只需重启${label}（确认已停止后再启动）`;
  }
  function canStart(mode){return !state.statusUnavailable&&!['starting','running','stopping'].includes(modeState(mode).state)&&(!state.process.running||state.process.control_ready===true&&modeState(mode).state!=='unknown');}
  function modeControls(){
    for(const mode of Object.keys(modeLabels)){
      const status=modeState(mode),badge=$(`[data-mode-status="${mode}"]`),detail=$(`[data-mode-detail="${mode}"]`);
      if(badge){badge.textContent=modeStates[status.state];badge.className='chip '+(status.state==='running'?'':['starting','stopping','error'].includes(status.state)?'warn':'neutral');}
      if(detail){
        const description={stopped:'已停止检查；另一类任务保持原来的运行状态。',starting:'启动请求已接收，正在等待任务就绪。',running:mode==='regular'?'按运行时配置检查种子。':'各 qB 独立计时，只选择符合条件的种子。',stopping:'等待已发出的请求结束并完成记账；不再开始新的施魔请求。',error:`启动或运行异常${status.error?'：'+status.error:''}。可检查日志后重新启动。`,unknown:'尚未取得可信的任务状态；不能据此判断是否正在运行。'}[status.state];
        const pending=pendingConfigNote(mode);
        detail.textContent=description+(pending?pending+'。':'');
      }
      const start=$(`[data-mode="${mode}"][data-mode-control="start"]`),stop=$(`[data-mode="${mode}"][data-mode-control="stop"]`);
      if(start)start.disabled=!state.draft||state.busy||!canStart(mode);
      if(stop)stop.disabled=state.busy||!state.process.running||['stopped','stopping'].includes(status.state)||(status.state==='error'&&!status.requested);
    }
    document.querySelectorAll('[data-mode-count]').forEach(el=>{el.textContent=Object.keys(modeLabels).some(mode=>modeState(mode).state==='unknown')?'运行项数待确认':`${Object.keys(modeLabels).filter(mode=>modeState(mode).state==='running').length} / 2 项运行`;});
  }
  function modeCard(mode){const regular=mode==='regular',label=modeLabels[mode];return `<section class="panel mode-card" aria-label="${label}控制"><div class="panel-head"><h2>${label}</h2><span class="chip neutral" data-mode-status="${mode}" role="status">状态未知</span></div><dl><div><dt>配置来源</dt><dd>${regular?'常规 qB 列表':'地图炮独立 qB'} × ${regular?state.qbs.length:state.maps.length}</dd></div><div><dt>配置间隔</dt><dd>${regular?esc(state.draft.MAGIC_SELF_INTERVAL)+' 秒':'按各 qB 的独立间隔'}</dd></div><div><dt>${regular?'配置目标':'共用保障'}</dt><dd>${regular?'自己 · '+esc(state.draft.MAGIC_UPLOAD_RATIO)+'× 上传':'24 小时 UC 上限与防重复检查'}</dd></div></dl><p class="mode-detail muted small" data-mode-detail="${mode}"></p><div class="row"><button type="button" class="primary" data-mode="${mode}" data-mode-control="start">启动${regular?'常规':'地图炮'}</button><button type="button" data-mode="${mode}" data-mode-control="stop">停止${regular?'常规':'地图炮'}</button></div></section>`;}
  function modePanel(mode){return `<div class="mode-grid${mode?' single':''}">${mode?modeCard(mode):modeCard('regular')+modeCard('map')}</div><p class="small muted mode-note">${mode?'':`<span class="mode-count" data-mode-count></span> · `}独立启动不受“全局启动时选择”限制；启动会先保存未保存配置。</p>`;}
  function controls(){
    const ready=!!state.draft;
    $('#saveConfig').disabled=!ready||state.busy;
    $('#reloadConfig').disabled=!ready||state.busy;
    const selected=['regular','map'].filter(mode=>state.draft?.[mode==='regular'?'MAGIC_SELF_ENABLE':'MAGIC_ALL_ENABLE']==='1');
    $('#startWorker').disabled=!ready||state.busy||!selected.some(canStart);
    $('#stopWorker').disabled=state.busy||!state.process.running;
    $('#startWorker').textContent=state.dirty?'保存并启动已选功能':'启动已选功能';
    $('#processState').textContent=state.statusUnavailable?'状态未知':state.process.running?'引擎在线':'引擎已停止';
    $('#processState').className='chip'+(!state.statusUnavailable&&state.process.running?'':' warn');
    $('#processPid').textContent=!state.statusUnavailable&&state.process.running?`PID ${state.process.pid}`:'';
    const pending=pendingConfigNote();
    const draftNote=state.dirty?'有未保存更改':pending?'':'配置已载入；保存不会自动启动';
    $('#draftState').textContent=[draftNote,pending].filter(Boolean).join('；');
    modeControls();
    document.querySelectorAll('#sidebar button').forEach(el=>el.disabled=state.busy);
    if(state.busy)document.querySelectorAll('#content input,#content select,#content button').forEach(el=>el.disabled=true);
  }
  function heading(title,subtitle,actions=''){return `<div class="page-head"><div><h1>${title}</h1><p class="muted small">${subtitle}</p></div><div class="row">${actions||button('刷新状态','refresh','quiet')}</div></div>`;}
  function windowInfo(){const s=state.snapshot?.summary;return s?.from_time?`${s.from_time} 至 ${s.to_time}`:'暂无可用日志';}
  function budgetPanel(){const b=state.snapshot?.budget;const available=b?.available;const ratio=available&&b.limit?Math.min(100,b.used/b.limit*100):0;
    return `<section class="panel"><div class="panel-head"><h2>24 小时 UC 预算</h2>${chip(available?'账本统计':'暂不可用','neutral')}</div><div class="mini-number num">${available?num(b.used):'—'} <span class="muted small">/ ${num(b?.limit)} UC</span></div><div class="meter" role="progressbar" aria-label="账本预算使用比例" aria-valuenow="${ratio}" aria-valuemin="0" aria-valuemax="100"><span style="width:${ratio}%"></span></div><p class="muted small">${available?`含预留 ${num(b.reserved)} UC；单次上限 ${num(b.single_limit)} UC`:'账本尚未生成或无法读取，不能视为用量为零。'}</p>${b?.conservative?'<p class="muted small" style="margin-top:6px">含旧账本或不确定请求，统计可能保守偏高。</p>':''}</section>`;
  }
  function eventId(event){return [event.time,event.kind,event.tid,event.node,event.title].join('|');}
  function eventRows(events,raw=true){if(!events.length)return '<div class="empty">暂无符合条件的日志</div>';return events.map(event=>{
    const id=eventId(event),expanded=state.raw.has(id);const category={sent:'成功',existing:'已有',candidate:'初筛',scan:'检查',qb_error:'连接',empty:'跳过',mismatch:'不匹配',fallback:'网页回退',recorded:'已记录',budget:'预算',uncertain:'待核实',failed:'失败',error:'异常',warning:'提示',page:'页面',other:'消息'}[event.kind]||'消息';
    const warn=['qb_error','uncertain','failed','error','warning'].includes(event.kind);
    return `<article class="event"><time>${esc(event.time.slice(11))}</time><div><div class="event-title">${chip(category,warn?'warn':'')}${esc(event.title)}${event.count>1?chip(`合并 ${event.count} 次`,'neutral'):''}</div><p class="muted small">${esc(event.detail)}</p>${event.count>1?`<p class="muted small">${esc(event.first_time)} 至 ${esc(event.time)}</p>`:''}${expanded?`<pre class="raw">${esc(event.raw)}</pre>`:''}</div>${raw?`<button class="quiet" type="button" data-raw="${esc(id)}" aria-expanded="${expanded}">${expanded?'收起':'原文'}</button>`:''}</article>`;
  }).join('');}
  function planPanel(){return `<section class="panel"><div class="panel-head"><h2>地图炮计划</h2>${pageLink('调整','map')}</div>${state.maps.slice(0,3).map(q=>`<div class="state-line"><div class="row between"><span>${esc(q.name)}</span>${chip(state.draft.MAGIC_ALL_ENABLE==='1'?'全局启动已选':'全局启动未选','neutral')}</div><p class="muted small" style="margin-top:5px">每 ${esc(q.rules.interval)} 秒 · 每轮 ${esc(q.rules.torrent_num)} 个 · 做种 ≤ ${esc(q.rules.max_seeder_num)}</p></div>`).join('')||'<p class="muted small">尚未配置独立地图炮 qB。</p>'}<p class="muted small" style="margin-top:12px">共 ${state.maps.length} 个来源。${state.dirty?'当前显示未保存的草稿参数。':'显示保存的参数。'}</p></section>`;}
  function overview(){const s=state.snapshot?.summary||{};return `${heading('运行总览','两类任务独立启停；候选检查不等于成功施放')}<div class="stack">${modePanel()}<div class="grid"><div class="metric"><span class="muted small">日志窗口：成功种子</span><strong class="num">${num(s.sent_torrents)} <span class="small muted">个</span></strong><small>包含 ${num(s.sent_magics)} 条成功魔法</small></div><div class="metric"><span class="muted small">日志窗口：成功消耗</span><strong class="num">${num(s.spent_uc)}</strong><small>不是完整 24 小时用量</small></div><div class="metric"><span class="muted small">日志窗口：跳过 / 异常</span><strong class="num">${num(s.skipped)} / ${num(s.errors)}</strong><small>异常记录不等于进程停止</small></div></div><div class="summary"><span class="eyebrow">最近日志摘要</span><h2>${s.events?`窗口内确认 ${num(s.sent_torrents)} 个种子、${num(s.sent_magics)} 条魔法发送成功。`:'等待脚本产生可用日志。'}</h2><p class="small muted">${esc(windowInfo())} · ${esc(state.snapshot?.window_note||'正在读取日志窗口')}</p></div><div class="split"><section class="panel"><div class="panel-head"><h2>最近活动</h2>${pageLink('全部日志','logs')}</div>${eventRows((state.snapshot?.events||[]).slice(0,4),false)}<div class="pager"><span class="small muted">成功、已有优惠与跳过分别展示</span>${pageLink('放魔记录 →','records')}</div></section><div class="stack">${budgetPanel()}${planPanel()}</div></div></div>`;}
  function configField(label,key,type='number',min=0,step='any'){return `<label>${label}<input data-config="${key}" name="${key}" type="${type}" value="${esc(state.draft[key])}" ${type==='number'?`min="${min}" step="${step}"`:''}></label>`;}
  function configSelect(label,key,options){return `<label>${label}<select data-config="${key}" name="${key}">${options.map(([value,text])=>`<option value="${value}" ${state.draft[key]===value?'selected':''}>${text}</option>`).join('')}</select></label>`;}
  function regular(){return `${heading('常规放魔','读取“qB 节点”中的常规来源，与地图炮来源完全分离')}<div class="stack">${modePanel('regular')}<section class="panel"><div class="panel-head"><h2>候选条件与施放规则</h2>${pageLink('管理常规 qB','nodes')}</div><form><div class="fields">${configSelect('全局启动时选择常规','MAGIC_SELF_ENABLE',[['1','选中'],['0','不选']])}${configField('检查间隔 / 秒','MAGIC_SELF_INTERVAL','number',1,'1')}${configSelect('下载中也放（仅常规）','MAGIC_DOWNLOADING',[['1','是'],['0','否']])}${configField('最小上传 / KiB/s','MAGIC_MIN_RATE')}${configField('最小体积 / GiB','MAGIC_MIN_SIZE')}${configField('最小种龄 / 天（两组共用）','MAGIC_MIN_DAYS')}${configField('给自己上传倍率','MAGIC_UPLOAD_RATIO','number',1.3,'0.01')}${configField('已有上传 ≥ 跳过倍率（两组共用）','MAGIC_EXISTING_SKIP_RATIO','number',1.3,'0.01')}</div><hr><h2>所有功能共用的 UC 上限</h2><div class="fields two">${configField('单次 UC 上限','UC_MAX','number',1,'1')}${configField('24 小时 UC 上限','TOTAL_UC_MAX','number',1,'1')}</div></form></section><section class="panel"><div class="panel-head"><h2>U2 账户</h2><span class="muted small">密码与凭据不回显；留空保留原值</span></div><div class="fields">${configField('U2 UID','U2_UID','number',1,'1')}<label>API Token<input data-config="U2_API_TOKEN" name="U2_API_TOKEN" type="password" autocomplete="off" value="${esc(state.draft.U2_API_TOKEN)}" placeholder="留空保留原值"></label><label>Cookie<input data-config="U2_COOKIE" name="U2_COOKIE" type="password" autocomplete="off" value="${esc(state.draft.U2_COOKIE)}" placeholder="留空保留原值"></label></div></section><div class="summary small">上传速度和体积达标后，仍需核实 TID、种龄、已有优惠和预算。下载中也放不改变地图炮只选做种任务的规则。</div></div>`;}
  function nodeKey(q){return [q.host,String(q.port),q.username].join('|');}
  function connectionFields(q,group){return `<div class="fields two">${[['name','节点名称','text'],['host','qB 地址','text'],['port','端口','number'],['username','用户名','text']].map(([key,label,type])=>`<label>${label}<input data-qb-field="${key}" data-group="${group}" type="${type}" value="${esc(q[key])}" ${key==='port'?'min="1" max="65535" step="1"':''}></label>`).join('')}<label class="wide">密码（留空保留原密码）<input data-qb-field="password" data-group="${group}" type="password" autocomplete="off" value="${esc(q.password)}" placeholder="敏感信息不回显"></label></div>`;}
  function nodeList(group){const items=group==='map'?state.maps:state.qbs;const selected=group==='map'?state.node:state.qb;const pageKey=group==='map'?'nodePage':'qbPage';const pages=Math.max(1,Math.ceil(items.length/5));state[pageKey]=Math.min(state[pageKey],pages-1);const start=state[pageKey]*5;
    return `<aside class="node-list" aria-label="${group==='map'?'地图炮':'常规'} qB 选择">${items.slice(start,start+5).map((q,i)=>`<button type="button" data-select-node="${start+i}" data-group="${group}" aria-pressed="${selected===start+i}">${esc(q.name||'未命名节点')}<small>${group==='map'?`每 ${esc(q.rules.interval)} 秒检查`:'常规放魔来源'}</small></button>`).join('')}${button('+ 添加 qB',group==='map'?'add-map':'add-qb','quiet')}<div class="pager"><button data-node-step="-1" data-group="${group}" ${state[pageKey]===0?'disabled':''}>上一页</button><span class="small muted">${state[pageKey]+1}/${pages}</span><button data-node-step="1" data-group="${group}" ${state[pageKey]===pages-1?'disabled':''}>下一页</button></div></aside>`;}
  function nodeButtons(group,index,total){return `<div class="row"><button type="button" data-move="-1" data-group="${group}" ${index===0?'disabled':''}>上移</button><button type="button" data-move="1" data-group="${group}" ${index===total-1?'disabled':''}>下移</button>${button('删除当前 qB',group==='map'?'delete-map':'delete-qb','danger')}</div>`;}
  function nodeEditor(group){const map=group==='map',q=map?state.maps[state.node]:state.qbs[state.qb];if(!q)return '<section class="panel empty">尚未配置来源。点击“添加 qB”建立独立来源。</section>';const test=state.tests.get(nodeKey(q));
    return `<section class="panel"><div class="panel-head"><div><h2>${esc(q.name||'未命名节点')}</h2><p class="muted small">${map?'只扫描本节点做种中的任务':'常规候选来源，遵循常规放魔门槛'}</p></div>${chip(test?`上次测试：${test.ok?'成功':'失败'}`:'尚未手动测试',test?.ok===false?'warn':'neutral')}</div><form>${connectionFields(q,group)}${map?`<hr><h2>地图炮高级配置</h2><div class="fields">${mapFields.map(([key,label,min])=>`<label>${label}<input data-map-rule="${key}" type="number" min="${min}" step="${key==='min_rm_hr'?'0.1':'1'}" required value="${esc(q.rules[key])}"></label>`).join('')}<label>施放范围<select data-map-rule="233_all"><option value="0" ${!q.rules['233_all']?'selected':''}>全员免费 + 自己 2.33x</option><option value="1" ${q.rules['233_all']?'selected':''}>全员 2.33x + 免费</option></select></label></div>`:''}<hr>${nodeButtons(group,map?state.node:state.qb,map?state.maps.length:state.qbs.length)}</form>${test?`<p class="small muted" style="margin-top:14px">${esc(test.time)} · ${test.ok?`版本 ${esc(test.version)}；${num(test.torrent_count)} 个种子`:esc(test.error||'连接失败')}（上次手动测试，不代表实时在线状态）</p>`:''}</section>`;
  }
  function mapPage(){const q=state.maps[state.node];return `${heading('地图炮','每个 qB 独立配置、独立计时；相同种子跨节点去重',button('测试地图炮 qB 组','test-map','quiet'))}<div class="stack">${modePanel('map')}<section class="panel"><div class="row between"><div><h2>全局启动选择</h2><p class="muted small">仅决定顶部“启动已选功能”是否包含地图炮；保存不改变运行状态。</p></div>${configSelect('全局启动时选择地图炮','MAGIC_ALL_ENABLE',[['0','不选'],['1','选中']])}</div></section><div id="mapQbBody" class="node-layout">${nodeList('map')}${nodeEditor('map')}</div>${q?`<div class="summary"><span class="eyebrow">当前节点参数摘要${state.dirty?' · 草稿':''}</span><p>每 ${esc(q.rules.interval)} 秒检查，最多选 ${esc(q.rules.torrent_num)} 个做种数 ≤ ${esc(q.rules.max_seeder_num)} 的种子。</p><p class="small muted">${q.rules['233_all']?'全员 2.33x 上传及免费':'全员免费，自己 2.33x 上传'} · 持续 ${esc(q.rules.hours)} 小时 · 间隔不是保证施放的周期</p>${state.snapshot?.scans?.[q.name]?`<p class="small muted">最近日志检查：${esc(state.snapshot.scans[q.name].time)}，选中 ${num(state.snapshot.scans[q.name].selected)} 个候选。</p>`:''}</div>`:''}</div>`;}
  function nodesPage(){return `${heading('qB 节点','这里只管理常规放魔来源；地图炮 qB 在独立页面配置',button('测试常规 qB 组','test-qb','quiet'))}<div class="stack"><div class="node-layout">${nodeList('regular')}${nodeEditor('regular')}</div><div class="summary small">测试前会先保存当前所有配置；测试结果按节点分别显示，不把单个节点失败当作整个脚本停止。${pageLink('管理地图炮独立来源 →','map')}</div></div>`;}
  function groupedRecords(){const groups=new Map();for(const item of state.records){const key=item.tid||item.hash;if(!groups.has(key))groups.set(key,{tid:item.tid,hash:item.hash,time:item.time,status:item.status,items:[]});const group=groups.get(key);group.items.push(item);if(item.time>group.time){group.time=item.time;group.status=item.status;}}return [...groups.values()].sort((a,b)=>b.time.localeCompare(a.time));}
  function pagination(current,total,size,key){const pages=Math.max(1,Math.ceil(total/size));return `<div class="pager"><span class="small muted">第 ${current+1} / ${pages} 页 · 共 ${total} ${key==='records'?'个 TID':'类事件'}</span><div class="row"><button type="button" data-page-step="-1" data-kind="${key}" ${current===0?'disabled':''}>上一页</button><button type="button" data-page-step="1" data-kind="${key}" ${current===pages-1?'disabled':''}>下一页</button></div></div>`;}
  function recordCost(record){return Number((record.note||'').match(/消耗 UC (\d+)/)?.[1]||0);}
  function recordsPage(){const records=groupedRecords();state.recordPage=Math.min(state.recordPage,Math.max(0,Math.ceil(records.length/5)-1));const items=records.slice(state.recordPage*5,state.recordPage*5+5);return `${heading('放魔记录','同一个 TID 合并一行，“全员 / 自己”的操作与费用仍分别保留')}<section class="panel"><div class="panel-head"><h2>记录读取结果</h2><span class="muted small">源接口最多 100 条分类记录，不代表完整历史</span></div>${items.length?`<table class="table"><thead><tr><th style="width:23%">TID / Hash</th><th style="width:43%">状态与范围</th><th class="extra-col" style="width:17%">消耗 UC</th><th style="width:17%">时间</th></tr></thead><tbody>${items.map(group=>`<tr><td class="num">${esc(group.tid||'待确认')}<p class="muted small">${esc(group.hash?.slice(0,12))}</p></td><td>${chip(group.status)}<p class="small">${group.items.map(item=>`${esc(item.source||'检测')} / ${esc(item.user||'未施放')}`).join('；')}</p><details data-record-detail="${esc(group.tid||group.hash)}" ${state.recordOpen.has(group.tid||group.hash)?'open':''}><summary>操作明细</summary>${group.items.map(item=>`<div class="detail-line">${esc(item.source||'检测')} / ${esc(item.user||'未施放')} · ${esc(item.time||'时间未知')}<br>${esc(item.note)}</div>`).join('')}<div class="detail-line">Hash：${esc(group.hash)}</div></details></td><td class="extra-col num">${num(group.items.reduce((sum,item)=>sum+recordCost(item),0))}</td><td class="small num">${esc(group.time||'未知')}</td></tr>`).join('')}</tbody></table>`:'<div class="empty">暂无放魔记录。已有优惠、候选通过都不会凭空变成成功记录。</div>'}${pagination(state.recordPage,records.length,5,'records')}</section>`;}
  function logsPage(){const filters=[['all','全部事件'],['errors','异常 / 注意'],['skipped','跳过'],['sent','成功']];let events=state.snapshot?.events||[];if(state.filter==='errors')events=events.filter(e=>['ERROR','CRITICAL','WARNING'].includes(e.level));if(state.filter==='skipped')events=events.filter(e=>['existing','recorded','budget','mismatch','empty'].includes(e.kind));if(state.filter==='sent')events=events.filter(e=>e.kind==='sent');state.logPage=Math.min(state.logPage,Math.max(0,Math.ceil(events.length/6)-1));return `${heading('中文日志','先看结果和原因，再按需展开对应的脱敏原文')}<div class="stack"><div class="summary"><h2>重复检测提示合并展示，不等于减少 API 请求。</h2><p class="muted small">${esc(state.snapshot?.window_note||'正在读取')} 可见范围：${esc(windowInfo())}</p></div><section class="panel"><div class="panel-head"><div class="toolbar">${filters.map(([key,text])=>`<button type="button" data-filter="${key}" aria-pressed="${state.filter===key}">${text}</button>`).join('')}</div><span class="small muted">同一日志镜像只计一次</span></div>${eventRows(events.slice(state.logPage*6,state.logPage*6+6))}${pagination(state.logPage,events.length,6,'logs')}</section></div>`;}
  function render(){if(!state.draft)return;const views={overview,regular,map:mapPage,nodes:nodesPage,records:recordsPage,logs:logsPage};$('#content').innerHTML=views[state.page]();document.querySelectorAll('nav [data-page]').forEach(el=>{if(el.dataset.page===state.page)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');});controls();}
  function validate(){
    const native=$('#content form');if(native&&!native.reportValidity())throw new Error('请修正当前表单中的无效字段。');
    for(const [key,label,min] of [['MAGIC_SELF_INTERVAL','常规检查间隔',1],['MAGIC_MIN_RATE','最小上传',0],['MAGIC_MIN_SIZE','最小体积',0],['MAGIC_MIN_DAYS','最小天数',0],['UC_MAX','单次UC上限',1],['TOTAL_UC_MAX','24小时UC上限',1],['U2_UID','U2 UID',1]]){const value=Number(state.draft[key]);if(!Number.isFinite(value)||value<min)throw new Error(`${label}无效。`);}
    for(const key of ['MAGIC_SELF_INTERVAL','MAGIC_MIN_RATE','UC_MAX','TOTAL_UC_MAX','U2_UID'])if(!Number.isInteger(Number(state.draft[key])))throw new Error('UID、上传速度、检查间隔和 UC 上限必须为整数。');
    for(const key of ['MAGIC_UPLOAD_RATIO','MAGIC_EXISTING_SKIP_RATIO']){const value=Number(state.draft[key]);if(!Number.isFinite(value)||value<1.3||value>2.33)throw new Error('上传倍率和已有跳过倍率必须在 1.3 到 2.33 之间。');}
    for(const q of [...state.qbs,...state.maps]){if(!q.host.trim())throw new Error(`请填写“${q.name}”的地址，或删除未配置的空节点。`);if(!Number.isInteger(Number(q.port))||q.port<1||q.port>65535)throw new Error(`“${q.name}”端口必须为 1 到 65535 的整数。`);}
    for(const q of state.maps)for(const [key,label,min] of mapFields){const value=Number(q.rules[key]);if(!Number.isFinite(value)||value<min||(key!=='min_rm_hr'&&!Number.isInteger(value)))throw new Error(`“${q.name}”的${label}无效。`);}
    if(state.draft.MAGIC_ALL_ENABLE==='1'&&!state.maps.length)throw new Error('已选择全局启动地图炮，请配置独立地图炮 qB。');
  }
  async function readStatus(){
    let status;
    try{status=await api('/api/status');}catch(error){
      state.statusUnavailable=true;
      state.process={...state.process,control_ready:false,modes:{regular:{state:'unknown'},map:{state:'unknown'}}};
      controls();throw error;
    }
    state.process=status.process;
    if(state.statusUnavailable)message('状态连接已恢复。');
    state.statusUnavailable=false;controls();return status;
  }
  async function saveCurrent(){validate();const result=await post('/api/config',payload());acceptConfig(result.config);await readStatus();message('配置已保存。');}
  async function refresh(initial=false){const [status,snapshot,records]=await Promise.all([readStatus(),api('/api/dashboard'),api('/api/records')]);state.snapshot=snapshot;state.records=records.records||[];if(initial)acceptConfig(status.config);if(initial||['overview','records','logs'].includes(state.page))render();else controls();}
  async function busy(action){if(state.busy)return;state.busy=true;controls();try{await action();}catch(error){message(error.message,true);}finally{state.busy=false;render();}}
  async function controlMode(action,mode){if(action==='start'&&state.dirty)await saveCurrent();const result=await post(`/api/${action}?mode=${mode}`);message(result.message);await refresh();}
  async function testGroup(map){if(state.dirty)await saveCurrent();const result=await post(map?'/api/test-map-qb':'/api/test-qb');const items=map?state.maps:state.qbs;for(const [index,item] of (result.targets||[]).entries()){const q=items[index];if(q)state.tests.set(nodeKey(q),{...item,ok:item.ok!==false,time:new Date().toLocaleTimeString('zh-CN')});}message('连接测试完成；结果是本次手动测试状态，非持续监控。');}
  const actions={
    refresh:()=>refresh(),
    'test-map':()=>testGroup(true),'test-qb':()=>testGroup(false),
    'add-map':()=>{state.maps.push(newMap());state.node=state.maps.length-1;state.nodePage=Math.floor(state.node/5);markDirty();},
    'add-qb':()=>{state.qbs.push({name:`qB ${state.qbs.length+1}`,host:'',port:8080,username:'',password:''});state.qb=state.qbs.length-1;state.qbPage=Math.floor(state.qb/5);markDirty();},
    'delete-map':()=>{if(!confirm('删除当前地图炮 qB 配置？不会删除 qB 中的种子，保存后才会生效。'))return;state.maps.splice(state.node,1);state.node=Math.max(0,Math.min(state.node,state.maps.length-1));markDirty();},
    'delete-qb':()=>{if(!confirm('删除当前常规 qB 配置？不会删除 qB 中的种子，保存后才会生效。'))return;state.qbs.splice(state.qb,1);state.qb=Math.max(0,Math.min(state.qb,state.qbs.length-1));markDirty();}
  };
  document.addEventListener('submit',event=>event.preventDefault());
  document.addEventListener('input',event=>{const el=event.target;if(el.dataset.config){state.draft[el.dataset.config]=el.value;markDirty();}if(el.dataset.qbField){const list=el.dataset.group==='map'?state.maps:state.qbs;const selected=el.dataset.group==='map'?state.node:state.qb;list[selected][el.dataset.qbField]=el.dataset.qbField==='port'?Number(el.value):el.value;markDirty();}if(el.dataset.mapRule){state.maps[state.node].rules[el.dataset.mapRule]=el.dataset.mapRule==='233_all'?el.value==='1':Number(el.value);markDirty();}});
  document.addEventListener('change',event=>{if(event.target.tagName==='SELECT')event.target.dispatchEvent(new Event('input',{bubbles:true}));});
  $('#content').addEventListener('toggle',event=>{const key=event.target.dataset.recordDetail;if(key){if(event.target.open)state.recordOpen.add(key);else state.recordOpen.delete(key);}},true);
  document.addEventListener('click',event=>{const el=event.target.closest('button');if(!el||el.disabled||state.busy)return;
    if(el.dataset.modeControl){busy(()=>controlMode(el.dataset.modeControl,el.dataset.mode));return;}
    if(el.dataset.page){state.page=el.dataset.page;render();return;}
    if(el.dataset.raw){if(state.raw.has(el.dataset.raw))state.raw.delete(el.dataset.raw);else state.raw.add(el.dataset.raw);render();return;}
    if(el.dataset.filter){state.filter=el.dataset.filter;state.logPage=0;render();return;}
    if(el.dataset.pageStep){state[el.dataset.kind==='records'?'recordPage':'logPage']+=Number(el.dataset.pageStep);render();return;}
    const group=el.dataset.group;const map=group==='map',list=map?state.maps:state.qbs,key=map?'node':'qb',pageKey=map?'nodePage':'qbPage';
    if(el.dataset.selectNode!==undefined){state[key]=Number(el.dataset.selectNode);render();return;}
    if(el.dataset.nodeStep){state[pageKey]+=Number(el.dataset.nodeStep);state[key]=state[pageKey]*5;render();return;}
    if(el.dataset.move){const index=state[key],dest=index+Number(el.dataset.move);[list[index],list[dest]]=[list[dest],list[index]];state[key]=dest;state[pageKey]=Math.floor(dest/5);markDirty();render();return;}
    if(el.dataset.action&&actions[el.dataset.action])busy(actions[el.dataset.action]);
  });
  $('#saveConfig').addEventListener('click',()=>busy(saveCurrent));
  $('#reloadConfig').addEventListener('click',()=>busy(async()=>{if(state.dirty&&!confirm('放弃未保存修改，并重新读取配置？'))return;await refresh(true);message('已重新读取配置。');}));
  $('#startWorker').addEventListener('click',()=>busy(()=>controlMode('start','all')));
  $('#stopWorker').addEventListener('click',()=>busy(()=>controlMode('stop','all')));
  window.addEventListener('beforeunload',event=>{if(state.dirty){event.preventDefault();event.returnValue='';}});
  if(document.body.dataset.acceptance==='true')$('#acceptanceNotice').hidden=false;
  $('#clock').textContent=new Date().toLocaleString('zh-CN');
  setInterval(()=>$('#clock').textContent=new Date().toLocaleString('zh-CN'),1000);
  let polling=false;
  setInterval(async()=>{if(polling||state.busy||!state.draft||document.hidden)return;polling=true;try{await refresh();}catch(error){message('自动刷新失败：'+error.message,true);}finally{polling=false;}},10000);
  refresh(true).catch(error=>message('初始化失败：'+error.message,true));
})();
