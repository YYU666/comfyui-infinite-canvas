import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { PaintBuffer } from './src/paint-engine.js';
import {
  bindPaintClose, capturePaintSnapshot, commitPaintNodePersistence, createPaintLanSaveTimer,
  createPaintPersistenceGuard, createPaintSaveController, isPaintPixelSession, paintProjectPersistPlan,
  reducePaintCloseGuard,
} from './src/paint-save.js';

function tick() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((accept, deny) => { resolve = accept; reject = deny; });
  return { promise, resolve, reject };
}

function liveDocument() {
  const doc = {
    title: 'sheet',
    baseOverlay: { visible: true, position: 'above', opacity: 55 },
    outputMode: 'transparent',
    paper: { width: 1, height: 1 },
    layers: [{ id: 'a', name: 'A' }, { id: 'b', name: 'B' }],
  };
  const layerA = new PaintBuffer(1, 1);
  const layerB = new PaintBuffer(1, 1);
  layerA.data[0] = 3;
  layerB.data[0] = 8;
  const buffers = new Map([['a', layerA], ['b', layerB]]);
  return { doc, buffers, layerA, layerB };
}

test('a reopened editor can save a lower revision and invalidates old uploads', () => {
  const guard = createPaintPersistenceGuard();
  const first = { projectId: 'p', nodeId: 'n' };
  const second = { ...first };
  guard.activate(first);
  const old = guard.begin('n', 6, first);
  guard.activate(second);
  assert.equal(old.superseded(), true);
  assert.throws(() => old.commit(), { code: 'PAINT_SAVE_SUPERSEDED' });
  assert.throws(() => guard.begin('n', 7, first), { code: 'PAINT_SAVE_SUPERSEDED' });
  guard.begin('n', 1, second).commit();
});

test('closing during a clean explicit save waits for failure and retries that snapshot', async () => {
  const first = deferred();
  const failed = deferred();
  let writes = 0;
  const controller = createPaintSaveController({
    capture: revision => ({ revision }),
    persist: () => ++writes === 1 ? first.promise : Promise.resolve(),
    onAwaitChoice: failed.resolve,
  });
  const save = controller.save({ force: true });
  const closed = controller.close();
  const error = assert.rejects(save, /disk/);
  first.reject(new Error('disk'));
  await error;
  assert.equal(await Promise.race([failed.promise.then(() => 'choice'), closed.then(() => 'closed')]), 'choice');
  controller.choose('retry');
  assert.equal((await closed).closed, true);
  assert.equal(writes, 2);
});

test('a paint snapshot copies the document and every layer in one turn', () => {
  const { doc, buffers, layerA, layerB } = liveDocument();
  const base = new PaintBuffer(1, 1);
  base.data[0] = 5;
  const snapshot = capturePaintSnapshot(doc, buffers, 4, { base });
  assert.equal(snapshot.data.baseOverlay.position, 'above');
  doc.title = 'changed';
  doc.layers[0].name = 'renamed';
  layerA.data[0] = 1;
  layerB.data[0] = 2;
  base.data[0] = 9;
  assert.equal(snapshot.revision, 4);
  assert.equal(snapshot.data.title, 'sheet');
  assert.equal(snapshot.data.layers[0].name, 'A');
  assert.equal(snapshot.layers[0].buffer.data[0], 3);
  assert.equal(snapshot.layers[1].buffer.data[0], 8);
  assert.equal(snapshot.base.data[0], 5);
  assert.notEqual(snapshot.layers[0].buffer, layerA);
  assert.notEqual(snapshot.data.layers, doc.layers);
});

test('revisions increase for every edit while the document is already dirty', () => {
  const controller = createPaintSaveController({
    capture: (revision) => ({ revision, data: {}, layers: [] }),
    persist: async () => {},
  });
  assert.equal(controller.dirty(), false);
  assert.equal(controller.noteEdit(), 1);
  assert.equal(controller.dirty(), true);
  assert.equal(controller.noteEdit(), 2);
  assert.equal(controller.dirty(), true);
  assert.equal(controller.persistedRevision, 0);
});

