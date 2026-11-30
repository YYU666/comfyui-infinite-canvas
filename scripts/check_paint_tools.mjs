import assert from 'node:assert/strict';
import path from 'node:path';

const TOP_ORDER = ['selection', 'transform', 'paint', 'smudge', 'eraser', 'layers', 'color'];
const SIDE_ORDER = ['size', 'opacity', 'undo', 'redo'];
const editorOf = page => page.getByTestId('paint-editor');
export async function action(page, name) {
  const item = page.getByTestId('paint-' + name);
  if (!await item.isVisible()) await page.getByTestId('paint-actions').click();
  return item;
}

export async function closePaintPanels(page) {
  if (await page.locator('#paint-actions-panel:visible, #paint-brush-panel:visible, #paint-layers-panel:visible').count()) {
    await page.keyboard.press('Escape');
  }
}

export async function ensurePaintTool(page, name) {
  await closePaintPanels(page);
  const button = page.getByTestId(name === 'brush' ? 'paint-brush-panel-toggle' : 'paint-tool-' + name);
  if (await button.getAttribute('aria-pressed', { timeout: 100 }).catch(() => '') === 'true' && await button.isVisible()) return;
  if (!await button.isVisible()) {
    if (['geometry','picker','bucket'].includes(name)) await page.getByTestId('paint-actions').click();
    else {
      await page.getByTestId('paint-tool-selection').click();
      if (!await button.isVisible()) await page.getByTestId('paint-tool-selection').click();
    }
  }
  await button.click();
}

function visiblePaintPanels(page) {
  return page.locator('#paint-brush-panel:visible, #paint-layers-panel:visible').evaluateAll(panels =>
    panels.map(el => ({ id: el.id, position: getComputedStyle(el).position })));
}

export async function openPaintPanel(page, name) {
  const id = suffix => page.getByTestId('paint-' + suffix);
  if (name === 'brush') {
    if (!await id('brush-library').isVisible()) {
      await ensurePaintTool(page, 'brush');
      await id('brush-panel-toggle').click();
    }
  } else if (name === 'color') {
    await closePaintPanels(page);
    await id('drop-well').click();
  } else {
    if (!await id('layers').isVisible()) await id('layers-panel-toggle').click();
    await id('tab-' + (name === 'paper' ? 'paper' : 'layers')).click();
  }
  const panels = await visiblePaintPanels(page);
  assert.equal(panels.length, 1);
  assert.equal(panels[0].position, 'absolute');
  return panels;
}

export const revealHostLan = page => action(page, 'lan-open');
export const setBrushSize = (page, value) => page.getByTestId('paint-quick-size').fill(String(value));

