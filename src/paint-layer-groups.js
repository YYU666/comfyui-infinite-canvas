
export const PAINT_GROUP_LOCKED = '请先解锁图层组';
export const MAX_PAINT_GROUPS = 12;
export const PAINT_GROUP_LIMIT = '已达 12 个图层组上限';
export const LAYER_BLEND_MODES = ['normal', 'multiply', 'screen', 'add', 'overlay', 'soft-light', 'darken', 'lighten', 'difference', 'hard-light'];
export const GROUP_BLEND_MODES = ['passthrough', ...LAYER_BLEND_MODES];

const validId = id => typeof id === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(id);
const groupsOf = doc => Array.isArray(doc?.layerGroups) ? doc.layerGroups : [];

export function isStyledPaintGroup(group) {
  return (group.opacity ?? 100) !== 100 || (group.blendMode ?? 'passthrough') !== 'passthrough';
}

export function normalizeLayerGroups(raw, layers) {
  if (!Array.isArray(raw)) return [];
  const order = layers.map(layer => layer.id);
  const used = new Set(order);
  const candidates = new Map();
  for (const group of raw.slice(0, MAX_PAINT_GROUPS)) {
    if (!validId(group?.id) || used.has(group.id) || !Array.isArray(group.layerIds)) continue;
    if (group.parentId != null && !validId(group.parentId)) continue;
    const members = new Set(group.layerIds);
    const layerIds = order.filter(id => members.has(id));
    if (!layerIds.length) continue;
    const start = order.indexOf(layerIds[0]);
    const end = order.indexOf(layerIds.at(-1));
    if (end - start + 1 !== layerIds.length) continue;
    used.add(group.id);
    const name = typeof group.name === 'string' ? Array.from(group.name.trim()).slice(0, 40).join('') : '';
    const opacity = Number.isFinite(group.opacity) ? Math.max(0, Math.min(100, Math.round(group.opacity))) : 100;
    const mode = GROUP_BLEND_MODES.includes(group.blendMode) ? group.blendMode : 'passthrough';
    candidates.set(group.id, { start, end, group: {
      id: group.id, name: name || '分组', layerIds,
      ...(group.parentId ? { parentId: group.parentId } : {}),
      ...(group.visible === false ? { visible: false } : {}),
      ...(group.locked === true ? { locked: true } : {}),
      ...(opacity !== 100 ? { opacity } : {}),
      ...(mode !== 'passthrough' ? { blendMode: mode } : {}),
    } });
  }

  function parentsOf(item) {
    const seen = new Set([item.group.id]);
    const parents = [];
    let current = item;
    while (current.group.parentId) {
      const parent = candidates.get(current.group.parentId);
      if (!parent || seen.has(parent.group.id) || parent.start > current.start || parent.end < current.end) return null;
      parents.push(parent.group.id);
      seen.add(parent.group.id);
      current = parent;
    }
    return parents;
  }

  const eligible = [...candidates.values()].map(item => ({ ...item, parents: parentsOf(item) }))
    .filter(item => item.parents)
    .sort((a, b) => a.start - b.start || a.parents.length - b.parents.length);
  const accepted = [];
  const acceptedIds = new Set();
  for (const item of eligible) {
    if (item.group.parentId && !acceptedIds.has(item.group.parentId)) continue;
    if (accepted.some(prior => prior.end >= item.start && !item.parents.includes(prior.group.id))) continue;
    accepted.push(item);
    acceptedIds.add(item.group.id);
  }
  return accepted.map(item => item.group);
}

export function isPaintGroupLocked(doc, id) {
  const groups = groupsOf(doc);
  const seen = new Set();
  let group = id && groups.find(item => item?.id === id);
  while (group && !seen.has(group.id)) {
    if (group.locked === true) return true;
    seen.add(group.id);
    group = group.parentId && groups.find(item => item?.id === group.parentId);
  }
  return false;
}

export function isPaintLayerLocked(doc, id) {
  return groupsOf(doc).some(group => group?.locked === true && Array.isArray(group.layerIds) && group.layerIds.includes(id));
}

