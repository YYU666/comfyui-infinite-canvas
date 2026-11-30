import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { createPaintData } from '../src/paint-document.js';

// Exercise the shipped newline-delimited MCP transport, current-page lease and
// editor. Never route this fixture to a production project or generation job.
export async function openPaintFixture(browser, base, token, python, name, paper, { captureWebTool = false } = {}) {
  const headers = { 'Content-Type': 'application/json', 'X-H3-Token': token };
  const project = await fetch(base + '/api/projects', {
    method: 'POST',
    headers,
    body: JSON.stringify({
      name,
      canvas: {
        nodes: [
          {
            id: 'drawing',
            type: 'paint',
            position: { x: 60, y: 60 },
            data: createPaintData({ title: name, paper, outputMode: 'composite' }),
          },
          {
            id: 'next',
            type: 'generator',
            position: { x: 490, y: 60 },
            data: { title: '图生图', mode: 'qwenEdit', qwenModel: 'h3_image', status: 'idle' },
          },
        ],
        edges: [],
        viewport: { x: 50, y: 60, zoom: 0.85 },
      },
    }),
  });
  const doc = await project.json();
  assert.ok(project.ok, JSON.stringify(doc));
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  let proc;
  try {
    if (captureWebTool) {
      await page.addInitScript(() => {
        Object.defineProperty(document, 'modelContext', { configurable: true, value: {
          registerTool(tool) {
            if (tool.name === 'canvas_paint') window.runPaintTool = tool.execute;
          },
        } });
      });
    }
    await page.goto(base);
    await page.locator('.project-entry').filter({ hasText: name }).locator('.project-open').click();
    await page.locator('.react-flow__node[data-id="drawing"]').waitFor();
    await page.waitForFunction(
      async (id) => (await fetch('/api/agent/canvas/current?projectId=' + id)).ok,
      doc.id,
    );
    proc = spawn(python, ['-X', 'utf8', 'agent_mcp.py'], {
      stdio: ['pipe', 'pipe', 'inherit'],
      env: { ...process.env, H3_WORKBENCH_URL: base, H3_WORKBENCH_TOKEN: token },
    });
    const lines = createInterface({ input: proc.stdout })[Symbol.asyncIterator]();
    let seq = 0;
    async function rpc(method, params) {
      const id = ++seq;
      proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
      const { value, done } = await lines.next();
      assert.ok(!done, 'MCP stopped');
      const response = JSON.parse(value);
      assert.equal(response.id, id);
      assert.ok(!response.error, JSON.stringify(response.error));
      return response.result;
    }
    const resource = await rpc('resources/read', {uri:'canvas://paint'});
    const schema = JSON.parse(resource.contents[0].text);
    assert.equal(schema.tool,'canvas_paint');
    assert.ok(schema.inputSchema.properties.points.items.properties.pressure);
    async function call(tool, args) {
      const response = await rpc('tools/call', { name: tool, arguments: { projectId: doc.id, ...args } });
      assert.ok(!response.isError, JSON.stringify(response.content));
      const result = JSON.parse(response.content[0].text).result;
      assert.ok(result?.ok, JSON.stringify(result));
      return result;
    }
    const paint = (action, {opId, ...args} = {}) =>
      call('canvas_call', {tool:'canvas_paint', opId, args:{nodeId:'drawing',action,...args}});
    const read = async () =>
      await (await fetch(base + '/api/projects/' + doc.id, { headers: { 'X-H3-Token': token } })).json();
    return {
      page,
      paint,
      call,
      read,
      id: doc.id,
      close: async () => {
        proc.stdin.end();
        await page.close();
      },
    };
  } catch (e) {
    proc?.stdin.end();
    await page.close();
    throw e;
  }
}

async function assertReachable(page, testId, minSize) {
  const target = page.getByTestId(testId);
  assert.equal(await target.count(), 1, testId);
  const box = await target.evaluate((el, min) => {
    const rect = el.getBoundingClientRect();
    const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
    return {
      ok: rect.width >= min && rect.height >= min && rect.left >= -1 && rect.right <= innerWidth + 1 && rect.top >= -1 && rect.bottom <= innerHeight + 1 && !!hit && (hit === el || el.contains(hit)),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
      left: Math.round(rect.left),
      right: Math.round(rect.right),
      top: Math.round(rect.top),
      bottom: Math.round(rect.bottom),
      innerWidth,
      innerHeight,
      hit: hit ? `${hit.tagName}.${hit.getAttribute('data-testid') || hit.className || ''}` : '',
    };
  }, minSize);
  assert.equal(box.ok, true, `${testId} unreachable ${JSON.stringify(box)}`);
}

