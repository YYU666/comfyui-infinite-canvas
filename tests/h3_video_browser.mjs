// Browser transport is fully intercepted. The Python fixture dispatches real queue/project routes by pipe.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { chromium } from '../test-browser.mjs';
import { PROJECT_SESSION_KEY } from '../src/project-session.js';
import { KREA_TURBO } from '../src/native-krea-turbo.js';

const input = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const read = async () => JSON.parse((await input.next()).value);
const { project, health, mode, job } = await read();
const origin = 'https://h3-fixture.test';
const krea = mode.startsWith('browser-krea');
const image = krea || mode.startsWith('browser-qwen');
const imageReopen = image && mode.endsWith('-reopen');
const pixal = mode.startsWith('browser-3d-pixal');
const legacyHost = mode === 'browser-h3-legacy-host';
const sourceId = pixal ? 'surface' : image ? 'generator' : 'g';
const dist = path.resolve(process.env.H3_TEST_DIST_DIR);
let last = Promise.resolve();
function rpc(op, ...args) {
  const next = last.then(async () => {
    process.stdout.write(JSON.stringify({ op, args }) + '\n');
    return read();
  });
  last = next.catch(() => {});
  return next;
}
const browser = await chromium.launch({ headless: true, args: ['--disable-gpu', '--disable-background-networking', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });
const forbidden = [], errors = [], stages = new Set(), paths = new Set();
let result;
try {
  const context = await browser.newContext({ serviceWorkers: 'block' });
  await context.addInitScript(({ key, id }) => {
    sessionStorage.setItem(key, JSON.stringify({ version: 1, id, readOnly: false }));
    window.tools = new Map();
    Object.defineProperty(document, 'modelContext', { value: { registerTool(t) { window.tools.set(t.name, t); } } });
    window.EventSource = class extends EventTarget {
      constructor(url) { super(); if (url === '/api/queue/events') window.queueStream = this; }
      close() {}
    };
    window.WebSocket = class { constructor(url) { throw Error('unexpected WebSocket ' + url); } };
  }, { key: PROJECT_SESSION_KEY, id: project.id });
  let saved = project, submitted = 0, enqueued = null;
  let allowHealth;
  const firstProjectRead = new Promise(resolve => { allowHealth = resolve; });
  await context.route('**/*', async route => {
    const req = route.request(), url = new URL(req.url()), p = url.pathname;
    paths.add(p);
    const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
    if (url.origin !== origin || /^\/api\/(comfy(?:\/|$)|local-comfy\/start)/.test(p) ||
        (pixal && p==='/api/native3d/jobs' && req.method()==='POST')) {
      forbidden.push(p);
      return json({ error: 'forbidden' }, 409);
    }
    if (p === '/api/health') {
      await firstProjectRead;
      return json(health);
    }
    if (pixal && req.method()==='PUT' && p.includes('/assets/')) {
      const {code,data}=await rpc('upload',p,req.postDataBuffer().toString('base64'),Number(req.headers()['if-match']),req.headers()['content-type']);
      return json(data,code);
    }
    if (mode === 'browser-3d-pixal-cpu-preflight' && p === '/api/native3d/processing/jobs' && req.method() === 'POST') {
      submitted++;
      const { code, data } = await rpc('native-post', p, req.postDataJSON());
      assert.equal(code, 422);
      return json(data, code);
    }
    if (pixal && p.startsWith('/api/native3d/') && !p.includes('/files/')) {
      const {code,data}=await rpc('native',p+url.search);
      return json(data,code);
    }
    if (pixal && (p.includes('/files/') || /\/assets\/[a-f0-9]{64}\.(png|glb)$/.test(p))) {
      const {code,data}=await rpc('media',p+url.search);
      return route.fulfill({status:code,contentType:p.endsWith('.png')?'image/png':'model/gltf-binary',body:Buffer.from(data,'base64')});
    }
    if (p === '/api/settings') return json({ notifications: false, updates: { autoCheck: false } });
    if (p === '/api/projects') return json({ projects: [saved] });
    if (p === '/api/projects/open') return json(saved);
    if (p === '/api/projects/' + project.id && req.method() === 'PUT') {
      const body = req.postDataJSON();
      const { code, data } = pixal ? await rpc('save-document', body, Number(req.headers()['if-match'] || body.revision))
        : await rpc('save', body.canvas, Number(req.headers()['if-match'] || body.revision));
      if (code === 200) saved = data;
      return json(data, code);
    }
    if (p === '/api/projects/' + project.id) return json(saved);
    if (p === '/api/queue' && req.method() === 'POST') {
      submitted++;
      const { code, data } = await rpc('post', p, req.postDataJSON());
      if (code === 201) enqueued = data.id;
      return json(data, code);
    }
    if (p === '/api/queue') return json((await rpc('snapshot')).data);
    if (image && (p === '/api/thumbnails' || /\/(outputs|assets)\/[^/]+\.(png|webp)$/.test(p))) {
      const { code, data } = await rpc('media', p + url.search);
      return route.fulfill({ status: code, contentType: p === '/api/thumbnails' ? 'image/webp' : 'image/png', body: Buffer.from(data, 'base64') });
    }
    if (p.includes('/outputs/H3_Video_')) {
      const { code, data } = await rpc('media', p);
      return route.fulfill({ status: code, contentType: 'video/mp4', body: Buffer.from(data, 'base64') });
    }
    if (p.startsWith('/api/agent/canvas/')) return json({}, 503);
    if (p.startsWith('/api/')) return json({});
    const file = path.resolve(dist, '.' + (p === '/' ? '/index.html' : p));
    assert.ok(file.startsWith(dist + path.sep));
    return route.fulfill({ contentType: file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html', body: await readFile(file) });
  });
  const page = await context.newPage();
  page.on('pageerror', e => errors.push(e.message));
  await page.goto(origin);
  async function waitForCanvas(accept) {
    const end = Date.now() + 15000;
    let state;
    do {
      state = await page.evaluate(async nodeId => {
        const tool = window.tools?.get('canvas_get_state');
        return tool ? JSON.parse(await tool.execute({ nodeId })) : null;
      }, sourceId);
      if (state?.projectName === project.name && state.nodes?.[0]?.id === sourceId) {
        // Deliberately mount the project before releasing the first health response.
        allowHealth();
        if (accept(state)) return state;
      }
      await new Promise(resolve => setTimeout(resolve, 35));
    } while (Date.now() < end);
    throw new Error('Timed out waiting for current canvas: ' + JSON.stringify(state));
  }
  await waitForCanvas(({ server }) => legacyHost ? server?.label === '请连接独立工作台服务'
    : server?.backendOnline === true && server.unifiedNative === true
      && (!image || (krea ? server.nativeKrea?.ready === true : server.nativeQwen?.ready === true)));
  if (pixal) {
    const invoke = (name,args) => page.evaluate(async ({name,args}) => JSON.parse(await window.tools.get(name).execute(args)),{name,args});
    const ports=['image','viewRight','viewRear','viewLeft','viewLid','viewBase'];
    const card=page.locator('[data-id="surface"] .native3d-node');
    const render=async node=>{
      await node.getByRole('button',{name:'查看材质效果',exact:true}).click();
      const viewer=page.getByRole('dialog',{name:'3D代理查看器'});
      await viewer.locator('canvas').waitFor({timeout:15000});
      assert.equal(await viewer.getByRole('button',{name:'材质',exact:true}).getAttribute('aria-pressed'),'true');
      await viewer.getByRole('button',{name:'关闭',exact:true}).click();
    };
    await page.waitForFunction(()=>window.tools?.has('canvas_native3d_capabilities'));
    let caps;
    for (let end=Date.now()+15000; Date.now()<end;) {
      caps=await invoke('canvas_native3d_capabilities',{});
      if (caps.capabilities?.unifiedNative) break;
      await new Promise(resolve=>setTimeout(resolve,60));
    }
    assert.ok(caps.capabilities?.unifiedNative,JSON.stringify(caps));
    if (mode === 'browser-3d-pixal-cpu-preflight') {
      await card.getByRole('button', {name:'分析模型', exact:true}).click();
      const warning = card.locator('.native3d-error').filter({hasText:/材质 2 个.*primitive 2 个/}).first();
      await warning.waitFor();
      assert.equal(submitted, 1);
      result = {submitted, warning:await warning.innerText(), forbidden};
    } else if (mode==='browser-3d-pixal-reopen') {
      await waitForCanvas(state=>state.nodes[0].nativeJobId===job.failedJob&&state.nodes[0].status==='failed');
      const archived=page.locator('[data-id="legacy-pixal"] .native3d-node');
      await archived.getByText('历史单视角节点 · 可查看已有结果').waitFor({state:'attached'});
      assert.equal(await archived.getByRole('button',{name:'生成六视角材质模型',exact:true}).isDisabled(),true);
      await render(card);
      const digest=await page.evaluate(async url=>{
        const res=await fetch(url);
        if(!res.ok)throw Error('Cannot read the old saved Pixal GLB');
        return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',await res.arrayBuffer())),
          b=>b.toString(16).padStart(2,'0')).join('');
      },'/api/projects/'+project.id+'/'+job.legacyAsset);
      assert.equal(digest,job.legacyAsset.split('/').pop().replace(/\.glb$/,''));
      assert.equal(submitted,0);
      result={submitted,forbidden,legacy:digest,viewer:true};
    } else {
      if (!project.canvas.edges.some(e=>e.target===sourceId)) {
        for (const [i,port] of ports.entries()) {
          await card.locator('[data-handleid="'+port+'"]').waitFor({state:'attached'});
          const connected=await invoke('canvas_connect_nodes',{sourceId:'view-'+i,targetId:sourceId,targetHandle:port});
          assert.equal(connected.ok,true,JSON.stringify(connected));
        }
      }
      const button=card.getByRole('button',{name:'生成六视角材质模型',exact:true});
      if (mode==='browser-3d-pixal-missing') {
        await page.locator('button.dock-add').click();
        const menu=page.getByRole('menu',{name:'添加节点'});
        assert.equal(await menu.getByRole('button',{name:/Pixal3D · 校准六视角/}).isDisabled(),true);
        await menu.getByText('测试缺失依赖').waitFor();
        assert.equal(await menu.getByRole('button',{name:'检查 Pixal3D 图生 3D 依赖'}).count(),0);
        await menu.getByRole('button',{name:'关闭添加节点菜单'}).click();
        assert.equal(await button.isDisabled(),true);
        const denied=await invoke('canvas_generate_node',{nodeId:sourceId,wait:false});
        assert.equal(denied.ok,false,JSON.stringify(denied));
        assert.match(JSON.stringify(denied),/测试缺失依赖/);
        assert.equal(submitted,0);
        result={submitted,forbidden};
      } else {
        if (mode==='browser-3d-pixal-original') {
          await page.locator('button.dock-add').click();
          await page.getByRole('menu',{name:'添加节点'}).getByRole('button',{name:/Pixal3D · 校准六视角/}).click();
          await page.locator('.native3d-node [data-handleid="viewBase"]').nth(1).waitFor({state:'attached'});
          await button.click({timeout:10000});
        } else {
          const accepted=await invoke('canvas_generate_node',{nodeId:sourceId,wait:false});
          assert.ok(accepted.ok,JSON.stringify(accepted));
        }
        const failed=mode.endsWith('-fail');
        const predicate=n=>n.id===sourceId&&n.data.nativeJobId===enqueued&&
          (failed?n.data.status==='failed':n.data.nativeDeliveredJobId===enqueued);
        for (let end=Date.now()+36000; !saved.canvas.nodes.some(predicate)&&Date.now()<end;)
          await new Promise(resolve=>setTimeout(resolve,100));
        assert.ok(saved.canvas.nodes.some(predicate),JSON.stringify({errors,submitted,enqueued,n:saved.canvas.nodes.find(n=>n.id===sourceId)}));
        const state=await waitForCanvas(s=>s.nodes[0].nativeJobId===enqueued&&s.nodes[0].status===(failed?'failed':'completed'));
        if (!failed) {
          const done=await invoke('canvas_wait_for_node',{nodeId:sourceId,jobId:enqueued,timeoutMs:1000});
          const output=done.resultNode?.assetPath;
          assert.ok(done.ok&&!done.pending&&/^assets\/[a-f0-9]{64}\.glb$/.test(output || ''),JSON.stringify(done));
          assert.equal(state.nodes[0].resultAssetPath,output);
          await render(card);
        }
        assert.equal(submitted,1);
        result={job:enqueued,status:state.nodes[0].status,submitted,forbidden,viewer:!failed};
      }
    }
    assert.deepEqual(forbidden,[]);
    assert.deepEqual(errors,[]);
  } else if (imageReopen) {
    enqueued = job.id;
  } else if (legacyHost) {
    const response = await page.evaluate(async nodeId =>
      JSON.parse(await window.tools.get('canvas_generate_node').execute({ nodeId, wait: false })), sourceId);
    assert.equal(response.ok, false, JSON.stringify(response));
    assert.match(response.error, /请连接独立工作台服务/);
    assert.equal(submitted, 0);
    assert.deepEqual(forbidden, []);
    result = { submitted, forbidden };
  } else if (mode === 'browser-h3-dependencies' || mode === 'browser-pi-h3-missing') {
    const slot = health.executors['native-h3-video'];
    const reason = mode === 'browser-h3-dependencies' ? slot.reason
      : slot.recipes[project.canvas.nodes.find(node => node.id === sourceId).data.nativeVideoRecipe].reason;
    const source = page.getByTestId('rf__node-' + sourceId);
    await source.getByRole('status').waitFor();
    assert.equal(await source.getByRole('status').innerText(), reason);
    await source.locator('.generator-subline').click();
    const button = page.locator('.creator-toolbar:visible button.node-generate');
    await button.waitFor();
    assert.equal(await button.isDisabled(), true);
    assert.equal(await button.getAttribute('title'), reason);
    const response = await page.evaluate(async nodeId =>
      JSON.parse(await window.tools.get('canvas_generate_node').execute({ nodeId, wait: false })), sourceId);
    assert.equal(response.ok, false, JSON.stringify(response));
    assert.ok(response.error?.includes(reason), JSON.stringify(response));
    assert.equal(submitted, 0);
    assert.deepEqual(forbidden, []);
    assert.deepEqual(errors, []);
    result = { visibleReason: reason, buttonDisabled: true, agentRejected: true, submitted, forbidden };
  } else if (mode.includes('-agent')) {
    if (krea && !mode.endsWith('-reject')) {
      const choice = await page.evaluate(async ({ nodeId, model }) =>
        JSON.parse(await window.tools.get('canvas_pick_image_model').execute({ nodeId, model })),
        { nodeId: sourceId, model: KREA_TURBO });
      assert.equal(choice.ok, true, JSON.stringify(choice));
    }
    const response = await page.evaluate(async nodeId =>
      JSON.parse(await window.tools.get('canvas_generate_node').execute({ nodeId, wait: false })), sourceId);
    if (mode.endsWith('-reject')) {
      assert.equal(response.ok, false, JSON.stringify(response));
      assert.equal(submitted, 0);
      assert.deepEqual(forbidden, []);
      result = { rejected: response.error, submitted, forbidden };
    } else {
      assert.equal(response.ok, true, JSON.stringify(response));
    }
  } else {
    await page.locator('[data-id="' + sourceId + '"] .generator-subline').click();
    if (krea) {
      await page.locator('.creator-toolbar:visible').getByLabel('生图模型').selectOption(KREA_TURBO);
      await page.getByText('官方权重校验通过 · 仅文生图 · 768 × 768', { exact: true }).waitFor();
    }
    await page.locator('.creator-toolbar:visible button.node-generate').click({ timeout: 10000 });
  }
  if (result) {
    // Preflight rejected the attempt in the mounted UI.
  } else if (mode.endsWith('-submit')) {
    const end = Date.now() + 10000;
    while (!enqueued && Date.now() < end) await new Promise(resolve => setTimeout(resolve, 30));
    assert.ok(enqueued, 'original button did not submit to queue');
    const value = await waitForCanvas(state => state.nodes[0].queueJobId === enqueued);
    result = value.nodes[0];
    assert.equal(submitted, 1);
    assert.deepEqual(forbidden, []);
    assert.deepEqual(errors, []);
  } else {
    const isResult = n => image ? enqueued && n.data?.nativeReceiptId && n.data.sourceQueueJobId === enqueued : n.data?.videoReceipt;
    const deadline = Date.now() + 22000;
    while (!saved.canvas.nodes.some(isResult) && Date.now() < deadline) {
      const snapshot = (await rpc('snapshot')).data;
      snapshot.jobs.forEach(j => stages.add(j.status));
      await page.evaluate(s => window.queueStream?.dispatchEvent(new MessageEvent('queue.snapshot', { data: JSON.stringify(s) })), snapshot);
      await new Promise(r => setTimeout(r, 160));
    }
    const card = saved.canvas.nodes.find(isResult);
    assert.ok(card, JSON.stringify({ errors, stages: [...stages], submitted, source: saved.canvas.nodes[0].data }));
    assert.equal(submitted, imageReopen ? 0 : 1);
    if (image) {
      const snapshot = (await rpc('snapshot')).data;
      for (let i = 0; i < 2; i++) {
        await page.evaluate(s => window.queueStream.dispatchEvent(new MessageEvent('queue.snapshot', { data: JSON.stringify(s) })), snapshot);
      }
      assert.equal(saved.canvas.nodes.filter(isResult).length, 1);
    }
    await page.reload();
    let playback;
    if (image) {
      const src = new URL('/api/projects/' + project.id + '/' + card.data.assetPath, origin).href;
      const dims = await page.evaluate(async url => {
        const img = new Image();
        img.src = url; await img.decode(); return [img.naturalWidth, img.naturalHeight];
      }, src);
      assert.ok(dims.every(n => n > 0));
      playback = { width: dims[0], height: dims[1] };
    } else {
      const video = page.locator('[data-id="' + card.id + '"] video').first();
      await video.waitFor({ state: 'attached' });
      assert.ok((await video.getAttribute('src')).includes(card.data.assetPath));
      playback = await video.evaluate(async element => {
        element.muted = true;
        await element.play();
        const end = performance.now() + 4000;
        while (element.currentTime < .1 && performance.now() < end) await new Promise(r => setTimeout(r, 50));
        element.pause();
        return { time: element.currentTime, duration: element.duration, width: element.videoWidth, height: element.videoHeight };
      });
      assert.ok(playback.time > 0 && Math.abs(playback.duration - 124 / 24) < .1);
      assert.deepEqual([playback.width, playback.height], [832, 480]);
    }
    assert.equal((await page.evaluate(async nodeId => {
      const answer = await window.tools.get('canvas_wait_for_node').execute({ nodeId, timeoutMs: 1000 });
      return JSON.parse(answer).resultNode?.id;
    }, sourceId)), card.id);
    assert.deepEqual(forbidden, []);
    assert.deepEqual(errors, []);
    result = { card: card.id, source: sourceId, submitted, stages: [...stages], sha: card.data.videoReceipt?.sha256, receipt: card.data.nativeReceiptId, playback, forbidden, errors };
  }
} finally {
  await browser.close();
  await last;
  if (result) process.stdout.write(JSON.stringify({ op: 'result', value: result }) + '\n');
  process.stdin.destroy();
}
