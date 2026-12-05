import assert from 'node:assert/strict';
import { persistentCanvas } from './src/auto-save.js';
import { hydrateProjectMedia, thumbnailUrl } from './src/canvas-thumbnails.js';
import { planCanvasConnection } from './src/canvas-connections.js';
import { registerCanvasMcp } from './src/canvas-mcp.js';
import { createPaintData, paintFlatAssetUrl, paintReferenceData } from './src/paint-document.js';

const projectId = 'prj_canvas';
const assetPath = 'assets/图 1.png';
const flatUrl = `/api/projects/${projectId}/assets/${encodeURIComponent('图 1.png')}`;

assert.equal(paintFlatAssetUrl(projectId, assetPath), flatUrl);
assert.equal(paintFlatAssetUrl(projectId, assetPath), paintReferenceData({
  type: 'paint',
  data: { title: '稿', assetPath, url: 'blob:stale', outputMode: 'transparent' },
}, 'guide', projectId).url);
assert.equal(paintFlatAssetUrl('prj_other', assetPath).startsWith('/api/projects/prj_other/'), true);

const saved = persistentCanvas({
  nodes: [{ id: 'paint', type: 'paint', data: { assetPath, url: '/api/projects/prj_old/assets/stale.png', output: false } }],
}).nodes[0];
assert.equal(saved.data.url, undefined, 'saved flat PNG does not keep a stale url');
assert.equal(hydrateProjectMedia([saved], projectId)[0].data.url, flatUrl);
assert.equal(paintReferenceData({ type: 'paint', data: { ...saved.data, url: '' } }, 'references', projectId).url, flatUrl);
assert.equal(new URL(thumbnailUrl(flatUrl), 'http://fixture').searchParams.get('asset'), assetPath);

for (const [id, path] of [['bad-project', assetPath], [projectId, 'assets/../secret.png'], [projectId, 'assets/nested/flat.png'], [projectId, ''], [projectId, null]]) {
  assert.equal(paintFlatAssetUrl(id, path), null, `${id} ${path}`);
}
assert.equal(paintReferenceData({ type: 'media', data: { assetPath } }, 'guide', projectId), null);

const paint = (id, extra = {}) => ({ id, type: 'paint', data: createPaintData({ title: id, assetPath: `assets/${id}.png`, url: 'blob:stale', ...extra }) });
const image = (id) => ({ id, type: 'media', data: { kind: 'image', assetPath: `assets/${id}.png`, url: `/${id}.png` } });
const generator = (id, mode, extra = {}) => ({ id, type: 'generator', data: { mode, status: 'idle', ...extra } });

const nodes = [
  paint('sketch'),
  paint('mask', { outputMode: 'mask' }),
  image('photo'),
  generator('image', 'image'),
  generator('reference', 'reference'),
  generator('qwen', 'qwenEdit'),
  generator('h3', 'qwenEdit', { qwenModel: 'h3_image' }),
  generator('frames', 'frames'),
  generator('swap', 'swap'),
  generator('custom', 'customWorkflow', { workflowDefinition: { inputs: [{ id: 'hero', type: 'image' }] } }),
  generator('busy', 'image', { status: 'running' }),
  ...Array.from({ length: 9 }, (_, index) => image(`ref-${index}`)),
];
const edges = [];
const requests = [];
let saves = 0;
const latest = { current: {
  projectId, nodesRef: { current: nodes }, edgesRef: { current: edges }, readOnly: false,
  actions: {
    onConnect: (connection) => {
      requests.push(connection);
      const plan = planCanvasConnection(connection, nodes, edges);
      if (plan.error) return plan;
      const edge = { ...plan.connection, id: `edge-${edges.length}` };
      edges.push(edge);
      return { edgeId: edge.id, ...plan.connection };
    },
    persistProject: async () => { saves += 1; },
  },
}};
const tools = new Map();
const dispose = registerCanvasMcp(latest, { context: { registerTool: (tool) => tools.set(tool.name, tool) }, startPage: () => () => {} });
const execute = async (args) => JSON.parse(await tools.get('canvas_connect_nodes').execute(args));

