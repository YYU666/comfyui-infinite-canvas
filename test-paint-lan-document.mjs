import assert from 'node:assert/strict';
import test from 'node:test';
import { createPaintChannel, mergePaintDocuments, wirePaintDocument } from './src/paint-lan-document.js';

const doc = pngBase64 => ({ title: '画作', paper: { width: 128, height: 96 },
  layers: [{ id: 'a', name: '底层', opacity: 100, visible: true, pngBase64 }] });
const initial = { sessionId: 's', version: 0, savedVersion: -1, document: doc('white') };
function setup(request, overrides = {}) {
  let drawing = initial.document;
  const channel = createPaintChannel({ tablet: false, initial, request, capture: () => drawing,
    decode: value => value, apply: value => { drawing = value; }, busy: () => false,
    changed() {}, mergePixels: (base, mine, theirs) => [base, mine, theirs].join('/'), ...overrides });
  return { channel, get drawing() { return drawing; }, draw(value) { drawing = value; channel.noteEdit(); } };
}

test('a lost reply retries the original write ID before publishing a subsequent stroke', async () => {
  const writes = [];
  const state = setup(async (path, body) => {
    writes.push(body);
    if (writes.length === 1) throw new Error('offline');
    return { ...initial, version: writes.length - 1, document: null };
  });
  state.draw(doc('first'));
  await assert.rejects(state.channel.tick(), /offline/);
  state.draw(doc('second'));
  assert.equal(await state.channel.flush(), 2);
  assert.equal(writes[0].writeId, writes[1].writeId);
  assert.notEqual(writes[1].writeId, writes[2].writeId);
  assert.equal(writes[2].document.layers[0].pngBase64, 'second');
});

test('a local stroke during remote PNG decoding prevents stale pixels replacing it', async () => {
  let release, entered;
  const paused = new Promise(r => { release = r; });
  const decoding = new Promise(r => { entered = r; });
  const state = setup(async () => ({ ...initial, version: 1, document: doc('remote') }), {
    decode: async value => { entered(); await paused; return value; },
  });
  const tick = state.channel.tick();
  await decoding;
  state.draw(doc('local'));
  release();
  await tick;
  assert.equal(state.drawing.layers[0].pngBase64, 'local');
  assert.equal(state.channel.cleanVersion, null);
});

test('a concurrent remote write merges before local confirmation at a later revision', async () => {
  let result;
  const state = setup(async (path, body) => {
    if (!body) return { ...initial, version: 1, document: doc('theirs') };
    if (!body.baseVersion) throw Object.assign(new Error('conflict'), { status: 409 });
    result = body.document;
    return { ...initial, version: 2 };
  });
  state.draw(doc('mine'));
  assert.equal(await state.channel.flush(), 2);
  assert.equal(result.layers[0].pngBase64, 'white/mine/theirs');
});

test('an obsolete session cannot claim a write or a durable save', async () => {
  const state = setup(async () => ({ ...initial, sessionId: 'replacement' }));
  state.draw(doc('mine'));
  await assert.rejects(state.channel.flush(), /会话/);
  await assert.rejects(state.channel.checkpoint(0), /会话/);
});

test('simultaneous deletion of a remotely changed layer preserves the local draft', async () => {
  const base = doc('old');
  const mine = { ...base, layers: [{ id: 'b', pngBase64: 'new' }] };
  await assert.rejects(mergePaintDocuments(base, mine, doc('newer')), /图层结构/);
});


test('an absent initial disk watermark cannot acknowledge the starting version', async () => {
  let acknowledged = false;
  const state = setup(async (path, body) => {
    assert.equal(path, '/api/paint/lan/document-saved');
    assert.equal(body.version, 0);
    acknowledged = true;
    return { ...initial, savedVersion: 0 };
  }, { initial: { ...initial, savedVersion: null } });
  await state.channel.checkpoint(0);
  assert.equal(acknowledged, true);
  state.channel.stop();
  await assert.rejects(state.channel.checkpoint(0), /结束/);
  await assert.rejects(state.channel.flush(), /结束/);
});

