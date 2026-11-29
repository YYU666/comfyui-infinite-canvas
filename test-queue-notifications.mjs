import { createQueueStream } from './src/queue-event-types.js';
import assert from 'node:assert/strict';
import { notificationToken, QueueNotificationTracker, summarizeOfflineNotifications } from './src/queue-notifications.js';

const done = { id: 'job_done', kind: 'workflow', status: 'done', finishedAt: '2026-10-29T01:00:00Z' };
const failed = { id: 'job_failed', kind: 'outfit', status: 'error', finishedAt: '2026-10-29T01:01:00Z' };
const tracker = new QueueNotificationTracker();
assert.deepEqual(tracker.observe(done), { type: 'done', text: '生成任务已完成。' });
assert.equal(tracker.observe(done), null, 'snapshot and live event must not duplicate a terminal notification');
assert.deepEqual(tracker.observe(failed), { type: 'error', text: '换装任务失败，请查看节点错误并重试。' });
assert.equal(tracker.observe({ ...done, status: 'running' }), null);
assert.notEqual(notificationToken(done), notificationToken({ ...done, finishedAt: '2026-10-29T02:00:00Z' }), 'retry creates a new terminal token');
const offline = summarizeOfflineNotifications([{ type: 'done', text: '生成任务已完成。' }, { type: 'error', text: '换装任务失败。' }]);
assert.equal(offline.type, 'error');
assert.match(offline.text, /2 个任务结束：1 个完成，1 个失败/);
assert.equal(summarizeOfflineNotifications([]), null);
const restored = new QueueNotificationTracker(tracker.snapshot());
assert.equal(restored.observe(done), null, 'a reopened page does not repeat an already notified task');
console.log('QUEUE_NOTIFICATIONS_OK dedupe=true retry=true offlineSummary=true');

const previousEventSource = globalThis.EventSource;
const connections = [];
class FakeEventSource extends EventTarget {
  readyState = 0;
  constructor() { super(); connections.push(this); }
  close() { this.readyState = 2; }
  emit(type, data) { this.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) })); }
}
try {
  globalThis.EventSource = FakeEventSource;
  const stream = createQueueStream();
  const packets = [];
  const first = stream.subscribe(packet => packets.push(packet));
  const second = stream.subscribe(() => {});
  assert.equal(connections.length, 1);
  stream.reconnect();
  stream.reconnect();
  assert.equal(connections.length, 2, 'explicit recovery replaces even a CONNECTING source exactly once in a burst');
  assert.equal(connections[0].readyState, 2);
  connections[0].emit('queue.snapshot', { jobs: ['obsolete'] });
  assert.equal(packets.length, 0);
  const live = connections[1];
  live.readyState = 1;
  live.emit('queue.snapshot', { jobs: [] });
  live.emit('canvas.pulse', {});
  const late = [];
  const third = stream.subscribe(packet => late.push(packet));
  assert.equal(late[0].type, 'queue.snapshot');
  assert.equal(connections.length, 2);
  live.emit('job.progress', { job: { id: 'running' } });
  const afterChange = [];
  const fourth = stream.subscribe(packet => afterChange.push(packet));
  assert.deepEqual(afterChange, [], 'a late subscriber cannot see the pre-mutation snapshot');
  assert.equal(connections.length, 3);
  first(); second(); third(); fourth();
  assert.equal(connections[2].readyState, 2);
  console.log('QUEUE_STREAM_OK shared=true forcedRecovery=true staleStreamIgnored=true lateSnapshot=true closed=true');
} finally {
  if (previousEventSource === undefined) delete globalThis.EventSource;
  else globalThis.EventSource = previousEventSource;
}
