import { createQueueStream } from './queue-event-types.js';

const queue = createQueueStream();
self.onconnect = ({ ports }) => {
  const port = ports[0];
  let unsubscribe;
  const leave = () => {
    unsubscribe?.();
    unsubscribe = undefined;
    port.close();
  };
  port.onmessage = ({ data }) => {
    if (data === 'close') leave();
    if (data === 'subscribe' && !unsubscribe) {
      unsubscribe = queue.subscribe(packet => port.postMessage(packet));
    }
    if (data === 'reconnect' && unsubscribe) queue.reconnect();
  };
  port.onmessageerror = leave;
  port.addEventListener('close', leave);
  port.start();
};
