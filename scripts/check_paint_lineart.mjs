import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { createPaintData, paintSignature } from '../src/paint-document.js';
import { action, ensurePaintTool, openPaintPanel, closePaintPanels } from './check_paint_tools.mjs';

export const studyName = '风起时 · 发丝与衣褶试画';

async function pngFromSvg(page, svg) {
  return page.evaluate(async (source) => {
    const image = new Image();
    image.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(source);
    await image.decode();
    const canvas = document.createElement('canvas');
    canvas.width = image.width;
    canvas.height = image.height;
    canvas.getContext('2d').drawImage(image, 0, 0);
    return canvas.toDataURL('image/png');
  }, svg);
}

export async function createStudyProject(page, base, token) {
  const original = await readFile(new URL('../fixtures/paint-seam-study.svg', import.meta.url), 'utf8');
  const png = await pngFromSvg(page, original);
  const cover = await pngFromSvg(
    page,
    original.replace('<title>', '<rect width="480" height="512" fill="#fff"/><title>'),
  );
  const patched = original.replace(
    '</svg>',
    '<path d="M111 416 H113 M402 374 V377" fill="none" stroke="#171719" stroke-width="2" stroke-linecap="butt"/></svg>',
  );
  const truth = await pngFromSvg(page, patched);
  const headers = { 'X-H3-Token': token, 'Content-Type': 'application/json' };
  const json = async (route, options = {}) => {
    const res = await fetch(base + route, { headers, ...options });
    const data = await res.json();
    assert.ok(res.ok, JSON.stringify(data));
    return data;
  };
  const project = await json('/api/projects', {
    method: 'POST',
    body: JSON.stringify({
      name: studyName,
      canvas: { nodes: [], edges: [], viewport: { x: 0, y: 0, zoom: 1 } },
    }),
  });
  const route = '/api/projects/' + project.id;
  const upload = (name, image, revision) =>
    json(route + '/assets/' + name, {
      method: 'PUT',
      headers: { ...headers, 'If-Match': String(revision), 'Content-Type': 'image/png' },
      body: Buffer.from(image.split(',')[1], 'base64'),
    });
  const { asset, revision } = await upload('study.png', png, project.revision);
  const flat = await upload('preview.png', cover, revision);
  const doc = await json(route);
  const paint = createPaintData({
    title: '风起时 · 线稿上色',
    paper: { width: 480, height: 512, background: 'white' },
    outputMode: 'composite',
    touched: true,
    layers: [
      { id: 'color', name: '上色层' },
      { id: 'ink', name: '人物线稿', assetPath: asset.path },
    ],
    activeLayerId: 'color',
    assetPath: flat.asset.path,
    swatches: ['#ca725b', '#526c85', '#b4aa83', '#674e5a'],
    fillSettings: { referenceMode: 'layer', referenceLayerId: 'ink', closeGap: 3 },
  });
  paint.paintSignature = paintSignature(paint);
  doc.canvas = {
    nodes: [{ id: 'lineart', type: 'paint', position: { x: 70, y: 70 }, data: paint }],
    edges: [],
    viewport: { x: 80, y: 40, zoom: 0.9 },
  };
  await json(route, {
    method: 'PUT',
    headers: { ...headers, 'If-Match': String(doc.revision) },
    body: JSON.stringify(doc),
  });
  return { id: project.id, png, truth, assetPath: asset.path };
}

// Compare against an independently traced four-connected region in a hand-closed copy.
async function measure(stage, reference, seed, probes = []) {
  return stage.evaluate(
    async (el, { reference, seed, probes }) => {
      const image = new Image();
      image.src = reference;
      await image.decode();
      const w = el.width,
        h = el.height;
      const source = document.createElement('canvas');
      source.width = w;
      source.height = h;
      const ctx = source.getContext('2d');
      ctx.drawImage(image, 0, 0);
      const ink = ctx.getImageData(0, 0, w, h).data;
      const scene = el.getContext('2d').getImageData(0, 0, w, h).data;
      const pixels = new Uint8Array(w * h);
      const queue = new Int32Array(w * h);
      let head = 0,
        tail = 0;
      function visit(i) {
        if (pixels[i] || ink[4 * i + 3]) return;
        pixels[i] = 1;
        queue[tail++] = i;
      }
      visit(seed[1] * w + seed[0]);
      while (head < tail) {
        const i = queue[head++];
        if (i % w) visit(i - 1);
        if (i % w < w - 1) visit(i + 1);
        if (i >= w) visit(i - w);
        if (i < w * (h - 1)) visit(i + w);
      }
      const colored = (i) => scene[4 * i] === 202 && scene[4 * i + 1] === 114 && scene[4 * i + 2] === 91;
      let outside = 0,
        missed = 0,
        seam = 0;
      for (let i = 0; i < w * h; i++) {
        if (colored(i) === Boolean(pixels[i])) continue;
        const x = i % w,
          y = Math.floor(i / w);
        if ((x >= 110 && x <= 114 && y >= 414 && y <= 417) || (x >= 400 && x <= 403 && y >= 373 && y <= 378))
          seam++;
        else if (colored(i)) outside++;
        else missed++;
      }
      return { area: tail, outside, missed, seam, probes: probes.map(([x, y]) => colored(y * w + x)) };
    },
    { reference, seed, probes },
  );
}

