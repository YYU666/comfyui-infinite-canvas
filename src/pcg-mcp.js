import viewportTools from '../pcg/viewport-tools.json' with { type: 'json' };
import { PCG_REGISTRY, pcgNodeData, pcgNodeDescriptor, validatePcgSchema, pcgError } from './pcg-registry.js';
import { pcgAgentState, pcgRequest } from './pcg-runtime.js';

const object = (properties = {}, required = Object.keys(properties)) => ({ type: 'object', properties, required, additionalProperties: false });
const token = { type: 'string', minLength: 1, maxLength: 64, pattern: '^[A-Za-z0-9_-]+$' };
const projectId = { type: 'string', pattern: '^prj_[A-Za-z0-9_-]+$', maxLength: 128 };
const versions = { descriptorVersion: { type: 'integer', enum: [PCG_REGISTRY.descriptorVersion] }, operationVersion: { type: 'integer', enum: [...new Set(PCG_REGISTRY.nodes.map(node => node.operationVersion))] } };
const identity = { projectId, nodeId: token, revision: { type: 'integer', minimum: 1 }, ...versions, runId: token };
const handle = { ...identity, jobId: token, inputHash: { type: 'string', pattern: '^[a-f0-9]{64}$' } };
const exampleIdentity = { projectId: 'prj_example', nodeId: 'pcg-1', revision: 2, descriptorVersion: 1, operationVersion: 1, runId: 'run-001' };
const exampleHandle = { ...exampleIdentity, jobId: `pcg_${'0'.repeat(32)}`, inputHash: '0'.repeat(64) };
const artifactId = { type: 'string', pattern: '^pcga_[a-f0-9]{64}$' };
const sceneIdentity = { projectId, revision: identity.revision, sceneHash: handle.inputHash };

function compactPreviewAsset(asset) {
  if (!asset?.summary) return asset;
  const { samples, ...summary } = asset.summary;
  return { ...asset, summary };
}

const recovery = {
  INVALID_CONTRACT: 'Read canvas_pcg_describe and retry with the declared schema and exact ports.',
  VERSION_UNSUPPORTED: 'Read the descriptor and create a node with supported explicit versions.',
  EXECUTOR_UNAVAILABLE: 'The legacy placeholder cannot execute. Discover the M2 task and atomic descriptors.',
  M3_BRIDGE_UNAVAILABLE: 'The game asset bridge awaits M3 approval. Keep the readable node; do not invent an output.',
  ISOLATION_UNAVAILABLE: 'Use a supported local restricted runtime. Keep the graph readable; never fall back to an unrestricted process.',
  BUDGET_EXCEEDED: 'Reduce subdivision, scatter count or graph size, then preflight with a new runId.',
  INSUFFICIENT_PLACEMENT: 'Reduce count or spacing, or relax slope/height constraints explicitly.',
  MODULE_CORNER_UNSUPPORTED: 'Locate the reported curve anchor. Use a straight baseline for S1 or wait for a matching corner prototype.',
  MODULE_ALIGNMENT: 'Check the saved baseline elevation, anchor direction, slot ID and exact two-meter closure.',
  MODULE_PROTOTYPE_MISSING: 'Read the slot override and connect the referenced prototype ID.',
  SWEEP_PROFILE: 'Use a simple closed XY profile. For a hollow mesh connect a smaller concentric profile with matching samples to inner.',
  SWEEP_CORNER: 'Inspect the named corner or segment, then narrow the profile, lengthen the span or soften the turn.',
  SWEEP_INTERSECTION: 'Read both named path spans, then move them apart or narrow the profile.',
  REVOLVE_PROFILE: 'Use an open local XY meridian with monotonic heights and nonnegative radii.',
  FUSE_FACE: 'Use a smaller weld distance to avoid collapsing or inverting faces.',
  HEIGHT_GRID_MISMATCH: 'Connect four original 65 × 65 adjacent terrain tile meshes.',
  HEIGHT_SEAM_MISMATCH: 'Read the reported world coordinates and keep seam height and halo inputs consistent across tiles.',
  ROAD_DIRECTION: 'Read the control edge and keep orthogonal approaches on the half-meter lattice with enough trimming space.',
  ROAD_DISCONNECTED: 'Connect the required anchors in one saved network.',
  ROAD_MASK_BLOCKED: 'Inspect the cited station and connect an unobstructed corridor or a valid terminal lot entry.',
  ROAD_OVERLAP: 'Remove duplicate or overlapping controls, or route the branches farther apart.',
  ROAD_PROFILE_UNSOLVED: 'Inspect H0 at the cited edge and station and move the route within the saved grades and cut/fill limits.',
  BUILDING_CLOSURE: 'Use the cited lot, story and facade to choose permitted bays and closer sizes for that template.',
  BUILDING_SETBACK: 'Keep the footprint inside the lot setbacks and outside the paved and shoulder masks.',
  BUILDING_ENTRY_BLOCKED: 'Inspect the saved edge/station, H1 clearance, and entrance headroom.',
  SCENE_SOURCE_MISMATCH: 'Use only verified task handles for the same current saved project and revision.',
  SCENE_FILE_MISSING: 'Restore the exact file from the original verified package and retry with its manifest SHA-256.',
  ASSET_HASH_MISMATCH: 'Use the original verified bytes or regenerate and save a new package.',
  FIELD_BINDING_MISMATCH: 'Recompute the field from the current source geometry; do not reuse a field after content/topology changes.',
  FIELD_DOMAIN_MISMATCH: 'Read the declared domain. Position offsets require Point vector3; normals and UV samples use Corner.',
  CANCELLED: 'The retained task was cancelled. Use a new runId for an explicit rerun.',
  REVISION_CONFLICT: 'Read canvas_get_state for the saved revision, then preflight/run with a new runId.',
  INPUT_UNAVAILABLE: 'Read the upstream task. Disconnect unavailable inputs before running a diagnostic.',
  IDEMPOTENCY_CONFLICT: 'Use a new runId for a changed node, version, revision or input.',
  STALE_RESULT: 'Read the current graph, then start and verify a new run.',
  READ_ONLY: 'Use the current writable project page.',
  WORKER_TIMEOUT: 'Inspect the retained task error and explicitly run again with a new runId.',
  WORKER_CRASH: 'Inspect the retained task error and explicitly run again with a new runId.',
};

