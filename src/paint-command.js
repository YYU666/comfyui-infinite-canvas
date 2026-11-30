import schema from '../schema/paint-command.json' with { type: 'json' };
import { capturePaintViewport } from './paint-viewport.js';

export { schema as paintCommandSchema };

const options = {
  configure: ['brushId', 'layerId', 'tool', 'color', 'size', 'opacity', 'pressureSize', 'pressureOpacity'],
  stroke: ['points', 'layerId'],
  gesture: ['points', 'layerId'],
  sample: ['points'],
  control: ['controlId', 'value'],
};

export function validatePaintCommand(request, paper) {
  const { action } = request;
  if (!schema.properties.action.enum.includes(action)) throw new Error('未知画板操作。');
  const allowed = ['action', 'nodeId', ...(options[action] || [])];
  if (Object.keys(request).some((key) => !allowed.includes(key)))
    throw new Error('操作参数与画板指令不匹配。');
  if (action === 'configure') {
    if (request.tool !== undefined && !schema.properties.tool.enum.includes(request.tool))
      throw new Error('未知绘画工具。');
    if (request.color !== undefined && (typeof request.color !== 'string' || !/^#[0-9a-f]{6}$/i.test(request.color)))
      throw new Error('请输入六位十六进制颜色。');
    for (const key of ['size', 'opacity']) {
      const rule = schema.properties[key],
        v = request[key];
      if (v !== undefined && (!Number.isFinite(v) || v < rule.minimum || v > rule.maximum))
        throw new Error('无效笔刷参数：' + key);
    }
    for (const key of ['pressureSize', 'pressureOpacity']) {
      if (request[key] !== undefined && typeof request[key] !== 'boolean')
        throw new Error('压感开关须为布尔值。');
    }
  }
  if (!['stroke', 'gesture', 'sample'].includes(action)) return;
  const limit = action === 'sample' ? 32 : 2048;
  if (!Array.isArray(request.points) || !request.points.length || request.points.length > limit)
    throw new Error('采样点数超过范围。');
  let length = 0,
    previous;
  for (const p of request.points) {
    if (
      !p ||
      !Number.isFinite(p.x) ||
      !Number.isFinite(p.y) ||
      p.x < 0 ||
      p.y < 0 ||
      p.x > paper.width - 1 ||
      p.y > paper.height - 1 ||
      (p.pressure !== undefined && (!Number.isFinite(p.pressure) || p.pressure < 0 || p.pressure > 1))
    ) {
      throw new Error('画笔坐标或压感越界。坐标使用画纸像素，压感为 0 至 1。');
    }
    if (previous) length += Math.hypot(p.x - previous.x, p.y - previous.y);
    previous = p;
  }
  if (action !== 'sample' && length > 32768) throw new Error('单笔路径过长，请按笔画拆分。');
}

// Reuse the active editor's input handlers and its captured viewport. Sending all
// samples synchronously makes one command one pen gesture, including its history entry.
export function runPaintGesture(canvas, points, { down, move, up, cancel }) {
  const frame = canvas.closest('.paint-stage-frame');
  const view = capturePaintViewport(frame);
  if (!view?.inverse || !frame.offsetWidth || !frame.offsetHeight) throw new Error('画纸尚未完成布局。');
  const matrix = view.inverse.inverse();
  if (![matrix.a, matrix.b, matrix.c, matrix.d, matrix.e, matrix.f, view.layoutLeft, view.layoutTop].every(Number.isFinite)) {
    throw new Error('画布视图变换无效，请恢复视图后再绘画。');
  }
  function event(type, p) {
    const client = matrix.transformPoint(
      new DOMPoint((p.x * frame.offsetWidth) / canvas.width, (p.y * frame.offsetHeight) / canvas.height),
    );
    return {
      type,
      pointerType: 'pen',
      pointerId: -17,
      isPrimary: true,
      timeStamp: performance.now(),
      button: 0,
      buttons: type === 'pointerup' ? 0 : 1,
      clientX: client.x + view.layoutLeft,
      clientY: client.y + view.layoutTop,
      pressure: p.pressure ?? 1,
      target: canvas,
      currentTarget: canvas,
      preventDefault() {},
    };
  }
  try {
    down(event('pointerdown', points[0]));
    for (const point of points.slice(1)) move(event('pointermove', point));
    up(event('pointerup', points[points.length - 1]));
  } catch (error) {
    cancel();
    throw error;
  }
}

// Handles refer only to live drawing widgets in this mounted editor. Never
// expose file pickers, machine-level actions, or the failed-save discard dialog.
const excluded =
  '.paint-close-guard, .paint-lan, [data-testid="paint-lan-open"], [data-testid="paint-import-abr"], [data-testid="paint-save"], [data-testid="paint-close"]';
export function createPaintControls() {
  const ids = new WeakMap();
  const session = crypto.randomUUID();
  let next = 0;
  function widgets(root) {
    return [...root.querySelectorAll('button, select, input')].filter(
      (el) =>
        !el.closest(excluded) &&
        el.type !== 'file' &&
        el.type !== 'hidden' &&
        el.getClientRects().length > 0 &&
        getComputedStyle(el).visibility === 'visible',
    );
  }
  function id(el) {
    if (!ids.has(el)) ids.set(el, session + '/' + ++next);
    return ids.get(el);
  }
  function descriptor(el) {
    const kind = el.tagName === 'BUTTON' ? 'button' : el.tagName === 'SELECT' ? 'select' : el.type;
    const name =
      el.getAttribute('aria-label') ||
      el.title ||
      el.closest('label')?.childNodes[0]?.textContent ||
      el.textContent ||
      el.dataset.testid;
    return {
      id: id(el),
      name: String(name || '')
        .trim()
        .slice(0, 90),
      kind,
      disabled: el.disabled,
      ...(el.dataset.testid ? { key: el.dataset.testid } : {}),
      ...(kind === 'button' ? {} : { value: kind === 'checkbox' ? el.checked : el.value }),
      ...(kind === 'select'
        ? { options: [...el.options].map((o) => ({ value: o.value, name: o.text })) }
        : {}),
      ...(kind === 'range' ? { min: el.min, max: el.max, step: el.step } : {}),
    };
  }
  return {
    list(root) {
      return widgets(root).map(descriptor);
    },
    use(root, key, value) {
      const el = widgets(root).find((widget) => id(widget) === key);
      if (!el || el.disabled) throw new Error('控件已关闭或不可用，请重新读取 controls。');
      if (el.tagName === 'BUTTON') {
        if (value !== undefined) throw new Error('按钮无需 value。');
        el.click();
        return;
      }
      if (el.type === 'checkbox') {
        if (typeof value !== 'boolean') throw new Error('勾选状态须为布尔值。');
        if (value !== el.checked) el.click();
        return;
      }
      if (!['string', 'number'].includes(typeof value) || String(value).length > 200)
        throw new Error('控件值无效。');
      if (el.tagName === 'SELECT' && ![...el.options].some((o) => !o.disabled && o.value === value))
        throw new Error('没有这个选项。');
      if (
        ['number', 'range'].includes(el.type) &&
        (!Number.isFinite(Number(value)) ||
          (el.min && Number(value) < Number(el.min)) ||
          (el.max && Number(value) > Number(el.max)))
      )
        throw new Error('数值越界。');
      const prototype = el.tagName === 'SELECT' ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(prototype, 'value').set.call(el, String(value));
      el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }));
    },
  };
}
