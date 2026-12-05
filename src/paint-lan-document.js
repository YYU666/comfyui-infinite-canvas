import { normalizeFillSettings, normalizePaintMask } from './paint-document.js';
import { normalizeLayerGroups } from './paint-layer-groups.js';

// Both editor entry points exchange editable layers. Only the desktop acknowledges disk writes.
export async function lanJson(path, body) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 15000);
  try {
    const response = await fetch(path, {
      credentials: 'same-origin', cache: 'no-store', signal: abort.signal,
      ...(body === undefined ? {} : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.message || '画板连接中断，请检查电脑上的画板。'), { status: response.status });
    return data;
  } finally { clearTimeout(timer); }
}

const wireGroups = groups => groups.map(group => ({
  ...group, visible: group.visible !== false, locked: group.locked === true,
  opacity: group.opacity ?? 100, blendMode: group.blendMode ?? 'passthrough',
}));

export function wirePaintDocument(doc, buffers, encode) {
  const { title, paper, outputMode, baseOverlay, maskOverlayColor, swatches, activeLayerId, fillSettings, layerGroups, localMask } = doc;
  // encode takes its pixel copy synchronously before returning a promise.
  const layers = doc.layers.map(async ({ id, name, visible, opacity, blendMode, alphaLock, clippingMask }) =>
    ({ id, name, visible, opacity, blendMode, alphaLock, clippingMask, pngBase64: await encode(buffers.get(id)) }));
  return Promise.all(layers).then(layers => ({ title, paper, outputMode, baseOverlay, maskOverlayColor, swatches, activeLayerId, fillSettings, layers,
    ...(layerGroups === undefined ? {} : { layerGroups: wireGroups(layerGroups) }),
    ...(localMask === undefined ? {} : { localMask: localMask ? {
      layerId: localMask.layerId, inverted: localMask.inverted, feather: localMask.feather,
    } : null }) }));
}

const equal = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const conflict = () => new Error('两端同时更改了图层结构。请保留当前画板，导出本地副本后重新连接。');
// The mode and named layer form one choice. The gap slider is independent.
function mergeFillSettings(base, local, remote) {
  const previous = base.fillSettings;
  const mine = local.fillSettings;
  const theirs = remote.fillSettings;
  if (!mine || !theirs) return mine || theirs || previous;
  const choseReference = mine.referenceMode !== previous?.referenceMode
    || mine.referenceLayerId !== previous?.referenceLayerId;
  const reference = choseReference ? mine : theirs;
  return {
    referenceMode: reference.referenceMode,
    referenceLayerId: reference.referenceLayerId,
    closeGap: mine.closeGap === previous?.closeGap ? theirs.closeGap : mine.closeGap,
  };
}

export async function mergePaintDocuments(base, local, remote, combinePixels) {
  const ids = doc => doc.layers.map(layer => layer.id);
  const size = doc => [doc.paper.width, doc.paper.height];
  if ((!equal(size(base), size(remote)) || !equal(size(base), size(local))) && !equal(local, remote)) throw conflict();
  let order = ids(local);
  if (equal(order, ids(base))) order = ids(remote);
  else if (!equal(ids(remote), ids(base)) && !equal(order, ids(remote))) throw conflict();
  const properties = (b, l, r) => Object.fromEntries(Object.keys(l).map(key => [key, equal(l[key], b[key]) ? r[key] : l[key]]));
  const layers = [];
  for (const id of new Set([...ids(base), ...order])) {
    const [b, l, r] = [base, local, remote].map(doc => doc.layers.find(item => item.id === id));
    if (!order.includes(id)) {
      if ((l && !equal(l,b)) || (r && !equal(r,b))) throw conflict();
      continue;
    }
    if (!b || !l || !r) {
      if (l && r && !equal(l,r)) throw conflict();
      layers.push(l || r);
      continue;
    }
    const layer = properties(b,l,r);
    if (l.pngBase64 !== b.pngBase64 && r.pngBase64 !== b.pngBase64 && l.pngBase64 !== r.pngBase64)
      layer.pngBase64 = await combinePixels(b.pngBase64, l.pngBase64, r.pngBase64);
    layers.push(layer);
  }
  const result = properties(base, local, remote);
  for (const key of ['paper', 'baseOverlay']) {
    if (base[key] && local[key] && remote[key]) result[key] = properties(base[key], local[key], remote[key]);
  }
  const fillSettings = mergeFillSettings(base, local, remote);
  const merged = { ...result, layers: order.map(id => layers.find(layer => layer.id === id)) };
  if ('localMask' in local || 'localMask' in remote) {
    const mask = normalizePaintMask(equal(local.localMask, base.localMask) ? remote.localMask : local.localMask, merged.layers);
    merged.localMask = mask ? { layerId: mask.layerId, inverted: mask.inverted, feather: mask.feather } : null;
  }
  if (fillSettings) merged.fillSettings = normalizeFillSettings(fillSettings, merged.layers);
  else delete merged.fillSettings;
  const before = normalizeLayerGroups(base.layerGroups, base.layers);
  const mine = normalizeLayerGroups(local.layerGroups, local.layers);
  const theirs = normalizeLayerGroups(remote.layerGroups, remote.layers);
  if (!equal(mine, before) && !equal(theirs, before) && !equal(mine, theirs)) throw conflict();
  if (base.layerGroups || local.layerGroups || remote.layerGroups) {
    const groups = equal(mine, before) ? theirs : mine;
    const normalized = normalizeLayerGroups(groups, merged.layers);
    if (normalized.length < groups.filter(group => group.layerIds.some(id => order.includes(id))).length) throw conflict();
    merged.layerGroups = normalized;
  }
  return merged;
}

