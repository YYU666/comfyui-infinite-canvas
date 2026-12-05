import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import readline from 'node:readline';
import { chromium } from './test-browser.mjs';

const [directory, python] = process.argv.slice(2);
assert(directory && python, 'Pass an evidence directory and an existing Windows Python executable.');
const root = path.resolve(directory);
await mkdir(root, { recursive: true });
let server, lines;
function startBackend() {
  server = spawn(python, ['-B', '-X', 'utf8', 'terrain-test-transport.py', root], {
    stdio: ['pipe', 'pipe', 'inherit'], windowsHide: true,
  });
  lines = readline.createInterface({ input: server.stdout })[Symbol.asyncIterator]();
}
async function stopBackend() {
  if (server.exitCode !== null) return;
  const exit = once(server, 'exit');
  server.stdin.end();
  assert.equal((await exit)[0], 0);
}
startBackend();
let serial = Promise.resolve();
function request(message) {
  const operation = serial.then(async () => {
    server.stdin.write(JSON.stringify(message) + '\n');
    const line = await lines.next();
    assert(!line.done, 'Fixture backend exited.');
    const reply = JSON.parse(line.value);
    if (reply.error) throw new Error(reply.error);
    return reply.result;
  });
  serial = operation.catch(() => {});
  return operation;
}
const evidence = { errors: [], requests: [], externalRequests: [], steps: [] };
const origin = 'http://127.0.0.1:49271';
const browser = await chromium.launch({ headless: true, args: [
  '--disable-gpu', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-background-networking',
] });
try {
  Object.assign(evidence, await request({ seed: true }));
  const context = await browser.newContext({ viewport: { width: 1640, height: 1020 }, serviceWorkers: 'block' });
  await context.addInitScript(() => {
    window.fixtureTools = new Map();
    Object.defineProperty(document, 'modelContext', { value: { registerTool(tool) { fixtureTools.set(tool.name, tool); } } });
    window.EventSource = class { addEventListener() {} close() {} };
  });
  await context.route('**/*', async route => {
    const requestData = route.request();
    const url = new URL(requestData.url());
    if (url.origin !== origin) {
      evidence.externalRequests.push(url.origin);
      return route.abort();
    }
    if (/^\/api\/(projects|pcg)(?:\/|$)/.test(url.pathname)) {
      const reply = await request({ method: requestData.method(), path: url.pathname + url.search,
        headers: Object.fromEntries([['If-Match', 'if-match'], ['Content-Type', 'content-type']]
          .flatMap(([name, key]) => requestData.headers()[key] === undefined ? [] : [[name, requestData.headers()[key]]])),
        body: requestData.postDataBuffer()?.toString('base64') || '' });
      const report = reply.json?.task?.result?.report;
      evidence.requests.push({ path: url.pathname, method: requestData.method(), status: reply.status,
        ...(reply.json?.code && { code: reply.json.code }),
        ...(reply.json?.task && { taskStatus: reply.json.task.status, taskError: reply.json.task.error }),
        ...(report && { computed: report.computedNodes, cached: report.cacheHits }) });
      return route.fulfill({ status: reply.status, headers: reply.headers,
        ...(Object.hasOwn(reply, 'json') ? { json: reply.json } : { body: Buffer.from(reply.bytes, 'base64') }) });
    }
    if (url.pathname === '/api/health') return route.fulfill({ json: { ok: true, runtimeMode: 'unified-native', comfy: { enabled: false, running: false } } });
    if (url.pathname === '/api/settings') return route.fulfill({ json: { notifications: false, checkUpdatesOnLaunch: false } });
    if (url.pathname.startsWith('/api/')) {
      evidence.requests.push({ path: url.pathname, method: requestData.method(), fixture: true });
      return route.fulfill({ json: {} });
    }
    const asset = url.pathname === '/' ? 'index.html' : url.pathname.slice(1);
    return route.fulfill({ path: path.join('dist', asset) });
  });
  let page;
  async function openPage() {
    page = await context.newPage();
    page.setDefaultTimeout(14000);
    page.on('pageerror', error => evidence.errors.push(error.message));
  }
  await openPage();
  async function open() {
    await page.goto(origin);
    await page.locator('.project-entry').filter({ hasText: 'T09 合成地形' }).dblclick();
    await page.waitForFunction(() => fixtureTools.has('canvas_create_node'));
  }
  async function tool(name, args) {
    const value = await page.evaluate(async ({ name, args }) => JSON.parse(await fixtureTools.get(name).execute(args)), { name, args });
    assert.equal(value.ok, true, JSON.stringify(value));
    return value;
  }
  const card = id => page.locator('.react-flow__node[data-id="' + id + '"]');
  async function focus(id) { await tool('canvas_focus_node', { nodeId: id }); }
  async function create(operation, x, y) {
    return (await tool('canvas_create_node', { preset: 'pcg_' + operation, x, y })).node.id;
  }
  const connect = (sourceId, targetId, targetHandle) => tool('canvas_connect_nodes', { sourceId, sourceHandle: 'raster', targetId, targetHandle });
  const set = (nodeId, parameters) => tool('canvas_update_node', { nodeId, settings: { parameters } });
  async function download(node, label, file) {
    const [event] = await Promise.all([page.waitForEvent('download'), node.getByRole('button', { name: label, exact: true }).click()]);
    await event.saveAs(path.join(root, file));
  }
  async function run(id) {
    await focus(id);
    await card(id).getByRole('button', { name: '运行', exact: true }).click();
    const receipt = card(id).locator('[data-pcg-status="succeeded"], [data-pcg-status="failed"], [data-pcg-status="cancelled"]');
    await receipt.waitFor({ timeout: 45000 });
    assert.equal(await receipt.getAttribute('data-pcg-status'), 'succeeded', await receipt.innerText());
    console.log('CPU terrain run complete', id);
  }
  await open();
  const a = await create('heightmap_source', 0, 0);
  const b = await create('heightmap_source', 320, 0);
  const mask = await create('heightmap_region_mask', 620, 0);
  const blend = await create('heightmap_blend', 950, 0);
  const mesh = await create('heightmap_mesh', 1280, 0);
  Object.assign(evidence, { a, b, mask, blend, mesh });
  for (const [id, file] of [[a, 'ramp-a.png'], [b, 'ramp-b.png']]) {
    await focus(id);
    await card(id).locator('input[type=file]').setInputFiles(path.join(root, file));
    await card(id).getByText('16 位灰度高程 PNG', { exact: true }).waitFor();
  }
  await card(b).locator('input[type=file]').setInputFiles(path.join(root, '8-bit-sketch.png'));
  await card(b).getByText('8 位参考草图', { exact: true }).waitFor();
  await card(b).getByText('16 位灰度高程 PNG', { exact: true }).waitFor();
  evidence.steps.push('16-bit input plus independent 8-bit sketch');
  await connect(a, mask, 'reference');
  await connect(a, blend, 'a');
  await connect(b, blend, 'b');
  await connect(mask, blend, 'mask');
  await connect(blend, mesh, 'raster');
  await set(blend, { mix: 0 });
  await set(mesh, { spanX: 126, spanZ: 252, heightMin: -20, heightMax: 300, layout: '4x4' });
  await run(mesh);
  await download(card(mesh), '下载带米制标定 16 位 PNG', 'calibrated.png');
  await download(card(mesh), '下载完整高程包', 'terrain-4x4.zip');
  evidence.steps.push('calibrated PNG16 and 4x4 R16 exported at exact endpoint');
  await set(blend, { mix: 0.5 });
  await run(mesh);
  await download(card(mesh), '下载完整高程包', 'masked-r32f.zip');
  assert.equal(await card(mesh).getByRole('button', { name: '下载带米制标定 16 位 PNG' }).count(), 0);
  await focus(mask);
  await card(mask).getByRole('button', { name: '绘制矩形遮罩' }).click();
  const region = card(mask).getByRole('group', { name: '矩形遮罩绘图区' });
  const box = await region.boundingBox();
  assert(box);
  await page.mouse.move(box.x + box.width * .18, box.y + box.height * .28);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width * .55, box.y + box.height * .72, { steps: 7 });
  await page.mouse.up();
  const drawn = Object.fromEntries(await card(mask).locator('input[type=number]').evaluateAll(all => all.map(node => [node.name, Number(node.value)])));
  evidence.drawn = drawn;
  assert(drawn.minX > .16 && drawn.minX < .20 && drawn.maxZ > .70 && drawn.maxZ < .74, JSON.stringify(drawn));
  await run(mesh);
  await download(card(mesh), '下载完整高程包', 'redrawn-r32f.zip');
  await focus(blend);
  const maskControls = card(blend).getByLabel('遮罩影响', { exact: true });
  await maskControls.locator('summary').click();
  await maskControls.getByRole('button', { name: '清除遮罩' }).click();
  await maskControls.getByRole('button', { name: '恢复遮罩' }).waitFor();
  await run(mesh);
  await download(card(mesh), '下载完整高程包', 'unmasked-r32f.zip');
  await focus(blend);
  await maskControls.getByRole('button', { name: '恢复遮罩' }).click();
  await maskControls.getByRole('button', { name: '清除遮罩' }).waitFor();
  await run(mesh);
  await download(card(mesh), '下载完整高程包', 'restored-r32f.zip');
  const runsBeforeInvert = evidence.requests.filter(item => item.path === '/api/pcg/run').length;
  await card(mesh).getByRole('checkbox', { name: '反转高低' }).check();
  await card(mesh).getByRole('button', { name: '保存地形参数' }).click();
  await page.waitForTimeout(600);
  assert.equal(evidence.requests.filter(item => item.path === '/api/pcg/run').length, runsBeforeInvert);
  await run(mesh);
  await download(card(mesh), '下载完整高程包', 'inverted-r32f.zip');
  await card(mesh).getByRole('button', { name: '保存地形预览' }).click();
  await page.locator('[data-pcg-viewport-panel]').getByText('已恢复磁盘几何包', { exact: false }).first().waitFor({ timeout: 18000 });
  const runsBeforeReload = evidence.requests.filter(item => item.path === '/api/pcg/run').length;
  await page.close();
  await serial;
  await stopBackend();
  startBackend();
  await openPage();
  await open();
  await page.locator('[data-pcg-viewport-panel]').getByText('已恢复磁盘几何包', { exact: false }).first().waitFor({ timeout: 18000 });
  await focus(mesh);
  assert(await card(mesh).getByRole('checkbox', { name: '反转高低' }).isChecked());
  const state = await tool('canvas_get_state', {});
  evidence.stateEdges = state.edges || state.canvas?.edges;
  assert(evidence.stateEdges?.some(edge => edge.source === mask && edge.target === blend && edge.targetHandle === 'mask'));
  assert.equal(evidence.requests.filter(item => item.path === '/api/pcg/run').length, runsBeforeReload);
  assert(evidence.requests.some(item => item.path === '/api/pcg/wait'
    && JSON.stringify(item.computed) === JSON.stringify([mask, blend, mesh])
    && item.cached.includes(a) && item.cached.includes(b)));
  assert(evidence.requests.some(item => item.path === '/api/pcg/wait'
    && JSON.stringify(item.computed) === JSON.stringify([mesh]) && item.cached.includes(blend)));
  assert.deepEqual(evidence.errors, []);
  assert.deepEqual(evidence.externalRequests, []);
  assert(!evidence.requests.some(item => /^\/(?:api\/comfy|comfy|prompt)(?:\/|$)/.test(item.path)));
  evidence.steps.push('mouse-drawn mask, clear, restore, manual inversion, preserved geometry, no work on reload');
  await page.screenshot({ path: path.join(root, 'terrain-reopened.png') });
} finally {
  await browser.close();
  await serial;
  await stopBackend();
  await writeFile(path.join(root, 'browser-evidence.json'), JSON.stringify(evidence, null, 2));
}
