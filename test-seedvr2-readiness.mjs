import assert from 'node:assert/strict';
import { test } from 'node:test';
import { probeLocalConnection } from './src/local-connection.js';
import { SEEDVR2_EXECUTOR, SEEDVR2_MODEL, SEEDVR2_RECIPE } from './src/native-seedvr2-image.js';

const exact = { registered: true, preflight: true, recipe: SEEDVR2_RECIPE, model: SEEDVR2_MODEL };

async function probe(capability, runtimeMode = 'unified-native') {
  const requests = [];
  const status = await probeLocalConnection({
    fetchImpl: async url => {
      requests.push(url);
      if (url === '/api/health') return Response.json({ ok: true, runtimeMode, executors: { [SEEDVR2_EXECUTOR]: capability } });
      if (url === '/api/comfy/system_stats' || url === '/api/hardware-metrics') return Response.json({});
      throw new Error(url);
    },
  });
  return { status, requests };
}

test('independent SeedVR2 needs confirmed preflight for the exact 3B recipe', async () => {
  for (const cap of [undefined, {...exact, registered: false}, {...exact, preflight: undefined},
    {...exact, preflight: 'true'}, {...exact, preflight: false, reason: '权重摘要不符'},
    {...exact, recipe: 'unknown-recipe'}, {...exact, model: 'seedvr2_7b'}]) {
    const {status, requests} = await probe(cap);
    assert.equal(status.nativeSeedvr2.ready, false);
    assert.ok(!requests.some(url => url.startsWith('/api/comfy')));
  }
  const {status, requests} = await probe(exact);
  assert.equal(status.nativeSeedvr2.ready, true);
  assert.equal(status.online, false);
  assert.deepEqual(requests, ['/api/health', '/api/hardware-metrics']);
});

test('legacy mode keeps its own path and does not consume independent SeedVR2 health fields', async () => {
  const {status, requests} = await probe(exact, 'comfy-legacy');
  assert.equal(status.nativeSeedvr2, undefined);
  assert.equal(status.online, true);
  assert.ok(requests.includes('/api/comfy/system_stats'));
});
