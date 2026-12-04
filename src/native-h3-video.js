import { buildWorkflow, enqueueGeneration } from './workbench-api.js';

export const H3_VIDEO_EXECUTOR = 'native-h3-video';
export const H3_VIDEO_RECIPE = 'h3-fl2va-text-480p-8step-v1';

export function supportsNativeVideo(server) {
  const slot = server.executors?.[H3_VIDEO_EXECUTOR];
  return Boolean(server.backendOnline && server.unifiedNative && slot?.registered && slot.recipe === H3_VIDEO_RECIPE);
}

export function nativeVideoUnavailableReason(server) {
  if (!server.unifiedNative || !server.backendOnline || supportsNativeVideo(server)) return null;
  return server.executors?.[H3_VIDEO_EXECUTOR]?.reason || '独立 H3 八步配方尚未就绪。';
}

// Shared by the original generate button and the registered canvas_generate_node command.
export async function submitNativeVideo({ server, node, edges, projectId, clientId, saveIntent, assertCurrent }) {
  const data = node.data;
  if (!supportsNativeVideo(server)) throw new Error(nativeVideoUnavailableReason(server) || '独立 H3 八步配方尚未就绪。');
  if (node.type !== 'generator' || data.mode !== 'text' || data.ratio !== '16:9' || data.resolution !== '480P'
      || Number(data.duration) !== 5 || data.turbo !== true || edges.some(e => e.target === node.id && e.targetHandle !== 'prompt')) {
    throw new Error('此独立配方需要纯文本、480P、16:9、5 秒和 Turbo 八步。');
  }
  if (data.shotId) throw new Error('统一模式暂不支持镜头 Take 归档，请在独立文生视频节点提交。');
  const seed = data.randomSeed ? Math.floor(Math.random() * 2147483647) : Number(data.seed ?? 42);
  if (!data.prompt?.trim() || !Number.isSafeInteger(seed) || seed < 0) throw new Error('提示词或种子无效。');
  const requestId = crypto.randomUUID().replaceAll('-', '');
  const workflow = buildWorkflow({ ...data, seed });
  await saveIntent({ nativeVideoRequestId: requestId, seed, status: 'uploading', stage: '正在提交独立 H3 视频',
    error: null, progress: 0, queueJobId: null, promptId: null });
  assertCurrent();
  return enqueueGeneration({ projectId, nodeId: node.id, clientId, workflow, requestId,
    executor: H3_VIDEO_EXECUTOR, promptDialect: 'h3-video-v2' });
}
