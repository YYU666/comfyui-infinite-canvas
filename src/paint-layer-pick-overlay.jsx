import React, { useEffect, useRef } from 'react';

export function layerPickTint(mask) {
  if (!mask?.width || !mask?.height || !mask.data) return null;
  const rgba = new Uint8ClampedArray(mask.width * mask.height * 4);
  for (let index = 0; index < mask.data.length; index += 1) {
    if (mask.data[index] < 128) continue;
    const offset = index * 4;
    const x = index % mask.width;
    const edge = !x || x === mask.width - 1 || index < mask.width || index >= mask.data.length - mask.width ||
      mask.data[index - 1] < 128 || mask.data[index + 1] < 128 ||
      mask.data[index - mask.width] < 128 || mask.data[index + mask.width] < 128;
    rgba[offset] = 42;
    rgba[offset + 1] = 218;
    rgba[offset + 2] = 232;
    rgba[offset + 3] = edge ? 240 : 64;
  }
  return rgba;
}

export default function PaintLayerPickOverlay({ mask, points = [], width, height }) {
  const canvasRef = useRef(null);
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const context = canvas.getContext('2d');
    context.clearRect(0, 0, canvas.width, canvas.height);
    const tint = layerPickTint(mask);
    if (!tint || !mask) return;
    if (canvas.width !== mask.width || canvas.height !== mask.height) {
      canvas.width = mask.width;
      canvas.height = mask.height;
    }
    context.putImageData(new ImageData(tint, mask.width, mask.height), 0, 0);
  }, [mask]);
  return (
    <div className="paint-layer-pick-layer" data-testid="paint-layer-pick-overlay" aria-hidden="true">
      <canvas ref={canvasRef} className="paint-layer-pick-tint" width={mask?.width || 1} height={mask?.height || 1} />
      {points.map((point) => (
        <i
          key={point.id}
          className="paint-layer-pick-point"
          data-testid="paint-layer-pick-point"
          data-polarity={point.polarity}
          style={{ left: ((point.x + 0.5) / width * 100) + '%', top: ((point.y + 0.5) / height * 100) + '%' }}
        />
      ))}
    </div>
  );
}