test('an in-flight save keeps a synchronous snapshot and cannot clear a newer edit', async () => {
  const { doc, buffers, layerA } = liveDocument();
  const seen = [];
  const gate = deferred();
  let phase = 'idle';
  const controller = createPaintSaveController({
    capture(revision) {
      assert.equal(phase, 'idle');
      return capturePaintSnapshot(doc, buffers, revision);
    },
    async persist(snapshot) {
      phase = 'persist';
      seen.push({ revision: snapshot.revision, title: snapshot.data.title, pixel: snapshot.layers[0].buffer.data[0] });
      if (snapshot.revision === 1) {
        doc.title = 'two';
        layerA.data[0] = 9;
        controller.noteEdit();
        await gate.promise;
      }
      phase = 'idle';
    },
  });
  controller.noteEdit();
  const first = controller.save({ force: true });
  await tick();
  assert.deepEqual(seen, [{ revision: 1, title: 'sheet', pixel: 3 }]);
  const second = controller.save({ force: true });
  assert.equal(second, first);
  gate.resolve();
  const result = await first;
  assert.deepEqual(seen, [
    { revision: 1, title: 'sheet', pixel: 3 },
    { revision: 2, title: 'two', pixel: 9 },
  ]);
  assert.equal(controller.persistedRevision, 2);
  assert.equal(result.dirty, false);
  assert.equal(controller.dirty(), false);
});

test('ordinary save does not end a stroke, and close drains that stroke after the in-flight save', async () => {
  const { doc, buffers, layerA } = liveDocument();
  let stroke = { kind: 'brush', session: { id: 'stroke' } };
  const gate = deferred();
  const seen = [];
  let closed = 0;
  const controller = createPaintSaveController({
    capture: (revision) => capturePaintSnapshot(doc, buffers, revision),
    async persist(snapshot) {
      seen.push(snapshot.layers[0].buffer.data[0]);
      if (seen.length === 1) await gate.promise;
    },
    endStroke() {
      if (!isPaintPixelSession(stroke)) return;
      stroke = null;
      layerA.data[0] = 7;
      doc.title = 'finished';
      controller.noteEdit();
    },
    isStrokeOpen: () => isPaintPixelSession(stroke),
  });
  controller.noteEdit();
  layerA.data[0] = 4;
  const saving = controller.save({ force: true });
  await tick();
  assert.equal(seen.length, 1);
  assert.equal(seen[0], 4);
  assert.ok(isPaintPixelSession(stroke));
  const requestClose = bindPaintClose(controller, () => { closed += 1; });
  const closing = requestClose();
  assert.equal(requestClose(), closing);
  gate.resolve();
  const result = await closing;
  await saving;
  assert.deepEqual(seen, [4, 7]);
  assert.equal(result.closed, true);
  assert.equal(result.discarded, false);
  assert.equal(closed, 1);
  assert.equal(controller.persistedRevision, controller.editRevision);
  assert.equal(stroke, null);
});

test('a failed close keeps the drawing and never discards on Escape or a repeated close', async () => {
  let attempts = 0;
  let guard = { open: false, armed: false };
  const closes = [];
  const controller = createPaintSaveController({
    capture: (revision) => ({ revision, data: { title: 'kept' }, layers: [] }),
    persist() {
      attempts += 1;
      throw Object.assign(new Error('磁盘已满'), { code: 'DISK' });
    },
    onAwaitChoice() { guard = reducePaintCloseGuard(guard, 'failed'); },
    onChoiceResolved() { guard = { open: false, armed: false }; },
  });
  const requestClose = bindPaintClose(controller, (result) => closes.push(result));
  const pressEscape = () => {
    if (guard.open) {
      const next = reducePaintCloseGuard(guard, 'escape');
      assert.notEqual(next.decision, 'discard');
      if (next.decision) controller.choose(next.decision);
      guard = { open: next.open, armed: next.armed };
      return null;
    }
    return requestClose();
  };
  controller.noteEdit();
  const first = pressEscape();
  const repeated = pressEscape();
  assert.equal(repeated, first);
  const headerClose = reducePaintCloseGuard({ open: true, armed: true }, 'close');
  assert.equal(headerClose.decision, null);
  await tick();
  assert.equal(guard.open, true);
  assert.equal(controller.choosing, true);
  assert.equal(attempts, 1);
  pressEscape();
  const kept = await first;
  assert.equal(kept.closed, false);
  assert.equal(kept.discarded, false);
  assert.deepEqual(closes, []);
  assert.equal(controller.persistedRevision, 0);
  assert.equal(controller.dirty(), true);
  assert.equal(guard.open, false);
});