export async function paintPlacement(page) {
  await closePaintPanels(page);
  const measured = await editorOf(page).evaluate((root) => {
    const box = (el) => {
      if (!el) return null;
      const style = getComputedStyle(el);
      const rect = el.getBoundingClientRect();
      if (el.hidden || style.display === 'none' || style.visibility === 'hidden' || rect.width < 2 || rect.height < 2) return null;
      return { x: rect.x, y: rect.y, width: rect.width, height: rect.height, cx: rect.x + rect.width / 2, cy: rect.y + rect.height / 2 };
    };
    const first = (selectors) => {
      for (const selector of selectors) {
        const found = box(root.querySelector(selector));
        if (found) return found;
      }
      return null;
    };
    const view = box(root.querySelector('[data-testid="paint-viewport"]'));
    const top = {
      selection: first(['[data-testid="paint-tool-select"]', '[data-testid="paint-tool-selection"]', '[aria-label="选区"]', '[aria-label="矩形选区"]']),
      transform: first(['[data-testid="paint-tool-transform"]', '[aria-label="变换"]', '[data-testid="paint-tool-move"]', '[aria-label="移动"]']),
      paint: first(['[data-testid="paint-tool-paint"]', '[aria-label="绘画"]', '[data-testid="paint-tool-brush"]', '[aria-label="画笔"]']),
      smudge: first(['[data-testid="paint-tool-smudge"]', '[aria-label="涂抹"]']),
      eraser: first(['[data-testid="paint-tool-eraser"]', '[aria-label="橡皮"]']),
      layers: first(['[data-testid="paint-layers-panel-toggle"]', '[aria-label="图层"]']),
      color: first(['[data-testid="paint-color-toggle"]', '[data-testid="paint-color-panel-toggle"]', '[aria-label="颜色"]', '[data-testid="paint-drop-well"]']),
    };
    const sidebar = {
      size: first(['[data-testid="paint-quick-size"]', '[aria-label="笔刷大小"]']),
      opacity: first(['[data-testid="paint-quick-opacity"]', '[aria-label="笔刷不透明度"]']),
      undo: first(['[data-testid="paint-undo"]', 'button[aria-label="撤销"]', 'button[title="撤销"]']),
      redo: first(['[data-testid="paint-redo"]', 'button[aria-label="重做"]', 'button[title="重做"]']),
    };
    return { view, top, sidebar };
  });
  for (const name of TOP_ORDER) assert.ok(measured.top[name], `missing top ${name} control`);
  for (const name of SIDE_ORDER) assert.ok(measured.sidebar[name], `missing sidebar ${name} control`);
  const top = TOP_ORDER.map((name) => ({ name, ...measured.top[name] })).sort((a, b) => a.cx - b.cx || a.cy - b.cy);
  const topNames = top.map((item) => item.name);
  assert.deepEqual(topNames, TOP_ORDER, `top controls are not selection, transform, paint, smudge, eraser, layers, color: ${topNames.join(',')}`);
  const topSpread = Math.max(...top.map((item) => item.cy)) - Math.min(...top.map((item) => item.cy));
  assert.ok(topSpread <= 36, `top controls are not on one row: ${topSpread}`);
  assert.ok(top.every((item) => item.cy < measured.view.y + 48), 'top controls are not above the canvas');
  const side = SIDE_ORDER.map((name) => measured.sidebar[name]);
  assert.ok(side.every((item) => item.cx < measured.view.x + 72), 'sliders, undo, and redo are not in the side rail');
  assert.ok(measured.sidebar.undo.cy + 4 >= measured.sidebar.size.cy, 'undo is not with the side sliders');
  assert.ok(measured.sidebar.redo.cy + 4 >= measured.sidebar.undo.cy, 'redo is not with undo');
  assert.ok(Math.min(measured.sidebar.size.cy, measured.sidebar.opacity.cy) > Math.max(...top.map((item) => item.cy)) - 8, 'side sliders sit in the top tool row');
  return {
    top: topNames,
    sidebar: [...SIDE_ORDER].sort((a, b) => measured.sidebar[a].cy - measured.sidebar[b].cy || measured.sidebar[a].cx - measured.sidebar[b].cx),
    relations: 'top-row;sidebar-left-of-canvas;sliders-above-history',
  };
}

async function selectionToolbar(page) {
  const toolbar = editorOf(page).getByTestId('paint-selection-toolbar');
  await toolbar.waitFor();
  const place = await toolbar.evaluate((el) => {
    const bar = el.getBoundingClientRect();
    const view = document.querySelector('[data-testid="paint-viewport"]').getBoundingClientRect();
    const near = bar.bottom >= view.top - 8 && bar.top <= view.bottom + 8 && bar.left < view.right && bar.right > view.left;
    return { near, drawer: Boolean(el.closest('.paint-drawer')) };
  });
  assert.equal(place.drawer, false, 'selection actions are inside a drawer');
  assert.equal(place.near, true, 'selection toolbar is not on the canvas');
  return toolbar;
}

