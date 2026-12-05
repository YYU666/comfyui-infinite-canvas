import { RegionMaskDraw } from './TerrainMaskControls.jsx';
import React, { useEffect, useId, useState } from 'react';
import { Handle, Position } from '@xyflow/react';
import { PCG_REGISTRY, pcgPreview } from './pcg-registry.js';
import { heightPngTransfer, inspectHeightPng, MAX_HEIGHT_PNG_BYTES } from './height-png-import.js';

const statusLabels = {
  input: '待输入', save: '待保存', ready: '可运行', pending: '等待编辑稳定', preflight: '预检中',
  submitting: '正在提交', queued: '已排队', running: '运行中',
  succeeded: '成功', cancelled: '已取消', failed: '失败',
};
const fieldValue = field => Array.isArray(field.value) ? field.value.join(' × ') : field.value ?? '未设置';
const endpoint = port => `${port.nodeId}.${port.name} · ${port.type}`;

function Issue({ issue, details = false }) {
  if (!issue) return null;
  return <p className="pcg-card-issue"><strong>{issue.code}</strong> {issue.nodeId}{issue.port ? `.${issue.port}` : ''}<br />
    {details ? issue.message : issue.next}</p>;
}

function CardPorts({ card }) {
  return <div className="pcg-card-ports">
    <div>{card.inputs.map(port => <div key={port.name}>
      <Handle type="target" id={port.name} position={Position.Left} style={{ left: -20 }} />
      <small>输入 {port.name}<br />{port.type}{!port.required ? ' · 可选' : !port.connections ? ' · 待连接' : ''}</small>
    </div>)}</div>
    <div>{card.outputs.map(port => <div key={port.name}>
      <small>输出 {port.name}<br />{port.type}</small>
      <Handle type="source" id={port.name} position={Position.Right} style={{ right: -20 }} />
    </div>)}</div>
  </div>;
}

function GroupDetails({ group }) {
  if (!group) return null;
  return <div className="pcg-card-group">
    <p>组输入 {group.inputs.map(endpoint).join('，') || '无'}</p>
    <p>组输出 {group.outputs.map(endpoint).join('，') || '无'}</p>
    <ul>{group.members.map(member => <li key={member.nodeId}>
      <strong>{member.label}</strong> · {member.nodeId} · v{member.descriptorVersion ?? '?'} / v{member.operationVersion ?? '?'}
      {member.fields.length > 0 && <small>参数 {member.fields.map(field => field.key).join('、')}</small>}
      <Issue issue={member.problem} details />
    </li>)}</ul>
    <ul>{group.edges.map(edge => <li key={edge.id}>{edge.source}.{edge.sourceHandle} → {edge.target}.{edge.targetHandle}</li>)}</ul>
    {group.truncated && <p>依赖超过可展示的 256 个节点，请检查图规模。</p>}
  </div>;
}

const terrainParameters = {
  'refmuse.pcg.heightmap_blend': [['mix', '混合比例', 0, 1]],
  'refmuse.pcg.heightmap_region_mask': [['minX', 'X 起点', 0, 1], ['maxX', 'X 终点', 0, 1],
    ['minZ', 'Z 起点', 0, 1], ['maxZ', 'Z 终点', 0, 1], ['feather', '羽化宽度', .001, 1]],
  'refmuse.pcg.heightmap_mesh': [['spanX', 'X 跨度 (m)', .25, 2000], ['spanZ', 'Z 跨度 (m)', .25, 2000],
    ['heightMin', '最低高程 (m)', -2000, 2000], ['heightMax', '最高高程 (m)', -2000, 2000]],
};

