// Paint save revisions, close choices, and parent persistence ordering.
// Synchronous snapshots and the close state machine live here so tests can
// drive them without a browser.

export function paintSaveSuperseded() {
  return Object.assign(new Error('绘画保存已被更新的修改取代。'), { code: 'PAINT_SAVE_SUPERSEDED' });
}

export function isPaintPixelSession(action) {
  if (!action) return false;
  return action.kind === 'brush' || action.kind === 'eraser' || action.kind === 'smudge'
    || action.kind === 'geometry' || action.kind === 'move' || Boolean(action.session);
}

function clonePixelBuffer(buffer) {
  if (!buffer) return null;
  if (typeof buffer.clone === 'function') return buffer.clone();
  throw new Error('图层像素无法复制。');
}

/** Copy the document and every layer's pixels in one synchronous turn. */
export function capturePaintSnapshot(doc, buffers, revision, { base = null } = {}) {
  const data = structuredClone(doc);
  const layers = data.layers.map((layer) => ({
    id: layer.id,
    buffer: clonePixelBuffer(buffers?.get?.(layer.id) || null),
  }));
  return {
    revision,
    data,
    layers,
    base: clonePixelBuffer(base),
  };
}

/**
 * Failed close-save choices. Escape and a repeated close never discard.
 * Discard happens only after an explicit arming step and a second confirm.
 */
export function reducePaintCloseGuard(state, event) {
  const current = { open: state?.open === true, armed: state?.armed === true };
  if (event === 'failed') return { open: true, armed: false, decision: null };
  if (!current.open) return { open: false, armed: false, decision: null };
  if (event === 'escape' || event === 'keep') return { open: false, armed: false, decision: 'keep' };
  if (event === 'retry') return { open: false, armed: false, decision: 'retry' };
  if (event === 'close') return { open: true, armed: current.armed, decision: null };
  if (event === 'arm-discard') return { open: true, armed: true, decision: null };
  if (event === 'confirm-discard') {
    if (!current.armed) return { open: true, armed: true, decision: null };
    return { open: false, armed: false, decision: 'discard' };
  }
  return { open: current.open, armed: current.armed, decision: null };
}

export function createPaintLanSaveTimer({ save, delay = 700, schedule, cancel }) {
  let timer = null;
  let token = 0;
  return {
    kick() {
      if (timer !== null) cancel(timer);
      const current = ++token;
      timer = schedule(() => {
        if (current !== token || timer === null) return;
        timer = null;
        save();
      }, delay);
      return timer;
    },
    /** Drop a pending LAN save. Edits already have revisions and are drained by close. */
    flush() {
      const pending = timer !== null;
      token += 1;
      if (timer !== null) cancel(timer);
      timer = null;
      return pending;
    },
  };
}

export function createPaintSaveController({
  capture,
  persist,
  prepare = null,
  endStroke = null,
  isStrokeOpen = null,
  readOnly = null,
  onAttemptStart = null,
  onAttemptEnd = null,
  onAwaitChoice = null,
  onChoiceResolved = null,
} = {}) {
  let editRevision = 0;
  let persistedRevision = 0;
  let forced = false;
  let pending = null;
  let closePromise = null;
  let choice = null;

  function currentStatus(saved) {
    const strokeOpen = Boolean(isStrokeOpen?.());
    return {
      ok: true,
      saved: Boolean(saved),
      revision: persistedRevision,
      dirty: editRevision !== persistedRevision || strokeOpen,
    };
  }

  function captureNow() {
    const revision = editRevision;
    const snapshot = capture(revision);
    if (!snapshot || snapshot.revision !== revision) throw new Error('绘画快照与修订不一致。');
    return snapshot;
  }

  async function perform() {
    // One catch-up per edit revision. A synchronous superseded rejection must
    // not spin, and there is no fixed attempt ceiling.
    let supersededCatchUp = null;
    while (forced || editRevision !== persistedRevision) {
      const forceThis = forced;
      forced = false;
      if (prepare) await prepare();
      if (!forceThis && editRevision === persistedRevision) break;
      const snapshot = captureNow();
      onAttemptStart?.();
      try {
        await persist(snapshot);
        if (snapshot.revision >= persistedRevision && snapshot.revision <= editRevision) persistedRevision = snapshot.revision;
        supersededCatchUp = null;
      } catch (error) {
        const newer = error?.code === 'PAINT_SAVE_SUPERSEDED' && editRevision > snapshot.revision;
        if (newer && supersededCatchUp !== editRevision) {
          supersededCatchUp = editRevision;
          continue;
        }
        throw error;
      } finally {
        onAttemptEnd?.();
      }
    }
    return currentStatus(true);
  }

  function ensure() {
    if (!pending) {
      let run;
      run = perform().finally(() => {
        if (pending === run) pending = null;
      });
      pending = run;
    }
    return pending;
  }

  function noteEdit() {
    editRevision += 1;
    return editRevision;
  }

  function save({ force = false } = {}) {
    if (readOnly?.()) return Promise.resolve(currentStatus(false));
    if (pending) return pending;
    if (force) forced = true;
    if (!force && editRevision === persistedRevision) return Promise.resolve(currentStatus(false));
    return ensure();
  }

  function choose(action) {
    if (!choice) return false;
    const decision = action === 'retry' || action === 'discard' || action === 'keep' ? action : 'keep';
    const resolve = choice.resolve;
    choice = null;
    onChoiceResolved?.(decision);
    resolve(decision);
    return true;
  }

  function waitForChoice(error) {
    if (choice) return choice.promise;
    let resolve;
    const promise = new Promise((accept) => { resolve = accept; });
    choice = { resolve, promise };
    onAwaitChoice?.(error);
    return promise;
  }

  function close() {
    if (closePromise) return closePromise;
    closePromise = (async () => {
      try {
        if (readOnly?.()) return { closed: true, discarded: false, revision: persistedRevision };
        while (true) {
          try {
            endStroke?.();
            // An explicit save of an already-clean document still has a promise.
            // Close must wait for it, including its failure choice, before returning.
            if (pending !== null || forced || editRevision !== persistedRevision) await ensure();
            endStroke?.();
            if (pending !== null || forced || editRevision !== persistedRevision) continue;
            if (isStrokeOpen?.()) throw new Error('绘画笔画尚未结束，不能关闭。');
            return { closed: true, discarded: false, revision: persistedRevision };
          } catch (error) {
            const action = await waitForChoice(error);
            if (action === 'keep') return { closed: false, discarded: false, revision: persistedRevision, error };
            if (action === 'discard') return { closed: true, discarded: true, revision: persistedRevision, error };
            // Retry the save that just failed, even when revisions were already equal.
            forced = true;
          }
        }
      } finally {
        closePromise = null;
      }
    })();
    return closePromise;
  }

  return {
    noteEdit,
    save,
    close,
    choose,
    get editRevision() { return editRevision; },
    get persistedRevision() { return persistedRevision; },
    get choosing() { return choice !== null; },
    get busy() { return pending !== null; },
    dirty() { return editRevision !== persistedRevision || Boolean(isStrokeOpen?.()); },
  };
}

