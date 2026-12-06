import { deletePaintLayerGroup, duplicatePaintLayerGroup } from './src/paint-group-operations.js';
import { buildPaintLayerTree, effectivePaintLayers, flattenPaintLayerTree, groupPaintLayers, patchPaintLayerGroup, reorderPaintLayers, ungroupPaintLayers } from './src/paint-layer-groups.js';
import test from 'node:test';
import assert from 'node:assert/strict';
import { loadPaintLayers } from './src/paint-load.js';
import {
  MAX_LAYERS, HISTORY_LIMIT, LAYER_LIMIT_MESSAGE, LAYER_BLEND_MODES, LAYER_BLEND_MODE_LABELS,
  BACKGROUND_LABELS, TEXTURE_LABELS, GUIDE_LABELS,
  createPaintData, normalizePaintData, normalizeOpacity, normalizeBlendMode, addLayer, deleteLayer, duplicateLayer,
  moveLayer, renameLayer, paintSignature, matchBaseSize, initialPaperForBase, createHistory, pushHistory, undoHistory, redoHistory,
} from './src/paint-document.js';
import {
  PaintBuffer, createBuffers, applyStroke, exportPaint, mergeDown, stampVisible, tintBuffer,
  BASIC_ROUND_BRUSH, countInk, fillPaintRegion, previewComposite, previewRect, restoreRect,
} from './src/paint-engine.js';

test('a new paint document has one layer and normalizes opacity and blend modes', () => {
  const doc = createPaintData();
  assert.equal(doc.layers.length, 1);
  assert.equal(doc.layers[0].id, 'layer-1');
  assert.equal(doc.outputMode, 'transparent');
  assert.equal(doc.paper.width, 1280);
  assert.equal(doc.paper.height, 720);
  assert.equal(normalizeOpacity(140), 100);
  assert.equal(normalizeOpacity(-4), 0);
  assert.equal(normalizeOpacity(40.6), 41);
  for (const mode of LAYER_BLEND_MODES) assert.equal(normalizeBlendMode(mode), mode);
  assert.deepEqual(LAYER_BLEND_MODES.map((mode) => LAYER_BLEND_MODE_LABELS[mode]), ['正常', '正片叠底', '滤色', '添加', '叠加', '柔光', '变暗', '变亮', '差值', '强光']);
  assert.deepEqual(Object.values(BACKGROUND_LABELS), ['透明', '白色', '暖色', '深色']);
  assert.deepEqual(Object.values(TEXTURE_LABELS), ['无', '素描', '水彩']);
  assert.deepEqual(Object.values(GUIDE_LABELS), ['无', '三分法', '网格', '分镜 2×2', '分镜 3×2']);
  assert.equal(normalizeBlendMode('darken'), 'darken');
  assert.equal(normalizeBlendMode('color-dodge'), 'normal');
});

test('layer creation stops at 12 and names the required next step', () => {
  let doc = createPaintData({ paper: { width: 64, height: 64 } });
  for (let index = 1; index < MAX_LAYERS; index += 1) {
    const added = addLayer(doc);
    assert.equal(added.error, undefined);
    doc = added.doc;
  }
  assert.equal(doc.layers.length, 12);
  const blocked = addLayer(doc);
  assert.equal(blocked.error, LAYER_LIMIT_MESSAGE);
  assert.equal(blocked.doc.layers.length, 12);
  const removed = deleteLayer(doc, doc.layers[0].id);
  assert.equal(removed.doc.layers.length, 11);
  const last = deleteLayer(createPaintData());
  assert.match(last.error, /至少保留/);
});

test('duplicate, tint, merge down and stamp visible stay inside the layer cap', () => {
  let doc = createPaintData({ paper: { width: 8, height: 8 } });
  const buffers = createBuffers(doc);
  buffers.get('layer-1').data[3] = 255;
  const copied = duplicateLayer(doc);
  doc = copied.doc;
  buffers.set(doc.activeLayerId, buffers.get(copied.sourceId).clone());
  tintBuffer(buffers.get(doc.activeLayerId), '#3366ff');
  assert.equal(buffers.get(doc.activeLayerId).data[2], 255);
  doc = { ...doc, activeLayerId: doc.layers[1].id };
  const merged = mergeDown(doc, buffers);
  assert.equal(merged.doc.layers.length, 1);
  assert.equal(merged.buffers.get(merged.doc.layers[0].id).data[3] > 0, true);
  const stamped = stampVisible(merged.doc, merged.buffers);
  assert.equal(stamped.doc.layers.length, 2);
  let full = stamped.doc;
  const fullBuffers = stamped.buffers;
  while (full.layers.length < 12) {
    const added = addLayer(full);
    full = added.doc;
    fullBuffers.set(full.activeLayerId, new PaintBuffer(8, 8));
  }
  const blocked = stampVisible(full, fullBuffers);
  assert.equal(blocked.error, LAYER_LIMIT_MESSAGE);
});

