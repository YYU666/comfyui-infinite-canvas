import assert from 'node:assert/strict';
import { pickVisiblePaintLayers } from './src/paint-layer-pick.js';

const width = 20, height = 20;
function layer(name, inside) {
  const data = new Uint8ClampedArray(width * height * 4);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      if (inside(x, y)) data[(y * width + x) * 4 + 3] = 255;
    }
  }
  return {
    layer: { id: name, name, visible: true, opacity: 100, blendMode: 'normal', clippingMask: false },
    buffer: { width, height, data },
  };
}

const paper = layer('paper', () => true);
const suit = layer('suit', (x, y) => x > 3 && x < 16 && y > 5 && y < 19);
const face = layer('face', (x, y) => x > 6 && x < 13 && y > 2 && y < 10);
function pick(planes, coordinates) {
  const doc = { paper: { width, height }, layers: planes.map(p => p.layer), outputMode: 'transparent' };
  const buffers = new Map(planes.map(p => [p.layer.id, p.buffer]));
  const points = coordinates.map(([x, y, subtract]) => ({ x, y, polarity: subtract ? 'negative' : 'positive' }));
  return pickVisiblePaintLayers(doc, buffers, points);
}

const planes = [paper, suit, face];
assert.equal(pick(planes, [[width + 7, 14]]), null, 'off-page coordinates cannot wrap into a visible layer');
const selected = pick(planes, [[7, 15]]);
assert.equal(selected.data[9 * width + 8], 0, 'the face occludes the suit');
assert.equal(selected.data[10 * width + 8], 255);
assert.equal(pick([paper], [[9, 9]]), null, 'flattened art has no layer boundary to pick');
assert.equal(pick(planes, [[0, 0]]), null, 'an opaque background gives no object boundary');
assert.equal(pick(planes, [[0, 0], [0, 0, true]]), null);

const both = pick(planes, [[9, 12], [9, 7]]);
assert.equal(both.data[9 * width + 8], 255);
const removed = pick(planes, [[9, 12], [9, 7], [9, 12, true]]);
assert.equal(removed.data[12 * width + 9], 0);
assert.equal(pick(planes, [[7, 15], [7, 15, true]]).bounds, null);

face.layer.opacity = 45;
assert.equal(pick(planes, [[7, 15]]), null, 'translucent layers do not have a single visible owner');
face.layer.visible = false;
assert.equal(pick(planes, [[7, 15]]).data[9 * width + 8], 255, 'a hidden face no longer occludes the suit');
console.log('Layer pick passed for occlusion, add, subtract, flattened and translucent images.');
