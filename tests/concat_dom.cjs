/* Dependency-free DOM stub checks for the concat panel: handler wiring, adding a
   chip, dropping a clip that left the material list, and the refresh-proof draft.
   Run: node tests/concat_dom.cjs   (no browser or network needed) */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const SOURCE = fs.readFileSync(path.join(ROOT, 'web/app.js'), 'utf8').replace(/\nboot\(\);\s*$/, '\n');

// Values built inside the VM context carry that context's Array prototype, so compare by value.
const same = (actual, expected, message) =>
  assert.strictEqual(JSON.stringify(actual), JSON.stringify(expected), message);
const keys = () => app.state.concat.map(c => c.key);

function element(id) {
  const classes = new Set();
  return {
    id, dataset: {}, style: {}, value: '', textContent: '', title: '', disabled: false,
    onclick: null, srcdoc: '',
    classList: {
      add: name => classes.add(name),
      remove: name => classes.delete(name),
      contains: name => classes.has(name),
      toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
    },
    set innerHTML(value) { this.html = value; },
    get innerHTML() { return this.html ?? ''; },
    click() { this.clicked = true; },
    scrollIntoView() {}, setAttribute() {}, addEventListener() {},
    querySelectorAll: () => [],
  };
}

const media = (id, name, width, height, seconds) => ({
  id, kind: 'video', name, path: `D:/素材/${name}`, fingerprint: { size: 1 },
  width, height, duration: seconds, fps: '24/1', warnings: [], audio: [],
});
const finishedTask = id => ({
  id, created: 1, state: 'completed', kind: 'restore', progress: 100, message: '修复完成',
  output: `D:/输出/${id}.mp4`, output_name: '', target: [1920, 1080], active_seconds: 10,
  media: { kind: 'video', name: `${id}.mp4`, duration: 60, path: `D:/素材/${id}.mp4` },
  settings: { resolution: '4k', custom_edge: null, mode: 'balanced', preview_start: 0 },
});

const elements = new Map();
const get = id => (elements.has(id) ? elements.get(id) : (elements.set(id, element(id)), elements.get(id)));
const store = new Map();
const replies = {
  '/api/bootstrap': {
    token: 'test', output_dir: 'D:/输出', app: 'anime-restorer',
    environment: { ready: true, gpu: 'gpu', note: 'note', encoder: 'libx264' },
    capabilities: { output_names: true, concat: true },
  },
  // '/'api/tasks' also carries two records the panel must refuse to offer: a preview sample
  // (a few seconds only) and a finished task whose result file was moved or deleted.
  '/api/tasks': [
    finishedTask('bbb'),
    { ...finishedTask('ccc'), preview: true, output: 'D:/预览/ccc_preview.mp4' },
    { ...finishedTask('ddd'), output_missing: true },
    { ...finishedTask('eee'), state: 'cancelled', output: null },
  ],
};

const context = vm.createContext({
  console,
  localStorage: {
    getItem: key => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => store.set(key, String(value)),
    removeItem: key => store.delete(key),
  },
  document: {
    getElementById: get,
    querySelectorAll: () => [],
    createElement: () => element('created'),
  },
  fetch: async url => ({
    ok: url in replies, status: url in replies ? 200 : 404,
    json: async () => replies[url] ?? { detail: '未知接口' },
  }),
  setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
  requestAnimationFrame: () => 0, webbrowser: null,
});

vm.runInContext(`${SOURCE}\n;globalThis.__app={state,concatPool,renderConcat,renderJobs,restoreConcatDraft,boot,concatDraftKey};`, context, { filename: 'app.js' });
const app = context.__app;