test('output modes change the signature and the flattened pixels', () => {
  const doc = createPaintData({ paper: { width: 4, height: 4, background: 'white', texture: 'sketch', textureOpacity: 80, textureInOutput: false, guideGrid: 'thirds' } });
  const buffers = createBuffers(doc);
  const pixel = buffers.get('layer-1');
  pixel.data[0] = 20; pixel.data[1] = 30; pixel.data[2] = 40; pixel.data[3] = 255;
  const transparent = exportPaint({ ...doc, outputMode: 'transparent' }, buffers);
  const composite = exportPaint({ ...doc, outputMode: 'composite' }, buffers);
  const mask = exportPaint({ ...doc, outputMode: 'mask' }, buffers);
  assert.equal(transparent.data[3], 255);
  assert.equal(transparent.data[7], 0);
  assert.equal(composite.data[4], 255);
  assert.equal(composite.data[7], 255);
  assert.deepEqual([mask.data[0], mask.data[1], mask.data[2]], [255, 255, 255]);
  assert.deepEqual([mask.data[4], mask.data[5], mask.data[6]], [0, 0, 0]);
  const guides = exportPaint({ ...doc, outputMode: 'composite', paper: { ...doc.paper, guideGrid: 'none' } }, buffers);
  assert.equal(guides.data[4], composite.data[4]);
  const textured = exportPaint({ ...doc, outputMode: 'composite', paper: { ...doc.paper, textureInOutput: true, guideGrid: 'none' } }, buffers);
  assert.notEqual(textured.data[4], composite.data[4]);
  const base = new PaintBuffer(4, 4, [10, 20, 30, 255]);
  const withBase = exportPaint({ ...doc, outputMode: 'composite' }, buffers, { base });
  assert.notEqual(withBase.data[4], composite.data[4]);
  const signA = paintSignature({ ...doc, assetPath: 'assets/a.png', outputMode: 'transparent' });
  const signB = paintSignature({ ...doc, assetPath: 'assets/a.png', outputMode: 'mask' });
  const signC = paintSignature({ ...doc, assetPath: 'assets/b.png', outputMode: 'transparent' });
  assert.notEqual(signA, signB);
  assert.notEqual(signA, signC);
});

test('history keeps a single dirty rectangle and drops entries past the cap', () => {
  const doc = createPaintData({ paper: { width: 32, height: 32 } });
  const buffers = createBuffers(doc);
  for (let index = 1; index < 12; index += 1) buffers.set(`extra-${index}`, new PaintBuffer(32, 32));
  const history = createHistory(HISTORY_LIMIT);
  const entry = applyStroke(buffers.get('layer-1'), [{ x: 4, y: 4, pressure: 1 }, { x: 6, y: 5, pressure: 1 }], { ...BASIC_ROUND_BRUSH, size: 4, spacing: 50, smoothing: 0 }, '#000000', { layerId: 'layer-1' });
  assert.ok(entry.before.length < 32 * 32 * 4);
  assert.equal(entry.before.length, entry.width * entry.height * 4);
  assert.equal(entry.layerId, 'layer-1');
  pushHistory(history, entry);
  assert.ok(countInk(buffers.get('layer-1')) > 0);
  restoreRect(buffers.get('layer-1'), { ...entry, pixels: entry.before });
  assert.equal(countInk(buffers.get('layer-1')), 0);
  for (let index = 0; index < 45; index += 1) pushHistory(history, { type: 'pixels', serial: index, before: new Uint8ClampedArray(8), after: new Uint8ClampedArray(8) });
  assert.equal(history.undo.length, 40);
  assert.equal(history.undo[0].serial, 5);
  const undone = undoHistory(history);
  assert.equal(undone.serial, 44);
  assert.equal(redoHistory(history).serial, 44);
  assert.equal(undoHistory(createHistory()), null);
});

