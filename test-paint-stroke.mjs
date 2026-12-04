import assert from 'node:assert/strict';
import test from 'node:test';
import { PaintBuffer, applyStroke, resizeStamp, clampStampMaxEdge, createStrokeSession, strokeTo, finishStroke, BASIC_ROUND_BRUSH, brushStamp, brushStampCacheSize, clearBrushStampCache, previewRect, previewFitCacheStats, resetPreviewFitCache, restoreRect, createBuffers, applyTexture } from './src/paint-engine.js';
import { createPaintData, addLayer, createHistory, pushHistory, undoHistory, structurePatch } from './src/paint-document.js';
import { mergeDown, stampVisible, exportPaint, previewComposite } from './src/paint-engine.js';
import { BRUSH_CATEGORIES, BUILTIN_BRUSHES, brushState, IMPORT_BRUSH_PARAMS } from './src/paint-brushes.js';
import { rectSelection, moveSelectionPixels, fillColor } from './src/paint-engine.js';
import { fillPaintRegion, floodFill } from './src/paint-engine.js';

test('bucket expansion under a one-pixel outline stops at its far edge', () => {
  const reference = new PaintBuffer(9, 4, '#ffffff');
  for (let y = 0; y < 4; y++) reference.data.set([0, 0, 0, 255], (y * 9 + 4) * 4);
  const color = new PaintBuffer(9, 4);
  floodFill(color, 2, 2, '#118844', { reference, expand: 3 });
  assert.equal(color.data[(2 * 9 + 4) * 4 + 3], 255);
  assert.equal(color.data[(2 * 9 + 5) * 4 + 3], 0);
  for (let y = 0; y < 4; y++) reference.data.set([248, 248, 248, 255], (y * 9 + 4) * 4);
  color.clear([0, 0, 0, 0]);
  floodFill(color, 2, 2, '#118844', { reference, tolerance: 0, expand: 3 });
  assert.equal(color.data[(2 * 9 + 4) * 4 + 3], 255);
  assert.equal(color.data[(2 * 9 + 5) * 4 + 3], 0);
});

test('moving transparent selected pixels preserves destination paint and undo restores the layer', () => {
  const layer = new PaintBuffer(8, 1);
  layer.data.set([180, 0, 0, 255], 0);
  layer.data.set([0, 0, 160, 255], 4 * 4);
  const original = layer.data.slice();
  const { entry } = moveSelectionPixels(layer, rectSelection(8, 1, 0, 0, 2, 0), 3, 0);
  assert.deepEqual([...layer.data.slice(12, 20)], [180, 0, 0, 255, 0, 0, 160, 255]);
  restoreRect(layer, { ...entry, pixels: entry.before });
  assert.deepEqual(layer.data, original);
});

test('solid fill respects a feathered selection and alpha lock', () => {
  const layer = new PaintBuffer(2, 1);
  const mask = rectSelection(2, 1, 0, 0, 1, 0);
  mask.data.set([128, 0]);
  fillColor(layer, '#ff0000', mask);
  assert.deepEqual([...layer.data], [255, 0, 0, 128, 0, 0, 0, 0]);
  fillColor(layer, '#0000ff', mask, true);
  assert.deepEqual([...layer.data], [127, 0, 128, 128, 0, 0, 0, 0]);
});

test('moving the smudge brush carries the original pigment and honors alpha lock', () => {
  for (const alphaLock of [true, false]) {
    const layer = new PaintBuffer(32, 8);
    for (let y = 0; y < 8; y++) for (let x = 0; x < 14; x++) layer.data.set([200, 25, 60, 255], (y * 32 + x) * 4);
    const start = layer.data.slice();
    const brush = { ...BASIC_ROUND_BRUSH, size: 8, flow: 80, pressureSize: false, smoothing: 0 };
    const session = createStrokeSession(layer, brush, '#000000', { smudge: true, alphaLock });
    strokeTo(session, { x: 9, y: 4, pressure: 1 });
    strokeTo(session, { x: 20, y: 4, pressure: 1 });
    const entry = finishStroke(session);
    const offset = (4 * 32 + 16) * 4;
    if (alphaLock) assert.equal(layer.data[offset + 3], 0);
    else { assert.ok(layer.data[offset + 3] > 0); assert.ok(layer.data[offset] > 150); }
    restoreRect(layer, { ...entry, pixels: entry.before });
    assert.deepEqual(layer.data, start);
  }
});

