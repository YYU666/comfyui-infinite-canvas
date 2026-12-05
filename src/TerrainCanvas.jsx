import React, { useCallback, useMemo } from 'react';
import { flushSync } from 'react-dom';
import { addEdge } from '@xyflow/react';
import { Layers3, Plus } from 'lucide-react';
import PcgNode from './PcgNode.jsx';
import TerrainMaskControls from './TerrainMaskControls.jsx';
import { assetUrl } from './project-store-http.js';
import { usePcgCanvas } from './pcg-canvas.js';
import { PCG_REGISTRY, pcgNodeData } from './pcg-registry.js';

const findSource = (nodes, id) => nodes.find(node => node.id === id && node.data.descriptorId === 'refmuse.pcg.heightmap_source');

export function TerrainNodeMenu({ addNode, position }) {
  return <>
    <div className="add-menu-title">程序化地形 · CPU</div>
    {PCG_REGISTRY.nodes.filter(descriptor => descriptor.id.includes('.heightmap_')).map(descriptor =>
      <button key={descriptor.id} onClick={() => addNode('pcg', pcgNodeData(descriptor.id), position)}>
        <i><Layers3 size={17} /></i><span>{descriptor.label}<small>{descriptor.description}</small></span><Plus size={13} />
      </button>)}
    <div role="group" aria-label="3D · 基础建模">
      <div className="add-menu-title">3D · 基础建模</div>
      {PCG_REGISTRY.nodes.filter(descriptor => !descriptor.id.includes('.heightmap_')).map(descriptor =>
        <button key={descriptor.id} onClick={() => addNode('pcg', pcgNodeData(descriptor.id), position)}>
          <i><Layers3 size={17} /></i><span>{descriptor.label}<small>{descriptor.description}</small></span><Plus size={13} />
        </button>)}
    </div>
  </>;
}