try {
  const imageLink = await execute({ sourceId: 'sketch', targetId: 'image' });
  assert.equal(imageLink.ok, true);
  assert.equal(imageLink.edge.sourceHandle, 'ref');
  assert.equal(imageLink.edge.targetHandle, 'guide');
  assert.equal(requests.at(-1).sourceHandle, 'ref');
  assert.equal(requests.at(-1).targetHandle, 'guide');

  const explicit = await execute({ sourceId: 'sketch', targetId: 'frames', sourceHandle: 'ref', targetHandle: 'last' });
  assert.equal(explicit.ok, true);
  assert.equal(explicit.edge.sourceHandle, 'ref');
  assert.equal(explicit.edge.targetHandle, 'last');

  const inferredFrames = await execute({ sourceId: 'mask', targetId: 'frames' });
  assert.equal(inferredFrames.edge.targetHandle, 'first');
  assert.equal(inferredFrames.edge.sourceHandle, 'ref');

  const swap = await execute({ sourceId: 'sketch', targetId: 'swap' });
  assert.equal(swap.edge.targetHandle, 'identity');
  assert.equal(swap.edge.sourceHandle, 'ref');

  const custom = await execute({ sourceId: 'sketch', targetId: 'custom', targetHandle: 'hero' });
  assert.equal(custom.ok, true);
  assert.equal(custom.edge.targetHandle, 'hero');
  const missingCustom = await execute({ sourceId: 'mask', targetId: 'custom' });
  assert.equal(missingCustom.ok, false);
  assert.match(missingCustom.error, /不匹配/);

  const reference = await execute({ sourceId: 'sketch', targetId: 'reference' });
  assert.equal(reference.ok, true);
  assert.equal(reference.edge.targetHandle, 'references');
  const duplicate = await execute({ sourceId: 'sketch', targetId: 'reference' });
  assert.equal(duplicate.ok, false);
  assert.match(duplicate.error, /已连接/);

  for (let index = 0; index < 8; index += 1) {
    const added = await execute({ sourceId: `ref-${index}`, targetId: 'reference' });
    assert.equal(added.ok, true, added.error);
  }
  const limited = await execute({ sourceId: 'mask', targetId: 'reference' });
  assert.equal(limited.ok, false);
  assert.match(limited.error, /9/);

  const qwen = await execute({ sourceId: 'sketch', targetId: 'qwen', targetHandle: 'guide' });
  assert.equal(qwen.ok, true);
  assert.equal(qwen.edge.targetHandle, 'references');
  assert.equal(qwen.edge.sourceHandle, 'ref');
  const maskPort = await execute({ sourceId: 'sketch', targetId: 'qwen', targetHandle: 'mask' });
  assert.equal(maskPort.ok, false);
  assert.match(maskPort.error, /黑白遮罩/);
  const mask = await execute({ sourceId: 'mask', targetId: 'qwen', targetHandle: 'mask' });
  assert.equal(mask.ok, true);
  assert.equal(mask.edge.targetHandle, 'mask');
  assert.equal(mask.edge.sourceHandle, 'ref');
  const h3Mask = await execute({ sourceId: 'mask', targetId: 'h3', targetHandle: 'mask' });
  assert.equal(h3Mask.ok, false);
  assert.match(h3Mask.error, /H3-Image/);

  for (let index = 0; index < 9; index += 1) {
    const added = await execute({ sourceId: `ref-${index}`, targetId: 'qwen' });
    assert.equal(added.ok, true, added.error);
  }
  const qwenLimit = await execute({ sourceId: 'mask', targetId: 'qwen' });
  assert.equal(qwenLimit.ok, false);
  assert.match(qwenLimit.error, /10/);

  const busy = await execute({ sourceId: 'sketch', targetId: 'busy' });
  assert.equal(busy.ok, false);
  assert.match(busy.error, /正在生成/);

  latest.current.readOnly = true;
  const readOnly = await execute({ sourceId: 'sketch', targetId: 'image' });
  assert.equal(readOnly.ok, false);
  assert.match(readOnly.error, /只读/);
  assert.equal(edges.some((edge) => edge.target === 'busy'), false);
} finally { dispose(); }

assert.ok(saves > 0);
console.log('PAINT_OUTPUT_ROUTE_OK flatPreviewScoped=true generatorReference=true mcpPaintLimits=true');

const seed = generator('seed', 'imageUpscale', { upscaleModel: 'seedvr2_3b' });
const krea = generator('krea', 'image', { imageModel: 'krea2OfficialTurbo', resultUrl: flatUrl });
const kreaResult = { ...image('krea-result'), data: {
  ...image('krea-result').data, output: true, sourceGeneratorId: krea.id, url: flatUrl,
} };
const art = paint('art');
const nativeNodes = [seed, krea, kreaResult, art];
assert.equal(planCanvasConnection({ source: art.id, sourceHandle: 'ref', target: seed.id, targetHandle: 'guide' }, nativeNodes, []).source.data.assetPath, art.data.assetPath);
assert.match(planCanvasConnection({ source: art.id, sourceHandle: 'ref', target: krea.id, targetHandle: 'guide' }, nativeNodes, []).error, /只接收文字/);
assert.equal(planCanvasConnection({ source: krea.id, sourceHandle: 'image', target: art.id, targetHandle: 'base' }, nativeNodes, []).connection.source, kreaResult.id);