test('fill settings merge per field and an older client keeps the previous value', async () => {
  const paper = { width: 32, height: 32 };
  const layers = [{ id: 'ink', name: '线稿', visible: true, opacity: 100, pngBase64: 'png' }];
  const base = { title: '画作', paper, layers, fillSettings: { referenceMode: 'visible', referenceLayerId: '', closeGap: 0 } };
  const local = { ...base, fillSettings: { referenceMode: 'layer', referenceLayerId: 'ink', closeGap: 0 } };
  const remote = { ...base, fillSettings: { referenceMode: 'visible', referenceLayerId: '', closeGap: 3 } };
  const merged = await mergePaintDocuments(base, local, remote, async () => 'unused');
  assert.deepEqual(merged.fillSettings, { referenceMode: 'layer', referenceLayerId: 'ink', closeGap: 3 });
  const renamedReference = { ...local, fillSettings: { ...local.fillSettings, referenceLayerId:'ink2' } };
  const activeOnly = { ...local, fillSettings: {referenceMode:'active', referenceLayerId:'', closeGap:2} };
  const twoRefs = [ ...layers, { ...layers[0], id:'ink2' } ];
  const candidates = [local, renamedReference, activeOnly].map(value => ({ ...value, layers:twoRefs }));
  const competing = await mergePaintDocuments(...candidates, async () => 'unused');
  assert.deepEqual(competing.fillSettings, {referenceMode:'layer', referenceLayerId:'ink2', closeGap:2});
  const deleted = { ...candidates[0], layers };
  const withoutReference = await mergePaintDocuments(candidates[0], candidates[1], deleted, async () => 'unused');
  assert.deepEqual(withoutReference.fillSettings, {referenceMode:'visible', referenceLayerId:'', closeGap:0});
  const older = { title: '画作', paper, layers };
  const kept = await mergePaintDocuments(base, older, remote, async () => 'unused');
  assert.deepEqual(kept.fillSettings, remote.fillSettings);
  const bothOld = await mergePaintDocuments(base, older, { ...older, title: '远端' }, async () => 'unused');
  assert.deepEqual(bothOld.fillSettings, base.fillSettings);
  assert.equal(bothOld.title, '远端');
  const wire = await wirePaintDocument(
    { ...base, fillSettings: local.fillSettings, layers: [{ id: 'ink', name: '线稿', visible: false, opacity: 40, blendMode: 'multiply', alphaLock: true, clippingMask: false }] },
    new Map([['ink', 'buffer']]),
    async (buffer) => buffer,
  );
  assert.equal(wire.fillSettings.referenceLayerId, 'ink');
  assert.equal(wire.layers[0].pngBase64, 'buffer');
  assert.equal(wire.layers[0].visible, false);
});

test('closing a session while PNG encoding is pending cannot publish', async () => {
  let release;
  const encoded = new Promise(resolve => { release = resolve; });
  const state = setup(() => assert.fail('closed session uploaded a document'), { capture: () => encoded });
  state.draw(doc('mine'));
  const tick = state.channel.tick();
  state.channel.stop();
  release(doc('mine'));
  await tick;
  assert.equal(state.channel.cleanVersion, null);
});


test('LAN keeps a group edit alongside remote pixels and requires reconciliation for competing groups', async () => {
  const base = { ...doc('original'), layerGroups: [] };
  const group = { id: 'group-1', name: '组', layerIds: ['a'] };
  const grouped = { ...base, layerGroups: [group] };
  const remote = { ...doc('painted'), layerGroups: [] };
  const merged = await mergePaintDocuments(base, grouped, remote);
  assert.deepEqual(merged.layerGroups, [group]);
  assert.equal(merged.layers[0].pngBase64, 'painted');

  const otherGroup = { ...base, layerGroups: [{ ...group, name: '另一个组' }] };
  await assert.rejects(mergePaintDocuments(base, grouped, otherGroup), /两端同时/);
  const wire = await wirePaintDocument({ ...grouped, layerGroups: [] }, new Map(), () => '');
  assert.deepEqual(wire.layerGroups, []);
});


test('LAN canonicalizes default group flags and transmits explicit unlock and show', async () => {
  const group = { id: 'group-1', name: '分组', layerIds: ['a'] };
  const base = { ...doc('original'), layerGroups: [{ ...group, visible: true, locked: false }] };
  const hidden = { ...base, layerGroups: [{ ...group, visible: false, locked: true }] };
  const remote = { ...doc('pixels'), layerGroups: [group] };
  const merged = await mergePaintDocuments(base, hidden, remote);
  assert.deepEqual(merged.layerGroups, hidden.layerGroups);
  assert.equal(merged.layers[0].pngBase64, 'pixels');
  const wire = await wirePaintDocument({ ...base, layerGroups: [group] }, new Map(), () => '');
  assert.deepEqual(wire.layerGroups, base.layerGroups.map(group => ({ ...group, opacity: 100, blendMode: 'passthrough' })));
});


test('LAN preserves nested groups when the other end changes only pixels', async () => {
  const outer = { id: 'outer', name: '服装', layerIds: ['a'] };
  const inner = { id: 'inner', name: '高光', layerIds: ['a'], parentId: 'outer', visible: false };
  const base = { ...doc('original'), layerGroups: [outer] };
  const nested = { ...base, layerGroups: [outer, inner] };
  const other = { ...doc('painted'), layerGroups: [outer] };
  const merged = await mergePaintDocuments(base, nested, other);
  assert.deepEqual(merged.layerGroups, [outer, inner]);
  assert.equal(merged.layers[0].pngBase64, 'painted');
  const wire = await wirePaintDocument(nested, new Map(), () => '');
  assert.equal(wire.layerGroups[1].parentId, 'outer');
});
