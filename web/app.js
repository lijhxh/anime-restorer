'use strict';
const $ = id => document.getElementById(id);
const state = {token:'', media:[], selected:new Set(), active:null, resolution:'4k', jobs:[], output:'', ready:false, previewId:null, previewKey:null, busy:false, outputNames:{}, namingReady:false, concat:[], concatReady:false};
const modeNames={balanced:'动漫 · 均衡',detailed:'动漫 · 精细',game:'游戏 · 写实纹理'};
const concatMethods={smart:'智能合并',encode:'统一转码'};
const modeNotes={balanced:'轻量动漫视频模型，适合长视频。兼顾边缘清晰度与处理速度。',detailed:'适合动漫插图与精细线条，耗时更长。视频建议先预览，观察纹理与闪烁。',game:'通用纹理模型，适合写实游戏截图与录屏。风格化游戏也可尝试动漫模式。'};
const statusNames={queued:'排队中',running:'处理中',pausing:'等待暂停',paused:'已暂停',cancelling:'等待取消',cancelled:'已取消',failed:'处理失败',completed:'已完成'};
const esc = value => String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let toastTimer;
function toast(message){$('toast').textContent=message;$('toast').classList.remove('hidden');clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').classList.add('hidden'),6500);}
async function api(path,body){const response=await fetch(path,{method:body===undefined?'GET':'POST',headers:body===undefined?{}:{'Content-Type':'application/json','X-Session-Token':state.token},body:body===undefined?undefined:JSON.stringify(body)});let data;try{data=await response.json();}catch{throw Error('本地服务返回异常，请查看启动窗口。');}if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:'参数无效，请检查输入。');return data;}
const activeMedia=()=>state.media.find(m=>m.id===state.active);
function duration(seconds){if(seconds==null||!Number.isFinite(seconds))return '估算中';seconds=Math.max(0,Math.round(seconds));if(seconds<60)return `${seconds} 秒`;if(seconds<3600)return `${Math.floor(seconds/60)} 分 ${seconds%60} 秒`;return `${Math.floor(seconds/3600)} 小时 ${Math.round(seconds%3600/60)} 分`;}
function dims(media){const edges={original:null,'1080p':1920,'1440p':2560,'4k':3840,custom:Number($('customEdge').value)};const edge=edges[state.resolution];const scale=edge?edge/Math.max(media.width,media.height):1;return [media.width,media.height].map(n=>{const size=Math.round(n*scale);return media.kind==='video'?Math.max(2,Math.round(size/2)*2):Math.max(1,size);});}
function currentKey(media=activeMedia()){return media?JSON.stringify([media.id,state.resolution,Number($('customEdge').value),$('mode').value,Number($('previewStart').value)]):null;}
function jobKey(task){return JSON.stringify([task.media.id,task.settings.resolution,task.settings.custom_edge,task.settings.mode,task.settings.preview_start]);}
function updateSettings(){
  document.querySelectorAll('[data-resolution]').forEach(b=>{const selected=b.dataset.resolution===state.resolution;b.classList.toggle('selected',selected);b.setAttribute('aria-pressed',String(selected));});
  $('customRow').classList.toggle('hidden',state.resolution!=='custom');$('modeNote').textContent=modeNotes[$('mode').value];
  const media=activeMedia();
  if(media){const target=dims(media);$('sourceSize').textContent=`${media.width} × ${media.height}`;$('targetSize').textContent=`${target[0]} × ${target[1]}`;$('previewStart').disabled=media.kind!=='video';$('previewStart').max=Math.max(0,media.duration-.01);const smaller=target[0]<media.width||target[1]<media.height;$('sizeNote').textContent=smaller?'当前目标小于原图：AI 修复后会缩小到所选尺寸。':state.resolution==='original'?'经过 AI 修复后恢复原始尺寸，不改变画面比例。':'保持原画面比例，不裁剪、不拉伸；视频尺寸自动取偶数。';}
  else{$('sourceSize').textContent='原始尺寸 —';$('targetSize').textContent='选择素材';$('sizeNote').textContent='选择素材后显示目标尺寸，保持画面比例。';}
  $('outputName').disabled=!media||!state.namingReady;
  const typedName=media?(state.outputNames[media.id]||''):'';
  if($('outputName').value!==typedName)$('outputName').value=typedName;
  updateNameHint();
  $('previewBtn').disabled=!media||!state.ready||state.busy;$('startBtn').disabled=!state.selected.size||!state.ready||state.busy;
  $('startBtn').innerHTML=`${state.selected.size?`开始修复 · ${state.selected.size} 个文件`:'开始修复'} <span>↗</span>`;
  if(state.previewKey&&state.previewKey!==currentKey()){$('previewBadge').textContent='设置已变更 · 请重新预览';$('estimate').textContent='当前设置与预览不同，旧预览及耗时估算已失效。';}else if(state.previewKey){const task=state.jobs.find(t=>t.id===shownPreview&&jobKey(t)===state.previewKey);if(task){$('previewBadge').textContent='预览已完成';$('estimate').textContent=previewEstimate(task);}}else{$('previewBadge').textContent='真实模型预览';}
  renderConcat();
}
function updateNameHint(){
  const media=activeMedia();
  if(!state.namingReady){$('outputNameHint').textContent='请重启工具并刷新页面，启用自定义文件名。';return;}
  if(!media){$('outputNameHint').textContent='选中素材后命名；批量可逐个点击素材分别设置。';return;}
  const value=(state.outputNames[media.id]||'').trim().replace(/\.(png|jpg|jpeg|webp|mp4|mkv|mov|avi|webm|m4v)$/i,'');
  $('outputNameHint').textContent=value?`将保存为 ${value}.${media.kind==='image'?'png':'mp4'}；重名自动加编号。`:'留空使用默认名称；图片为 .png，视频为 .mp4。批量可分别命名。';
}
$('outputName').addEventListener('input',()=>{if(state.active)state.outputNames[state.active]=$('outputName').value;updateNameHint();});
function renderSources(){
  $('sourceCount').textContent=`${state.media.length} 个素材 · 已选 ${state.selected.size} 个`;$('clearSources').classList.toggle('hidden',!state.media.length);
  $('sourceList').innerHTML=state.media.map(m=>`<div class="source-card ${state.active===m.id?'active':''}" data-media="${m.id}" tabindex="0" role="group" aria-label="${esc(m.name)}"><input type="checkbox" data-check="${m.id}" ${state.selected.has(m.id)?'checked':''} aria-label="选择 ${esc(m.name)}"><img class="source-thumb" src="/api/media/${m.id}/thumbnail" alt="" loading="lazy"><div class="source-copy"><strong title="${esc(m.path)}">${esc(m.name)}</strong><small>${m.kind==='image'?'图片':'视频'} · ${m.width} × ${m.height}${m.kind==='video'?` · ${duration(m.duration)} · ${Number(m.fps.includes('/')?m.fps.split('/').reduce((a,b)=>a/b):m.fps).toFixed(2)} fps`:''}</small>${m.warnings.length?`<div class="source-warnings">${m.warnings.map(esc).join('<br>')}</div>`:''}</div><button class="remove" data-remove="${m.id}" aria-label="移除 ${esc(m.name)}">×</button></div>`).join('');
  updateSettings();
}
function addMedia(data){for(const media of data.media){if(!state.media.some(x=>x.path===media.path&&JSON.stringify(x.fingerprint)===JSON.stringify(media.fingerprint))){state.media.push(media);state.selected.add(media.id);state.active=media.id;}}renderSources();if(data.errors.length)toast(data.errors.map(x=>`${x.path}: ${x.message}`).join('\n'));else if(data.media.length)toast(`已导入 ${data.media.length} 个文件`);}
async function importing(fn){if(state.busy)return;state.busy=true;$('pickFiles').disabled=true;updateSettings();try{addMedia(await fn());}catch(e){toast(e.message);}finally{state.busy=false;$('pickFiles').disabled=false;updateSettings();}}
$('pickFiles').onclick=()=>importing(()=>api('/api/pick-files',{}));
$('importPaths').onclick=()=>{const paths=$('paths').value.split(/\r?\n/).map(x=>x.trim().replace(/^"|"$/g,'')).filter(Boolean);if(!paths.length)return toast('请先填写文件完整路径。');importing(()=>api('/api/media/analyze',{paths}));};
$('sourceList').onclick=e=>{const remove=e.target.closest('[data-remove]');if(remove){state.media=state.media.filter(m=>m.id!==remove.dataset.remove);state.selected.delete(remove.dataset.remove);delete state.outputNames[remove.dataset.remove];if(state.active===remove.dataset.remove)state.active=state.media[0]?.id||null;renderSources();return;}const check=e.target.closest('[data-check]');if(check){check.checked?state.selected.add(check.dataset.check):state.selected.delete(check.dataset.check);updateSettings();$('sourceCount').textContent=`${state.media.length} 个素材 · 已选 ${state.selected.size} 个`;return;}const card=e.target.closest('[data-media]');if(card){state.active=card.dataset.media;renderSources();}};
$('sourceList').onkeydown=e=>{if(e.target.matches('[data-media]')&&(e.key==='Enter'||e.key===' ')){e.preventDefault();state.active=e.target.dataset.media;renderSources();}};
$('clearSources').onclick=()=>{state.media=[];state.selected.clear();state.active=null;state.outputNames={};renderSources();};
document.querySelectorAll('[data-resolution]').forEach(b=>b.onclick=()=>{state.resolution=b.dataset.resolution;updateSettings();});
['customEdge','mode','previewStart'].forEach(id=>$(id).addEventListener('input',updateSettings));
$('pickOutput').onclick=async()=>{try{const data=await api('/api/pick-output',{});if(data.path){state.output=data.path;$('outputPath').textContent=data.path;$('outputPath').title=data.path;}}catch(e){toast(e.message);}};
async function create(preview){
  if(state.busy)return;
  const custom=Number($('customEdge').value),start=Number($('previewStart').value);
  if(state.resolution==='custom'&&(!Number.isInteger(custom)||custom<64||custom>8192))return toast('自定义长边请输入 64～8192 的整数。');
  if(!Number.isFinite(start)||start<0)return toast('预览起点请输入非负秒数。');
  const ids=preview?[state.active]:[...state.selected];if(!ids.length||!ids[0])return;
  state.busy=true;updateSettings();
  try{const tasks=await api('/api/tasks',{media_ids:ids,resolution:state.resolution,custom_edge:custom,mode:$('mode').value,preview,preview_start:start,output_dir:state.output,output_names:preview?{}:Object.fromEntries(ids.map(id=>[id,state.outputNames[id]||'']))});
    if(preview){state.previewId=tasks[0].id;state.previewKey=jobKey(tasks[0]);$('previewBadge').textContent='预览已加入处理队列';$('estimate').textContent='正在等待真实模型结果。若有任务运行中，预览会依次处理。';}
    toast(preview?'预览任务已创建，完成后会自动显示对比。':`已将 ${tasks.length} 个文件加入修复队列。`);await poll();if($('queuePanel'))$('queuePanel').open=true;$('jobs').scrollIntoView({behavior:'smooth',block:'nearest'});
  }catch(e){toast(e.message);}finally{state.busy=false;updateSettings();}
}
$('previewBtn').onclick=()=>create(true);$('startBtn').onclick=()=>create(false);
function concatPool(){
  const items=[];
  state.media.forEach(m=>{if(m.kind==='video')items.push({key:'media:'+m.id,type:'media',id:m.id,name:m.name,width:m.width,height:m.height,seconds:m.duration,detail:`素材 · ${m.width} × ${m.height} · ${duration(m.duration)}`});});
  // Only full results qualify: a preview holds a few seconds of footage, and a result whose
  // file was moved or deleted would either produce a wrong clip or fail. Neither is offered.
  state.jobs.forEach(t=>{const m=t.media||{};
    if(typeof window!=='undefined'&&window.pipelineQueueLabels?.has(t.id))return;
    if(t.state!=='completed'||t.preview||!t.output||t.output_missing||m.kind!=='video')return;
    items.push({key:'task:'+t.id,type:'task',id:t.id,name:`${t.output_name?.startsWith('pipeline-')?m.name:t.output_name||m.name} · ${t.kind==='concat'?'拼接结果':'修复结果'}`,width:t.target[0],height:t.target[1],seconds:m.duration,detail:`已完成任务 · ${t.target[0]} × ${t.target[1]} · ${duration(m.duration)}`});});
  return items;
}
// Records the pool leaves out because their files are gone — surfaced so nothing silently disappears.
function missingClips(){
  return state.jobs.filter(t=>{const m=t.media||{};return t.state==='completed'&&m.kind==='video'&&(t.preview||t.output_missing||!t.output);});
}
let concatSig='',concatRestored=false;
const concatDraftKey='anime-restorer:concat-draft';
function saveConcatDraft(){try{localStorage.setItem(concatDraftKey,JSON.stringify(state.concat.map(c=>c.key)));}catch(e){}}
async function restoreConcatDraft(){
  concatRestored=false;
  let saved=[];
  try{const raw=JSON.parse(localStorage.getItem(concatDraftKey)||'[]');if(Array.isArray(raw))saved=raw;}catch(e){}
  saved=saved.filter(key=>typeof key==='string').slice(0,100);
  const ids=[...new Set(saved.filter(key=>key.startsWith('media:')).map(key=>key.slice(6)))];
  const missing=ids.filter(id=>!state.media.some(m=>m.id===id));
  if(missing.length){
    // Restore stored IDs only after the server verifies the files still exist
    // and match their original fingerprints. A network failure keeps the draft.
    const data=await api('/api/media/restore',{media_ids:missing});
    for(const media of data.media){
      if(!state.media.some(m=>m.id===media.id)){state.media.push(media);state.selected.add(media.id);}
    }
    if(!state.active)state.active=state.media[0]?.id||null;
    renderSources();
  }
  const byKey=new Map(concatPool().map(c=>[c.key,c]));
  state.concat=saved.map(key=>byKey.get(key)).filter(Boolean);
  const dropped=saved.length-state.concat.length;
  concatRestored=true;concatSig='';renderConcat();
  if(dropped>0)toast(`拼接列表里有 ${dropped} 段视频已不在素材或已完成任务中，已自动移除。`);
}
function renderConcat(){
  const pool=concatPool();
  // A clip that left the素材列表 would fail at submit time, so drop it here (only when the pool loaded).
  const keys=new Set(pool.map(c=>c.key));state.concat=state.concat.filter(c=>keys.has(c.key));
  const sig=JSON.stringify([state.concat.map(c=>c.key),pool.map(c=>c.key),state.ready,state.busy,state.concatReady,missingClips().map(t=>t.id)]);
  if(sig===concatSig)return;concatSig=sig;
  if(concatRestored)saveConcatDraft();
  const chosen=new Set(state.concat.map(c=>c.key)),available=pool.filter(c=>!chosen.has(c.key)),hidden=missingClips();
  const note=hidden.length?`<p class="concat-note">${hidden.length} 条预览或失效记录已隐藏，可在队列筛选“全部记录”查看。</p>`:'';
  $('concatPool').innerHTML=(available.length?available.map(c=>`<button class="concat-chip" data-add="${esc(c.key)}"><i>＋</i><span><strong>${esc(c.name)}</strong><small>${esc(c.detail)}</small></span></button>`).join(''):`<div class="concat-blank">${pool.length?'可加入的片段已全部在下面的列表中。需要更多片段，点「＋ 导入视频」，或把新完成的视频任务结果加入。':'还没有可加入的视频。点「＋ 导入视频」选择本地视频，或完成一个视频修复任务后把结果加入。'}</div>`)+note;
  $('concatSelected').innerHTML=state.concat.length?state.concat.map((c,i)=>`<div class="concat-item"><span class="concat-index">${i+1}</span><span class="concat-copy"><strong>${esc(c.name)}</strong><small>${esc(c.detail)}</small></span><span class="concat-tools"><button data-move="up" data-i="${i}" ${i?'':'disabled'} aria-label="上移 ${esc(c.name)}">↑</button><button data-move="down" data-i="${i}" ${i<state.concat.length-1?'':'disabled'} aria-label="下移 ${esc(c.name)}">↓</button><button data-drop="${i}" aria-label="移除 ${esc(c.name)}">✕</button></span></div>`).join(''):'<div class="concat-blank">从上面加入至少两段视频。</div>';
  $('clearConcat').classList.toggle('hidden',!state.concat.length);
  const first=state.concat[0];
  $('concatTotal').textContent=state.concat.length?`共 ${state.concat.length} 段 · 合计 ${duration(state.concat.reduce((a,c)=>a+Number(c.seconds||c.duration||0),0))} · 画布 ${first.width} × ${first.height}`:'';
  $('startConcat').disabled=state.concat.length<2||!state.ready||state.busy;
  $('startConcat').innerHTML=`开始拼接${state.concat.length>1?` · ${state.concat.length} 段`:''} <span>↗</span>`;
}
$('concatPool').onclick=e=>{const button=e.target.closest('[data-add]');if(!button)return;const item=concatPool().find(c=>c.key===button.dataset.add);if(item){state.concat.push(item);renderConcat();}};
$('concatSelected').onclick=e=>{const move=e.target.closest('[data-move]'),drop=e.target.closest('[data-drop]');if(move){const i=Number(move.dataset.i),j=move.dataset.move==='up'?i-1:i+1;if(j<0||j>=state.concat.length)return;[state.concat[i],state.concat[j]]=[state.concat[j],state.concat[i]];renderConcat();return;}if(drop){state.concat.splice(Number(drop.dataset.drop),1);renderConcat();}};
$('clearConcat').onclick=()=>{state.concat=[];renderConcat();};
$('concatImport').onclick=async()=>{
  if(state.busy)return toast('正在导入，请稍候。');
  const before=new Set(state.media.map(m=>m.id));
  await importing(()=>api('/api/pick-files',{}));
  const fresh=concatPool().filter(c=>c.type==='media'&&!before.has(c.id));
  if(!fresh.length)return;
  const chosen=new Set(state.concat.map(c=>c.key));
  const appended=fresh.filter(c=>!chosen.has(c.key));
  state.concat.push(...appended);
  renderConcat();
  if(appended.length)toast(`已把导入的 ${appended.length} 段视频加入拼接列表。`);
};
$('startConcat').onclick=async()=>{
  if(state.busy)return;
  if(state.concat.length<2)return toast('拼接至少需要两个视频片段。');
  state.busy=true;updateSettings();
  try{const task=await api('/api/concat',{clips:state.concat.map(c=>c.type==='task'?{task_id:c.id}:{media_id:c.id}),method:$('concatMethod').value,output_dir:state.output,output_name:$('concatName').value});
    toast(`已加入拼接队列：${state.concat.length} 段视频。`);await poll();$('concatSelected').scrollIntoView({behavior:'smooth',block:'nearest'});
  }catch(e){toast(e.message);}finally{state.busy=false;updateSettings();}
};
let queueActiveBefore=false;
function renderJobs(){
  const queueActive=state.jobs.some(t=>['running','queued','pausing'].includes(t.state));
  if(queueActive&&!queueActiveBefore&&$('queuePanel'))$('queuePanel').open=true;
  queueActiveBefore=queueActive;
  const queueFilter=$('jobFilter')?.value||'all';
  const pipelineLabels=typeof window==='undefined'?null:window.pipelineQueueLabels;
  const filtered=state.jobs.filter(t=>queueFilter==='active'?['queued','running','pausing','cancelling'].includes(t.state):queueFilter==='failed'?['failed','paused','cancelled'].includes(t.state):true);
  const visible=queueFilter==='recent'?filtered.slice(0,8):filtered;
  $('jobCount').textContent=state.jobs.length;$('jobEmpty').classList.toggle('hidden',visible.length>0);
  $('jobs').innerHTML=visible.map(t=>{
    const stateName=statusNames[t.state]||t.state, running=t.state==='running';
    const pipelineTask=pipelineLabels?.has(t.id);
    let actions='';
    const gone=!!t.source_missing,noResult=!!t.output_missing;
    if(['running','queued'].includes(t.state))actions+=`<button data-action="pause" data-id="${t.id}">暂停</button>`;
    if(['paused','failed','cancelled'].includes(t.state)&&!gone)actions+=`<button data-action="resume" data-id="${t.id}">继续</button>`;
    if(['running','pausing','queued','paused','failed'].includes(t.state))actions+=`<button data-action="cancel" data-id="${t.id}">取消</button>`;
    if(t.state==='completed'&&!noResult){if((t.preview||t.media.kind==='image')&&!gone)actions+=`<button data-action="view" data-id="${t.id}">查看对比</button>`;if(t.kind==='concat')actions+=`<a href="/api/tasks/${t.id}/result" target="_blank" rel="noopener">播放结果 ↗</a>`;actions+=`<a href="/api/tasks/${t.id}/result?download=true">${pipelineTask?'下载中间结果':'下载结果'}</a>`;}
    if(['completed','paused','failed','cancelled'].includes(t.state))actions+=`<button data-action="clean" data-id="${t.id}">清理缓存</button>`;
    if(['completed','paused','failed','cancelled','queued'].includes(t.state))actions+=`<button data-action="remove" data-id="${t.id}">移除记录</button>`;
    const join=t.kind==='concat';
    const warn=`${gone?' · <span class="job-warn">源文件已移动或删除</span>':''}${noResult?' · <span class="job-warn">结果文件已不在</span>':''}`;
    const shared=`${pipelineLabels?.has(t.id)?' · 正式成品见网址下载任务':''}${warn}${t.active_seconds?` · 已用 ${duration(t.active_seconds)}`:''}${t.output?`<br><span title="${esc(t.output)}">保存于 ${esc(t.output)}</span>`:''}`;
    const pipelineTitle=pipelineLabels?.get(t.id);
    const displayName=pipelineTitle?pipelineTitle+' · '+(join?'拼接中间结果':'修复中间结果'):t.media.name;
    const title=`${t.preview?'◉ 预览 · ':''}${join?'⇉ 拼接 · ':''}${esc(displayName)}`;
    const meta=join?`${t.target[0]} × ${t.target[1]} · ${t.clip_count} 段 · 合计 ${duration(t.media.duration)} · ${concatMethods[t.settings.method]||''}${shared}`
      :`${t.target[0]} × ${t.target[1]} · ${esc(modeNames[t.settings.mode])} · ${t.media.kind==='video'?(t.encoder==='h264_nvenc'?'GPU 编码':'CPU 编码'):'PNG'}${t.output_name?` · 输出名：${esc(t.output_name)}.${t.media.kind==='image'?'png':'mp4'}`:''}${shared}`;
    return `<article class="job"><div class="job-header"><div><div class="job-name">${title}</div><div class="job-meta">${meta}</div></div><span class="job-status ${esc(t.state)}">${stateName}</span></div><div class="progress-track"><div class="progress-fill" style="width:${Math.min(100,Math.max(0,t.progress))}%"></div></div><div class="job-bottom"><div class="job-message">${esc(t.message)}${running&&t.rate?` · ${t.rate.toFixed(2)} fps · 预计剩余 ${duration(t.eta)}`:''}${running?` · ${Math.round(t.progress)}%`:''}</div><div class="job-actions">${actions}</div></div></article>`;
  }).join('');
  renderConcat();
}
let shownPreview=null;
function previewEstimate(task){if(task.preview&&task.media.kind==='video'&&task.active_seconds){const length=Math.min(5,task.media.duration-task.settings.preview_start);return `此片段处理耗时 ${duration(task.active_seconds)}；同设置下整段预计约 ${duration(task.active_seconds/length*task.media.duration)}。复杂场景与编码会影响实际耗时。`;}return '拖动分隔线比较效果，也可打开完整画面检查细节。';}
function showComparison(task){
  if($('previewPanel'))$('previewPanel').open=true;
  shownPreview=task.id;state.previewKey=jobKey(task);$('previewEmpty').classList.add('hidden');$('comparison').classList.remove('hidden');
  const image=task.media.kind==='image';$('imageCompare').classList.toggle('hidden',!image);$('videoCompare').classList.toggle('hidden',image);
  $('beforeVideo').pause();$('afterVideo').pause();
  if(image){$('beforeImage').src=`/api/tasks/${task.id}/original`;$('afterImage').src=`/api/tasks/${task.id}/result`;}
  else{$('beforeVideo').src=`/api/tasks/${task.id}/original`;$('afterVideo').src=`/api/tasks/${task.id}/result`;}
  $('previewInfo').textContent=`${task.media.name} · ${task.target[0]} × ${task.target[1]} · ${modeNames[task.settings.mode]}`;
  $('previewFull').href=`/api/tasks/${task.id}/result`;$('previewBadge').textContent='预览已完成';
  $('estimate').textContent=previewEstimate(task);
  updateSettings();
}
$('jobs').onclick=async e=>{const button=e.target.closest('[data-action]');if(!button)return;const id=button.dataset.id,action=button.dataset.action;if(action==='view'){showComparison(state.jobs.find(x=>x.id===id));$('comparison').scrollIntoView({behavior:'smooth',block:'center'});return;}if(action==='clean'&&!confirm('清理此任务的分段和临时文件？原素材与最终结果不会删除，但未完成任务将需要从头处理。'))return;if(action==='remove'&&!confirm('移除这条任务记录？只会删除该任务的临时分段，源文件和已保存的结果文件都不会被删除。未完成的任务移除后无法再继续。'))return;button.disabled=true;try{await api(`/api/tasks/${id}/${action}`,{});await poll();}catch(err){toast(err.message);}finally{button.disabled=false;}};
$('compareSlider').oninput=e=>{const n=e.target.value;$('beforeClip').style.clipPath=`inset(0 ${100-n}% 0 0)`;$('compareLine').style.left=`${n}%`;};
const before=$('beforeVideo'),after=$('afterVideo');
after.addEventListener('play',()=>{before.currentTime=after.currentTime;before.play().catch(()=>{});});after.addEventListener('pause',()=>before.pause());after.addEventListener('seeking',()=>{before.currentTime=after.currentTime;});after.addEventListener('ratechange',()=>{before.playbackRate=after.playbackRate;});after.addEventListener('timeupdate',()=>{if(Math.abs(before.currentTime-after.currentTime)>.25)before.currentTime=after.currentTime;});
$('helpBtn').onclick=()=>$('help').showModal();$('closeHelp').onclick=()=>$('help').close();
let polling=false;
async function poll(){if(polling)return;polling=true;try{state.jobs=await api('/api/tasks');$('connection').classList.add('hidden');renderJobs();const preview=state.jobs.find(x=>x.id===state.previewId);if(preview?.state==='completed'&&shownPreview!==preview.id)showComparison(preview);if(preview?.state==='failed'){$('previewBadge').textContent='预览失败 · 请查看队列原因';}}catch(e){$('connection').textContent='无法连接本地服务。请确认启动窗口仍在运行；恢复连接后任务状态会自动刷新。';$('connection').classList.remove('hidden');}finally{polling=false;}}
async function boot(){try{const data=await api('/api/bootstrap');state.token=data.token;state.namingReady=!!data.capabilities?.output_names;state.concatReady=!!data.capabilities?.concat;$('concatPanel').classList.toggle('hidden',!state.concatReady);state.output=data.output_dir;state.ready=data.environment.ready;$('gpuName').textContent=data.environment.gpu;$('envNote').textContent=data.environment.note;$('readyBadge').textContent=state.ready?'引擎就绪':'需要安装';$('outputPath').textContent=state.output;$('outputPath').title=state.output;if(!state.ready)toast('请先运行 install.bat 完成环境安装，再重新启动。');updateSettings();await poll();await restoreConcatDraft();}catch(e){toast(e.message);$('readyBadge').textContent='连接失败';}setInterval(poll,1500);}
boot();
