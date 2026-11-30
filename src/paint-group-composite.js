
import { buildPaintLayerTree, isStyledPaintGroup } from './paint-layer-groups.js';

export function createPaintGroupSampler(doc, buffers, { blendScalar, clampByte, normalizeBlend, clipBaseIndex }) {
  if (!doc.layerGroups?.some(isStyledPaintGroup)) return null;

  const positions = new Map(doc.layers.map((layer, index) => [layer.id, index]));
  const scratch = [0, 0, 0, 0];

  function compile(nodes, operations) {
    for (const node of nodes) {
      if (node.layer) {
        const { layer } = node;
        const coverage = (layer.opacity ?? 100) / 100;
        const source = buffers.get(layer.id);
        if (layer.visible === false || coverage <= 0 || !source) continue;
        const baseIndex = layer.clippingMask ? clipBaseIndex(doc.layers, positions.get(layer.id)) : -1;
        const clip = baseIndex < 0 ? null : buffers.get(doc.layers[baseIndex].id);
        if (layer.clippingMask && !clip) continue;
        operations.push({ source, clip, coverage, mode: normalizeBlend(layer.blendMode) });
        continue;
      }
      const { group } = node;
      const coverage = (group.opacity ?? 100) / 100;
      const mode = group.blendMode ?? 'passthrough';
      if (group.visible === false || coverage <= 0) continue;
      if (mode === 'passthrough' && coverage === 1) {
        compile(node.children, operations);
        continue;
      }
      const children = [];
      compile(node.children, children);
      if (children.length) operations.push({ children, color: [0, 0, 0, 0], mode, coverage });
    }
  }

  function blend(destination, mode, r, g, b, a, coverage) {
    if (!blendScalar(scratch, mode, r, g, b, a,
      destination[0], destination[1], destination[2], destination[3], coverage)) return;
    for (let channel = 0; channel < 4; channel++) destination[channel] = scratch[channel];
  }

  function interpolate(destination, composited, coverage) {
    const initial = destination[3] * (1 - coverage);
    const applied = composited[3] * coverage;
    const alpha = initial + applied;
    if (!alpha) return;
    for (let channel = 0; channel < 3; channel++) {
      destination[channel] = clampByte((destination[channel] * initial + composited[channel] * applied) / alpha);
    }
    destination[3] = clampByte(alpha);
  }

  function evaluate(operations, x, y, destination) {
    for (const op of operations) {
      if (op.source) {
        const { source, clip } = op;
        if (x >= source.width || y >= source.height) continue;
        const offset = (y * source.width + x) * 4;
        let alpha = source.data[offset + 3];
        if (!alpha) continue;
        if (clip) {
          if (x >= clip.width || y >= clip.height) continue;
          alpha = clampByte(alpha * (clip.data[(y * clip.width + x) * 4 + 3] / 255));
        }
        blend(destination, op.mode, source.data[offset], source.data[offset + 1], source.data[offset + 2], alpha, op.coverage);
        continue;
      }
      const { color, children, mode, coverage } = op;
      if (mode === 'passthrough') {
        // Render over the real backdrop, then mix premultiplied colors once for the whole group.
        for (let channel = 0; channel < 4; channel++) color[channel] = destination[channel];
        evaluate(children, x, y, color);
        interpolate(destination, color, coverage);
      } else {
        color.fill(0);
        evaluate(children, x, y, color);
        blend(destination, mode, color[0], color[1], color[2], color[3], coverage);
      }
    }
  }

  const operations = [];
  compile(buildPaintLayerTree(doc), operations);
  return (x, y, out) => {
    out.fill(0);
    evaluate(operations, x, y, out);
  };
}