test('small stamps scale up to the requested diameter', () => {
  const tip = { width: 8, height: 8, alpha: new Uint8Array(64).fill(255) };
  const grown = resizeStamp(tip, 120);
  assert.equal(Math.max(grown.width, grown.height), 120);
  const pencil = resizeStamp({ width: 24, height: 24, alpha: new Uint8Array(24 * 24).fill(200) }, 120);
  assert.equal(Math.max(pencil.width, pencil.height), 120);
  assert.equal(Math.max(clampStampMaxEdge(grown, 512).width, clampStampMaxEdge(grown, 512).height), 120);
  const buffer = new PaintBuffer(400, 400);
  applyStroke(buffer, [{ x: 200, y: 200, pressure: 1, pointerType: 'mouse' }], {
    ...BASIC_ROUND_BRUSH, size: 120, spacing: 100, smoothing: 0, pressureSize: false, stamp: tip,
  }, '#111111');
  assert.ok(buffer.data[(200 * 400 + 250) * 4 + 3] > 0, 'a 120px stamp missed a pixel 50px from the center');
  assert.equal(buffer.data[(200 * 400 + 290) * 4 + 3], 0, 'a 120px stamp painted 90px away');
});

test('a long stroke on a 2K sheet stays incremental', () => {
  const buffer = new PaintBuffer(2048, 1152);
  const stamp = { width: 8, height: 8, alpha: new Uint8Array(64).fill(255) };
  const session = createStrokeSession(buffer, { ...BASIC_ROUND_BRUSH, size: 24, spacing: 12, smoothing: 0, pressureSize: false, stamp }, '#111111', { layerId: 'layer-1' });
  const started = performance.now();
  let largest = 0;
  for (let index = 0; index < 120; index += 1) {
    const dirty = strokeTo(session, { x: 30 + index * 12, y: 420, pressure: 0.8, pointerType: 'pen' });
    largest = Math.max(largest, dirty?.width || 0, dirty?.height || 0);
  }
  const elapsed = performance.now() - started;
  const entry = finishStroke(session);
  assert.ok(elapsed < 1200, `incremental stroke took ${elapsed}ms`);
  assert.ok(largest < 500, `segment dirty edge was ${largest}`);
  assert.ok(entry.width < 2048 && entry.height < 1152);
  assert.equal(buffer.data[(10 * 2048 + 10) * 4 + 3], 0);
  assert.ok(buffer.data[(420 * 2048 + 80) * 4 + 3] > 0);
});

test('a stroke captures only the tiles it touches and restores the undo rectangle', () => {
  const buffer = new PaintBuffer(512, 512);
  buffer.data[0] = 7;
  const session = createStrokeSession(buffer, { ...BASIC_ROUND_BRUSH, id: 'snap', size: 6, spacing: 40, smoothing: 0, pressureSize: false }, '#ff0000', { layerId: 'layer-1' });
  assert.equal(session.historyTiles.size, 0);
  strokeTo(session, { x: 8, y: 8, pressure: 1, pointerType: 'pen' });
  const tile = [...session.historyTiles.values()][0];
  assert.equal(tile.pixels.byteLength, 64 * 64 * 4);
  assert.equal(tile.pixels[0], 7);
  strokeTo(session, { x: 30, y: 12, pressure: 0.4, pointerType: 'pen' });
  assert.equal(session.historyTiles.size, 1);
  assert.equal([...session.historyTiles.values()][0], tile);
  assert.ok(session.dirty.width > 6 && session.dirty.height > 6);
  const entry = finishStroke(session);
  assert.equal(session.historyTiles, null);
  assert.equal(finishStroke(session), null);
  assert.equal(entry.before.length, entry.width * entry.height * 4);
  assert.equal(entry.after.length, entry.before.length);
  let painted = false;
  for (let index = 3; index < entry.after.length; index += 4) {
    if (entry.after[index] === 0) continue;
    assert.equal(entry.before[index], 0);
    painted = true;
    break;
  }
  assert.equal(painted, true);
  restoreRect(buffer, { x: entry.x, y: entry.y, width: entry.width, height: entry.height, pixels: entry.before });
  assert.equal(buffer.data[(8 * buffer.width + 8) * 4 + 3], 0);
  assert.equal(buffer.data[0], 7);
});

test('brush stamps stay in a 64-entry cache', () => {
  clearBrushStampCache();
  const brush = { id: 'cache-round', kind: 'round', hardness: 80 };
  const first = brushStamp(brush, 1);
  const again = brushStamp(brush, 1.2);
  assert.equal(again, first);
  assert.equal(brushStamp({ ...brush, hardness: 10 }, 1), brushStamp({ ...brush, hardness: 10 }, 1));
  assert.notEqual(brushStamp({ ...brush, hardness: 10 }, 1), first);
  const pixel = brushStamp({ id: 'cache-round', kind: 'pixel', hardness: 80 }, 1);
  assert.notEqual(pixel, first);
  for (let diameter = 2; diameter <= 65; diameter += 1) brushStamp(brush, diameter);
  assert.equal(brushStampCacheSize(), 64);
  const rebuilt = brushStamp(brush, 1);
  assert.notEqual(rebuilt, first);
  assert.equal(brushStamp(brush, 1), rebuilt);
});

