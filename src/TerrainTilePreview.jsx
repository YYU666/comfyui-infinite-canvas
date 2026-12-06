import React, { useState } from 'react';
import { terrainTileGrid, terrainTileNeighbors, TERRAIN_TILE_COUNTS } from './terrain-tile-grid.js';
import './terrain-tile-preview.css';

const layoutLabels = { single:'整张', '2x2':'2×2', '4x4':'4×4' };
const tileLabel = ({ col, row }) => `X${col} Z${row}`;
const tracks = widths => widths.map(width => `minmax(0, ${width}fr)`).join(' ');
const arrows = { ArrowLeft:[-1,0], ArrowRight:[1,0], ArrowUp:[0,-1], ArrowDown:[0,1] };
const metres = new Intl.NumberFormat('zh-CN', { maximumFractionDigits:6 });

export default function TerrainTilePreview({ preview, elevations, id }) {
  const savedLayout = preview.layout || 'single';
  const [layout, setLayout] = useState(savedLayout);
  const [selected, setSelected] = useState(0);
  const grid = terrainTileGrid(preview.sourceSize, layout);
  if (!grid) return null;
  const { count, tiles, axisWidths } = grid;
  const tile = tiles[selected];
  const neighbors = terrainTileNeighbors(tiles, tile);
  const elevation = elevations?.layouts?.[layout]?.[selected];

  function move(event) {
    const delta = arrows[event.key];
    if (!Array.isArray(delta)) return;
    event.preventDefault();
    const col = tile.col+delta[0], row = tile.row+delta[1];
    if (col < 0 || row < 0 || col >= count || row >= count) return;
    const next = row*count+col;
    setSelected(next);
    event.currentTarget.parentElement.children[next].focus();
  }

  return <aside id={id} className="terrain-tile-preview" aria-label="地形分块定位">
    <label className="terrain-tile-layout">分块图布局
      <select value={layout} onChange={event => { setLayout(event.target.value); setSelected(0); }}>
        {Object.entries(TERRAIN_TILE_COUNTS).map(([value, divisions]) => <option key={value} value={value}
          disabled={preview.sourceSize.some(axis => axis <= divisions)}>{layoutLabels[value]}</option>)}
      </select>
    </label>
    <p>当前 GLB · {layoutLabels[savedLayout]}。切换只改定位图。</p>
    <p>左上原点 · +X 向右 · +Z 向下</p>
    <div className="terrain-tile-grid" role="group" aria-label="俯视分块图"
      style={{ gridTemplateColumns:tracks(axisWidths[0]), gridTemplateRows:tracks(axisWidths[1]) }}>
      {tiles.map((item, index) => <button key={index} type="button" aria-label={`瓦片 ${tileLabel(item)}`}
        aria-pressed={index===selected} data-neighbor={neighbors.includes(item)?'true':undefined}
        tabIndex={index===selected?0:-1} onClick={() => setSelected(index)} onKeyDown={move}>{tileLabel(item)}</button>)}
    </div>
    <div className="terrain-tile-selection" role="status">
      <strong>选中 {tileLabel(tile)}</strong>
      <span data-terrain-tile-elevation title={elevation
        ? `完整源栅格 · 最低 ${elevation[0]} m · 最高 ${elevation[1]} m` : undefined}>
        {elevation ? `高程 ${metres.format(elevation[0])}–${metres.format(elevation[1])}\u00a0m` : '完整高程数据不可用'}
      </span>
      <span>源格点 X {tile.x0}–{tile.x1} · Z {tile.z0}–{tile.z1}</span>
      <span>{tile.x1-tile.x0+1}×{tile.z1-tile.z0+1} 格点</span>
      <span>共边相邻 {neighbors.length ? neighbors.map(tileLabel).join('、') : '无'}</span>
    </div>
    <small>方向键移动选择</small>
  </aside>;
}
