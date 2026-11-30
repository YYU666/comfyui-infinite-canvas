import React from 'react';
import './paint-selection.css';

const pathCache = new WeakMap();
const THRESHOLD = 128;

function selectedAt(data, width, height, x, y) {
  if (x < 0 || y < 0 || x >= width || y >= height) return false;
  return data[y * width + x] >= THRESHOLD;
}

function takeEdge(list, cx, cy, dx, dy) {
  let index = list.length - 2;
  if ((dx !== 0 || dy !== 0) && list.length > 2) {
    let best = -Infinity;
    for (let cursor = 0; cursor < list.length; cursor += 2) {
      const ox = list[cursor] - cx;
      const oy = list[cursor + 1] - cy;
      const score = Math.atan2(dx * oy - dy * ox, dx * ox + dy * oy);
      if (score > best) {
        best = score;
        index = cursor;
      }
    }
  }
  const x = list[index];
  const y = list[index + 1];
  list.splice(index, 2);
  return [x, y];
}

function pushPoint(points, x, y) {
  const count = points.length;
  if (count >= 4) {
    const x0 = points[count - 4];
    const y0 = points[count - 3];
    const x1 = points[count - 2];
    const y1 = points[count - 1];
    if ((x0 === x1 && x1 === x) || (y0 === y1 && y1 === y)) {
      points[count - 2] = x;
      points[count - 1] = y;
      return;
    }
  }
  points.push(x, y);
}

function sealLoop(points) {
  if (points.length >= 8) {
    const x0 = points[0];
    const y0 = points[1];
    const x1 = points[2];
    const y1 = points[3];
    const xn = points[points.length - 2];
    const yn = points[points.length - 1];
    if ((xn === x0 && x0 === x1) || (yn === y0 && y0 === y1)) points.splice(0, 2);
  }
  if (points.length < 4) return '';
  let path = `M${points[0]} ${points[1]}`;
  for (let index = 2; index < points.length; index += 2) path += `L${points[index]} ${points[index + 1]}`;
  return `${path}Z`;
}

// One trace per selection object. Later paints reuse the path; drags translate it.
export function selectionBoundaryPath(selection) {
  if (!selection?.bounds || !selection.data) return '';
  const cached = pathCache.get(selection);
  if (cached !== undefined) return cached;
  const { width, height, data, bounds } = selection;
  const stride = width + 1;
  const outgoing = new Map();
  let edgeCount = 0;
  const add = (x0, y0, x1, y1) => {
    const key = x0 + y0 * stride;
    let list = outgoing.get(key);
    if (!list) {
      list = [];
      outgoing.set(key, list);
    }
    list.push(x1, y1);
    edgeCount += 1;
  };
  const left = bounds.x;
  const top = bounds.y;
  const right = Math.min(width - 1, bounds.x + bounds.width - 1);
  const bottom = Math.min(height - 1, bounds.y + bounds.height - 1);
  for (let y = top; y <= bottom; y += 1) {
    const row = y * width;
    for (let x = left; x <= right; x += 1) {
      if (data[row + x] < THRESHOLD) continue;
      if (!selectedAt(data, width, height, x, y - 1)) add(x, y, x + 1, y);
      if (!selectedAt(data, width, height, x, y + 1)) add(x + 1, y + 1, x, y + 1);
      if (!selectedAt(data, width, height, x - 1, y)) add(x, y + 1, x, y);
      if (!selectedAt(data, width, height, x + 1, y)) add(x + 1, y, x + 1, y + 1);
    }
  }
  let path = '';
  const limit = edgeCount + 2;
  for (const [startKey, edges] of outgoing) {
    while (edges.length) {
      const sy = Math.floor(startKey / stride);
      const sx = startKey - sy * stride;
      const points = [sx, sy];
      let cursor = startKey;
      let cx = sx;
      let cy = sy;
      let dx = 0;
      let dy = 0;
      let steps = 0;
      while (steps < limit) {
        const list = outgoing.get(cursor);
        if (!list?.length) break;
        const [x, y] = takeEdge(list, cx, cy, dx, dy);
        steps += 1;
        const next = x + y * stride;
        if (next === startKey) break;
        pushPoint(points, x, y);
        dx = x - cx;
        dy = y - cy;
        cx = x;
        cy = y;
        cursor = next;
      }
      path += sealLoop(points);
    }
  }
  pathCache.set(selection, path);
  return path;
}

function round(value) {
  return Math.round(value * 10) / 10;
}