test('retry saves and closes, while discard requires a second confirm', async () => {
  let attempts = 0;
  let guard = { open: false, armed: false };
  const closes = [];
  const controller = createPaintSaveController({
    capture: (revision) => ({ revision, data: {}, layers: [] }),
    persist() {
      attempts += 1;
      if (attempts === 1) throw new Error('暂时失败');
    },
    onAwaitChoice() { guard = reducePaintCloseGuard(guard, 'failed'); },
    onChoiceResolved() { guard = { open: false, armed: false }; },
  });
  const requestClose = bindPaintClose(controller, (result) => closes.push(result));
  controller.noteEdit();
  const closing = requestClose();
  await tick();
  const armed = reducePaintCloseGuard(guard, 'confirm-discard');
  assert.equal(armed.decision, null);
  assert.equal(armed.armed, true);
  const confirmed = reducePaintCloseGuard(armed, 'confirm-discard');
  assert.equal(confirmed.decision, 'discard');
  const escapeWhileArmed = reducePaintCloseGuard(armed, 'escape');
  assert.equal(escapeWhileArmed.decision, 'keep');
  controller.choose('retry');
  const result = await closing;
  assert.equal(attempts, 2);
  assert.equal(result.closed, true);
  assert.equal(result.discarded, false);
  assert.equal(closes.length, 1);
  assert.equal(controller.persistedRevision, 1);

  const discardController = createPaintSaveController({
    capture: (revision) => ({ revision, data: {}, layers: [] }),
    persist() { throw new Error('仍然失败'); },
    onAwaitChoice() { guard = reducePaintCloseGuard({ open: false, armed: false }, 'failed'); },
  });
  const discarded = [];
  const discardClose = bindPaintClose(discardController, (result) => discarded.push(result));
  discardController.noteEdit();
  const pending = discardClose();
  await tick();
  assert.equal(reducePaintCloseGuard(guard, 'arm-discard').decision, null);
  discardController.choose('discard');
  const dropped = await pending;
  assert.equal(dropped.closed, true);
  assert.equal(dropped.discarded, true);
  assert.equal(dropped.revision, 0);
  assert.equal(discarded.length, 1);
  assert.equal(discardController.persistedRevision, 0);
});

test('a pending LAN save is coalesced and dropped on close without losing its revision', async () => {
  const calls = [];
  let scheduled = null;
  const timer = createPaintLanSaveTimer({
    delay: 700,
    save: () => calls.push('save'),
    schedule(callback, delay) {
      assert.equal(delay, 700);
      scheduled = callback;
      return { callback };
    },
    cancel() { scheduled = null; },
  });
  timer.kick();
  const first = scheduled;
  timer.kick();
  assert.notEqual(scheduled, first);
  assert.equal(timer.flush(), true);
  assert.equal(scheduled, null);
  assert.deepEqual(calls, []);
});

test('project persistence rolls back a failed paint save and ignores an older revision', async () => {
  const guard = createPaintPersistenceGuard();
  const nodeId = 'paint-rollback';
  let store = { title: 'original', paintSignature: 'old' };
  const apply = (data) => { store = { ...store, ...data }; };
  await assert.rejects(commitPaintNodePersistence({
    nodeId,
    revision: 1,
    guard,
    beforeApply: async () => { throw new Error('图层保存失败。'); },
    readPrevious: () => store,
    nextData: { title: 'uploaded', paintSignature: 'new' },
    apply,
    persist: async () => { throw new Error('should not persist'); },
  }), /图层保存失败/);
  assert.equal(store.title, 'original');

  await assert.rejects(commitPaintNodePersistence({
    nodeId,
    revision: 2,
    guard,
    readPrevious: () => store,
    nextData: { title: 'applied', paintSignature: 'applied' },
    apply,
    persist: async () => { throw Object.assign(new Error('项目保存失败'), { code: 'IO' }); },
  }), /项目保存失败/);
  assert.deepEqual(store, { title: 'original', paintSignature: 'old' });

  const gate = deferred();
  let started = false;
  const slow = commitPaintNodePersistence({
    nodeId,
    revision: 3,
    guard,
    readPrevious: () => store,
    nextData: { title: 'three', paintSignature: 'three' },
    apply,
    persist: async () => { started = true; await gate.promise; },
  });
  await tick();
  assert.equal(started, true);
  assert.equal(store.title, 'three');
  const newer = commitPaintNodePersistence({
    nodeId,
    revision: 4,
    guard,
    readPrevious: () => store,
    nextData: { title: 'four', paintSignature: 'four' },
    apply,
    persist: async () => {},
  });
  gate.resolve();
  await slow;
  await newer;
  assert.equal(store.title, 'four');
  assert.equal(store.paintSignature, 'four');

  await assert.rejects(commitPaintNodePersistence({
    nodeId,
    revision: 3,
    guard,
    readPrevious: () => store,
    nextData: { title: 'stale', paintSignature: 'stale' },
    apply,
    persist: async () => { throw new Error('older persist should not run'); },
  }), (error) => error.code === 'PAINT_SAVE_SUPERSEDED');
  assert.equal(store.title, 'four');
});

