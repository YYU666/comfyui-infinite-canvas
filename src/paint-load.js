import { PaintBuffer } from './paint-engine.js';
import { assetUrl } from './project-store-http.js';

export function hasPaintAssets(doc) {
  return Boolean(doc.assetPath || doc.url || doc.layers.some(layer => layer.assetPath || layer.url));
}

// Read into a private map so a broken second layer cannot publish a half-loaded document.
export async function loadPaintLayers(doc, projectId, decode) {
  const source = item => item.assetPath && projectId ? assetUrl(projectId, item.assetPath) : item.url;
  const hasLayers = doc.layers.some(layer => layer.assetPath || layer.url);
  let fallback = '';
  if (!hasLayers && (doc.assetPath || doc.url)) {
    const [layer] = doc.layers;
    if (doc.layers.length !== 1 || doc.outputMode !== 'transparent' || !layer.visible ||
        layer.opacity !== 100 || layer.clippingMask) {
      throw new Error('项目只有合并输出，缺少可编辑图层。原图已保留。');
    }
    fallback = source(doc);
  }
  const buffers = new Map();
  for (const layer of doc.layers) {
    const url = source(layer) || fallback;
    let buffer;
    if (url) {
      try { buffer = await decode(url); }
      catch { throw new Error(`无法读取「${layer.name}」的图层图片。`); }
      if (buffer.width !== doc.paper.width || buffer.height !== doc.paper.height) {
        throw new Error(`「${layer.name}」的图片尺寸与画纸记录不一致。`);
      }
    } else {
      buffer = new PaintBuffer(doc.paper.width, doc.paper.height);
    }
    buffers.set(layer.id, buffer);
  }
  return buffers;
}
