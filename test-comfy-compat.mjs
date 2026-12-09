import assert from 'node:assert/strict';
import { test } from 'node:test';
import { comfyCapabilityGeneration, observeComfyFeatures, refreshComfyInstance } from './src/comfy-capabilities.js';
import { clearImageModelInstallCache, readImageModelInstall } from './src/image-model-install.js';
import { buildBackgroundRemovalWorkflow, acceptsNativeMask } from './src/comfy-native-workflows.js';
import { comfyErrorPresentation, comfyHistoryInterrupted, createComfyProgress, decodeComfyText } from './src/comfy-progress.js';
import { buildHappyWanWorkflow, happyWanAvailable, happyWanModes } from './src/happywan.js';
import { buildHdRefineWorkflow, buildReferenceWorkflow, buildWorkflow } from './src/workbench-api.js';
import { extensionText } from './src/workflow-extensions.js';
import { BIREfNET, comfyMockDefinitions, comfyTextFrame } from './test-fixtures/comfy-compat-mock.mjs';

const buffer = (value) => value.buffer.slice(value.byteOffset, value.byteOffset + value.byteLength);

test('Comfy error history identifies interrupted prompts separately from execution errors', () => {
  const interrupted = ['execution_interrupted', { prompt_id: 'prompt', workflow_id: 'workflow' }];
  const failed = ['execution_error', { prompt_id: 'prompt', exception_message: 'fixture failure' }];
  assert.equal(comfyHistoryInterrupted({ status_str: 'error', completed: false, messages: [interrupted] }), true);
  assert.equal(comfyHistoryInterrupted({ status_str: 'error', completed: false, messages: [interrupted, failed] }), false);
  assert.equal(comfyHistoryInterrupted({ status_str: 'error' }), false);
});

test('HappyWan uses the real per-mode V3 socket names, enum values and two outputs', () => {
  const info = comfyMockDefinitions('tag');
  const image = { kind: 'image', name: 'subject.png' };
  const video = { kind: 'video', name: 'reference.mp4' };
  const audio = { kind: 'audio', name: 'reference.wav' };
  const run = (mode, references, extra = {}) => buildHappyWanWorkflow({ mode, references, prompt: '@Image1 @Video1 @Audio1', ...extra }, info);
  const text = run('happyWanReference', []);
  assert.deepEqual(text.happywan.inputs, { model: 'happywan', 'model.prompt': '@Image1 @Video1 @Audio1', 'model.resolution': '720P', 'model.ratio': 'adaptive', 'model.duration': '5', 'model.audio': true, 'model.seed': 42, 'model.watermark': false });
  assert.deepEqual(text.save_video.inputs.video, ['happywan', 0]);
  assert.equal(text.save_video.inputs['format.codec'], 'auto');
  assert.deepEqual(text.save_last_frame.inputs.images, ['happywan', 1]);
  const refs = run('happyWanReference', [image, video, audio].map(item => ({ ...item, slot: 'references' })), { happyWanModel: 'happywan-prime', happyWanDuration: -1, happyWanRatio: '21:9', happyWanResolution: '1080P' });
  assert.equal(refs.happywan.inputs.model, 'happywan-prime');
  assert.equal(refs.happywan.inputs['model.duration'], 'auto');
  assert.deepEqual(refs.happywan.inputs['model.reference_images.image1'], ['source_0', 0]);
  assert.deepEqual(refs.happywan.inputs['model.reference_videos.video1'], ['source_1', 0]);
  assert.deepEqual(refs.happywan.inputs['model.reference_audios.audio1'], ['source_2', 0]);
  assert.deepEqual(refs.source_2, { class_type: 'LoadAudio', inputs: { audio: 'reference.wav' } });
  const frames = run('happyWanFrames', [{ ...image, slot: 'last' }]);
  assert.deepEqual(frames.happywan.inputs['model.last_frame'], ['source_0', 0]);
  assert.equal(frames.happywan.inputs['model.first_frame'], undefined);
  assert.throws(() => run('happyWanFrames', []), /首帧/);
  const edit = run('happyWanEdit', [{ ...video, slot: 'guide' }, { ...video, slot: 'references' }]);
  assert.deepEqual(edit.happywan.inputs['model.video'], ['source_0', 0]);
  assert.deepEqual(edit.happywan.inputs['model.reference_videos.video2'], ['source_1', 0]);
  assert.ok(!('model.ratio' in edit.happywan.inputs) && !('model.duration' in edit.happywan.inputs));
  const extend = run('happyWanExtend', [{ ...video, slot: 'guide' }], { happyWanDuration: 45 });
  assert.equal(extend.happywan.inputs['model.duration'], '45');
  assert.ok(!('model.ratio' in extend.happywan.inputs));
  assert.throws(() => run('happyWanExtend', [{ ...video, slot: 'guide' }], { happyWanDuration: 46 }), /duration/);
  assert.ok(happyWanModes.every(mode => happyWanAvailable(mode, info)));
  assert.ok(happyWanModes.every(mode => !happyWanAvailable(mode, comfyMockDefinitions('legacy'))));
  delete info.HappyWanImageToVideoApi;
  assert.equal(happyWanAvailable('happyWanReference', info), true);
  assert.equal(happyWanAvailable('happyWanFrames', info), false);
});

