// Exercise the shipped JSX callbacks without launching a second writable canvas.
// Project writes and queue requests travel over stdio to the real Python route handlers.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
import { parse } from '@babel/parser';
import { submitNativeVideo, supportsNativeVideo } from '../src/native-h3-video.js';
import { isNativeKreaTurbo, nativeKreaIssue, prepareNativeKreaTurbo } from '../src/native-krea-turbo.js';
import { registerCanvasMcp, describeNodeModels } from '../src/canvas-mcp.js';
import { persistentCanvas } from '../src/auto-save.js';
import { hydrateProjectMedia } from '../src/canvas-thumbnails.js';
import { extractVideos, cancelGeneration } from '../src/workbench-api.js';
import { queueJobAction, resolveCanvasCompletion } from '../src/generation-queue.js';
import { selectCompletedVideo } from '../src/canvas-output-selection.js';

const input = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const read = async () => JSON.parse((await input.next()).value);
const message = obj => process.stdout.write(JSON.stringify(obj) + '\n');
const call = async (op, ...args) => { message({ op, args }); return read(); };
const { project, mode, server, job } = await read();
const source = readFileSync(new URL('../src/CanvasWorkbench.jsx', import.meta.url), 'utf8');
const ast = parse(source, { sourceType: 'module', plugins: ['jsx'] });
function find(part, predicate) {
  if (!part || typeof part !== 'object') return null;
  if (predicate(part)) return part;
  for (const child of Object.values(part)) {
    const hit = find(child, predicate);
    if (hit) return hit;
  }
  return null;
}
function bind(part, context) {
  assert.ok(part);
  return Function(...Object.keys(context), 'return (' + source.slice(part.start, part.end) + ');')(...Object.values(context));
}
const nodesRef = { current: hydrateProjectMedia(project.canvas.nodes, project.id) };
const edgesRef = { current: project.canvas.edges };
const node = nodesRef.current.find(n => n.type === 'generator');
const setNodes = fn => { nodesRef.current = fn(nodesRef.current); };
const setEdges = fn => { edgesRef.current = fn(edgesRef.current); };
const updateNode = (id, patch) => setNodes(arr => arr.map(n => n.id === id ? { ...n, data: { ...n.data, ...patch } } : n));
const persistProject = async () => {
  const res = await call('save', persistentCanvas({ ...project.canvas, nodes: nodesRef.current, edges: edgesRef.current }), project.revision);
  assert.equal(res.code, 200, JSON.stringify(res)); project.revision = res.data.revision;
};
globalThis.fetch = async (path, options) => {
  assert.equal(path, mode === 'cancel' ? '/api/queue/' + job.id + '/cancel' : '/api/queue');
  const res = await call('post', path, JSON.parse(options.body));
  return new Response(JSON.stringify(res.data), { status: res.code });
};
const ctx = { describeNodeModels, project, server, nodesRef, edgesRef, setNodes, setEdges, updateNode, persistProject,
  assertCurrent: () => {}, isImageProcess: () => false, switchingRef: { current: false },
  standalonePreview: false, getReferences: () => [], seedvr2Submitting: { current: new Set() },
  seedvr2RequestUnsettled: () => false,
  mediaWritesRef: { current: new Set() }, generationAttemptsRef: { current: {
    begin: () => 1, cancel: () => 2, assert: () => {}, isCurrent: () => true } },
  localImageJobsRef: { current: new Map() }, clientId: 'contract-page',
  flushSync: fn => fn(), submitNativeVideo, cancelGeneration, isNativeKreaTurbo, prepareNativeKreaTurbo,
  completedJobsRef: { current: new Set() }, extractVideos, selectCompletedVideo, isH3Image: () => false,
  findFreePosition: () => ({ x: 540, y: 0 }), uid: () => 'media-' + job?.executionId,
  resolveCanvasCompletion, addEdge: (edge, edges) => edges.concat(edge) };
function callback(name) {
  const decl = find(ast, n => n.type === 'VariableDeclarator' && n.id.name === name);
  return bind(decl.init.arguments[0], ctx);
}
if (mode === 'finish') {
  const act = queueJobAction(node, job);
  assert.equal(act.type, 'complete');
  await callback('completeGeneration')(node.id, act.promptId, act.history, act.attempt);
  assert.equal(nodesRef.current.find(n => n.id === node.id).data.status, 'done', JSON.stringify(nodesRef.current[0].data));
  await persistProject();
} else if (mode === 'cancel') {
  updateNode(node.id, queueJobAction(node, job).patch);
  await callback('cancelNode')(node.id);
} else if (mode === 'cold') {
  const card = nodesRef.current.find(n => n.data.videoReceipt);
  assert.ok(card?.data.url.endsWith(card.data.assetPath));
  message({ op: 'result', value: card.data });
  process.exit(0);
} else {
  const generateNode = callback('generateNode');
  if (mode === 'agent') {
    const tools = new Map();
    const unregister = registerCanvasMcp({ current: { nodesRef, edgesRef, projectId: project.id,
      actions: { generateNode, persistProject }, server } }, { context: { registerTool(t) { tools.set(t.name, t); } },
      startPage: () => () => {} });
    try {
      const res = JSON.parse(await tools.get('canvas_generate_node').execute({ nodeId: node.id, wait: false }));
      assert.ok(res.ok, res.error);
    } finally { unregister(); }
  } else {
    const el = find(ast, n => n.type === 'JSXOpeningElement' && n.attributes.some(
      a => a.name?.name === 'className' && a.value?.value === 'send-button node-generate'));
    const disabled = bind(el.attributes.find(a => a.name?.name === 'disabled').value.expression,
      { serverOnline: false, nativeVideoReady: supportsNativeVideo(server), nativeQwen: null, mode: node.data.mode,
        officialKrea: isNativeKreaTurbo(node.data), kreaIssue: nativeKreaIssue(server.nativeKrea), nativeSeedvr2: null });
    assert.equal(disabled, false);
    await bind(el.attributes.find(a => a.name?.name === 'onClick').value.expression, { generateNode, id: node.id })();
  }
}
message({ op: 'result', value: nodesRef.current.find(n => n.id === node.id).data });
process.exit(0);