test('previewRect fits a reference image once per base and paper size', () => {
  resetPreviewFitCache();
  const doc = createPaintData({ paper: { width: 8, height: 6, background: 'white' }, baseOverlay: { visible: true, opacity: 100, position: 'below' } });
  const buffers = createBuffers(doc);
  const base = new PaintBuffer(2, 2, [20, 30, 40, 255]);
  const first = previewRect(doc, buffers, { x: 0, y: 0, width: 4, height: 3 }, { base });
  const second = previewRect(doc, buffers, { x: 1, y: 1, width: 2, height: 2 }, { base });
  assert.equal(first.pixels.length, 4 * 3 * 4);
  assert.equal(second.pixels.length, 2 * 2 * 4);
  assert.deepEqual(previewFitCacheStats(), { hits: 1, misses: 1 });
  previewRect({ ...doc, paper: { ...doc.paper, width: 10, height: 6 } }, buffers, { x: 0, y: 0, width: 2, height: 2 }, { base });
  assert.equal(previewFitCacheStats().misses, 2);
});

test('common drawing brushes default to a short smoothing range', () => {
  assert.ok(BASIC_ROUND_BRUSH.smoothing >= 8 && BASIC_ROUND_BRUSH.smoothing <= 12, BASIC_ROUND_BRUSH.smoothing);
  const hard = BUILTIN_BRUSHES.find((brush) => brush.id === 'builtin-hard-round');
  assert.ok(hard.params.smoothing >= 8 && hard.params.smoothing <= 12, hard.params.smoothing);
  assert.ok(IMPORT_BRUSH_PARAMS.smoothing >= 8 && IMPORT_BRUSH_PARAMS.smoothing <= 12);
});

test('new brush presets have distinct raster tips and respond to pressure', () => {
  const ids = ['flex-ink', 'twin-line', 'broken-chalk', 'bristle-dry', 'speckle-spray'];
  const categories = new Set(BRUSH_CATEGORIES.map(([category]) => category));
  const builtinIds = BUILTIN_BRUSHES.map(({ id }) => id);
  assert.equal(new Set(builtinIds).size, builtinIds.length);
  const masks = new Set();
  const coverage = (preset, pressure) => {
    const layer = new PaintBuffer(256, 96);
    const points = [{ x: 35, y: 49, pressure }, { x: 119, y: 45, pressure }, { x: 218, y: 47, pressure }];
    applyStroke(layer, points, { ...brushState(preset), size: 42 }, '#1a4e72');
    let alpha = 0;
    for (let i = 3; i < layer.data.length; i += 4) alpha += layer.data[i];
    return alpha;
  };
  for (const id of ids) {
    const preset = BUILTIN_BRUSHES.find((entry) => entry.id === 'builtin-' + id);
    assert.ok(preset?.usage && categories.has(preset.category), id);
    assert.ok(preset.stamp.width * preset.stamp.height <= 4096, id);
    masks.add(Buffer.from(preset.stamp.alpha).toString('base64'));
    const light = coverage(preset, 0.22);
    const firm = coverage(preset, 0.9);
    assert.ok(light > 0 && firm > light * 1.2, `${id}: ${light} vs ${firm}`);
  }
  assert.equal(masks.size, ids.length);
});

test('merge and stamp history restores the previous layers', () => {
  const doc = createPaintData({ paper: { width: 64, height: 64 } });
  const added = addLayer(doc);
  const buffers = new Map([
    [doc.layers[0].id, new PaintBuffer(64, 64, [0, 0, 255, 255])],
    [added.doc.activeLayerId, new PaintBuffer(64, 64, [255, 0, 0, 128])],
  ]);
  const merged = mergeDown({ ...added.doc, activeLayerId: added.doc.layers.at(-1).id }, buffers);
  assert.equal(merged.error, undefined);
  const history = createHistory();
  const patch = structurePatch(buffers, merged.buffers);
  const beforeBuffers = new Map([...patch.keys()].map((id) => [id, buffers.get(id)?.clone() || null]));
  pushHistory(history, { type: 'doc', beforeDoc: added.doc, afterDoc: merged.doc, bufferPatch: patch, beforeBuffers });
  const undone = undoHistory(history);
  assert.equal(undone.beforeDoc.layers.length, added.doc.layers.length);
  assert.ok(undone.beforeBuffers.get(added.doc.activeLayerId));
  const stamped = stampVisible(doc, new Map([[doc.layers[0].id, new PaintBuffer(64, 64, [1, 2, 3, 255])]]));
  const stampHistory = createHistory();
  pushHistory(stampHistory, { type: 'doc', beforeDoc: doc, afterDoc: stamped.doc, bufferPatch: structurePatch(new Map([[doc.layers[0].id, new PaintBuffer(64, 64)]]), stamped.buffers), beforeBuffers: new Map() });
  assert.equal(undoHistory(stampHistory).beforeDoc.layers.length, 1);
});

