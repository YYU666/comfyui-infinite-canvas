import { encodePaintSnapshot } from './paint-png.js';

self.onmessage = async ({ data }) => {
  try {
    const result = await encodePaintSnapshot(data, () => new OffscreenCanvas(1, 1));
    self.postMessage({ result });
  } catch (error) {
    self.postMessage({ error: error.message || 'PNG 编码失败。' });
  }
};