export async function fillSelection(page) {
  const toolbar = await selectionToolbar(page);
  assert.match(await toolbar.getByTestId('paint-fill-solid').getAttribute('aria-label'), /填[充满]选区/);
  const fill = toolbar.getByTestId('paint-fill-solid');
  if (await fill.count()) await fill.click();
  else await toolbar.getByRole('button', { name: /填满选区/ }).click();
}

// Run in a fresh, disposable project, through the same controls used for drawing.
async function checkTouchHistory(page) {
  const stage = page.getByTestId('paint-stage');
  const ink = async () => Number(await page.getByTestId('paint-ink').innerText());
  await openPaintPanel(page, 'brush');
  await page.getByTestId('paint-palm').uncheck();
  await closePaintPanels(page);
  const before = await ink();
  const dispatch = steps => stage.evaluate((canvas, steps) => {
    const rect = canvas.getBoundingClientRect();
    for (const [type, id, x, y] of steps) {
      canvas.dispatchEvent(new PointerEvent('pointer' + type, {
        bubbles: true, cancelable: true, pointerType: 'touch', pointerId: id,
        clientX: rect.left + rect.width / 2 + x, clientY: rect.top + rect.height / 2 + y,
        button: 0, buttons: type === 'up' ? 0 : 1, pressure: 0.7,
      }));
    }
  }, steps);
  await dispatch([['down',11,0,0],['move',11,50,0],['down',12,65,10],
    ['up',12,65,10],['move',11,92,0],['up',11,92,0]]);
  const drawn = await ink();
  assert.ok(drawn > before, 'a late second finger must preserve an established finger stroke');
  async function chord(count) {
    const ids = Array.from({ length: count }, (_, i) => i);
    const steps = ['down','move','up'].flatMap(type => ids.map(i => [type, 20 + i, i * 24 + (type === 'down' ? 0 : 10), 24]));
    await dispatch(steps);
  }
  await chord(2);
  assert.equal(await ink(), before, 'two-finger tap with slight drift must undo without adding a dot');
  await chord(3);
  assert.equal(await ink(), drawn, 'three-finger tap with slight drift must redo');
  await chord(2);
  await openPaintPanel(page, 'brush');
  await page.getByTestId('paint-palm').check();
  await closePaintPanels(page);
}