test('first blank visit matches the base image and caps the long edge at 4096', () => {
  assert.deepEqual(matchBaseSize(8000, 2000), { width: 4096, height: 1024 });
  assert.deepEqual(matchBaseSize(100, 50), { width: 100, height: 64 });
  const fresh = createPaintData();
  assert.deepEqual(initialPaperForBase(fresh, { width: 800, height: 200 }).width, 800);
  assert.equal(initialPaperForBase({ ...fresh, touched: true }, { width: 800, height: 200 }).width, 1280);
});
test('saved layer paths follow their current project and compatible flattened legacy art can reopen', async () => {
  const doc = createPaintData({ paper: { width: 64, height: 64 }, assetPath: 'assets/legacy.png', touched: true });
  const buffer = new PaintBuffer(64, 64, [30, 60, 90, 255]);
  const paths = [];
  const decode = async url => { paths.push(url); return buffer; };
  const layers = await loadPaintLayers(doc, 'new-project', decode);
  assert.equal(layers.get(doc.activeLayerId), buffer);
  doc.layers[0].assetPath = 'assets/layer.png';
  doc.layers[0].url = '/api/projects/old-project/assets/layer.png';
  await loadPaintLayers(doc, 'new-project', decode);
  assert.deepEqual(paths, ['/api/projects/new-project/assets/legacy.png', '/api/projects/new-project/assets/layer.png']);
  doc.layers[0].assetPath = doc.layers[0].url = '';
  doc.outputMode = 'mask';
  await assert.rejects(loadPaintLayers(doc, 'new-project', decode), /缺少可编辑图层/);
});

test('fill settings default off, keep layer identity, and clear a removed reference', () => {
  const fresh = createPaintData();
  assert.deepEqual(fresh.fillSettings, { referenceMode: 'visible', referenceLayerId: '', closeGap: 0 });
  const legacy = normalizePaintData({ layers: [{ id: 'ink', name: '线稿', visible: false }, { id: 'color', name: '上色' }], activeLayerId: 'color' });
  assert.deepEqual(legacy.fillSettings, { referenceMode: 'visible', referenceLayerId: '', closeGap: 0 });
  const set = normalizePaintData({ ...legacy, fillSettings: { referenceMode: 'layer', referenceLayerId: 'ink', closeGap: 3.2 } });
  assert.deepEqual(set.fillSettings, { referenceMode: 'layer', referenceLayerId: 'ink', closeGap: 3 });
  assert.equal(set.activeLayerId, 'color');
  const renamed = renameLayer(set, 'ink', '人物线稿').doc;
  assert.equal(renamed.layers.find((layer) => layer.id === 'ink').name, '人物线稿');
  assert.deepEqual(renamed.fillSettings, set.fillSettings);
  const moved = moveLayer(renamed, 'color', 'down').doc;
  assert.deepEqual(moved.fillSettings, set.fillSettings);
  assert.deepEqual(moved.layers.map((layer) => layer.id), ['color', 'ink']);
  const copied = duplicateLayer(moved, 'ink');
  assert.equal(copied.doc.fillSettings.referenceLayerId, 'ink');
  assert.notEqual(copied.doc.activeLayerId, 'ink');
  assert.equal(copied.sourceId, 'ink');
  const removed = deleteLayer(copied.doc, 'ink');
  assert.deepEqual(removed.doc.fillSettings, { referenceMode: 'visible', referenceLayerId: '', closeGap: 3 });
  assert.equal(deleteLayer(set, 'color').doc.fillSettings.referenceLayerId, 'ink');
  assert.deepEqual(normalizePaintData({ ...set, fillSettings: { referenceMode: 'nope', referenceLayerId: '../x', closeGap: 99 } }).fillSettings, { referenceMode: 'visible', referenceLayerId: '', closeGap: 8 });
  assert.deepEqual(normalizePaintData({ ...set, fillSettings: { referenceMode: 'active', referenceLayerId: 'ink', closeGap: 0 } }).fillSettings, { referenceMode: 'active', referenceLayerId: '', closeGap: 0 });
  const history = createHistory();
  pushHistory(history, { type: 'doc', beforeDoc: copied.doc, afterDoc: removed.doc });
  assert.equal(undoHistory(history).beforeDoc.fillSettings.referenceLayerId, 'ink');
  const upperId = addLayer(createPaintData({ paper: { width: 8, height: 8 }, fillSettings: { referenceMode: 'layer', referenceLayerId: 'layer-1', closeGap: 2 } })).doc.layers.at(-1).id;
  const withUpper = normalizePaintData({ ...addLayer(createPaintData({ paper: { width: 8, height: 8 } })).doc, activeLayerId: upperId, fillSettings: { referenceMode: 'layer', referenceLayerId: upperId, closeGap: 2 } });
  const mergedAway = normalizePaintData(mergeDown(withUpper, createBuffers(withUpper)).doc);
  assert.equal(mergedAway.layers.some((layer) => layer.id === upperId), false);
  assert.deepEqual(mergedAway.fillSettings, { referenceMode: 'visible', referenceLayerId: '', closeGap: 2 });
  const withLower = normalizePaintData({ ...withUpper, fillSettings: { referenceMode: 'layer', referenceLayerId: 'layer-1', closeGap: 4 } });
  assert.deepEqual(normalizePaintData(mergeDown(withLower, createBuffers(withLower)).doc).fillSettings, { referenceMode: 'layer', referenceLayerId: 'layer-1', closeGap: 4 });
  assert.equal(paintSignature(set), paintSignature({ ...set, fillSettings: { referenceMode: 'active', referenceLayerId: '', closeGap: 8 } }));
});