test('strokeTo unions every dab in one long move and does not reuse the previous dirty rect', () => {
  const buffer = new PaintBuffer(420, 80);
  const session = createStrokeSession(buffer, {
    ...BASIC_ROUND_BRUSH, size: 8, spacing: 25, smoothing: 0, pressureSize: false,
  }, '#111111', { layerId: 'layer-1' });
  const first = strokeTo(session, { x: 16, y: 40, pressure: 1, pointerType: 'pen' });
  assert.ok(first?.width > 0 && first?.height > 0, 'the first sample did not return a dirty rect');
  const dirty = strokeTo(session, { x: 216, y: 40, pressure: 1, pointerType: 'pen' });
  assert.ok(dirty, 'a move that crosses several spacing steps returned no dirty rect');
  assert.ok(dirty.x <= 20, `dirty rect started at ${dirty.x}, so dabs before the last one were dropped`);
  assert.ok(dirty.x + dirty.width >= 210, `dirty rect ended at ${dirty.x + dirty.width}`);
  assert.ok(dirty.width > 80, `dirty width ${dirty.width} only covered the last dab`);
  const alphaAt = (x, y) => buffer.data[(y * buffer.width + x) * 4 + 3];
  assert.ok(alphaAt(18, 40) > 0, 'ink is missing on an early dab of the same move');
  assert.ok(alphaAt(210, 40) > 0, 'ink is missing on a late dab of the same move');
  assert.ok(dirty.x <= 18 && dirty.x + dirty.width > 210);
  const skipped = strokeTo(session, { x: 216.4, y: 40, pressure: 1, pointerType: 'pen' });
  assert.equal(skipped, null);
  assert.equal(session.lastDirty, null);
});

test('previewRect keeps blend, opacity, clip, paper, guides and mask colors', () => {
  const doc = {
    paper: { width: 4, height: 4, background: 'white', texture: 'none', textureOpacity: 0, guideGrid: 'none' },
    layers: [
      { id: 'base', visible: true, opacity: 100, blendMode: 'normal', clippingMask: false },
      { id: 'ink', visible: true, opacity: 50, blendMode: 'normal', clippingMask: false },
      { id: 'hidden', visible: false, opacity: 100, blendMode: 'normal', clippingMask: false },
    ],
    outputMode: 'composite',
    baseOverlay: { visible: false, opacity: 100, position: 'below' },
  };
  const base = new PaintBuffer(4, 4);
  const ink = new PaintBuffer(4, 4);
  const hidden = new PaintBuffer(4, 4, [0, 0, 255, 255]);
  const paint = (buffer, x, y, color) => {
    const offset = (y * buffer.width + x) * 4;
    buffer.data.set(color, offset);
  };
  paint(base, 0, 0, [255, 255, 255, 255]);
  paint(base, 1, 0, [0, 0, 0, 0]);
  paint(ink, 0, 0, [255, 0, 0, 255]);
  paint(ink, 2, 0, [255, 0, 0, 255]);
  const buffers = new Map([['base', base], ['ink', ink], ['hidden', hidden]]);
  const normal = previewRect({ ...doc, layers: [doc.layers[1]] }, buffers, { x: 2, y: 0, width: 1, height: 1 });
  // Layer opacity first produces alpha 128 in the isolated 8-bit layer stack.
  assert.deepEqual(Array.from(normal.pixels), [255, 127, 127, 255]);
  const multiplied = previewRect({
    ...doc,
    layers: [{ ...doc.layers[1], opacity: 100, blendMode: 'multiply' }],
  }, buffers, { x: 2, y: 0, width: 1, height: 1 });
  assert.deepEqual(Array.from(multiplied.pixels), [255, 0, 0, 255]);
  const clipped = previewRect({
    ...doc,
    layers: [
      doc.layers[0],
      { ...doc.layers[1], opacity: 100, clippingMask: true },
    ],
  }, buffers, { x: 0, y: 0, width: 2, height: 1 });
  assert.deepEqual(Array.from(clipped.pixels.subarray(0, 4)), [255, 0, 0, 255]);
  assert.deepEqual(Array.from(clipped.pixels.subarray(4, 8)), [255, 255, 255, 255]);
  const covered = previewRect(doc, buffers, { x: 2, y: 0, width: 1, height: 1 });
  assert.deepEqual(Array.from(covered.pixels), [255, 127, 127, 255]);

  const texturedDoc = {
    ...doc,
    layers: [],
    paper: { ...doc.paper, texture: 'sketch', textureOpacity: 40 },
  };
  const paper = new PaintBuffer(4, 4, [255, 255, 255, 255]);
  applyTexture(paper, 'sketch', 40);
  const textured = previewRect(texturedDoc, new Map(), { x: 0, y: 0, width: 4, height: 4 });
  assert.deepEqual(Array.from(textured.pixels), Array.from(paper.data));

  const guided = previewRect({
    ...doc,
    layers: [],
    paper: { ...doc.paper, width: 6, height: 6, guideGrid: 'thirds' },
  }, new Map(), { x: 0, y: 0, width: 6, height: 6 }, { guides: true });
  assert.deepEqual(Array.from(guided.pixels.subarray((0 * 6 + 2) * 4, (0 * 6 + 2) * 4 + 4)), [230, 210, 140, 180]);
  assert.deepEqual(Array.from(guided.pixels.subarray(0, 4)), [255, 255, 255, 255]);

  const maskBuffer = new PaintBuffer(4, 4);
  paint(maskBuffer, 0, 0, [0, 0, 0, 255]);
  const mask = previewRect({
    ...doc,
    layers: [{ id: 'ink', visible: true, opacity: 100, blendMode: 'normal', clippingMask: false }],
    outputMode: 'mask',
    maskOverlayColor: 'rgba(255,48,56,0.5)',
  }, new Map([['ink', maskBuffer]]), { x: 0, y: 0, width: 1, height: 1 });
  assert.deepEqual(Array.from(mask.pixels), [255, 203, 205, 255]);
  const clear = previewRect({
    ...doc,
    layers: [{ id: 'ink', visible: true, opacity: 100, blendMode: 'normal', clippingMask: false }],
    outputMode: 'mask',
    maskOverlayColor: 'rgba(255,48,56,0.5)',
  }, new Map([['ink', maskBuffer]]), { x: 2, y: 2, width: 1, height: 1 });
  assert.deepEqual(Array.from(clear.pixels), [255, 255, 255, 255]);
});

