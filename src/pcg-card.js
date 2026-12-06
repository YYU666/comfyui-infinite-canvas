import { isPcgNode, pcgDescriptor, pcgNodeDescriptor, validatePcgSchema } from './pcg-registry.js';

const primaryFields = {
  diagnostic: ['label'], shape: ['kind', 'size', 'subdivisions'], primitive: ['kind', 'size', 'subdivisions'],
  rock: ['size', 'roughness', 'subdivisions'], scatter: ['count', 'minDistance', 'scale'],
  terrain_tile: ['tileX', 'tileZ', 'amplitude'],
  polyline: ['curveId'], sample_modules: ['spacing'], rock_module: ['prototypeId', 'roughness'],
  sweep_profile: ['shape', 'width', 'height'], sweep: ['capEnds', 'shade'],
  extrude: ['distance', 'capEnds', 'shade'], revolve: ['segments', 'capEnds', 'shade'],
  mirror: ['axis', 'offset', 'keepOriginal'], linear_distribution: ['axis', 'count', 'span'], fuse: ['distance'],
  module_array: ['sceneSeed', 'seed'],
  surface_scatter: ['count', 'minDistance', 'maxSlope'],
  road_plan: ['width', 'maxGrade', 'maxCutFill'],
  building_lot: ['template', 'floors', 'width'],
  transform: ['translation', 'rotation', 'scale'], instance_transform: ['translation', 'rotation', 'scale'],
  subdivide: ['levels'], attribute_read: ['name'], noise_field: ['amplitude', 'frequency', 'output'],
  field_math: ['operation', 'value'], compare: ['operation', 'value'], selection: ['domain', 'mode', 'every'],
  recompute_normals: ['mode'], sample_texture: ['mapping', 'channel', 'color'],
  scatter_points: ['count', 'minDistance', 'maxSlope'], instance_on_points: ['scale'],
};

const labels = {
  label: '标签', kind: '形状', size: '尺寸', subdivisions: '细分', roughness: '起伏',
  count: '数量', minDistance: '最小间距', scale: '缩放', translation: '平移', rotation: '旋转',
  levels: '细分级数', name: '属性名', amplitude: '振幅', frequency: '频率', output: '输出类型',
  operation: '运算', value: '数值', domain: '域', mode: '方式', every: '步距',
  mapping: '映射', channel: '通道', color: '颜色', maxSlope: '最大坡度', seed: '种子',
  minHeight: '最低高度', maxHeight: '最高高度', interpolation: '插值',
  source: '高度来源', mix: '混合比例', minX: 'X 起点', maxX: 'X 终点', minZ: 'Z 起点', maxZ: 'Z 终点', feather: '羽化宽度', spanX: 'X 跨度', spanZ: 'Z 跨度', heightMin: '最低高程', heightMax: '最高高程', assetPath: '项目 PNG 资产',
  tileX: 'X 块号', tileZ: 'Z 块号', elevation: '基准高程', slopeX: 'X 坡度', slopeZ: 'Z 坡度', wavelength: '噪声尺度',
  curveId: '折线 ID', spacing: '槽间距', prototypeId: '原型 ID', sceneSeed: '场景种子',
  emitMesh: '派生网格', queries: '地表查询点', cellSize: '候选格大小', exclude: '排除区',
  width: '路宽', maxGrade: '最大纵坡', maxCutFill: '最大切填',
  shape: '截面形状', height: '截面高度', segments: '截面段数', capEnds: '封端', shade: '法线样式',
  axis: '镜像轴', offset: '镜像面位置', keepOriginal: '保留原件', span: '分布跨度', rise: '总高差',
  template: '模板', floors: '层数', frontDistance: '入口进深', setback: '退界',
};