(async () => {
  // 1. Every panel control from the HTML must be wired; a typo breaks the whole page.
  const html = fs.readFileSync(path.join(ROOT, 'web/index.html'), 'utf8');
  const ids = [...html.matchAll(/id="([^"]+)"/g)].map(m => m[1]);
  const wired = ['concatImport', 'concatPool', 'concatSelected', 'clearConcat', 'startConcat'];
  for (const id of wired) {
    assert.ok(ids.includes(id), `index.html 缺少 #${id}`);
    assert.strictEqual(typeof get(id).onclick, 'function', `#${id} 没有绑定点击事件`);
  }
  assert.ok(!html.includes('<span>点击加入</span>'), '「点击加入」静态提示应已替换为按钮');

  // 2. A draft saved before the refresh must come back, matched against the live pool.
  replies['/api/media/restore']={media:[media('aaa', '第一集.mp4', 1920, 1080, 60)],errors:[]};
  assert.strictEqual(app.state.media.length,0);
  store.set(app.concatDraftKey, JSON.stringify(['media:aaa', 'task:bbb']));
  await app.boot();
  same(keys(), ['media:aaa', 'task:bbb'], '刷新后应恢复拼接列表');
  assert.strictEqual(app.state.concat[0].width, 1920, '恢复的片段应带画布尺寸');
  assert.strictEqual(app.concatPool().length, 2, '可加入片段应含素材与已完成任务');

  // 2b. Stale records must stay out of the pool instead of producing a wrong clip.
  const poolKeys = () => app.concatPool().map(c => c.key);
  assert.ok(!poolKeys().includes('task:ccc'), '预览样片不应作为拼接片段');
  assert.ok(!poolKeys().includes('task:ddd'), '结果文件已不在的任务不应作为拼接片段');
  assert.ok(!poolKeys().includes('task:eee'), '未完成的任务不应作为拼接片段');
  assert.ok(get('concatPool').innerHTML.includes('concat-note'), '应提示有记录因文件失效而未列入候选');
  assert.ok(get('concatPool').innerHTML.includes('2 条'), '提示应给出被排除的记录数');

  // 2c. In the queue, useless actions must go away and 移除记录 must be offered instead.
  app.renderJobs();
  const jobs = get('jobs').innerHTML;
  assert.ok(jobs.includes('data-action="remove"'), '应提供移除记录按钮');
  assert.ok(jobs.includes('job-warn'), '失效任务应在队列中标出原因');
  assert.ok(!jobs.includes('data-action="resume" data-id="fff"'), '源文件已删除的任务不应还能继续');
  assert.ok(!jobs.includes('/api/tasks/ddd/result?download=true'), '结果文件已不在的任务不应还能下载');
  assert.ok(jobs.includes('/api/tasks/bbb/result?download=true'), '正常完成的仍应可以下载');

  // 3. A clip removed from the material list must drop out instead of failing at submit time.
  app.state.media.length = 0;
  app.renderConcat();
  same(keys(), ['task:bbb'], '离开素材列表的片段应被移除');

  // 4. Clicking a chip appends it, and the order tools keep working on the new entry.
  // closest() must honour the selector, exactly like a real element.
  const hit = map => ({ target: { closest: sel => map[sel] ?? null } });
  const chip = { dataset: { add: 'media:aaa' } };
  app.state.media.push(media('aaa', '第一集.mp4', 1920, 1080, 60));
  app.renderConcat();
  assert.ok(get('concatPool').innerHTML.includes('data-add="media:aaa"'), '重新导入后应回到候选区');
  get('concatPool').onclick(hit({ '[data-add]': chip }));
  same(keys(), ['task:bbb', 'media:aaa'], '点击片段应追加到列表末尾');
  assert.ok(get('concatSelected').innerHTML.includes('2'), '列表应显示序号 2');

  // 5. Reordering and removal, then the draft the browser would keep.
  get('concatSelected').onclick(hit({ '[data-move]': { dataset: { move: 'up', i: '1' } } }));
  same(keys(), ['media:aaa', 'task:bbb'], '上移应交换顺序');
  get('concatSelected').onclick(hit({ '[data-drop]': { dataset: { drop: '0' } } }));
  same(keys(), ['task:bbb'], '移除应删除该项');
  same(JSON.parse(store.get(app.concatDraftKey)), ['task:bbb'], '每次改动都应写回草稿');

  // 6. Clearing must persist as well, so a cleared list stays cleared.
  get('clearConcat').onclick();
  same(keys(), [], '清空列表后应为空');
  same(JSON.parse(store.get(app.concatDraftKey)), [], '清空也应写回草稿');
  assert.strictEqual(get('startConcat').disabled, true, '少于两段时不能开始拼接');

  console.log('拼接面板前端检查通过：事件绑定、候选加入、排序移除、草稿恢复与写回、失效记录过滤。');
})().catch(error => { console.error('失败：', error.message); process.exit(1); });
