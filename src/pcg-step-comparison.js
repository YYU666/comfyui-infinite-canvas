import { parseGlb } from '../pcg_demo_viewer/glb.js';

const WIDTH = 240;
const HEIGHT = 122;
export const STEP_COMPARISON_VIEWBOX = `0 0 ${WIDTH} ${HEIGHT}`;

export function projectStepComparison(buffer) {
  const { meshes, instances, metrics } = parseGlb(buffer);
  if (instances.length !== 2 || metrics.pointCount || metrics.triangleCount > 8192)
    throw new Error('PCG comparison exceeds the supported mesh subset.');
  const bounds = { min: [Infinity, Infinity], max: [-Infinity, -Infinity] };
  const stages = ['before:0', 'after:0'].map(name => {
    const instance = instances.find(part => part.name === name);
    if (!instance) throw new Error('PCG comparison part is missing.');
    const matrix = instance.worldMatrix;
    const triangles = [];
    for (const primitive of meshes[instance.mesh].primitives) {
      if (primitive.mode !== 4 || !primitive.indices)
        throw new Error('PCG comparison requires indexed triangles.');
      const projected = [];
      const { positions, indices } = primitive;
      for (let i = 0; i < positions.length; i += 3) {
        const x = positions[i], y = positions[i + 1], z = positions[i + 2];
        const world = [0, 1, 2].map(j =>
          matrix[j] * x + matrix[j + 4] * y + matrix[j + 8] * z + matrix[j + 12]);
        const point = [world[0] - .32 * world[2], -world[1] + .13 * world[0] + .23 * world[2],
          world[2] + .32 * world[0] + .27 * world[1]];
        for (let j = 0; j < 2; j++) {
          bounds.min[j] = Math.min(bounds.min[j], point[j]);
          bounds.max[j] = Math.max(bounds.max[j], point[j]);
        }
        projected.push(point);
      }
      for (let i = 0; i < indices.length; i += 3)
        triangles.push([projected[indices[i]], projected[indices[i + 1]], projected[indices[i + 2]]]);
    }
    if (!triangles.length) throw new Error('PCG comparison model is empty.');
    return triangles.sort((a, b) => a[0][2] + a[1][2] + a[2][2] - b[0][2] - b[1][2] - b[2][2]);
  });
  const center = bounds.min.map((lo, i) => (lo + bounds.max[i]) / 2);
  const scale = Math.min((WIDTH - 18) / Math.max(1e-8, bounds.max[0] - bounds.min[0]),
    (HEIGHT - 16) / Math.max(1e-8, bounds.max[1] - bounds.min[1]));
  return stages.map(triangles => triangles.map(face => face.map(([x, y]) =>
    `${((x - center[0]) * scale + WIDTH / 2).toFixed(2)},${((y - center[1]) * scale + HEIGHT / 2).toFixed(2)}`).join(' ')));
}
