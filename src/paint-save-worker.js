import { encodePaintSnapshot } from './paint-png.js';

export function encodePaintForSave(snapshot, signal) {
  const { data, layers, base } = snapshot;
  if (typeof Worker === 'undefined' || typeof OffscreenCanvas === 'undefined') {
    return encodePaintSnapshot(snapshot, () => document.createElement('canvas'), signal);
  }
  signal.throwIfAborted();
  const worker = new Worker(new URL('./paint-png.worker.js', import.meta.url), { type: 'module' });
  const transfer = layers.flatMap(({ buffer }) => buffer ? [buffer.data.buffer] : []);
  if (base) transfer.push(base.data.buffer);
  const receive = new Promise((resolve, reject) => {
    worker.onmessage = ({ data }) => data.error ? reject(new Error(data.error)) : resolve(data.result);
    worker.onmessageerror = worker.onerror = () => reject(new Error('画板 PNG 编码进程异常。'));
    worker.postMessage({ data, layers, base }, transfer);
  });
  let abort;
  const aborted = new Promise((_, reject) => {
    abort = () => reject(signal.reason);
    signal.addEventListener('abort', abort, { once: true });
  });
  return Promise.race([receive, aborted]).finally(() => {
    signal.removeEventListener('abort', abort);
    worker.terminate();
  });
}
