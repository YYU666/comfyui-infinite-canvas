import { comfyInput, comfyOptions, readComfyDefinitions } from './comfy-capabilities.js';

export const HAPPYWAN = {
  happyWanReference: { classType: 'HappyWanReferenceToVideoApi', title: 'HappyWan 文生视频 / 多参考', references: true, ratio: true, duration: true },
  happyWanFrames: { classType: 'HappyWanImageToVideoApi', title: 'HappyWan 首尾帧', frames: true, ratio: true, duration: true },
  happyWanEdit: { classType: 'HappyWanVideoEditApi', title: 'HappyWan 视频编辑', video: true, references: true },
  happyWanExtend: { classType: 'HappyWanVideoExtendApi', title: 'HappyWan 视频延长', video: true, duration: true },
};

export const happyWanModes = Object.keys(HAPPYWAN);
export const happyWanModels = ['happywan', 'happywan-prime'];
export const happyWanResolutions = ['480P', '720P', '1080P'];
export const happyWanRatios = ['adaptive', '16:9', '9:16', '1:1', '4:3', '3:4', '21:9'];
export const happyWanDurations = ['auto', ...Array.from({ length: 44 }, (_, index) => String(index + 2))];
export const happyWanOutputs = [{ id: 'video', type: 'video', nodeId: 'save_video' }, { id: 'last_frame', type: 'image', nodeId: 'save_last_frame' }];
export const happyWanMissing = '当前 ComfyUI 未注册所需 HappyWan 合作云 API 节点。请检查所连接实例的 Partner Nodes。';

const LOADERS = { image: ['LoadImage', 'image'], video: ['LoadVideo', 'file'], audio: ['LoadAudio', 'audio'] };
const LIMITS = { image: 50, video: 10, audio: 10 };
const MEDIA_TYPES = { image: 'IMAGE', video: 'VIDEO', audio: 'AUDIO' };

export function happyWanHandles(mode) {
  const { frames, video, references } = HAPPYWAN[mode];
  return Object.fromEntries([
    ...(frames ? [['first', '首帧'], ['last', '尾帧']] : []),
    ...(video ? [['guide', '原视频']] : []),
    ...(references ? [['references', '参考图／视频／音频']] : []),
  ]);
}

export function happyWanAccepts(mode, slot, kind) {
  const config = HAPPYWAN[mode];
  return (config.frames && ['first', 'last'].includes(slot) && kind === 'image')
    || (config.video && slot === 'guide' && kind === 'video')
    || (config.references && slot === 'references' && Object.hasOwn(LIMITS, kind));
}

export const happyWanReferenceLimit = (mode, kind) => LIMITS[kind] - (HAPPYWAN[mode].video && kind === 'video' ? 1 : 0);

export function happyWanAvailable(mode, definitions) {
  const { classType, frames, video } = HAPPYWAN[mode];
  const node = definitions[classType];
  const model = comfyInput(node, 'model');
  return Boolean(node?.api_node && node.output?.[0] === 'VIDEO' && node.output?.[1] === 'IMAGE'
    && model?.[0] === 'COMFY_DYNAMICCOMBO_V3' && model[1]?.options?.some(option => happyWanModels.includes(option.key))
    && comfyInput(definitions.SaveVideo, 'video')?.[0] === 'VIDEO' && comfyInput(definitions.SaveImage, 'images')?.[0] === 'IMAGE'
    && (!frames || definitions.LoadImage?.output?.[0] === 'IMAGE')
    && (!video || definitions.LoadVideo?.output?.[0] === 'VIDEO'));
}

export async function probeHappyWan(mode) {
  const classes = mode ? [HAPPYWAN[mode].classType] : happyWanModes.map(key => HAPPYWAN[key].classType);
  return readComfyDefinitions([...classes, 'SaveVideo', 'SaveImage', ...Object.values(LOADERS).map(([name]) => name)]);
}

