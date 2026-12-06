import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { chromium } from '../test-browser.mjs';
import { PROJECT_SESSION_KEY } from '../src/project-session.js';

const input = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const read = async () => JSON.parse((await input.next()).value);
const { project, health, dist, evidence } = await read();
const origin = 'https://seedvr2-comparison-fixture.invalid';
const projectPath = '/api/projects/' + project.id;
let next = Promise.resolve();
const call = (name, ...args) => {
  const work = next.then(async () => {
    process.stdout.write(JSON.stringify({ name, args }) + '\n');
    return read();
  });
  next = work.catch(() => {});
  return work;
};
const imageRoute = (body) => ({ body: Buffer.from(body, 'base64'), contentType: 'image/png' });
const browser = await chromium.launch({ headless: true, args: ['--disable-gpu', '--disable-background-networking'] });
const forbidden = [], pageErrors = [];
let submitted = 0;
try {
  const context = await browser.newContext({ viewport: { width: 1710, height: 1010 }, serviceWorkers: 'block' });
  await context.addInitScript(({ key, id }) => {
    sessionStorage.setItem(key, JSON.stringify({ version: 1, id, readOnly: false }));
    window.tools = new Map();
    Object.defineProperty(document, 'modelContext', { value: { registerTool(t) { window.tools.set(t.name, t); } } });
    window.EventSource = class extends EventTarget {
      constructor(url) { super(); if (url === '/api/queue/events') window.seedvr2Stream = this; }
      close() {}
    };
    window.WebSocket = class { constructor() { throw Error('unexpected socket'); } };
  }, { key: PROJECT_SESSION_KEY, id: project.id });
  await context.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname, method = request.method();
    const json = (data, status = 200) => route.fulfill({ status, json: data });
    if (url.origin !== origin || /^\/api\/(comfy(?:\/|$)|local-comfy\/start)/.test(p)) {
      forbidden.push([method, p]); return route.abort();
    }
    if (p === '/api/settings') return json({ updates: { autoCheck: false }, notifications: false });
    if (p === '/api/health') return json(health);
    if (p === '/api/projects') return json({ projects: [await call('read')] });
    if (p === '/api/projects/open' || (p === projectPath && method === 'GET')) return json(await call('read'));
    if (p === projectPath && method === 'PUT') return json(await call('save', request.postDataJSON(), Number(request.headers()['if-match'])));
    if (p === '/api/queue' && method === 'POST') {
      const body = request.postDataJSON();
      if (!body.action) submitted++;
      const { status, data } = await call('post', body);
      return json(data, status);
    }
    if (p === '/api/queue') return json(await call('snapshot'));
    if (p === '/api/thumbnails') {
      const source = url.searchParams.get('asset');
      if (source) return route.fulfill({ body: Buffer.from(await call('thumbnail', source), 'base64'), contentType: 'image/webp' });
    }
    if (p.startsWith(projectPath + '/assets/') || p.startsWith(projectPath + '/outputs/')) {
      if (method !== 'GET') { forbidden.push([method, p]); return route.abort(); }
      return route.fulfill(imageRoute(await call('asset', p.slice(projectPath.length + 1))));
    }
    if (p.startsWith('/api/')) return json({});
    const file = path.resolve(dist, '.' + (p === '/' ? '/index.html' : p));
    assert.ok(file.startsWith(path.resolve(dist) + path.sep));
    return route.fulfill({ body: await readFile(file), contentType: file.endsWith('.js') ? 'text/javascript' :
      file.endsWith('.css') ? 'text/css' : 'text/html' });
  });

  const page = await context.newPage();
  page.on('pageerror', error => pageErrors.push(error.message));
  const gen = page.getByTestId('rf__node-hd');
  const toolbar = page.locator('.creator-toolbar:visible');
  page.setDefaultTimeout(12500);
  const tool = (name, args) => page.evaluate(async ([name, args]) => JSON.parse(await window.tools.get(name).execute(args)), [name, args]);
  const mounted = async () => {
    await gen.waitFor();
    await page.waitForFunction(() => window.tools?.has('canvas_get_state') && window.seedvr2Stream);
  };
  const generate = async () => {
    if (!(await toolbar.count())) await gen.locator('.generator-preview').click();
    await toolbar.locator('button.node-generate').click();
  };
  const syncUntil = async (status) => {
    const deadline = Date.now() + 13000;
    while (Date.now() < deadline) {
      const snapshot = await call('snapshot');
      await page.evaluate(s => window.seedvr2Stream?.dispatchEvent(new MessageEvent('queue.snapshot', { data: JSON.stringify(s) })), snapshot);
      const state = await tool('canvas_get_state', { nodeId: 'hd' });
      const job = snapshot.jobs.find(j => j.id === state.nodes?.[0]?.queueJobId);
      if (state.nodes?.[0]?.status === status && job?.status === status) return job;
      await new Promise(resolve => setTimeout(resolve, 90));
    }
    throw Error('missing terminal or running state ' + status + ': ' + JSON.stringify(await call('snapshot')));
  };
  const pixels = (image) => image.evaluate(async img => {
    await img.decode();
    const canvas = document.createElement('canvas');
    canvas.width = img.naturalWidth;
    canvas.height = img.naturalHeight;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(img, 0, 0);
    const pixel = (x, y) => [...ctx.getImageData(Math.floor(canvas.width * x), Math.floor(canvas.height * y), 1, 1).data];
    const box = img.getBoundingClientRect();
    return { size: [canvas.width, canvas.height], corner: pixel(.02, .02), detail: pixel(.5, .35),
      box: [box.x, box.y, box.width, box.height] };
  });

  await page.goto(origin);
  await mounted();
  await generate();
  const job = await syncUntil('done');
  const resultId = 'image-seedvr2-' + job.executionId;
  const card = page.getByTestId('rf__node-' + resultId);
  const controls = card.getByRole('group', { name: '二采原图与结果对照' });
  await controls.getByRole('button', { name: '二采结果', exact: true }).waitFor();
  assert.match(await controls.innerText(), /1\.5×/);
  const waitPixels = async (image, size) => {
    await image.evaluate((img, [width, height]) => new Promise((resolve, reject) => {
      const deadline = performance.now() + 7500;
      const frame = () => {
        if (img.naturalWidth === width && img.naturalHeight === height) resolve();
        else if (performance.now() > deadline) reject(Error('preview pixels did not load: ' + img.getAttribute('src')));
        else requestAnimationFrame(frame);
      };
      frame();
    }), size);
    return pixels(image);
  };
  const receipt = job.history.outputs.seedvr2.images[0].seedvr2Receipt;
  const result = await waitPixels(card.getByAltText('二采结果', { exact: true }), receipt.outputSize);
  await card.screenshot({ path: path.join(evidence, 'card-result.png') });
  await controls.getByRole('button', { name: '原图', exact: true }).click();
  const source = await waitPixels(card.getByAltText('原图', { exact: true }), receipt.sourceSize);
  await card.screenshot({ path: path.join(evidence, 'card-original.png') });
  assert.deepEqual(source.box, result.box);
  assert.deepEqual(source.corner, [0, 0, 0, 0]);
  assert.deepEqual(result.corner, source.corner);
  assert.notDeepEqual(source.detail, result.detail);
  await card.locator('.media-preview').dblclick({ position: { x: 120, y: 180 } });
  const lightbox = page.getByRole('dialog');
  const full = lightbox.locator('.image-lightbox-content img');
  await full.waitFor();
  await full.hover();
  await page.mouse.wheel(0, -330);
  await page.waitForFunction(() => document.querySelector('[data-testid="image-preview-zoom"]')?.textContent !== '100%');
  const fullSource = await waitPixels(full, receipt.sourceSize);
  await lightbox.getByRole('button', { name: '二采结果', exact: true }).click();
  await page.waitForFunction((width) => document.querySelector('.image-lightbox-content img')?.naturalWidth === width, receipt.outputSize[0]);
  const fullResult = await pixels(full);
  assert.deepEqual(fullSource.box, fullResult.box);
  await page.screenshot({ path: path.join(evidence, 'zoomed-comparison.png') });
  await page.keyboard.press('Escape');

  const setSeed = async (seed) => assert.equal((await tool('canvas_update_node', { nodeId: 'hd', settings: { seed, imageScale: 2 } })).ok, true);
  await setSeed(2);
  await generate();
  const failed = await syncUntil('error');
  assert.match(failed.error.message, /CPU 夹具/);
  await gen.getByText('正在显示上一次输出').waitFor();
  assert.match(await controls.innerText(), /1\.5×/);
  await controls.getByRole('button', { name: '二采结果', exact: true }).click();
  await waitPixels(card.getByAltText('二采结果', { exact: true }), receipt.outputSize);

  await setSeed(3);
  await generate();
  const running = await syncUntil('running');
  if (!(await toolbar.count())) await gen.locator('.generator-preview').click();
  await toolbar.locator('button[title="取消生成"]').click();
  const cancelled = await syncUntil('cancelled');
  assert.equal(cancelled.id, running.id);
  await gen.getByText('正在显示上一次输出').waitFor();
  assert.match(await controls.innerText(), /1\.5×/);
  await controls.getByRole('button', { name: '二采结果', exact: true }).click();
  assert.deepEqual((await waitPixels(card.getByAltText('二采结果', { exact: true }), receipt.outputSize)).detail, result.detail);
  await page.screenshot({ path: path.join(evidence, 'previous-after-cancel.png') });
  await controls.getByRole('button', { name: '原图', exact: true }).click();
  await waitPixels(card.getByAltText('原图', { exact: true }), receipt.sourceSize);

  const generator = project => project.canvas.nodes.find(node => node.id === 'hd').data;
  const comparisonCards = project => project.canvas.nodes.filter(node => node.data.seedvr2Receipt);
  const persisted = async predicate => {
    for (let attempt = 0; attempt < 60; attempt++) {
      const current = await call('read');
      if (predicate(current)) return current;
      await new Promise(resolve => setTimeout(resolve, 80));
    }
    throw Error('canvas did not persist the expected outcome');
  };
  const deliver = jobs => page.evaluate(items => {
    window.seedvr2Stream.dispatchEvent(new MessageEvent('queue.snapshot', { data: JSON.stringify({ jobs: items }) }));
  }, jobs);
  const checkOwnership = (project, expected) => {
    assert.equal(comparisonCards(project).length, expected.length);
    for (const completed of expected) {
      const original = completed.history.outputs.seedvr2.images[0];
      const saved = comparisonCards(project).find(node => node.id === 'image-seedvr2-' + completed.executionId);
      assert.equal(saved.data.sourceGeneratorId, 'hd');
      assert.equal(saved.data.sourceQueueJobId, completed.id);
      assert.equal(saved.data.sourcePromptId, completed.executionId);
      assert.equal(saved.data.assetPath, original.assetPath);
      assert.deepEqual(saved.data.seedvr2Receipt, original.seedvr2Receipt);
    }
  };
  const checkLatest = async (latest, status, expectedUrl) => {
    const state = await tool('canvas_get_state', { nodeId: 'hd' });
    assert.equal(state.nodes[0].queueJobId, latest.id);
    assert.equal(state.nodes[0].status, status);
    assert.ok((await call('read')).canvas.nodes.find(node => node.id === 'hd').data.resultUrl.endsWith(expectedUrl));
  };

  const cancelledProject = await persisted(p => generator(p).status === 'cancelled');
  checkOwnership(cancelledProject, [job]);
  const cancelledMarker = generator(cancelledProject).nativeSeedvr2Run;
  const { id: cancelledRequestId, ...cancelledRecipe } = cancelledMarker;
  const lateCancelled = { ...cancelled, status: 'done', deliveryCancelled: false, history: structuredClone(job.history) };
  const fakeFile = lateCancelled.history.outputs.seedvr2.images[0];
  fakeFile.filename = 'seedvr2-' + cancelled.executionId + '.png';
  fakeFile.assetPath = 'outputs/' + fakeFile.filename;
  Object.assign(fakeFile.seedvr2Receipt, cancelledRecipe, {
    jobId: cancelled.id, requestId: cancelledRequestId, executionId: cancelled.executionId, outputSize: [160,224],
  });
  await deliver([lateCancelled]);
  await checkLatest(cancelled, 'cancelled', receipt.executionId + '.png');
  assert.equal(await page.getByTestId('rf__node-image-seedvr2-' + cancelled.executionId).count(), 0);

  await setSeed(1);
  await generate();
  const repeated = await syncUntil('done');
  const repeatedReceipt = repeated.history.outputs.seedvr2.images[0].seedvr2Receipt;
  assert.notEqual(repeated.id, job.id);
  assert.equal(repeatedReceipt.scale, 2);
  assert.equal(repeatedReceipt.sourceAsset, receipt.sourceAsset);
  const repeatedId = 'image-seedvr2-' + repeated.executionId;
  const repeatedCard = page.getByTestId('rf__node-' + repeatedId);
  const repeatedControls = repeatedCard.getByRole('group', { name: '二采原图与结果对照' });
  if (!await repeatedControls.count()) await page.getByTitle('适应画布', { exact: true }).click();
  await repeatedControls.waitFor();
  assert.match(await repeatedControls.innerText(), /2×/);
  const repeatedOutput = await waitPixels(repeatedCard.getByAltText('二采结果', { exact: true }), repeatedReceipt.outputSize);
  const saved = await persisted(p => generator(p).status === 'done' &&
    generator(p).queueJobId === repeated.id && comparisonCards(p).length === 2);
  checkOwnership(saved, [job, repeated]);
  // Replaying an older delivery or duplicating the current delivery must never add a card or steal latest position.
  await deliver([job, lateCancelled, repeated, repeated]);
  await checkLatest(repeated, 'done', repeatedReceipt.executionId + '.png');
  checkOwnership(await call('read'), [job, repeated]);

  if (!(await toolbar.count())) await gen.locator('.generator-preview').click();
  await page.getByRole('button', { name: '生成记录', exact: true }).click();
  const history = page.locator('.node-history-pop');
  await history.waitFor();
  const historyRows = await history.locator(':scope > div').allTextContents();
  await page.screenshot({ path: path.join(evidence, 'repeated-history-before-reopen.png') });
  assert.equal(historyRows.length, 2, 'both repeated successes must appear in the generator history: ' + await history.innerText());
  assert.match(historyRows[0], /2×/);
  assert.match(historyRows[1], /1\.5×/);
  const expectedRuns = [[repeated.id, repeated.executionId, repeatedId], [job.id, job.executionId, resultId]];
  const runs = p => generator(p).runs.map(run => [run.jobId, run.promptId, run.resultId]);
  assert.deepEqual(runs(await call('read')), expectedRuns);

  await call('cold');
  await page.reload();
  await mounted();
  const reopened = await waitPixels(card.getByAltText('二采结果', { exact: true }), receipt.outputSize);
  await controls.getByRole('button', { name: '原图', exact: true }).click();
  const reopenedOriginal = await waitPixels(card.getByAltText('原图', { exact: true }), receipt.sourceSize);
  assert.deepEqual(reopened.detail, result.detail);
  assert.deepEqual(reopenedOriginal.detail, source.detail);
  await page.getByTitle('适应画布', { exact: true }).click();
  const reopenedRepeat = await waitPixels(repeatedCard.getByAltText('二采结果', { exact: true }), repeatedReceipt.outputSize);
  await repeatedControls.getByRole('button', { name: '原图', exact: true }).click();
  const reopenedRepeatOriginal = await waitPixels(repeatedCard.getByAltText('原图', { exact: true }), receipt.sourceSize);
  assert.deepEqual(reopenedRepeat.detail, repeatedOutput.detail);
  assert.deepEqual(reopenedRepeatOriginal.detail, source.detail);
  await repeatedControls.getByRole('button', { name: '二采结果', exact: true }).click();
  if (!(await toolbar.count())) await gen.locator('.generator-preview').click();
  await page.getByRole('button', { name: '生成记录', exact: true }).click();
  assert.deepEqual(await history.locator(':scope > div').allTextContents(), historyRows);
  await page.screenshot({ path: path.join(evidence, 'repeated-history-reopened.png') });
  const reopenedProject = await call('read');
  checkOwnership(reopenedProject, [job, repeated]);
  assert.deepEqual(runs(reopenedProject), expectedRuns);
  assert.deepEqual(forbidden, []);
  assert.deepEqual(pageErrors, []);
  assert.equal(submitted, 4);
  process.stdout.write(JSON.stringify({ name: 'result', args: [{ resultId, receipt, source, result, fullSource, fullResult,
    repeatedId, repeatedReceipt, resultRuns: expectedRuns, historyRows, lateCancelledDropped: true, duplicateDeliveryDropped: true,
    failed: failed.id, cancelled: cancelled.id, submitted, forbidden, pageErrors }] }) + '\n');
} finally {
  await browser.close();
}
