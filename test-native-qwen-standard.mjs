import assert from 'node:assert/strict';
import { test } from 'node:test';
import { planNativeQwenModel, prepareNativeQwen } from './src/native-qwen.js';
import { probeLocalConnection } from './src/local-connection.js';
import { readCanvasModelInstall, waitForNodeForMcp } from './src/canvas-mcp.js';
import { queueJobAction } from './src/generation-queue.js';
import { extractImages } from './src/workbench-api.js';
import { hydrateProjectMedia, thumbnailUrl } from './src/canvas-thumbnails.js';

const projectId = 'prj_fixture';
const requestId = '1'.repeat(32);
const refs = ['a', 'b'].map(id => ({ id, data: { kind: 'image', assetPath: 'assets/' + id.repeat(64) + '.png' } }));
const data = {
  mode: 'qwenEdit', qwenModel: 'standard', qwenSteps: 40, qwenReferenceOrder: ['b', 'a'],
  seed: 0, randomSeed: false, prompt: '图2的颜色移到图1',
};

test('the original graph freezes explicit zero and reference/mention order', () => {
  const { marker, workflow } = prepareNativeQwen({ data, refs, projectId, requestId });
  assert.deepEqual(marker.references, [refs[1].data.assetPath, refs[0].data.assetPath]);
  assert.equal(marker.prompt, '<image2>的颜色移到<image1>');
  assert.equal(workflow.source.inputs.image, marker.references[0]);
  assert.deepEqual(workflow.sample.inputs, {
    model: ['model', 0], seed: 0, steps: 40, cfg: 1, sampler_name: 'euler', scheduler: 'simple',
    positive: ['encode', 0], negative: ['encode', 1], latent_image: ['encode', 2], denoise: 1,
  });
});

test('old explicit caching, crop, Turbo and foreign material are rejected without writing state', () => {
  const prepare = (changes, extra = {}) => prepareNativeQwen({ data: { ...data, ...changes }, refs, projectId, requestId, ...extra });
  assert.throws(() => prepare({ imageLora: 'qwen21Realism', loraStrength: 'invalid' }), /强度无效/);
  assert.throws(() => prepare({ qwenCacheDevice: 'cpu' }), /不兼容旧 CPU 参考缓存/);
  assert.throws(() => prepare({ qwenSourceCrop: {x: 0, y: 0, width: 64, height: 64} }), /局部放大裁切/);
  assert.throws(() => prepare({ qwenModel: 'turbo' }), /仅接入独立/);
  assert.throws(() => prepare({ qwenSteps: 24 }), /40 步/);
  assert.throws(() => prepare({}, { refs: [{ ...refs[0], data: { kind: 'image', url: '/api/comfy/view?x=1' } }] }), /保存到当前项目/);
  assert.equal(data.seed, 0);
});

test('no legacy health check in independent mode even with missing weights', async () => {
  for (const ready of [true, false]) {
    const reads = [];
    const fetchImpl = async path => {
      reads.push(path);
      assert.ok(['/api/health', '/api/hardware-metrics'].includes(path));
      return { ok: true, json: async () => ({ ok: true, runtimeMode: 'unified-native', comfy: { enabled: false }, executors: { 'native-h3-image': { registered: ready, recipe: 'qwen21-standard-edit-40-v1' } } }) };
    };
    const entry = await probeLocalConnection({ fetchImpl });
    assert.equal(entry.nativeQwen.ready, ready);
    assert.equal(entry.comfyEnabled, false);
    assert.equal(reads.some(path => path.includes('/api/comfy')), false);
  }
});

test('a cold completion binds only the saved request and resolves the project PNG', () => {
  const filename = 'H3_Image_' + '2'.repeat(32) + '.png';
  const history = { outputs: { save: { images: [{ filename, subfolder: '', type: 'output', nativeProjectId: projectId }] } } };
  const job = { id: 'job_a', backend: 'native-h3-image', requestId, executionId: '2'.repeat(32), status: 'done', history };
  const node = { data: { nativeQwenRun: { id: requestId } } };
  assert.equal(queueJobAction(node, { ...job, requestId: 'other' }), null);
  assert.equal(queueJobAction(node, job).promptId, job.executionId);
  const [output] = extractImages(history);
  assert.equal(output.assetPath, 'outputs/' + filename);
  assert.equal(output.url, '/api/projects/' + projectId + '/' + output.assetPath);
  const [reopened] = hydrateProjectMedia([{ type: 'media', data: { ...output, url: null } }], projectId);
  assert.equal(reopened.data.url, output.url);
  assert.match(thumbnailUrl(output.url), /asset=outputs%2F/);
});

test('an uncertain submission reuses its original request ID and sample seed', () => {
  const first = prepareNativeQwen({ data: { ...data, randomSeed: true }, refs, projectId, requestId, random: () => 0 });
  const pending = { ...data, randomSeed: true, nativeQwenRun: first.marker, nativeQwenUnconfirmed: true };
  const retry = prepareNativeQwen({ data: pending, refs, projectId, requestId: '3'.repeat(32), random: () => 0.5 });
  assert.deepEqual(retry, first);
  assert.throws(() => prepareNativeQwen({ data: { ...pending, prompt: '新提示词' }, refs, projectId, requestId }), /原提交尚待确认/);
});

