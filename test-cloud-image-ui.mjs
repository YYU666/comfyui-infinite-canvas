import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium, samePath } from './test-browser.mjs';

const root = path.dirname(fileURLToPath(import.meta.url));
const python = process.env.H3_TEST_PYTHON || 'python';
const temporary = await mkdtemp(path.join(tmpdir(), 'h3-cloud-image-ui-'));
const runtime = path.join(temporary, 'runtime');
const projects = path.join(temporary, 'projects');
const key = randomUUID();
const sample = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ipwAAAABJRU5ErkJggg==';
const calls = [];
const mock = createServer(async (request, response) => {
  const body = [];
  for await (const chunk of request) body.push(chunk);
  calls.push({ method: request.method, url: request.url, body: Buffer.concat(body).toString('utf8') });
  const review = JSON.stringify({ pass: true, score: 93, issues: [], suggestedPromptFix: '调整光线', summary: '可用' });
  const image = { inlineData: { mimeType: 'image/png', data: sample } };
  let result;
  if (request.method === 'GET') result = request.url.startsWith('/v1beta/') ? { models: [] } : { data: [] };
  else if (request.url.includes(':generateContent')) {
    const parts = calls.at(-1).body.includes('responseJsonSchema') ? [{ text: review }] : [image];
    result = { candidates: [{ content: { parts } }] };
  } else result = { data: [{ b64_json: sample }] };
  response.setHeader('Content-Type', 'application/json');
  response.end(JSON.stringify(result));
});
await new Promise(resolve => mock.listen(0, '127.0.0.1', resolve));
const mockUrl = `http://127.0.0.1:${mock.address().port}`;
const env = {
  ...process.env, CUDA_VISIBLE_DEVICES: '-1', OPENAI_API_KEY: '', GEMINI_API_KEY: '', GOOGLE_API_KEY: '',
  HTTP_PROXY: '', HTTPS_PROXY: '', ALL_PROXY: '',
  H3_WORKBENCH_PORT: '0', H3_WORKBENCH_RUNTIME_DIR: runtime, H3_PROJECTS_ROOT: projects,
  H3_WORKBENCH_DATA_DIR: path.join(temporary, 'data'), H3_COMFY_ROOT: path.join(temporary, 'comfy'),
  H3_COMFY_URL: 'http://127.0.0.1:1', H3_COMFY_AUTOSTART: '0', H3_WORKBENCH_NO_BROWSER: '1',
  H3_WORKBENCH_TEST_MODE: '1', PYTHONUTF8: '1',
};
const backend = spawn(python, ['video_workbench_launcher.py'], { cwd: root, env, stdio: ['ignore', 'pipe', 'pipe'] });
let logs = '', browser, base, token;
backend.stderr.on('data', chunk => { logs = (logs + chunk).slice(-3000); });
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(read, timeout = 20000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const result = await read();
    if (result) return result;
    await pause(150);
  }
  throw new Error('Isolated cloud canvas test timed out.');
}
async function api(route, payload) {
  const headers = { 'X-H3-Token': token };
  if (payload) headers['Content-Type'] = 'application/json';
  const response = await fetch(base + route, { method: payload ? 'POST' : 'GET', headers, body: payload && JSON.stringify(payload) });
  const result = await response.json();
  assert.ok(!JSON.stringify(result).includes(key), 'Fixture credential leaked to an API result.');
  if (!response.ok) throw Object.assign(new Error(result.message), { code: result.code });
  return result;
}
try {
  const instance = await until(async () => {
    try { return JSON.parse(await readFile(path.join(runtime, 'instance.json'), 'utf8')); }
    catch { if (backend.exitCode !== null) throw new Error(logs); return null; }
  });
  base = `http://127.0.0.1:${instance.port}`;
  token = instance.token;
  const health = await api('/api/health');
  assert.equal(health.pid, backend.pid);
  assert.ok(samePath(health.projectsRoot, projects));
  const project = await api('/api/projects', { name: 'Cloud image fixture', canvas: { nodes: [], edges: [], viewport: { x: 0, y: 0, zoom: 1 } } });
  browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ viewport: { width: 1500, height: 950 } });
  const page = await context.newPage();
  const pageErrors = [];
  page.on('pageerror', error => pageErrors.push(error.message));
  await page.route('**/*', route => route.request().url().startsWith(base + '/') ? route.continue() : route.abort());
  await page.goto(base);
  await page.locator('.project-open').click();
  await page.getByRole('button', { name: '云服务设置', exact: true }).click();
  const settings = page.getByRole('dialog', { name: '云服务设置' });
  for (const name of ['OpenAI', 'Google Gemini']) {
    const form = settings.locator('form').filter({ has: page.getByRole('heading', { name, exact: true }) });
    await form.getByLabel('API Key').fill(key);
    await form.getByLabel('Base URL').fill(mockUrl);
    await form.getByRole('button', { name: '保存', exact: true }).click();
    await form.getByText('设置已保存。').waitFor();
    assert.equal(await form.getByLabel('API Key').inputValue(), '');
    await form.getByRole('button', { name: '测试连接' }).click();
    await form.getByText('服务商模型列表验证通过。').waitFor();
  }
  await settings.getByRole('button', { name: '关闭设置' }).click();
  await page.locator('.react-flow__pane').click({ button: 'right', position: { x: 200, y: 100 } });
  await page.getByRole('button', { name: /云端图片生成/ }).click();
  const card = page.locator('.cloud-image-node').first();
  await card.getByLabel('提示词').fill('Synthetic UI generation');
  await card.getByRole('button', { name: '生成云端图片' }).click();
  const projectRoute = `/api/projects/${project.id}`;
  const first = await until(async () => {
    const saved = await api(projectRoute);
    return saved.canvas.nodes.find(node => node.type === 'media' && node.data.cloudReceipt?.provider === 'openai');
  });
  assert.match(first.data.assetPath, /^outputs\/Cloud_Image_[a-f0-9]{32}\.png$/);
  const image = await fetch(base + first.data.url, { headers: { 'X-H3-Token': token } });
  assert.equal(image.headers.get('Content-Type'), 'image/png');
  assert.equal(Buffer.from(await image.arrayBuffer()).subarray(1, 4).toString(), 'PNG');
  const current = await until(async () => {
    try { return await api(`/api/agent/canvas/current?projectId=${project.id}`); }
    catch (error) { if (error.code === 'NO_VISIBLE_CANVAS') return null; throw error; }
  });
  async function command(tool, args) {
    const opId = randomUUID();
    await api('/api/agent/canvas/commands', { ...current, opId, tool, args });
    const { result } = await until(async () => {
      const state = await api(`/api/agent/canvas/commands/${opId}`);
      return state.status === 'done' && state;
    });
    assert.equal(result.ok, true, JSON.stringify(result));
    return result;
  }
  const { node } = await command('canvas_create_node', { preset: 'cloud_image', prompt: 'Synthetic page-bridge editing', x: 420, y: 320 });
  await command('canvas_update_node', { nodeId: node.id, settings: { cloudProvider: 'gemini', cloudModel: 'gemini-3-pro-image', cloudGeminiSize: '2K' } });
  await command('canvas_connect_nodes', { sourceId: first.id, targetId: node.id });
  const job = await command('canvas_generate_node', { nodeId: node.id, wait: false });
  const settled = await command('canvas_wait_for_node', { nodeId: node.id, jobId: job.jobId, timeoutMs: 10000 });
  assert.equal(settled.pending, false);
  assert.equal(settled.resultNode.cloudReceipt.provider, 'gemini');
  assert.match(settled.resultNode.media.assetPath, /^outputs\/Cloud_Image_/);
  const state = await command('canvas_get_state', { nodeId: settled.resultNode.id });
  assert.match(JSON.stringify(state), /Cloud_Image_/);
  const review = await command('canvas_cloud_review_image', { nodeId: settled.resultNode.id, provider: 'gemini', requirements: '检查图像' });
  assert.equal(review.pass, true);
  assert.equal(review.score, 93);
  assert.equal(calls.filter(call => call.url === '/v1/images/generations').length, 1);
  assert.equal(calls.filter(call => call.url === '/v1beta/models/gemini-3-pro-image:generateContent').length, 1);
  assert.match(calls.find(call => call.url.includes('gemini-3-pro-image')).body, /inlineData/);
  assert.equal(context.pages().length, 1);
  assert.deepEqual((await api('/api/queue')).jobs, []);
  assert.deepEqual(pageErrors, []);
  assert.ok(!logs.includes(key), 'Fixture credential leaked to server logs.');
  console.log('CLOUD_IMAGE_UI_OK BYOK save/mask/test, UI generation, page-bridge CRUD/connect/generate/wait/review, PNG and queue independence');
} finally {
  await browser?.close();
  if (base) spawnSync(python, ['stop.py'], { cwd: root, env, timeout: 15000 });
  if (backend.exitCode === null) backend.kill();
  for (let attempt = 0; attempt < 30 && backend.exitCode === null; attempt += 1) await pause(100);
  await new Promise(resolve => mock.close(resolve));
  assert.equal(path.dirname(temporary), tmpdir());
  assert.ok(path.basename(temporary).startsWith('h3-cloud-image-ui-'));
  await rm(temporary, { recursive: true, force: true, maxRetries: 5, retryDelay: 150 });
}
