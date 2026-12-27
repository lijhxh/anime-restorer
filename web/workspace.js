'use strict';
let pipelineJobs=[],pipelineSig='',pipelinePolling=false;
const jobDrafts=new Map();
const pipelineStates={starting:'准备中',running:'运行中',pausing:'正在暂停',paused:'已暂停',interrupted:'可继续',completed:'本阶段完成',incomplete:'未完成',failed:'启动失败'};
const episodeStates={verified:'已验证',pending:'待处理',pending_validation:'待校验',failed:'失败',running:'处理中'};
const activePipeline=job=>['starting','running','pausing'].includes(job.state);
window.pipelineQueueLabels=new Map();

function showView(name){
  if(!['download','restore','concat'].includes(name))name='download';
  document.querySelectorAll('[data-view]').forEach(view=>view.classList.toggle('hidden',view.dataset.view!==name));
  document.querySelectorAll('[data-tab]').forEach(button=>{const yes=button.dataset.tab===name;button.classList.toggle('selected',yes);button.setAttribute('aria-pressed',String(yes));});
  history.replaceState(null,'','#'+name);
}
document.querySelectorAll('[data-tab]').forEach(button=>button.onclick=()=>showView(button.dataset.tab));
showView(location.hash.slice(1));
$('jobFilter').onchange=renderJobs;

function downloadParams(){
  const workflow=$('downloadWorkflow').value;
  return {url:$('animeUrl').value.trim(),stage:workflow==='download'?'download':'all',
    skip_restore:workflow==='original',concat_source:workflow==='original'?'original':'auto',
    resolution:$('downloadResolution').value,custom_edge:$('downloadResolution').value==='custom'?Number($('downloadCustomEdge').value):null,
    mode:$('downloadMode').value,output_name:$('pipelineOutputName').value.trim()||null,
    download_dir:$('downloadDir').value.trim()||null,concat_dir:$('pipelineOutputDir').value.trim()||null};
}
function downloadControls(){
  const workflow=$('downloadWorkflow').value;
  $('downloadRestoreOptions').classList.toggle('hidden',workflow!=='all');
  $('downloadCustomRow').classList.toggle('hidden',$('downloadResolution').value!=='custom');
  $('startDownload').disabled=!state.token||pipelineJobs.some(activePipeline);
  $('startDownload').textContent=pipelineJobs.some(activePipeline)?'已有流程运行中':workflow==='download'?'下载全部集数':workflow==='original'?'下载并拼接原片':'下载、修复并拼接';
}
['downloadWorkflow','downloadResolution'].forEach(id=>$(id).onchange=downloadControls);
async function pickDirectory(id){try{const result=await api('/api/pick-output',{});if(result.path)$(id).value=result.path;}catch(error){toast(error.message);}}
$('pickDownloadDir').onclick=()=>pickDirectory('downloadDir');
$('pickPipelineOutputDir').onclick=()=>pickDirectory('pipelineOutputDir');
$('downloadForm').onsubmit=async event=>{
  event.preventDefault();$('startDownload').disabled=true;
  try{
    const params=downloadParams();
    if(!params.url)return toast('请粘贴动漫播放页网址。');
    const job=await api('/api/pipeline/jobs',params);
    toast('已启动后台流程，集数与进度将在下方显示。');
    pipelineSig='';await refreshPipeline();
    document.getElementById('pipeline-'+job.id)?.scrollIntoView({behavior:'smooth',block:'nearest'});
  }catch(error){toast(error.message);}finally{downloadControls();}
};