test('a colored layer survives transparent export and the isolated screen blend on white', () => {
  const doc = createPaintData({ paper: { width: 64, height: 64, background: 'white' } });
  const layer = doc.layers[0];
  layer.blendMode = 'screen';
  const buffers = createBuffers(doc);
  const pixel = [88, 142, 179, 255];
  buffers.get(layer.id).data.set(pixel);
  assert.deepEqual([...exportPaint(doc, buffers).data.slice(0, 4)], pixel);
  assert.deepEqual([...previewRect(doc, buffers, { x: 0, y: 0, width: 1, height: 1 }).pixels], pixel);
  assert.deepEqual([...previewComposite(doc, buffers).data.slice(0, 4)], pixel);
});

test('multiply includes the uncovered source color above a partially transparent destination', () => {
  const doc = createPaintData({ paper: { width: 64, height: 64, background: 'transparent' } });
  doc.layers.push({ ...doc.layers[0], id: 'top', blendMode: 'multiply' });
  const buffers = createBuffers(doc);
  buffers.get(doc.layers[0].id).data.set([0, 0, 0, 128]);
  buffers.get('top').data.set([255, 0, 0, 255]);
  assert.deepEqual([...exportPaint(doc, buffers).data.slice(0, 4)], [127, 0, 0, 255]);
  assert.deepEqual([...previewRect(doc, buffers, { x: 0, y: 0, width: 1, height: 1 }).pixels], [127, 0, 0, 255]);
});

function paintPixel(buffer, x, y, color = [0, 0, 0, 255]) {
  if (x < 0 || y < 0 || x >= buffer.width || y >= buffer.height) return;
  buffer.data.set(color, (y * buffer.width + x) * 4);
}

function clearPixel(buffer, x, y) {
  paintPixel(buffer, x, y, [0, 0, 0, 0]);
}

function paintBar(buffer, x0, y0, x1, y1) {
  const left = Math.min(x0, x1);
  const right = Math.max(x0, x1);
  const top = Math.min(y0, y1);
  const bottom = Math.max(y0, y1);
  for (let y = top; y <= bottom; y += 1) {
    for (let x = left; x <= right; x += 1) paintPixel(buffer, x, y);
  }
}

function pixelAlpha(buffer, x, y) {
  return buffer.data[(y * buffer.width + x) * 4 + 3];
}

function gapDoc(width, height, layers, fillSettings) {
  return {
    paper: { width, height, background: 'transparent', texture: 'none', textureOpacity: 0, guideGrid: 'none' },
    layers,
    activeLayerId: layers[layers.length - 1].id,
    outputMode: 'composite',
    baseOverlay: { visible: false, opacity: 100, position: 'below' },
    ...(fillSettings ? { fillSettings } : {}),
  };
}

function gapLayer(id, extra = {}) {
  return { id, name: id, visible: true, opacity: 100, blendMode: 'normal', alphaLock: false, clippingMask: false, ...extra };
}

// Edge-to-edge ink so the only way across is the erased break.
function brokenSpan(buffer, { axis = 'h', thickness = 1, gap = 3, offset = 0 }) {
  const width = buffer.width;
  const height = buffer.height;
  if (axis === 'h') {
    const y = Math.floor(height / 2) + offset;
    paintBar(buffer, 0, y, width - 1, y + thickness - 1);
    const x = Math.floor(width / 2) - Math.floor(gap / 2);
    for (let py = y; py < y + thickness; py += 1) {
      for (let px = x; px < x + gap; px += 1) clearPixel(buffer, px, py);
    }
    return { y, x, gap };
  }
  const x = Math.floor(width / 2) + offset;
  paintBar(buffer, x, 0, x + thickness - 1, height - 1);
  const y = Math.floor(height / 2) - Math.floor(gap / 2);
  for (let px = x; px < x + thickness; px += 1) {
    for (let py = y; py < y + gap; py += 1) clearPixel(buffer, px, py);
  }
  return { x, y, gap };
}

