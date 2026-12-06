import { effectivePaintLayers, isPaintLayerLocked, isStyledPaintGroup, LAYER_BLEND_MODES, normalizeLayerGroups, PAINT_GROUP_LOCKED } from './paint-layer-groups.js';
// Paint node document: paper, layers, signatures, and connection rules.
// Pixel buffers stay out of project.json; only asset paths are persisted.

export const MAX_LAYERS = 12;
export const HISTORY_LIMIT = 40;
export const MIN_PAPER = 64;
export const MAX_PAPER = 4096;
export const LAYER_LIMIT_MESSAGE = '已达单节点 12 层上限，请向下合并图层或新建下一个绘画节点继续';

export const PAPER_PRESETS = [
  { id: '1024', width: 1024, height: 1024, label: '1024×1024' },
  { id: '720p', width: 1280, height: 720, label: '1280×720' },
  { id: '1080p', width: 1920, height: 1080, label: '1920×1080' },
  { id: 'portrait', width: 720, height: 1280, label: '720×1280' },
  { id: '1200', width: 1200, height: 900, label: '1200×900' },
  { id: '2048', width: 2048, height: 2048, label: '2048×2048' },
];

export const BACKGROUNDS = ['transparent', 'white', 'warm', 'dark'];
export const TEXTURES = ['none', 'sketch', 'watercolor'];
export const GUIDES = ['none', 'thirds', 'grid', 'story-2x2', 'story-3x2'];
export const OUTPUT_MODES = ['transparent', 'composite', 'mask'];
export { LAYER_BLEND_MODES };
export const OUTPUT_MODE_LABELS = { transparent: '透明层', composite: '合并成图', mask: '黑白遮罩' };
export const LAYER_BLEND_MODE_LABELS = { normal: '正常', multiply: '正片叠底', screen: '滤色', add: '添加', overlay: '叠加', 'soft-light': '柔光', darken: '变暗', lighten: '变亮', difference: '差值', 'hard-light': '强光' };
export const BACKGROUND_LABELS = { transparent: '透明', white: '白色', warm: '暖色', dark: '深色' };
export const TEXTURE_LABELS = { none: '无', sketch: '素描', watercolor: '水彩' };
export const GUIDE_LABELS = { none: '无', thirds: '三分法', grid: '网格', 'story-2x2': '分镜 2×2', 'story-3x2': '分镜 3×2' };

// Phase-2 extension slots. This release stores them and does not interpret them.
export const PAINT_EXTENSIONS = { symmetry: null, perspective: null, annotation: null, timelapse: null };

const clampInt = (value, min, max, fallback) => {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.max(min, Math.min(max, Math.round(number)));
};

export function normalizeOpacity(value, fallback = 100) {
  return clampInt(value, 0, 100, fallback);
}

export function normalizeBlendMode(mode) {
  return LAYER_BLEND_MODES.includes(mode) ? mode : 'normal';
}

export const FILL_REFERENCE_MODES = ['visible', 'active', 'layer'];
export const MAX_FILL_GAP = 8;

export function defaultFillSettings() {
  return { referenceMode: 'visible', referenceLayerId: '', closeGap: 0 };
}

// A missing or stale named layer falls back to the visible composite and clears the id.
export function normalizeFillSettings(settings, layers = []) {
  const raw = settings && typeof settings === 'object' ? settings : {};
  const ids = new Set(layers.map((layer) => layer.id));
  let referenceMode = FILL_REFERENCE_MODES.includes(raw.referenceMode) ? raw.referenceMode : 'visible';
  const referenceLayerId = typeof raw.referenceLayerId === 'string' ? raw.referenceLayerId : '';
  if (referenceMode !== 'layer' || !ids.has(referenceLayerId)) {
    if (referenceMode === 'layer') referenceMode = 'visible';
    return { referenceMode, referenceLayerId: '', closeGap: clampInt(raw.closeGap, 0, MAX_FILL_GAP, 0) };
  }
  return { referenceMode, referenceLayerId, closeGap: clampInt(raw.closeGap, 0, MAX_FILL_GAP, 0) };
}

export function clampPaperSize(width, height, fallbackW = 1280, fallbackH = 720) {
  return {
    width: clampInt(width, MIN_PAPER, MAX_PAPER, fallbackW),
    height: clampInt(height, MIN_PAPER, MAX_PAPER, fallbackH),
  };
}

export function matchBaseSize(width, height) {
  const safeW = Math.max(1, Math.round(Number(width) || 1));
  const safeH = Math.max(1, Math.round(Number(height) || 1));
  const longEdge = Math.max(safeW, safeH);
  const scale = longEdge > MAX_PAPER ? MAX_PAPER / longEdge : 1;
  return clampPaperSize(safeW * scale, safeH * scale, safeW, safeH);
}