export function createPcgTools(latest, { summarize = node => node, waitForNode = async id => latest.current.nodesRef.current.find(node => node.id === id), connectionTool } = {}) {
  const tools = [];
  const current = args => {
    const context = latest.current.actions.getPcgContext();
    if (args.projectId !== context.projectId) throw pcgError('PROJECT_MISMATCH', 'Use the current project ID from canvas_get_state.');
    if (context.readOnly || context.switching) throw pcgError('READ_ONLY', 'The current project is not writable.');
    return context;
  };
  const getNode = id => latest.current.nodesRef.current.find(node => node.id === id);
  const define = (name, description, inputSchema, example, execute, readOnly = false) => {
    const tool = { name, description: `${description} Example: ${JSON.stringify(example)}. Errors and recovery: canvas_pcg_describe.`, inputSchema,
      annotations: { readOnlyHint: readOnly, untrustedContentHint: true },
      examples: [{ arguments: example }],
      execute: async (args = {}) => {
        try { validatePcgSchema(args, inputSchema); return JSON.stringify({ ok: true, ...await execute(args) }); }
        catch (error) { return JSON.stringify({ ok: false, code: error.code || 'INVALID_CONTRACT', error: error.message, recovery: recovery[error.code] || 'Read the current project, descriptor and retained task before retrying.', ...(error.details ? { details: error.details } : {}), ...(error.task ? { task: error.task } : {}) }); }
      } };
    tools.push(tool);
  };
  define('canvas_pcg_describe', 'Discover shared PCG descriptors, exact ports, budgets, registered readiness, scene packages, tools, examples and recovery.', object(), {}, async () => ({
    registry: PCG_REGISTRY, scenePackages: { contractVersion: 1, type: 'PcgGeometryScene', status: 'geometry', recovery: 'disk-manifest', gameAssetBridge: 'M3_BRIDGE_UNAVAILABLE' },
    tools: [...tools, ...(connectionTool ? [{ ...connectionTool, examples: [{ arguments: { sourceId: 'pcg-stub', targetId: 'pcg-1', sourceHandle: 'geometry', targetHandle: 'geometry' } }] }] : [])].map(({ name, description, inputSchema, examples }) => ({ name, description, inputSchema, examples })), errors: recovery,
  }), true);
  define('canvas_pcg_create_node', 'Create and save a visible PCG node through the current page. Returns its actual saved revision for preflight/run.', object({ projectId, descriptorId: { type: 'string', enum: PCG_REGISTRY.nodes.map(node => node.id) }, ...versions, x: { type: 'number' }, y: { type: 'number' }, focus: { type: 'boolean' } }, ['projectId', 'descriptorId', ...Object.keys(versions)]),
    { projectId: 'prj_example', descriptorId: 'refmuse.pcg.primitive', descriptorVersion: 1, operationVersion: 1 }, async args => {
      current(args);
      const data = pcgNodeData(args.descriptorId, undefined, args);
      const id = latest.current.actions.addNode('pcg', data, Number.isFinite(args.x) && Number.isFinite(args.y) ? { x: args.x, y: args.y } : null, args.focus ?? false);
      const node = await waitForNode(id);
      if (!node) throw pcgError('NODE_NOT_FOUND', 'Created node has not appeared on the current page.');
      current(args);
      await latest.current.actions.persistProject();
      return { node: summarize(node), revision: current(args).revision };
    });
  define('canvas_pcg_set_parameters', 'Replace the entire stored parameters object and save. For one-field edits read canvas_pcg_card_read first, preserve other stored fields, use the exact descriptor versions and read back the saved revision.', object({ projectId, nodeId: token, ...versions, parameters: { anyOf: PCG_REGISTRY.nodes.map(node => node.parameters) } }),
    { projectId: 'prj_example', nodeId: 'pcg-1', descriptorVersion: 1, operationVersion: 1, parameters: { label: 'Contract check' } }, async args => {
      current(args);
      const node = getNode(args.nodeId), descriptor = pcgNodeDescriptor(node);
      pcgNodeData(descriptor.id, args.parameters, args);
      if (descriptor.descriptorVersion !== args.descriptorVersion || descriptor.operationVersion !== args.operationVersion) throw pcgError('VERSION_UNSUPPORTED', 'Versions do not match the saved node.');
      const parameters = structuredClone(args.parameters);
      latest.current.actions.updateNode(args.nodeId, { parameters });
      await waitForNode(args.nodeId, next => next.data.parameters === parameters);
      current(args);
      await latest.current.actions.persistProject();
      return { node: summarize(getNode(args.nodeId)), revision: current(args).revision };
    });
  const cardIdentity = { projectId, nodeId: token };
  function readCard(args) {
    const { revision } = current(args);
    const view = latest.current.actions.getPcgCard?.(args.nodeId);
    if (!view) throw pcgError('NODE_NOT_FOUND', 'Read an actual PCG node ID from the current canvas.');
    const { group, ...card } = view;
    const offset = args.offset ?? 0;
    if (!group) return { card, revision };
    const members = group.members.slice(offset, offset + 12);
    const ids = new Set(members.map(member => member.nodeId));
    const edges = group.edges.filter(edge => ids.has(edge.target));
    return { card, revision, group: { ...group, members, edges: edges.slice(0, 48), edgesTruncated: edges.length > 48,
      inputs: group.inputs.filter(port => ids.has(port.nodeId)),
      nextOffset: offset + members.length < group.members.length ? offset + members.length : null } };
  }
  define('canvas_pcg_card_read', 'Read one PCG card, all its configurable values and schemas, exact ports, actual status and failure source. Upstream groups map existing nodes and edges. Paginate group members with nextOffset.', object({ ...cardIdentity, offset: { type: 'integer', minimum: 0, maximum: 255 } }, Object.keys(cardIdentity)),
    { projectId: 'prj_example', nodeId: 'pcg-1' }, readCard, true);
  define('canvas_pcg_card_details', 'Expand or collapse PCG details on the visible page. Returns the card after the display-only change. Does not edit, save or evaluate the graph.', object({ ...cardIdentity, open: { type: 'boolean' } }),
    { projectId: 'prj_example', nodeId: 'pcg-1', open: true }, args => {
      const before = readCard(args);
      latest.current.actions.setPcgCardExpanded(args.nodeId, args.open);
      return { ...before, card: { ...before.card, expanded: args.open } };
    });
  for (const action of ['preflight', 'run', 'wait', 'read', 'verify']) {
    const taskAction = ['wait', 'read', 'verify'].includes(action);
    const properties = taskAction ? { ...handle } : { ...identity };
    if (action === 'wait') properties.timeoutMs = { type: 'integer', minimum: 0, maximum: 20000 };
    const descriptions = {
      preflight: 'Validate the current saved PCG node, typed input identities, budgets and readiness. Does not run a worker.',
      run: 'Evaluate the saved dependency DAG in the restricted worker, reusing bounded project-scoped content cache. Publish real task-bound GLB/JSON/static preview assets. Reuse runId only for the identical request.',
      wait: 'Wait at most 20000 ms for an exact existing PCG task without resubmitting. Pending reflects actual backend status; running tasks may include up to 16 recent worker node observations.',
      read: 'Read an exact task: up to 16 recent worker node observations while running, or bounded geometry samples, execution trace and managed assets after success. Original handles remain readable with stale:true after graph changes.',
      verify: 'Verify real result bindings and exported file hashes for the exact task. Stale or failed results cannot be accepted.',
    };
    define(`canvas_pcg_${action}`, descriptions[action], object(properties, Object.keys(taskAction ? handle : identity)), action === 'wait' ? { ...exampleHandle, timeoutMs: 1000 } : taskAction ? exampleHandle : exampleIdentity, async args => {
      current(args);
      const result = await latest.current.actions.pcg.invoke(action, args);
      return action === 'wait' ? { ...result, pending: ['queued', 'running'].includes(result.task?.status) } : result;
    }, action !== 'run');
  }
  define('canvas_pcg_cancel', 'Cancel only the exact owned PCG task. Retain its node and task record; never touches other services.', object(handle), exampleHandle, args => {
    current(args); return latest.current.actions.pcg.invoke('cancel', args);
  });
  define('canvas_pcg_export', 'Export a verified current output. Use field/json for H0 or H1, plan/json and grade/json for roads, layout/json for building batches, unit/glb or unit/json for individual lots, and batch/glb or batch/json for shared instances. Returns the task-bound artifact and hash.', object({ ...handle, format: { type: 'string', enum: ['glb', 'json'] }, port: { type: 'string', minLength: 1, maxLength: 32, pattern: '^[A-Za-z0-9_]+$' } }, [...Object.keys(handle), 'format']), { ...exampleHandle, format: 'glb', port: 'geometry' }, args => {
    current(args); return latest.current.actions.pcg.invoke('export', args);
  });
  define('canvas_pcg_list_tasks', 'Discover retained PCG tasks for a saved node after reload. Tasks are newest first and include complete handles and stale markers.', object({ projectId, nodeId: token }), { projectId: 'prj_example', nodeId: 'pcg-1' }, args => {
    current(args); return latest.current.actions.pcg.listTasks(args);
  }, true);
  const sceneSource = object({
    name: { ...token, maxLength: 32 }, handle: object(handle),
    model: { anyOf: [artifactId, { type: 'null' }] },
    artifacts: { type: 'array', minItems: 1, maxItems: 96, items: artifactId },
  });
  define('canvas_pcg_scene_save', 'Persist selected verified exports of the current saved graph. A non-null model joins the preview with shared meshes; null archives provenance only. Returns a content-addressed geometry manifest with explicit production blockers.', object({
    projectId, revision: identity.revision, sceneId: token,
    sources: { type: 'array', minItems: 1, maxItems: 24, items: sceneSource },
  }), { projectId: 'prj_example', revision: 2, sceneId: 'quarry', sources: [
    { name: 'terrain', handle: exampleHandle, model: 'pcga_' + '1'.repeat(64), artifacts: ['pcga_' + '1'.repeat(64)] },
  ] }, args => {
    if (current(args).revision !== args.revision) throw pcgError('REVISION_CONFLICT', 'Read the current saved revision.');
    return pcgRequest('/scene-save', args);
  });
  define('canvas_pcg_scene_open', 'Verify a disk manifest and all referenced files, then load its model in the same canvas viewport. Use the manifest SHA-256 returned by scene_save. Does not submit a worker task.', object(sceneIdentity),
    { projectId: 'prj_example', revision: 2, sceneHash: '1'.repeat(64) }, args => {
      current(args);
      const viewport = latest.current.actions.pcgViewport;
      if (!viewport) throw pcgError('PREVIEW_UNAVAILABLE', 'This host does not provide the canvas preview hook.');
      return viewport.openScene(args, () => pcgRequest('/scene-open', args));
    });
  for (const descriptor of viewportTools.tools) {
    define(descriptor.name, descriptor.description, descriptor.inputSchema, descriptor.examples[0].arguments, async args => {
      const viewport = latest.current.actions.pcgViewport;
      if (!viewport) throw pcgError('PREVIEW_UNAVAILABLE', 'This host does not provide the canvas preview hook.');
      if (descriptor.name === 'canvas_pcg_preview_describe') return { contract: viewportTools, inCanvas: true, realWebGL: true, manualDcc: false, aiCallsPerFrame: 0, incrementalEvaluation: true, modelTransfer: 'verified-preview-delta-or-full-glb', realtimePerformance: 'not-passed' };
      current(args);
      switch (descriptor.name) {
        case 'canvas_pcg_preview_open': viewport.open(); break;
        case 'canvas_pcg_preview_close': viewport.close(); break;
        case 'canvas_pcg_preview_bind': viewport.bind(args.nodeId, args.autoRun ?? true); break;
        case 'canvas_pcg_preview_layout': viewport.layout(Object.fromEntries(['x','y','width','height'].map(k=>[k,args[k]]))); break;
      }
      const panel = viewport.snapshot();
      return { panel: {
        ...panel,
        desired: compactPreviewAsset(panel.desired),
        displayed: compactPreviewAsset(panel.displayed),
        run: pcgAgentState({ task: panel.run }).task,
      } };
    }, ['canvas_pcg_preview_describe','canvas_pcg_preview_state'].includes(descriptor.name));
  }
  return tools;
}