function diagonalBreak(buffer, thickness, gap) {
  const end = Math.min(buffer.width, buffer.height) - 1;
  for (let step = 0; step <= end; step += 1) {
    for (let oy = 0; oy < thickness && step + oy < buffer.height; oy += 1) paintPixel(buffer, step, step + oy);
  }
  const hole = Math.floor(end / 2);
  for (let step = hole; step < hole + gap; step += 1) {
    for (let oy = 0; oy < thickness; oy += 1) clearPixel(buffer, step, step + oy);
  }
  return hole;
}

test('reference gap closure seals 1-3px breaks and leaves the reference untouched', () => {
  for (const thickness of [1, 2, 3, 8, 12]) {
    for (const axis of ['h', 'v']) {
      for (const gap of [2, 3]) {
        const lines = new PaintBuffer(72, 64);
        const color = new PaintBuffer(72, 64);
        brokenSpan(lines, { axis, thickness, gap });
        const reference = lines.data.slice();
        const doc = gapDoc(72, 64, [gapLayer('lines'), gapLayer('color')], {
          referenceMode: 'layer', referenceLayerId: 'lines', closeGap: 3,
        });
        const entry = fillPaintRegion(doc, new Map([['lines', lines], ['color', color]]), 'color', 8, 8, '#118844', { sampleAll: false });
        assert.ok(entry, `no fill for ${axis} ${thickness}px gap ${gap}`);
        assert.equal(pixelAlpha(color, 8, 8), 255, `seed missed ${axis} ${thickness}px`);
        const across = axis === 'h' ? [8, 56] : [60, 8];
        assert.equal(pixelAlpha(color, across[0], across[1]), 0, `${thickness}px ${axis} line leaked through a ${gap}px break`);
        assert.deepEqual(lines.data, reference, 'gap closure drew onto the reference layer');
        restoreRect(color, { ...entry, pixels: entry.before });
        assert.equal(pixelAlpha(color, 8, 8), 0, 'undo did not restore the target');
      }
    }
  }
});

test('a wider break than closeGap stays open, including on a diagonal line', () => {
  const lines = new PaintBuffer(72, 64);
  const color = new PaintBuffer(72, 64);
  brokenSpan(lines, { axis: 'h', thickness: 3, gap: 6 });
  const doc = gapDoc(72, 64, [gapLayer('lines'), gapLayer('color')], {
    referenceMode: 'layer', referenceLayerId: 'lines', closeGap: 3,
  });
  fillPaintRegion(doc, new Map([['lines', lines], ['color', color]]), 'color', 8, 8, '#118844');
  assert.equal(pixelAlpha(color, 8, 50), 255, 'a 6px break stayed sealed at closeGap 3');

  const diagonal = new PaintBuffer(48, 48);
  const painted = new PaintBuffer(48, 48);
  diagonalBreak(diagonal, 2, 3);
  const before = diagonal.data.slice();
  const closed = gapDoc(48, 48, [gapLayer('lines', { visible: false, opacity: 0 }), gapLayer('color')], {
    referenceMode: 'layer', referenceLayerId: 'lines', closeGap: 3,
  });
  fillPaintRegion(closed, new Map([['lines', diagonal], ['color', painted]]), 'color', 8, 20, '#2255aa');
  assert.equal(pixelAlpha(painted, 8, 20), 255);
  assert.equal(pixelAlpha(painted, 20, 8), 0, 'a 3px diagonal break leaked');
  assert.deepEqual(diagonal.data, before);

  painted.clear([0, 0, 0, 0]);
  diagonal.clear([0, 0, 0, 0]);
  diagonalBreak(diagonal, 3, 7);
  const open = gapDoc(48, 48, [gapLayer('lines'), gapLayer('color')], {
    referenceMode: 'layer', referenceLayerId: 'lines', closeGap: 3,
  });
  fillPaintRegion(open, new Map([['lines', diagonal], ['color', painted]]), 'color', 8, 20, '#2255aa');
  assert.equal(pixelAlpha(painted, 20, 8), 255, 'a diagonal break wider than closeGap was sealed');
});