export function normalizePaper(paper = {}) {
  const size = clampPaperSize(paper.width, paper.height);
  return {
    width: size.width,
    height: size.height,
    background: BACKGROUNDS.includes(paper.background) ? paper.background : 'transparent',
    texture: TEXTURES.includes(paper.texture) ? paper.texture : 'none',
    textureOpacity: normalizeOpacity(paper.textureOpacity, 20),
    textureInOutput: paper.textureInOutput === true,
    guideGrid: GUIDES.includes(paper.guideGrid) ? paper.guideGrid : 'none',
  };
}

export function createLayer(index = 1, id = `layer-${index}`) {
  return {
    id: String(id),
    name: `图层 ${index}`,
    visible: true,
    opacity: 100,
    blendMode: 'normal',
    alphaLock: false,
    clippingMask: false,
    assetPath: '',
    url: '',
  };
}

export function normalizeLayer(layer = {}, index = 1) {
  const id = typeof layer.id === 'string' && layer.id && !layer.id.includes('/') && !layer.id.includes('..')
    ? layer.id.slice(0, 64) : `layer-${index}`;
  return {
    id,
    name: typeof layer.name === 'string' && layer.name.trim() ? layer.name.trim().slice(0, 40) : `图层 ${index}`,
    visible: layer.visible !== false,
    opacity: normalizeOpacity(layer.opacity),
    blendMode: normalizeBlendMode(layer.blendMode),
    alphaLock: layer.alphaLock === true,
    clippingMask: layer.clippingMask === true,
    assetPath: typeof layer.assetPath === 'string' && layer.assetPath.startsWith('assets/') ? layer.assetPath : '',
    url: typeof layer.url === 'string' ? layer.url : '',
  };
}

export function createPaintData(extra = {}) {
  const base = {
    title: '绘画节点',
    paper: normalizePaper(),
    outputMode: 'transparent',
    maskOverlayColor: 'rgba(255, 48, 56, 0.5)',
    baseOverlay: { visible: true, opacity: 55, position: 'below' },
    activeLayerId: 'layer-1',
    layers: [createLayer(1, 'layer-1')],
    assetPath: '',
    url: '',
    paintSignature: '',
    touched: false,
    swatches: [],
    fillSettings: defaultFillSettings(),
    extensions: { ...PAINT_EXTENSIONS },
  };
  return normalizePaintData({ ...base, ...extra, paper: { ...base.paper, ...(extra.paper || {}) }, baseOverlay: { ...base.baseOverlay, ...(extra.baseOverlay || {}) } });
}

export function normalizePaintMask(mask, layers) {
  if (!layers.some(layer => layer.id === mask?.layerId)) return null;
  return {
    layerId: mask.layerId,
    inverted: mask.inverted === true,
    feather: Math.min(20, Math.max(0, Math.round(Number(mask.feather) || 0))),
    assetPath: typeof mask.assetPath === 'string' && /^assets\/[a-f0-9]{64}\.png$/.test(mask.assetPath) ? mask.assetPath : '',
  };
}

export function normalizePaintData(data = {}) {
  const layers = (Array.isArray(data.layers) && data.layers.length ? data.layers : [createLayer(1)]).slice(0, MAX_LAYERS).map((layer, index) => normalizeLayer(layer, index + 1));
  const seen = new Set();
  layers.forEach((layer, index) => {
    if (seen.has(layer.id)) layer.id = `layer-${index + 1}-${seen.size}`;
    seen.add(layer.id);
  });
  const active = layers.some((layer) => layer.id === data.activeLayerId) ? data.activeLayerId : layers[layers.length - 1].id;
  const position = data.baseOverlay?.position === 'above' ? 'above' : 'below';
  return {
    title: typeof data.title === 'string' && data.title.trim() ? data.title.trim().slice(0, 80) : '绘画节点',
    paper: normalizePaper(data.paper),
    outputMode: OUTPUT_MODES.includes(data.outputMode) ? data.outputMode : 'transparent',
    maskOverlayColor: typeof data.maskOverlayColor === 'string' ? data.maskOverlayColor : 'rgba(255, 48, 56, 0.5)',
    baseOverlay: {
      visible: data.baseOverlay?.visible !== false,
      opacity: normalizeOpacity(data.baseOverlay?.opacity, 55),
      position,
    },
    activeLayerId: active,
    layers,
    localMask: normalizePaintMask(data.localMask, layers),
    layerGroups: normalizeLayerGroups(data.layerGroups, layers),
    assetPath: typeof data.assetPath === 'string' && data.assetPath.startsWith('assets/') ? data.assetPath : '',
    url: typeof data.url === 'string' ? data.url : '',
    paintSignature: typeof data.paintSignature === 'string' ? data.paintSignature : '',
    touched: data.touched === true,
    swatches: Array.isArray(data.swatches) ? data.swatches.filter((item) => typeof item === 'string').slice(0, 24) : [],
    fillSettings: normalizeFillSettings(data.fillSettings, layers),
    extensions: { ...PAINT_EXTENSIONS, ...(data.extensions && typeof data.extensions === 'object' ? data.extensions : {}) },
  };
}

