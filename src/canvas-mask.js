import { qwenCanvasReferences } from './qwen-references.js';
import { paintFlatAssetUrl } from './paint-document.js';

export const isMaskNode = (node) => node?.type === 'media' && node.data?.mediaRole === 'mask';
export const maskSourceKey = (node) => node?.data?.assetPath || node?.data?.sourcePromptId || node?.data?.remoteName || node?.data?.url || '';

export function canvasMaskGuide(id, nodes, edges) {
  const node = nodes.find((item) => item.id === id);
  if (isMaskNode(node)) {
    const edge = edges.find((item) => item.target === id && item.targetHandle === 'guide');
    return nodes.find((item) => item.id === edge?.source && item.data.url &&
      (item.type === 'paint' ? item.data.outputMode !== 'mask' : item.type === 'media' && item.data.kind === 'image' && !isMaskNode(item))) || null;
  }
  // Existing skin-repair canvases retain their original mask connection.
  const edge = edges.find((item) => item.source === id && item.targetHandle === 'identity');
  const target = nodes.find((item) => item.id === edge?.target);
  if (target?.data.mode !== 'localRealism') return null;
  const guideEdge = edges.find((item) => item.target === target.id && item.targetHandle === 'guide');
  return nodes.find((item) => item.id === guideEdge?.source && item.data.kind === 'image' && item.data.url) || null;
}

export function qwenCanvasMask(id, nodes, edges, projectId) {
  const edge = edges.find((item) => item.target === id && item.targetHandle === 'mask');
  const source = nodes.find((item) => item.id === edge?.source) || null;
  if (source?.type !== 'paint') return source;
  const local = edge.sourceHandle === 'mask';
  const assetPath = local ? source.data.localMask?.assetPath || '' :
    source.data.outputMode === 'mask' ? source.data.assetPath : '';
  return { ...source, data: { ...source.data, assetPath, kind: 'image', mediaRole: 'mask', slot: 'mask',
    url: paintFlatAssetUrl(projectId, assetPath) || (!local && source.data.outputMode === 'mask' ? source.data.url : '') } };
}

export function validateCanvasMask(node, nodes, edges, projectId) {
  const connections = edges.filter((item) => item.target === node.id && item.targetHandle === 'mask');
  if (!connections.length) return null;
  const mask = qwenCanvasMask(node.id, nodes, edges, projectId);
  if (connections.length === 1 && mask?.type === 'paint') {
    if (!mask.data.url && !mask.data.assetPath) throw new Error('请先保存绘画遮罩。');
    const source = qwenCanvasReferences(node, nodes, edges, projectId)[0];
    if (connections[0].sourceHandle === 'mask' && (source?.id !== mask.id || mask.data.outputMode === 'mask')) {
      throw new Error('局部遮罩需要同一画板的图像输出连接到图1。');
    }
    return mask;
  }
  if (connections.length !== 1 || !isMaskNode(mask)) throw new Error('遮罩端口只接受一个「局部遮罩修改」节点。');
  if (!mask.data.url) throw new Error('请先在「局部遮罩修改」节点绘制或导入遮罩。');
  const source = qwenCanvasReferences(node, nodes, edges)[0];
  const guide = canvasMaskGuide(mask.id, nodes, edges);
  if (!source || guide?.id !== source.id) throw new Error('遮罩底图必须与图生图的图1相同，请检查底图连接。');
  if (mask.data.maskSourceId !== source.id || mask.data.maskSourceKey !== maskSourceKey(source)) throw new Error('遮罩的底图已变化，请重新绘制或导入遮罩。');
  return { ...mask, data: { ...mask.data, slot: 'mask' } };
}
