import React, { memo, useEffect, useRef } from 'react';
import { applyStroke, PaintBuffer } from './paint-engine.js';
import { brushState } from './paint-brushes.js';

const width = 128, height = 30;
const points = Array.from({ length: 28 }, (_, i) => {
  const t = i / 27;
  return { x: 8 + t * 112, y: 15 + Math.sin(t * 2 * Math.PI) * 5, pressure: 0.15 + Math.sin(t * Math.PI) * 0.85 };
});

// Use the preset's real stamp, spacing and pressure response for its library sample.
export default memo(function PaintBrushSample({ preset }) {
  const ref = useRef(null);
  useEffect(() => {
    const buffer = new PaintBuffer(width, height);
    const brush = brushState(preset);
    applyStroke(buffer, points, { ...brush, size: Math.min(18, brush.size) }, '#c8d8cf');
    ref.current.getContext('2d').putImageData(new ImageData(buffer.data, width, height), 0, 0);
  }, [preset]);
  return <canvas ref={ref} width={width} height={height} aria-hidden="true" className="paint-brush-sample" />;
});
