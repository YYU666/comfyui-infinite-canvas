import { effectivePaintLayers, isStyledPaintGroup } from './paint-layer-groups.js';

// Pick separated artwork by the visible layer that owns each pixel.
export function pickVisiblePaintLayers(doc, buffers, points) {
  if (!points?.length || doc.outputMode === 'mask' || doc.layerGroups?.some(isStyledPaintGroup)) return null;
  const { width, height } = doc.paper;
  const size = width * height;
  if (size > 8 * 1024 * 1024) return null;

  const layers = effectivePaintLayers(doc).filter(layer => layer.visible !== false && (layer.opacity ?? 100) > 0);
  if (layers.some(layer => layer.clippingMask || (layer.opacity ?? 100) !== 100 ||
      (layer.blendMode && layer.blendMode !== 'normal'))) return null;
  const planes = layers.map(layer => buffers.get(layer.id));
  if (planes.some(plane => !plane || plane.width !== width || plane.height !== height)) return null;

  const selected = new Set();
  const positiveLayers = new Set();
  for (const point of points) {
    if (!Number.isInteger(point.x) || !Number.isInteger(point.y) ||
        point.x < 0 || point.x >= width || point.y < 0 || point.y >= height) return null;
    const offset = 4 * (point.y * width + point.x) + 3;
    let index = planes.length - 1;
    while (index >= 0 && planes[index].data[offset] < 128) index--;
    if (point.polarity === 'negative') selected.delete(index);
    else if (index === -1) return null;
    else {
      selected.add(index);
      positiveLayers.add(index);
    }
  }

  for (const index of positiveLayers) {
    // An opaque sheet (or nearly opaque background with a few transparent pixels)
    // provides no evidence about the object underneath the pointer.
    const alpha = planes[index].data;
    const threshold = Math.max(1, Math.ceil(size * 0.01));
    let transparent = 0;
    for (let i = 3; i < alpha.length && transparent < threshold; i += 4) {
      if (alpha[i] < 128) transparent++;
    }
    if (transparent < threshold) return null;
  }

  const data = new Uint8Array(size);
  const layerNames = Array.from(selected, index => layers[index].name);
  if (!selected.size) return { width, height, data, bounds: null, layerNames };
  const first = Math.min(...selected);
  for (let index = first; index < planes.length; index++) {
    const value = selected.has(index) ? 255 : 0;
    const pixels = planes[index].data;
    for (let i = 0; i < size; i++) {
      if (pixels[4 * i + 3] >= 128) data[i] = value;
    }
  }
  let left = width, top = height, right = -1, bottom = -1;
  for (let i = 0; i < size; i++) {
    if (!data[i]) continue;
    const x = i % width, y = Math.floor(i / width);
    left = Math.min(left, x); top = Math.min(top, y);
    right = Math.max(right, x); bottom = y;
  }
  const bounds = right < 0 ? null : { x: left, y: top, width: right - left + 1, height: bottom - top + 1 };
  return { width, height, data, bounds, layerNames };
}