test('groups retain child order, stay intact when dragged together, and ungroup without reordering', () => {
  const doc = normalizePaintData({
    layers: ['a', 'b', 'c', 'd', 'e'].map(id => ({ id })),
    activeLayerId: 'd',
  });
  const first = groupPaintLayers(doc, ['b', 'd']).doc;
  const group = first.layerGroups[0];
  assert.deepEqual(group.layerIds, ['b', 'd']);
  assert.deepEqual(first.layers.map(layer => layer.id), ['a', 'c', 'b', 'd', 'e']);
  const moved = reorderPaintLayers(first, ['e', 'd', 'b'], { targetId: 'a', edge: 'below' }).doc;
  assert.deepEqual(moved.layers.map(layer => layer.id), ['b', 'd', 'e', 'a', 'c']);
  assert.deepEqual(moved.layerGroups, [group]);
  const ungrouped = ungroupPaintLayers(moved, ['b']).doc;
  assert.equal(ungrouped.layers, moved.layers);
  assert.deepEqual(ungrouped.layerGroups, []);
});

test('expanded groups can accept loose layers and remove moved children without affecting other members', () => {
  const doc = normalizePaintData({
    layers: ['a', 'b', 'c', 'd', 'e'].map(id => ({ id })),
    layerGroups: [{ id: 'group-1', name: '线稿', layerIds: ['b', 'c', 'd'] }],
  });
  const inserted = reorderPaintLayers(doc, ['a'], { targetId: 'c', edge: 'above', inside: true }).doc;
  assert.deepEqual(inserted.layerGroups[0].layerIds, ['b', 'c', 'a', 'd']);
  const removed = reorderPaintLayers(inserted, ['c', 'd'], { targetId: 'e', edge: 'above' }).doc;
  assert.deepEqual(removed.layers.map(layer => layer.id), ['b', 'a', 'e', 'c', 'd']);
  assert.deepEqual(removed.layerGroups[0].layerIds, ['b', 'a']);
  const copied = duplicateLayer(removed, 'b').doc;
  assert.deepEqual(copied.layerGroups[0].layerIds, ['b', copied.activeLayerId, 'a']);
  assert.deepEqual(deleteLayer(copied, copied.activeLayerId).doc.layerGroups, removed.layerGroups);
});


