const {chromium}=require('playwright');
const assert=require('node:assert/strict');
const fs=require('node:fs');
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:true});
 try{
 const page=await browser.newPage();
 await page.route('**/api/tasks',route=>route.fulfill({json:[]}));
 await page.route('**/api/media/layout-*/thumbnail',route=>route.fulfill({contentType:'image/svg+xml',body:'<svg xmlns="http://www.w3.org/2000/svg" width="68" height="44"><rect width="68" height="44" fill="#243b42"/></svg>'}));
 await page.goto('http://127.0.0.1:8766');
 await page.waitForFunction(()=>state.namingReady);
 const names=['正在播放《动漫》第01集_高清1080P在线观看平台_高清免费完整视频_动漫播放器'.repeat(3)+'.mp4','VeryLongUnbrokenVideoFilename'.repeat(9)+'.mp4'];
 await page.evaluate(names=>addMedia({media:names.map((name,i)=>({id:`layout-${i}`,name,path:`D:\\视频\\${name}`,fingerprint:{size:i},kind:'video',width:1920,height:1080,duration:1422,fps:'24000/1001',warnings:['检测到可能的可变帧率：输出按原平均帧率转换为固定帧率。']})),errors:[]}),names);
 const results=[];
 for(const width of [1797,1440,1024,768,760,390]){
  await page.setViewportSize({width,height:1100});
  const metrics=await page.evaluate(()=>{
   const rect=e=>{const r=e.getBoundingClientRect();return {left:r.left,right:r.right,width:r.width};};
   const main=rect(document.querySelector('.main-column'));
   return {width:innerWidth,document:document.documentElement.scrollWidth,main,settings:rect(document.querySelector('.settings-panel')),panels:[...document.querySelectorAll('.main-column>.panel')].map(rect),cards:[...document.querySelectorAll('.source-card')].map(e=>({rect:rect(e),remove:rect(e.querySelector('.remove')),thumb:rect(e.querySelector('.source-thumb')),nameWidth:e.querySelector('strong').clientWidth,nameScroll:e.querySelector('strong').scrollWidth,title:e.querySelector('strong').title,ellipsis:getComputedStyle(e.querySelector('strong')).textOverflow}))};
  });
  results.push(metrics);
  if(process.argv.includes('--baseline'))continue;
  assert(metrics.document<=width+1,`page overflow at ${width}`);
  for(const p of metrics.panels)assert(p.right<=metrics.main.right+1,`panel overflow at ${width}`);
  if(width>760)assert(metrics.main.right<metrics.settings.left,`sidebar overlap at ${width}`);
  for(const card of metrics.cards){assert(card.remove.right<=card.rect.right,`hidden remove at ${width}`);assert(card.nameScroll>card.nameWidth);assert.equal(card.ellipsis,'ellipsis');assert(card.title.includes('.mp4'));assert.equal(card.thumb.width,68);}
  await page.locator('[data-media="layout-0"]').click();
  await page.locator('#outputName').fill('自定义输出名称'.repeat(12));
  await page.locator('[data-media="layout-1"]').click();
  await page.locator('[data-media="layout-0"]').click();
  assert.equal(await page.locator('#outputName').inputValue(),'自定义输出名称'.repeat(12));
 }
 console.log(JSON.stringify(results,null,2));
 if(!process.argv.includes('--baseline')){
  await page.screenshot({path:'test-results/long-names-mobile.png',fullPage:true});
  await page.setViewportSize({width:1440,height:1100});
  await page.screenshot({path:'test-results/long-names-desktop.png',fullPage:true});
  await page.locator('[data-remove="layout-0"]').click();
  assert.equal(await page.locator('.source-card').count(),1);
  fs.writeFileSync('test-results/long-names-ui.json',JSON.stringify({passed:true,results},null,2));
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
