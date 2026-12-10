import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { chromium, samePath } from './test-browser.mjs';
import { startComfyMock } from './test-fixtures/comfy-compat-mock.mjs';

const python = process.env.H3_TEST_PYTHON || 'python';
const temporary = await mkdtemp(path.join(tmpdir(), 'refmuse-comfy-cpu-'));
const runtime = path.join(temporary, 'runtime');
const projects = path.join(temporary, 'projects');
const comfy = path.join(temporary, 'comfy');
await mkdir(path.join(comfy, 'ComfyUI'), { recursive: true });
await mkdir(runtime, { recursive: true });
await writeFile(path.join(comfy, 'ComfyUI', 'main.py'), 'raise RuntimeError("CPU mock marker must never be started")\n');
await writeFile(path.join(runtime, 'config.json'), JSON.stringify({ updates: { autoCheck: false } }));
const mock = await startComfyMock();
const env = { ...process.env, CUDA_VISIBLE_DEVICES: '-1', H3_COMFY_AUTOSTART: '1', H3_COMFY_URL: mock.url, H3_COMFY_ROOT: comfy,
  H3_WORKBENCH_RUNTIME_DIR: runtime, H3_PROJECTS_ROOT: projects, H3_WORKBENCH_DATA_DIR: path.join(temporary, 'data'),
  H3_WORKBENCH_PORT: '0', H3_WORKBENCH_NO_BROWSER: '1', H3_WORKBENCH_TEST_MODE: '1' };
process.env.CUDA_VISIBLE_DEVICES = '-1';
const backend = spawn(python, ['video_workbench_launcher.py'], { env, stdio: ['ignore', 'pipe', 'pipe'] });
let logs = '';
backend.stderr.on('data', chunk => { logs = (logs + chunk.toString()).slice(-5000); });
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(label, read) {
  const deadline = Date.now() + 15000;
  do {
    const value = await read();
    if (value) return value;
    await sleep(100);
  } while (Date.now() < deadline);
  throw new Error(`${label} timed out\n${logs}`);
}

