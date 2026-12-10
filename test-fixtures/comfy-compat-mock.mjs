import { createServer } from 'node:http';
import { createHash } from 'node:crypto';
import { once } from 'node:events';

const input = (type, defaultValue) => [type, defaultValue === undefined ? {} : { default: defaultValue }];
const combo = (options, defaultValue = options[0]) => ['COMBO', { options, default: defaultValue }];
const dynamic = (options) => ['COMFY_DYNAMICCOMBO_V3', { options: options.map(([key, required = {}]) => ({ key, inputs: { required } })) }];
const node = (required, output = [], optional = {}) => ({ input: { required, optional }, output });
const match = ['COMFY_MATCHTYPE_V3', { template: { template_id: 'input_type', allowed_types: 'IMAGE,MASK' } }];
const autogrow = (label, kind, count, first = 1) => ['COMFY_AUTOGROW_V3', { template: {
  input: { required: { [`reference_${label}`]: input(kind) } }, min: 0,
  names: Array.from({ length: count }, (_, index) => label + (index + first)),
} }];

function partnerDefinitions() {
  const common = { prompt: input('STRING', ''), resolution: combo(['480P', '720P', '1080P'], '720P'), audio: input('BOOLEAN', true), seed: input('INT', 42), watermark: input('BOOLEAN', false) };
  const ratio = combo(['adaptive', '16:9', '9:16', '1:1', '4:3', '3:4', '21:9']);
  const duration = combo(['auto', ...Array.from({ length: 44 }, (_, index) => String(index + 2))], '5');
  const refs = { reference_images: autogrow('image', 'IMAGE', 50), reference_videos: autogrow('video', 'VIDEO', 10), reference_audios: autogrow('audio', 'AUDIO', 10) };
  const partner = (fields, optional = {}) => ({
    ...node({ model: ['COMFY_DYNAMICCOMBO_V3', { options: ['happywan', 'happywan-prime'].map(key => ({ key, inputs: { required: { ...common, ...fields }, optional } })) }] }, ['VIDEO', 'IMAGE']),
    api_node: true, output_name: ['VIDEO', 'last_frame'],
  });
  return {
    HappyWanReferenceToVideoApi: partner({ ...refs, ratio, duration }),
    HappyWanImageToVideoApi: partner({ ratio, duration }, { first_frame: input('IMAGE'), last_frame: input('IMAGE') }),
    HappyWanVideoEditApi: partner({ ...refs, video: input('VIDEO'), reference_videos: autogrow('video', 'VIDEO', 9, 2) }),
    HappyWanVideoExtendApi: partner({ video: input('VIDEO'), duration }),
  };
}
export const BIREfNET = 'birefnet_v2_dis5k_bf16.safetensors';
export const KREA = { unet: 'Krea2-MuseByStable_v30Turbo_fp8.safetensors', clip: 'qwen3vl_4b_fp8_scaled.safetensors', vae: 'qwen_image_vae.safetensors' };

