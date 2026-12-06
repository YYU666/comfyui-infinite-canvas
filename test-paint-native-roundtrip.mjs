import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { setTimeout as pause } from 'node:timers/promises';
import { chromium } from './test-browser.mjs';
import { action, openPaintPanel } from './scripts/check_paint_tools.mjs';
import { createPaintData } from './src/paint-document.js';

const state = await mkdtemp(path.join(tmpdir(), 'refmuse-paint-native-'));
const launcher = spawn(process.env.H3_TEST_PYTHON || 'python', [
  '-X', 'utf8', 'standalone_preview.py', '--no-browser', '--state-dir', state,
], {
  env: { ...process.env, H3_WORKBENCH_TEST_MODE: '1', REFMUSE_QWEN_IMAGE: '0' },
  stdio: ['ignore', 'pipe', 'pipe'],
});
let logs = '';
for (const stream of [launcher.stdout, launcher.stderr]) stream.on('data', bytes => { logs = (logs + bytes).slice(-6000); });
let browser;
async function until(read) {
  for (let attempt = 0; attempt < 240; attempt++) {
    if (launcher.exitCode !== null) break;
    const result = await read().catch(() => null);
    if (result) return result;
    await pause(100);
  }
  throw new Error('Paint native roundtrip timed out\n' + logs);
}

