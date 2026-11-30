import { DEFAULT_GENERATOR } from './canvas-migration.js';
import { findFreePosition } from './canvas-layout.js';
import { nextReferenceTag } from './reference-tags.js';

// Qwen ties a mask to both the ID and the immutable asset of input image 1.
// Retain the exact sampled composite, including base and unsaved strokes.
export function paintMaskGraph(nodes, source, guideData, maskData, uid, signature) {
  const added = [];
  function add(type, data, dx, dy) {
    const all = nodes.concat(added);
    if (type === 'media' && data.mediaRole !== 'mask') data = { ...data, refTag: nextReferenceTag(all, 'image') };
    const position = findFreePosition(all, { x: source.position.x + dx, y: source.position.y + dy }, { type, data });
    const node = { id: uid(type), type, data, position };
    added.push(node);
    return node;
  }
  const title = source.data.title || '画板';
  const guide = add('media', { ...guideData, title: title + ' · 选区底图' }, 450, 0);
  const mask = add('media', { ...maskData, title: title + ' · 手绘遮罩', mediaRole: 'mask',
    maskSourceId: guide.id, maskSourceKey: guideData.assetPath }, 450, 340);
  const target = add('generator', { ...DEFAULT_GENERATOR, title: 'Qwen 局部重绘', mode: 'qwenEdit',
    qwenModel: 'standard', qwenSteps: 40, qwenRefResolution: 1024, randomSeed: true, smartMaskSignature: signature }, 970, 0);
  function edge(from, output, to, input) {
    return { id: `edge-${from.id}-${to.id}-${input}`, source: from.id, target: to.id, sourceHandle: output, targetHandle: input };
  }
  return { nodes: added, edges: [edge(guide,'ref',target,'references'),edge(guide,'ref',mask,'guide'),edge(mask,'mask',target,'mask')], target };
}


// Qwen consumes an opaque mask with white selected pixels and a black background.
export function paintSelectionMaskBuffer(selection) {
  const { width, height, data } = selection;
  const rgba = new Uint8ClampedArray(width * height * 4);
  for (let index = 0; index < data.length; index += 1) {
    const offset = index * 4;
    const value = data[index] >= 128 ? 255 : 0;
    rgba[offset] = value;
    rgba[offset + 1] = value;
    rgba[offset + 2] = value;
    rgba[offset + 3] = 255;
  }
  return { width, height, data: rgba };
}
