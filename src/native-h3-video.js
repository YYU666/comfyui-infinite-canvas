import { buildWorkflow, enqueueGeneration } from './workbench-api.js';
import { assetUrl } from './project-store-http.js';

export const H3_VIDEO_EXECUTOR = 'native-h3-video';
export const H3_VIDEO_RECIPE = 'h3-fl2va-text-480p-8step-v1';
export const PIKA_FIRST_RECIPE = 'pika-h3-flex-fl2va-first-480p-6step-v1';
export const PIKA_MOTION_RECIPE = 'pika-h3-flex-ref2va-motion-480p-6step-v1';
export const PI_H3_RECIPE = 'pi-h3-1.5-fl2va-first-480p-4step-v1';
export const VIDEO_RECIPES = {
  [H3_VIDEO_RECIPE]: { mode: 'text', label: 'H3 文生 · 八步', kinds: [], handles: [] },
  [PIKA_FIRST_RECIPE]: { mode: 'frames', label: 'Pika 首帧 · 六步', kinds: ['image'], handles: ['first'] },
  [PIKA_MOTION_RECIPE]: { mode: 'reference', label: 'Pika 动作参考 · 六步', kinds: ['image', 'video', 'audio'], handles: ['references'] },
  [PI_H3_RECIPE]: { mode: 'frames', label: 'pi-H3 1.5 首帧 · 四步', kinds: ['image'], handles: ['first'] },
};

export function selectedVideoRecipe(data) {
  return data.nativeVideoRecipe || Object.keys(VIDEO_RECIPES).find(key => VIDEO_RECIPES[key].mode === data.mode);
}

export function supportsNativeVideo(server, recipe = H3_VIDEO_RECIPE) {
  const slot = server.executors?.[H3_VIDEO_EXECUTOR];
  return Boolean(server.backendOnline && server.unifiedNative && slot?.registered
    && (slot.recipes ? slot.recipes[recipe]?.ready : slot.recipe === recipe));
}

export function nativeVideoUnavailableReason(server, recipe = H3_VIDEO_RECIPE) {
  if (!server.unifiedNative || !server.backendOnline || supportsNativeVideo(server, recipe)) return null;
  const slot = server.executors?.[H3_VIDEO_EXECUTOR];
  return slot?.recipes?.[recipe]?.reason || slot?.reason || '独立 H3 视频配方尚未就绪。';
}

export async function cancelNativeVideoRequest(projectId, nodeId, requestId) {
  const response = await fetch('/api/queue', { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'cancelNativeVideoRequest', projectId, nodeId, requestId }) });
  const job = await response.json();
  if (!response.ok) throw new Error(job.message || '无法确认取消本次视频生成。');
  return job;
}

async function bindAsset(ref, projectId) {
  const path = ref.data.assetPath;
  if (typeof path !== 'string' || !/^(assets|outputs)\/[^/]+$/.test(path)) throw new Error('请选择已保存到当前项目的素材。');
  let digest = /^assets\/([a-f0-9]{64})\./.exec(path)?.[1];
  if (!digest) {
    const response = await fetch(assetUrl(projectId, path));
    if (!response.ok) throw new Error('无法读取当前项目素材。');
    const hash = await crypto.subtle.digest('SHA-256', await response.arrayBuffer());
    digest = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
  }
  return { sourceNodeId: ref.id, assetPath: path, sha256: digest };
}

// Shared by the original generate button and the registered canvas_generate_node command.
export async function submitNativeVideo({ server, node, edges, references = [], projectId, clientId, saveIntent, assertCurrent }) {
  const data = node.data;
  const recipeId = selectedVideoRecipe(data);
  const selected = VIDEO_RECIPES[recipeId];
  if (!selected) throw new Error('此视频节点暂无独立执行配方。');
  if (!supportsNativeVideo(server, recipeId)) throw new Error(nativeVideoUnavailableReason(server, recipeId) || '独立视频配方尚未就绪。');
  const text = recipeId === H3_VIDEO_RECIPE;
  const incoming = edges.filter(edge => edge.target === node.id && edge.targetHandle !== 'prompt');
  if (node.type !== 'generator' || data.mode !== selected.mode || !['16:9', ...(!text ? ['9:16'] : [])].includes(data.ratio)
      || data.resolution !== '480P' || Number(data.duration) !== 5 || (text && data.turbo !== true)) {
    throw new Error('此独立配方使用 480P、界面 5 秒和对应的横竖画幅。');
  }
  if (incoming.length !== selected.kinds.length || incoming.some(edge => !selected.handles.includes(edge.targetHandle))) {
    throw new Error(text ? 'H3 八步文生视频只接收提示词。' : '请连接单张首帧，或按配方接入人物图片、动作视频和原曲各一份。');
  }
  if (data.shotId) throw new Error('统一模式暂不支持镜头 Take 归档，请在独立文生视频节点提交。');
  const seed = data.randomSeed ? Math.floor(Math.random() * 2147483647) : Number(data.seed ?? 42);
  if (!data.prompt?.trim() || !Number.isSafeInteger(seed) || seed < 0) throw new Error('提示词或种子无效。');
  const requestId = crypto.randomUUID().replaceAll('-', '');
  const inputs = {};
  for (const kind of selected.kinds) {
    const matches = references.filter(ref => ref.type === 'media' && ref.data.kind === kind);
    if (matches.length !== 1) throw new Error('请按配方连接唯一的 ' + kind + ' 素材。');
    inputs[kind] = await bindAsset(matches[0], projectId);
  }
  assertCurrent();
  const workflow = text ? buildWorkflow({ ...data, seed })
    : { nativeVideoRecipe: recipeId, prompt: data.prompt.trim(), seed, ratio: data.ratio, inputs };
  await saveIntent({ nativeVideoRequestId: requestId, nativeVideoRecipe: recipeId, turbo: text,
    seed, status: 'uploading', stage: '正在提交独立 H3 视频',
    error: null, progress: 0, queueJobId: null, promptId: null });
  assertCurrent();
  return enqueueGeneration({ projectId, nodeId: node.id, clientId, workflow, requestId,
    executor: H3_VIDEO_EXECUTOR, promptDialect: 'h3-video-v2' });
}