export function buildHappyWanWorkflow(data, definitions) {
  const { mode, references = [] } = data;
  const config = HAPPYWAN[mode];
  if (!happyWanAvailable(mode, definitions)) throw new Error(happyWanMissing);
  const { classType, ratio, duration, video, frames } = config;
  const model = data.happyWanModel ?? 'happywan';
  const branch = comfyInput(definitions[classType], 'model')[1].options.find(item => item.key === model);
  if (!happyWanModels.includes(model) || !branch) throw new Error('当前 HappyWan 节点未公布所选云端型号。');
  const fields = { ...branch.inputs?.required, ...branch.inputs?.optional };
  const inputs = { model };
  const add = (name, value, expected, spec = fields[name]) => {
    const allowed = comfyOptions(spec);
    if (!spec || (expected ? spec[0] !== expected : !allowed?.includes(value))) throw new Error(`当前 HappyWan 节点不支持参数 ${name} 的设定。`);
    inputs[`model.${name}`] = value;
  };
  const prompt = data.prompt || '';
  if (prompt.length > 25000) throw new Error('HappyWan 提示词最多 25000 字符。');
  if (video && !references.some(ref => ref.slot === 'guide')) throw new Error('请连接要处理的原视频。');
  if (frames && !references.length) throw new Error('请连接首帧、尾帧或两者。');
  if (!video && !frames && !references.length && !prompt.trim()) throw new Error('请输入提示词，或连接至少一个参考素材。');
  add('prompt', prompt, 'STRING');
  add('resolution', data.happyWanResolution ?? '720P');
  if (ratio) add('ratio', data.happyWanRatio ?? 'adaptive');
  if (duration) add('duration', String(data.happyWanDuration === -1 ? 'auto' : data.happyWanDuration ?? '5'));
  add('audio', data.happyWanAudio ?? true, 'BOOLEAN');
  add('seed', data.seed ?? 42, 'INT');
  add('watermark', data.happyWanWatermark ?? false, 'BOOLEAN');

  const graph = {};
  const count = { image: 0, video: 0, audio: 0 };
  const used = new Set();
  for (const [index, ref] of references.entries()) {
    if (!happyWanAccepts(mode, ref.slot, ref.kind) || !ref.name) throw new Error('HappyWan 素材与端口不匹配。');
    const [loader, field] = LOADERS[ref.kind];
    const type = MEDIA_TYPES[ref.kind];
    if (definitions[loader]?.output?.[0] !== type || !comfyInput(definitions[loader], field)) throw new Error(`当前 ComfyUI 缺少 HappyWan 素材接口 ${loader}。`);
    const id = `source_${index}`;
    graph[id] = { class_type: loader, inputs: { [field]: ref.name } };
    if (ref.slot === 'references') {
      const group = `reference_${ref.kind === 'audio' ? 'audios' : `${ref.kind}s`}`;
      const spec = fields[group];
      const template = spec?.[1]?.template;
      const names = template?.names;
      const rank = count[ref.kind]++;
      const fieldName = names?.[rank];
      const inner = Object.values({ ...template?.input?.required, ...template?.input?.optional })[0];
      if (spec?.[0] !== 'COMFY_AUTOGROW_V3' || !fieldName || rank >= happyWanReferenceLimit(mode, ref.kind)) throw new Error('当前 HappyWan 节点不支持更多此类参考素材。');
      add(`${group}.${fieldName}`, [id, 0], type, inner);
    } else {
      if (used.has(ref.slot)) throw new Error('HappyWan 单素材端口只能连接一次。');
      used.add(ref.slot);
      add({ first: 'first_frame', last: 'last_frame', guide: 'video' }[ref.slot], [id, 0], type);
    }
  }
  const format = comfyInput(definitions.SaveVideo, 'format');
  const videoInputs = { video: ['happywan', 0], filename_prefix: 'video/Refmuse_HappyWan', format: 'mp4' };
  if (format?.[0] === 'COMFY_DYNAMICCOMBO_V3') {
    const mp4 = format[1]?.options?.find(option => option.key === 'mp4');
    const codec = mp4?.inputs?.required?.codec ?? mp4?.inputs?.optional?.codec;
    if (!mp4) throw new Error(happyWanMissing);
    if (codec?.[0] === 'COMFY_DYNAMICCOMBO_V3') {
      if (!codec[1]?.options?.some(option => option.key === 'auto')) throw new Error(happyWanMissing);
      videoInputs['format.codec'] = 'auto';
    } else if (codec) videoInputs['format.codec'] = comfyOptions(codec)?.includes('h264') ? 'h264' : codec[1]?.default ?? comfyOptions(codec)?.[0];
  } else {
    if (!comfyOptions(format)?.includes('mp4')) throw new Error(happyWanMissing);
    const codec = comfyInput(definitions.SaveVideo, 'codec');
    if (codec) videoInputs.codec = comfyOptions(codec)?.includes('h264') ? 'h264' : codec[1]?.default ?? comfyOptions(codec)?.[0];
  }
  return { ...graph, happywan: { class_type: classType, inputs },
    save_video: { class_type: 'SaveVideo', inputs: videoInputs },
    save_last_frame: { class_type: 'SaveImage', inputs: { images: ['happywan', 1], filename_prefix: 'image/Refmuse_HappyWan_Last_Frame' } } };
}
