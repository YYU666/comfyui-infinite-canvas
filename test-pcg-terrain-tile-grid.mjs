import assert from 'node:assert/strict';
import { test } from 'node:test';
import { terrainTileGrid, terrainTileNeighbors } from './src/terrain-tile-grid.js';

test('uneven terrain axes use inclusive cuts and keep every source row and column',()=>{
  const grid=terrainTileGrid([10,7],'4x4');
  assert.deepEqual(grid.axisWidths,[[2,2,2,3],[1,2,1,2]]);
  assert.deepEqual(grid.tiles[15],{col:3,row:3,x0:6,x1:9,z0:4,z1:6});
  const coverage=Array.from({length:70},()=>0);
  for(const tile of grid.tiles){
    for(let z=tile.z0;z<=tile.z1;z++){
      for(let x=tile.x0;x<=tile.x1;x++)coverage[z*10+x]++;
    }
  }
  assert.equal(Math.min(...coverage),1);
  assert.equal(coverage.filter(count=>count===4).length,9);
  assert.deepEqual(terrainTileNeighbors(grid.tiles, grid.tiles[5]).map(({col,row})=>[col,row]),[[1,0],[0,1],[2,1],[1,2]]);
});

test('each comparison respects the raster and layout limits',()=>{
  assert.equal(terrainTileGrid([4,5],'4x4'),null);
  assert.equal(terrainTileGrid([505,506],'2x2'),null);
  assert.equal(terrainTileGrid([505,505],'8x8'),null);
  assert.deepEqual(terrainTileGrid([2,2],'single').tiles,[{col:0,row:0,x0:0,x1:1,z0:0,z1:1}]);
  assert.deepEqual(terrainTileGrid([505,505],'2x2').tiles[3],{col:1,row:1,x0:252,x1:504,z0:252,z1:504});
});