export function isPaintLayerVisible(doc, id) {
  const layer = doc?.layers?.find(item => item?.id === id);
  return Boolean(layer && layer.visible !== false &&
    !groupsOf(doc).some(group => group?.visible === false && Array.isArray(group.layerIds) && group.layerIds.includes(id)));
}

export function effectivePaintLayers(doc) {
  const layers = doc.layers || [];
  const hidden = groupsOf(doc).filter(group => (group?.visible === false || group?.opacity === 0) && Array.isArray(group.layerIds));
  if (!hidden.length) return layers;
  const hiddenIds = new Set(hidden.flatMap(group => group.layerIds));
  return layers.map(layer => layer?.visible !== false && hiddenIds.has(layer?.id)
    ? { ...layer, visible: false } : layer);
}

export function patchPaintLayerGroup(doc, id, patch) {
  const target = groupsOf(doc).find(group => group.id === id);
  if (!target) return { doc };
  if (isPaintGroupLocked(doc, target.parentId)) return { doc, error: PAINT_GROUP_LOCKED };
  if (target.locked && ('opacity' in patch || 'blendMode' in patch)) return { doc, error: PAINT_GROUP_LOCKED };
  const propertyKeys = ['name', 'visible', 'locked', 'opacity', 'blendMode'];
  const changes = Object.fromEntries(propertyKeys.filter(key => Object.hasOwn(patch, key)).map(key => [key, patch[key]]));
  const groups = groupsOf(doc).map(group => group === target ? { ...group, ...changes } : group);
  const layerGroups = normalizeLayerGroups(groups, doc.layers);
  return groupsChanged(doc, doc.layers, layerGroups) ? { doc: { ...doc, layerGroups } } : { doc };
}

export function buildPaintLayerTree(doc) {
  const groups = normalizeLayerGroups(doc.layerGroups, doc.layers);
  const groupsById = new Map(groups.map(group => [group.id, { id: group.id, group, children: [] }]));
  const roots = [];
  const owners = new Map();
  for (const node of groupsById.values()) {
    const siblings = groupsById.get(node.group.parentId)?.children || roots;
    siblings.push(node);
    for (const id of node.group.layerIds) owners.set(id, node);
  }
  const positions = new Map(doc.layers.map((layer, index) => [layer.id, index]));
  for (const layer of doc.layers) {
    const siblings = owners.get(layer.id)?.children || roots;
    siblings.push({ id: layer.id, layer });
  }
  const first = node => positions.get(node.group?.layerIds[0] ?? node.id);
  function sortLevel(nodes) {
    nodes.sort((a, b) => first(a) - first(b));
    for (const node of nodes) if (node.children) sortLevel(node.children);
  }
  sortLevel(roots);
  return roots;
}

function groupsChanged(doc, layers, layerGroups) {
  return layers !== doc.layers || JSON.stringify(layerGroups) !== JSON.stringify(groupsOf(doc));
}

export function flattenPaintLayerTree(doc, roots) {
  const layers = [];
  const groups = [];
  function collect(nodes, parentId) {
    for (const node of nodes) {
      if (node.layer) {
        layers.push(node.layer);
        continue;
      }
      const start = layers.length;
      collect(node.children, node.id);
      if (layers.length > start) groups.push({
        ...node.group, parentId, layerIds: layers.slice(start).map(layer => layer.id),
      });
    }
  }
  collect(roots);
  const layerGroups = normalizeLayerGroups(groups, layers);
  const sameOrder = layers.length === doc.layers.length && layers.every((layer, index) => layer === doc.layers[index]);
  const nextLayers = sameOrder ? doc.layers : layers;
  return groupsChanged(doc, nextLayers, layerGroups) ? { ...doc, layers: nextLayers, layerGroups } : doc;
}

function treeIndex(nodes, parents = [], index = new Map()) {
  for (const node of nodes) {
    index.set(node.id, { node, parents, siblings: nodes });
    if (node.children) treeIndex(node.children, [...parents, node], index);
  }
  return index;
}

