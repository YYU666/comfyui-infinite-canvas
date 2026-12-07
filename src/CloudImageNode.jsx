import React from 'react';
import { Handle, Position } from '@xyflow/react';
import { ArrowUp, Image as ImageIcon, Square } from 'lucide-react';
import { CLOUD_IMAGE_PRESET, CLOUD_PROVIDERS, CLOUD_IMAGE_MODELS, CLOUD_QUALITIES, cloudImageOptions } from './cloud-image.js';
import CanvasImage from './CanvasImage.jsx';
import './cloud-image.css';

export default function CloudImageNode({ id, data, actions, title, nodeActions }) {
  const settings = { ...CLOUD_IMAGE_PRESET, ...data };
  const running = ['uploading', 'queued', 'running', 'finishing'].includes(data.status);
  const { readOnly, updateNode, generateNode, cancelNode, openImagePreview } = actions;
  const { cloudProvider: provider, cloudModel: model } = settings;
  const receipt = data.cloudReceipt;
  const models = CLOUD_IMAGE_MODELS[provider] || {};
  const patch = (values) => updateNode(id, { ...values, error: null });
  const options = cloudImageOptions(provider, model);
  const changeModel = (nextProvider, nextModel) => {
    const { sizes, ratios } = cloudImageOptions(nextProvider, nextModel);
    const values = { cloudProvider: nextProvider, cloudModel: nextModel };
    if (nextProvider === 'openai' && !sizes.includes(settings.cloudSize)) values.cloudSize = '1024x1024';
    if (nextProvider === 'gemini') {
      if (!sizes.includes(settings.cloudGeminiSize)) values.cloudGeminiSize = '1K';
      if (!ratios.includes(settings.cloudRatio)) values.cloudRatio = '1:1';
    }
    patch(values);
  };
  const select = (label, field, options) => <label>{label}<select value={settings[field]}
    onChange={event => patch({ [field]: event.target.value })}>{options.map(value => <option key={value}>{value}</option>)}</select></label>;

  return <div className="generator-shell h3-node image-generator-node cloud-image-node">
    {title}{nodeActions}
    <Handle type="target" position={Position.Left} id="references" className="neo-handle" title="可连接最多 10 张项目参考图" />
    <Handle type="source" position={Position.Right} id="image" className="neo-handle source" title="已完成的图片" />
    <div className="generator-preview" onDoubleClick={event => {
      if (!data.resultUrl) return;
      event.stopPropagation();
      openImagePreview({ url: data.resultUrl, title: data.title });
    }}>
      {data.resultUrl ? <CanvasImage source={data.resultUrl} alt={data.title} draggable={false} />
        : <div className="generator-placeholder"><ImageIcon size={26} /><strong>可连接参考图片</strong></div>}
    </div>
    <fieldset className="cloud-image-fields nodrag" disabled={readOnly || running}>
      <label>服务商<select value={provider} onChange={event => {
        const next = event.target.value;
        changeModel(next, Object.keys(CLOUD_IMAGE_MODELS[next])[0]);
      }}>{Object.entries(CLOUD_PROVIDERS).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
      <label>模型<select value={Object.hasOwn(models, model) ? model : ''} onChange={event => changeModel(provider, event.target.value)}>
        {Object.entries(models).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        <option value="">自定义 Model ID</option>
      </select></label>
      {!Object.hasOwn(models, model) && <label>自定义 Model ID<input value={model} maxLength={128}
        onChange={event => changeModel(provider, event.target.value)} /></label>}
      <div className="cloud-image-parameters">{provider === 'openai'
        ? <>{select('尺寸', 'cloudSize', options.sizes)}{select('质量', 'cloudQuality', CLOUD_QUALITIES)}</>
        : <>{select('比例', 'cloudRatio', options.ratios)}{select('尺寸', 'cloudGeminiSize', options.sizes)}</>}
      </div>
      <label>提示词<textarea maxLength={12000} rows={3} value={data.prompt || ''} onChange={event => patch({ prompt: event.target.value })} /></label>
    </fieldset>
    {receipt && <details className="cloud-image-receipt nodrag">
      <summary>生成回执</summary>
      <p>{CLOUD_PROVIDERS[receipt.provider]} · {receipt.model}</p>
      <p>{receipt.width} × {receipt.height} · {receipt.quality || receipt.ratio} · {receipt.referenceCount} 张参考 · {(receipt.elapsedMs / 1000).toFixed(1)} 秒</p>
    </details>}
    {data.error && <div className="generator-error" role="alert">{data.error}</div>}
    <div className="custom-workflow-footer"><span role="status">{data.stage}{running ? ` · ${data.progress || 0}%` : ''}</span>
      <button className="send-button nodrag" disabled={readOnly || (!running && !data.prompt?.trim())}
        aria-label={running ? '取消云端生成' : '生成云端图片'} onClick={() => running ? cancelNode(id) : generateNode(id)}>
        {running ? <Square size={16} /> : <ArrowUp size={16} />}
      </button>
    </div>
  </div>;
}