test('an intact hair lane between long parallel lines stays traversable', () => {
  const width = 96;
  const height = 40;
  const lines = new PaintBuffer(width, height);
  paintBar(lines, 0, 8, width - 1, 10);
  paintBar(lines, 4, 13, 88, 15);
  paintBar(lines, 0, 18, width - 1, 21);
  const color = new PaintBuffer(width, height);
  const reference = lines.data.slice();
  const doc = gapDoc(width, height, [gapLayer('lines'), gapLayer('color')], {
    referenceMode: 'layer', referenceLayerId: 'lines', closeGap: 8,
  });
  const entry = fillPaintRegion(doc, new Map([['lines', lines], ['color', color]]), 'color', 6, 11, '#cc4466', { tolerance: 0, expand: 3 });
  assert.ok(entry);
  assert.equal(pixelAlpha(color, 86, 11), 255, 'the 2px lane between long 3px lines was sealed');
  assert.equal(pixelAlpha(color, 86, 16), 255, 'the second hair lane was sealed');
  assert.equal(pixelAlpha(color, 6, 4), 0, 'fill crossed a long parallel line');
  assert.equal(pixelAlpha(color, 6, 24), 0, 'expand crossed the outer hair line');
  assert.equal(pixelAlpha(color, 6, 8), 255, 'expand should underpaint three pixels of ink on the target');
  assert.deepEqual(lines.data, reference);
});

test('closeGap 0 matches the legacy sample and a hidden raw reference is explicit', () => {
  const lines = new PaintBuffer(64, 48);
  const legacyColor = new PaintBuffer(64, 48);
  const settingsColor = new PaintBuffer(64, 48);
  brokenSpan(lines, { axis: 'h', thickness: 2, gap: 3 });
  const layers = [gapLayer('lines'), gapLayer('color')];
  const legacy = gapDoc(64, 48, layers);
  const held = gapDoc(64, 48, layers, { referenceMode: 'visible', referenceLayerId: '', closeGap: 0 });
  const buffers = new Map([['lines', lines], ['color', legacyColor]]);
  fillPaintRegion(legacy, buffers, 'color', 4, 4, '#010101', { sampleAll: true });
  fillPaintRegion(held, new Map([['lines', lines], ['color', settingsColor]]), 'color', 4, 4, '#010101', { sampleAll: false });
  assert.equal(pixelAlpha(legacyColor, 4, 40), 255, 'legacy visible sampling sealed a gap');
  assert.deepEqual(settingsColor.data, legacyColor.data, 'closeGap 0 changed the legacy visible fill');

  const active = new PaintBuffer(64, 48);
  brokenSpan(active, { axis: 'h', thickness: 1, gap: 3 });
  const direct = active.clone();
  floodFill(active, 4, 4, '#abcdef', { closeGap: 0, tolerance: 12 });
  floodFill(direct, 4, 4, '#abcdef', { tolerance: 12 });
  assert.deepEqual(active.data, direct.data, 'floodFill closeGap 0 was not the old fill');

  const hiddenLines = lines.clone();
  const hiddenBefore = hiddenLines.data.slice();
  const hiddenColor = new PaintBuffer(64, 48);
  const hiddenDoc = gapDoc(64, 48, [
    gapLayer('lines', { visible: false, opacity: 0 }),
    gapLayer('color'),
  ], { referenceMode: 'layer', referenceLayerId: 'lines', closeGap: 3 });
  const hiddenBuffers = new Map([['lines', hiddenLines], ['color', hiddenColor]]);
  fillPaintRegion(hiddenDoc, hiddenBuffers, 'color', 4, 4, '#118844');
  assert.equal(pixelAlpha(hiddenColor, 4, 40), 0, 'hidden raw reference did not close the break');
  assert.deepEqual(hiddenLines.data, hiddenBefore);

  const visibleLeak = new PaintBuffer(64, 48);
  const visibleDoc = gapDoc(64, 48, [
    gapLayer('lines', { visible: false, opacity: 0 }),
    gapLayer('color'),
  ], { referenceMode: 'visible', closeGap: 8 });
  fillPaintRegion(visibleDoc, new Map([['lines', hiddenLines], ['color', visibleLeak]]), 'color', 4, 4, '#118844');
  assert.equal(pixelAlpha(visibleLeak, 4, 40), 255, 'visible mode sampled a hidden layer');

  const missing = new PaintBuffer(64, 48, [1, 2, 3, 4]);
  const missingBefore = missing.data.slice();
  const missingDoc = gapDoc(64, 48, [gapLayer('lines'), gapLayer('color')], {
    referenceMode: 'layer', referenceLayerId: 'lines', closeGap: 4,
  });
  assert.equal(fillPaintRegion(missingDoc, new Map([['color', missing]]), 'color', 4, 4, '#ffffff'), null);
  assert.equal(fillPaintRegion(gapDoc(64, 48, [gapLayer('color')], {
    referenceMode: 'layer', referenceLayerId: 'missing', closeGap: 4,
  }), new Map([['color', missing]]), 'color', 4, 4, '#ffffff'), null);
  assert.equal(fillPaintRegion(gapDoc(64, 48, [gapLayer('color')], {
    referenceMode: 'nope', closeGap: 4,
  }), new Map([['color', missing]]), 'color', 4, 4, '#ffffff'), null);
  assert.deepEqual(missing.data, missingBefore);
});