const units = { spanX: 'm', spanZ: 'm', heightMin: 'm', heightMax: 'm', size: 'm', translation: 'm', minDistance: 'm', minHeight: 'm', maxHeight: 'm', rotation: 'rad', maxSlope: '°', spacing: 'm', span: 'm', rise: 'm', cellSize: 'm', distance: 'm', offset: 'm' };
const terrainUnits = { elevation: 'm', slopeX: 'm/m', slopeZ: 'm/m', amplitude: 'm', wavelength: 'm' };
const steps = { started: '处理中', completed: '已计算', cache_hit: '复用缓存' };
const actions = {
  INPUT_UNAVAILABLE: '连接提示中的真实输入端口后再运行。',
  PORT_UNKNOWN: '核对真实连线的两端端口名称。',
  PORT_TYPE_MISMATCH: '连接类型匹配的实际输出和输入。',
  GRAPH_CYCLE: '移除导致循环的实际连线。',
  INVALID_CONTRACT: '读取节点描述符，修正参数或实际连线。',
  VERSION_UNSUPPORTED: '核对描述符与运算版本后再编辑。',
  EXECUTOR_UNAVAILABLE: '保留节点，等待对应执行器可用。',
  M3_BRIDGE_UNAVAILABLE: '保留节点，等待资产桥获准并可用。',
  ISOLATION_UNAVAILABLE: '检查本机受限运行环境后重试。',
  INSUFFICIENT_PLACEMENT: '减少布点数量或最小间距，或调整坡度和高度范围。',
  FIELD_BINDING_MISMATCH: '从当前几何重新生成字段并接入该步骤。',
  FIELD_DOMAIN_MISMATCH: '核对输入字段的域和类型后重试。',
  BUDGET_EXCEEDED: '降低规模、细分或实例数后重试。',
  REVISION_CONFLICT: '重新读取当前保存修订，核对修改后再运行。',
  SAVE_FAILED: '修复保存错误并重新保存项目。',
  GPU_DRAW_FAILED: '查看面板错误，确认浏览器可用后重试。',
  MODULE_CORNER_UNSUPPORTED: '查看报错锚点，改用直线段或等对应角件可用。',
  MODULE_ALIGNMENT: '核对基准平面、锚点方向与 2 m 模块整除长度。',
  MODULE_PROTOTYPE_MISSING: '核对指定槽的原型 ID，并连接对应的真实原型节点。',
  SWEEP_PROFILE: '核对闭合 XY 截面。中空时内轮廓须与外轮廓同心、同形缩小且采样对应。',
  SWEEP_CORNER: '查看报错拐点或两端锚点，缩小截面、拉长路径或放缓转角。',
  SWEEP_INTERSECTION: '分开报错的路径段，或缩窄截面。',
  REVOLVE_PROFILE: '使用高度单调的开口 XY 母线，X 为非负半径。',
  FUSE_FACE: '缩小焊接距离，保留局部薄面。',
  HEIGHT_GRID_MISMATCH: '检查四个实际地形端口和各块的网格坐标。',
  HEIGHTMAP_GRID_MISMATCH: '为 A 和 B 选择宽、高均一致的高度图。',
  HEIGHTMAP_FORMAT: '选择非交错 16 位单通道灰度 PNG，大小不超过 1 MiB。',
  HEIGHTMAP_NOT_LINEAR: '使用线性高度数据，移除 sRGB 或 ICC 显示色彩配置。',
  HEIGHTMAP_SIZE: '各轴须为 2 到 505 像素。预览每轴最多 129 格点。',
  HEIGHTMAP_MASK_MISMATCH: '将与 A、B 尺寸一致的线性灰度图接到 mask 端口。',
  HEIGHTMAP_MASK_BOUNDS: '各轴起点须小于终点，范围为 0 到 1。',
  HEIGHTMAP_TILES: '2×2 至少需要每轴 3 个格点，4×4 至少需要每轴 5 个格点。',
  HEIGHT_SEAM_MISMATCH: '核对相邻块的高程参数和共享边法线。',
  ROAD_DIRECTION: '核对锚点、正交方向和路口两侧的净长。',
  ROAD_DISCONNECTED: '把报出的锚点接入同一连通路网。',
  ROAD_MASK_BLOCKED: '检查可通行掩码、地块入口与道路预留。',
  ROAD_OVERLAP: '移除重叠的控制线并核对路宽、路肩。',
  ROAD_PROFILE_UNSOLVED: '检查报出桩号的 H0 高程，移动锚点或调整路线。',
  BUILDING_CLOSURE: '核对报出的地块、楼层和立面，再用模板许可的楼宽和收口件。',
  BUILDING_SETBACK: '检查矩形退界、地块相交、路面和路肩占用。',
  BUILDING_ENTRY_BLOCKED: '沿报出的道路边和桩号检查入口空间与 H1 高程。',
};

function descriptorFor(node) {
  if (!node.data?.descriptorVersion || !node.data?.operationVersion) return null;
  try { return pcgDescriptor(node.data.descriptorId, node.data.descriptorVersion, node.data.operationVersion); }
  catch { return null; }
}