// Minimal externally visible data. No upstream implementation, models or GPU.
export function comfyMockDefinitions(profile, { models = true, maskMatch = profile === 'main', version048 = false } = {}) {
  const current = profile === 'main';
  const legacy = profile === 'legacy';
  const videoSaver = legacy ? { format: [['auto', 'mp4']], codec: [['auto', 'h264']] }
    : { format: dynamic([['mp4', { codec: dynamic([['auto'], ['h264']]) }]]) };
  const definitions = {
    UNETLoader: node({ unet_name: combo(models ? [KREA.unet] : []), weight_dtype: combo(['default']) }, ['MODEL']),
    CLIPLoader: node({ clip_name: combo(models ? [KREA.clip, 'fixture-text.safetensors'] : ['fixture-text.safetensors']), type: combo(['krea2', 'stable_diffusion']), device: combo(['default']) }, ['CLIP']),
    VAELoader: node({ vae_name: combo(models ? [KREA.vae] : []) }, ['VAE']),
    LoraLoaderModelOnly: node({}, ['MODEL']),
    SaveVideo: node({ video: input('VIDEO'), filename_prefix: input('STRING'), ...videoSaver }, ['VIDEO']),
    LoadImage: node({ image: [['subject.png']] }, ['IMAGE', 'MASK']),
    LoadBackgroundRemovalModel: node({ bg_removal_name: combo(current ? [BIREfNET] : ['BiRefNet.safetensors']) }, ['BACKGROUND_REMOVAL']),
    RemoveBackground: node({ bg_removal_model: input('BACKGROUND_REMOVAL'), image: input('IMAGE') }, ['MASK'], current ? { resolution: input('INT', 1024) } : {}),
    InvertMask: node({ mask: input('MASK') }, ['MASK']),
    JoinImageWithAlpha: node({ image: input('IMAGE'), alpha: input('MASK') }, ['IMAGE']),
    SaveImage: node({ images: input('IMAGE'), filename_prefix: input('STRING') }),
    MaskToImage: node({ mask: input('MASK') }, ['IMAGE']),
    ImageToMask: node({ image: input('IMAGE'), channel: combo(['red', 'green', 'blue', 'alpha']) }, ['MASK']),
    ColorTransfer: node({ image_target: input('IMAGE'), image_ref: input('IMAGE'), method: combo(['reinhard_lab', 'mkl_lab', 'histogram', ...(legacy ? [] : ['wavelet'])]), source_stats: dynamic([['per_frame'], ['uniform']]) }, ['IMAGE']),
    File3DToSplat: node({ model_3d: input('FILE_3D_SPLAT_ANY,FILE_3D_PLY,FILE_3D_SPLAT,FILE_3D_KSPLAT,FILE_3D_SPZ') }, ['SPLAT']),
    TextGenerateV2: node({ clip: input('CLIP'), prompt: input('STRING'), max_length: input('INT', 512), sampling_mode: dynamic([['off'], ['on']]) }, ['STRING', 'STRING', ...(current ? ['MODEL_STATE'] : [])]),
    PreviewAny: node({ source: input('*') }, ['STRING']),
    CLIPTextEncode: node({ clip: input('CLIP'), text: input('STRING') }, ['CONDITIONING']),
  };
  for (const [name, field] of [['ImageBlur', 'blur_radius'], ['ImageSharpen', 'sharpen_radius']]) {
    definitions[name] = node({ image: maskMatch ? match : input('IMAGE'), [field]: input('INT', 1), sigma: input('FLOAT', 1), ...(name === 'ImageSharpen' ? { alpha: input('FLOAT', 1) } : {}) }, [maskMatch ? match[0] : 'IMAGE']);
    if (maskMatch) definitions[name].output_matchtypes = ['input_type'];
  }
  if (!legacy) definitions.MiniMaxH3ContextWindows = node({
    model: input('MODEL'), context_length: input('INT', 124), context_overlap: input('INT', 39), fuse_method: combo(['pyramid']), freenoise: input('BOOLEAN', true), split_conds_to_windows: input('BOOLEAN', false),
  }, ['MODEL'], current ? { sequential_steps: input('INT', 0), carry_frames: input('INT', 5) } : {});
  for (const name of ['ConditioningZeroOut', 'EmptyLatentImage', 'KSampler', 'VAEDecode', 'CreateVideo', 'LoadVideo', 'GetVideoComponents', 'MiniMaxH3SigmaShift', 'MiniMaxH3ImageToVideo', 'MiniMaxH3ReferenceToVideo', 'BasicGuider', 'RandomNoise', 'KSamplerSelect', 'BasicScheduler', 'SamplerCustomAdvanced', 'VAEDecodeAudio']) definitions[name] = node({});
  definitions.LoadVideo = node({ file: combo(['reference.mp4']) }, ['VIDEO']);
  definitions.LoadAudio = node({ audio: combo(['reference.wav']) }, ['AUDIO']);
  if (!legacy) Object.assign(definitions, partnerDefinitions());
  if (version048) {
    definitions.BlockSparseAttention = node({
      model: input('MODEL'), selection: dynamic([['spark-attn', { keep_percent: input('FLOAT', 20) }]]),
      start_percent: input('FLOAT', 0), end_percent: input('FLOAT', 1), min_tokens: input('INT', 12288),
      sink_conditioning: combo(['exact_kv', 'exact_kv_and_rows', 'text_and_audio', 'off']),
    }, ['MODEL']);
    definitions.ByteDanceSeedTTS3 = {
      ...node({ text: input('STRING', ''), voice: combo(['Ryan (Male, English, American)', 'Fixture voice']),
        language: combo(['auto', 'English']), speed: ['FLOAT', { min: 0.5, max: 2 }],
        volume: ['FLOAT', { min: 0.5, max: 2 }], pitch: ['INT', { min: -12, max: 12 }],
        markdown_filter: input('BOOLEAN', true), seed: input('INT', 0) }, ['AUDIO', 'STRING']),
      api_node: true,
    };
    definitions.SaveAudioAdvanced = node({ audio: input('AUDIO'), filename_prefix: input('STRING'),
      format: dynamic([['flac']]) }, ['AUDIO']);
  }
  return definitions;
}

export function comfyTextFrame(nodeId, text) {
  const id = Buffer.from(nodeId);
  const frame = Buffer.alloc(8 + id.length + Buffer.byteLength(text));
  frame.writeUInt32BE(3);
  frame.writeUInt32BE(id.length, 4);
  id.copy(frame, 8);
  frame.write(text, 8 + id.length);
  return frame;
}