test('gap closure honors alpha lock, feathered selection, tolerance and expand', () => {
  const lines = new PaintBuffer(64, 48);
  brokenSpan(lines, { axis: 'v', thickness: 2, gap: 2 });
  const paint = new PaintBuffer(64, 48);
  paintPixel(paint, 8, 8, [20, 30, 40, 200]);
  paintPixel(paint, 12, 8, [0, 0, 0, 180]);
  paintPixel(paint, 50, 8, [9, 9, 9, 255]);
  const before = lines.data.slice();
  const doc = gapDoc(64, 48, [gapLayer('lines'), gapLayer('paint', { alphaLock: true })],
    { referenceMode: 'layer', referenceLayerId: 'lines', closeGap: 2 });
  const buffers = new Map([['lines', lines], ['paint', paint]]);
  const feather = rectSelection(64, 48, 0, 0, 20, 47);
  feather.data[8 * 64 + 12] = 128;
  const entry = fillPaintRegion(doc, buffers, 'paint', 8, 8, '#ff0000', {
    tolerance: 10, expand: 3, selection: feather,
  });
  assert.ok(entry);
  const rgba = (x, y) => Array.from(paint.data.slice((y * 64 + x) * 4, (y * 64 + x + 1) * 4));
  assert.deepEqual(rgba(8, 8), [255, 0, 0, 200], 'alpha lock preserves existing coverage');
  assert.equal(pixelAlpha(paint, 8, 20), 0, 'alpha lock painted a transparent pixel');
  assert.deepEqual(rgba(12, 8), [128, 0, 0, 180], 'feather must blend the color without changing alpha');
  assert.deepEqual(rgba(50, 8), [9, 9, 9, 255]);
  assert.deepEqual(lines.data, before);
});

test('a one-pixel half-slope closes on either raster phase', () => {
  for (const phase of [0, 1]) {
    for (const rising of [false, true]) {
      const ink = new PaintBuffer(64, 48);
      for (let x = 0; x < 64; x++) {
        if (x === 27 || x === 28) continue;
        const y = Math.floor((x + phase) / 2);
        paintPixel(ink, x, rising ? 40 - y : 8 + y);
      }
      const color = new PaintBuffer(64, 48);
      floodFill(color, 30, 2, '#fa8040', {reference:ink, closeGap:2});
      assert.equal(pixelAlpha(color, 30, 2), 255);
      assert.equal(pixelAlpha(color, 30, 46), 0);
    }
  }
});


test('a quick low-smoothing stroke stays close to the pointer while strong stabilization is preserved', () => {
  for (const [smoothing, expected] of [[10, 3], [80, 302.4]]) {
    const buffer = new PaintBuffer(540, 100);
    const session = createStrokeSession(buffer, { ...BASIC_ROUND_BRUSH, size: 8, smoothing }, '#111111');
    strokeTo(session, { x: 50, y: 50, pressure: 0.3, pointerType: 'pen' });
    strokeTo(session, { x: 470, y: 50, pressure: 0.9, pointerType: 'pen' });
    assert.ok(Math.abs(470 - session.smoothed.x - expected) < 1e-6);
    assert.equal(session.smoothed.pressure, 0.9);
  }
});


test('sparse tablet samples round a fast circle and keep a sharp corner exact', () => {
  const brush = { ...BASIC_ROUND_BRUSH, size: 3, hardness: 95, spacing: 10, pressureSize: false, smoothing: 0 };
  const circle = Array.from({ length: 13 }, (_, index) => ({
    x: 110 + 64 * Math.cos(index * Math.PI / 6),
    y: 110 + 64 * Math.sin(index * Math.PI / 6), pressure: 0.8,
  }));
  const render = (points, roundSparseSamples) => {
    const buffer = new PaintBuffer(220, 220);
    const session = createStrokeSession(buffer, brush, '#303030', { roundSparseSamples });
    points.forEach(point => strokeTo(session, point));
    return { buffer, entry: finishStroke(session) };
  };
  const radialError = ({ buffer }) => {
    let error = 0;
    let samples = 0;
    for (let y = 0; y < buffer.height; y++) {
      for (let x = 0; x < buffer.width; x++) {
        if (buffer.data[(y * buffer.width + x) * 4 + 3] < 128) continue;
        error += Math.abs(Math.hypot(x + 0.5 - 110, y + 0.5 - 110) - 64);
        samples++;
      }
    }
    return error / samples;
  };
  const straight = render(circle, false);
  const rounded = render(circle, true);
  assert.ok(radialError(rounded) < radialError(straight) * 0.6);
  restoreRect(rounded.buffer, { ...rounded.entry, pixels: rounded.entry.before });
  assert.ok(rounded.buffer.data.every(value => value === 0));
  const elbow = [{ x: 20, y: 40 }, { x: 80, y: 40 }, { x: 80, y: 100 }];
  assert.deepEqual(render(elbow, true).buffer.data, render(elbow, false).buffer.data);
  const slow = circle.map((point, index) => ({ ...point, timeStamp: index * 100 }));
  assert.deepEqual(render(slow, true).buffer.data, render(slow, false).buffer.data);
});
