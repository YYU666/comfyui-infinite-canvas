import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, readdir, rm, mkdir } from 'node:fs/promises';
import { existsSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from './test-browser.mjs';
import { createHash } from 'node:crypto';
import { action, closePaintPanels, checkPaintTools, ensurePaintTool, fillSelection, openPaintPanel, paintPlacement, revealHostLan, setBrushSize } from './scripts/check_paint_tools.mjs';
import { createPaintData } from './src/paint-document.js';
import { imageProcessSnapshot } from './src/image-process-graph.js';
import { checkPaintMcp, checkPaintNavigation } from './scripts/check_paint_mcp.mjs';
import { checkPaintLineart } from './scripts/check_paint_lineart.mjs';

const root = path.dirname(fileURLToPath(import.meta.url));
const python = process.env.H3_TEST_PYTHON || 'python3';
const temporary = await mkdtemp(path.join(tmpdir(), 'h3-paint-e2e-'));
const shots = process.env.H3_E2E_ARTIFACTS_DIR || path.join(temporary, 'artifacts');
const runtime = path.join(temporary, 'runtime');
const projects = path.join(temporary, 'projects');
const forbidden = new Set([8188, 8189, 8790, 8870]);
for (let port = 8790; port <= 8799; port += 1) forbidden.add(port);
const env = {
  ...process.env,
  H3_WORKBENCH_PORT: '0',
  H3_WORKBENCH_RUNTIME_DIR: runtime,
  H3_PROJECTS_ROOT: projects,
  H3_WORKBENCH_DATA_DIR: path.join(temporary, 'data'),
  H3_COMFY_AUTOSTART: '0',
  H3_COMFY_URL: 'http://127.0.0.1:1',
  H3_WORKBENCH_NO_BROWSER: '1',
  H3_WORKBENCH_TEST_MODE: '1',
  PYTHONUTF8: '1',
};
// Calling the file directly redirects to the standalone preview and replaces the fixture state paths.
const backend = spawn(python, ['-X', 'utf8', '-c', "from video_workbench_launcher import main; raise SystemExit(main(['--debug']))"],
  { cwd: root, env, stdio: ['ignore', 'pipe', 'pipe'] });
let logs = '';
backend.stderr.on('data', (chunk) => { logs = (logs + chunk).slice(-5000); });
backend.stdout.on('data', (chunk) => { logs = (logs + chunk).slice(-5000); });
let browser;
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(read, timeout = 20000) {
  const end = Date.now() + timeout;
  let last;
  while (Date.now() < end) {
    try { const value = await read(); if (value) return value; last = value; }
    catch (error) { last = error; if (backend.exitCode !== null) break; }
    await pause(100);
  }
  throw new Error(`paint e2e timed out: ${last?.message || last || ''}\n${logs}`);
}

function abrSample() {
  const pixels = new Uint8Array(8 * 8).fill(255);
  const u16 = (value) => [(value >> 8) & 255, value & 255];
  const u32 = (value) => [(value >>> 24) & 255, (value >>> 16) & 255, (value >>> 8) & 255, value & 255];
  const image = [...u32(0), ...u16(12), ...u32(0), ...u16(0), ...u16(0), ...u16(8), ...u16(8), ...u16(8), 0, ...pixels];
  return Buffer.from([...u16(1), ...u16(1), ...u16(2), ...u32(image.length), ...image]);
}

async function pointerStroke(locator, points, options = {}) {
  const testId = await locator.getAttribute('data-testid');
  await locator.page().evaluate(({ testId, points, options }) => {
    const canvas = document.querySelector(`[data-testid="${testId}"]`);
    const rect = canvas.getBoundingClientRect();
    const frame = canvas.closest('.paint-stage-frame');
    const parent = frame?.offsetParent;
    const matrix = frame ? new DOMMatrix(getComputedStyle(frame).transform) : null;
    const toClient = ([x, y]) => {
      if (!parent) return { x: rect.left + x * rect.width / canvas.width, y: rect.top + y * rect.height / canvas.height };
      const origin = parent.getBoundingClientRect();
      const p = new DOMPoint(x * frame.offsetWidth / canvas.width, y * frame.offsetHeight / canvas.height).matrixTransform(matrix);
      return { x: origin.left + frame.offsetLeft - parent.scrollLeft + p.x, y: origin.top + frame.offsetTop - parent.scrollTop + p.y };
    };
    const fire = (type, point, buttons) => {
      const { x, y } = toClient(point);
      canvas.dispatchEvent(new PointerEvent(type, {
        bubbles: true, cancelable: true, clientX: x, clientY: y,
        pointerId: options.pointerId || 1, pointerType: options.pointerType || 'pen', pressure: options.pressure ?? 0.55,
        buttons, isPrimary: true, width: options.width || 1, height: options.width || 1,
      }));
    };
    fire('pointerdown', points[0], 1);
    for (const point of points.slice(1)) fire('pointermove', point, 1);
    fire('pointerup', points[points.length - 1], 0);
    // The editor composites the remaining dabs on the next animation frame.
    return new Promise(resolve => requestAnimationFrame(() => resolve()));
  }, { testId, points, options });
}

const dist = process.env.H3_TEST_DIST_DIR || path.join(root, 'dist');
const companionHtml = path.join(dist, 'companion.html');
assert.ok(existsSync(companionHtml), 'companion.html is missing from the production build');
const companionPage = readFileSync(companionHtml, 'utf8');
assert.doesNotMatch(companionPage, /CanvasWorkbench|@xyflow\/react/);
for (const match of companionPage.matchAll(/(?:src|href)="([^"]+)"/g)) {
  const relative = match[1].replace(/^\//, '');
  const file = path.join(dist, relative);
  if (!existsSync(file) || !file.endsWith('.js')) continue;
  const source = readFileSync(file, 'utf8');
  assert.doesNotMatch(source, /CanvasWorkbench|@xyflow\/react|node_modules\/three/);
}

try {
  const instance = await until(async () => JSON.parse(await readFile(path.join(runtime, 'instance.json'), 'utf8')));
  assert.ok(!forbidden.has(instance.port), `launcher bound a forbidden port ${instance.port}`);
  const base = `http://127.0.0.1:${instance.port}`;
  const token = instance.token;
  const api = async (route, payload, method = payload ? 'POST' : 'GET') => {
    const response = await fetch(base + route, { method, headers: { 'X-H3-Token': token, ...(payload ? { 'Content-Type': 'application/json' } : {}) }, ...(payload ? { body: JSON.stringify(payload) } : {}) });
    const result = await response.json();
    assert.ok(response.ok, `${method} ${route} ${JSON.stringify(result)}`);
    return result;
  };
  const paint = createPaintData({ title: '绘画节点', paper: { width: 480, height: 320, background: 'white', guideGrid: 'thirds' } });
  const fixture = await api('/api/projects', { name: 'Paint node synthetic QA', canvas: { nodes: [
    { id: 'paint1', type: 'paint', position: { x: 40, y: 80 }, data: paint },
    { id: 'adjust', type: 'imageProcess', position: { x: 460, y: 40 }, data: { mode: 'colorAdjust', title: '颜色调整', status: 'idle', brightness: 8 } },
    { id: 'blend', type: 'imageProcess', position: { x: 460, y: 360 }, data: { mode: 'imageBlend', title: '图像混合', status: 'idle', blendMode: 'multiply', opacity: 80, fit: 'cover' } },
  ], edges: [
    { id: 'paint-adjust', source: 'paint1', target: 'adjust', sourceHandle: 'ref', targetHandle: 'guide' },
    { id: 'paint-blend', source: 'paint1', target: 'blend', sourceHandle: 'ref', targetHandle: 'base' },
  ], viewport: { x: 20, y: 20, zoom: 0.85 } } });
  await mkdir(shots, { recursive: true });
  browser = await chromium.launch({ headless: true, args: ['--disable-gpu', '--disable-webgl'] });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.goto(base);
  await page.locator('.project-open').click();
  const node = (id) => page.locator(`.react-flow__node[data-id="${id}"]`);
  await node('paint1').waitFor();
  await node('paint1').click({ position: { x: 24, y: 18 } });
  await page.screenshot({ path: path.join(shots, 'paint-canvas-connections.png') });
  const beforeNodes = await page.locator('.react-flow__node').count();
  await node('paint1').getByTestId('paint-open').click();
  const editor = page.getByTestId('paint-editor');
  await editor.waitFor();
  page.setDefaultTimeout(5500);
  const stageDigest = () => page.getByTestId('paint-stage').evaluate(async canvas => {
    const pixels = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data;
    return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', pixels))).join(',');
  });
  await checkPaintTools(page, pointerStroke, shots);
  await page.getByTestId('paint-color').fill('#5982b1');
  const blank = await stageDigest();
  await pointerStroke(page.getByTestId('paint-stage'), [[22, 26], [85, 35]], { pressure: 1 });
  const originalStroke = await stageDigest();
  assert.notEqual(originalStroke, blank);
  await (await action(page, 'save')).click();
  await until(async () => (await page.getByTestId('paint-message').innerText()).includes('已保存'));
  await (await action(page, 'close')).click();
  await editor.waitFor({ state: 'hidden' });
  const persisted = (await api(`/api/projects/${fixture.id}`)).canvas.nodes.find(item => item.id === 'paint1').data;
  const layerURL = '**/' + persisted.layers[0].assetPath.split('/').pop();
  const missing = route => route.fulfill({ status: 404, body: 'missing' });
  await page.route(layerURL, missing);
  await node('paint1').getByTestId('paint-open').click();
  await page.getByTestId('paint-load-retry').waitFor();
  assert.equal(await page.getByTestId('paint-save').isDisabled(), true);
  await page.unroute(layerURL, missing);
  await page.getByTestId('paint-load-retry').click();
  await until(async () => (await stageDigest()) === originalStroke);
  await (await action(page, 'close')).click();
  await editor.waitFor({ state: 'hidden' });
  await page.reload();
  await until(async () => (await node('paint1').isVisible()) || (await page.locator('.project-open').isVisible()));
  if (await page.locator('.project-open').isVisible()) await page.locator('.project-open').click();
  await node('paint1').click({ position: { x: 24, y: 18 } });
  await node('paint1').getByTestId('paint-open').click();
  await until(async () => (await stageDigest()) === originalStroke);
  const hostPlacement = await paintPlacement(page);
  assert.deepEqual(hostPlacement.top, ['selection', 'transform', 'paint', 'smudge', 'eraser', 'layers', 'color']);
  await openPaintPanel(page, 'layers');
  const blendLabels = await page.getByTestId('paint-blend').locator('option').allTextContents();
  const blendValues = await page.getByTestId('paint-blend').locator('option').evaluateAll((options) => options.map((option) => option.value));
  assert.deepEqual(blendLabels, ['正常', '正片叠底', '滤色', '添加', '叠加', '柔光', '变暗', '变亮', '差值', '强光']);
  assert.deepEqual(blendValues, ['normal', 'multiply', 'screen', 'add', 'overlay', 'soft-light', 'darken', 'lighten', 'difference', 'hard-light']);
  assert.equal(blendLabels.includes('multiply'), false);
  const openList = async (testId, place) => page.evaluate(({ id, place }) => {
    const select = document.querySelector(`[data-testid="${id}"]`);
    select.size = select.options.length;
    select.style.position = 'fixed';
    select.style.zIndex = '200';
    select.style.width = '220px';
    select.style.height = `${select.options.length * 32}px`;
    select.style.maxHeight = 'none';
    select.style.left = `${place.left}px`;
    select.style.top = `${place.top}px`;
  }, { id: testId, place });
  const closeList = async (testId) => page.evaluate((id) => {
    const select = document.querySelector(`[data-testid="${id}"]`);
    select.removeAttribute('size');
    select.style.position = '';
    select.style.zIndex = '';
    select.style.width = '';
    select.style.height = '';
    select.style.maxHeight = '';
    select.style.left = '';
    select.style.top = '';
  }, testId);
  await openList('paint-blend', { left: 980, top: 80 });
  await page.screenshot({ path: path.join(shots, 'paint-blend-labels.png'), clip: { x: 960, y: 60, width: 260, height: 280 } });
  await closeList('paint-blend');
  await openPaintPanel(page, 'paper');
  await openList('paint-paper-background', { left: 360, top: 80 });
  await openList('paint-paper-texture', { left: 600, top: 80 });
  await openList('paint-guides', { left: 840, top: 80 });
  await page.screenshot({ path: path.join(shots, 'paint-paper-labels.png'), clip: { x: 340, y: 60, width: 760, height: 280 } });
  for (const testId of ['paint-paper-background', 'paint-paper-texture', 'paint-guides']) await closeList(testId);
  await page.getByTestId('paint-guides').selectOption('thirds');
  await setBrushSize(page, '36');
  const stage = page.getByTestId('paint-stage');
  await pointerStroke(stage, [[30, 40], [180, 70], [220, 160]], { pointerType: 'pen', pressure: 0.35 });
  await pointerStroke(stage, [[240, 40], [300, 200]], { pointerType: 'pen', pressure: 0.9 });
  const ink = async () => Number(await page.getByTestId('paint-ink').innerText());
  const pixelLater = async (x, y) => page.evaluate(({ x, y }) => {
    const canvas = document.querySelector('[data-testid="paint-stage"]');
    return Array.from(canvas.getContext('2d').getImageData(x, y, 1, 1).data);
  }, { x, y });
  assert.ok(await ink() > 0, 'pen pressure strokes left no ink');
  await page.waitForFunction(() => /^笔 \d+%$/.test(document.querySelector('[data-testid="paint-input-source"]')?.textContent || ''));
  const drawn = await ink();
  await openPaintPanel(page, 'brush');
  await page.getByTestId('paint-palm').check();
  await pointerStroke(stage, [[20, 20], [80, 80]], { pointerType: 'touch', pressure: 1, width: 48 });
  assert.equal(await ink(), drawn, 'palm rejection let a touch stroke paint');
  const strokePixel = await pixelLater(270, 120);
  await page.locator('.paint-editor-bar h2').click();
  await page.keyboard.press('Control+z');
  await until(async () => (await pixelLater(270, 120)).every((channel, index) => channel === strokePixel[index]) === false || (await pixelLater(270, 120))[0] > strokePixel[0]);
  const undonePixel = await pixelLater(270, 120);
  await page.keyboard.press('Control+Shift+z');
  await until(async () => {
    const current = await pixelLater(270, 120);
    return current.some((channel, index) => channel !== undonePixel[index]);
  });
  assert.equal(await page.locator('.react-flow__node').count(), beforeNodes, 'editor undo changed the React Flow graph');
  await openPaintPanel(page, 'brush');
  await page.getByTestId('paint-hex').fill('#e10600');
  await ensurePaintTool(page, 'select-rect');
  await pointerStroke(stage, [[40, 40], [160, 150]], { pointerType: 'mouse' });
  await page.locator('.paint-editor-bar h2').click();
  await page.keyboard.press('Alt+Delete');
  const filled = await pixelLater(90, 90);
  assert.ok(filled[0] > 180 && filled[1] < 40, `Alt+Delete did not fill the selection: ${filled}`);
  assert.deepEqual((await pixelLater(8, 8)).slice(0, 3), [255, 255, 255], 'Alt+Delete painted outside the selection');
  const originalZoom = Number(await page.getByTestId('paint-zoom').inputValue());
  await page.keyboard.press('Control+=');
  assert.ok(Number(await page.getByTestId('paint-zoom').inputValue()) > originalZoom, 'Ctrl+= did not zoom the canvas');
  await page.keyboard.press('Control+-');
  assert.equal(Number(await page.getByTestId('paint-zoom').inputValue()), originalZoom);
  await page.keyboard.press('Control+1');
  assert.equal(await page.getByTestId('paint-zoom').inputValue(), '100');
  const frame = page.locator('.paint-stage-frame');
  const startTransform = await frame.evaluate(element => getComputedStyle(element).transform);
  const box = await stage.boundingBox();
  await page.keyboard.down('Space');
  await page.mouse.move(box.x + 80, box.y + 80);
  await page.mouse.down();
  await page.mouse.move(box.x + 122, box.y + 95, { steps: 4 });
  await page.mouse.up();
  await page.keyboard.up('Space');
  assert.notEqual(await frame.evaluate(element => getComputedStyle(element).transform), startTransform, 'Space drag did not pan');
  assert.deepEqual(await pixelLater(90, 90), filled, 'Space drag changed the drawing');
  await page.keyboard.press('Control+0');
  assert.equal(Number(await page.getByTestId('paint-zoom').inputValue()), originalZoom, 'Ctrl+0 did not restore fit');

  await openPaintPanel(page, 'layers');
  const layersBeforeFill = await page.locator('.paint-layer').count();
  await page.keyboard.press('Control+Alt+Shift+n');
  await until(async () => await page.locator('.paint-layer').count() === layersBeforeFill + 1);
  await page.keyboard.press('Alt+Shift+Backspace');
  assert.deepEqual(await pixelLater(90, 90), filled, 'preserve-transparency fill painted a fresh layer');
  await page.getByTestId('paint-actions').click();
  await page.getByTestId('paint-action-whole-layer-fill').click();
  assert.deepEqual((await pixelLater(8, 8)).slice(0, 3), [225, 6, 0], 'explicit layer fill was clipped by the retained selection');
  await page.keyboard.press('Control+z');
  await page.keyboard.press('Control+d');
  await page.keyboard.press('Alt+Backspace');
  assert.deepEqual((await pixelLater(8, 8)).slice(0, 3), [225, 6, 0], 'foreground shortcut did not fill the new layer after deselecting');
  await page.keyboard.press('Control+Backspace');
  assert.deepEqual((await pixelLater(8, 8)).slice(0, 3), [255, 255, 255], 'background shortcut did not fill the whole layer');
  await page.keyboard.press('Control+z');
  await page.keyboard.press('Control+z');
  await page.keyboard.press('Control+z');
  await ensurePaintTool(page, 'select-rect');
  await pointerStroke(stage, [[40, 40], [160, 150]], { pointerType: 'mouse' });
  await page.getByTestId('paint-color').fill('#2255aa');
  await ensurePaintTool(page, 'brush');
  await pointerStroke(stage, [[70, 70], [120, 110]], { pointerType: 'pen', pressure: 0.8 });
  const pixel = pixelLater;
  const outside = await pixel(8, 8);
  assert.deepEqual(outside.slice(0, 3), [255, 255, 255], 'a clipped stroke painted outside the selection');
  const inside = await pixel(90, 90);
  assert.ok(inside[2] > inside[0], 'the blue stroke did not land inside the selection');
  await ensurePaintTool(page, 'select-wand');
  await pointerStroke(stage, [[90, 90]], { pointerType: 'mouse' });
  await ensurePaintTool(page, 'move');
  await pointerStroke(stage, [[90, 90], [110, 100]], { pointerType: 'mouse' });
  await page.locator('.paint-editor-bar h2').click();
  await page.keyboard.press('Control+c');
  await page.keyboard.press('Control+v');
  await openPaintPanel(page, 'layers');
  await until(async () => await page.locator('.paint-layer').count() >= 2);
  await page.keyboard.press('Control+Shift+i');
  await page.keyboard.press('Alt+Delete');
  await page.getByTestId('paint-add-layer').click();
  await page.getByTestId('paint-layer-opacity').fill('60');
  await page.getByTestId('paint-blend').selectOption('multiply');
  await ensurePaintTool(page, 'brush');
  await pointerStroke(stage, [[200, 80], [260, 140]], { pointerType: 'pen', pressure: 0.7 });
  await (await action(page, 'output')).selectOption('mask');
  await (await action(page, 'save')).click();
  let saved = await until(async () => {
    const doc = await api(`/api/projects/${fixture.id}`);
    const nodeData = doc.canvas.nodes.find((item) => item.id === 'paint1').data;
    return nodeData.assetPath && nodeData.paintSignature !== persisted.paintSignature && nodeData.outputMode === 'mask' ? doc : null;
  });
  let paintData = saved.canvas.nodes.find((item) => item.id === 'paint1').data;
  assert.equal(paintData.outputMode, 'mask');
  assert.match(paintData.assetPath, /^assets\//);
  assert.equal(JSON.stringify(paintData).includes('data:image'), false);
  assert.equal(JSON.stringify(paintData).includes('base64'), false);
  const maskSignature = paintData.paintSignature;
  await (await action(page, 'output')).selectOption('transparent');
  await pointerStroke(stage, [[150, 40], [190, 180]], { pointerType: 'pen', pressure: 0.6 });
  await (await action(page, 'save')).click();
  saved = await until(async () => {
    const doc = await api(`/api/projects/${fixture.id}`);
    const nodeData = doc.canvas.nodes.find((item) => item.id === 'paint1').data;
    return nodeData.paintSignature && nodeData.paintSignature !== maskSignature ? doc : null;
  });
  paintData = saved.canvas.nodes.find((item) => item.id === 'paint1').data;
  const downstream = imageProcessSnapshot('adjust', saved.canvas.nodes, saved.canvas.edges);
  assert.match(downstream.signature, new RegExp(paintData.paintSignature));
  await node('adjust').locator('.image-process-preview img').waitFor({ timeout: 15000 });
  await openPaintPanel(page, 'layers');
  await page.getByTestId('paint-extract').click();
  await page.getByTestId('paint-extract-mask').click();
  saved = await until(async () => {
    const doc = await api(`/api/projects/${fixture.id}`);
    const media = doc.canvas.nodes.filter((item) => item.type === 'media');
    return media.length >= 2 && media.some((item) => item.data.mediaRole === 'mask') ? doc : null;
  });
  await openPaintPanel(page, 'brush');
  await page.getByTestId('paint-abr-file').setInputFiles({ name: 'tip.abr', mimeType: 'application/octet-stream', buffer: abrSample() });
  await until(async () => {
    if (await page.locator('[data-testid^="paint-brush-br_"]').count()) return true;
    throw new Error(await page.getByTestId('paint-message').innerText());
  });
  await page.locator('[data-testid^="paint-brush-br_"]').last().click();
  await ensurePaintTool(page, 'brush');
  await pointerStroke(stage, [[60, 200], [200, 240]], { pointerType: 'pen', pressure: 0.75 });
  await page.screenshot({ path: path.join(shots, 'paint-editor.png') });
  await openPaintPanel(page, 'brush');
  await page.locator('#paint-brush-panel, [data-testid="paint-brush-panel"], [data-testid="paint-panel-brush"]').first().screenshot({ path: path.join(shots, 'paint-brush-panel.png') });
  await openPaintPanel(page, 'layers');
  await page.getByTestId('paint-layer-ops').screenshot({ path: path.join(shots, 'paint-layer-ops.png') });
  await setBrushSize(page, '120');
  await pointerStroke(stage, [[80, 220], [220, 250]], { pointerType: 'pen', pressure: 0.8 });
  const broad = await pixelLater(150, 235);
  assert.ok(broad[2] > 20 || broad[3] > 0, 'the enlarged abr tip left no mark');
  await page.screenshot({ path: path.join(shots, 'paint-abr-try.png') });
  await openPaintPanel(page, 'layers');
  const layerCount = await page.locator('.paint-layer').count();
  await page.getByTestId('paint-merge-down').click();
  await until(async () => await page.locator('.paint-layer').count() < layerCount);
  await page.locator('.paint-editor-bar h2').click();
  await page.keyboard.press('Control+z');
  await until(async () => await page.locator('.paint-layer').count() === layerCount);
  await setBrushSize(page, '4');
  await page.getByTestId('paint-rotation').fill('45');
  const target = await page.evaluate(() => {
    const frame = document.querySelector('.paint-stage-frame');
    const parent = frame.offsetParent;
    const parentRect = parent.getBoundingClientRect();
    const p = new DOMPoint(300, 40).matrixTransform(new DOMMatrix(getComputedStyle(frame).transform));
    return { x: parentRect.left + frame.offsetLeft - parent.scrollLeft + p.x, y: parentRect.top + frame.offsetTop - parent.scrollTop + p.y };
  });
  const beforeHit = await pixelLater(300, 40);
  await page.evaluate(({ x, y }) => {
    const canvas = document.querySelector('[data-testid="paint-stage"]');
    const fire = (type, buttons) => canvas.dispatchEvent(new PointerEvent(type, {
      bubbles: true, cancelable: true, clientX: x, clientY: y, pointerId: 7, pointerType: 'pen', pressure: 0.9, buttons, isPrimary: true,
    }));
    fire('pointerdown', 1);
    fire('pointerup', 0);
  }, target);
  const hitPixel = await pixelLater(300, 40);
  assert.ok(hitPixel.some((channel, index) => channel !== beforeHit[index]), `rotated stroke missed 300,40 (${hitPixel})`);
  await page.keyboard.press('Control+d');
  await openPaintPanel(page, 'layers');
  await page.getByTestId('paint-add-layer').click();
  await ensurePaintTool(page, 'geometry');
  await page.getByLabel('几何形状').selectOption('rect-fill');
  await page.getByTestId('paint-color').fill('#f17aab');
  await pointerStroke(stage, [[350, 223], [440, 272]], { pointerType: 'mouse' });
  await openPaintPanel(page, 'layers');
  await page.getByTestId('paint-add-layer').click();
  await ensurePaintTool(page, 'brush');
  const inkBeforeLan = await ink();
  await revealHostLan(page);
  await page.getByTestId('paint-lan-open').click();
  await page.getByTestId('paint-lan-code').waitFor();
  await page.getByTestId('paint-lan-card').scrollIntoViewIfNeeded();
  await page.getByTestId('paint-lan-card').screenshot({ path: path.join(shots, 'paint-lan-qr.png') });
  const link = await page.getByTestId('paint-lan-link').innerText();
  assert.match(link, /^http:\/\/[^/]+:\d+\/companion\?code=\d{6}$/);
  const lanPort = Number(new URL(link).port);
  assert.ok(!forbidden.has(lanPort));
  const tablet = await browser.newContext({ viewport: { width: 900, height: 700 }, hasTouch: true });
  const companion = await tablet.newPage();
  await companion.goto(link);
  const tabletEditor = companion.getByTestId('paint-editor');
  await tabletEditor.waitFor();
  await checkPaintNavigation(companion, "返回配对");
  assert.equal(await companion.locator('[data-testid^="companion-"]').count(), 0, 'tablet still exposes obsolete companion controls');
  assert.deepEqual(await paintPlacement(companion), await paintPlacement(page), 'PC and tablet paint controls are not in the same places');
  let diskProject;
  for (const entry of await readdir(projects, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const directory = path.join(projects, entry.name);
    const project = await readFile(path.join(directory, 'project.json'), 'utf8').catch(() => null);
    if (project && JSON.parse(project).id === fixture.id) diskProject = directory;
  }
  assert.ok(diskProject, 'paired project must exist on disk');
  const remoteLayers = async () => {
    const doc = await api(`/api/projects/${fixture.id}`);
    const data = doc.canvas.nodes.find((item) => item.id === 'paint1').data;
    const layers = [];
    for (const layer of data.layers || []) {
      if (!layer.assetPath) continue;
      const bytes = await readFile(path.join(diskProject, layer.assetPath));
      layers.push({ id: layer.id, path: layer.assetPath, sha256: createHash('sha256').update(bytes).digest('hex') });
    }
    return { signature: data.paintSignature, layers };
  };
  const tabletStage = companion.getByTestId('paint-stage');
  const tabletPixel = (x, y) => tabletStage.evaluate((el, point) => [...el.getContext('2d').getImageData(point.x, point.y, 1, 1).data], { x, y });
  const openedRemote = await remoteLayers();
  const companionInk = async () => Number(await companion.getByTestId('paint-ink').innerText());
  const inkAtOpen = await companionInk();
  await pointerStroke(tabletStage, [[30, 30], [80, 70]], { pointerType: 'touch', pressure: 1, width: 12 });
  assert.equal(await companionInk(), inkAtOpen, 'palm rejection allowed a finger stroke');
  await setBrushSize(companion, '30');
  await pointerStroke(tabletStage, [[40, 40], [140, 90], [180, 150]], { pointerType: 'pen', pressure: 0.8 });
  const drawnInk = await companionInk();
  assert.ok(drawnInk > inkAtOpen, 'tablet stroke did not paint locally');
  await tabletEditor.getByRole('button', { name: '撤销', exact: true }).click();
  await until(async () => await companionInk() < drawnInk);
  await pointerStroke(tabletStage, [[50, 60], [160, 110]], { pointerType: 'pen', pressure: 0.85 });
  await companion.screenshot({ path: path.join(shots, 'paint-lan-companion.png') });
  await until(async () => await ink() > inkBeforeLan, 10000);
  const beforeLanOutside = await pixelLater(340, 240);
  await companion.getByTestId('paint-color').fill('#00bb77');
  await ensurePaintTool(companion, 'bucket');
  await pointerStroke(tabletStage, [[365, 240]], { pointerType: 'touch' });
  const tabletFar = await tabletPixel(425, 247);
  assert.deepEqual(tabletFar, [0, 187, 119, 255], 'tablet must fill to the far side of the same region');
  await until(async () => (await pixelLater(425, 247)).join() === tabletFar.join(), 10000);
  assert.deepEqual(await pixelLater(340, 240), beforeLanOutside, 'LAN bucket must preserve adjacent colors');
  await companion.getByTestId('paint-color').fill('#7266e0');
  const well = await companion.getByTestId('paint-drop-well').boundingBox();
  const [tx, ty] = await tabletStage.evaluate(canvas => {
    const rect = canvas.getBoundingClientRect();
    if (Math.abs(rect.width / rect.height - canvas.width / canvas.height) > 0.02) throw new Error('tablet stretched the paper');
    return [rect.left + rect.width * 365 / canvas.width, rect.top + rect.height * 240 / canvas.height];
  });
  const touch = await tablet.newCDPSession(companion);
  const finger = (type, x, y) => touch.send('Input.dispatchTouchEvent', { type, touchPoints: type === 'touchEnd' ? [] : [{ x, y, id: 1 }] });
  await finger('touchStart', well.x + well.width / 2, well.y + well.height / 2);
  await finger('touchMove', tx, ty);
  await companion.locator('.paint-color-ghost b').filter({hasText:'按边界填色'}).waitFor();
  await finger('touchMove', tx + 12, ty);
  await finger('touchEnd');
  await until(async () => (await pixelLater(425, 247)).join() === '114,102,224,255', 10000);
  assert.deepEqual(await pixelLater(340, 240), beforeLanOutside);
  const beforeSelect = await remoteLayers();
  const hostOutside = await pixelLater(8, 8);
  const tabletOutside = await tabletPixel(8, 8);
  await companion.getByTestId('paint-color').fill('#cc3344');
  await ensurePaintTool(companion, 'select-rect');
  assert.equal(await companion.getByTestId('paint-selection-toolbar').isVisible(), true);
  await pointerStroke(tabletStage, [[12, 12], [36, 36]], { pointerType: 'pen' });
  await fillSelection(companion);
  const selectedFill = await tabletPixel(20, 20);
  assert.ok(selectedFill[0] > 160 && selectedFill[1] < 90, `tablet selection fill missed: ${selectedFill}`);
  assert.deepEqual(await tabletPixel(8, 8), tabletOutside, 'tablet selection fill painted outside');
  await until(async () => (await pixelLater(20, 20)).join() === selectedFill.join(), 10000);
  assert.deepEqual(await pixelLater(8, 8), hostOutside, 'host changed pixels outside the tablet selection');
  await (await action(companion, 'save')).click();
  await until(async () => (await companion.getByTestId('paint-message').innerText()).includes('已保存'), 20000);
  const savedRemote = await until(async () => {
    const remote = await remoteLayers();
    const changed = remote.layers.some((layer) => beforeSelect.layers.some((item) => item.id === layer.id && item.sha256 !== layer.sha256));
    return changed && remote.signature !== openedRemote.signature ? remote : null;
  }, 20000);
  assert.ok(savedRemote.layers.length >= beforeSelect.layers.length, 'saved project dropped paint layers');
  await page.screenshot({ path: path.join(shots, 'paint-lan-synced.png') });
  const hostFill = await pixelLater(20, 20);
  await (await action(companion, 'close')).click();
  await tabletEditor.waitFor({ state: 'hidden' });
  await companion.getByRole('button', { name: '重新打开画板' }).click();
  await companion.getByTestId('paint-editor').waitFor();
  await until(async () => (await tabletPixel(20, 20)).join() === selectedFill.join(), 10000);
  assert.deepEqual(await pixelLater(20, 20), hostFill, 'host pixels changed while the tablet editor was closed');
  const reopenedRemote = await remoteLayers();
  assert.deepEqual(reopenedRemote.layers, savedRemote.layers, 'reopening the tablet changed layer files on the host disk');
  assert.deepEqual(await paintPlacement(companion), await paintPlacement(page));
  // Losing the bridge must not prevent a PC drawing from reaching the project file.
  const unavailable = '**/api/paint/lan/document*';
  await page.route(unavailable, route => route.fulfill({ status: 503, contentType: 'application/json', body: '{"message":"test bridge offline"}' }));
  await ensurePaintTool(page, 'brush');
  await page.keyboard.press('Control+d');
  await pointerStroke(stage, [[270,255],[294,268]], { pointerType: 'pen', pressure: 0.9 });
  await (await action(page, 'save')).click();
  await until(async () => (await page.getByTestId('paint-message').innerText()).includes('已保存到此电脑'));
  const offline = await remoteLayers();
  assert.notEqual(offline.signature, reopenedRemote.signature, 'desktop project did not save while LAN was interrupted');
  await page.unroute(unavailable);
  await (await action(page, 'save')).click();
  await until(async () => (await page.getByTestId('paint-message').innerText()).includes('已保存到项目素材'));
  if (!(await page.getByTestId('paint-lan-stop').isVisible())) await (await revealHostLan(page)).click();
  await page.getByTestId('paint-lan-stop').click();
  await until(async () => {
    try {
      const response = await fetch(link.replace(/\/companion.*/, '/api/lan/session'));
      return response.status === 401 || response.status === 404 || !response.ok;
    } catch { return true; }
  });
  const closed = await fetch(link.replace(/\/companion.*/, '/api/lan/session')).catch(() => null);
  if (closed) assert.notEqual(closed.status, 200);
  // A new editor starts its revision counter over. Exercise recovery through
  // the actual project PUT as asset upload failures use a different path.
  await (await action(page, 'close')).click();
  await editor.waitFor({ state: 'hidden' });
  await page.getByTitle('适应画布', { exact: true }).click();
  await node('paint1').click({ position: { x: 24, y: 18 } });
  await node('paint1').getByTestId('paint-open').click();
  const output = await action(page, 'output');
  const beforeMode = await output.inputValue();
  const afterMode = beforeMode === 'mask' ? 'transparent' : 'mask';
  const projectRoute = '**/api/projects/' + fixture.id;
  const rejectWrite = route => route.request().method() === 'PUT'
    ? route.fulfill({ status: 503, contentType: 'application/json', body: '{"message":"test write failure"}' })
    : route.continue();
  await page.waitForFunction(() => !document.querySelector('[data-testid="paint-message"]')?.textContent.includes('载入'));
  await output.selectOption(afterMode);
  await page.route(projectRoute, rejectWrite);
  await (await action(page, 'close')).click();
  await page.getByTestId('paint-close-guard').waitFor();
  const savedMode = async () => (await api(`/api/projects/${fixture.id}`)).canvas.nodes.find(item => item.id === 'paint1').data.outputMode;
  assert.equal(await savedMode(), beforeMode);
  await page.unroute(projectRoute, rejectWrite);
  await page.getByTestId('paint-close-retry').click();
  await editor.waitFor({ state: 'hidden' });
  assert.equal(await savedMode(), afterMode);
  assert.deepEqual(errors, []);
  await checkPaintLineart(browser, base, token, shots);
  await checkPaintMcp(browser, base, token, python);
  console.log(`PAINT_E2E_OK port=${instance.port} lan=${lanPort}`);
} finally {
  await browser?.close().catch(() => {});
  if (backend.exitCode === null) backend.kill('SIGTERM');
  await rm(temporary, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
}
