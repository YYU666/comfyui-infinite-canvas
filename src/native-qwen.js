import { buildQwen21EditWorkflow } from './workbench-api.js';

const PROJECT_PICTURE = /^(?:assets\/[a-f0-9]{64}\.(?:png|jpe?g|webp)|outputs\/(?:H3_Image|Qwen21_Image)_[a-f0-9]{32}\.png)$/;
export const QWEN_NATIVE_REFERENCE_PROFILE = 'reference-reuse-v1';
export const QWEN_SPEED_MODES = ['standard', 'fast'];

export function normalizeQwenSpeedMode(value) {
  if (value == null || value === '') return 'standard';
  if (value === 'standard' || value === 'fast') return value;
  throw new Error('Qwen 推理速度档位仅支持 standard（标准保真）或 fast（极速 FBCache）。');
}

export function isNativeQwenNode(data) {
  return data?.mode === 'qwenEdit' && (!data.qwenModel || data.qwenModel === 'standard');
}

export function planNativeQwenModel(data, requested, capability) {
  if (!isNativeQwenNode({ ...data, qwenModel: requested ?? data.qwenModel })) {
    throw new Error('此实例仅接入独立 Qwen 2.1 标准版。');
  }
  if (!capability?.ready) throw new Error('独立 Qwen 尚未就绪：' + (capability?.missing?.join('、') || '未配置执行器'));
  const changed = Boolean(requested && data.qwenModel !== 'standard');
  return { ok: true, offline: false, field: 'qwenModel', model: 'standard', taskType: 'qwenEdit', changed,
    announcement: '独立 Qwen 2.1 标准版', patch: requested ? { qwenModel: 'standard', modelLockedByUser: true } : {} };
}

export function prepareNativeQwen({ data, refs, mask, projectId, requestId, random = Math.random }) {
  if (!isNativeQwenNode(data)) throw new Error('此实例仅接入独立 Qwen 2.1 标准版。');
  if (data.shotId) throw new Error('统一模式暂不支持镜头 Take 归档。');
  if (data.qwenRefResolution != null && (!Number.isInteger(Number(data.qwenRefResolution)) || Number(data.qwenRefResolution) < 0 || Number(data.qwenRefResolution) > 4096)) throw new Error('Qwen 参考精度无效。');
  if (data.qwenCacheDevice === 'cpu') throw new Error('独立 Qwen 2.1 不兼容旧 CPU 参考缓存。原设置和成品已保留。');
  if (data.qwenMaskCrop || data.qwenSourceCrop) throw new Error('独立 Qwen 2.1 暂不支持局部放大裁切。');
  const maskAsset = mask?.data?.assetPath;
  if (mask && !/^assets\/[a-f0-9]{64}\.png$/.test(maskAsset || '')) throw new Error('请先将局部遮罩保存为项目 PNG。');
  if (Number(data.qwenSteps ?? 40) !== 40) throw new Error('独立 Qwen 2.1 标准版仅支持 40 步。');
  const speedMode = normalizeQwenSpeedMode(data.qwenSpeedMode);
  if (data.imageLora === 'qwen21Realism' && !Number.isFinite(Number(data.loraStrength ?? .6))) throw new Error('Qwen LoRA 强度无效。');
  if (data.imageLora && !['none', 'qwen21Realism'].includes(data.imageLora)) throw new Error('该 LoRA 不适用于独立 Qwen 2.1。');
  const prefix = '/api/projects/' + projectId + '/';
  const references = refs.map(ref => {
    const { assetPath, url, kind, title, slot } = ref.data;
    const name = assetPath || (url?.startsWith(prefix) ? url.slice(prefix.length) : '');
    if (!PROJECT_PICTURE.test(name)) throw new Error('请先把「' + (title || '参考图') + '」保存到当前项目。');
    return { id: ref.id, kind, title, slot, name };
  });
  const pending = data.nativeQwenUnconfirmed ? data.nativeQwenRun : null;
  const seed = data.randomSeed ? (pending?.seed ?? Math.floor(random() * 2147483647)) : Number(data.seed ?? 42);
  if (!Number.isSafeInteger(seed) || seed < 0) throw new Error('Qwen 种子必须是非负整数。');
  const workflow = buildQwen21EditWorkflow({ ...data, seed, references });
  if (data.qwenNativeProfile === QWEN_NATIVE_REFERENCE_PROFILE) {
    workflow.save.inputs.filename_prefix = 'image/RefMuse_Qwen21Native';
  }
  const inputs = workflow.encode.inputs;
  const ordered = references.map((_, index) => workflow[inputs['images.image_' + (index + 1)][0]].inputs.image);
  const marker = { id: pending?.id ?? requestId, seed, prompt: inputs.prompt, resolution: inputs.resolution,
    references: ordered, loraStrength: workflow.realism?.inputs.strength_model ?? null,
    ...(data.qwenNativeProfile === QWEN_NATIVE_REFERENCE_PROFILE ? { qwenNativeProfile: data.qwenNativeProfile } : {}),
    ...(maskAsset ? { maskAsset } : {}),
    ...(speedMode !== 'standard' ? { qwenSpeedMode: speedMode } : {}) };
  if (maskAsset) workflow.paintMask = { asset: maskAsset };
  if (speedMode !== 'standard') workflow.speedMode = { mode: speedMode };
  if (pending && (pending.seed !== seed || pending.prompt !== marker.prompt || pending.resolution !== marker.resolution || pending.loraStrength !== marker.loraStrength ||
      pending.qwenNativeProfile !== marker.qwenNativeProfile || pending.maskAsset !== maskAsset ||
      (pending.qwenSpeedMode || 'standard') !== speedMode ||
      ordered.length !== pending.references.length || ordered.some((name, index) => name !== pending.references[index]))) {
    throw new Error('原提交尚待确认。请在后台队列核对原作业后再修改配方。');
  }
  return { workflow, marker };
}