export async function checkLayerDiscoverability(page) {
  const label = await page.getByTestId('paint-layers-panel-toggle').evaluate((el) => {
    const name = el.querySelector('.paint-tool-name');
    const icon = el.querySelector('svg');
    if (!name || !icon) return { ok: false, reason: 'missing label' };
    const text = name.getBoundingClientRect();
    const mark = icon.getBoundingClientRect();
    const style = getComputedStyle(name);
    const beside = text.left >= mark.right - 2 && Math.abs((text.top + text.bottom) / 2 - (mark.top + mark.bottom) / 2) <= 12;
    const shown = style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity) > 0.9 && text.width >= 16 && text.height >= 10 && (style.clipPath === 'none' || !style.clipPath.includes('inset'));
    return { ok: name.textContent.trim() === '图层' && beside && shown, text: name.textContent.trim(), beside, shown, textWidth: Math.round(text.width), clip: style.clipPath };
  });
  assert.equal(label.ok, true, `图层 label ${JSON.stringify(label)}`);
  for (const [id, min] of [
    ['paint-layers-panel-toggle', 44],
    ['paint-brush-panel-toggle', 44],
    ['paint-tool-smudge', 44],
    ['paint-tool-eraser', 44],
    ['paint-actions', 44],
    ['paint-tool-selection', 44],
    ['paint-tool-transform', 44],
    ['paint-save', 44],
    ['paint-close', 44],
    ['paint-drop-well', 36],
  ]) await assertReachable(page, id, min);
}

export async function checkNewLayerAction(page) {
  const button = page.getByTestId('paint-add-layer');
  assert.equal(await button.count(), 1);
  assert.equal(await page.locator('.paint-layer-ops [data-testid="paint-add-layer"]').count(), 0);
  const info = await button.evaluate((el) => {
    const rect = el.getBoundingClientRect();
    const list = document.querySelector('[data-testid="paint-layers"] .paint-layers');
    const listRect = list ? list.getBoundingClientRect() : null;
    const hit = document.elementFromPoint(rect.left + Math.min(28, rect.width / 2), rect.top + rect.height / 2);
    return {
      text: el.innerText.replace(/\s+/g, ' ').trim(),
      name: el.getAttribute('aria-label') || '',
      width: rect.width,
      height: rect.height,
      above: Boolean(listRect) && rect.bottom <= listRect.top + 1,
      reachable: rect.width >= 44 && rect.height >= 44 && !!hit && (hit === el || el.contains(hit)),
    };
  });
  assert.equal(info.text, '+ 新建图层');
  assert.equal(info.name, '新建图层');
  assert.equal(info.above, true, JSON.stringify(info));
  assert.equal(info.reachable, true, JSON.stringify(info));
  assert.equal(await button.isDisabled(), false);
}

export async function checkPaintNavigation(page, closeLabel) {
  for (const [key, label] of [
    ['paint-save', '保存'],
    ['paint-close', closeLabel],
  ]) {
    const button = page.getByTestId(key);
    assert.equal(await button.count(), 1);
    assert.equal((await button.innerText()).trim(), label);
    const reachable = await button.evaluate((el) => {
      const box = el.getBoundingClientRect();
      const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
      return (
        box.width >= 44 &&
        box.height >= 44 &&
        box.left >= 0 &&
        box.right <= innerWidth &&
        box.top >= 0 &&
        box.bottom <= innerHeight &&
        el.contains(hit)
      );
    });
    assert.ok(reachable, label + '须常驻且可直接点按');
  }
}

