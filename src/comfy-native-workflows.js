import { comfyInput, comfyOptions, readComfyDefinitions } from './comfy-capabilities.js';

const BACKGROUND_MODELS = [
  'birefnet_v2_dis5k_bf16.safetensors',
  'birefnet_v2_lite_dis5k_bf16.safetensors',
  'birefnet_v2_cod_bf16.safetensors',
  'birefnet_v2_hrsod_bf16.safetensors',
];
const BACKGROUND_CLASSES = ['LoadImage', 'LoadBackgroundRemovalModel', 'RemoveBackground', 'InvertMask', 'JoinImageWithAlpha', 'MaskToImage', 'SaveImage', 'ImageBlur', 'ImageSharpen', 'ImageToMask'];
export const backgroundOutputs = [{ id: 'foreground', type: 'image', nodeId: 'save_foreground' }, { id: 'mask', type: 'image', nodeId: 'save_mask' }];
export const H3_WINDOW_MODES = ['text', 'frames', 'reference', 'upscale'];
export const H3_SPARSE_SETTINGS = ['off', 'exact_kv_and_rows', 'text_and_audio'];

export function h3SparseChoices(definition) {
  const selection = comfyInput(definition, 'selection');
  const keep = selection?.[1]?.options?.find(option => option.key === 'spark-attn')?.inputs?.required?.keep_percent;
  if (selection?.[0] !== 'COMFY_DYNAMICCOMBO_V3' || keep?.[0] !== 'FLOAT'
      || !Number.isFinite(keep[1]?.default) || definition.output?.[0] !== 'MODEL'
      || comfyInput(definition, 'model')?.[0] !== 'MODEL') return [];
  const sinks = comfyOptions(comfyInput(definition, 'sink_conditioning')) || [];
  return H3_SPARSE_SETTINGS.slice(1).filter(sink => sinks.includes(sink));
}

export async function readWorkflowDefinitions(mode, settings) {
  const names = mode === 'backgroundRemoval' ? BACKGROUND_CLASSES : H3_WINDOW_MODES.includes(mode)
    ? ['SaveVideo', ...(settings.h3ContextWindows ? ['MiniMaxH3ContextWindows'] : []),
      ...(settings.h3SparseAttention && settings.h3SparseAttention !== 'off' ? ['BlockSparseAttention'] : [])] : [];
  return names.length ? readComfyDefinitions(names) : {};
}

export function acceptsNativeMask(node) {
  const [type, settings] = comfyInput(node, 'image') || [];
  const template = settings?.template;
  return type === 'COMFY_MATCHTYPE_V3' && template?.allowed_types?.split(',').includes('MASK')
    && node?.output?.[0] === type && node.output_matchtypes?.[0] === template.template_id;
}

export function buildBackgroundRemovalWorkflow(options, definitions) {
  const loader = definitions.LoadBackgroundRemovalModel;
  const removal = definitions.RemoveBackground;
  const modelType = loader?.output?.[0];
  const resolutionInput = comfyInput(removal, 'resolution');
  if (!modelType || comfyInput(removal, 'bg_removal_model')?.[0] !== modelType || removal?.output?.[0] !== 'MASK'
      || comfyInput(removal, 'image')?.[0] !== 'IMAGE' || resolutionInput?.[0] !== 'INT') {
    throw new Error('当前 ComfyUI 缺少 BiRefNet-v2 所需的原生抠图接口，请升级到包含 ComfyUI #18240 的版本。');
  }
  const choices = comfyOptions(comfyInput(loader, 'bg_removal_name')) || [];
  const model = BACKGROUND_MODELS.map(file => choices.find(choice => String(choice).split(/[\\/]/).at(-1) === file)).find(Boolean);
  if (!model) throw new Error('请在 ComfyUI 的 models/background_removal 安装官方 BiRefNet-v2 权重。Built with DINOv3，权重遵循 Meta DINOv3 License。');
  const image = options.references?.find(ref => ref.slot === 'guide' && ref.kind === 'image')?.name;
  if (!image) throw new Error('请连接需要抠图的图片。');
  const graph = {
    source: { class_type: 'LoadImage', inputs: { image } },
    model: { class_type: 'LoadBackgroundRemovalModel', inputs: { bg_removal_name: model } },
    matte: { class_type: 'RemoveBackground', inputs: { image: ['source', 0], bg_removal_model: ['model', 0], resolution: resolutionInput[1]?.default ?? 1024 } },
  };
  let mask = ['matte', 0];
  for (const [id, classType, field, radius] of [
    ['blur', 'ImageBlur', 'blur_radius', options.maskBlurRadius],
    ['sharpen', 'ImageSharpen', 'sharpen_radius', options.maskSharpenRadius],
  ]) {
    if (!Number.isInteger(radius) || radius <= 0) continue;
    const definition = definitions[classType];
    const native = acceptsNativeMask(definition);
    if (!native) {
      graph[`${id}_image`] = { class_type: 'MaskToImage', inputs: { mask } };
      mask = [`${id}_image`, 0];
    }
    const max = comfyInput(definition, field)?.[1]?.max ?? 31;
    graph[id] = { class_type: classType, inputs: { image: mask, [field]: Math.min(radius, max), sigma: 1, ...(id === 'sharpen' ? { alpha: 1 } : {}) } };
    mask = [id, 0];
    if (!native) {
      graph[`${id}_mask`] = { class_type: 'ImageToMask', inputs: { image: mask, channel: 'red' } };
      mask = [`${id}_mask`, 0];
    }
  }
  Object.assign(graph, {
    alpha: { class_type: 'InvertMask', inputs: { mask } },
    foreground: { class_type: 'JoinImageWithAlpha', inputs: { image: ['source', 0], alpha: ['alpha', 0] } },
    mask_image: { class_type: 'MaskToImage', inputs: { mask } },
    save_foreground: { class_type: 'SaveImage', inputs: { images: ['foreground', 0], filename_prefix: 'image/Refmuse_Foreground' } },
    save_mask: { class_type: 'SaveImage', inputs: { images: ['mask_image', 0], filename_prefix: 'image/Refmuse_Foreground_Mask' } },
  });
  const missing = [...new Set(Object.values(graph).map(node => node.class_type))].filter(name => !definitions[name]);
  if (missing.length) throw new Error(`请升级 ComfyUI 并检查原生抠图所需节点：${missing.join('、')}。`);
  return graph;
}

