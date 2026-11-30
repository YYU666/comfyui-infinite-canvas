
const MIN_CHORD = 5;
const MIN_TURN = Math.PI / 36;
const MAX_TURN = Math.PI * 5 / 12;

export function makeSparseStrokeArc(prior, start, end) {
  const incomingX = start.x - prior.x;
  const incomingY = start.y - prior.y;
  const dx = end.x - start.x;
  const dy = end.y - start.y;
  const incomingLength = Math.hypot(incomingX, incomingY);
  const chord = Math.hypot(dx, dy);
  if (chord < MIN_CHORD || incomingLength < chord * 0.4 || incomingLength > chord * 2.5) return null;
  const turn = Math.atan2(incomingX * dy - incomingY * dx, incomingX * dx + incomingY * dy);
  const angle = Math.abs(turn);
  if (angle < MIN_TURN || angle > MAX_TURN) return null;

  // Infer a short arc from the change in heading, keeping both measured endpoints.
  const normal = 0.5 / Math.tan(turn / 2);
  const cx = (start.x + end.x) * 0.5 - dy * normal;
  const cy = (start.y + end.y) * 0.5 + dx * normal;
  const ox = start.x - cx;
  const oy = start.y - cy;
  const length = chord * angle / (2 * Math.sin(angle / 2));
  return {
    length,
    pointAt(distance) {
      const fraction = Math.min(1, Math.max(0, distance / length));
      const sin = Math.sin(turn * fraction);
      const cos = Math.cos(turn * fraction);
      return {
        x: cx + ox * cos - oy * sin,
        y: cy + ox * sin + oy * cos,
        pressure: start.pressure + (end.pressure - start.pressure) * fraction,
      };
    },
  };
}
