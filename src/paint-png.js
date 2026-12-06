import { exportPaint, renderPaintMask } from './paint-engine.js';

export function paintPng(buffer, canvas) {
  canvas.width = buffer.width;
  canvas.height = buffer.height;
  canvas.getContext('2d').putImageData(new ImageData(buffer.data, buffer.width, buffer.height), 0, 0);
  const encoded = canvas.convertToBlob ? canvas.convertToBlob({ type: 'image/png' }) :
    new Promise((resolve, reject) => canvas.toBlob(blob => blob ? resolve(blob) : reject(new Error('PNG 编码失败')), 'image/png'));
  return encoded.finally(() => { canvas.width = 0; canvas.height = 0; });
}

export async function encodePaintSnapshot({ data, layers, base }, makeCanvas, signal) {
  const buffers = new Map(layers.map(({ id, buffer }) => [id, buffer]));
  const canvas = makeCanvas();
  if (layers.some(({ buffer }) => !buffer)) throw new Error('图层像素缺失。');
  signal?.throwIfAborted();
  const flattened = await paintPng(exportPaint(data, buffers, { base }), canvas);
  const mask = data.localMask;
  let maskBlob = mask && data.outputMode === 'mask' ? flattened : null;
  const encodedLayers = [];
  for (const layer of layers) {
    signal?.throwIfAborted();
    encodedLayers.push({ id: layer.id, blob: await paintPng(layer.buffer, canvas) });
    if (mask?.layerId === layer.id && !maskBlob) {
      // The original layer is encoded. Reuse the snapshot's storage for mask coverage.
      maskBlob = await paintPng(renderPaintMask(layer.buffer, mask, layer.buffer), canvas);
    }
    buffers.delete(layer.id);
    layer.buffer = null;
  }
  return { flattened, layers: encodedLayers, maskBlob };
}