function fieldsFor(node, descriptor) {
  const parameters = node.data.parameters;
  const name = descriptor.id.split('.').at(-1);
  const primary = primaryFields[name] || [];
  const widthLabel = { building_lot: '建筑宽度', sweep_profile: '截面宽度' }[name] || labels.width;
  const fieldLabels = name === 'linear_distribution' ? { axis: '分布轴', count: '阵列数量' } : name === 'extrude' ? { distance: '挤出距离' } : name === 'fuse' ? { distance: '焊接公差' }
    : name === 'revolve' ? { segments: '圆周段数' } : {};
  const fieldUnits = name === 'terrain_tile' ? terrainUnits
    : name === 'road_plan' ? { width: 'm', maxGrade: 'm/m', maxCutFill: 'm', shoulder: 'm', thickness: 'm', crown: 'm', sampleStep: 'm' }
      : name === 'building_lot' ? { width: 'm', depth: 'm', frontDistance: 'm', setback: 'm', station: 'm' }
        : name === 'sweep_profile' ? { width: 'm', height: 'm' } : units;
  return Object.entries(descriptor.parameters.properties).map(([key, schema]) => {
    const stored = !!parameters && Object.hasOwn(parameters, key);
    const source = stored ? 'node-parameters' : Object.hasOwn(schema, 'default') ? 'descriptor-default' : 'unset';
    const value = stored ? parameters[key] : schema.default;
    let error;
    try { if (source !== 'unset') validatePcgSchema(value, schema, key); }
    catch (failure) { error = { code: failure.code, message: failure.message }; }
    return { nodeId: node.id, key, label: key === 'width' ? widthLabel : fieldLabels[key] || labels[key] || key, value, source, unit: fieldUnits[key] || null, schema,
      required: descriptor.parameters.required.includes(key), primary: primary.includes(key), ...(error && { error }) };
  }).sort((a, b) => (primary.indexOf(a.key) + 1 || 99) - (primary.indexOf(b.key) + 1 || 99));
}

export function indexPcgCards(nodes, edges) {
  const entries = new Map(nodes.filter(isPcgNode).map(node => {
    const descriptor = descriptorFor(node);
    return [node.id, { node, descriptor, fields: descriptor ? fieldsFor(node, descriptor) : [], incoming: [], outgoing: [] }];
  }));
  for (const edge of edges) {
    entries.get(edge.target)?.incoming.push(edge);
    entries.get(edge.source)?.outgoing.push(edge);
  }
  return entries;
}

function portsFor(entry) {
  const { node, descriptor, incoming, outgoing } = entry;
  const map = (ports, direction, edges, handle) => (ports || []).map(port => ({
    ...port, nodeId: node.id, direction,
    connections: edges.filter(edge => edge[handle] === port.name).length,
  }));
  return {
    inputs: map(descriptor?.inputs, 'input', incoming, 'targetHandle'),
    outputs: map(descriptor?.outputs, 'output', outgoing, 'sourceHandle'),
  };
}

const portTypes = type => (Array.isArray(type) ? type : [type]).flatMap(value => value === 'Geometry' ? ['Mesh', 'PointSet', 'InstanceSet'] : value);

function issue(code, nodeId, port, message) {
  return { code, nodeId, port: port || null, message, next: actions[code] || '展开技术详情，检查该步骤后重试。' };
}

function taskIssue(error, targetId, entries, members) {
  if (!error) return null;
  const message = error.message || '';
  // The current worker names a step in its error text; graph preflight names a missing port.
  const step = /^Node ([A-Za-z0-9_-]+) \(([^)]+)\):/.exec(message);
  const missing = /^Required input ([A-Za-z0-9_]+) is missing at node ([A-Za-z0-9_-]+)\./.exec(message);
  const reportedId = error.nodeId || missing?.[2] || step?.[1];
  const entry = members.has(reportedId) ? entries.get(reportedId) : null;
  const nodeId = entry ? reportedId : reportedId ? null : targetId;
  const port = error.port || missing?.[1];
  const declared = entries.get(nodeId)?.descriptor;
  return issue(error.code || 'REQUEST_FAILED', nodeId,
    [...(declared?.inputs || []), ...(declared?.outputs || [])].some(item => item.name === port) ? port : null, message);
}