export function TerrainCanvasNode({ actions, ...props }) {
  const mask = props.data.descriptorId === 'refmuse.pcg.heightmap_blend' ? actions.getTerrainMask(props.id) : null;
  const sketchPath = props.data.heightmapSketch?.path;
  return <><PcgNode {...props} state={actions.getPcgState(props.id)} card={actions.getPcgCard(props.id)}
    onExpand={open => actions.setPcgCardExpanded(props.id, open)} onRun={() => actions.runPcgCard(props.id)}
    onCancel={() => actions.cancelPcgCard(props.id)}
    partLocator={actions.getPcgPartLocator(props.id)} sourceHighlighted={actions.pcgSourceId === props.id}
    recovery={actions.recovery?.nodeId === props.id ? actions.recovery : null}
    onHeightParameters={parameters => actions.setTerrainParameters(props.id, parameters)}
    onHeightPng={(file, info) => actions.attachHeightPng(props.id, file, info)}
    heightSketchUrl={/^assets\/[a-f0-9]{64}\.png$/.test(sketchPath) ? assetUrl(actions.projectId, sketchPath) : undefined}
    onSaveHeightPreview={() => actions.saveHeightPreview(props.id)}
    onExportHeightPack={() => actions.exportHeightRaster(props.id, 'zip')}
    onExportHeightPng={() => actions.exportHeightRaster(props.id, 'png')} readOnly={actions.readOnly} />
    {mask && <TerrainMaskControls state={mask} ratio={props.data.parameters?.mix} onSelect={actions.selectTerrainMask}
      onChange={action => actions.changeTerrainMask(props.id, action)} />}
  </>;
}
export function useTerrainCanvas({ project, projectRef, revisionRef, switchingRef, nodes, nodesRef,
  edges, edgesRef, setNodes, setEdges, persistProject, updateNode, saveCanvasAsset, saveState,
  focusNode, disconnectEdge, connectionPlan }) {
  const pcgCanvas = usePcgCanvas({ project, revisionRef, switchingRef, nodes, nodesRef, edges, edgesRef, persistProject, updateNode, focusNode, saveState });
  const attachHeightPng = useCallback((id, file, info) => {
    if (project.readOnly || switchingRef.current || !findSource(nodesRef.current, id)) {
      throw new Error('高度图节点不可编辑。');
    }
    return saveCanvasAsset(file, (result) => {
      const asset = { name: file.name, path: result.asset.path, info };
      const patch = info.kind === 'sketch' ? { heightmapSketch: asset }
        : { heightmapFile: asset, parameters: { source: 'png', assetPath: asset.path } };
      const next = nodesRef.current.map(node => node.id === id ? { ...node, data: { ...node.data, ...patch } } : node);
      nodesRef.current = next;
      setNodes(next);
    }, id);
  }, [nodesRef, project.readOnly, saveCanvasAsset, setNodes, switchingRef]);

  const terrainControls = useMemo(() => {
    const maskEdge = id => edgesRef.current.find(edge => edge.target === id && edge.targetHandle === 'mask');
    const find = id => nodesRef.current.find(node => node.id === id);
    function pauseTerrain(id) {
      const viewport = pcgCanvas.pcgViewport;
      const state = viewport.snapshot();
      if (!state.open || !state.autoRun || find(state.nodeId)?.data.descriptorId !== 'refmuse.pcg.heightmap_mesh') return;
      const reachable = new Set([id]);
      for (const source of reachable) {
        for (const edge of edgesRef.current) if (edge.source === source) reachable.add(edge.target);
      }
      if (reachable.has(state.nodeId)) viewport.pauseAutoRun();
    }
    return {
      getTerrainMask(id) {
        const edge = maskEdge(id);
        const source = find(edge?.source);
        const savedSource = find(find(id)?.data.terrainMaskRestore?.source);
        return { edge, source, savedSource, canRestore: !edge && Boolean(savedSource), projectId: project.id,
          readOnly: project.readOnly || switchingRef.current, task: source && pcgCanvas.getPcgState(source.id).task };
      },
      async selectTerrainMask(id) {
        if (!find(id)) return;
        setNodes(items => items.map(node => node.selected === (node.id === id) ? node : { ...node, selected: node.id === id }));
        await focusNode(id);
        if (switchingRef.current || projectRef.current.id !== project.id) return;
        const wrapper = document.querySelector(`.react-flow__node[data-id="${CSS.escape(id)}"]`);
        (wrapper?.querySelector('input[name="feather"]') ?? wrapper)?.focus({ preventScroll: true });
      },
      updateTerrainNode(id, parameters, title) {
        const node = find(id);
        if (!node || node.type !== 'pcg' || project.readOnly || switchingRef.current) throw new Error('当前地形节点不可编辑。');
        const next = pcgNodeData(node.data.descriptorId, parameters === undefined ? node.data.parameters : parameters, node.data);
        const status = pcgCanvas.getPcgState(id).task?.status;
        if (status === 'running' || status === 'queued') throw new Error('请先等待当前地形任务结束。');
        if (parameters !== undefined) {
          if (node.data.descriptorId === 'refmuse.pcg.heightmap_region_mask') pauseTerrain(id);
          updateNode(id, { parameters: next.parameters, ...(title !== undefined ? { title } : {}) });
        } else if (title !== undefined) {
          updateNode(id, { title });
        }
        return { node: { id, type: 'pcg', descriptorId: next.descriptorId, parameters: next.parameters, title: title ?? node.data.title } };
      },
      setTerrainParameters(id, parameters) {
        const node = find(id);
        if (project.readOnly || switchingRef.current || !node) return;
        if (node.data.descriptorId === 'refmuse.pcg.heightmap_region_mask' &&
            Object.keys(parameters).some(key => parameters[key] !== node.data.parameters[key])) pauseTerrain(id);
        updateNode(id, { parameters });
      },
      async changeTerrainMask(id, action) {
        if (project.readOnly || switchingRef.current) throw new Error('当前画布不可编辑。');
        const node = find(id);
        if (node?.data.descriptorId !== 'refmuse.pcg.heightmap_blend') throw new Error('找不到高度混合节点。');
        const edge = maskEdge(id);
        if (action === 'clear') {
          if (!edge) throw new Error('当前没有已连接的遮罩。');
          const restore = { source: edge.source, sourceHandle: edge.sourceHandle, id: edge.id };
          pauseTerrain(id);
          flushSync(() => {
            updateNode(id, { terrainMaskRestore: restore });
            disconnectEdge(edge.id);
          });
        } else {
          const restore = node.data.terrainMaskRestore;
          if (!restore || edge) throw new Error('遮罩输入已变更。');
          const plan = connectionPlan({ source: restore.source, sourceHandle: restore.sourceHandle, target: id, targetHandle: 'mask' });
          if (plan.error || edgesRef.current.some(item => item.id === restore.id)) {
            throw new Error(plan.error || '原连线已被占用，请手动连接遮罩。');
          }
          pauseTerrain(id);
          flushSync(() => {
            updateNode(id, { terrainMaskRestore: undefined });
            setEdges(items => addEdge({ ...plan.connection, id: restore.id, data: plan.edgeData, label: plan.edgeLabel }, items));
          });
        }
        await persistProject();
      },
    };
  }, [pcgCanvas, project.id, project.readOnly, setNodes, setEdges, focusNode, updateNode, disconnectEdge, connectionPlan, persistProject]);
  return useMemo(() => ({ ...pcgCanvas, ...terrainControls, attachHeightPng }), [pcgCanvas, terrainControls, attachHeightPng]);
}
