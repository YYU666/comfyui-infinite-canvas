import { pngCrc } from './image-export.js';

const SIGNATURE = [137, 80, 78, 71, 13, 10, 26, 10];
const PCG_BLEND_ORIGIN = new TextEncoder().encode('RefmusePCG-Origin\0heightmap_blend');
export const MAX_HEIGHT_PNG_BYTES = 1024 * 1024;

// This reads the file's actual PNG fields. Terrain decoding still runs on the
// original bytes through the PCG heightmap decoder.
export function inspectHeightPng(buffer) {
  const bytes = new Uint8Array(buffer);
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const invalid = () => new Error('PNG 文件不完整或结构校验失败。');
  if (bytes.length < 33 || bytes.length > MAX_HEIGHT_PNG_BYTES
      || !SIGNATURE.every((byte, index) => bytes[index] === byte)
      || view.getUint32(8) !== 13 || view.getUint32(12) !== 0x49484452) throw invalid();

  const width = view.getUint32(16), height = view.getUint32(20);
  const [bits, color, compression, filter, interlace] = bytes.subarray(24, 29);
  if (!width || !height || compression || filter || interlace > 1) throw invalid();
  const markers = new Set();
  let gamma, hasData = false, ended = false, pcgBlend = false;
  let offset = 8;
  for (let count = 0; count < 128 && offset + 12 <= bytes.length; count++) {
    const size = view.getUint32(offset), end = offset + 8 + size;
    if (end + 4 > bytes.length) throw invalid();
    const kind = String.fromCharCode(...bytes.subarray(offset + 4, offset + 8));
    if (!/^[A-Za-z]{4}$/.test(kind) || pngCrc(bytes.subarray(offset + 4, end)) !== view.getUint32(end)
        || kind === 'IHDR' && offset !== 8) throw invalid();
    if (kind === 'IDAT') hasData = true;
    if (kind === 'IEND') {
      ended = size === 0 && end + 4 === bytes.length;
      break;
    }
    if (kind === 'gAMA') {
      if (gamma !== undefined || size !== 4 || !view.getUint32(offset + 8)) throw invalid();
      gamma = view.getUint32(offset + 8);
    }
    if (kind === 'tEXt' && size === PCG_BLEND_ORIGIN.length
        && PCG_BLEND_ORIGIN.every((byte, index) => bytes[offset + 8 + index] === byte)) pcgBlend = true;
    if (['sRGB', 'iCCP', 'cICP', 'tRNS'].includes(kind)) markers.add(kind);
    offset = end + 4;
  }
  if (!ended || !hasData) throw invalid();

  let transfer = 'unmarked';
  if (markers.has('sRGB')) transfer = 'srgb';
  else if (markers.has('iCCP')) transfer = 'icc';
  else if (markers.has('cICP')) transfer = 'cicp';
  else if (gamma !== undefined) transfer = gamma === 100000 ? 'linear' : 'gamma';

  if (bits === 8 && [0, 2, 3, 4, 6].includes(color)) {
    if (width > 2048 || height > 2048) throw new Error('草图预览每边最多 2048 像素。');
    return { kind: 'sketch', bits, width, height, transfer };
  }
  if (bits !== 16 || color !== 0 || interlace || markers.has('tRNS')) {
    throw new Error('请选择 8 位 PNG 草图，或不带透明度的 16 位灰度高度 PNG。');
  }
  if (transfer !== 'linear' && transfer !== 'unmarked') {
    throw new Error('此 16 位 PNG 带非线性或显示色彩标记。请选择线性灰度高程 PNG。');
  }
  return { kind: 'height', bits, width, height, transfer, ...(pcgBlend ? { declaredOrigin: 'pcg-blend' } : {}) };
}

export function heightPngTransfer(info) {
  switch (info.transfer) {
    case 'linear': return '线性标记（gAMA 1.0）';
    case 'srgb': return 'sRGB 标记';
    case 'icc': return 'ICC 色彩配置';
    case 'cicp': return 'cICP 色彩标记';
    case 'gamma': return '非线性 gAMA 标记';
    case 'unmarked': return info.kind === 'height' ? '未声明色彩 · 按线性高程读取' : '未声明色彩';
    default: return '色彩标记未核验';
  }
}
