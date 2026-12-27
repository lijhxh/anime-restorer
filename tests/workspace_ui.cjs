const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
(async()=>{
 const url=process.argv[2],output=process.argv[3];
 fs.mkdirSync(output,{recursive:true});
 const browser=await chromium.launch({channel:'msedge',headless:true});
 try{
  const page=await browser.newPage({viewport:{width:1440,height:1000}});
  const errors=[];page.on('pageerror',error=>errors.push(error.message));
  await page.goto('http://127.0.0.1:8766');
  await page.waitForFunction(()=>state.token&&document.getElementById('downloadDir').value);
  assert(await page.locator('#view-download').isVisible());
  assert(!(await page.locator('#view-restore').isVisible()));
  await page.screenshot({path:path.join(output,'download-empty-desktop.png'),fullPage:true});
  // A real download request via the UI, with only owned local test media.
  await page.locator('#animeUrl').fill(url);
  await page.locator('summary').filter({hasText:'保存位置与输出名称'}).click();
  await page.locator('#downloadDir').fill(path.join(output,'downloads'));
  await page.locator('#pipelineOutputDir').fill(path.join(output,'concat'));
  const createdResponse=page.waitForResponse(response=>response.url().endsWith('/api/pipeline/jobs')&&response.request().method()==='POST');
  await page.locator('#startDownload').click();
  const created=await (await createdResponse).json();
  assert(created.id,JSON.stringify(created));
  const jobId=created.id,card=page.locator('#pipeline-'+jobId);
  await page.waitForFunction(id=>{const row=pipelineJobs.find(job=>job.id===id);return row&&!activePipeline(row);},jobId,{timeout:150000});
  const downloaded=await page.evaluate(id=>pipelineJobs.find(job=>job.id===id),jobId);
  assert.equal(downloaded.state,'completed',downloaded.current);
  assert.equal(downloaded.counts.download,3);
  await page.reload();
  await page.waitForFunction(id=>pipelineJobs.some(job=>job.id===id&&job.counts.download===3),jobId);
  await card.locator('[data-pipeline-details] summary').click();
  await page.waitForFunction(id=>document.getElementById('log-'+id).textContent.includes('[统计]'),jobId);
  await card.locator('[data-pipeline-details] summary').click();
  await card.locator('[data-pipeline-action="concat-original"]').click();
  await page.waitForFunction(id=>pipelineJobs.some(job=>job.id===id&&job.params.stage==='concat'&&job.state==='completed'),jobId,{timeout:120000});
  assert(await card.locator('a[href$="/result"]').filter({hasText:'下载正式成品'}).isVisible());
  await page.screenshot({path:path.join(output,'download-completed-desktop.png'),fullPage:true});
  await card.locator('[data-pipeline-action="import"]').click();
  await page.locator('#view-restore').waitFor({state:'visible'});
  assert.equal(await page.locator('.source-card').count(),3);
  await page.locator('[data-resolution="1080p"]').click();
  assert.equal(await page.locator('#targetSize').textContent(),'1920 × 1280');
  await page.locator('#outputName').fill('我的修复输出');
  await page.locator('.source-card').first().click();
  await page.locator('.source-card').last().click();
  assert.equal(await page.locator('#outputName').inputValue(),'我的修复输出');
  assert.equal(await page.locator('#sizeNote').count(),1);
  assert.equal(await page.locator('#mode').count(),1);
  await page.locator('#previewPanel summary').click();
  assert(await page.locator('#previewBtn').isVisible());
  await page.locator('#previewPanel summary').click();
  await page.screenshot({path:path.join(output,'restore-desktop.png'),fullPage:true});
  await page.locator('#tab-concat').click();
  await page.locator('[data-add^="media:"]').first().click();
  await page.locator('[data-add^="media:"]').first().click();
  assert.equal(await page.locator('.concat-item').count(),2);
  assert(!(await page.locator('#startConcat').isDisabled()));
  await page.locator('[data-move="up"]').last().click();
  await page.locator('#clearConcat').click();
  assert(await page.locator('#startConcat').isDisabled());
  await page.locator('#queuePanel').evaluate(element=>element.open=true);
  await page.locator('#jobFilter').selectOption('all');
  assert((await page.locator('#jobs .job').count())>0);
  await page.locator('#jobFilter').selectOption('active');
  assert.equal(await page.locator('#jobs .job').count(),0);
  await page.locator('#jobFilter').selectOption('recent');
  assert((await page.locator('#jobs .job').count())<=8);
  const metrics=[];
  // Also exercise long names, and every tab at narrow widths.
  await page.evaluate(()=>{state.media[0].name='中文长文件名'.repeat(35)+'.mp4';renderSources();});
  for(const width of [1440,1024,768,390]){
   await page.setViewportSize({width,height:1000});
   for(const tab of ['download','restore','concat']){
    await page.locator('#tab-'+tab).click();
    const overflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1);
    assert(!overflow,`横向溢出：${width} ${tab}`);
    metrics.push({width,tab,overflow});
    if(width===390)await page.screenshot({path:path.join(output,tab+'-mobile.png'),fullPage:true});
   }
  }
  await page.locator('#helpBtn').click();assert(await page.locator('#help').isVisible());await page.locator('#closeHelp').click();
  assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(output,'ui-verification.json'),JSON.stringify({passed:true,metrics,errors},null,2));
  console.log('网页真实下载、刷新恢复、原片拼接、导入、设置切换、拼接顺序、筛选和 4 种宽度检查通过。');
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