/** Coalesce repeated close requests and call onClose only when the editor actually closes. */
export function bindPaintClose(controller, onClose) {
  let pending = null;
  return function requestClose() {
    if (pending) return pending;
    pending = controller.close().then((result) => {
      if (result?.closed) onClose?.(result);
      return result;
    }).finally(() => { pending = null; });
    return pending;
  };
}

export function createPaintPersistenceGuard() {
  let activeSession = null;
  const latest = new Map();

  return {
    activate(session) {
      activeSession = session;
      latest.clear();
    },
    begin(nodeId, revision, session = activeSession) {
      const superseded = () => session !== activeSession || revision < (latest.get(nodeId) ?? revision);
      const assertCurrent = () => {
        if (superseded()) throw paintSaveSuperseded();
      };
      assertCurrent();
      latest.set(nodeId, revision);
      return { superseded, commit: assertCurrent };
    },
  };
}

function copyNodeData(data) {
  if (!data || typeof data !== 'object') return data;
  const copy = { ...data };
  if (data.paper) copy.paper = { ...data.paper };
  if (data.localMask) copy.localMask = { ...data.localMask };
  if (Array.isArray(data.layers)) copy.layers = data.layers.map((layer) => ({ ...layer }));
  if (data.baseOverlay) copy.baseOverlay = { ...data.baseOverlay };
  return copy;
}

const persistenceTails = new Map();

/**
 * Apply a paint snapshot only after its uploads, and roll it back if project
 * persistence fails. Calls for one node run in order, so an older attempt
 * cannot finish on top of a newer revision.
 */
export async function commitPaintNodePersistence(args) {
  const nodeId = args.nodeId;
  const previous = persistenceTails.get(nodeId) || Promise.resolve();
  let release = () => {};
  const gate = new Promise((resolve) => { release = resolve; });
  const tail = previous.catch(() => {}).then(() => gate);
  persistenceTails.set(nodeId, tail);
  await previous.catch(() => {});
  try {
    return await runPaintNodePersistence(args);
  } finally {
    release();
    if (persistenceTails.get(nodeId) === tail) persistenceTails.delete(nodeId);
  }
}

async function runPaintNodePersistence({
  nodeId,
  revision,
  guard,
  session = null,
  recover = null,
  beforeApply = null,
  readPrevious,
  nextData,
  apply,
  persist,
}) {
  const ticket = guard.begin(nodeId, revision, session);
  if (ticket.superseded()) throw paintSaveSuperseded();
  // Clear a latched transient project failure before any asset upload.
  if (recover) {
    await recover(ticket);
    if (ticket.superseded()) throw paintSaveSuperseded();
  }
  if (beforeApply) await beforeApply(ticket);
  if (ticket.superseded()) throw paintSaveSuperseded();
  const previousData = copyNodeData(readPrevious());
  const produced = typeof nextData === 'function' ? nextData() : nextData;
  if (!produced) throw new Error('绘画保存缺少文档。');
  apply({ ...previousData, ...produced });
  try {
    if (ticket.superseded()) throw paintSaveSuperseded();
    await persist();
    if (ticket.superseded()) throw paintSaveSuperseded();
    ticket.commit();
    return { ok: true, revision };
  } catch (error) {
    if (error?.code !== 'PAINT_SAVE_SUPERSEDED' && !ticket.superseded()) apply(previousData);
    throw error;
  }
}

/** How the next project flush should recover after a paint persist error. */
export function paintProjectPersistPlan(attempt, error) {
  const conflict = error?.code === 'REVISION_CONFLICT' || error?.status === 409;
  if (conflict || attempt >= 3) return { retry: false, again: false, wait: false };
  const deferred = error?.code === 'SAVE_DEFERRED';
  return { retry: !deferred, again: true, wait: deferred };
}
