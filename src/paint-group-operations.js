
import { LAYER_LIMIT_MESSAGE, MAX_LAYERS, normalizeFillSettings } from './paint-document.js';
import { isPaintLayerLocked, MAX_PAINT_GROUPS, PAINT_GROUP_LIMIT, PAINT_GROUP_LOCKED, normalizeLayerGroups } from './paint-layer-groups.js';

const MISSING_GROUP = '找不到图层组';
const COPY_SUFFIX = ' 副本';

function groupBranch(groups, id) {
  const included = new Set([id]);
  return groups.filter(group => {
    if (!included.has(group.id) && !included.has(group.parentId)) return false;
    included.add(group.id);
    return true;
  });
}

export function duplicatePaintLayerGroup(doc, id) {
  const groups = normalizeLayerGroups(doc.layerGroups, doc.layers);
  const group = groups.find(item => item.id === id);
  if (!group) return { doc, error: MISSING_GROUP };
  if (group.layerIds.some(layerId => isPaintLayerLocked(doc, layerId))) return { doc, error: PAINT_GROUP_LOCKED };
  if (doc.layers.length + group.layerIds.length > MAX_LAYERS) return { doc, error: LAYER_LIMIT_MESSAGE };

  const sourceGroups = groupBranch(groups, id);
  if (groups.length + sourceGroups.length > MAX_PAINT_GROUPS) return { doc, error: PAINT_GROUP_LIMIT };
  const used = new Set([...groups, ...doc.layers].map(item => item.id));
  let groupIds;
  let childIds;
  do {
    const suffix = Array.from(globalThis.crypto.getRandomValues(new Uint32Array(3)), value => value.toString(36)).join('-');
    const prefix = 'group-copy-' + suffix;
    groupIds = sourceGroups.map((_, index) => prefix + '-g-' + (index + 1));
    childIds = group.layerIds.map((_, index) => prefix + '-l-' + (index + 1));
  } while ([...groupIds, ...childIds].some(item => used.has(item)));

  const start = doc.layers.findIndex(layer => layer.id === group.layerIds[0]);
  const end = start + childIds.length;
  const children = doc.layers.slice(start, end);
  const copies = children.map((layer, index) => ({ sourceId: layer.id, layerId: childIds[index] }));
  const copiedLayers = children.map((layer, index) => ({ ...layer, id: childIds[index], assetPath: '', url: '' }));
  const layers = [...doc.layers.slice(0, end), ...copiedLayers, ...doc.layers.slice(end)];
  const name = Array.from(group.name).slice(0, 40 - COPY_SUFFIX.length).join('') + COPY_SUFFIX;
  const copiedLayersById = new Map(copies.map(copy => [copy.sourceId, copy.layerId]));
  const copiedGroupsById = new Map(sourceGroups.map((item, index) => [item.id, groupIds[index]]));
  const copiedGroups = sourceGroups.map(item => ({
    ...item,
    id: copiedGroupsById.get(item.id),
    name: item.id === id ? name : item.name,
    parentId: copiedGroupsById.get(item.parentId) || item.parentId,
    layerIds: item.layerIds.map(layerId => copiedLayersById.get(layerId)),
  }));
  const ancestors = new Set();
  const byId = new Map(groups.map(item => [item.id, item]));
  for (let parent = group.parentId; parent; parent = byId.get(parent)?.parentId) ancestors.add(parent);
  const existingGroups = groups.map(item => ancestors.has(item.id)
    ? { ...item, layerIds: [...item.layerIds, ...childIds] } : item);
  return {
    doc: {
      ...doc, layers,
      activeLayerId: copies.find(copy => copy.sourceId === doc.activeLayerId)?.layerId ?? childIds.at(-1),
      layerGroups: normalizeLayerGroups([...existingGroups, ...copiedGroups], layers),
    },
    copies, groupId: groupIds[0],
  };
}

export function deletePaintLayerGroup(doc, id) {
  const groups = normalizeLayerGroups(doc.layerGroups, doc.layers);
  const group = groups.find(item => item.id === id);
  if (!group) return { doc, error: MISSING_GROUP };
  if (group.layerIds.some(layerId => isPaintLayerLocked(doc, layerId))) return { doc, error: PAINT_GROUP_LOCKED };
  if (doc.layers.length === group.layerIds.length) return { doc, error: '至少保留 1 个图层。' };

  const removedIds = group.layerIds;
  const removedGroups = new Set(groupBranch(groups, id).map(item => item.id));
  const start = doc.layers.findIndex(layer => layer.id === removedIds[0]);
  const layers = doc.layers.filter(layer => !removedIds.includes(layer.id));
  const activeLayerId = removedIds.includes(doc.activeLayerId)
    ? (layers[start - 1] || layers[start]).id : doc.activeLayerId;
  return {
    doc: {
      ...doc, layers, activeLayerId,
      layerGroups: normalizeLayerGroups(groups.filter(item => !removedGroups.has(item.id)), layers),
      fillSettings: normalizeFillSettings(doc.fillSettings, layers),
    },
    removedIds,
  };
}