let browser;
let base;
let token;
async function request(route, payload, headers = {}) {
  const response = await fetch(base + route, {
    method: payload === undefined ? 'GET' : 'POST',
    headers: { 'X-H3-Token': token, ...(payload === undefined ? {} : { 'Content-Type': 'application/json' }), ...headers },
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
  const result = await response.json();
  if (!response.ok) throw Object.assign(new Error(result.message || JSON.stringify(result)), { code: result.code });
  return result;
}
const png = (value) => ({ mime: 'image/png', bytes: Buffer.from(value, 'base64') });
mock.views.set('foreground.png', png('iVBORw0KGgoAAAANSUhEUgAAAAIAAAABCAYAAAD0In+KAAAAD0lEQVR4nGP4z8AARAwMAAz8Af9c/RSVAAAAAElFTkSuQmCC'));
mock.views.set('subject.png', mock.views.get('foreground.png'));
mock.views.set('mask.png', png('iVBORw0KGgoAAAANSUhEUgAAAAIAAAABCAAAAADRSSBWAAAAC0lEQVR4nGP4zwAAAgEBADK6K5IAAAAASUVORK5CYII='));
mock.views.set('fallback-foreground.png', mock.views.get('foreground.png'));
mock.views.set('fallback-mask.png', mock.views.get('mask.png'));

try {
  const videoFile = path.join(temporary, 'video.mp4');
  const prepareVideo = spawnSync(python, ['-c', [
    'import subprocess, sys, imageio_ffmpeg',
    'subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=32x32:r=24:d=10", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", sys.argv[1]], check=True)',
  ].join('\n'), videoFile], { env, encoding: 'utf8' });
  assert.equal(prepareVideo.status, 0, prepareVideo.stderr || String(prepareVideo.error || ''));
  const video = { mime: 'video/mp4', bytes: await readFile(videoFile) };
  for (const name of ['reference.mp4', 'H3_Workbench_main.mp4', 'H3_Workbench_tag.mp4', 'H3_Workbench_legacy.mp4']) mock.views.set(name, video);
  mock.views.set('HappyWan_Fixture.mp4', video);

  const instance = await until('isolated workbench', async () => {
    try { return JSON.parse(await readFile(path.join(runtime, 'instance.json'), 'utf8')); }
    catch { if (backend.exitCode !== null) throw new Error(logs); return null; }
  });
  token = instance.token;
  base = `http://127.0.0.1:${instance.port}`;
  const health = await request('/api/health');
  assert.equal(health.pid, backend.pid);
  assert.ok(samePath(health.projectsRoot, projects));
  assert.equal(health.comfy.url, mock.url);
  assert.equal(health.comfy.owned, false);
  const uploads = [
    { id: 'subject', type: 'media', data: { title: 'Subject fixture', kind: 'image', remoteName: 'subject.png', url: '/api/comfy/view?filename=subject.png&type=input' } },
    { id: 'reference', type: 'media', data: { title: 'Reference fixture', kind: 'video', remoteName: 'reference.mp4', url: '/api/comfy/view?filename=reference.mp4&type=input' } },
  ].map((item, index) => ({ ...item, position: { x: 40, y: 50 + index * 350 } }));
  const project = await request('/api/projects', { name: 'Comfy public compatibility fixture', canvas: { nodes: uploads, edges: [], viewport: { x: 0, y: 0, zoom: 0.8 } } });
  const imported = await request('/api/extensions/import', {
    clip: { class_type: 'CLIPLoader', inputs: { clip_name: 'fixture-text.safetensors', type: 'stable_diffusion', device: 'default' } },
    generate: { class_type: 'TextGenerateV2', inputs: { clip: ['clip', 0], prompt: 'CPU text fixture', max_length: 32, sampling_mode: 'off' } },
    result: { class_type: 'PreviewAny', inputs: { source: ['generate', 0] } },
  }, { 'X-Filename': 'text-fixture.json' });

  browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, serviceWorkers: 'block' });
  await context.route('**/*', (route) => new URL(route.request().url()).origin === base ? route.continue() : route.abort('blockedbyclient'));
  const page = await context.newPage();
  const pageErrors = [];
  page.on('pageerror', error => pageErrors.push(error.message));
  await page.goto(base);
  await page.locator('.project-open').click();
  await until('visible page bridge', async () => {
    try { return await request(`/api/agent/canvas/current?projectId=${project.id}`); }
    catch (error) { if (error.code === 'NO_VISIBLE_CANVAS') return null; throw error; }
  });
  let op = 0;
  const call = async (tool, args = {}, expectOk = true) => {
    const active = await request(`/api/agent/canvas/current?projectId=${project.id}`);
    const opId = `cpu_compat_${++op}`;
    await request('/api/agent/canvas/commands', { ...active, opId, tool, args });
    const result = await until(tool, async () => {
      const receipt = await request(`/api/agent/canvas/commands/${opId}`);
      return receipt.status === 'done' ? receipt.result : null;
    });
    if (expectOk) assert.equal(result.ok, true, `${tool}: ${JSON.stringify(result)}`);
    return result;
  };
  const create = async (preset, extras = {}) => (await call('canvas_create_node', { preset, x: 380, y: 60, ...extras })).node.id;
  const configure = (nodeId, settings) => call('canvas_update_node', { nodeId, settings });
  const connect = (sourceId, targetId, targetHandle) => call('canvas_connect_nodes', { sourceId, targetId, targetHandle });
  const submit = async nodeId => {
    const next = mock.submissions.length;
    await call('canvas_focus_node', { nodeId });
    await call('canvas_generate_node', { nodeId, wait: false });
    return until('visible prompt submission', () => mock.submissions[next]);
  };
  const waitForNode = async nodeId => {
    const result = await call('canvas_wait_for_node', { nodeId, timeoutMs: 10000 });
    assert.equal(result.node.status, 'done', JSON.stringify(result));
  };
  const file = filename => ({ filename, type: 'output', subfolder: '' });

  const picker = await create('krea_image', { prompt: 'Fixture image' });
  assert.equal((await call('canvas_update_node', { nodeId: picker, settings: { imageModel: 'krea2' } })).node.imageModel, 'krea2');
  const pickerReads = mock.counts.get('/object_info/UNETLoader');
  const cut = await create('background_removal');
  await connect('subject', cut, 'guide');
  await configure(cut, { maskBlurRadius: 2, maskSharpenRadius: 3 });
  const cutPrompt = await submit(cut);
  assert.deepEqual(cutPrompt.prompt.blur.inputs.image, ['matte', 0]);
  assert.deepEqual(cutPrompt.prompt.sharpen.inputs.image, ['blur', 0]);
  assert.deepEqual(cutPrompt.prompt.foreground.inputs.alpha, ['alpha', 0]);
  mock.finish(cutPrompt, { save_foreground: { images: [file('foreground.png')] }, save_mask: { images: [file('mask.png')] } });
  await waitForNode(cut);
  const cutState = await call('canvas_get_state');
  const foreground = cutState.nodes.find(node => node.name === 'foreground.png');
  const mask = cutState.nodes.find(node => node.name === 'mask.png');
  assert.equal(mask.mediaRole, 'mask');
  assert.equal(mask.maskSourceId, 'subject');
  assert.ok(cutState.edges.some(edge => edge.source === cut && edge.target === mask.id && edge.sourceHandle === 'mask'));
  assert.ok(cutState.edges.some(edge => edge.source === cut && edge.target === foreground.id && edge.sourceHandle === 'image'));
  const pixels = await page.evaluate(async urls => {
    const canvas = document.createElement('canvas');
    canvas.width = 2; canvas.height = 1;
    const context = canvas.getContext('2d');
    return Promise.all(urls.map(async url => {
      const bitmap = await createImageBitmap(await (await fetch(url)).blob());
      context.clearRect(0, 0, 2, 1); context.drawImage(bitmap, 0, 0);
      return [...context.getImageData(0, 0, 2, 1).data];
    }));
  }, [foreground.media.url, mask.media.url]);
  assert.deepEqual(pixels[0], [255, 0, 0, 255, 0, 0, 0, 0]);
  assert.deepEqual(pixels[1], [255, 255, 255, 255, 0, 0, 0, 255]);

  const h3 = await create('reference_video', { prompt: 'Use Reference fixture for the camera.' });
  await connect('reference', h3, 'references');
  await configure(h3, { duration: 10, h3ContextWindows: true, h3SequentialSteps: 2 });
  async function runH3(which) {
    const task = await submit(h3);
    const graph = task.prompt;
    assert.deepEqual(graph['7'].inputs['ref_videos.ref_video_0'], ['200', 0]);
    assert.deepEqual(graph['7'].inputs['ref_video_audios.ref_video_audio_0'], ['200', 1]);
    assert.equal('codec' in graph['15'].inputs, false);
    if (which === 'legacy') {
      assert.equal(graph.context_windows, undefined);
      assert.equal(graph['16'].inputs.codec, 'auto');
    } else {
      assert.equal(graph['16'].inputs['format.codec'], 'auto');
      assert.equal(graph.context_windows.inputs.context_length, 124);
      assert.equal(graph.context_windows.inputs.sequential_steps, which === 'main' ? 2 : undefined);
    }
    const filename = `H3_Workbench_${which}.mp4`;
    mock.finish(task, { 16: { images: [file(filename)], animated: [true] } });
    await waitForNode(h3);
    const result = (await call('canvas_get_state')).nodes.find(node => node.name === filename);
    assert.ok(result?.media?.url);
    assert.ok((await (await fetch(base + result.media.url)).arrayBuffer()).byteLength > 0);
  }
  await runH3('main');

  await page.locator('.dock-add').click();
  await page.getByRole('button', { name: /HappyWan 文生视频/ }).click();
  const happyCard = page.locator('.react-flow__node').filter({ has: page.getByLabel('HappyWan 提示词') });
  const happyId = await happyCard.getAttribute('data-id');
  assert.ok(happyId);
  assert.match(await happyCard.textContent(), /合作云 API.*Comfy 登录并使用积分/);
  assert.equal(await happyCard.getByLabel('分辨率').inputValue(), '720P');
  await happyCard.getByLabel('HappyWan 提示词').fill('Pure CPU text-to-video fixture');
  await happyCard.getByLabel('云端型号').selectOption('happywan-prime');
  await happyCard.getByLabel('时长（秒）').selectOption('auto');
  const happyTask = await submit(happyId);
  assert.equal(happyTask.prompt.happywan.class_type, 'HappyWanReferenceToVideoApi');
  assert.equal(Object.keys(happyTask.prompt).length, 3);
  assert.equal(happyTask.prompt.happywan.inputs['model.duration'], 'auto');
  assert.equal(happyTask.prompt.happywan.inputs.model, 'happywan-prime');
  assert.deepEqual(happyTask.extra_data, undefined);
  mock.finish(happyTask, { save_video: { images: [file('HappyWan_Fixture.mp4')] }, save_last_frame: { images: [file('subject.png')] } });
  await waitForNode(happyId);
  const happyState = await call('canvas_get_state');
  for (const [name, handle] of [['HappyWan_Fixture.mp4', 'video'], ['subject.png', 'image']]) {
    const found = happyState.nodes.find(node => node.name === name && happyState.edges.some(edge => edge.source === happyId && edge.sourceHandle === handle && edge.target === node.id));
    assert.ok(found?.media.url, `HappyWan should deliver ${handle}`);
  }
  const markup = '<img src="/untrusted-fixture" onerror="window.untrustedComfyMarkup = true"> Workspace budget reached.';
  const refused = await submit(happyId);
  mock.fail(refused, { exception_type: 'builtins.Exception', exception_message: `${markup}\n` });
  await happyCard.getByRole('alert').waitFor();
  assert.equal(await happyCard.getByRole('alert').textContent(), markup);
  assert.equal(await happyCard.getByRole('alert').locator('img').count(), 0);
  assert.equal(await page.evaluate(() => window.untrustedComfyMarkup), undefined);
  const limited = await submit(happyId);
  mock.fail(limited, { exception_type: 'comfy_api_nodes.util.exceptions.ApiServerError', exception_message: 'Rate Limit Exceeded: The server at https://api.example.invalid rate-limited this request, then the connection to it failed.\n' });
  await happyCard.getByText('请求限流', { exact: true }).waitFor();

  const displayNode = (id, type, extra = {}) => ({ id, type, pos: [0, 0], size: [260, 80], flags: {}, mode: 0, order: id, properties: {}, ...extra });
  for (const version of [1, 0.4]) {
    const graph = {
      version, ...(version === 1 ? { state: { lastNodeId: 4, lastLinkId: 1, lastGroupId: 0, lastRerouteId: 0 } } : { last_node_id: 4, last_link_id: 1 }),
      nodes: [displayNode(1, 'LoadImage', { outputs: [{ name: 'IMAGE', type: 'IMAGE', links: [1] }], widgets_values: ['subject.png'] }),
        displayNode(2, 'SaveImage', { inputs: [{ name: 'images', type: 'IMAGE', link: 1 }], widgets_values: ['fixture'] }),
        displayNode(3, 'MarkdownNote', { widgets_values: ['**CPU fixture**'] })],
      links: version === 1 ? [{ id: 1, origin_id: 1, origin_slot: 0, target_id: 2, target_slot: 0, type: 'IMAGE' }] : [[1, 1, 0, 2, 0, 'IMAGE']],
    };
    const accepted = await request('/api/extensions/import', graph, { 'X-Filename': `ui-format-${version}.json` });
    assert.deepEqual(Object.keys(accepted.nodes[0].workflow), ['1', '2']);
    assert.deepEqual(accepted.nodes[0].workflow['2'].inputs.images, ['1', 0]);
    await assert.rejects(() => request('/api/extensions/import', { ...graph, links: [[1, 1, 0, 99, 0, 'IMAGE']] }), { code: 'WORKFLOW_UI_INVALID' });
  }
  const doctor = await request('/api/doctor', {});
  const probe = doctor.checks.find(check => check.id === 'nodes');
  assert.equal(probe.happyWanRegistered.length, 4);
  assert.match(probe.detail, /YuE2 38 层需包含 cc0fe986ca/);

  const text = (await call('canvas_create_extension', { digest: imported.digest, nodeDefinitionId: 'workflow', x: 430, y: 920 })).node.id;
  const textPrompt = await submit(text);
  await until('WebSocket client match', () => mock.hasSocket(textPrompt));
  await page.locator(`[data-id="${text}"] .custom-workflow-footer`).filter({ hasText: /生成中/ }).waitFor();
  mock.event(textPrompt, 'execution_start', {});
  mock.event(textPrompt, 'executing', { node: 'generate' });
  mock.event(textPrompt, 'progress_state', { nodes: { generate: { state: 'running', node_id: 'generate', value: 0, max: 1 } } });
  mock.event(textPrompt, 'progress_state', { nodes: {} });
  await page.getByText('正在等待节点输入', { exact: false }).first().waitFor();
  mock.event(textPrompt, 'executing', { node: 'clip' });
  mock.event(textPrompt, 'executing', { node: 'generate' });
  mock.text(textPrompt, 'generate', '初');
  await page.getByLabel('ComfyUI 文本预览').filter({ hasText: '初' }).waitFor();
  mock.text(textPrompt, 'generate', '初步文本 🚀');
  await page.getByLabel('ComfyUI 文本预览').filter({ hasText: '初步文本 🚀' }).waitFor();
  mock.event(textPrompt, 'execution_success', {});
  mock.finish(textPrompt, { result: { text: ['最终正文'] } });
  await waitForNode(text);
  assert.equal(await page.getByLabel('ComfyUI 最终文本').textContent(), '最终正文');
  assert.equal(await page.getByLabel('ComfyUI 文本预览').count(), 0);

  mock.change('main', { maskMatch: false });
  const fallback = await submit(cut);
  assert.deepEqual(fallback.prompt.blur.inputs.image, ['blur_image', 0]);
  assert.deepEqual(fallback.prompt.sharpen_image.inputs.mask, ['blur_mask', 0]);
  assert.deepEqual(fallback.prompt.mask_image.inputs.mask, ['sharpen_mask', 0]);
  mock.finish(fallback, { save_foreground: { images: [file('fallback-foreground.png')] }, save_mask: { images: [file('fallback-mask.png')] } });
  await waitForNode(cut);
  assert.equal((await call('canvas_get_state')).nodes.find(node => node.name === 'fallback-mask.png')?.mediaRole, 'mask');
  await configure(picker, { imageModel: 'krea2' });

  const features = mock.counts.get('/features') || 0;
  mock.change('tag', { models: false });
  await until('replacement feature observation', () => (mock.counts.get('/features') || 0) > features);
  const missing = await call('canvas_update_node', { nodeId: picker, settings: { imageModel: 'krea2' } }, false);
  assert.equal(missing.ok, false, JSON.stringify(missing));
  assert.ok(mock.counts.get('/object_info/UNETLoader') > pickerReads);
  await runH3('tag');
  const count = mock.submissions.length;
  await call('canvas_focus_node', { nodeId: cut });
  const upgrade = await call('canvas_generate_node', { nodeId: cut, wait: false }, false);
  assert.equal(upgrade.ok, false);
  assert.match(JSON.stringify(upgrade), /#18240/);
  await page.getByRole('alert').filter({ hasText: '#18240' }).waitFor({ timeout: 5000 });
  assert.equal(mock.submissions.length, count);
  mock.change('legacy');
  await runH3('legacy');
  await call('canvas_focus_node', { nodeId: happyId });
  await page.locator('.dock-add').click();
  await happyCard.getByText(/未注册所需 HappyWan/).waitFor();
  assert.equal(await page.getByRole('button', { name: /HappyWan 视频编辑/ }).count(), 0);
  assert.equal(await happyCard.getByLabel('运行 HappyWan').isDisabled(), true);

  await page.keyboard.press('Escape');
  await call('canvas_focus_node', { nodeId: h3 });
  await page.locator(`[data-id="${h3}"] .neo-node-title`).click({ position: { x: 8, y: 8 }, timeout: 5000 });
  const sparse = page.getByLabel('H3 稀疏注意力', { exact: true });
  const sparseOption = sparse.locator('option[value="text_and_audio"]');
  assert.equal(await sparseOption.evaluate(option => option.disabled), true);
  const probe048 = mock.counts.get('/object_info/BlockSparseAttention') || 0;
  mock.change('main', { version048: true });
  await until('Spark-Attn registered', async () => (mock.counts.get('/object_info/BlockSparseAttention') || 0) > probe048
    && !(await sparseOption.evaluate(option => option.disabled)));
  await sparse.selectOption('text_and_audio');
  const configured = (await call('canvas_get_state')).nodes.find(node => node.id === h3);
  assert.equal(configured.h3SparseAttention, 'text_and_audio');
  assert.equal(await sparse.inputValue(), 'text_and_audio');
  const sparkTask = await submit(h3);
  assert.equal(sparkTask.prompt.sparse_attention.inputs['selection.keep_percent'], 20);
  assert.equal(sparkTask.prompt.sparse_attention.inputs.sink_conditioning, 'text_and_audio');
  assert.deepEqual(sparkTask.prompt.context_windows.inputs.model, ['sparse_attention', 0]);
  mock.finish(sparkTask, { 16: { images: [file('H3_Workbench_main.mp4')], animated: [true] } });
  await waitForNode(h3);

  if (!(await page.getByRole('button', { name: /已安装的节点工具/ }).count())) await page.locator('.dock-add').click();
  await page.getByRole('button', { name: /已安装的节点工具/ }).click();
  const library = page.getByRole('dialog', { name: '本地工作流节点' });
  await library.getByText('ComfyUI v0.48.0 工作流', { exact: true }).click();
  assert.equal(await library.getByText(/仅限非商业研究/).count(), 2);
  await library.getByRole('button', { name: 'ByteDance Seed TTS 3.0', exact: true }).click();
  await library.getByRole('button', { name: '确认添加到当前画布' }).click();
  const speech = page.locator('.react-flow__node').filter({ has: page.getByLabel('speech · text', { exact: true }) });
  await speech.getByLabel('speech · text', { exact: true }).fill('CPU fixture\nSecond line');
  await speech.getByLabel('speech · voice', { exact: true }).selectOption('Fixture voice');
  const speechId = await speech.getAttribute('data-id');
  const speechTask = await submit(speechId);
  assert.equal(speechTask.prompt.speech.inputs.text, 'CPU fixture\nSecond line');
  assert.equal(speechTask.prompt.speech.inputs.voice, 'Fixture voice');
  assert.deepEqual(speechTask.prompt.audio.inputs.audio, ['speech', 0]);
  assert.deepEqual(speechTask.prompt.subtitles.inputs.source, ['speech', 1]);
  assert.equal(speechTask.extra_data, undefined);
  const captions = '1\n00:00:00,000 --> 00:00:00,500\nCPU fixture';
  const audioFixture = path.join(temporary, 'speech.flac');
  const createAudio = spawnSync(python, ['-c', [
    'import subprocess, sys, imageio_ffmpeg',
    'subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=24000:duration=0.5", sys.argv[1]], check=True)',
  ].join('\n'), audioFixture], { env, encoding: 'utf8' });
  assert.equal(createAudio.status, 0, createAudio.stderr);
  mock.views.set('speech.flac', { mime: 'audio/flac', bytes: await readFile(audioFixture) });
  mock.finish(speechTask, { audio: { audio: [file('speech.flac')] }, subtitles: { text: [captions] } });
  await waitForNode(speechId);
  assert.equal(await speech.getByLabel('ComfyUI 最终文本').textContent(), captions);
  assert.equal(await speech.locator('audio').count(), 1);
  const audioOutput = (await call('canvas_get_state')).nodes.find(node => node.name === 'speech.flac');
  assert.equal(audioOutput?.kind, 'audio');
  assert.ok(audioOutput?.media.url);
  await until('FLAC playback metadata', () => speech.locator('audio').evaluate(audio => audio.duration === 0.5));
  console.log('COMFY_048_UI_OK H3 schema transition, retained choice, sparse + context graph, two Ideogram notices, Seed TTS three-node graph and two visible outputs');

  const saved = await request(`/api/projects/${project.id}`);
  assert.ok(saved.canvas.nodes.some(node => node.id === mask.id && node.data.url));
  assert.equal(saved.canvas.nodes.find(node => node.id === text).data.resultText, '最终正文');
  assert.equal(JSON.stringify(saved.canvas).includes('初步文本'), false);
  assert.equal(context.pages().length, 1);
  assert.deepEqual(pageErrors, []);
  console.log('COMFY_COMPAT_UI_OK release/master/legacy, instance/cache, mask pixels/links, H3 windows, lazy/text, HappyWan outputs/cloud/degrade, budget/rate, versioned workflow imports, doctor');
} finally {
  if (browser) await browser.close();
  if (base) await request('/api/shutdown', {}).catch(() => {});
  const deadline = Date.now() + 12000;
  while (backend.exitCode === null && Date.now() < deadline) await sleep(100);
  if (backend.exitCode === null) backend.kill();
  await mock.close();
  assert.equal(path.dirname(temporary), path.resolve(tmpdir()));
  await rm(temporary, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
}
