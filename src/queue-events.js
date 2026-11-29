import { createQueueStream } from './queue-event-types.js';

const localQueue = createQueueStream();

export function subscribeQueueEvents(handlers, reconnectedEvent) {
  let worker;
  let unsubscribe;
  let closed = false;
  const received = ({ type, data }) => {
    if (closed) return;
    if (type === 'canvas.pulse') window.dispatchEvent(new Event('refmuse-canvas-pulse'));
    else if (type === 'error') handlers.onError?.(new Error('队列事件连接暂时中断，浏览器会自动重连。'));
    else if (type === 'queue.snapshot') handlers.onSnapshot?.(JSON.parse(data));
    else handlers.onJobEvent?.(JSON.parse(data).job, type);
  };
  const disconnect = () => {
    if (worker) {
      worker.onerror = null;
      worker.port.onmessage = null;
      try { worker.port.postMessage('close'); } catch { /* already disconnected */ }
      worker.port.close();
      worker = undefined;
    }
    unsubscribe?.();
    unsubscribe = undefined;
  };
  const direct = () => {
    disconnect();
    if (!closed) unsubscribe = localQueue.subscribe(received);
  };
  const connect = () => {
    if (closed || unsubscribe || worker) return;
    if (typeof SharedWorker === 'function' && EventSource.CONNECTING === 0) {
      try {
        worker = new SharedWorker(new URL('./queue-events.shared-worker.js', import.meta.url), { type: 'module' });
        worker.onerror = direct;
        worker.port.onmessage = event => received(event.data);
        worker.port.onmessageerror = direct;
        worker.port.postMessage('subscribe');
        return;
      } catch { /* Some embedded browsers disable shared workers. */ }
    }
    direct();
  };
  const reconnect = () => {
    if (worker) {
      try { worker.port.postMessage('reconnect'); } catch { direct(); }
    } else if (unsubscribe) localQueue.reconnect();
  };
  connect();
  window.addEventListener(reconnectedEvent, reconnect);
  window.addEventListener('pagehide', disconnect);
  window.addEventListener('pageshow', connect);
  return { close() {
    closed = true;
    window.removeEventListener(reconnectedEvent, reconnect);
    window.removeEventListener('pagehide', disconnect);
    window.removeEventListener('pageshow', connect);
    disconnect();
  } };
}