export async function checkPaintTools(page, stroke, shots) {
  const id = name => page.getByTestId('paint-' + name);
  const stage = id('stage');
  const tool = name => ensurePaintTool(page, name);
  const color = value => id('color').fill(value);
  const undo = () => id('editor').getByRole('button', { name: '撤销', exact: true }).click();
  const point = (x, y) => stage.evaluate((el, [x, y]) => {
    const bounds = el.getBoundingClientRect();
    return { x: bounds.left + x * bounds.width / el.width, y: bounds.top + y * bounds.height / el.height };
  }, [x, y]);
  const pixel = (x, y) => stage.evaluate((el, [x, y]) => [...el.getContext('2d').getImageData(x, y, 1, 1).data], [x, y]);
  const white = [255, 255, 255, 255];
  const green = [11, 162, 98, 255];
  await tool('geometry');
  await page.getByLabel('几何形状').selectOption('rect');
  await color('#111111');
  await stroke(stage, [[50, 50], [185, 170]], { pointerType: 'mouse' });
  const edge = await pixel(50, 97);
  assert.ok(edge[0] < 150, 'geometry must leave a closed ink outline');
  await openPaintPanel(page, 'layers');
  await id('add-layer').click();
  await closePaintPanels(page);
  await tool('brush');
  await color('#0ba262');
  // The same outline must produce different results for a solid fill and a dropped colour.
  const direct = await action(page, 'action-whole-layer-fill');
  assert.equal((await direct.innerText()).trim(), '整层填色');
  await direct.click();
  assert.deepEqual(await pixel(90, 98), green);
  assert.deepEqual(await pixel(20, 91), green);
  assert.deepEqual(await pixel(50, 97), green);
  assert.equal(await id('selection-mask').count(), 0);
  assert.equal(await id('brush-panel-toggle').getAttribute('aria-pressed'), 'true');
  await undo();
  assert.deepEqual(await pixel(50, 97), edge);
  await tool('select-rect');
  await stroke(stage, [[30, 70], [90, 135]], { pointerType: 'mouse' });
  await tool('brush');
  const selectedFill = await action(page, 'action-solid-fill');
  assert.equal((await selectedFill.innerText()).trim(), '填充选区');
  await selectedFill.click();
  for (const x of [37, 50, 70]) assert.deepEqual(await pixel(x, 97), green);
  assert.deepEqual(await pixel(100, 97), white);
  assert.equal(await id('selection-mask').count(), 1);
  await undo();
  await page.keyboard.press('Control+d');
  assert.deepEqual(await pixel(50, 97), edge);
  const drop = await id('drop-well').boundingBox();
  const target = await point(95, 94);
  for (const interrupt of ['escape', 'second-touch']) {
    await page.mouse.move(drop.x + drop.width / 2, drop.y + drop.height / 2);
    await page.mouse.down();
    await page.mouse.move(target.x, target.y, { steps: 8 });
    if (interrupt === 'escape') await page.keyboard.press('Escape');
    else await stage.evaluate(el => el.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true, cancelable: true, pointerType: 'touch', pointerId: 77, buttons: 1,
    })));
    await page.mouse.up();
    assert.deepEqual(await pixel(90, 98), white, interrupt + ' must cancel ColorDrop');
  }
  const dragColor = async () => {
    await page.mouse.move(drop.x + drop.width / 2, drop.y + drop.height / 2);
    await page.mouse.down();
    await page.mouse.move(target.x, target.y, { steps: 16 });
    await page.mouse.up();
  };
  await dragColor();
  assert.deepEqual(await pixel(90, 98), green);
  assert.deepEqual(await pixel(20, 91), green, 'dropping color with the brush active must cover the entire top layer');
  assert.deepEqual(await pixel(50, 97), green, 'full fill must cover the underlying outline');
  await undo();
  assert.deepEqual(await pixel(50, 97), edge, 'undo must reveal the original outline');
  await tool('bucket');
  await dragColor();
  assert.deepEqual(await pixel(90, 98), green, 'bucket mode must still support dropping color into a bounded region');
  assert.deepEqual(await pixel(20, 91), white, 'bucket mode must preserve areas outside its boundary');
  assert.deepEqual(await pixel(50, 97), edge, 'bucket mode must preserve underlying ink');
  await undo();
  assert.deepEqual(await pixel(90, 98), white);
  await stroke(stage, [[95, 94]], { pointerType: 'pen' });
  assert.deepEqual(await pixel(90, 98), green);
  assert.deepEqual(await pixel(20, 91), white);
  await tool('picker');
  await stroke(stage, [[50, 97]], { pointerType: 'pen' });
  const hex = '#' + edge.slice(0, 3).map(v => v.toString(16).padStart(2, '0')).join('');
  assert.equal(await id('color').inputValue(), hex);
  await tool('eraser');
  await stroke(stage, [[88, 98], [100, 98]], { pointerType: 'mouse' });
  assert.deepEqual(await pixel(92, 98), white, 'eraser must reveal the underlying paper along the stroke');
  assert.deepEqual(await pixel(100, 98), white, 'eraser must reach the last point');
  assert.deepEqual(await pixel(115, 98), green, 'eraser must preserve pigment outside the stroke');
  await undo();
  assert.deepEqual(await pixel(92, 98), green, 'undo must restore erased pigment');
  await tool('smudge');
  const beforeSmudge = await pixel(186, 115);
  await stroke(stage, [[170, 115], [175, 115], [180, 115], [185, 115], [190, 115]], { pointerType: 'mouse' });
  assert.notDeepEqual(await pixel(186, 115), beforeSmudge, 'smudge should carry pigment across the color edge');
  await undo();
  await undo(); // Undo the bucket operation.
  await color('#0ba262');
  assert.equal(await id('selection-toolbar').isVisible().catch(() => false), false, 'selection toolbar is visible without a selection');
  for (const [name, points] of [
    ['select-rect', [[60, 65], [145, 135]]],
    ['select-ellipse', [[60, 65], [145, 135]]],
    ['select-lasso', [[60, 65], [145, 65], [100, 135], [60, 65]]],
    ['select-wand', [[95, 94]]],
  ]) {
    await tool(name);
    if (name === 'select-wand') {
      await stroke(stage, points, { pointerType: 'mouse' });
    } else {
      for (const [i, p] of points.entries()) {
        const pos = await point(...p);
        await page.mouse.move(pos.x, pos.y);
        if (i === 0) await page.mouse.down();
      }
      assert.ok(await page.locator('.paint-stage-frame svg path, .paint-stage-frame svg rect, .paint-stage-frame svg ellipse, .paint-stage-frame svg polyline').count(), name + ' must show a live outline during drag');
      if (name === 'select-rect') {
        const ants = id('selection-gesture').locator('path');
        assert.deepEqual(await ants.evaluateAll(nodes => nodes.map(el => getComputedStyle(el).stroke)), ['rgb(0, 0, 0)', 'rgb(255, 255, 255)']);
        await stage.screenshot({ path: path.join(shots, 'selection-drag.png') });
      }
      await page.mouse.up();
    }
    await fillSelection(page);
    assert.deepEqual(await pixel(101, 93), green, name + ' should allow filling inside');
    assert.deepEqual(await pixel(20, 91), white, name + ' should protect outside');
    await undo();
    await page.keyboard.press('Control+d');
    assert.equal(await id('selection-mask').count(), 0);

  }
  await tool('bucket');
  await page.locator('[data-testid="paint-fill-solid"]:visible').click();
  assert.deepEqual(await pixel(20, 91), green, 'explicit whole-layer fill should cover outside the outline');
  await undo();
  await undo(); // Remove the empty colour layer.
  await undo(); // Remove the ink outline.
  await tool('brush');
  assert.deepEqual(await pixel(50, 97), white);
  const desktop = page.viewportSize();
  for (const [width, height] of [[390, 844], [844, 390], [768, 1024], [1024, 768]]) {
    await page.setViewportSize({ width, height });
    await (await action(page,'fit')).click(); await closePaintPanels(page);
    if (width === 390) await page.screenshot({ path: path.join(shots, 'paint-phone.png') });
    const workspace = await id('viewport').boundingBox();
    assert.ok(workspace.width >= width * 0.75 && workspace.height >= height * 0.45,
      `drawing area too small at ${width}×${height}: ${JSON.stringify(workspace)}`);
    for (const control of ['save', 'close', 'drop-well', 'tool-select-ellipse', 'tool-bucket', 'tool-brush']) {
      if (['save','close','tool-bucket'].includes(control)) await action(page,control);
      else if (control === 'tool-select-ellipse') await ensurePaintTool(page,'select-ellipse');
      else await closePaintPanels(page);
      const button = id(control);
      await button.scrollIntoViewIfNeeded();
      assert.ok(await button.evaluate(el => {
        const r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
      }), control + ' must be reachable at ' + width);
    }
  }
  await page.setViewportSize(desktop);
  await (await action(page,'fit')).click(); await closePaintPanels(page);
  const layersPanel = await openPaintPanel(page, 'layers');
  await openPaintPanel(page, 'color');
  const colorPanel = await visiblePaintPanels(page);
  assert.equal(colorPanel.length, 1);
  assert.notEqual(colorPanel[0].id, layersPanel[0].id);
  await closePaintPanels(page);
  await paintPlacement(page);
  await ensurePaintTool(page, 'brush');
  await checkTouchHistory(page);
}