export function selectionGesturePath(gesture) {
  if (!gesture?.start && gesture?.kind !== 'freehand') return '';
  if (gesture.kind === 'rect') {
    const start = gesture.start;
    const end = gesture.end || start;
    const x = round(Math.min(start.x, end.x));
    const y = round(Math.min(start.y, end.y));
    const width = round(Math.abs(end.x - start.x));
    const height = round(Math.abs(end.y - start.y));
    if (width < 0.5 && height < 0.5) return '';
    return `M${x} ${y}H${x + width}V${y + height}H${x}Z`;
  }
  if (gesture.kind === 'ellipse') {
    const start = gesture.start;
    const end = gesture.end || start;
    const cx = round((start.x + end.x) / 2);
    const cy = round((start.y + end.y) / 2);
    const rx = round(Math.abs(end.x - start.x) / 2);
    const ry = round(Math.abs(end.y - start.y) / 2);
    if (rx < 0.5 && ry < 0.5) return '';
    if (rx < 0.5) return `M${cx} ${round(cy - ry)}L${cx} ${round(cy + ry)}`;
    if (ry < 0.5) return `M${round(cx - rx)} ${cy}L${round(cx + rx)} ${cy}`;
    return `M${round(cx - rx)} ${cy}A${rx} ${ry} 0 1 0 ${round(cx + rx)} ${cy}A${rx} ${ry} 0 1 0 ${round(cx - rx)} ${cy}Z`;
  }
  if (gesture.kind === 'freehand') {
    const points = gesture.points || [];
    if (points.length < 2) return '';
    let path = `M${round(points[0].x)} ${round(points[0].y)}`;
    for (let index = 1; index < points.length; index += 1) path += `L${round(points[index].x)} ${round(points[index].y)}`;
    return points.length >= 3 ? `${path}Z` : path;
  }
  return '';
}

export function selectionPolygonPath(points, cursor) {
  if (!points?.length) return '';
  const chain = cursor ? [...points, cursor] : points;
  let path = `M${round(chain[0].x)} ${round(chain[0].y)}`;
  for (let index = 1; index < chain.length; index += 1) path += `L${round(chain[index].x)} ${round(chain[index].y)}`;
  return path;
}

function Ants({ d }) {
  if (!d) return null;
  return (
    <>
      <path className="paint-selection-ants paint-selection-ants-black" d={d} />
      <path className="paint-selection-ants paint-selection-ants-white" d={d} />
    </>
  );
}

export default function PaintSelectionOverlay({ width, height, selection, motion, gesture, polygon, polygonCursor, zoom, committed }) {
  const unit = 1 / Math.max(Number(zoom) || 1, 0.01);
  const mask = motion?.base || selection;
  const boundary = selectionBoundaryPath(mask);
  const gesturePath = selectionGesturePath(gesture);
  const polygonPath = selectionPolygonPath(polygon, polygonCursor);
  const anchor = polygon?.length ? polygon[0] : null;
  if (!boundary && !gesturePath && !polygonPath && !anchor) return null;
  const shift = motion ? `translate(${motion.dx || 0} ${motion.dy || 0})` : undefined;
  return (
    <svg
      className="paint-selection-overlay"
      data-testid="paint-selection-overlay"
      viewBox={`0 0 ${width} ${height}`}
      aria-hidden="true"
      style={{ '--paint-selection-unit': unit }}
    >
      {committed && boundary && <g data-testid="paint-selection-shade">
        <defs><pattern id="paint-protected-stripes" patternUnits="userSpaceOnUse" width={8 * unit} height={8 * unit}
          patternTransform="rotate(45)"><rect width={2 * unit} height={8 * unit} fill="#777" opacity=".24" /></pattern></defs>
        <path d={`M0 0H${width}V${height}H0Z ${boundary}`} fill="url(#paint-protected-stripes)" fillRule="evenodd" />
      </g>}
      {boundary ? <g data-testid="paint-selection-mask" transform={shift}><Ants d={boundary} /></g> : null}
      {gesturePath ? <g data-testid="paint-selection-gesture"><Ants d={gesturePath} /></g> : null}
      {polygonPath ? <g data-testid="paint-selection-polygon"><Ants d={polygonPath} /></g> : null}
      {anchor ? <circle className="paint-selection-anchor" data-testid="paint-selection-polygon-anchor" cx={anchor.x} cy={anchor.y} r={14 * unit} /> : null}
    </svg>
  );
}
