export const COMFY_ORIGIN = '/api/comfy';

let bootId = null;
let generation = 0;
let observation = 0;
const listeners = new Set();

export const comfyCapabilityGeneration = () => generation;
export const beginComfyObservation = () => ++observation;

export function subscribeComfyCapabilities(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function advanceGeneration() {
  generation++;
  for (const listener of listeners) listener();
}

export function observeComfyFeatures(flags, request = observation) {
  const next = flags?.server_boot_id;
  if (request !== observation || typeof next !== 'string' || !next) return;
  observation++;
  if (next !== bootId) {
    bootId = next;
    advanceGeneration();
  }
}

export async function refreshComfyInstance() {
  const request = beginComfyObservation();
  try {
    const response = await fetch(`${COMFY_ORIGIN}/features`, { cache: 'no-store', signal: AbortSignal.timeout(2500) });
    if (!response.ok && response.status !== 404) return;
    const flags = response.ok ? await response.json() : {};
    if (request !== observation) return;
    if (flags?.server_boot_id) observeComfyFeatures(flags);
    else if (bootId !== null) {
      bootId = null;
      advanceGeneration();
    }
  } catch { /* A failed probe does not identify a different instance. */ }
}

export function invalidateComfyCapabilities() {
  observation++;
  advanceGeneration();
}

export function comfyInput(node, field) {
  return node?.input?.required?.[field] ?? node?.input?.optional?.[field];
}

export function comfyOptions(field) {
  const choices = field?.[0] === 'COMBO' ? field[1]?.options : field?.[0];
  return Array.isArray(choices) ? choices : undefined;
}

export async function readComfyDefinitions(names, { fetchImpl = globalThis.fetch, origin = COMFY_ORIGIN } = {}) {
  for (;;) {
    const current = generation;
    try {
      const rows = await Promise.all(names.map(async (name) => {
        const response = await fetchImpl(`${origin}/object_info/${encodeURIComponent(name)}`, { cache: 'no-store' });
        if (response.status === 404) return [name, null];
        if (!response.ok) throw new Error('无法读取 ComfyUI 节点清单，请确认 ComfyUI 在线。');
        const body = await response.json();
        return [name, body?.[name] ?? null];
      }));
      if (current === generation) return Object.fromEntries(rows);
    } catch (error) {
      if (current === generation) throw error;
    }
  }
}
