export const KREA_TURBO = 'krea2OfficialTurbo';
export const KREA_TURBO_LABEL = 'Krea 2 官方 Turbo FP8';
const RECIPE = 'krea2-official-turbo-fp8-txt2img-v1';

export function isNativeKreaTurbo(data) {
  return data?.mode === 'image' && data.imageModel === KREA_TURBO;
}

export function nativeKreaIssue(capability) {
  if (!capability?.enabled) return '未启用独立官方 Krea 2 Turbo。';
  return capability.ready ? null : capability.reason || '官方 Krea 2 Turbo 权重校验未通过。';
}

export function selectNativeKreaTurbo() {
  return { imageModel: KREA_TURBO, ratio: '1:1', imageLora: 'none', modelLockedByUser: true, error: null };
}

export function planNativeKreaTurbo(data, model, capability) {
  if (!isNativeKreaTurbo({ ...data, imageModel: model ?? data.imageModel })) {
    throw new Error('独立文生图仅接受显式选择的官方 Krea 2 Turbo。');
  }
  const issue = nativeKreaIssue(capability);
  if (issue) throw new Error(issue);
  return { ok: true, field: 'imageModel', model: KREA_TURBO, taskType: 'image',
    announcement: KREA_TURBO_LABEL, changed: Boolean(model && data.imageModel !== model),
    patch: model ? selectNativeKreaTurbo() : {} };
}

export function prepareNativeKreaTurbo({ data, edges, nodeId, requestId, capability, random = Math.random }) {
  const issue = nativeKreaIssue(capability);
  if (issue) throw new Error(issue);
  if (!isNativeKreaTurbo(data) || data.ratio !== '1:1' || data.shotId || (data.imageLora || 'none') !== 'none' ||
      edges.some(edge => edge.target === nodeId && edge.targetHandle !== 'prompt')) {
    throw new Error('官方 Krea 2 Turbo 首验需要 768 × 768、无 LoRA 和无参考的文生图节点。');
  }
  const prompt = (data.prompt || '').trim();
  const pending = data.nativeQwenUnconfirmed ? data.nativeQwenRun : null;
  const seed = data.randomSeed ? (pending?.seed ?? Math.floor(random() * 2147483647)) : (data.seed ?? 42);
  if (!prompt || prompt.length > 100000 || !Number.isSafeInteger(seed) || seed < 0) throw new Error('官方 Krea 提示词或种子无效。');
  const marker = { id: pending?.id || requestId, model: KREA_TURBO, prompt, seed };
  if (pending && (Object.keys(pending).length !== Object.keys(marker).length ||
      Object.entries(marker).some(([key, value]) => pending[key] !== value))) {
    throw new Error('原提交尚待确认。请先核对已有作业再修改配方。');
  }
  return { marker, workflow: { nativeKrea2Turbo: { recipe: RECIPE, prompt, seed } } };
}