test('group hide preserves child flags, affects preview/export/signature, and lock protects all children', () => {
  const doc = normalizePaintData({
    paper: { width: 64, height: 64 },
    layers: [{ id: 'base' }, { id: 'a' }, { id: 'b', visible: false }],
    layerGroups: [{ id: 'group-1', name: '服装', layerIds: ['a', 'b'] }],
    activeLayerId: 'a',
  });
  const buffers = createBuffers(doc);
  buffers.get('a').data.set([255, 0, 0, 255]);
  assert.deepEqual(Array.from(previewComposite(doc, buffers).data.slice(0, 4)), [255, 0, 0, 255]);
  const hidden = patchPaintLayerGroup(doc, 'group-1', { visible: false, locked: true, name: '线稿' }).doc;
  assert.equal(hidden.layers, doc.layers);
  assert.deepEqual(effectivePaintLayers(hidden).map(layer => layer.visible), [true, false, false]);
  assert.deepEqual(Array.from(previewComposite(hidden, buffers).data.slice(0, 4)), [0, 0, 0, 0]);
  assert.deepEqual(Array.from(previewRect(hidden, buffers, { x: 0, y: 0, width: 1, height: 1 }).pixels), [0, 0, 0, 0]);
  assert.deepEqual(Array.from(exportPaint(hidden, buffers).data.slice(0, 4)), [0, 0, 0, 0]);
  assert.notEqual(paintSignature(hidden), paintSignature(doc));
  assert.equal(deleteLayer(hidden, 'a').doc, hidden);
  assert.equal(duplicateLayer(hidden, 'a').doc, hidden);
  assert.equal(ungroupPaintLayers(hidden, ['a']).doc, hidden);
  assert.equal(reorderPaintLayers(hidden, ['a'], { targetId: 'base', edge: 'above' }).doc, hidden);
  assert.equal(reorderPaintLayers(hidden, ['base'], { targetId: 'group-1', edge: 'above', inside: true }).doc, hidden);
  const shown = patchPaintLayerGroup(hidden, 'group-1', { visible: true }).doc;
  assert.equal(paintSignature(shown), paintSignature(doc));
  assert.equal(fillPaintRegion(shown, buffers, 'a', 0, 0, '#0000ff'), null);
  assert.deepEqual(Array.from(buffers.get('a').data.slice(0, 4)), [255, 0, 0, 255]);
  assert.deepEqual(effectivePaintLayers(shown).map(layer => layer.visible), [true, true, false]);
});

test('dragging all selected children to another group differs from moving a folder row', () => {
  const doc = normalizePaintData({
    layers: ['a', 'b', 'c', 'd'].map(id => ({ id })),
    layerGroups: [
      { id: 'group-1', name: '发丝', layerIds: ['a', 'b'] },
      { id: 'group-2', name: '衣褶', layerIds: ['c', 'd'] },
    ],
  });
  const joined = reorderPaintLayers(doc, ['a', 'b'], { targetId: 'group-2', edge: 'above', inside: true, wholeGroupIds: [] }).doc;
  assert.deepEqual(joined.layers.map(layer => layer.id), ['c', 'd', 'a', 'b']);
  assert.deepEqual(joined.layerGroups.map(group => group.layerIds), [['c', 'd', 'a', 'b']]);
  const folder = reorderPaintLayers(doc, ['a', 'b'], { targetId: 'group-2', edge: 'above', inside: true, wholeGroupIds: ['group-1'] }).doc;
  assert.deepEqual(folder.layerGroups.map(group => group.id), ['group-2', 'group-1']);
  assert.equal(folder.layerGroups[1].parentId, 'group-2');
  assert.deepEqual(folder.layerGroups[0].layerIds, ['c', 'd', 'a', 'b']);
});


test('whole-group duplication makes an independent sibling and keeps layer settings and order', () => {
  const doc = normalizePaintData({
    layers: [
      { id: 'paper' },
      { id: 'base', name: '底色', blendMode: 'multiply', opacity: 62, assetPath: 'assets/base.png', url: '/base' },
      { id: 'shine', name: '高光', blendMode: 'screen', visible: false, alphaLock: true, clippingMask: true },
      { id: 'top' },
    ],
    layerGroups: [{ id: 'costume', name: '衣褶', layerIds: ['base', 'shine'], visible: false }],
    activeLayerId: 'base',
    fillSettings: { referenceMode: 'layer', referenceLayerId: 'base', closeGap: 3 },
  });
  const duplicate = duplicatePaintLayerGroup(doc, 'costume');
  const ids = duplicate.copies.map(copy => copy.layerId);
  assert.equal(new Set([...doc.layers.map(layer => layer.id), 'costume', duplicate.groupId, ...ids]).size, 8);
  assert.deepEqual(duplicate.copies.map(copy => copy.sourceId), ['base', 'shine']);
  assert.deepEqual(duplicate.doc.layers.map(layer => layer.id), ['paper', 'base', 'shine', ...ids, 'top']);
  assert.deepEqual(duplicate.doc.layerGroups[1], { id: duplicate.groupId, name: '衣褶 副本', layerIds: ids, visible: false });
  assert.equal(duplicate.doc.activeLayerId, ids[0]);
  assert.deepEqual(duplicate.doc.fillSettings, doc.fillSettings);
  for (let index = 0; index < ids.length; index++) {
    assert.deepEqual(duplicate.doc.layers[3 + index], { ...doc.layers[1 + index], id: ids[index], assetPath: '', url: '' });
  }
});

