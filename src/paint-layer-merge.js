import { effectivePaintLayers, isPaintLayerLocked, isStyledPaintGroup, PAINT_GROUP_LOCKED } from './paint-layer-groups.js';
import { compositeLayers } from './paint-engine.js';

function clippingBases(layers) {
  const bases = new Map();
  let base = null;
  for (const layer of layers) {
    if (layer.clippingMask) bases.set(layer.id, base);
    else base = layer.id;
  }
  return bases;
}

export function mergePaintLayers(doc, buffers, ids, { visibleOnly = false, targetId } = {}) {
  const requested = new Set(ids);
  const effective = effectivePaintLayers(doc);
  const selected = effective.filter(layer => visibleOnly ? layer.visible !== false : requested.has(layer.id));
  const message = visibleOnly ? '至少需要两个可见图层' : '至少需要两个所选图层';
  if (selected.length < 2) return { doc, buffers, error: message };
  if (selected.some(layer => isPaintLayerLocked(doc, layer.id))) return { doc, buffers, error: PAINT_GROUP_LOCKED };
  if (selected.some(layer => layer.visible === false)) {
    return { doc, buffers, error: '请先显示要合并的图层' };
  }

  const selectedIds = new Set(selected.map(layer => layer.id));
  if (doc.layerGroups?.some(group => isStyledPaintGroup(group) &&
      group.layerIds.some(id => selectedIds.has(id)) && selected.some(layer => !group.layerIds.includes(layer.id)))) {
    return { doc, buffers, error: '所选图层跨越带混合或不透明度的图层组，可分别合并或盖印可见层' };
  }
  const retained = selected.find(layer => layer.id === targetId) ?? selected.at(-1);
  const layers = doc.layers.flatMap(layer => {
    if (!selectedIds.has(layer.id)) return [layer];
    if (layer.id !== retained.id) return [];
    return [{ ...layer, visible: true, opacity: 100, blendMode: 'normal',
      clippingMask: false, alphaLock: false, assetPath: '', url: '' }];
  });
  const beforeBases = clippingBases(doc.layers);
  const afterBases = clippingBases(layers);
  for (const [id, before] of beforeBases) {
    if (!selectedIds.has(id) && (selectedIds.has(before) || afterBases.get(id) !== before)) {
      return { doc, buffers, error: '合并会改变其他图层的剪贴基底，请一起选择关联的剪贴图层' };
    }
  }

  // The original stack supplies the alpha of any clipping base outside the selection.
  const sources = visibleOnly ? effective : effective.map(layer =>
    selectedIds.has(layer.id) ? layer : { ...layer, visible: false });
  const pixels = compositeLayers(doc.paper.width, doc.paper.height, sources, buffers);
  const nextBuffers = new Map(buffers);
  for (const id of selectedIds) nextBuffers.delete(id);
  nextBuffers.set(retained.id, pixels);

  const previousFill = doc.fillSettings;
  const fillSettings = previousFill?.referenceMode === 'layer' && selectedIds.has(previousFill.referenceLayerId)
    ? { ...previousFill, referenceMode: 'visible', referenceLayerId: '' } : previousFill;
  return { doc: { ...doc, layers, activeLayerId: retained.id, fillSettings }, buffers: nextBuffers };
}
