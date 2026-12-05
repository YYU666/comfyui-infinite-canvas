import { createRoundStamp } from './paint-engine.js';

function random(seed) {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let value = Math.imul(state ^ (state >>> 15), 1 | state);
    value = (value + Math.imul(value ^ (value >>> 7), 61 | value)) ^ value;
    return ((value ^ (value >>> 14)) >>> 0) / 4294967296;
  };
}

function grainStamp(size, hardness, seed, amount) {
  const stamp = createRoundStamp(size, hardness);
  const next = random(seed);
  for (let index = 0; index < stamp.alpha.length; index += 1) {
    if (!stamp.alpha[index]) continue;
    stamp.alpha[index] = Math.max(0, Math.min(255, stamp.alpha[index] - Math.floor(next() * amount)));
  }
  return stamp;
}

function ellipseStamp(width, height) {
  const alpha = new Uint8Array(width * height);
  const rx = (width - 1) / 2;
  const ry = (height - 1) / 2;
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const nx = (x - rx) / Math.max(rx, 0.5);
      const ny = (y - ry) / Math.max(ry, 0.5);
      const distance = nx * nx + ny * ny;
      alpha[y * width + x] = distance <= 1 ? 255 : 0;
    }
  }
  return { width, height, alpha };
}

function watercolorStamp(size) {
  const stamp = createRoundStamp(size, 0);
  const radius = (size - 1) / 2;
  for (let y = 0; y < size; y += 1) {
    for (let x = 0; x < size; x += 1) {
      const distance = Math.hypot(x - radius, y - radius) / Math.max(radius, 0.5);
      const edge = distance > 0.55 && distance < 1 ? 40 : 0;
      const index = y * size + x;
      stamp.alpha[index] = Math.max(0, Math.min(255, stamp.alpha[index] + edge));
    }
  }
  return stamp;
}

function markerStamp(width, height, angle) {
  const box = Math.ceil(Math.hypot(width, height)) + 2;
  const alpha = new Uint8Array(box * box);
  const radians = angle * Math.PI / 180;
  const cos = Math.cos(radians);
  const sin = Math.sin(radians);
  const cx = (box - 1) / 2;
  const cy = (box - 1) / 2;
  for (let y = 0; y < box; y += 1) {
    for (let x = 0; x < box; x += 1) {
      const dx = x - cx;
      const dy = y - cy;
      const localX = Math.abs(dx * cos + dy * sin);
      const localY = Math.abs(-dx * sin + dy * cos);
      alpha[y * box + x] = localX <= width / 2 && localY <= height / 2 ? 230 : 0;
    }
  }
  return { width: box, height: box, alpha };
}

function shapeStamp(width, height, coverage) {
  const alpha = new Uint8Array(width * height);
  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      const nx = (x + 0.5) / width * 2 - 1;
      const ny = (y + 0.5) / height * 2 - 1;
      alpha[y * width + x] = Math.round(255 * Math.max(0, Math.min(1, coverage(nx, ny, x, y))));
    }
  }
  return { width, height, alpha };
}

function inkTipStamp() {
  return shapeStamp(42, 42, (x, y) => {
    const length = (x + y) * Math.SQRT1_2 / 1.15;
    const across = (x - y) * Math.SQRT1_2 / (0.39 - 0.16 * length);
    return (1 - Math.hypot(length, across)) * 13;
  });
}

function chalkStamp() {
  const next = random(108);
  const grit = Array.from({ length: 120 }, () => next());
  return shapeStamp(50, 36, (x, y, px, py) => {
    const grain = grit[Math.floor(py / 3) * 10 + Math.floor(px / 5)];
    const edge = 0.97 - (Math.abs(x + y * 0.18) * 0.48 + Math.abs(y) * 0.65);
    return grain < 0.29 ? 0 : Math.min(1, edge * 6) * (0.25 + grain * 0.75);
  });
}

function bristleStamp() {
  const next = random(212);
  const bristles = Array.from({ length: 34 }, () => ({
    start: -0.94 + next() * 0.42, end: 0.49 + next() * 0.47, weight: next(),
  }));
  return shapeStamp(64, 34, (x, y) => {
    const row = Math.floor((y + 1) * bristles.length / 2);
    const { start, end, weight } = bristles[row];
    if (x < start || x > end || weight < 0.29) return 0;
    return (0.28 + weight * 0.65) * (0.55 + next() * 0.45);
  });
}

function sprayStamp() {
  const next = random(365);
  const drops = Array.from({ length: 27 }, () => {
    const angle = next() * 2 * Math.PI;
    const distance = Math.sqrt(next()) * 0.85;
    return { x: Math.cos(angle) * distance, y: Math.sin(angle) * distance, radius: 0.027 + next() * 0.052 };
  });
  return shapeStamp(54, 54, (x, y) => {
    let coverage = 0;
    for (const drop of drops) {
      coverage = Math.max(coverage, (drop.radius - Math.hypot(x - drop.x, y - drop.y)) * 28);
    }
    return coverage;
  });
}

function twinLineStamp() {
  return shapeStamp(40, 40, (x, y) => {
    const track = (Math.abs(y) - 0.54) / 0.18;
    return (1 - Math.hypot(x / 0.89, track)) * 7;
  });
}

export const BRUSH_CATEGORIES = [
  ['line', '线稿与装饰'],
  ['texture', '干性肌理'],
  ['color', '铺色与喷绘'],
  ['custom', '我的笔刷'],
];