test('whole-group deletion removes the reference, respects locked groups and keeps one layer', () => {
  const doc = normalizePaintData({
    layers: ['a', 'b', 'c', 'd'].map(id => ({ id })),
    activeLayerId: 'c',
    layerGroups: [{ id: 'costume', name: '服装', layerIds: ['b', 'c'] }],
    fillSettings: { referenceMode: 'layer', referenceLayerId: 'c', closeGap: 2 },
  });
  const removed = deletePaintLayerGroup(doc, 'costume');
  assert.deepEqual(removed.removedIds, ['b', 'c']);
  assert.deepEqual(removed.doc.layers.map(layer => layer.id), ['a','d']);
  assert.equal(removed.doc.activeLayerId, 'a');
  assert.deepEqual(removed.doc.fillSettings, { referenceMode: 'visible', referenceLayerId: '', closeGap: 2 });
  const locked = patchPaintLayerGroup(doc, 'costume', { locked: true }).doc;
  assert.ok(deletePaintLayerGroup(locked, 'costume').error);
  assert.ok(duplicatePaintLayerGroup(locked, 'costume').error);
  const last = normalizePaintData({
    layers: doc.layers,
    layerGroups: [{ ...doc.layerGroups[0], layerIds: ['a', 'b', 'c', 'd'] }],
  });
  assert.ok(deletePaintLayerGroup(last, 'costume').error);
  const full = normalizePaintData({
    ...doc,
    layers: [...doc.layers, ...Array.from({ length: 7 }, (_, index) => ({ id: 'extra-' + index }))],
  });
  assert.equal(duplicatePaintLayerGroup(full, 'costume').error, LAYER_LIMIT_MESSAGE);
  assert.equal(full.layers.length, 11);
});


test('nested folder operations preserve range order, lift children and reject cycles and locks', () => {
  const doc = normalizePaintData({
    layers: ['a', 'b', 'c', 'd', 'e'].map(id => ({ id })),
    layerGroups: [
      { id: 'outer', name: '服装', layerIds: ['a','b','c'] },
      { id: 'inner', name: '衣褶', parentId: 'outer', layerIds: ['a','b'] },
      { id: 'detail', name: '配饰', layerIds: ['d'] },
    ],
  });
  assert.equal(flattenPaintLayerTree(doc, buildPaintLayerTree(doc)), doc);
  const deep = groupPaintLayers(doc, ['a','b']).doc;
  const newGroup = deep.layerGroups.find(group => group.id.startsWith('group-'));
  assert.equal(newGroup.parentId, 'inner');
  const joined = reorderPaintLayers(deep, ['d'], { targetId: 'inner', edge: 'above', inside: true, wholeGroupIds: ['detail'] }).doc;
  assert.equal(joined.layerGroups.find(item => item.id === 'detail').parentId, 'inner');
  assert.deepEqual(joined.layers.map(layer => layer.id), ['a','b','d','c','e']);
  assert.equal(reorderPaintLayers(joined, ['a','b','d','c'], { targetId: newGroup.id, edge: 'above', inside: true, wholeGroupIds: ['outer'] }).doc, joined);
  const lifted = ungroupPaintLayers(joined, ['a','b','d'], { groupIds: ['inner'] }).doc;
  assert.equal(lifted.layerGroups.find(item => item.id === newGroup.id).parentId, 'outer');
  assert.equal(lifted.layerGroups.find(item => item.id === 'detail').parentId, 'outer');
  assert.deepEqual(lifted.layers, joined.layers);
  const locked = patchPaintLayerGroup(joined, 'outer', { locked: true }).doc;
  assert.ok(reorderPaintLayers(locked, ['e'], { targetId: 'inner', edge: 'above', inside: true }).error);
  assert.ok(reorderPaintLayers(locked, ['d'], { targetId: 'e', edge: 'above', wholeGroupIds: ['detail'] }).error);
});

