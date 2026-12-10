import assert from 'node:assert/strict';
import { test } from 'node:test';
import { h3SparseChoices } from './src/comfy-native-workflows.js';
import { validateModelSettings } from './src/canvas-mcp.js';
import { buildWorkflow } from './src/workbench-api.js';
import { customInput, extensionMedia, extensionText } from './src/workflow-extensions.js';
import { planCanvasConnection } from './src/canvas-connections.js';
import { beginComfyObservation, observeComfyFeatures, subscribeComfyCapabilities } from './src/comfy-capabilities.js';

const combo = (...options) => ['COMBO', { options }];
const input = (type, value) => [type, { default: value }];
const sparse = { output: ['MODEL'], input: { required: {
  model: input('MODEL'),
  selection: ['COMFY_DYNAMICCOMBO_V3', { options: [
    { key: 'spark-attn', inputs: { required: { keep_percent: input('FLOAT', 20) } } },
    { key: 'sol-attn', inputs: { required: { tau: input('FLOAT', 1.3) } } },
  ] }],
  sink_conditioning: combo('exact_kv', 'exact_kv_and_rows', 'text_and_audio', 'off'),
  start_percent: input('FLOAT', 0), end_percent: input('FLOAT', 1),
  dense_blocks: input('STRING', ''), min_tokens: input('INT', 12288),
  extra_tokens: input('INT', 256), verbose: input('BOOLEAN', false),
} } };
const options = { prompt: 'synthetic fixture', ratio: '16:9', resolution: '480P', duration: 7, seed: 42, references: [] };

test('H3 Spark-Attn preserves the model connection and sends the V3 branch fields', () => {
  const original = buildWorkflow(options);
  const graph = buildWorkflow({ ...options, h3SparseAttention: 'text_and_audio', comfyDefinitions: { BlockSparseAttention: sparse } });
  assert.deepEqual(h3SparseChoices(sparse), ['exact_kv_and_rows', 'text_and_audio']);
  assert.deepEqual(graph.sparse_attention, { class_type: 'BlockSparseAttention', inputs: {
    model: original['8'].inputs.model, selection: 'spark-attn', 'selection.keep_percent': 20,
    sink_conditioning: 'text_and_audio', start_percent: 0, end_percent: 1,
    dense_blocks: '', min_tokens: 12288, extra_tokens: 256, verbose: false,
  } });
  assert.deepEqual(graph['8'].inputs.model, ['sparse_attention', 0]);
  assert.deepEqual(graph['11'].inputs.model, ['sparse_attention', 0]);
});

test('H3 recognizes older schemas and preserves the previous graph when sparse attention is off', () => {
  const old = structuredClone(sparse);
  old.input.required.selection[1].options.shift();
  assert.deepEqual(h3SparseChoices(old), []);
  assert.deepEqual(buildWorkflow(options), buildWorkflow({ ...options, h3SparseAttention: 'off',
    comfyDefinitions: { BlockSparseAttention: old } }));
  assert.throws(() => buildWorkflow({ ...options, h3SparseAttention: 'text_and_audio',
    comfyDefinitions: { BlockSparseAttention: old } }), /当前 ComfyUI/);
  assert.doesNotThrow(() => validateModelSettings({ h3SparseAttention: 'text_and_audio' }, 'reference'));
  assert.throws(() => validateModelSettings({ h3SparseAttention: 'text_and_audio' }, 'image'), /稀疏注意力/);
});

test('connected capabilities refresh once per observed boot change', () => {
  let updates = 0;
  const unsubscribe = subscribeComfyCapabilities(() => updates++);
  observeComfyFeatures({ server_boot_id: 'first-fixture' });
  observeComfyFeatures({ server_boot_id: 'first-fixture' });
  assert.equal(updates, 1);
  const stale = beginComfyObservation();
  const replacement = beginComfyObservation();
  observeComfyFeatures({ server_boot_id: 'replaced-fixture' }, replacement);
  observeComfyFeatures({ server_boot_id: 'first-fixture' }, stale);
  assert.equal(updates, 2);
  unsubscribe();
  observeComfyFeatures({ server_boot_id: 'last-fixture' });
  assert.equal(updates, 2);
});

test('a Direct3D input accepts GLB media through its model handle', () => {
  const source = { id: 'model-node', type: 'media', data: { kind: 'model', url: '/fixture.glb' } };
  const target = { id: 'cascade', type: 'generator', data: { mode: 'customWorkflow',
    workflowDefinition: { inputs: [{ id: 'coarse', type: 'model' }] } } };
  assert.equal(customInput(target.data, 'coarse').type, 'model');
  const plan = planCanvasConnection({ source: source.id, sourceHandle: 'model', target: target.id, targetHandle: 'coarse' }, [source, target], []);
  assert.equal(plan.connection.sourceHandle, 'model');
});

test('Seed TTS shows declared audio and optional blank SRT from its separate output', () => {
  const outputs = [{ id: 'listen', type: 'audio', nodeId: 'audio' }, { id: 'captions', type: 'text', nodeId: 'subtitles' }];
  const audio = { filename: 'sample.flac', subfolder: 'audio', type: 'output' };
  const result = { outputs: { audio: { audio: [audio], images: [{ ...audio, filename: 'unrelated.wav' }] },
    subtitles: { text: [''] } } };
  assert.deepEqual(extensionMedia(result, outputs), [{ ...audio, url: '/api/comfy/view?filename=sample.flac&subfolder=audio&type=output',
    kind: 'audio', extensionOutputId: 'listen' }]);
  assert.equal(extensionText(result, outputs), '');
});