const base = {
  size: 16, hardness: 80, spacing: 12, opacity: 100, flow: 100,
  pressureSize: false, pressureOpacity: false, minDiameter: 20, smoothing: 10,
  angle: 0, followDirection: false, sizeJitter: 0, angleJitter: 0, scatter: 0, blendMode: 'normal',
};

export const BUILTIN_BRUSHES = [
  { id: 'builtin-hard-round', builtin: true, group: '内置', category: 'line', usage: '清晰轮廓与勾线', name: '硬圆勾线笔', kind: 'round', params: { ...base, size: 8, hardness: 95, spacing: 6, pressureSize: true, minDiameter: 12, smoothing: 10 } },
  { id: 'builtin-soft-air', builtin: true, group: '内置', category: 'color', usage: '柔和渐变与阴影', name: '软边喷枪', kind: 'round', params: { ...base, size: 48, hardness: 0, spacing: 8, opacity: 35, flow: 28, pressureOpacity: true, pressureSize: true, minDiameter: 40, smoothing: 30 } },
  { id: 'builtin-pencil-2b', builtin: true, group: '内置', category: 'texture', usage: '起稿与细排线', name: '2B 素描铅笔', kind: 'stamp', stamp: grainStamp(24, 55, 21, 110), params: { ...base, size: 10, spacing: 8, opacity: 80, pressureSize: true, pressureOpacity: true, minDiameter: 25, sizeJitter: 8, smoothing: 12 } },
  { id: 'builtin-charcoal', builtin: true, group: '内置', category: 'texture', usage: '粗颗粒明暗', name: '炭笔肌理笔', kind: 'stamp', stamp: grainStamp(36, 35, 77, 180), params: { ...base, size: 28, spacing: 10, opacity: 70, followDirection: true, angleJitter: 18, scatter: 0.15, pressureSize: true, minDiameter: 30, smoothing: 8 } },
  { id: 'builtin-flat-paint', builtin: true, group: '内置', category: 'color', usage: '平涂与厚色块', name: '扁平厚涂笔', kind: 'stamp', stamp: ellipseStamp(46, 14), params: { ...base, size: 36, spacing: 8, followDirection: true, pressureSize: true, minDiameter: 35, smoothing: 22 } },
  { id: 'builtin-watercolor', builtin: true, group: '内置', category: 'color', usage: '淡彩叠染', name: '水彩晕染笔', kind: 'stamp', stamp: watercolorStamp(40), params: { ...base, size: 40, spacing: 14, opacity: 30, flow: 45, pressureOpacity: true, smoothing: 35 } },
  { id: 'builtin-marker', builtin: true, group: '内置', category: 'color', usage: '半透明斜头铺色', name: '平头马克笔', kind: 'stamp', stamp: markerStamp(34, 10, -32), params: { ...base, size: 24, spacing: 7, opacity: 55, flow: 80, blendMode: 'overlay', smoothing: 10 } },
  { id: 'builtin-pixel', builtin: true, group: '内置', category: 'line', usage: '像素边缘与小图标', name: '像素硬笔', kind: 'pixel', params: { ...base, size: 8, hardness: 100, spacing: 100, smoothing: 0, pressureSize: false } },
  {
    id: 'builtin-flex-ink', builtin: true, group: '内置', category: 'line', usage: '尖锋收笔与粗细转折',
    name: '柔锋墨笔', kind: 'stamp', stamp: inkTipStamp(),
    params: { ...base, size: 34, spacing: 5, pressureSize: true, minDiameter: 7, smoothing: 14 },
  },
  {
    id: 'builtin-twin-line', builtin: true, group: '内置', category: 'line', usage: '平行描边与装饰线',
    name: '双线笔', kind: 'stamp', stamp: twinLineStamp(),
    params: { ...base, size: 22, spacing: 7, followDirection: true, pressureSize: true, minDiameter: 50, smoothing: 18 },
  },
  {
    id: 'builtin-broken-chalk', builtin: true, group: '内置', category: 'texture', usage: '块状留白与哑光质感',
    name: '碎纹粉笔', kind: 'stamp', stamp: chalkStamp(),
    params: { ...base, size: 41, spacing: 30, flow: 73, pressureOpacity: true, pressureSize: true, minDiameter: 55, sizeJitter: 11, angleJitter: 15 },
  },
  {
    id: 'builtin-bristle-dry', builtin: true, group: '内置', category: 'texture', usage: '沿笔势拉出分叉刷痕',
    name: '鬃毛干刷', kind: 'stamp', stamp: bristleStamp(),
    params: { ...base, size: 48, spacing: 18, flow: 62, pressureOpacity: true, pressureSize: true, minDiameter: 55, followDirection: true },
  },
  {
    id: 'builtin-speckle-spray', builtin: true, group: '内置', category: 'color', usage: '疏散颗粒与飞点',
    name: '点雾喷笔', kind: 'stamp', stamp: sprayStamp(),
    params: { ...base, size: 58, spacing: 35, flow: 72, pressureOpacity: true, pressureSize: true, minDiameter: 42, scatter: 0.19, angleJitter: 180 },
  },
];

export function builtinBrushes() {
  return BUILTIN_BRUSHES.map((brush) => ({ ...brush, params: { ...brush.params }, stamp: brush.stamp ? { ...brush.stamp, alpha: brush.stamp.alpha.slice() } : null }));
}

export function brushState(entry) {
  return {
    id: entry.id,
    name: entry.name,
    kind: entry.kind || 'stamp',
    stamp: entry.stamp || null,
    ...entry.params,
  };
}

export const IMPORT_BRUSH_PARAMS = {
  ...base, size: 32, hardness: 100, spacing: 12, pressureSize: true, minDiameter: 20, smoothing: 10,
};