try {
  const ready = await until(async () => JSON.parse(await readFile(path.join(state, 'runtime', 'instance.json'), 'utf8')));
  assert.ok(![8790, 8188, 8189, 8870].includes(ready.port));
  const base = 'http://127.0.0.1:' + ready.port;
  const request = async (route, payload) => {
    const response = await fetch(base + route, {
      method: payload ? 'POST' : 'GET',
      headers: { 'X-H3-Token': ready.token, ...(payload ? { 'Content-Type': 'application/json' } : {}) },
      ...(payload ? { body: JSON.stringify(payload) } : {}),
    });
    assert.equal(response.ok, true, route + ' HTTP ' + response.status);
    return response;
  };
  const project = await (await request('/api/projects', {
    name: 'T08P CPU project fixture',
    canvas: { nodes: [
      { id: 'art', type: 'paint', position: { x: 65, y: 80 }, data: createPaintData({
        title: '画板', paper: { width: 320, height: 256 },
      }) },
      { id: 'qwen', type: 'generator', position: { x: 610, y: 80 }, data: {
        title: 'Qwen Standard', mode: 'qwenEdit', qwenModel: 'standard', qwenSteps: 40, prompt: '补画图1。',
      } },
    ], edges: [], viewport: { x: 28, y: 30, zoom: 0.9 } },
  })).json();
  const readProject = async () => (await request('/api/projects/' + project.id)).json();
  const readArt = async () => (await readProject()).canvas.nodes.find(node => node.id === 'art').data;
  browser = await chromium.launch({ headless: true, args: ['--disable-gpu', '--disable-webgl'] });
  const page = await browser.newPage({ viewport: { width: 1440, height: 930 } });
  page.setDefaultTimeout(7000);
  const faults = [];
  const workerUrls = [];
  page.on('pageerror', error => faults.push(error.message));
  page.on('worker', worker => workerUrls.push(worker.url()));
  await page.route(/\/api\/(?:queue|native3d\/jobs)(?:\/|\?|$)/, route => {
    if (route.request().method() === 'GET') return route.continue();
    faults.push('Unexpected generation request ' + route.request().url());
    return route.abort();
  });
  await page.goto(base);
  const node = id => page.locator('.react-flow__node[data-id="' + id + '"]');
  const open = async () => {
    await node('art').waitFor();
    await node('art').getByTestId('paint-open').click();
    await page.getByTestId('paint-stage').waitFor();
    await page.waitForFunction(() => !document.querySelector('[data-testid="paint-message"]')?.textContent.includes('载入'));
  };
  await page.locator('.project-open').click();
  await open();
  const stage = page.getByTestId('paint-stage');
  const ink = () => page.getByTestId('paint-ink').textContent().then(Number);
  const draw = (start, end) => stage.evaluate((canvas, [start, end]) => {
    const rect = canvas.getBoundingClientRect();
    for (const [name, point] of [['pointerdown', start], ['pointermove', end], ['pointerup', end]]) {
      canvas.dispatchEvent(new PointerEvent(name, {
        bubbles: true, pointerType: 'pen', pointerId: 8, isPrimary: true, button: 0,
        buttons: name === 'pointerup' ? 0 : 1, pressure: 1,
        clientX: rect.left + rect.width * point[0], clientY: rect.top + rect.height * point[1],
      }));
    }
  }, [start, end]);
  await draw([.12, .22], [.37, .22]);
  assert.ok(await ink() > 0);
  await openPaintPanel(page, 'layers');
  await page.getByTestId('paint-add-layer').click();
  await draw([.56, .65], [.86, .65]);
  assert.ok(await ink() > 0);
  await openPaintPanel(page, 'layers');
  await page.getByTestId('paint-blend').selectOption('difference');
  await page.getByTestId('paint-add-layer').click();
  await page.getByTestId('paint-local-mask-layer').click();
  await draw([.3, .4], [.7, .55]);
  const maskInk = await ink();
  assert.ok(maskInk > 0);
  await openPaintPanel(page, 'layers');
  await page.getByTestId('paint-local-mask-invert').click();
  await page.getByTestId('paint-local-mask-clear').click();
  assert.equal(await ink(), 0);
  await page.getByTestId('paint-stage').focus();
  await page.keyboard.press('Control+z');
  assert.equal(await ink(), maskInk);
  assert.equal(await page.getByTestId('paint-local-mask-invert').getAttribute('aria-pressed'), 'true');
  await page.keyboard.press('Control+y');
  assert.equal(await ink(), 0);
  await page.keyboard.press('Control+z');
  await page.getByTestId('paint-local-mask-invert').click();
  await page.getByTestId('paint-local-mask-feather').fill('6');
  const save = await action(page, 'save');
  await save.evaluate(button => { for (let i = 0; i < 12; i++) button.click(); });
  await (await action(page, 'close')).click();
  await page.getByTestId('paint-editor').waitFor({ state: 'hidden' });
  const saved = await readArt();
  assert.equal(workerUrls.filter(url => url.includes('paint-png.worker-')).length, 1);
  assert.equal(saved.layers.length, 3);
  assert.equal(saved.layers[1].blendMode, 'difference');
  assert.equal(saved.localMask.feather, 6);
  assert.equal(saved.localMask.inverted, false);
  const paths = [saved.assetPath, ...saved.layers.map(layer => layer.assetPath), saved.localMask.assetPath];
  assert.equal(new Set(paths).size, 5);

  async function connect(output, input) {
    const port = (id, handle) => node(id).locator('.react-flow__handle[data-handleid="' + handle + '"]');
    const from = await port('art', output).boundingBox();
    const to = await port('qwen', input).boundingBox();
    assert.ok(from && to);
    await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
    await page.mouse.down();
    await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 12 });
    await page.mouse.up();
  }
  await connect('ref', 'references');
  await connect('mask', 'mask');
  const graph = await until(async () => {
    const { canvas } = await readProject();
    return canvas.edges.length === 2 && canvas;
  });
  const connections = graph.edges.map(({ source, sourceHandle, target, targetHandle }) => [source, sourceHandle, target, targetHandle]);
  assert.deepEqual(connections, [['art', 'ref', 'qwen', 'references'], ['art', 'mask', 'qwen', 'mask']]);
  const digest = async asset => createHash('sha256').update(Buffer.from(await (await request('/api/projects/' + project.id + '/' + asset)).arrayBuffer())).digest('hex');
  const pngs = await Promise.all(paths.map(digest));
  assert.deepEqual(paths, pngs.map(hash => 'assets/' + hash + '.png'));
  const preview = () => node('qwen').getByTestId('paint-qwen-mask-preview');
  const thumb = () => page.locator('.qwen-reference-thumb img').first();
  const previewBytes = img => img.evaluate(async image => {
    await image.decode();
    const canvas = document.createElement('canvas');
    canvas.width = image.naturalWidth;
    canvas.height = image.naturalHeight;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(image, 0, 0);
    const png = ctx.getImageData(0, 0, canvas.width, canvas.height);
    return [...new Uint8Array(await crypto.subtle.digest('SHA-256', png.data))];
  });
  const selectQwen = () => node('qwen').click({ position: { x: 20, y: 18 } });
  await selectQwen();
  const before = await Promise.all([previewBytes(preview()), previewBytes(thumb())]);
  await page.reload();
  await until(async () => (await node('art').isVisible()) || (await page.locator('.project-open').isVisible()));
  if (await page.locator('.project-open').isVisible()) await page.locator('.project-open').click();
  await selectQwen();
  assert.deepEqual(await Promise.all([previewBytes(preview()), previewBytes(thumb())]), before);
  const after = await readProject();
  assert.deepEqual(after.canvas.edges, graph.edges);
  const restored = after.canvas.nodes.find(node => node.id === 'art').data;
  assert.deepEqual([restored.assetPath, ...restored.layers.map(layer => layer.assetPath), restored.localMask.assetPath], paths);
  assert.deepEqual(await Promise.all(paths.map(digest)), pngs);
  await open();
  assert.equal(await ink(), maskInk);
  assert.deepEqual(faults, []);
  console.log('T08P_NATIVE_ROUNDTRIP_OK 2 artwork layers, 1 mask layer, 5 PNG hashes, 2 edges, 2 pixel-exact previews, 1 Worker for 12 save clicks');
} finally {
  await browser?.close();
  if (launcher.exitCode === null) {
    const done = new Promise(resolve => launcher.once('exit', resolve));
    launcher.kill();
    await done;
  }
  await rm(state, { recursive: true, force: true, maxRetries: 5, retryDelay: 150 });
}
