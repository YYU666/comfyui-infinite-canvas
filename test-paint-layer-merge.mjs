import assert from 'node:assert/strict';
import test from 'node:test';
import { createPaintData } from './src/paint-document.js';
import { compositeLayers, PaintBuffer, stampVisible } from './src/paint-engine.js';
import { mergePaintLayers } from './src/paint-layer-merge.js';

function fixture() {
  const doc = createPaintData({
    paper: { width: 32, height: 32 }, activeLayerId: 'top',
    layers: [{ id: 'base' }, { id: 'hidden', visible: false }, { id: 'middle' }, { id: 'top' }],
    fillSettings: { referenceMode: 'layer', referenceLayerId: 'top', closeGap: 3 },
  });
  const buffers = new Map(doc.layers.map((layer, i) => {
    const image = new PaintBuffer(doc.paper.width, doc.paper.height);
    image.data.set([240 - 30 * i, 10, i * 40, 255], (2 + i) * 4);
    return [layer.id, image];
  }));
  return { doc, buffers };
}
const composed = ({ doc, buffers }) => compositeLayers(doc.paper.width, doc.paper.height, doc.layers, buffers).data;

test('non-adjacent layer merge keeps unrelated rows and puts the result in the highest selected slot', () => {
  const source = fixture();
  const result = mergePaintLayers(source.doc, source.buffers, ['top', 'base']);
  assert.deepEqual(result.doc.layers.map(l => l.id), ['hidden', 'middle', 'top']);
  assert.equal(result.doc.activeLayerId, 'top');
  assert.equal(result.buffers.get('middle'), source.buffers.get('middle'));
  assert.deepEqual(composed(result), composed(source));
  assert.equal(result.doc.fillSettings.referenceMode, 'visible');
  assert.equal(source.doc.fillSettings.referenceLayerId, 'top');
  assert.equal(source.buffers.size, 4);
});

test('merge visible preserves hidden sources, visible pixels and the full raster dimensions', () => {
  const source = fixture();
  const result = mergePaintLayers(source.doc, source.buffers, [], { visibleOnly: true });
  assert.deepEqual(result.doc.layers.map(l => l.id), ['hidden', 'top']);
  assert.equal(result.doc.layers[0], source.doc.layers[1]);
  assert.equal(result.buffers.get('hidden'), source.buffers.get('hidden'));
  assert.equal(result.buffers.get('top').width, source.doc.paper.width);
  assert.deepEqual(composed(result), composed(source));
});

test('explicit merge with a hidden source does not remove any layer or buffer', () => {
  const source = fixture();
  const result = mergePaintLayers(source.doc, source.buffers, ['top', 'hidden']);
  assert.match(result.error, /显示/);
  assert.equal(result.doc, source.doc);
  assert.equal(result.buffers, source.buffers);
});



test('stamping visible layers cannot replace a previous stamp with the same layer count', () => {
  const source = fixture();
  const first = stampVisible(source.doc, source.buffers);
  const originalStamp = first.doc.activeLayerId;
  const afterDelete = { ...first.doc, layers: first.doc.layers.filter(layer => layer.id !== 'middle') };
  const second = stampVisible(afterDelete, first.buffers);
  assert.notEqual(second.doc.activeLayerId, originalStamp);
  assert.equal(second.buffers.get(originalStamp), first.buffers.get(originalStamp));
  assert.equal(new Set(second.doc.layers.map(l => l.id)).size, second.doc.layers.length);
});


test('merging protects a clipping base used by any unselected layer', () => {
  const source = fixture();
  source.doc.layers[1].clippingMask = true;
  const result = mergePaintLayers(source.doc, source.buffers, ['base', 'top']);
  assert.match(result.error, /剪贴基底/);
  assert.equal(result.doc, source.doc);
  assert.equal(result.buffers, source.buffers);
});

test('selected clipping layers bake against their unselected original base', () => {
  const source = fixture();
  source.doc.layers[2].clippingMask = source.doc.layers[3].clippingMask = true;
  source.buffers.get('hidden').data.set([0, 0, 0, 255], 4 * 4);
  const result = mergePaintLayers(source.doc, source.buffers, ['middle', 'top']);
  assert.equal(result.error, undefined);
  assert.equal(result.buffers.get('hidden'), source.buffers.get('hidden'));
  assert.deepEqual(composed(result), composed(source));
});
