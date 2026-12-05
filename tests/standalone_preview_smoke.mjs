import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { createHash, randomInt } from 'node:crypto';
import { cp, mkdir, mkdtemp, readFile, realpath, rm, symlink, unlink, writeFile } from 'node:fs/promises';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { chromium, samePath } from '../test-browser.mjs';

assert.ok(process.argv[2], 'Pass a candidate ZIP path, optionally followed by a local dist directory');
const zip = path.resolve(process.argv[2]);
const localDist = process.argv[3] ? path.resolve(process.argv[3]) : null;
const python = process.env.H3_TEST_PYTHON || 'python';
const evidence = process.env.H3_SMOKE_EVIDENCE_DIR ? path.resolve(process.env.H3_SMOKE_EVIDENCE_DIR) : null;
const windowsEntry = process.env.H3_SMOKE_WINDOWS_ENTRY === '1';
const protectedPorts = new Set([8188, 8189, 8870, ...Array.from({ length: 10 }, (_, index) => 8790 + index)]);
const work = await mkdtemp(path.join(tmpdir(), 'refmuse-preview-smoke-'));
const app = path.join(work, 'app');
const state = path.join(work, 'state');
const tripwire = path.join(work, 'tripwire');
const audit = path.join(work, 'unexpected-runtime-activity');
let server, browser, stop, base, token;
let logs = '';
const starts = [];
const elapsed = start => Math.round(performance.now() - start);
const until = async (fn, label) => {
  for (let i = 0; i < 180; i++) {
    const value = await fn();
    if (value) return value;
    await delay(100);
  }
  throw new Error(label + ' timed out');
};

const request = async (route, payload) => {
  const reply = await fetch(base + route, {
    method: payload ? 'POST' : 'GET',
    signal: AbortSignal.timeout(5000),
    headers: { 'X-H3-Token': token, ...(payload ? { 'Content-Type': 'application/json' } : {}) },
    ...(payload ? { body: JSON.stringify(payload) } : {}),
  });
  const result = await reply.json();
  if (!reply.ok) throw Object.assign(new Error(result.message || result.error), { code: result.code, status: reply.status });
  return result;
};
async function selectPort() {
  for (let attempt = 0; attempt < 12; attempt++) {
    const port = randomInt(20000, 60000);
    const listener = createServer();
    try {
      await new Promise((resolve, reject) => listener.once('error', reject).listen(port, '127.0.0.1', resolve));
    } catch (error) {
      if (error.code === 'EADDRINUSE' || error.code === 'EACCES') continue;
      throw error;
    }
    await new Promise((resolve, reject) => listener.close(error => error ? reject(error) : resolve()));
    return port;
  }
  throw new Error('No isolated smoke port available.');
}