test('a latched project save is retried, and conflicts or deferred saves are not treated as a discard', () => {
  assert.deepEqual(paintProjectPersistPlan(0, new Error('磁盘已满')), { retry: true, again: true, wait: false });
  assert.deepEqual(paintProjectPersistPlan(1, Object.assign(new Error('等待'), { code: 'SAVE_DEFERRED' })), { retry: false, again: true, wait: true });
  assert.deepEqual(paintProjectPersistPlan(0, Object.assign(new Error('冲突'), { code: 'REVISION_CONFLICT' })), { retry: false, again: false, wait: false });
  assert.deepEqual(paintProjectPersistPlan(2, Object.assign(new Error('冲突'), { status: 409 })), { retry: false, again: false, wait: false });
  assert.deepEqual(paintProjectPersistPlan(3, new Error('最后一次')), { retry: false, again: false, wait: false });
});

test('the paint editor and its parent use the save guard without locking a stroke', () => {
  const editor = readFileSync(new URL('./src/PaintEditor.jsx', import.meta.url), 'utf8');
  const parent = readFileSync(new URL('./src/CanvasWorkbench.jsx', import.meta.url), 'utf8');
  const pointer = editor.slice(editor.indexOf('const onPointerDown = '), editor.indexOf('const onPointerMove = '));
  const save = editor.slice(editor.indexOf('const save = () => {'), editor.indexOf('saveRef.current = save;'));
  assert.equal(pointer.includes('saving'), false);
  assert.match(pointer, /if \(readOnly \|\| !readyRef\.current\) return;/);
  assert.match(save, /save\(\{ force: true \}\)/);
  assert.doesNotMatch(save, /endStroke|endDrawRef/);
  assert.match(editor, /capturePaintSnapshot\(/);
  assert.match(editor, /bindPaintClose\(/);
  assert.match(editor, /handleCloseGuard\('escape'\)/);
  assert.match(editor, /data-testid="paint-close-discard-confirm"/);
  for (const name of ['commitPixels', 'commitDoc', 'replaceDoc', 'undo', 'redo', 'updatePaper']) {
    assert.match(editor, new RegExp(`const ${name} =[\\s\\S]*?markEdited\\(\\)`));
  }
  assert.match(parent, /commitPaintNodePersistence\(/);
  assert.match(parent, /paintProjectPersistPlan\(/);
  assert.match(editor, /requestClose/);
  assert.match(editor, /有未保存更改 \(Ctrl\+S\)/);
});

test('pixel sessions include an open stroke and ignore pan or selection drags', () => {
  assert.equal(isPaintPixelSession(null), false);
  assert.equal(isPaintPixelSession({ kind: 'pan' }), false);
  assert.equal(isPaintPixelSession({ kind: 'select-rect' }), false);
  assert.equal(isPaintPixelSession({ kind: 'brush' }), true);
  assert.equal(isPaintPixelSession({ kind: 'geometry' }), true);
  assert.equal(isPaintPixelSession({ kind: 'move' }), true);
  assert.equal(isPaintPixelSession({ kind: 'smudge', session: null }), true);
  assert.equal(isPaintPixelSession({ kind: 'pan', session: {} }), true);
});