export function createPaintChannel({ tablet, initial, capture, decode, apply, busy, changed, mergePixels, request = lanJson }) {
  const path = tablet ? '/api/lan/document' : '/api/paint/lan/document';
  const sessionId = initial.sessionId;
  let version = initial.version, baseline = initial.document, durable = initial.savedVersion ?? -1;
  let lastSaveRequest = 0;
  let serial = 0, sent = 0, pending = null, queued = null, stopped = false;
  const check = reply => {
    if (stopped || reply.sessionId !== sessionId) throw new Error('局域网画板会话已结束。');
    durable = Math.max(durable, reply.savedVersion ?? -1);
    return reply;
  };
  async function sync() {
    if (stopped || busy()) return;
    if (serial !== sent || pending) {
      if (!pending) {
        const edit = serial;
        const document = await capture();
        if (stopped || busy() || edit !== serial) return;
        pending = { edit, body: { document, sessionId, baseVersion: version, writeId: 'w-' + Date.now().toString(36) + Math.random().toString(36).slice(2) } };
      }
      try {
        const result = check(await request(path, pending.body));
        version = result.version;
        baseline = pending.body.document;
        sent = pending.edit;
        pending = null;
        if (!tablet) changed();
        return;
      } catch (error) {
        if (error.status !== 409) {
          if (error.status >= 400 && error.status < 500) pending = null;
          throw error;
        }
        pending = null;
      }
    }
    const edit = serial;
    const reply = check(await request(path + '?since=' + version));
    if (!reply.document) {
      if (!tablet && durable < version && Date.now() - lastSaveRequest >= 5000) {
        lastSaveRequest = Date.now();
        changed();
      }
      return;
    }
    if (stopped || busy() || edit !== serial) return;
    let document = reply.document;
    const merging = sent !== serial;
    if (merging) document = await mergePaintDocuments(baseline, await capture(), document, mergePixels);
    const decoded = await decode(document);
    if (stopped || busy() || edit !== serial) return;
    apply(document, decoded);
    baseline = reply.document;
    version = reply.version;
    if (!tablet) changed();
  }
  function tick() {
    if (!queued) queued = sync().finally(() => { queued = null; });
    return queued;
  }
  return {
    noteEdit() { serial++; },
    tick,
    stop() { stopped = true; },
    async flush() {
      for (let retry = 0; retry < 5; retry++) {
        if (stopped) throw new Error('局域网画板会话已结束。');
        if (busy()) throw new Error('请先结束当前操作，再保存画板。');
        await tick();
        if (!stopped && sent === serial && !pending) return version;
      }
      throw new Error('两端仍在编辑，请稍后再保存。');
    },
    get cleanVersion() { return sent === serial && !pending ? version : null; },
    async checkpoint(v) {
      if (stopped) throw new Error('局域网画板会话已结束。');
      if (v == null) throw new Error('画板有新修改，请重试保存。');
      if (durable >= v) return;
      if (!tablet) {
        check(await request('/api/paint/lan/document-saved', { sessionId, version: v }));
        return;
      }
      for (let n = 0; n < 40; n++) {
        check(await request(path + '?since=' + Number.MAX_SAFE_INTEGER));
        if (durable >= v) return;
        await new Promise(resolve => setTimeout(resolve, 300));
      }
      throw new Error('电脑尚未确认保存，请保持两端画板开启并重试。');
    },
  };
}