export async function checkPaintLineart(browser, base, token, shots) {
  const host = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const study = await createStudyProject(host, base, token);
  let tablet;
  try {
    await host.goto(base);
    await host.locator('.project-entry').filter({ hasText: studyName }).locator('.project-open').click();
    const node = host.locator('.react-flow__node[data-id="lineart"]');
    const enter = async () => {
      await node.click({ position: { x: 22, y: 18 } });
      await node.getByTestId('paint-open').click();
      await host.waitForFunction(() => {
        const el = document.querySelector('[data-testid="paint-stage"]');
        return el?.width === 480 && el.getContext('2d').getImageData(100, 416, 1, 1).data[0] < 60;
      });
    };
    await enter();
    await openPaintPanel(host, 'layers');
    await host
      .getByTestId('paint-layer-ink')
      .getByRole('button', { name: /^人物线稿 · 参考$/ })
      .click();
    const mark = host.getByTestId('paint-set-reference');
    assert.equal(await mark.getAttribute('aria-pressed'), 'true');
    await mark.click();
    assert.equal(await mark.getAttribute('aria-pressed'), 'false');
    await mark.click();
    await host.getByTestId('paint-layer-color').getByRole('button', { name: '上色层', exact: true }).click();
    await closePaintPanels(host);
    async function prepare(page) {
      await ensurePaintTool(page, 'bucket');
      const ref = page.getByTestId('paint-fill-reference');
      assert.equal(await ref.inputValue(), 'layer:ink');
      assert.equal(await page.getByTestId('paint-fill-gap').inputValue(), '3');
      await page.getByLabel('填色容差', { exact: true }).fill('0');
      await page.getByTestId('paint-color').fill('#ca725b');
    }
    const gap = host.getByTestId('paint-fill-gap');
    await prepare(host);
    const left = [109, 371],
      right = [367, 372],
      pocket = [263, 400];
    const points = [[15, 25], left, right, pocket, [330, 230], [108, 424]];
    async function fill(page, seed, reference, input) {
      const stage = page.getByTestId('paint-stage');
      const target = await stage.evaluate((el, [x, y]) => {
        const rect = el.getBoundingClientRect();
        const cx = rect.left + ((x + 0.5) * rect.width) / el.width;
        const cy = rect.top + ((y + 0.5) * rect.height) / el.height;
        return { cx, cy, hit: document.elementFromPoint(cx, cy) === el };
      }, seed);
      assert.ok(target.hit, 'drawing controls cover test point ' + seed);
      if (input === 'touch') await page.touchscreen.tap(target.cx, target.cy);
      else if (input === 'drop') {
        const well = await page.getByTestId('paint-drop-well').boundingBox();
        await page.mouse.move(well.x + well.width / 2, well.y + well.height / 2);
        await page.mouse.down();
        await page.mouse.move(target.cx, target.cy, { steps: 6 });
        await page.mouse.up();
      } else await page.mouse.click(target.cx, target.cy);
      await page.waitForFunction(
        ([x, y]) =>
          document.querySelector('[data-testid="paint-stage"]').getContext('2d').getImageData(x, y, 1, 1)
            .data[0] === 202,
        seed,
      );
      return measure(stage, reference, seed, points);
    }
    await gap.fill('0');
    const open = await fill(host, left, study.png, 'mouse');
    assert.ok(open.probes[5], 'unrepaired sleeve should leak into the adjacent cuff');
    assert.deepEqual([open.outside, open.missed, open.seam], [0, 0, 0], JSON.stringify(open));
    await host.getByTestId('paint-editor').getByRole('button', { name: '撤销', exact: true }).click();
    await gap.fill('3');
    const closed = await fill(host, left, study.truth, 'drop');
    assert.ok(closed.area > 4000 && closed.area < 12000);
    assert.deepEqual(
      [closed.outside, closed.missed, ...closed.probes.slice(0, 4)],
      [0, 0, false, true, false, false],
      JSON.stringify(closed),
    );
    await host.screenshot({ path: path.join(shots, 'paint-lineart-desktop.png') });
    await host.getByTestId('paint-editor').getByRole('button', { name: '撤销', exact: true }).click();
    await host.getByLabel('填色容差', { exact: true }).fill('12');
    const normal = await fill(host, right, study.truth, 'mouse');
    assert.deepEqual(
      normal.probes,
      [false, false, true, false, false, false],
      'default tolerance leaked across the right seam',
    );
    await host.getByTestId('paint-editor').getByRole('button', { name: '撤销', exact: true }).click();
    await host.getByLabel('填色容差', { exact: true }).fill('0');
    const wide = await fill(host, pocket, study.truth, 'mouse');
    // The pocket opens onto the blouse. A 9px opening should retain connectivity.
    assert.ok(wide.area > 4000 && wide.probes[3] && wide.outside === 0, JSON.stringify(wide));
    const wstage = host.getByTestId('paint-stage');
    assert.equal(
      await wstage.evaluate((el) => el.getContext('2d').getImageData(265, 382, 1, 1).data[0]),
      202,
    );
    await host.getByTestId('paint-editor').getByRole('button', { name: '撤销', exact: true }).click();
    const hair = await fill(host, [330, 230], study.truth, 'mouse');
    assert.equal(hair.outside, 0, JSON.stringify(hair));
    // Follow the narrow transparent lane between parallel hair strands on both sides of the seed.
    assert.ok(
      await wstage.evaluate((el) =>
        [
          [330, 227],
          [332, 237],
        ].every(([x, y]) => el.getContext('2d').getImageData(x, y, 1, 1).data[0] === 202),
      ),
      JSON.stringify(hair),
    );
    await host.getByTestId('paint-editor').getByRole('button', { name: '撤销', exact: true }).click();
    const ref = host.getByTestId('paint-fill-reference');
    await ref.selectOption('active');
    const empty = await fill(host, left, study.png, 'mouse');
    assert.ok(empty.probes[0] && empty.probes[2]);
    await host.getByTestId('paint-editor').getByRole('button', { name: '撤销', exact: true }).click();
    await ref.selectOption('layer:ink');
    await (await action(host, 'save')).click();
    await host.waitForFunction(() =>
      document.querySelector('[data-testid="paint-message"]')?.textContent.includes('已保存'),
    );
    await (await action(host, 'close')).click();
    await host.getByTestId('paint-editor').waitFor({ state: 'hidden' });
    await enter();
    await prepare(host);
    await (await action(host, 'lan-open')).click();
    const link = await host.getByTestId('paint-lan-link').innerText();
    tablet = await browser.newContext({ viewport: { width: 1024, height: 768 }, hasTouch: true });
    const peer = await tablet.newPage();
    await peer.goto(link);
    await peer.getByTestId('paint-editor').waitFor();
    await prepare(peer);
    const touch = await fill(peer, right, study.truth, 'touch');
    assert.ok(touch.area > 4000 && touch.area < 12000);
    assert.deepEqual(
      [touch.outside, touch.missed, ...touch.probes.slice(0, 4)],
      [0, 0, false, false, true, false],
      JSON.stringify(touch),
    );
    await peer.screenshot({ path: path.join(shots, 'paint-lineart-tablet.png') });
    await peer.getByTestId('paint-fill-gap').fill('4');
    await (await action(peer, 'save')).click();
    await peer.waitForFunction(() =>
      document.querySelector('[data-testid="paint-message"]')?.textContent.includes('已保存'),
    );
    await host.waitForFunction(
      ([x, y]) =>
        document.querySelector('[data-testid="paint-stage"]').getContext('2d').getImageData(x, y, 1, 1)
          .data[0] === 202,
      right,
    );
    const disk = await (
      await fetch(base + '/api/projects/' + study.id, { headers: { 'X-H3-Token': token } })
    ).json();
    const saved = disk.canvas.nodes.find((n) => n.id === 'lineart').data;
    assert.deepEqual(saved.fillSettings, { referenceMode: 'layer', referenceLayerId: 'ink', closeGap: 4 });
    assert.equal(saved.activeLayerId, 'color');
    const savedInk = saved.layers.find((l) => l.id === 'ink').assetPath;
    const unchanged = await host.evaluate(
      async ([before, after]) => {
        async function pixels(url) {
          const img = new Image();
          img.src = url;
          await img.decode();
          const canvas = document.createElement('canvas');
          canvas.width = img.width;
          canvas.height = img.height;
          const ctx = canvas.getContext('2d');
          ctx.drawImage(img, 0, 0);
          return ctx.getImageData(0, 0, img.width, img.height).data;
        }
        const [a, b] = await Promise.all([pixels(before), pixels(after)]);
        return a.length === b.length && a.every((value, index) => value === b[index]);
      },
      [study.png, '/api/projects/' + study.id + '/' + savedInk],
    );
    assert.ok(unchanged, 'a fill changed pixels on the original reference layer');
    await openPaintPanel(host, 'layers');
    assert.ok((await host.getByTestId('paint-layer-color').getAttribute('class')).includes('active'));
    await closePaintPanels(host);
    console.log('LINEART_OK', JSON.stringify({ open, closed, wide, hair, touch }));
  } finally {
    await tablet?.close();
    await host.close();
  }
}
