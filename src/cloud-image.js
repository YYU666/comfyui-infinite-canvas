export const CLOUD_IMAGE_PRESET = {
  mode: 'cloudImage', title: '云端图片生成', cloudProvider: 'openai', cloudModel: 'gpt-image-2.6',
  cloudSize: '1024x1024', cloudQuality: 'medium', cloudGeminiSize: '1K', cloudRatio: '1:1',
};
export const CLOUD_PROVIDERS = { openai: 'OpenAI', gemini: 'Google Gemini' };
export const CLOUD_IMAGE_MODELS = {
  openai: {
    'gpt-image-2.6': 'GPT Image 2.6 · 官方直连使用 Sunburst',
    'gpt-image-2.5': 'GPT Image 2.5 · 官方直连使用 Sunburst',
  },
  gemini: {
    'gemini-nano-banana-2.1': 'Gemini Nano Banana 2.1',
    'gemini-3-pro-image': 'Gemini 3 Pro Image',
    'gemini-3.1-flash-image': 'Gemini 3.1 Flash Image',
    'gemini-3.1-flash-lite-image': 'Gemini 3.1 Flash Lite Image',
  },
};
export const CLOUD_SETTING_KEYS = ['cloudProvider', 'cloudModel', 'cloudSize', 'cloudQuality', 'cloudGeminiSize', 'cloudRatio'];
export const OPENAI_SIZES = ['1024x1024', '1536x1024', '1024x1536', '1536x864', '864x1536', 'auto'];
export const CLOUD_QUALITIES = ['low', 'medium', 'high'];
export const GEMINI_SIZES = ['1K', '2K', '4K'];
export const GEMINI_RATIOS = ['1:1', '2:3', '3:2', '3:4', '4:3', '4:5', '5:4', '9:16', '16:9', '21:9'];
export const CLOUD_OUTPUT = /^outputs\/Cloud_Image_[a-f0-9]{32}\.png$/;
export const CLOUD_REFERENCE = /^(?:assets\/[a-f0-9]{64}\.(?:png|jpe?g|webp)|outputs\/Cloud_Image_[a-f0-9]{32}\.png)$/;

export function cloudImageOptions(provider, model) {
  if (provider === 'openai') {
    const standard = ['gpt-image-2.6', 'gpt-image-2.6-sunburst', 'gpt-image-2.6-flare'].includes(model);
    return { sizes: standard ? [...OPENAI_SIZES.slice(0, 3), 'auto'] : OPENAI_SIZES };
  }
  const flash = model === 'gemini-3.1-flash-image';
  const wide = flash || model === 'gemini-nano-banana-2.1';
  return {
    sizes: model === 'gemini-3.1-flash-lite-image' ? ['1K'] : flash ? ['512', ...GEMINI_SIZES] : GEMINI_SIZES,
    ratios: wide ? [...GEMINI_RATIOS, '1:4', '4:1', '1:8', '8:1'] : GEMINI_RATIOS,
  };
}

export function validateCloudImageSettings(settings) {
  const { cloudProvider, cloudModel } = settings;
  const { sizes, ratios } = cloudImageOptions(cloudProvider, cloudModel);
  if (!Object.hasOwn(CLOUD_PROVIDERS, cloudProvider)
    || typeof cloudModel !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(cloudModel)
    || (cloudProvider === 'openai'
      ? !sizes.includes(settings.cloudSize) || !CLOUD_QUALITIES.includes(settings.cloudQuality)
      : !sizes.includes(settings.cloudGeminiSize) || !ratios.includes(settings.cloudRatio))) {
    throw new Error('云端图片服务商、模型、尺寸或质量有误。');
  }
}

let session;

async function readResponse(response) {
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(data.message || '本机云服务接口无法完成请求。'), { status: response.status, code: data.code });
  return data;
}

export async function cloudRequest(path, payload) {
  const openSession = () => fetch('/api/cloud/session', { cache: 'no-store' }).then(readResponse);
  const submit = async () => {
    const { token } = await (session ||= openSession().catch(error => { session = null; throw error; }));
    return fetch(path, {
      method: payload === undefined ? 'GET' : 'POST',
      headers: { 'X-H3-Token': token, ...(payload === undefined ? {} : { 'Content-Type': 'application/json' }) },
      body: payload === undefined ? undefined : JSON.stringify(payload),
      cache: 'no-store',
    }).then(readResponse);
  };
  try { return await submit(); }
  catch (error) {
    if (error.status !== 401) throw error;
    session = null;
    return submit();
  }
}