test('Comfy partner failures preserve exact budget text and distinguish rate limit from an outage', () => {
  const detail = '<strong>Workspace budget reached.</strong>';
  assert.deepEqual(comfyErrorPresentation({ status_code: 402, response: { error_type: 'budget_exceeded', detail, message: 'secondary' } }), { error: detail, stage: '生成失败' });
  assert.match(comfyErrorPresentation({ status: 402, error_type: 'Budget_Exceeded', message: detail }).error, /add credits/);
  assert.equal(comfyErrorPresentation({ exception_type: 'builtins.Exception', exception_message: detail }).error, detail);
  assert.match(comfyErrorPresentation({ status_code: 402, error_type: 'budget_exceeded', detail: {} }).error, /workspace budget/);
  const exception_type = 'comfy_api_nodes.util.exceptions.ApiServerError';
  assert.equal(comfyErrorPresentation({ exception_type, exception_message: 'Rate Limit Exceeded: The server rate-limited this request, then the connection to it failed.\n' }).stage, '请求限流');
  assert.equal(comfyErrorPresentation({ exception_type, exception_message: 'The API server is currently unreachable.' }).stage, '生成失败');
  assert.equal(comfyErrorPresentation({ status: 429 }).stage, '请求限流');
});

test('boot change discards late object_info and old feature responses', async () => {
  clearImageModelInstallCache();
  observeComfyFeatures({ server_boot_id: 'start' });
  const previous = comfyCapabilityGeneration();
  let release;
  const delayed = new Promise(resolve => { release = resolve; });
  let activeVersion = 'start';
  let reads = 0;
  const fetchImpl = async (url) => {
    reads++;
    const version = activeVersion;
    if (version === 'start') await delayed;
    const name = decodeURIComponent(url.split('/').at(-1));
    return { ok: true, json: async () => ({ [name]: { version } }) };
  };
  const pendingInstall = readImageModelInstall({ fetchImpl });
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => {
      await delayed;
      return { ok: true, json: async () => ({ server_boot_id: 'start' }) };
    };
    const oldFeatures = refreshComfyInstance();
    activeVersion = 'replacement';
    observeComfyFeatures({ server_boot_id: activeVersion });
    const current = await readImageModelInstall({ fetchImpl });
    release();
    assert.equal(await pendingInstall, current);
    await oldFeatures;
    assert.equal(comfyCapabilityGeneration(), previous + 1);
    assert.ok(Object.values(current.definitions).every(node => node.version === activeVersion));
    const before = reads;
    assert.equal(await readImageModelInstall({ fetchImpl }), current);
    assert.equal(reads, before);
    globalThis.fetch = async () => ({ ok: false, status: 404 });
    await refreshComfyInstance();
    assert.equal(comfyCapabilityGeneration(), previous + 2, 'replacement by a legacy backend also invalidates');
    await refreshComfyInstance();
    assert.equal(comfyCapabilityGeneration(), previous + 2, 'legacy probes do not invalidate every time');
  } finally { globalThis.fetch = originalFetch; }
});

test('lazy waiting drops the node, and final text comes from PreviewAny history', () => {
  const events = [];
  const preview = [];
  const receive = createComfyProgress({ onTextPreview: value => preview.push(value), onInputWait: value => events.push(value) });
  const send = (type, data) => receive(JSON.stringify({ type, data }));
  send('execution_start', { prompt_id: 'p' });
  send('executing', { prompt_id: 'p', node: '文本' });
  send('progress_state', { prompt_id: 'p', nodes: { 文本: { state: 'running', node_id: '文本' } } });
  send('progress_state', { prompt_id: 'other', nodes: {} });
  assert.deepEqual(events, []);
  send('progress_state', { prompt_id: 'p', nodes: {} });
  receive(buffer(comfyTextFrame('文本', 'stale')));
  assert.deepEqual(preview, []);
  assert.deepEqual(events, [{ prompt_id: 'p' }]);
  send('executing', { prompt_id: 'p', node: 'clip' });
  receive(buffer(comfyTextFrame('文本', 'wrong node')));
  send('executing', { prompt_id: 'p', node: '文本' });
  receive(buffer(comfyTextFrame('文本', '预')));
  receive(buffer(comfyTextFrame('文本', '预览 🚀')));
  send('execution_success', { prompt_id: 'p' });
  receive(buffer(comfyTextFrame('文本', 'late')));
  assert.deepEqual(preview.map(value => value.text), ['预', '预览 🚀']);
  assert.equal(decodeComfyText(new ArrayBuffer(9)), null);
  const bad = comfyTextFrame('n', 'x');
  bad.writeUInt32BE(9999, 4);
  assert.equal(decodeComfyText(buffer(bad)), null);
  const outputs = [{ id: 'answer', type: 'text', nodeId: 'out' }];
  assert.equal(extensionText({ outputs: { out: { text: ['最终正文'] } } }, outputs), '最终正文');
  assert.throws(() => extensionText({ outputs: { unrelated: { text: ['partial'] } } }, outputs), /answer/);
});