test('duplicate and delete operate on a whole subtree and preserve other branches', () => {
  const doc = normalizePaintData({
    layers: ['a','b','c','d'].map(id => ({id})),
    layerGroups: [
      { id: 'outer', name: '服装', layerIds: ['a','b','c'] },
      { id: 'inner', name: '衣褶', parentId: 'outer', layerIds: ['a','b'] },
      { id: 'deep', name: '高光', parentId: 'inner', layerIds: ['b'], visible: false },
    ],
  });
  const copied = duplicatePaintLayerGroup(doc, 'inner');
  const group = copied.doc.layerGroups.find(item => item.id === copied.groupId);
  const child = copied.doc.layerGroups.find(item => item.parentId === group.id);
  assert.equal(group.parentId, 'outer');
  assert.equal(child.name, '高光');
  assert.equal(child.visible, false);
  assert.deepEqual(child.layerIds, [copied.copies[1].layerId]);
  const deleted = deletePaintLayerGroup(copied.doc, copied.groupId);
  assert.deepEqual(deleted.doc.layerGroups, doc.layerGroups);
  assert.deepEqual(deleted.doc.layers, doc.layers);
});


test('nested group opacity applies once after child blending and matches the dirty-rect preview', () => {
  const doc = normalizePaintData({
    paper: { width: 64, height: 64, background: 'transparent' },
    layers: ['background', 'red', 'green', 'blue'].map(id => ({ id })),
    layerGroups: [
      { id: 'outer', name: '父组', layerIds: ['red', 'green', 'blue'], blendMode: 'multiply', opacity: 50 },
      { id: 'inner', name: '子组', layerIds: ['green', 'blue'], parentId: 'outer', blendMode: 'screen', opacity: 50 },
    ],
  });
  const buffers = createBuffers(doc);
  buffers.get('background').data.set([120, 160, 200, 255]);
  buffers.get('red').data.set([180, 60, 90, 255]);
  buffers.get('green').data.set([40, 200, 100, 255, 40, 200, 100, 255]);
  buffers.get('blue').data.set([60, 100, 240, 255, 60, 100, 240, 255]);
  const flattened = exportPaint(doc, buffers);
  assert.deepEqual(Array.from(flattened.data.slice(0, 8)), [104, 111, 166, 255, 60, 100, 240, 64]);
  assert.deepEqual(previewRect(doc, buffers, { x: 0, y: 0, width: 2, height: 1 }).pixels, flattened.data.slice(0, 8));
  assert.deepEqual(previewComposite(doc, buffers).data, flattened.data);
  const hidden = patchPaintLayerGroup(doc, 'outer', { opacity: 0 }).doc;
  assert.deepEqual(Array.from(exportPaint(hidden, buffers).data.slice(0, 8)), [120, 160, 200, 255, 0, 0, 0, 0]);
  assert.notEqual(paintSignature(doc), paintSignature(hidden));
  assert.equal(stampVisible(doc, buffers).buffers.size, 5);
  const stamp = stampVisible(doc, buffers);
  assert.deepEqual(stamp.buffers.get(stamp.doc.activeLayerId).data, flattened.data);
});

test('pass-through preserves the external backdrop and differs from Normal group isolation', () => {
  const doc = normalizePaintData({
    paper: { width: 64, height: 64, background: 'transparent' },
    layers: [{ id: 'background' }, { id: 'multiply', blendMode: 'multiply' }],
    layerGroups: [{ id: 'g', name: '组', layerIds: ['multiply'] }],
  });
  const buffers = createBuffers(doc);
  buffers.get('background').data.set([100, 150, 200, 255]);
  buffers.get('multiply').data.set([200, 100, 50, 255]);
  const rgb = value => Array.from(exportPaint(value, buffers).data.slice(0, 4));
  assert.deepEqual(rgb(doc), [78, 59, 39, 255]);
  assert.deepEqual(rgb(patchPaintLayerGroup(doc, 'g', { blendMode: 'normal' }).doc), [200, 100, 50, 255]);
  assert.deepEqual(rgb(patchPaintLayerGroup(doc, 'g', { opacity: 50 }).doc), [89, 105, 120, 255]);
  const defaults = patchPaintLayerGroup(doc, 'g', { opacity: 100, blendMode: 'passthrough' }).doc;
  assert.equal(defaults, doc);
  assert.equal(paintSignature(defaults), paintSignature({ ...doc, layerGroups: [] }));
});