function sendFrame(socket, opcode, payload) {
  const length = Buffer.byteLength(payload);
  const header = Buffer.alloc(length < 126 ? 2 : 4);
  header[0] = 0x80 | opcode;
  header[1] = length < 126 ? length : 126;
  if (length >= 126) header.writeUInt16BE(length, 2);
  socket.write(Buffer.concat([header, Buffer.from(payload)]));
}

export async function startComfyMock(initial = 'main') {
  let profile = initial;
  let boot = 1;
  let definitions = comfyMockDefinitions(profile);
  const sockets = new Map();
  const submissions = [];
  const views = new Map();
  const history = {};
  const features = () => profile === 'legacy' ? {} : { server_boot_id: boot.toString(16).padStart(32, '0') };
  const counts = new Map();
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    const { pathname } = url;
    counts.set(pathname, (counts.get(pathname) || 0) + 1);
    const json = (data, code = 200) => res.writeHead(code, { 'content-type': 'application/json' }).end(JSON.stringify(data));
    if (pathname === '/features') return json(features(), profile === 'legacy' ? 404 : 200);
    if (pathname === '/system_stats') return json({ system: { comfyui_version: profile === 'legacy' ? '0.45.0' : '0.47.0' }, devices: [] });
    if (pathname === '/object_info') return json(definitions);
    if (pathname.startsWith('/object_info/')) {
      const name = decodeURIComponent(pathname.split('/').at(-1));
      return json(definitions[name] ? { [name]: definitions[name] } : {});
    }
    if (pathname === '/queue') return json({ queue_running: [], queue_pending: [] });
    if (pathname === '/prompt' && req.method === 'POST') {
      let body = '';
      for await (const chunk of req) body += chunk;
      const submission = JSON.parse(body);
      submission.promptId = `cpu-${submissions.length + 1}`;
      submissions.push(submission);
      return json({ prompt_id: submission.promptId, number: submissions.length, node_errors: {} });
    }
    if (pathname === '/history') return json(history);
    if (pathname.startsWith('/history/')) {
      const id = pathname.split('/').at(-1);
      return json(history[id] ? { [id]: history[id] } : {});
    }
    if (pathname === '/view') {
      const file = views.get(url.searchParams.get('filename'));
      return file ? res.writeHead(200, { 'content-type': file.mime, 'content-length': file.bytes.length }).end(file.bytes) : json({}, 404);
    }
    return json({}, 404);
  });

  server.on('upgrade', (request, socket) => {
    const url = new URL(request.url, 'http://127.0.0.1');
    const id = url.searchParams.get('clientId');
    if (url.pathname !== '/ws' || !id) return socket.destroy();
    const accept = createHash('sha1').update(request.headers['sec-websocket-key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
    socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
    sockets.set(id, socket);
    socket.on('close', () => { if (sockets.get(id) === socket) sockets.delete(id); });
    socket.on('error', () => socket.destroy());
    let buffer = Buffer.alloc(0);
    socket.on('data', (chunk) => {
      buffer = Buffer.concat([buffer, chunk]);
      if (buffer.length < 6) return;
      const opcode = buffer[0] & 15;
      const length = buffer[1] & 127;
      if (opcode === 8) return socket.end();
      if (opcode !== 1 || length >= 126 || buffer.length < length + 6) return;
      const data = Buffer.from(buffer.subarray(6, 6 + length));
      for (let index = 0; index < length; index++) data[index] ^= buffer[2 + index % 4];
      buffer = buffer.subarray(6 + length);
      const message = JSON.parse(data.toString());
      if (message.type === 'feature_flags' && profile !== 'legacy') sendFrame(socket, 1, JSON.stringify({ type: 'feature_flags', data: features() }));
    });
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  return {
    url: `http://127.0.0.1:${server.address().port}`, submissions, counts, views,
    change(next, options) {
      profile = next;
      definitions = comfyMockDefinitions(profile, options);
      boot++;
      for (const socket of sockets.values()) socket.destroy();
    },
    event(submission, type, data) {
      sendFrame(sockets.get(submission.client_id), 1, JSON.stringify({ type, data: { ...data, prompt_id: submission.promptId } }));
    },
    text(submission, id, text) { sendFrame(sockets.get(submission.client_id), 2, comfyTextFrame(id, text)); },
    hasSocket(submission) { return sockets.has(submission.client_id); },
    finish(submission, outputs) {
      history[submission.promptId] = { outputs, status: { status_str: 'success', completed: true } };
    },
    fail(submission, data) {
      history[submission.promptId] = { outputs: {}, status: { status_str: 'error', completed: false, messages: [['execution_error', data]] } };
    },
    close() {
      for (const socket of sockets.values()) socket.destroy();
      server.closeAllConnections();
      return new Promise(resolve => server.close(resolve));
    },
  };
}