function selectedUnits(index, ids, groupIds) {
  const selected = new Set(ids);
  const folders = new Set(groupIds.filter(id => index.get(id)?.node.group?.layerIds.every(layer => selected.has(layer))));
  return [...index.values()].filter(({ node, parents }) =>
    !parents.some(parent => folders.has(parent.id)) &&
    (node.group ? folders.has(node.id) : selected.has(node.id)));
}

function detach(units) {
  for (const { node, siblings } of units) siblings.splice(siblings.indexOf(node), 1);
}

export function groupPaintLayers(doc, ids, { groupIds = [] } = {}) {
  const roots = buildPaintLayerTree(doc);
  const index = treeIndex(roots);
  const groups = groupsOf(doc);
  const moving = selectedUnits(index, ids, groupIds);
  if (!moving.length) return { doc };
  if (ids.some(id => isPaintLayerLocked(doc, id))) return { doc, error: PAINT_GROUP_LOCKED };
  if (groups.length >= MAX_PAINT_GROUPS) return { doc, error: PAINT_GROUP_LIMIT };

  const common = moving[0].parents.filter((parent, position) => moving.every(unit => unit.parents[position] === parent));
  const siblings = common.at(-1)?.children || roots;
  const highest = moving.at(-1);
  const anchor = highest.parents[common.length] || highest.node;
  let number = 1;
  while (index.has('group-' + number) || groups.some(group => group.name === '分组 ' + number)) number++;
  const id = 'group-' + number;
  const folder = { id, group: { id, name: '分组 ' + number }, children: [] };
  siblings.splice(siblings.indexOf(anchor) + 1, 0, folder);
  detach(moving);
  folder.children = moving.map(unit => unit.node);
  return { doc: flattenPaintLayerTree(doc, roots) };
}

export function ungroupPaintLayers(doc, ids, { groupIds = [] } = {}) {
  const roots = buildPaintLayerTree(doc);
  const index = treeIndex(roots);
  const selected = new Set(groupIds.length ? groupIds : ids.map(id => index.get(id)?.parents.at(-1)?.id));
  if ([...selected].some(id => index.get(id)?.node.group?.layerIds.some(layer => isPaintLayerLocked(doc, layer))))
    return { doc, error: PAINT_GROUP_LOCKED };
  function promote(nodes) {
    return nodes.flatMap(node => {
      if (!node.children) return [node];
      node.children = promote(node.children);
      return selected.has(node.id) ? node.children : [node];
    });
  }
  return { doc: flattenPaintLayerTree(doc, promote(roots)) };
}

export function reorderPaintLayers(doc, ids, { targetId, edge, inside = false, wholeGroupIds }) {
  const roots = buildPaintLayerTree(doc);
  const index = treeIndex(roots);
  const selected = new Set(ids);
  const folders = wholeGroupIds ?? groupsOf(doc)
    .filter(group => group.layerIds.every(id => selected.has(id))).map(group => group.id);
  const moving = selectedUnits(index, ids, folders);
  let target = index.get(targetId);
  if (!target || !moving.length || selected.has(targetId)) return { doc };
  if (!inside && target.node.layer && target.parents.length) target = index.get(target.parents.at(-1).id);
  const into = inside && Boolean(target.node.group);
  if (moving.some(unit => unit.node === target.node || target.parents.includes(unit.node))) return { doc };
  const destinationGroup = into ? target.node : target.parents.at(-1);
  if (ids.some(id => isPaintLayerLocked(doc, id)) || isPaintGroupLocked(doc, destinationGroup?.id))
    return { doc, error: PAINT_GROUP_LOCKED };
  const siblings = into ? target.node.children : target.siblings;
  detach(moving);
  const position = into ? (edge === 'above' ? siblings.length : 0)
    : siblings.indexOf(target.node) + Number(edge === 'above');
  siblings.splice(position, 0, ...moving.map(unit => unit.node));
  return { doc: flattenPaintLayerTree(doc, roots) };
}