test('H3 main, v0.47.0 and legacy graph input contracts', () => {
  const base = { h3ContextWindows: true, h3SequentialSteps: 19, prompt: 'A test', duration: 10, seed: 42,
    references: [{ name: 'input.mp4', kind: 'video', slot: 'guide' }] };
  const newOptions = { ...base, comfyDefinitions: comfyMockDefinitions('main') };
  const graph = buildReferenceWorkflow(newOptions);
  assert.equal(graph.context_windows.class_type, 'MiniMaxH3ContextWindows');
  assert.equal(graph.context_windows.inputs.sequential_steps, 3);
  assert.equal(graph.context_windows.inputs.carry_frames, 5);
  assert.equal(graph.context_windows.inputs.freenoise, false);
  assert.deepEqual(graph['8'].inputs.model, ['context_windows', 0]);
  assert.deepEqual(graph['11'].inputs.model, ['context_windows', 0]);
  assert.deepEqual(graph['7'].inputs['ref_videos.ref_video_0'], ['200', 0]);
  assert.deepEqual(graph['7'].inputs['ref_video_audios.ref_video_audio_0'], ['200', 1]);
  assert.equal(Object.keys(graph['7'].inputs).some(key => key.includes('slice')), false);
  assert.equal(graph['16'].inputs['format.codec'], 'auto');
  assert.equal('codec' in graph['15'].inputs, false);
  const tag = buildReferenceWorkflow({ ...base, comfyDefinitions: comfyMockDefinitions('tag') });
  assert.equal('sequential_steps' in tag.context_windows.inputs, false);
  assert.equal('carry_frames' in tag.context_windows.inputs, false);
  assert.equal(tag.context_windows.inputs.freenoise, true);
  const old = buildReferenceWorkflow({ ...base, comfyDefinitions: comfyMockDefinitions('legacy') });
  assert.equal(old.context_windows, undefined);
  assert.equal(old['16'].inputs.codec, 'auto');
  assert.equal(buildWorkflow({ ...newOptions, duration: 3 }).context_windows, undefined);
  assert.deepEqual(buildHdRefineWorkflow(newOptions).sampling_memory.inputs.model, ['context_windows', 0]);
  assert.equal(buildHdRefineWorkflow({ ...base, comfyDefinitions: comfyMockDefinitions('legacy') }).save.inputs.codec, 'h264');
});

test('BiRefNet-v2 foreground and mask graph preserves polarity and degrades mask filters', () => {
  const options = { references: [{ name: 'subject.png', slot: 'guide', kind: 'image' }], maskBlurRadius: 2, maskSharpenRadius: 3 };
  const main = comfyMockDefinitions('main');
  const graph = buildBackgroundRemovalWorkflow(options, main);
  assert.equal(graph.model.inputs.bg_removal_name, BIREfNET);
  assert.equal(graph.matte.inputs.resolution, 1024);
  assert.ok(acceptsNativeMask(main.ImageBlur));
  assert.deepEqual(graph.blur.inputs.image, ['matte', 0]);
  assert.deepEqual(graph.sharpen.inputs.image, ['blur', 0]);
  assert.deepEqual(graph.alpha.inputs.mask, ['sharpen', 0]);
  assert.deepEqual(graph.foreground.inputs.alpha, ['alpha', 0]);
  assert.deepEqual(graph.mask_image.inputs.mask, ['sharpen', 0]);
  const mixed = buildBackgroundRemovalWorkflow(options, comfyMockDefinitions('main', { maskMatch: false }));
  assert.deepEqual(mixed.blur.inputs.image, ['blur_image', 0]);
  assert.deepEqual(mixed.sharpen_image.inputs.mask, ['blur_mask', 0]);
  assert.deepEqual(mixed.mask_image.inputs.mask, ['sharpen_mask', 0]);
  assert.throws(() => buildBackgroundRemovalWorkflow(options, comfyMockDefinitions('tag')), /升级/);
  main.LoadBackgroundRemovalModel.input.required.bg_removal_name = [['BiRefNet.safetensors']];
  assert.throws(() => buildBackgroundRemovalWorkflow(options, main), /安装官方 BiRefNet-v2/);
});