function fnv1a(text) {
  let hash = 0x811c9dc5;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(16).padStart(8, '0');
}

export function paintSignature(data) {
  const doc = normalizePaintData(data);
  const groupComposite = doc.layerGroups.filter(isStyledPaintGroup).map(group => ({
    layerIds: group.layerIds, opacity: group.opacity ?? 100, blendMode: group.blendMode ?? 'passthrough',
  }));
  const payload = JSON.stringify({
    outputMode: doc.outputMode,
    ...(doc.localMask ? { localMask: doc.localMask } : {}),
    ...(groupComposite.length ? { groupComposite } : {}),
    paper: doc.paper,
    baseOverlay: doc.baseOverlay,
    layers: effectivePaintLayers(doc).map((layer) => ({
      id: layer.id, visible: layer.visible, opacity: layer.opacity, blendMode: layer.blendMode,
      alphaLock: layer.alphaLock, clippingMask: layer.clippingMask, assetPath: layer.assetPath,
    })),
    assetPath: doc.assetPath,
  });
  return fnv1a(payload);
}

export function initialPaperForBase(data, baseSize) {
  const doc = normalizePaintData(data);
  if (doc.touched || !baseSize) return doc.paper;
  const matched = matchBaseSize(baseSize.width, baseSize.height);
  return { ...doc.paper, width: matched.width, height: matched.height };
}

function nextLayerId(layers) {
  const used = new Set(layers.map((layer) => layer.id));
  for (let index = 1; index < 1000; index += 1) {
    const id = `layer-${index}`;
    if (!used.has(id)) return id;
  }
  return `layer-${Date.now()}`;
}

export function addLayer(data) {
  const doc = normalizePaintData(data);
  if (doc.layers.length >= MAX_LAYERS) return { doc, error: LAYER_LIMIT_MESSAGE };
  const layer = createLayer(doc.layers.length + 1, nextLayerId(doc.layers));
  layer.name = `图层 ${doc.layers.length + 1}`;
  return { doc: { ...doc, layers: [...doc.layers, layer], activeLayerId: layer.id } };
}

export function deleteLayer(data, layerId = data.activeLayerId) {
  if (isPaintLayerLocked(data, layerId)) return { doc: data, error: PAINT_GROUP_LOCKED };
  const doc = normalizePaintData(data);
  if (doc.layers.length <= 1) return { doc, error: '至少保留 1 个图层。' };
  const layers = doc.layers.filter((layer) => layer.id !== layerId);
  if (layers.length === doc.layers.length) return { doc, error: '找不到要删除的图层。' };
  const activeLayerId = doc.activeLayerId === layerId ? layers[layers.length - 1].id : doc.activeLayerId;
  return { doc: { ...doc, layers, activeLayerId, layerGroups: normalizeLayerGroups(doc.layerGroups, layers), fillSettings: normalizeFillSettings(doc.fillSettings, layers) } };
}

export function duplicateLayer(data, layerId = data.activeLayerId) {
  if (isPaintLayerLocked(data, layerId)) return { doc: data, error: PAINT_GROUP_LOCKED };
  const doc = normalizePaintData(data);
  if (doc.layers.length >= MAX_LAYERS) return { doc, error: LAYER_LIMIT_MESSAGE };
  const index = doc.layers.findIndex((layer) => layer.id === layerId);
  if (index < 0) return { doc, error: '找不到要复制的图层。' };
  const copy = { ...doc.layers[index], id: nextLayerId(doc.layers), name: `${doc.layers[index].name} 副本`, assetPath: '', url: '' };
  const layers = doc.layers.slice();
  layers.splice(index + 1, 0, copy);
  const layerGroups = normalizeLayerGroups(doc.layerGroups.map(group => group.layerIds.includes(layerId)
    ? { ...group, layerIds: [...group.layerIds, copy.id] } : group), layers);
  return { doc: { ...doc, layers, layerGroups, activeLayerId: copy.id }, sourceId: layerId };
}