async function launch(file, version, useWindowsEntry = false) {
  logs = '';
  const port = await selectPort();
  const args = useWindowsEntry ? ['/d', '/c', 'start-preview.cmd'] : [file];
  args.push('--state-dir', state, '--no-browser', '--port', String(port));
  const parentEnv = Object.fromEntries(Object.entries(process.env)
    .filter(([key]) => !/^(H3_|REFMUSE_|CUDA_VISIBLE_DEVICES$)/i.test(key)));
  const start = performance.now();
  server = spawn(useWindowsEntry ? (process.env.ComSpec || 'cmd.exe') : python, args, {
    cwd: app, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'], env: {
      ...parentEnv, PYTHONUTF8: '1', PYTHONDONTWRITEBYTECODE: '1', PYTHONPATH: tripwire,
      CUDA_VISIBLE_DEVICES: '-1',
      REFMUSE_SMOKE_TRIPWIRE: audit, H3_WORKBENCH_TEST_MODE: '1',
      H3_GPU_LEASE_DIR: path.join(work, 'unused-leases'),
      REFMUSE_H3_VIDEO_PYTHON: python, REFMUSE_H3_VIDEO_ENGINE: path.join(work, 'absent-engine'),
      REFMUSE_H3_VIDEO_MODELS: path.join(work, 'absent-models'),
      REFMUSE_QWEN_IMAGE: '1', REFMUSE_H3_IMAGE_PYTHON: python,
      REFMUSE_H3_IMAGE_ENGINE: path.join(work, 'absent-engine'),
      REFMUSE_H3_IMAGE_MODELS: path.join(work, 'absent-models'), REFMUSE_H3_IMAGE_TEXT_ENCODERS: '',
    },
  });
  for (const stream of [server.stdout, server.stderr]) stream.on('data', chunk => { logs += chunk; });
  const instance = await until(async () => {
    if (server.exitCode !== null || server.signalCode !== null) throw new Error('Packaged server exited');
    try { return JSON.parse(await readFile(path.join(state, 'runtime', 'instance.json'), 'utf8')); }
    catch { return null; }
  }, 'cold preview startup');
  assert.equal(instance.port, port);
  assert.ok(!protectedPorts.has(instance.port));
  base = 'http://127.0.0.1:' + instance.port;
  token = instance.token;
  const health = await request('/api/health');
  const startup = { entry: useWindowsEntry ? 'start-preview.cmd' : file, port, pid: instance.pid,
    healthMs: elapsed(start), runtimeMode: health.runtimeMode, version: health.version };
  starts.push(startup);
  assert.equal(health.pid, instance.pid);
  assert.ok(samePath(health.projectsRoot, path.join(state, 'projects')));
  stop = async () => {
    const proc = server;
    await request('/api/shutdown', {});
    await until(() => proc.exitCode !== null || proc.signalCode !== null, 'packaged preview shutdown');
    assert.equal(proc.exitCode, 0, 'packaged preview clean exit');
    await assert.rejects(readFile(path.join(state, 'runtime', 'instance.json')), { code: 'ENOENT' });
    startup.exitCode = proc.exitCode;
    startup.shutdown = true;
    if (evidence) await writeFile(path.join(evidence, useWindowsEntry || file === 'standalone_preview.py'
      ? 'cold-start-host.log' : 'restart-host.log'), logs, 'utf8');
    stop = null;
    server = null;
  };
  assert.equal(health.version, version);
  assert.equal(health.runtimeMode, 'unified-native');
  assert.equal(health.standalonePreview, true);
  assert.equal(health.comfy.enabled, false);
  assert.equal(health.executors['native-h3-image'].registered, false);
  assert.equal(health.executors['native-h3-video'].registered, false);
  assert.equal(health.executors['native-h3-video'].reason.match(/\.safetensors/g)?.length, 5);
  return start;
}