function HeightControls({ data, disabled, onParameters, onPng, heightSketchUrl }) {
  const [error, setError] = useState('');
  const [uploading, setUploading] = useState(false);
  const values = data.parameters;
  if (data.descriptorId === 'refmuse.pcg.heightmap_source') {
    async function upload(event) {
      const file = event.target.files[0];
      event.target.value = '';
      if (!file) return;
      if (!/\.png$/i.test(file.name) || file.size > MAX_HEIGHT_PNG_BYTES) {
        setError('选择不超过 1 MiB 的 PNG。');
        return;
      }
      setError('');
      setUploading(true);
      try {
        const bytes = await file.arrayBuffer();
        const info = inspectHeightPng(bytes);
        const snapshot = new File([bytes], file.name, { type: 'image/png' });
        if (info.kind === 'sketch') {
          const bitmap = await createImageBitmap(snapshot);
          bitmap.close();
        }
        const result = await onPng(snapshot, info);
        if (result?.ok === false) throw result.error;
      }
      catch (failure) { setError(failure.message || '高度 PNG 保存失败。'); }
      finally { setUploading(false); }
    }
    const activeFile = values.source === 'png' && values.assetPath && data.heightmapFile?.path === values.assetPath
      ? data.heightmapFile : null;
    const sketch = data.heightmapSketch;
    return <div className="pcg-card-details pcg-height-controls nodrag nopan">
      <label>高度来源 <select disabled={disabled || uploading} value={values.source ?? 'ridge'}
        onChange={event => { setError(''); onParameters({ ...values, source: event.target.value }); }}>
        <option value="ridge">山脊 · 65×65</option><option value="basin">盆地 · 65×65</option>
        <option value="png">项目 PNG</option>
      </select></label>
      <label>导入高度或草图 PNG <input type="file" accept=".png,image/png" disabled={disabled || uploading} onChange={upload} /></label>
      {values.source === 'png' && values.assetPath && <div className="pcg-height-import" aria-label="当前高程文件">
        <strong>{activeFile?.info ? `${activeFile.info.bits} 位灰度高程 PNG` : '项目高程 PNG'}</strong>
        {activeFile?.info && <small>{activeFile.info.width} × {activeFile.info.height} · {heightPngTransfer(activeFile.info)}</small>}
        <small>{activeFile?.info ? '本地导入 · ' : ''}{activeFile?.name || values.assetPath}</small>
        {activeFile?.info?.declaredOrigin === 'pcg-blend' && <small>PNG 来源标记 · Refmuse 程序化混合</small>}
      </div>}
      {sketch?.info && heightSketchUrl && <div className="pcg-height-import pcg-height-sketch" aria-label="参考草图">
        <img src={heightSketchUrl} alt="高度参考草图" loading="lazy" />
        <div>
          <strong>{sketch.info.bits} 位参考草图</strong>
          <small>{sketch.info.width} × {sketch.info.height} · {heightPngTransfer(sketch.info)}</small>
          <small>本地导入 · {sketch.name}</small>
          <small>地形仍使用上方选定的高度来源。</small>
        </div>
      </div>}
      {error && <p role="alert">{error}</p>}
    </div>;
  }
  const fields = terrainParameters[data.descriptorId];
  if (!fields) return null;
  const terrain = data.descriptorId === 'refmuse.pcg.heightmap_mesh';
  const region = data.descriptorId === 'refmuse.pcg.heightmap_region_mask';
  const properties = PCG_REGISTRY.nodes.find(node => node.id === data.descriptorId).parameters.properties;
  return <form className="pcg-card-details pcg-height-controls nodrag nopan" key={JSON.stringify(values)} onSubmit={event => {
    event.preventDefault();
    const fieldsData = new FormData(event.currentTarget);
    const patch = Object.fromEntries(fields.map(([key]) => [key, Number(fieldsData.get(key))]));
    if (fieldsData.has('layout')) patch.layout = fieldsData.get('layout');
    if (terrain && (fieldsData.has('invertHeight') || Object.hasOwn(values, 'invertHeight')))
      patch.invertHeight = fieldsData.has('invertHeight');
    if (patch.heightMin > patch.heightMax) { setError('最高高程必须大于或等于最低高程。'); return; }
    if (patch.minX >= patch.maxX || patch.minZ >= patch.maxZ) { setError('各轴起点须小于终点。'); return; }
    setError('');
    onParameters({ ...values, ...patch });
  }}>
    {fields.map(([key, title, min, max]) => <label key={key}>{title} <input name={key} type="number" step="any" min={min} max={max}
      defaultValue={values[key] ?? properties[key].default} required disabled={disabled} /></label>)}
    {region && <>
      <RegionMaskDraw values={values} disabled={disabled} onDraw={onParameters} />
      <small>X/Z 使用 0–1，羽化从白区向外逐渐过渡至黑色。也可用上方数值设置区域。</small>
    </>}
    {terrain && <>
      <label>反转高低
        <input name="invertHeight" type="checkbox" defaultChecked={values.invertHeight === true} disabled={disabled} />
      </label>
      <small>混合后交换高低，再映射到米制高程。更改反转后需手动运行。</small>
      <label>预览与导出分块
        <select name="layout" defaultValue={values.layout ?? 'single'} disabled={disabled}>
          <option value="single">整张</option><option value="2x2">2×2 共边</option>
          <option value="4x4">4×4 共边</option>
        </select>
      </label>
    </>}
    <div className="pcg-card-actions"><button type="submit" disabled={disabled}>保存地形参数</button></div>
    {error && <p role="alert">{error}</p>}
  </form>;
}