function jobParams(job){return {...job.params,...(jobDrafts.get(job.id)||{})};}
function stageCaption(job){return job.params.stage==='download'?'下载':job.params.stage==='restore'?'修复':job.params.stage==='concat'?'拼接':job.params.skip_restore?'下载与拼接':'下载、修复与拼接';}
function resolutionCaption(value){return {original:'原始尺寸','1080p':'1080P','1440p':'2.5K','4k':'4K',custom:'自定义'}[value]||value;}
function renderPipeline(){
  const sig=JSON.stringify(pipelineJobs);
  if(sig===pipelineSig)return;
  pipelineSig=sig;
  const open=new Set([...document.querySelectorAll('#pipelineJobs details[open]')].map(el=>el.id));
  $('pipelineEmpty').classList.toggle('hidden',pipelineJobs.length>0);
  $('pipelineJobs').innerHTML=pipelineJobs.map(job=>{
    const count=job.counts,active=activePipeline(job),params=jobParams(job);
    const enough=count.discovered>0&&count.download===count.discovered;
    const repaired=enough&&count.restore===count.discovered;
    const final=job.results.find(row=>row.stage==='concat');
    let actions=active?`<button data-pipeline-action="pause" data-id="${job.id}" ${job.state==='pausing'?'disabled':''}>暂停流程</button>`:'';
    if(!active){
      if(['paused','interrupted','incomplete','failed'].includes(job.state))actions+=`<button class="main-action" data-pipeline-action="resume" data-id="${job.id}">继续 / 重试</button>`;
      if(count.download)actions+=`<button data-pipeline-action="import" data-id="${job.id}">导入已验证素材</button>`;
      actions+=`<button data-pipeline-action="download" data-id="${job.id}">更新 / 补齐下载</button>`;
      if(enough){actions+=`<button data-pipeline-action="restore" data-id="${job.id}">修复至 ${resolutionCaption(params.resolution)}</button><button data-pipeline-action="concat-original" data-id="${job.id}">拼接原片</button>`;}
      if(repaired)actions+=`<button data-pipeline-action="concat-restored" data-id="${job.id}">拼接修复结果</button>`;
    }
    if(final)actions+=`<a href="/api/pipeline/jobs/${job.id}/result">下载正式成品</a>`;
    const failed=job.episodes.filter(row=>row.download.state==='failed'||row.restore.state==='failed');
    const warning=failed.length?`${failed.length} 集有失败记录；请展开详情。缺集不会标记整部完成。`:(!active&&job.state!=='completed'?job.message:'');
    const settings=`<details class="advanced" id="settings-${job.id}"><summary>修复与拼接设置</summary><div class="inline-settings"><label>输出分辨率<select data-pipeline-resolution="${job.id}">${['original','1080p','1440p','4k','custom'].map(value=>`<option value="${value}" ${params.resolution===value?'selected':''}>${resolutionCaption(value)}</option>`).join('')}</select></label><label>自定义长边<input data-pipeline-edge="${job.id}" type="number" min="64" max="8192" value="${params.custom_edge||2560}"></label><label>模式<select data-pipeline-mode="${job.id}">${Object.keys(modeNames).map(value=>`<option value="${value}" ${params.mode===value?'selected':''}>${modeNames[value]}</option>`).join('')}</select></label><label>成品名称<input data-pipeline-name="${job.id}" maxlength="120" value="${esc(params.output_name||'')}" placeholder="留空自动命名"></label></div></details>`;
    const episodeRows=job.episodes.map(row=>`<tr><td>${String(row.number).padStart(3,'0')}</td><td>${episodeStates[row.download.state]||row.download.state}</td><td>${episodeStates[row.restore.state]||row.restore.state}</td><td>${esc(row.download.reason||row.restore.reason||'—')}</td></tr>`).join('');
    return `<article class="panel pipeline-card" id="pipeline-${job.id}"><div class="section-heading"><div class="pipeline-title"><div><h2 title="${esc(job.title)}">${esc(job.title)}</h2><div class="pipeline-url" title="${esc(job.url)}">${esc(job.url)}</div></div></div><span class="job-status pipeline-state ${job.state}">${active?stageCaption(job)+' · ':''}${pipelineStates[job.state]||job.state}</span></div><div class="pipeline-stats"><span>发现 <b>${count.discovered||'…'}</b> 集</span><span>已下载 <b>${count.downloaded}</b></span><span>输入已验证 <b>${count.download}</b></span><span>修复已验证 <b>${count.restore}</b></span>${job.concat_complete?'<span>整部拼接 <b>已验证</b></span>':''}</div><div class="pipeline-current">${esc(job.current)}</div>${job.manual_verification?'<div class="notice">需要手动验证：请在爬虫弹出的浏览器窗口完成验证码，程序会自动继续。</div>':''}${warning?`<p class="pipeline-warning">${esc(warning)}</p>`:''}<div class="pipeline-actions">${actions}</div>${final?`<p class="pipeline-path">正式成品：${esc(final.path)}</p>`:''}${!active?settings:''}<details class="advanced" id="details-${job.id}" data-pipeline-details="${job.id}"><summary>集数、日志与保存位置</summary><p class="pipeline-path">清单：${esc(job.manifest)}</p>${job.warnings.length?`<p class="pipeline-warning">${job.warnings.map(esc).join('<br>')}</p>`:''}<div class="pipeline-episodes"><table><thead><tr><th>集数</th><th>下载校验</th><th>修复校验</th><th>原因</th></tr></thead><tbody>${episodeRows}</tbody></table></div><pre class="pipeline-log" id="log-${job.id}">展开后读取最新日志…</pre></details></article>`;
  }).join('');
  for(const id of open){const el=document.getElementById(id);if(el)el.open=true;}
  document.querySelectorAll('[data-pipeline-details]').forEach(details=>{
    details.ontoggle=()=>{if(details.open)loadPipelineLog(details.dataset.pipelineDetails);};
    if(details.open)loadPipelineLog(details.dataset.pipelineDetails);
  });
}
async function loadPipelineLog(id){try{const row=await api('/api/pipeline/jobs/'+id);const pre=document.getElementById('log-'+id);if(pre)pre.textContent=row.log_tail||'暂无日志。';}catch(error){const pre=document.getElementById('log-'+id);if(pre)pre.textContent=error.message;}}
$('pipelineJobs').addEventListener('input',event=>{
  const target=event.target;
  const fields=[['pipelineResolution','resolution'],['pipelineEdge','custom_edge'],['pipelineMode','mode'],['pipelineName','output_name']];
  for(const [attribute,field] of fields){const id=target.dataset[attribute];if(!id)continue;const draft=jobDrafts.get(id)||{};draft[field]=field==='custom_edge'?Number(target.value):target.value;jobDrafts.set(id,draft);}
});
$('pipelineJobs').addEventListener('change',event=>{
  if(event.target.dataset.pipelineResolution){pipelineSig='';renderPipeline();}
});
$('pipelineJobs').onclick=async event=>{
  const button=event.target.closest('[data-pipeline-action]');if(!button)return;
  const id=button.dataset.id,action=button.dataset.pipelineAction,job=pipelineJobs.find(row=>row.id===id);if(!job)return;
  button.disabled=true;
  try{
    const prefix='/api/pipeline/jobs/'+id;
    if(action==='import'){addMedia(await api(prefix+'/import',{}));showView('restore');}
    else if(action==='pause'||action==='resume'){await api(prefix+'/'+action,{});}
    else{const params=jobParams(job);params.stage=action.startsWith('concat')?'concat':action;params.skip_restore=false;params.concat_source=action==='concat-restored'?'restored':'original';if(params.resolution!=='custom')params.custom_edge=null;await api(prefix+'/run',params);}
    pipelineSig='';await refreshPipeline();
  }catch(error){toast(error.message);}finally{button.disabled=false;}
};
async function refreshPipeline(){
  if(pipelinePolling)return;pipelinePolling=true;
  try{
    pipelineJobs=await api('/api/pipeline/jobs');
    $('pipelineError').classList.add('hidden');
    window.pipelineQueueLabels=new Map(pipelineJobs.flatMap(job=>job.queue_ids.map(id=>[id,job.title])));
    renderPipeline();downloadControls();
  }catch(error){$('pipelineError').textContent='下载流程无法连接：'+error.message;$('pipelineError').classList.remove('hidden');}
  finally{pipelinePolling=false;}
}
async function initializeWorkspace(){
  try{const data=await api('/api/bootstrap');const defaults=data.pipeline_defaults||{};$('downloadDir').value=defaults.download_dir||'';$('pipelineOutputDir').value=defaults.concat_dir||'';if(!data.capabilities?.pipeline){$('startDownload').disabled=true;$('pipelineError').textContent='请重启本地服务以启用网址下载。';$('pipelineError').classList.remove('hidden');return;}await refreshPipeline();}
  catch(error){$('pipelineError').textContent=error.message;$('pipelineError').classList.remove('hidden');}
  setInterval(refreshPipeline,2000);
}
initializeWorkspace();