export function moveLayer(data, layerId, direction) {
  if (isPaintLayerLocked(data, layerId)) return { doc: data, error: PAINT_GROUP_LOCKED };
  const doc = normalizePaintData(data);
  const index = doc.layers.findIndex((layer) => layer.id === layerId);
  const next = index + (direction === 'up' ? 1 : -1);
  if (index < 0 || next < 0 || next >= doc.layers.length) return { doc };
  const layers = doc.layers.slice();
  const [item] = layers.splice(index, 1);
  layers.splice(next, 0, item);
  return { doc: { ...doc, layers } };
}

export function renameLayer(data, layerId, name) {
  if (isPaintLayerLocked(data, layerId)) return { doc: data, error: PAINT_GROUP_LOCKED };
  const doc = normalizePaintData(data);
  return { doc: { ...doc, layers: doc.layers.map((layer) => layer.id === layerId ? normalizeLayer({ ...layer, name }, 1) : layer) } };
}

export function patchLayer(data, layerId, patch) {
  if (isPaintLayerLocked(data, layerId)) return { doc: data, error: PAINT_GROUP_LOCKED };
  const doc = normalizePaintData(data);
  return {
    doc: {
      ...doc,
      layers: doc.layers.map((layer) => layer.id === layerId ? normalizeLayer({ ...layer, ...patch, id: layer.id }, 1) : layer),
    },
  };
}

export function createHistory(limit = HISTORY_LIMIT) {
  return { undo: [], redo: [], limit: Math.max(1, Math.min(50, limit)) };
}

export function structurePatch(buffers, nextBuffers) {
  const patch = new Map();
  for (const [id, buffer] of nextBuffers) if (buffers.get(id) !== buffer) patch.set(id, buffer);
  for (const id of buffers.keys()) if (!nextBuffers.has(id)) patch.set(id, null);
  return patch;
}

export function pushHistory(history, entry) {
  if (!entry) return history;
  history.undo.push(entry);
  const bytes = item => (item.before?.byteLength || 0) + (item.after?.byteLength || 0) +
    [item.beforeBuffers, item.bufferPatch].reduce((sum, map) => {
      if (map) for (const buffer of map.values()) sum += buffer?.data.byteLength || 0;
      return sum;
    }, 0);
  let retained = history.undo.reduce((sum, item) => sum + bytes(item), 0);
  // Always keep the latest action undoable, even when a whole-paper resize exceeds the budget.
  while (history.undo.length > history.limit || (history.undo.length > 1 && retained > 192 * 1024 ** 2)) {
    retained -= bytes(history.undo.shift());
  }
  history.redo = [];
  return history;
}

export function undoHistory(history) {
  const entry = history.undo.pop();
  if (!entry) return null;
  history.redo.push(entry);
  return entry;
}

export function redoHistory(history) {
  const entry = history.redo.pop();
  if (!entry) return null;
  history.undo.push(entry);
  return entry;
}

export function directedCycle(sourceId, targetId, edges) {
  const queue = [targetId];
  const seen = new Set();
  while (queue.length) {
    const current = queue.pop();
    if (current === sourceId) return true;
    if (seen.has(current)) continue;
    seen.add(current);
    for (const edge of edges) if (edge.source === current) queue.push(edge.target);
  }
  return false;
}

const existingEdge = (edges, normalized) => edges.find((edge) => Object.entries(normalized).every(([key, value]) => edge[key] === value));

export function planPaintBaseConnection(connection, source, target, edges) {
  if (connection.targetHandle && connection.targetHandle !== 'base') return { error: '绘画节点只接受参考底图端口。' };
  const image = (source?.type === 'media' && source.data?.kind === 'image') || source?.type === 'imageProcess' || source?.type === 'paint';
  if (!image || connection.sourceHandle === 'mask') return { error: '绘画节点的参考底图只接受图片。' };
  if (directedCycle(source.id, target.id, edges)) return { error: '绘画节点连线不能形成循环。' };
  const normalized = { source: source.id, sourceHandle: 'ref', target: target.id, targetHandle: 'base' };
  return { connection: normalized, source, target, multiple: false, existing: existingEdge(edges, normalized) };
}