export function configureH3VideoWorkflow(graph, options, modelLinks, videoOutput, frames) {
  const definitions = options.comfyDefinitions;
  const save = graph[videoOutput].inputs;
  const format = comfyInput(definitions?.SaveVideo, 'format');
  if (format?.[0] === 'COMFY_DYNAMICCOMBO_V3') {
    const formatOption = format[1]?.options?.find(option => option.key === save.format);
    if (formatOption?.inputs?.required?.codec && save.codec) save['format.codec'] = save.codec;
    delete save.codec;
  } else if (format && Object.hasOwn(save, 'format.codec')) {
    save.codec = save['format.codec'];
    for (const key of Object.keys(save)) if (key.startsWith('format.')) delete save[key];
  }
  const sink = options.h3SparseAttention;
  if (sink && sink !== 'off') {
    const sparse = definitions?.BlockSparseAttention;
    if (!h3SparseChoices(sparse).includes(sink)) {
      throw new Error('当前 ComfyUI 未提供所选 H3 Spark-Attn 设置。请选择关闭，或连接支持该设置的 ComfyUI。');
    }
    const keep = comfyInput(sparse, 'selection')[1].options.find(option => option.key === 'spark-attn');
    const inputs = { model: graph[modelLinks[0]].inputs.model, selection: 'spark-attn',
      'selection.keep_percent': keep.inputs.required.keep_percent[1].default, sink_conditioning: sink };
    for (const [field, spec] of Object.entries(sparse.input.required)) {
      if (!Object.hasOwn(inputs, field) && spec[1]?.default !== undefined) inputs[field] = spec[1].default;
    }
    graph.sparse_attention = { class_type: 'BlockSparseAttention', inputs };
    for (const id of modelLinks) graph[id].inputs.model = ['sparse_attention', 0];
  }
  const context = definitions?.MiniMaxH3ContextWindows;
  if (!options.h3ContextWindows || !context || context.output?.[0] !== 'MODEL') return graph;
  const length = comfyInput(context, 'context_length')?.[1]?.default;
  if (!Number.isInteger(length) || (frames !== undefined && frames <= length)) return graph;
  const settings = {};
  for (const field of ['context_length', 'context_overlap', 'fuse_method', 'freenoise', 'split_conds_to_windows']) {
    const fallback = comfyInput(context, field)?.[1]?.default;
    if (fallback !== undefined) settings[field] = fallback;
    else if (context.input?.required?.[field]) return graph;
  }
  if (comfyInput(context, 'sequential_steps')?.[0] === 'INT' && comfyInput(context, 'carry_frames')?.[0] === 'INT') {
    const max = comfyInput(context, 'sequential_steps')[1]?.max ?? 10000;
    const schedule = graph['11'] || graph.schedule;
    const requested = Number.isInteger(options.h3SequentialSteps) ? options.h3SequentialSteps : 0;
    settings.sequential_steps = Math.max(0, Math.min(requested, max, schedule.inputs.steps - 1));
    settings.carry_frames = comfyInput(context, 'carry_frames')[1]?.default ?? 5;
    if (settings.sequential_steps > 0 && 'freenoise' in settings) settings.freenoise = false;
  }
  const inputs = graph[modelLinks[0]].inputs;
  graph.context_windows = { class_type: 'MiniMaxH3ContextWindows', inputs: { model: inputs.model, ...settings } };
  for (const id of modelLinks) graph[id].inputs.model = ['context_windows', 0];
  return graph;
}
