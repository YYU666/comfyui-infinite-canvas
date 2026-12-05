import React, { useEffect } from 'react';
import { Handle, Position, useUpdateNodeInternals } from '@xyflow/react';
import { OUTPUT_MODE_LABELS } from './paint-document.js';
import './paint.css';

export default function PaintNode({ id, data, actions, title, toolbar, selected }) {
  const layers = Array.isArray(data.layers) ? data.layers.length : 1;
  const modeKey = data.outputMode || 'transparent';
  const mode = OUTPUT_MODE_LABELS[modeKey] || OUTPUT_MODE_LABELS.transparent;
  const width = data.paper?.width || 1280;
  const height = data.paper?.height || 720;
  const preview = data.url;
  const hasLocalMask = Boolean(data.localMask?.assetPath);
  const updateInternals = useUpdateNodeInternals();
  useEffect(() => updateInternals(id), [id, hasLocalMask, updateInternals]);
  return <div className={`media-shell paint-node${selected ? ' selected' : ''}${data.pinned ? ' pinned' : ''}`} data-testid="paint-node" data-output-mode={modeKey}>
    {title}{toolbar}
    <Handle type="target" id="base" position={Position.Left} style={{ top: 118 }} isConnectable={!actions.readOnly} />
    <span className="paint-port paint-port-in">参考底图</span>
    <Handle type="source" id="ref" position={Position.Right} style={{ top: 118 }} isConnectable={!actions.readOnly} />
    {hasLocalMask && <>
      <Handle type="source" id="mask" position={Position.Right} style={{ top: 148 }} isConnectable={!actions.readOnly} />
      <span className="paint-port paint-mask-port">局部遮罩</span>
    </>}
    <button type="button" className={`media-preview paint-thumb nodrag nopan${!preview ? ' empty' : ''}${modeKey === 'transparent' ? ' is-transparent' : ''}${modeKey === 'mask' ? ' is-mask' : ''}`} data-testid="paint-thumb" onDoubleClick={(event) => { event.stopPropagation(); actions.openPaintEditor(id); }}>
      {preview ? <img src={preview} alt={data.title || '绘画预览'} /> : <span className="media-empty"><strong>双击进入画板</strong></span>}
    </button>
    <div className="media-caption" data-testid="paint-summary"><span>{mode}</span><b>{width}×{height} · {layers} 层 · {data.assetPath ? '已同步' : '未同步'}</b></div>
    <div className="paint-actions nodrag nopan">
      <button type="button" data-testid="paint-open" onClick={() => actions.openPaintEditor(id)}>进入画板</button>
      <button type="button" data-testid="paint-push" disabled={actions.readOnly} onClick={() => actions.openPaintLan?.(id)} title="连接平板（局域网）">推到平板</button>
    </div>
  </div>;
}