export function pcgCard(entries, nodeId, { task, error } = {}, panel, saveState, { busy = false, readOnly = false, expanded = false } = {}) {
  const target = entries.get(nodeId);
  if (!target) return null;
  const seen = new Set();
  const members = [];
  const pending = [target];
  while (pending.length && seen.size < 256) {
    const entry = pending.pop();
    if (seen.has(entry.node.id)) continue;
    seen.add(entry.node.id);
    members.push(entry);
    for (const edge of entry.incoming) {
      const source = entries.get(edge.source);
      if (source && !seen.has(source.node.id)) pending.push(source);
    }
  }

  const mapped = members.map(entry => {
    const { node, descriptor, fields } = entry;
    const ports = portsFor(entry);
    let problem = null;
    try { pcgNodeDescriptor(node); }
    catch (failure) { problem = issue(failure.code || 'INVALID_CONTRACT', node.id, null, failure.message); }
    if (!problem && descriptor?.readiness.state === 'unavailable') {
      problem = issue(descriptor.readiness.code, node.id, null, descriptor.description);
    }
    if (!problem) {
      for (const edge of entry.incoming) {
        const input = ports.inputs.find(port => port.name === edge.targetHandle);
        const output = entries.get(edge.source)?.descriptor?.outputs.find(port => port.name === edge.sourceHandle);
        if (!input || !output || input.connections > 1) {
          problem = issue('PORT_UNKNOWN', node.id, input?.name, `检查连线 ${edge.source}.${edge.sourceHandle} → ${node.id}.${edge.targetHandle}。`);
        } else if (!portTypes(input.type).some(type => portTypes(output.type).includes(type))) {
          problem = issue('PORT_TYPE_MISMATCH', node.id, input.name, `${edge.source}.${edge.sourceHandle} 与该输入的类型不同。`);
        }
        if (problem) break;
      }
    }
    if (!problem) {
      const port = ports.inputs.find(input => input.required && !input.connections);
      if (port) problem = issue('INPUT_UNAVAILABLE', node.id, port.name, `缺少输入 ${port.name} · ${port.type}`);
    }
    return { nodeId: node.id, label: node.data.title || descriptor?.label || node.id,
      descriptorId: node.data.descriptorId, descriptorVersion: node.data.descriptorVersion, operationVersion: node.data.operationVersion,
      ...ports, fields, problem };
  });
  const current = mapped[0];
  const group = mapped.length > 1 ? {
    targetNodeId: nodeId,
    members: mapped,
    edges: members.flatMap(entry => entry.incoming.filter(edge => seen.has(edge.source)).map(({ id, source, sourceHandle, target, targetHandle }) => ({ id, source, sourceHandle, target, targetHandle }))),
    inputs: mapped.flatMap(member => member.inputs.filter(input => !entries.get(member.nodeId).incoming.some(edge => edge.targetHandle === input.name && seen.has(edge.source)))),
    outputs: current.outputs,
    truncated: pending.some(entry => !seen.has(entry.node.id)),
  } : null;
  const boundPanel = panel?.open && panel.nodeId === nodeId ? panel : null;
  const renderError = boundPanel?.error?.phase === 'render' ? boundPanel.error : null;
  const active = ['queued', 'running'].includes(task?.status);
  const preparing = ['pending', 'preflight', 'submitting'].includes(boundPanel?.stage?.phase);
  const failure = taskIssue(renderError || error || (!task?.stale && task?.status !== 'cancelled' ? task?.error : null), nodeId, entries, seen)
    || mapped.find(member => member.problem)?.problem
    || (group?.truncated ? issue('BUDGET_EXCEEDED', nodeId, null, '依赖超过 256 个节点。') : null);
  const saving = ['有未保存修改', '保存中'].includes(saveState);
  const status = active ? task.status : failure?.code === 'INPUT_UNAVAILABLE' ? 'input'
    : failure || saveState === '保存失败' ? 'failed' : saving ? 'save'
      : preparing ? boundPanel.stage.phase : busy ? 'submitting'
      : task && !task.stale && task.status !== 'succeeded' ? task.status
        : task?.status === 'succeeded' && !task.stale ? 'succeeded' : 'ready';
  const displayed = boundPanel?.displayed;
  const oldResult = displayed ? !boundPanel.desired || displayed.generation !== boundPanel.generation ||
    displayed.artifactId !== boundPanel.desired.artifactId : false;
  const progress = active && !task.stale && task.nodeProgress && seen.has(task.nodeProgress.nodeId) ? task.nodeProgress : null;
  return { ...current, parameters: target.node.data.parameters, mainFields: mapped.flatMap(member => member.fields.filter(field => field.primary)).slice(0, 3),
    group, expanded, status, issue: failure || (saveState === '保存失败' ? issue('SAVE_FAILED', nodeId, null, '项目保存失败') : null),
    currentStep: progress ? { ...progress, label: steps[progress.phase] } : null,
    canRun: !busy && !readOnly && !active && !preparing && !group?.truncated && !mapped.some(member => member.problem) && saveState !== '保存失败',
    canCancel: !busy && !readOnly && active,
    oldResult: oldResult || !!(task?.stale && task?.status === 'succeeded'),
    displayed: displayed ? { artifactId: displayed.artifactId, nodeId, revision: displayed.graphRevision, generation: displayed.generation, sha256: displayed.sha256 } : null,
  };
}