export function planPaintGeneratorConnection(connection, source, target, nodes, edges) {
  if (target?.type !== 'generator') return { error: '请把绘画输出连接到图片输入端口。' };
  const mode = target.data?.mode || 'reference';
  let targetHandle = connection.targetHandle;
  let multiple = false;
  if (mode === 'qwenEdit' && targetHandle === 'mask') {
    if (target.data.qwenModel === 'h3_image') return { error: 'H3-Image 不支持局部遮罩，请切回 Qwen。' };
    if (source.data?.outputMode !== 'mask' && !source.data?.localMask?.assetPath) return { error: '请将绘画节点切换为黑白遮罩后再连接遮罩端口。' };
  } else if (mode === 'qwenEdit' && ['references', 'guide', 'identity'].includes(targetHandle)) {
    targetHandle = 'references';
    multiple = true;
    const refs = edges.filter((edge) => edge.target === target.id && ['guide', 'identity', 'references'].includes(edge.targetHandle));
    if (refs.some((edge) => edge.source === source.id)) return { error: '这张图片已连接。' };
    if (refs.length >= 10) return { error: '图生图最多连接10张参考图片。' };
  } else if (mode === 'reference' && targetHandle === 'references') {
    multiple = true;
    const refs = edges.filter((edge) => edge.target === target.id && edge.targetHandle === 'references');
    if (refs.some((edge) => edge.source === source.id)) return { error: '此素材已连接。' };
    const images = refs.filter((edge) => {
      const node = nodes.find((item) => item.id === edge.source);
      return node?.type === 'paint' || node?.data?.kind === 'image';
    });
    if (images.length >= 9) return { error: '此类参考最多连接 9 个素材。' };
  } else if (mode === 'customWorkflow' && target.data.workflowDefinition?.inputs?.some((port) => port.id === targetHandle && port.type === 'image' && !port.list)) {
    // Single image custom input.
  } else if (mode === 'mossPose' && ['guide', 'identity'].includes(targetHandle)) {
    // Pose or identity image.
  } else if (mode === 'frames' && ['first', 'last'].includes(targetHandle)) {
    // Keyframe still.
  } else if (['swap', 'upscale'].includes(mode) && targetHandle === 'identity') {
    // Optional identity image.
  } else if (mode === 'characterSheet' && ['body_reference', 'back_reference', 'guide'].includes(targetHandle)) {
    // Character references.
  } else if (['imageUpscale', 'identityEdit', 'outfitEdit', 'localRealism', 'image'].includes(mode) && targetHandle === 'guide') {
    // Single image input. Text-to-image has no required guide, but a connected guide is still an image.
  } else if (['outfitEdit', 'localRealism'].includes(mode) && targetHandle === 'identity') {
    // Secondary image.
  } else if (mode === 'image' && !targetHandle) {
    targetHandle = 'guide';
  } else return { error: '素材类型与输入端口不匹配，请连接对应的图片、视频或遮罩端口。' };
  if (directedCycle(source.id, target.id, edges)) return { error: '绘画节点连线不能形成循环。' };
  if (connection.sourceHandle === 'mask' && targetHandle !== 'mask') return { error: '局部遮罩只连接遮罩端口。' };
  if (mode === 'image' && target.data.imageModel === 'krea2OfficialTurbo') return { error: 'Krea 2 官方 Turbo 只接收文字提示。生成的图片可连接画板底图。' };
  const maskOutput = targetHandle === 'mask' && !!source.data?.localMask?.assetPath &&
    (connection.sourceHandle === 'mask' || source.data.outputMode !== 'mask');
  const normalized = { source: source.id, sourceHandle: maskOutput ? 'mask' : 'ref', target: target.id, targetHandle };
  return { connection: normalized, source, target, multiple, existing: existingEdge(edges, normalized) };
}

const paintAssetName = (value) => typeof value === 'string' && value.length > 0 && !/[\\:\0]/.test(value)
  && value.split('/').every((part) => part && part !== '.' && part !== '..');

/** Project route for the saved flat PNG. Ignores a missing or stale node url. */
export function paintFlatAssetUrl(projectId, assetPath) {
  if (typeof projectId !== 'string' || !/^prj_[A-Za-z0-9_-]+$/.test(projectId)) return null;
  if (typeof assetPath !== 'string') return null;
  const parts = assetPath.split('/');
  if (parts.length !== 2 || parts[0] !== 'assets' || !paintAssetName(parts[1])) return null;
  return `/api/projects/${encodeURIComponent(projectId)}/assets/${encodeURIComponent(parts[1])}`;
}

export function paintReferenceData(source, slot, projectId) {
  if (source?.type !== 'paint') return null;
  const assetPath = source.data.assetPath || '';
  return {
    kind: 'image',
    title: source.data.title || '绘画节点',
    url: (assetPath && projectId ? paintFlatAssetUrl(projectId, assetPath) : source.data.url) || '',
    assetPath,
    name: 'paint.png',
    slot,
    paintSignature: source.data.paintSignature || '',
    mediaRole: source.data.outputMode === 'mask' ? 'mask' : undefined,
  };
}