export default function PcgNode({ data, state = {}, card, onExpand, onRun, onCancel, sourceHighlighted, recovery, partLocator,
  onHeightParameters, onHeightPng, heightSketchUrl, onSaveHeightPreview, onExportHeightPack, onExportHeightPng, readOnly }) {
  const detailsId = useId();
  const [technical, setTechnical] = useState(false);
  useEffect(() => { if (!card?.expanded) setTechnical(false); }, [card?.expanded]);
  if (!card) return null;
  const preview = pcgPreview(data, state.task, state.error);
  const active = card.status === 'running' || card.status === 'queued';
  const finalPreview = !preview.stale && preview.assets?.find(asset => asset.role === 'preview' && asset.format === 'svg');
  const regionMask = data.descriptorId === 'refmuse.pcg.heightmap_region_mask';
  const showImage = finalPreview && !card.displayed && (regionMask || !card.outputs.some(port => port.connections));
  const step = card.group?.members.find(member => member.nodeId === card.currentStep?.nodeId);
  const meshRaster = data.descriptorId === 'refmuse.pcg.heightmap_mesh' && !preview.stale
    && preview.status === 'succeeded' && preview.task?.result?.outputs?.raster;
  const blendRaster = data.descriptorId === 'refmuse.pcg.heightmap_blend' && !preview.stale
    && preview.status === 'succeeded' && preview.task?.result?.outputs?.raster;
  return <section className="neo-node pcg-node pcg-card" data-pcg-version="1" data-pcg-source={sourceHighlighted ? "true" : undefined} data-pcg-status={card.status} aria-label={`PCG ${card.label}`}>
    <header><strong>PCG · {card.label}</strong><span role="status">{statusLabels[card.status] || statusLabels.ready}</span></header>
    {recovery&&<div className="pcg-card-old nodrag">
      <p role="status">参数已保存，模型仍是旧版</p>
      <div className="pcg-card-actions"><button type="button" disabled={recovery.busy||recovery.readOnly} onClick={recovery.resume}>
        {recovery.busy?'正在恢复…':'恢复已完成的几何包'}
      </button></div>
    </div>}
    {card.oldResult && <p className="pcg-card-old">旧结果{card.displayed ? ` · 保留修订 ${card.displayed.revision}` : ' · 需重新运行'}</p>}
    {card.currentStep && <p role="status">{card.currentStep.label} · {step?.label || card.label} · {card.currentStep.nodeId}</p>}
    {card.issue && <div role={card.status === 'failed' ? 'alert' : undefined}><Issue issue={card.issue} /></div>}
    {showImage && <img className="pcg-card-preview" src={finalPreview.url} alt={regionMask ? '实际区域遮罩的灰度预览' : '最终几何的固定机位预览'} />}
    {card.mainFields.length > 0 && <dl className="pcg-card-fields" aria-label="主要参数">{card.mainFields.map(field => <div key={`${field.nodeId}:${field.key}`}>
      <dt title={`${field.nodeId}.${field.key}`}>{field.nodeId !== card.nodeId ? `${card.group.members.find(member => member.nodeId === field.nodeId)?.label} · ` : ''}{field.label}</dt>
      <dd>{fieldValue(field)}{field.unit && ` ${field.unit}`}</dd>
    </div>)}</dl>}
    <HeightControls data={data} disabled={Boolean(readOnly || active)} onParameters={onHeightParameters} onPng={onHeightPng} heightSketchUrl={heightSketchUrl} />
    <CardPorts card={card} />
    <div className="pcg-card-actions nodrag nopan">
      <button type="button" onClick={active ? onCancel : onRun} disabled={active ? !card.canCancel : !card.canRun}>
        {active ? '取消运行' : ['failed', 'cancelled'].includes(card.status) ? '重试' : '运行'}
      </button>
      {data.descriptorId === 'refmuse.pcg.heightmap_mesh' && !preview.stale && preview.status === 'succeeded'
        && preview.assets.some(item => item.role === 'model') &&
        <>
          <button type="button" onClick={onSaveHeightPreview} disabled={readOnly || !card.canRun}>保存地形预览</button>
          <button type="button" onClick={onExportHeightPack} disabled={readOnly || !card.canRun}>下载完整高程包</button>
        </>}
      {meshRaster?.encoding === 'uint16-le' && <button type="button" onClick={onExportHeightPng} disabled={readOnly || !card.canRun}>
        下载带米制标定 16 位 PNG
      </button>}
      {blendRaster && <button type="button" onClick={onExportHeightPng} disabled={readOnly || !card.canRun}>
        下载线性 16 位 PNG
      </button>}
      {partLocator && <button type="button" disabled={partLocator.disabled}
        onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') event.stopPropagation(); }}
        onClick={event => { event.stopPropagation(); partLocator.locate(); }}>
        在视口定位部件
      </button>}
      {partLocator === null && <small>无可直接定位的部件</small>}
      <button type="button" aria-expanded={card.expanded} aria-controls={detailsId} onClick={() => onExpand(!card.expanded)}>
        {card.expanded ? '收起详情' : card.issue ? '展开失败原因' : card.group ? '展开步骤组' : '展开详情'}
      </button>
    </div>
    {meshRaster?.encoding === 'float32-le' && <small>完整高程包以 R32F 保留小数高程。</small>}
    {blendRaster?.encoding === 'float32-le' && <small>PNG 导出将浮点混合值量化为 16 位。</small>}
    <div id={detailsId} hidden={!card.expanded} className="pcg-card-details nodrag nopan nowheel">
      {card.expanded && <>
        <Issue issue={card.issue} details />
        <GroupDetails group={card.group} />
        <details onToggle={event => setTechnical(event.currentTarget.open)}>
          <summary>技术详情 · 参数、报告与下载</summary>
          {technical && <>
            <pre>{JSON.stringify({ descriptor: data.descriptorId, descriptorVersion: data.descriptorVersion,
              operationVersion: data.operationVersion, parameters: data.parameters,
              ...(preview.task && { jobId: preview.task.jobId, runId: preview.task.runId, revision: preview.task.revision,
                inputHash: preview.task.inputHash, resultHash: preview.task.resultHash }) }, null, 2)}</pre>
            {preview.report && <details><summary>实际诊断报告 / 几何读回</summary><pre>{JSON.stringify(preview.report, null, 2)}</pre></details>}
            {preview.stages?.map(stage => <details key={stage.nodeId}>
              <summary>{stage.nodeId} · {stage.cacheHit ? '缓存命中' : '实际计算'} · {Math.round(stage.elapsedMs)} ms</summary>
              {!preview.stale && stage.assets.filter(asset => asset.role === 'preview' && asset.format === 'svg').map(asset =>
                <img key={asset.artifactId} className="pcg-card-preview" src={asset.url} loading="lazy" alt={`${stage.nodeId} 的步骤预览`} />)}
              <pre>{JSON.stringify(stage.outputs, null, 2)}</pre>
            </details>)}
            {!preview.stale && preview.assets?.filter(asset => asset.role !== 'preview').map(asset =>
              <p key={asset.artifactId}><a href={asset.url} download>{data.descriptorId === 'refmuse.pcg.heightmap_mesh' && asset.format === 'glb' ? '预览 GLB' : asset.format.toUpperCase()} · {asset.port} · {asset.bytes} B</a></p>)}
          </>}
        </details>
      </>}
    </div>
  </section>;
}
