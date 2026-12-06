export const TERRAIN_TILE_COUNTS = { single: 1, '2x2': 2, '4x4': 4 };

export function terrainTileGrid(sourceSize, layout) {
  const count = Object.hasOwn(TERRAIN_TILE_COUNTS, layout) && TERRAIN_TILE_COUNTS[layout];
  if (!count || !Array.isArray(sourceSize) || sourceSize.length !== 2
    || !sourceSize.every(axis => Number.isInteger(axis) && axis > count && axis <= 505)) return null;

  // Same inclusive cuts as tile_ranges in pcg_heightmap.py: adjacent tiles share a source row or column.
  const cuts = sourceSize.map(samples => Array.from({ length: count+1 }, (_, i) => Math.floor(i*(samples-1)/count)));
  const [x, z] = cuts;
  const tiles = Array.from({ length: count*count }, (_, index) => {
    const col = index % count;
    const row = Math.floor(index/count);
    return { col, row, x0:x[col], x1:x[col+1], z0:z[row], z1:z[row+1] };
  });
  return { count, tiles, axisWidths:cuts.map(axis => axis.slice(1).map((end, i) => end-axis[i])) };
}

export function terrainTileNeighbors(tiles, { col, row }) {
  return tiles.filter(tile => Math.abs(tile.col-col)+Math.abs(tile.row-row) === 1);
}
