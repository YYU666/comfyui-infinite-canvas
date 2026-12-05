import React, { useRef, useState } from 'react';
import { assetUrl } from './project-store-http.js';
import './terrain-mask-controls.css';

const REGION = 'refmuse.pcg.heightmap_region_mask';
const SOURCE = 'refmuse.pcg.heightmap_source';
const percent = number => new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 }).format(number);

function maskPreview(source, task, projectId) {
  if (!source) return null;
  const { descriptorId, parameters: p = {} } = source.data;
  if (descriptorId === SOURCE && p.source === 'png' && /^assets\/[a-f0-9]{64}\.png$/.test(p.assetPath ?? '')) {
    return { url: assetUrl(projectId,p.assetPath), label: '项目线性灰度遮罩' };
  }
  if (descriptorId !== REGION) return null;
  const raster = task?.status === 'succeeded' && !task.stale && task.projectId === projectId
    && task.result?.assets?.find(item => item.port === 'raster' && item.role === 'preview'
      && item.format === 'svg' && item.producerNodeId === source.id && item.url?.startsWith('/api/pcg/artifacts/'));
  if (raster) return { url: raster.url, label: '当前区域遮罩样本' };
  return { guide: p, label: '区域配方示意（虚线为羽化外框）' };
}

function RegionGuide({ values }) {
  const { minX=.3, maxX=.7, minZ=.3, maxZ=.7, feather=.15 } = values;
  if (![minX,maxX,minZ,maxZ,feather].every(Number.isFinite) || minX>=maxX || minZ>=maxZ) return null;
  const box = (u0,u1,v0,v1) => ({left:percent(u0),top:percent(v0),width:percent(u1-u0),height:percent(v1-v0)});
  // A guide to the saved controls, independent of the raster worker or viewer.
  return <div className="terrain-mask-guide" role="img" aria-label="矩形区域与羽化外框示意">
    <span className="terrain-mask-guide-feather" style={box(Math.max(0,minX-feather),Math.min(1,maxX+feather),
      Math.max(0,minZ-feather),Math.min(1,maxZ+feather))} />
    <span className="terrain-mask-guide-region" style={box(minX,maxX,minZ,maxZ)} />
  </div>;
}

export function RegionMaskDraw({ values, disabled, onDraw }) {
  const anchor = useRef(null);
  const [draft, setDraft] = useState(null);
  const [active, setActive] = useState(false);
  function point(event) {
    const rect = event.currentTarget.getBoundingClientRect();
    const clamp = value => Math.round(Math.min(1, Math.max(0, value)) * 1000) / 1000;
    return { x: clamp((event.clientX - rect.left) / rect.width), z: clamp((event.clientY - rect.top) / rect.height) };
  }
  function selection(a, b) {
    return { ...values, minX: Math.min(a.x,b.x), maxX: Math.max(a.x,b.x),
      minZ: Math.min(a.z,b.z), maxZ: Math.max(a.z,b.z) };
  }
  function reset() { anchor.current = null; setDraft(null); }
  return <div className="nodrag nopan">
    <button type="button" aria-expanded={active} disabled={disabled} onClick={() => { reset(); setActive(!active); }}>
      {active ? '关闭区域绘制' : '绘制矩形遮罩'}
    </button>
    {active && <div className="terrain-mask-draw" role="group" aria-label="矩形遮罩绘图区"
      onPointerDown={event => {
        if (event.button !== 0 || !event.isPrimary || disabled) return;
        event.currentTarget.setPointerCapture(event.pointerId);
        anchor.current = point(event);
      }}
      onPointerMove={event => { if (anchor.current && event.isPrimary) setDraft(selection(anchor.current, point(event))); }}
      onPointerUp={event => {
        if (!anchor.current || !event.isPrimary) return;
        const region = selection(anchor.current, point(event));
        reset();
        if (!disabled && region.minX < region.maxX && region.minZ < region.maxZ) onDraw(region);
      }}
      onPointerCancel={reset} onLostPointerCapture={reset}>
      <RegionGuide values={draft || values} />
    </div>}
  </div>;
}

export default function TerrainMaskControls({ state, ratio, onSelect, onChange }) {
  const [busy,setBusy] = useState(false), [error,setError] = useState('');
  const { edge, source, savedSource, canRestore, task, projectId, readOnly } = state;
  const preview = maskPreview(source,task,projectId);
  const mix = Number.isFinite(ratio) ? ratio : .5;

  async function change() {
    if (busy) return;
    setBusy(true);setError('');
    try { await onChange(edge ? 'clear' : 'restore'); }
    catch (failure) { setError(failure.message || '遮罩连线未保存。'); }
    finally { setBusy(false); }
  }
  return <details className="terrain-mask-controls nodrag nopan nowheel" aria-label="遮罩影响"
    onClick={event => event.stopPropagation()} onKeyDown={event => event.stopPropagation()}>
    <summary onKeyDown={event => {
      if (event.key !== ' ') return;
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat) event.currentTarget.parentElement.open = !event.currentTarget.parentElement.open;
    }}>{edge ? '遮罩影响 · 已连接' : '遮罩影响 · 全局混合'}</summary>
    <div className="terrain-mask-content">
      <small>图层 mask · 左上原点 · 列 +X · 行 +Z</small>
      <p>{edge ? (source?.data.title || source?.id || '遮罩源不可用') : `当前配方按全局 ${percent(mix)} 混合。`}</p>
      {preview && <figure>
        {preview.url ? <img src={preview.url} alt={preview.label} /> : <RegionGuide values={preview.guide} />}
        <figcaption>{preview.label}</figcaption>
      </figure>}
      {edge && <div className="terrain-mask-legend" aria-label="灰度与有效混合比例">
        <span><i className="terrain-mask-black" />黑 {percent(0)} · 保留 A</span>
        <span><i className="terrain-mask-gray" />半灰 {percent(mix/2)}</span>
        <span><i className="terrain-mask-white" />白 {percent(mix)}</span>
      </div>}
      {!edge && savedSource && <small>最近移除的遮罩 · {savedSource.data.title || savedSource.id}</small>}
      <div className="terrain-mask-buttons pcg-card-actions">
        {source && <button type="button" onClick={() => onSelect(source.id)}>选中遮罩源</button>}
        {(edge || canRestore) && <button type="button" disabled={readOnly || busy} onClick={change}>
          {edge ? '清除遮罩' : '恢复遮罩'}
        </button>}
      </div>
      <small>配方改动后，手动运行地形节点以更新模型。</small>
      {error && <small role="alert">{error}</small>}
    </div>
  </details>;
}
