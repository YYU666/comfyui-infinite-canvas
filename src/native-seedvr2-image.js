import { assetUrl } from './project-store-http.js';
import { isActiveTaskStatus } from './canvas-task-state.js';

export const SEEDVR2_EXECUTOR = 'native-seedvr2-image';
export const SEEDVR2_RECIPE = 'seedvr2-image-apt-v1';
export const SEEDVR2_MODEL = 'seedvr2_3b';
const LOCAL_PNG = /^assets\/[a-f0-9]{64}\.png$/;

const PROJECT_OUTPUT_PNG = /^outputs\/(?:H3_Image|Qwen21_Image|H3_SeedVR2_Image)_[a-f0-9]{32}\.png$/;
const isProjectPng = (value) => LOCAL_PNG.test(value) || PROJECT_OUTPUT_PNG.test(value);
const isSourceDigest = (asset, sha) => /^[a-f0-9]{64}$/.test(sha || '') &&
  (LOCAL_PNG.test(asset) ? sha === asset.slice(7, -4) : PROJECT_OUTPUT_PNG.test(asset));

const OUTPUT_PNG = /^outputs\/H3_SeedVR2_Image_([a-f0-9]{32})\.png$/;
const imageSize = (value) => Array.isArray(value) && value.length === 2 &&
  value.every(side => Number.isSafeInteger(side) && side > 0);

export function seedvr2Comparison(data, projectId) {
  const receipt = data?.seedvr2Receipt;
  const output = OUTPUT_PNG.exec(data?.assetPath || '');
  if (!projectId || !receipt || receipt.recipe !== SEEDVR2_RECIPE || receipt.model !== SEEDVR2_MODEL ||
      !output || receipt.executionId !== output[1] || !isSourceDigest(receipt.sourceAsset, receipt.sourceSha256) || ![1.5, 2].includes(receipt.scale) ||
      !imageSize(receipt.sourceSize) || !imageSize(receipt.outputSize)) return null;
  const [width, height] = receipt.sourceSize;
  return {
    scale: receipt.scale, ratio: width / height,
    source: { url: assetUrl(projectId, receipt.sourceAsset), name: receipt.sourceAsset.split('/').at(-1), size: receipt.sourceSize },
    result: { url: assetUrl(projectId, data.assetPath), name: data.name, size: receipt.outputSize },
  };
}

export function seedvr2RequestUnsettled(data) {
  return Boolean(data?.nativeSeedvr2Run && (data.nativeSeedvr2Pending || isActiveTaskStatus(data.status) ||
    data.nativeSeedvr2CancelRequested && data.status !== 'cancelled'));
}

export function prepareSeedvr2Request(data, refs, requestId) {
  if (data?.mode !== 'imageUpscale' || data.shotId || data.randomSeed) {
    throw new Error('独立图片二采需要普通图片高清节点和固定种子。');
  }
  const [source] = refs;
  if (refs.length !== 1 || source?.type !== 'media' || source.data.kind !== 'image' ||
      source.data.slot !== 'guide' || !isProjectPng(source.data.assetPath || '')) {
    throw new Error('请在这个项目保存并连接一张 PNG 原图。');
  }
  const model = data.upscaleModel || SEEDVR2_MODEL;
  const scale = Number(data.imageScale ?? 1.5);
  const seed = Number(data.seed ?? 42);
  if (model !== SEEDVR2_MODEL) throw new Error('独立图片二采仅支持 SeedVR2 3B。');
  if (![1.5, 2].includes(scale) || !Number.isSafeInteger(seed) || seed < 0) {
    throw new Error('独立图片二采倍率或种子无效。');
  }
  const workflow = { recipe: SEEDVR2_RECIPE, sourceNodeId: source.id, sourceAsset: source.data.assetPath, model, scale, seed };
  const pending = data.nativeSeedvr2Pending ? data.nativeSeedvr2Run : null;
  if (pending && Object.entries(workflow).some(([key,value]) => pending[key] !== value)) {
    throw new Error('原请求尚待确认，当前原图或设置已改变。请先取消原请求再生成。');
  }
  const id = pending?.id ?? requestId;
  return { workflow, marker: { ...workflow, id } };
}

export async function seedvr2Request(action, projectId, nodeId, requestId) {
  const response = await fetch('/api/queue', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, projectId, nodeId, requestId }),
  });
  const result = await response.json();
  if (!response.ok) throw Object.assign(new Error(result.message || '图片二采队列不可用。'), { status: response.status });
  return result;
}

// The host owns the artifact. Verify its job, launch identity, source, and
// locked settings before turning the record into a visible result.
export function verifySeedvr2Result(job, run, projectId) {
  const entries = job.history?.outputs?.seedvr2?.images;
  const [file] = Array.isArray(entries) ? entries : [];
  const receipt = file?.seedvr2Receipt;
  const execution = job.executionId;
  if (entries?.length !== 1 || typeof execution !== 'string' || !/^[a-f0-9]{32}$/.test(execution) ||
      file.nativeProjectId !== projectId || file.filename !== 'H3_SeedVR2_Image_' + execution + '.png' ||
      file.assetPath !== 'outputs/' + file.filename || !receipt ||
      receipt.requestId !== run.id || receipt.jobId !== job.id || receipt.executionId !== execution ||
      Object.entries(run).some(([key,value]) => key !== 'id' && receipt[key] !== value) ||
      !isSourceDigest(run.sourceAsset, receipt.sourceSha256) ||
      !/^[a-f0-9]{64}$/.test(receipt.outputSha256 || '') ||
      !Array.isArray(receipt.sourceSize) || receipt.sourceSize.length !== 2 ||
      !Array.isArray(receipt.outputSize) || receipt.outputSize.length !== 2 ||
      receipt.sourceSize.some((side, i) => !Number.isSafeInteger(side) || side < 1 ||
        !Number.isSafeInteger(receipt.outputSize[i]) || receipt.outputSize[i] <= side || receipt.outputSize[i] > 4096 ||
        receipt.outputSize[i] % 16 || Math.abs(receipt.outputSize[i] - side * run.scale) > 16)) {
    throw new Error('本地图片二采结果与保存的作业或原图不符。');
  }
  return { file, receipt };
}