test('the Agent wait cannot report an old PNG from the same generator', async () => {
  const generator = { id: 'gen', type: 'generator', position: { x: 0, y: 0 }, data: {
    ...data, status: 'done', queueJobId: 'job_new', nativeQwenRun: { id: requestId },
  } };
  const image = (id, jobId) => ({ id, type: 'media', position: { x: 0, y: 0 }, data: {
    kind: 'image', url: '/api/projects/' + projectId + '/outputs/example.png', sourceQueueJobId: jobId,
  } });
  const old = image('old', 'job_old'), fresh = image('fresh', 'job_new');
  const latest = { current: {
    nodesRef: { current: [generator, old, fresh] },
    edgesRef: { current: [old, fresh].map(({ id }) => ({ source: 'gen', target: id, targetHandle: 'preview' })) },
  } };
  const result = await waitForNodeForMcp(latest, { nodeId: 'gen', jobId: 'job_new' }, async fn => fn());
  assert.equal(result.resultNode.id, 'fresh');
  await assert.rejects(() => waitForNodeForMcp(latest, { nodeId: 'gen', jobId: 'job_old' }, async fn => fn()), /已切换作业/);
});

test('visible model selection only uses independent readiness', () => {
  assert.equal(planNativeQwenModel(data, 'standard', { ready: true }).patch.qwenModel, 'standard');
  assert.throws(() => planNativeQwenModel(data, 'turbo', { ready: true }), /仅接入独立/);
  assert.throws(() => planNativeQwenModel(data, 'standard', { ready: false, missing: ['test-weight'] }), /test-weight/);
});

test('a new saved intent matches its queue even when the previous result still owns the card', () => {
  const node = { data: { queueJobId: 'job_old', promptId: 'old-prompt',
    nativeQwenRun: { id: requestId }, nativeQwenUnconfirmed: true } };
  const job = { id: 'job_new', backend: 'native-h3-image', requestId, status: 'queued' };
  assert.equal(queueJobAction(node, { id: 'job_old', status: 'done', comfyPromptId: 'old-prompt' }), null);
  assert.equal(queueJobAction(node, job).patch.queueJobId, 'job_new');
  assert.equal(queueJobAction(node, job).patch.promptId, null);
});

test('unresolved or offline health cannot initiate a legacy model probe', () => {
  const probe = () => { throw new Error('Comfy probe should not run'); };
  for (const health of [undefined, {}, { online: false }, { online: true, comfyEnabled: false }]) {
    assert.throws(() => readCanvasModelInstall(health, probe), /执行器尚未就绪/);
  }
  assert.equal(readCanvasModelInstall({ online: true }, () => 'legacy is ready'), 'legacy is ready');
});

test('native mask input freezes a project PNG without adding a model graph input', () => {
  const maskAsset = 'assets/' + 'c'.repeat(64) + '.png';
  const mask = { data: { assetPath: maskAsset } };
  const first = prepareNativeQwen({ data, refs, mask, projectId, requestId });
  assert.equal(first.marker.maskAsset, maskAsset);
  assert.deepEqual(first.workflow.paintMask, { asset: maskAsset });
  assert.equal(first.workflow.encode.inputs['images.image_3'], undefined);
  const pending = { ...data, nativeQwenUnconfirmed: true, nativeQwenRun: first.marker };
  assert.throws(() => prepareNativeQwen({ data: pending, refs, projectId, requestId }), /原提交尚待确认/);
  assert.throws(() => prepareNativeQwen({ data, refs, mask: { data: { assetPath: 'assets/example.png' } }, projectId, requestId }), /项目 PNG/);
});

test('speed mode defaults to standard without mutating legacy graph and freezes fast FBCache mode cleanly', () => {
  const stdDefault = prepareNativeQwen({ data, refs, projectId, requestId });
  assert.equal(stdDefault.marker.qwenSpeedMode, undefined);
  assert.equal(stdDefault.workflow.speedMode, undefined);

  const stdExplicit = prepareNativeQwen({ data: { ...data, qwenSpeedMode: 'standard' }, refs, projectId, requestId });
  assert.deepEqual(stdExplicit, stdDefault);

  const fast = prepareNativeQwen({ data: { ...data, qwenSpeedMode: 'fast' }, refs, projectId, requestId });
  assert.equal(fast.marker.qwenSpeedMode, 'fast');
  assert.deepEqual(fast.workflow.speedMode, { mode: 'fast' });

  const pendingFast = { ...data, qwenSpeedMode: 'fast', nativeQwenUnconfirmed: true, nativeQwenRun: fast.marker };
  assert.throws(() => prepareNativeQwen({ data: { ...pendingFast, qwenSpeedMode: 'standard' }, refs, projectId, requestId }), /原提交尚待确认/);
  assert.throws(() => prepareNativeQwen({ data: { ...data, qwenSpeedMode: 'turbo_illegal' }, refs, projectId, requestId }), /推理速度档位/);
});