export async function checkPaintMcp(browser, base, token, python) {
  const f = await openPaintFixture(browser, base, token, python, 'MCP 压感回归', {
    width: 240,
    height: 128,
    background: 'white',
  }, { captureWebTool: true });
  const { page, paint, read } = f;
  try {
    await paint('open');
    await checkPaintNavigation(page, '返回画布');
    await checkLayerDiscoverability(page);
    await page.setViewportSize({ width: 768, height: 1024 });
    await checkLayerDiscoverability(page);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.keyboard.press('Backslash');
    await page.locator('[data-testid="paint-editor"][data-focus="true"]').waitFor();
    await checkPaintNavigation(page, '返回画布');
    await page.keyboard.press('Backslash');
    await page.locator('[data-testid="paint-editor"][data-focus="false"]').waitFor();
    await checkLayerDiscoverability(page);
    await page.setViewportSize({ width: 1440, height: 900 });
    const configure = await paint('configure', {
      tool: 'brush',
      brushId: 'builtin-hard-round',
      color: '#265546',
      size: 32,
      pressureSize: true,
    });
    const concurrent = await page.evaluate(async () => {
      const run = () => window.runPaintTool({ nodeId: 'drawing', action: 'state' });
      return (await Promise.all([run(), run()])).map(JSON.parse);
    });
    assert.equal(concurrent.filter(r => r.ok).length, 1);
    assert.match(concurrent.find(r => !r.ok).error, /仍在进行/);
    const invalidView = await page.evaluate(async () => {
      const frame = document.querySelector('.paint-stage-frame');
      const transform = frame.style.transform;
      frame.style.transform = 'scale(0)';
      try {
        return JSON.parse(await window.runPaintTool({ nodeId: 'drawing', action: 'stroke', points: [{ x: 20, y: 20, pressure: 0 }] }));
      } finally { frame.style.transform = transform; }
    });
    assert.equal(invalidView.ok, false);
    assert.match(invalidView.error, /视图变换无效/);
    const points = Array.from({ length: 40 }, (_, i) => ({
      x: 20 + i * 5,
      y: 55,
      pressure: i < 12 ? 0.12 : i > 22 ? 0.94 : 0.12 + (i - 11) * 0.07,
    }));
    const key = 'mcp-pressure-' + Date.now();
    const stroke = await paint('stroke', { layerId: configure.activeLayerId, points, opId: key });
    assert.ok(stroke.changed);
    await paint('stroke', { layerId: configure.activeLayerId, points, opId: key });
    const widths = await page.getByTestId('paint-stage').evaluate((el) => {
      const { data } = el.getContext('2d').getImageData(0, 0, el.width, el.height);
      return [45, 185].map(
        (x) =>
          Array.from({ length: el.height }, (_, y) => data[(el.width * y + x) * 4] < 185).filter(Boolean)
            .length,
      );
    });
    assert.ok(widths[0] >= 1 && widths[1] >= widths[0] * 3, JSON.stringify(widths));
    await paint('undo');
    assert.deepEqual((await paint('sample', { points: [{ x: 45, y: 55 }] })).rgba[0], [255, 255, 255, 255]);
    await paint('redo');
    const controls = (await paint('controls')).controls;
    const layers = controls.find((c) => c.key === 'paint-layers-panel-toggle');
    assert.ok(layers);
    await paint('control', { controlId: layers.id });
    await checkNewLayerAction(page);
    await page.getByTestId('paint-tab-paper').click();
    await page.getByTestId('paint-add-layer').waitFor({ state: 'detached' });
    await page.keyboard.press('Escape');
    await page.locator('#paint-layers-panel').waitFor({ state: 'hidden' });
    await page.getByTestId('paint-layers-panel-toggle').click();
    await page.getByTestId('paint-add-layer').waitFor();
    assert.equal(await page.getByTestId('paint-tab-layers').getAttribute('aria-pressed'), 'true');
    await checkNewLayerAction(page);
    const add = (await paint('controls')).controls.find((c) => c.key === 'paint-add-layer');
    assert.equal(add?.name, '新建图层');
    assert.equal(add?.disabled, false);
    await paint('control', { controlId: add.id });
    const name = (await paint('controls')).controls.find(c => c.key === 'paint-layer-name');
    await paint('control', { controlId: name.id, value: 'MCP 图层' });
    const renamed = await paint('state');
    assert.equal(renamed.layers.length, 2);
    assert.equal(renamed.layers.find(l => l.id === renamed.activeLayerId).name, 'MCP 图层');
    await paint('save');
    await paint('close');
    await page.getByTestId('paint-editor').waitFor({ state: 'hidden' });
    await f.call('canvas_call', {
      tool: 'canvas_connect_nodes',
      args: { sourceId: 'drawing', targetId: 'next', targetHandle: 'references' },
    });
    const saved = await read(),
      art = saved.canvas.nodes.find((n) => n.id === 'drawing').data;
    assert.match(art.assetPath, /^assets\/[0-9a-f]{64}\.png$/);
    assert.ok(
      saved.canvas.edges.some(
        (e) => e.source === 'drawing' && e.target === 'next' && e.targetHandle === 'references',
      ),
    );
    const pixels = async () =>
      await page
        .getByTestId('paint-thumb')
        .locator('img')
        .evaluate(async (img) => {
          await img.decode();
          const canvas = document.createElement('canvas');
          canvas.width = img.naturalWidth;
          canvas.height = img.naturalHeight;
          const ctx = canvas.getContext('2d');
          ctx.drawImage(img, 0, 0);
          return [...ctx.getImageData(185, 55, 1, 1).data];
        });
    assert.deepEqual(await pixels(), [38, 85, 70, 255]);
    await page.reload();
    const row = page.locator('.project-entry').filter({ hasText: 'MCP 压感回归' });
    await page.locator('.react-flow__node[data-id="drawing"]').or(row).first().waitFor();
    if (await row.isVisible()) await row.locator('.project-open').click();
    assert.deepEqual(await pixels(), [38, 85, 70, 255]);
    await page.locator('.react-flow__node[data-id="next"]').click({ position: { x: 20, y: 18 } });
    const reference = page.locator('.qwen-reference-thumb img').first();
    await reference.evaluate((img) => img.decode());
    assert.equal(
      await reference.getAttribute('src'),
      await page.getByTestId('paint-thumb').locator('img').getAttribute('src'),
    );
    console.log(
      'PAINT_MCP_OK',
      JSON.stringify({ widths, thumbnail: art.assetPath, edge: saved.canvas.edges[0].targetHandle }),
    );
  } finally {
    await f.close();
  }
}