try {
  if (evidence) await mkdir(evidence, { recursive: true });
  await mkdir(tripwire);
  await writeFile(path.join(tripwire, 'sitecustomize.py'), [
    'import os', 'import sys', '',
    'def probe(event, args):',
    '    allowed = True',
    '    if event == "subprocess.Popen":',
    '        command = args[1]',
    '        allowed = isinstance(command, str) and command.lower().split(" ", 1)[0] in ("icacls", "icacls.exe")',
    '    if event == "socket.connect":',
    '        address = args[1]',
    '        allowed = isinstance(address, tuple) and address[0] == "127.0.0.1" and address[1] not in {8188, 8189, 8870} and address[1] not in range(8790, 8800)',
    '    if not allowed:',
    '        with open(os.environ["REFMUSE_SMOKE_TRIPWIRE"], "a", encoding="ascii") as log:',
    '            log.write(event + "\\n")',
    '        raise RuntimeError("Blocked preview runtime activity: " + event)',
    '', 'sys.addaudithook(probe)', '',
  ].join('\n'));
  const extract = spawnSync(python, ['-m', 'zipfile', '-e', zip, app], { encoding: 'utf8', timeout: 20000 });
  assert.equal(extract.status, 0, extract.stderr || 'Could not extract package');
  const packageId = JSON.parse(await readFile(path.join(app, 'standalone-package.json'), 'utf8'));
  // When supplied, use a local frontend in the temporary extraction only.
  if (localDist) {
    await readFile(path.join(localDist, 'standalone-preview.json'));
    await cp(localDist, path.join(app, 'dist'), { recursive: true });
  }
  const frontend = JSON.parse(await readFile(path.join(app, 'dist', 'standalone-preview.json'), 'utf8'));
  assert.equal(frontend.version, packageId.version);
  if (!localDist) assert.equal(frontend.commit, packageId.commit);
  if (windowsEntry) {
    assert.equal(process.platform, 'win32');
    assert.equal(path.basename(path.dirname(python)).toLowerCase(), 'scripts', 'Specify a Windows venv Python');
    await symlink(path.dirname(path.dirname(python)), path.join(app, '.venv-preview'), 'junction');
  }
  const coldStart = await launch('standalone_preview.py', packageId.version, windowsEntry);
  const blocked = error => error.code === 'PREVIEW_UNAVAILABLE' && error.status === 409;
  for (const endpoint of ['/api/comfy/system_stats', '/api/updates/check', '/api/hardware-metrics',
    '/api/queue/gpu', '/api/thumbnails?filename=nonproject.png']) {
    await assert.rejects(request(endpoint), blocked);
  }
  await assert.rejects(request('/api/local-comfy/start', {}), blocked);
  await assert.rejects(request('/api/native3d/jobs', {}), blocked);
  assert.deepEqual(await request('/api/settings'), { notifications: true, updates: { autoCheck: false } });

  const unexpected = [], errors = [];
  browser = await chromium.launch({ headless: true,
    args: ['--disable-gpu', '--disable-background-networking', '--disable-component-update', '--disable-sync'] });
  const open = async () => {
    const context = await browser.newContext({ serviceWorkers: 'block', viewport: { width: 1400, height: 980 } });
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin !== base || /^\/api\/(?:comfy(?:\/|$)|local-comfy|updates|hardware-metrics|queue\/gpu)/.test(url.pathname)) {
        unexpected.push(url.pathname);
        return route.abort();
      }
      return route.continue();
    });
    const page = await context.newPage();
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(base);
    return { context, page };
  };
  let counter = 0;
  const invoke = async (projectId, tool, args) => {
    const binding = await until(async () => {
      try { return await request('/api/agent/canvas/current?projectId=' + projectId); }
      catch (error) { if (error.code === 'NO_VISIBLE_CANVAS') return null; throw error; }
    }, 'active page bridge');
    const opId = 'preview_smoke_' + ++counter;
    await request('/api/agent/canvas/commands', { ...binding, opId, tool, args });
    return until(async () => {
      const value = await request('/api/agent/canvas/commands/' + opId);
      return value.status === 'done' ? value.result : null;
    }, tool);
  };
  const initial = await open();
  const { page } = initial;
  await page.locator('.launcher-shell').waitFor();
  await until(async () => (await request('/api/health')).uiReady, 'page reported UI readiness');
  starts[0].uiReadyMs = elapsed(coldStart);
  if (evidence) await page.screenshot({ path: path.join(evidence, 'cold-start-launcher.png') });
  const submitProject = async (name) => {
    await page.getByLabel('项目名称').fill(name);
    await page.getByRole('dialog').getByRole('button', { name: '确定', exact: true }).click();
    await page.locator('.neo-app').waitFor();
    return until(async () => (await request('/api/projects')).projects.find(row => row.name === name)?.id, 'saved project');
  };
  const showProjects = async () => {
    await page.locator('.launcher-return').click();
    await page.locator('.launcher-shell').waitFor();
  };

  for (const [template, mode] of [['blank', null], ['text', 'reference'], ['swap', 'swap'],
    ['outfit', 'outfitEdit'], ['upscale', 'imageUpscale']]) {
    await page.locator('.launcher-new').click();
    await page.locator('select[name="template"]').selectOption(template);
    const control = await request('/api/projects/' + await submitProject('[DOT-TEST] ' + template));
    assert.equal(control.settings.template, template);
    assert.deepEqual(control.canvas.nodes.map(item => [item.type, item.data.mode]), mode ? [['generator', mode]] : []);
    await showProjects();
  }

  const fixtureName = '[DOT-TEST] 图生图';
  await page.getByRole('navigation', { name: '项目导航' }).getByRole('button', { name: '项目模板', exact: true }).click();
  await page.locator('.template-grid button').filter({ has: page.getByText('图生图', { exact: true }) }).click();
  assert.equal(await page.locator('select[name="template"]').inputValue(), 'image');
  const id = await submitProject(fixtureName);
  const qwenId = 'main-generator';
  const generator = page.locator('[data-id="' + qwenId + '"]');
  const templateSnapshot = async () => {
    await generator.locator('.generator-placeholder').waitFor();
    const document = await request('/api/projects/' + id);
    const { type, data } = document.canvas.nodes.find(item => item.id === qwenId);
    return {
      template: document.settings.template, type, mode: data.mode, title: data.title,
      referencePort: await generator.locator('[data-handleid="references"]').count() === 1,
      renderedTitle: await generator.getByRole('textbox', { name: '节点名称' }).inputValue(),
      renderedModel: await generator.locator('.generator-placeholder span').innerText(),
    };
  };
  const createdTemplate = await templateSnapshot();
  await showProjects();
  await page.locator('.project-entry').filter({ hasText: fixtureName }).getByRole('button', { name: '打开', exact: true }).click();
  const reopenedTemplate = await templateSnapshot();
  console.log(JSON.stringify({ templateCreated: createdTemplate, templateReopened: reopenedTemplate }));
  assert.deepEqual(reopenedTemplate, createdTemplate);
  assert.equal(reopenedTemplate.template, 'image');
  assert.equal(reopenedTemplate.type, 'generator');
  assert.equal(reopenedTemplate.mode, 'qwenEdit');
  assert.equal(reopenedTemplate.title, '图生图');
  assert.equal(reopenedTemplate.renderedTitle, '图生图');
  assert.equal(reopenedTemplate.referencePort, true);
  assert.match(reopenedTemplate.renderedModel, /Qwen/);
  await generator.getByRole('status').filter({ hasText: '独立 Qwen 尚未就绪' }).waitFor();
  await generator.locator('.generator-placeholder').click();
  assert.equal(await page.locator('.qwen-creator-toolbar:visible .node-generate').isDisabled(), true);
  assert.equal((await invoke(id, 'canvas_get_state', {})).ok, true);
  const native = await invoke(id, 'canvas_native3d_capabilities', {});
  assert.equal(native.capabilities.unifiedNative, true);
  assert.equal(native.capabilities.operations.image_to_3d.ready, false);
  const media = await invoke(id, 'canvas_create_node', { preset: 'image_asset', x: 120, y: 80 });
  const adjust = await invoke(id, 'canvas_create_node', { preset: 'color_adjust', x: 500, y: 80 });
  assert.equal(media.ok, true, JSON.stringify(media));
  assert.equal(adjust.ok, true, JSON.stringify(adjust));
  const node = nodeId => initial.page.locator('[data-id="' + nodeId + '"]');
  const png = await initial.page.evaluate(() => {
    const canvas = document.createElement('canvas');
    canvas.width = 64;
    canvas.height = 48;
    const context = canvas.getContext('2d');
    context.fillStyle = 'rgb(100,150,200)';
    context.fillRect(0, 0, 64, 48);
    return canvas.toDataURL('image/png').split(',')[1];
  });
  await node(media.node.id).locator('input[type=file]').setInputFiles({
    name: 'synthetic.png', mimeType: 'image/png', buffer: Buffer.from(png, 'base64'),
  });
  const persisted = async nodeId => (await request('/api/projects/' + id)).canvas.nodes.find(n => n.id === nodeId)?.data;
  await until(async () => (await persisted(media.node.id))?.assetPath, 'project image upload');
  const linked = await invoke(id, 'canvas_connect_nodes', { sourceId: media.node.id, targetId: adjust.node.id });
  assert.equal(linked.ok, true, JSON.stringify(linked));
  const change = await invoke(id, 'canvas_update_node', { nodeId: adjust.node.id, settings: { brightness: 10 } });
  assert.equal(change.ok, true, JSON.stringify(change));
  const adjustCard = node(adjust.node.id);
  await adjustCard.locator('.image-process-preview img').waitFor();
  const toggle = adjustCard.getByRole('button', { name: '调整设置', exact: true });
  if (await toggle.count() && await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
  await adjustCard.getByRole('button', { name: '输出 PNG' }).click();
  const processed = await until(async () => (await persisted(adjust.node.id))?.processedAssetPath, 'saved CPU output');
  const pixel = await initial.page.evaluate(async url => {
    const frame = await createImageBitmap(await (await fetch(url)).blob());
    const canvas = document.createElement('canvas');
    canvas.width = frame.width;
    canvas.height = frame.height;
    const context = canvas.getContext('2d');
    context.drawImage(frame, 0, 0);
    return Array.from(context.getImageData(0, 0, 1, 1).data);
  }, '/api/projects/' + id + '/' + processed);
  assert.deepEqual(pixel, [126, 176, 226, 255]);

  const paint = await invoke(id, 'canvas_create_node', { preset: 'paint', x: 870, y: 160 });
  assert.equal(paint.ok, true, JSON.stringify(paint));
  const paintNodeId = paint.node.id;
  const paintCommand = async (action, parameters = {}) => {
    const reply = await invoke(id, 'canvas_paint', { nodeId: paintNodeId, action, ...parameters });
    assert.equal(reply.ok, true, JSON.stringify(reply));
    return reply;
  };
  const paintEditor = await paintCommand('open');
  const brushes = paintEditor.brushes.map(brush => brush.id);
  assert.deepEqual(brushes, [
    'hard-round', 'soft-air', 'pencil-2b', 'charcoal', 'flat-paint', 'watercolor', 'marker', 'pixel',
    'flex-ink', 'twin-line', 'broken-chalk', 'bristle-dry', 'speckle-spray',
  ].map(id => 'builtin-' + id));
  await paintCommand('configure', { brushId: 'builtin-hard-round', color: '#991d2a', size: 20 });
  await paintCommand('stroke', { points: [{ x: 48, y: 56, pressure: 1 }, { x: 152, y: 104, pressure: 1 }] });
  if (!await initial.page.getByTestId('paint-layers').isVisible()) {
    await initial.page.getByTestId('paint-layers-panel-toggle').click();
  }
  await initial.page.getByTestId('paint-tab-layers').click();
  await initial.page.getByTestId('paint-add-layer').click();
  await paintCommand('configure', { brushId: 'builtin-bristle-dry', color: '#164b99', size: 35 });
  await paintCommand('stroke', { points: [{ x: 94, y: 125, pressure: 0.55 }, { x: 182, y: 198, pressure: 0.9 }] });
  await paintCommand('close');
  const paintData = await persisted(paintNodeId);
  const layerAssets = paintData.layers.map(layer => layer.assetPath);
  assert.equal(layerAssets.length, 2);
  assert.equal(new Set([...layerAssets, paintData.assetPath]).size, 3);
  const verifyLayerFiles = async () => {
    for (const asset of [...layerAssets, paintData.assetPath]) {
      assert.match(asset, /^assets\/[a-f0-9]{64}\.png$/);
      const response = await fetch(base + '/api/projects/' + id + '/' + asset, { headers: { 'X-H3-Token': token } });
      assert.equal(response.status, 200);
      const file = Buffer.from(await response.arrayBuffer());
      assert.equal(createHash('sha256').update(file).digest('hex'), path.basename(asset, '.png'));
    }
  };
  await verifyLayerFiles();

  await assert.rejects(request('/api/queue', { projectId: id, nodeId: qwenId, executor: 'native-h3-image',
    requestId: 'a'.repeat(32), workflow: { unavailable: true } }), error => /Qwen|缺少/.test(error.message));
  assert.equal((await invoke(id, 'canvas_connect_nodes', { sourceId: media.node.id, targetId: qwenId })).ok, true);
  const referencePath = (await persisted(media.node.id)).assetPath;
  const referenceEdge = await until(async () => (await request('/api/projects/' + id)).canvas.edges.find(edge =>
    edge.target === qwenId && edge.source === media.node.id && edge.targetHandle === 'references'), 'saved template reference edge');
  assert.equal((await invoke(id, 'canvas_update_node', { nodeId: qwenId, prompt: 'Keep the color fixture sharp.' })).ok, true);
  const attempt = await invoke(id, 'canvas_generate_node', { nodeId: qwenId, wait: false });
  assert.equal(attempt.ok, false);
  assert.match(JSON.stringify(attempt), /缺少配置|尚未就绪|执行器/);
  assert.deepEqual((await request('/api/queue')).jobs, []);
  assert.ok((await invoke(id, 'canvas_get_state', {})).nodes.some(node => node.id === qwenId));
  await initial.context.close();
  await stop();

  await launch('video_workbench_launcher.py', packageId.version);
  const restarted = await open();
  await restarted.page.locator('.project-entry').filter({ hasText: fixtureName })
    .getByRole('button', { name: '打开' }).click();
  const reopened = await invoke(id, 'canvas_get_state', {});
  assert.ok(reopened.nodes.some(node => node.id === qwenId));
  assert.equal((await persisted(qwenId)).mode, 'qwenEdit');
  assert.equal((await persisted(qwenId)).qwenModel, 'standard');
  assert.equal((await persisted(media.node.id)).assetPath, referencePath);
  assert.deepEqual((await request('/api/projects/' + id)).canvas.edges.find(edge => edge.id === referenceEdge.id), referenceEdge);
  await restarted.page.locator('[data-id="' + qwenId + '"] [data-handleid="references"]').waitFor({ state: 'attached' });
  const savedImage = await fetch(base + '/api/projects/' + id + '/' + referencePath, { headers: { 'X-H3-Token': token } });
  assert.equal(savedImage.status, 200);
  assert.deepEqual(Buffer.from(await savedImage.arrayBuffer()), Buffer.from(png, 'base64'));
  assert.equal((await persisted(adjust.node.id))?.processedAssetPath, processed);
  assert.deepEqual((await persisted(paintNodeId))?.layers.map(layer => layer.assetPath), layerAssets);
  assert.deepEqual((await paintCommand('open')).layers.map(layer => layer.id), paintData.layers.map(layer => layer.id));
  await verifyLayerFiles();
  if (evidence) await restarted.page.screenshot({ path: path.join(evidence, 'reopened-project.png') });
  assert.deepEqual((await request('/api/queue')).jobs, []);
  assert.deepEqual(errors, []);
  assert.deepEqual(unexpected, []);
  await assert.rejects(readFile(audit), { code: 'ENOENT' });
  await restarted.context.close();
  await stop();
  const result = { version: packageId.version, commit: packageId.commit, frontendCommit: frontend.commit, coldStartup: true,
    starts,
    directLauncherConstrained: true, actualPage: true, agentMissingFilesRejected: true, h3MissingWeights: 5,
    projectReopen: true, imageProcessPixel: pixel, paintLayers: layerAssets.length, paintBrushes: brushes.length,
    imageTemplateReferenceReopen: true, templateControls: 5, localFrontend: Boolean(localDist),
    pixalMissingRuntimeDeclined: true, emptyQueue: true, noUnexpectedRuntimeCalls: true };
  if (evidence) await writeFile(path.join(evidence, 'cold-start-smoke.json'), JSON.stringify(result, null, 2) + '\n');
  console.log(JSON.stringify(result));
} catch (error) {
  if (evidence) await writeFile(path.join(evidence, 'failed-smoke-host.log'), logs, 'utf8');
  console.error(logs);
  throw error;
} finally {
  if (browser) await browser.close();
  if (stop) await stop().catch(() => {});
  if (server && server.exitCode === null && server.signalCode === null) {
    if (windowsEntry && Number.isSafeInteger(server.pid)) {
      spawnSync('taskkill.exe', ['/pid', String(server.pid), '/t', '/f'], { windowsHide: true, timeout: 8000 });
    } else {
      server.kill();
    }
  }
  const resolved = await realpath(work);
  assert.equal(path.dirname(resolved), await realpath(tmpdir()));
  assert.ok(path.basename(resolved).startsWith('refmuse-preview-smoke-'));
  if (windowsEntry) await unlink(path.join(app, '.venv-preview')).catch(error => {
    if (error.code !== 'ENOENT') throw error;
  });
  await rm(resolved, { recursive: true, force: true, maxRetries: 6, retryDelay: 200 });
}
