import { chromium } from './test-browser.mjs';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import path from 'node:path';

// Use a local-tools build with the character_swap preset. Every browser
// request is intercepted, including the two generation queue submissions.
const ffmpeg = process.env.IMAGEIO_FFMPEG_EXE || 'ffmpeg';
const clip = spawnSync(ffmpeg, [
  '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x96:rate=24:duration=5',
  '-f', 'lavfi', '-i', 'anullsrc=r=8000:cl=mono:d=5', '-c:v', 'libx264', '-threads:v', '1',
  '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-movflags', '+frag_keyframe+empty_moov+default_base_moof',
  '-f', 'mp4', 'pipe:1',
], { windowsHide: true, timeout: 20000 });
assert.equal(clip.status, 0, clip.error?.message || clip.stderr?.toString());
assert.equal(clip.stdout.subarray(4, 8).toString(), 'ftyp');

const origin = 'http://127.0.0.1:8799';
const dist = path.resolve(process.env.H3_TEST_DIST_DIR || '.cache/feature-dev/ui');
const videoName = 'synthetic-guide.mp4';
const imageName = 'synthetic-identity.png';
const sha = bytes => createHash('sha256').update(bytes).digest('hex');
const browser = await chromium.launch({ headless: true, args: ['--disable-gpu'] });
const errors = [];
const uploads = new Map(), assets = new Map(), submissions = [];
let project = {
  id: 'prj_character_fixture', name: 'Synthetic character swap', revision: 1, readOnly: false, shots: [],
  canvas: { viewport: { x: 0, y: 0, zoom: 1 }, nodes: [], edges: [] },
};
try {
  const context = await browser.newContext({ viewport: { width: 1600, height: 1050 }, serviceWorkers: 'block' });
  await context.addInitScript(() => {
    window.EventSource = class { addEventListener() {} close() {} };
    window.WebSocket = class { addEventListener() {} close() {} };
  });
  await context.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const json = value => route.fulfill({ json: value });
    if (url.origin !== origin) {
      errors.push('Unexpected external request: ' + url.origin);
      return route.abort();
    }
    const endpoint = url.pathname;
    const projectPath = '/api/projects/' + project.id;
    if (endpoint === '/api/projects') return json({ projects: [project] });
    if (endpoint === '/api/projects/trash') return json({ projects: [] });
    if (endpoint === '/api/projects/open') return json(project);
    if (endpoint === projectPath) {
      if (request.method() === 'PUT') project = { ...project, ...request.postDataJSON(), revision: project.revision + 1 };
      return json(project);
    }
    if (endpoint.startsWith(projectPath + '/assets/')) {
      const assetPath = endpoint.slice(projectPath.length + 1);
      if (request.method() === 'PUT') {
        const body = request.postDataBuffer();
        const contentType = request.headers()['content-type'];
        assets.set(assetPath, { body, contentType });
        project = { ...project, revision: project.revision + 1 };
        return json({ revision: project.revision, asset: { path: assetPath } });
      }
      return route.fulfill(assets.get(assetPath));
    }
    if (endpoint === '/api/comfy/upload/image') {
      const form = await new Response(request.postDataBuffer(), { headers: request.headers() }).formData();
      const file = form.get('image');
      assert.ok([videoName, imageName].includes(file.name));
      uploads.set(file.name, sha(Buffer.from(await file.arrayBuffer())));
      return json({ name: file.name, subfolder: 'workbench' });
    }
    if (endpoint === '/api/comfy/view') {
      const name = url.searchParams.get('filename');
      const asset = [...assets.values()].find(value => sha(value.body) === uploads.get(name));
      return asset ? route.fulfill(asset) : route.fulfill({ status: 404 });
    }
    if (endpoint === '/api/queue' && request.method() === 'POST') {
      submissions.push(request.postDataJSON());
      return json({ id: 'fixture-job-' + submissions.length, status: 'queued' });
    }
    if (endpoint === '/api/queue') return json({ jobs: [] });
    if (endpoint === '/api/health') return json({ ok: true, comfy: { state: 'ready' } });
    if (endpoint === '/api/comfy/system_stats') return json({ devices: [] });
    if (endpoint === '/api/settings') return json({ notifications: false, checkUpdatesOnLaunch: false });
    if (endpoint.startsWith('/api/')) return json({});
    const file = endpoint === '/' ? 'index.html' : endpoint.slice(1);
    const contentType = file.endsWith('.js') ? 'text/javascript' : file.endsWith('.css') ? 'text/css' : 'text/html';
    return route.fulfill({ contentType, body: await readFile(path.join(dist, file)) });
  });
  const page = await context.newPage();
  page.on('pageerror', (error) => errors.push(error.message));
  await page.goto(origin);
  await page.locator('.project-open').click();
  await page.waitForSelector('.neo-app', { timeout: 30000 });
  await page.getByText('本地已连接', { exact: true }).waitFor({ timeout: 30000 });

  async function until(predicate, label) {
    for (let i = 0; i < 100; i++) {
      if (await predicate()) return;
      await page.waitForTimeout(55);
    }
    throw new Error('Timed out waiting for ' + label);
  }

  async function addFromMenu(namePattern) {
    const before = new Set(await page.locator('.react-flow__node').evaluateAll((nodes) => nodes.map((node) => node.dataset.id)));
    await page.locator('.react-flow__pane').click({ button: 'right', position: { x: 1150, y: 200 } });
    const menu = page.getByRole('menu', { name: '添加节点' });
    await menu.waitFor();
    await menu.getByRole('button', { name: namePattern }).click();
    await page.waitForTimeout(500);
    const after = await page.locator('.react-flow__node').evaluateAll((nodes) => nodes.map((node) => node.dataset.id));
    const id = after.find((item) => !before.has(item));
    assert.ok(id, `Added node: ${namePattern}`);
    return id;
  }

  async function connect(sourceId, targetId, targetHandle) {
    await page.getByTitle('适应画布', { exact: true }).click();
    await page.waitForTimeout(500);
    const source = page.locator(`.react-flow__node[data-id="${sourceId}"] .react-flow__handle.source`);
    const target = page.locator(`.react-flow__node[data-id="${targetId}"] .react-flow__handle.target[data-handleid="${targetHandle}"]`);
    const s = await source.boundingBox();
    const t = await target.boundingBox();
    assert.ok(s && t, `Visible handles ${sourceId} -> ${targetHandle}`);
    await page.mouse.move(s.x + s.width / 2, s.y + s.height / 2);
    await page.mouse.down();
    await page.mouse.move(t.x + t.width / 2, t.y + t.height / 2, { steps: 20 });
    await page.mouse.up();
    await page.waitForTimeout(400);
  }

  const swapId = await addFromMenu(/^角色替换/);
  const videoId = await addFromMenu(/^视频素材/);
  const imageId = await addFromMenu(/^图片素材/);
  const videoNode = page.locator(`.react-flow__node[data-id="${videoId}"]`);
  const imageNode = page.locator(`.react-flow__node[data-id="${imageId}"]`);
  const swapNode = page.locator(`.react-flow__node[data-id="${swapId}"]`);
  const image = Buffer.from(await page.evaluate(() => {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 128;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#e8e1d8';
    ctx.fillRect(0, 0, 128, 128);
    ctx.fillStyle = '#477591';
    ctx.fillRect(32, 66, 64, 52);
    ctx.fillStyle = '#a76049';
    ctx.beginPath();
    ctx.arc(64, 43, 24, 0, Math.PI * 2);
    ctx.fill();
    return canvas.toDataURL('image/png').split(',')[1];
  }), 'base64');
  await videoNode.locator('input[type=file]').setInputFiles({ name: videoName, mimeType: 'video/mp4', buffer: clip.stdout });
  await imageNode.locator('input[type=file]').setInputFiles({ name: imageName, mimeType: 'image/png', buffer: image });
  await until(() => project.canvas.nodes.filter(node => [videoId,imageId].includes(node.id) && node.data.assetPath).length === 2, 'both saved project assets');
  assert.deepEqual(new Set([...assets.values()].map(value => sha(value.body))), new Set([sha(clip.stdout), sha(image)]));

  await page.getByTitle('适应画布', { exact: true }).click();
  await page.waitForTimeout(500);
  const beforeDrag = await videoNode.boundingBox();
  const surface = videoNode.locator('.media-drag-surface');
  const dragBox = await surface.boundingBox();
  assert.ok(beforeDrag && dragBox, 'Video drag surface is visible');
  await page.mouse.move(dragBox.x + dragBox.width / 2, dragBox.y + dragBox.height / 2);
  await page.mouse.down();
  await page.mouse.move(dragBox.x + dragBox.width / 2 + 90, dragBox.y + dragBox.height / 2 + 45, { steps: 12 });
  await page.mouse.up();
  await page.waitForTimeout(400);
  const afterDrag = await videoNode.boundingBox();
  assert.ok(Math.abs(afterDrag.x - beforeDrag.x) > 40 && Math.abs(afterDrag.y - beforeDrag.y) > 20, 'Video body drags the node');

  await connect(videoId, swapId, 'guide');
  await connect(imageId, swapId, 'identity');
  await until(() => project.canvas.edges.filter(edge => edge.target === swapId).length === 2, 'both swap connections');
  assert.deepEqual(project.canvas.edges.filter(edge => edge.target === swapId).map(edge => [edge.targetHandle, edge.source]).sort(), [['guide',videoId], ['identity',imageId]]);
  await swapNode.locator('.generator-preview').click();
  const toolbar = page.locator('.creator-toolbar:visible');
  const prompt = 'Female, oval face, large brown eyes, long black half-up hair, lavender butterfly ornament, pale blue camisole';
  await toolbar.locator('.h3-prompt').fill(prompt);
  await toolbar.getByLabel('换人目标').fill('the smaller white mannequin on the right');
  await toolbar.getByLabel('SAM 识别').fill('white mannequin');
  await toolbar.getByLabel('目标位置').selectOption('rightmost');
  assert.equal(await toolbar.getByLabel('采样精度').count(), 0, 'Old same-size refine control removed');
  assert.equal(await toolbar.locator('.h3-prompt').textContent(), prompt, 'Prompt remains editable');

  await toolbar.locator('.node-generate').click();
  await until(() => submissions.length === 1, 'swap queue submission');
  assert.equal(submissions.length, 1, 'Workflow submitted from swap UI');
  assert.equal(submissions[0].nodeId, swapId);
  assert.equal(submissions[0].projectId, project.id);
  assert.equal(uploads.get(videoName), sha(clip.stdout));
  assert.equal(uploads.get(imageName), sha(image));
  const graph = submissions[0].workflow;
  assert.equal(graph.adapter.inputs.lora_name, 'h3_character_swap_v1.5.safetensors');
  assert.equal(graph.guide.class_type, 'MiniMaxH3AddGuide');
  assert.equal(graph.edit_mask.class_type, 'H3RelayApplyEditMask');
  assert.deepEqual(graph.sample.inputs.latent_image, ['edit_mask', 0]);
  assert.equal(graph.frames.inputs.length, 124);
  assert.equal(graph.source_audio.class_type, 'TrimAudioDuration');
  assert.equal(graph.subject.inputs.text, 'white mannequin');
  assert.equal(graph.select.inputs.selection, 'rightmost');
  assert.match(graph.reference_conditioning.inputs.prompt, /including face, hair, body shape and the visible outfit/);
  assert.match(graph.reference_conditioning.inputs.prompt, /exact subject placement, apparent head and body size/);
  assert.ok(graph.reference_conditioning.inputs.prompt.includes(prompt));
  assert.equal(graph.reference.inputs.image, 'workbench/' + imageName);
  assert.equal(graph.source.inputs.file, 'workbench/' + videoName);
  assert.equal(graph.refine_sample_2, undefined);
  assert.equal(graph.save_pre, undefined);

  const upscaleId = await addFromMenu(/^视频高清二采/);
  await connect(videoId, upscaleId, 'guide');
  await connect(imageId, upscaleId, 'identity');
  const upscaleNode = page.locator(`.react-flow__node[data-id="${upscaleId}"]`);
  await upscaleNode.locator('.generator-preview').click();
  const upscaleToolbar = page.locator('.creator-toolbar:visible');
  assert.equal(await upscaleToolbar.getByLabel('分辨率').inputValue(), '720P');
  await upscaleToolbar.locator('.node-generate').click();
  await until(() => submissions.length === 2, 'HD refine queue submission');
  assert.equal(submissions.length, 2, 'Independent HD refine workflow submitted');
  assert.equal(submissions[1].nodeId, upscaleId);
  const hd = submissions[1].workflow;
  assert.equal(hd.upscale.class_type, 'MinimaxH3LatentUpscaler3D');
  assert.equal(hd.upscale.inputs['mode.width'], 1248);
  assert.equal(hd.upscale.inputs['mode.height'], 736);
  assert.equal(hd.schedule.inputs.steps, 3);
  assert.equal(hd.schedule.inputs.denoise, 0.2);
  assert.equal(hd.attention.class_type, 'MiniMaxH3MemoryEfficientSageAttentionPatch');
  assert.deepEqual(hd.video.inputs.audio, ['components', 1]);
  const report = {
    swapId, upscaleId, videoId, imageId,
    rightClickAdd: true, mediaBodyDrag: true, promptEditable: true,
    guideAndIdentityConnected: true, characterSwapV15: true, latentEditMask: true,
    singlePassSwapOnly: true, independentHdRefine: true,
    hdResolution: [hd.upscale.inputs['mode.width'], hd.upscale.inputs['mode.height']],
    hdSteps: hd.schedule.inputs.steps, hdDenoise: hd.schedule.inputs.denoise,
    syntheticInputs: true, isolatedQueue: true, browserErrors: errors,
  };
  assert.deepEqual(errors, []);
  console.log(JSON.stringify(report, null, 2));
} finally {
  await browser.close();
}
