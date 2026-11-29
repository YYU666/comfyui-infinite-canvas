export const QUEUE_EVENTS = [
  'job.queued', 'job.started', 'job.submitting', 'job.submitted', 'job.progress', 'job.running', 'job.finishing',
  'job.done', 'job.error', 'job.cancelled', 'job.cancel_requested', 'job.retry', 'job.priority',
  'queue.cleared', 'queue.paused', 'queue.resumed', 'queue.concurrency',
];

// Used by the shared worker, and once per window in embedded browsers without workers.
export function createQueueStream() {
  const listeners = new Set();
  let source = null;
  let snapshot = null;
  let lastForcedReconnect = -Infinity;

  function publish(type, data) {
    for (const listener of listeners) {
      try { listener({ type, data }); } catch (error) { console.warn('Queue event delivery failed', error); }
    }
  }
  function connect() {
    source?.close();
    snapshot = null;
    const stream = new EventSource('/api/queue/events');
    source = stream;
    for (const type of ['queue.snapshot', 'canvas.pulse', ...QUEUE_EVENTS]) {
      stream.addEventListener(type, event => {
        if (source !== stream) return;
        // Each connection starts with the server snapshot. A mutation invalidates
        // the cached snapshot for future subscribers until they can get a fresh one.
        if (type !== 'canvas.pulse') snapshot = type === 'queue.snapshot' ? event.data : null;
        publish(type, event.data);
      });
    }
    stream.onerror = () => {
      if (source !== stream) return;
      snapshot = null;
      publish('error');
    };
  }

  return {
    subscribe(listener) {
      listeners.add(listener);
      if (snapshot !== null) listener({ type: 'queue.snapshot', data: snapshot });
      else if (!source || source.readyState !== 0) connect();
      return () => {
        listeners.delete(listener);
        if (listeners.size === 0) {
          source?.close();
          source = null;
          snapshot = null;
        }
      };
    },
    reconnect() {
      // A restored local service may have rotated its session even while the
      // old EventSource is still CONNECTING. Coalesce notifications across tabs.
      const now = performance.now();
      if (!listeners.size || now - lastForcedReconnect < 250) return;
      lastForcedReconnect = now;
      connect();
    },
  };
}
