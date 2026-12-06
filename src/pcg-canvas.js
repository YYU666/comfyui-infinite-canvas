import { usePcgSceneInspector } from './use-pcg-scene-inspector.js';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import PcgViewportPanel from './PcgViewportPanel.jsx';
import { createPcgViewportController } from './pcg-viewport-controller.js';
import { createPcgRuntime, pcgRequest, pcgTaskHandle } from './pcg-runtime.js';
import { isPcgNode } from './pcg-registry.js';
import { indexPcgCards, pcgCard } from './pcg-card.js';

export function usePcgCanvas({ project, revisionRef, switchingRef, nodes, nodesRef, edges, edgesRef, persistProject, updateNode, focusNode, saveState }) {
  const latest = useRef(null), restored = useRef(new Set());
  const cardUi = useRef(new Map());
  const watchedJobs = useRef(new Set());
  const alive = useRef(true);
  const [, refresh] = useState(0);
  latest.current = { project, persistProject };
  const viewport = useRef(null);
  const runtime = useRef(null);
  if (!runtime.current) runtime.current = createPcgRuntime({
    getContext: () => ({ projectId: latest.current.project.id, revision: revisionRef.current, readOnly: latest.current.project.readOnly, switching: switchingRef.current }),
    getNode: id => nodesRef.current.find(node => node.id === id),
    persistProject: () => latest.current.persistProject(),
    onChange: () => { viewport.current?.sync(); refresh(value => value + 1); void watchTasks(); },
  });
  if (!viewport.current) viewport.current = createPcgViewportController({
    getContext: () => ({ projectId: latest.current.project.id, revision: revisionRef.current, readOnly: latest.current.project.readOnly, switching: switchingRef.current }),
    getNode: id => nodesRef.current.find(node => node.id === id),
    getGraph: () => ({ nodes: nodesRef.current, edges: edgesRef.current }),
    runtime: runtime.current, persistProject: () => latest.current.persistProject(),
    loadScene: args => pcgRequest('/scene-open', args),
    onChange: () => refresh(value => value + 1),
  });
  const savedRevision = revisionRef.current;
  useEffect(() => { viewport.current.observeGraph(); }, [nodes, edges, savedRevision]);
  useEffect(() => {
    alive.current = true;
    void viewport.current.restore();
    return () => { alive.current = false; viewport.current.dispose(); };
  }, []);
  async function watchTasks() {
    if (!alive.current) return;
    for (const node of latestNodes()) {
      const task = runtime.current.getState(node.id).task;
      const view = viewport.current?.snapshot();
      if (!task || !['queued', 'running'].includes(task.status) || watchedJobs.current.has(task.jobId)
          || (view?.open && view.nodeId === node.id && !task.stale && !view.desired?.sceneHash)) continue;
      watchedJobs.current.add(task.jobId);
      void (async () => {
        try {
          let status = task.status;
          while (alive.current && latestNodes().some(item => item.id === node.id) && ['queued', 'running'].includes(status)) {
            const result = await runtime.current.invoke('wait', { ...pcgTaskHandle(task), timeoutMs: 1000 });
            status = result.task.status;
          }
        } catch (error) {
          if (alive.current && !switchingRef.current) showCardError(node.id, error);
        } finally {
          watchedJobs.current.delete(task.jobId);
        }
      })();
    }
  }
  function latestNodes() { return nodesRef.current.filter(isPcgNode); }
  const panelState = viewport.current.snapshot();
  const cards = useMemo(() => indexPcgCards(nodes, edges), [nodes, edges]);
  const setPcgCardExpanded = (id, expanded) => updateCard(id, { expanded });
  const scene = usePcgSceneInspector({ project, revisionRef, switchingRef, nodesRef, edgesRef,
    persistProject, updateNode, focusNode, runtime, viewport, panelState, cards, cardUi, setPcgCardExpanded });
  const pcgPreviewPanel = cards.size ? React.createElement(React.Fragment, null,
    !panelState.open && React.createElement('button', {
      className: 'pcg-preview-open nodrag nopan nowheel', type: 'button',
      onClick: () => viewport.current.open({ publishedPreview: true }), 'aria-label': '打开 PCG 3D 预览',
    }, 'PCG · 3D 预览'),
    React.createElement(PcgViewportPanel, {
      state: panelState, inspector: scene.inspector, plain: scene.plainModel, setPlain: scene.setPlainModel,
      allowSave: !project.readOnly, onSaveScene: saveSelectedScene, translation: viewport.current.displayTranslation(),
      canPresent: identity => viewport.current.canPresent(identity),
      getNodeTitle: id => nodesRef.current.find(node => node.id === id)?.data?.title,
      onLayout: layout => viewport.current.layout(layout),
      onClose: () => { viewport.current.close(); void watchTasks(); }, onRendered: report => viewport.current.rendered(report),
    })) : null;
  useEffect(() => {
    if (project.readOnly) return;
    for (const node of nodes.filter(isPcgNode)) {
      const key = `${project.id}:${node.id}`;
      if (restored.current.has(key)) continue;
      restored.current.add(key);
      void runtime.current.listTasks({ projectId: project.id, nodeId: node.id }).catch(() => { restored.current.delete(key); });
    }
  }, [project.id, project.readOnly, nodes]);
  const getPcgCard = id => {
    const ui = cardUi.current.get(id) || {};
    const state = runtime.current.getState(id);
    const localError = ui.failure?.revision === revisionRef.current && ui.failure.jobId === state.task?.jobId ? ui.failure.error : null;
    return pcgCard(cards, id, { ...state, error: state.error || localError }, panelState, saveState,
      { ...ui, readOnly: project.readOnly || switchingRef.current });
  };
  const updateCard = (id, patch) => {
    cardUi.current.set(id, { ...cardUi.current.get(id), ...patch });
    refresh(value => value + 1);
  };
  const showCardError = (id, error) => updateCard(id, { failure: {
    revision: revisionRef.current, jobId: runtime.current.getState(id).task?.jobId,
    error: { code: error.code || 'REQUEST_FAILED', message: error.message },
  } });
  async function runPcgCard(id) {
    if (!getPcgCard(id)?.canRun) return;
    updateCard(id, { busy: true, failure: null });
    try {
      const panel = viewport.current.snapshot();
      if (!panel.open) viewport.current.open();
      if (panel.nodeId !== id) viewport.current.bind(id, false);
      await runtime.current.runNode(id);
    } catch (error) { showCardError(id, error); }
    finally { updateCard(id, { busy: false }); }
  }
  async function saveSelectedScene() {
    if (project.readOnly || switchingRef.current || scene.hasActiveSceneEdit()) throw Error('当前项目不可保存场景。');
    await persistProject();
    const revision = revisionRef.current;
    const selected = nodesRef.current.filter(node => node.selected && isPcgNode(node));
    if (!selected.length || selected.length > 8) throw Error('请在画布选择 1 至 8 个已运行的部件工序。');
    const sources = selected.map(node => {
      const { task } = runtime.current.getState(node.id);
      const model = task?.result?.assets.find(asset => asset.format === 'glb' && asset.role === 'model');
      if (!model || task.revision !== revision || task.stale || task.status !== 'succeeded') {
        throw Error(node.data.title + ' 需要运行并生成当前版本的 GLB。');
      }
      return { name: node.id, handle: pcgTaskHandle(task), model: model.artifactId, artifacts: [model.artifactId] };
    });
    const args = { projectId: project.id, revision, sceneId: 'pcg-scene', sources };
    const result = await pcgRequest('/scene-save', args);
    await viewport.current.openScene({ revision, sceneHash: result.sceneHash }, () => Promise.resolve(result));
  }
  async function saveHeightPreview(id) {
    const task = runtime.current.getState(id).task;
    const model = task?.result?.assets.find(item => item.role === 'model' && item.format === 'glb');
    if (!model || task.stale || task.status !== 'succeeded' || task.descriptorId !== 'refmuse.pcg.heightmap_mesh'
        || project.readOnly || switchingRef.current || cardUi.current.get(id)?.busy) return;
    updateCard(id, { busy: true, failure: null });
    try {
      const { projectId, revision } = task;
      const info = task.result.assets.find(item => item.port === 'previewInfo' && item.format === 'json');
      const artifacts = info ? [model.artifactId, info.artifactId] : [model.artifactId];
      const result = await pcgRequest('/scene-save', { projectId, revision, sceneId: 'heightmap-terrain',
        sources: [{ name: 'terrain', handle: pcgTaskHandle(task), model: model.artifactId, artifacts }],
      });
      await viewport.current.openScene({ revision, sceneHash: result.sceneHash }, () => Promise.resolve(result));
    } catch (error) { showCardError(id, error); }
    finally { updateCard(id, { busy: false }); }
  }
  async function exportHeightRaster(id, format) {
    const task = runtime.current.getState(id).task;
    const png = format === 'png';
    const mesh = task?.descriptorId === 'refmuse.pcg.heightmap_mesh';
    const supported = mesh || (png && task?.descriptorId === 'refmuse.pcg.heightmap_blend');
    const label = png ? '线性 16 位 PNG' : '完整高程包';
    if (!task || task.stale || task.status !== 'succeeded' || !supported
        || project.readOnly || switchingRef.current || cardUi.current.get(id)?.busy) return;
    updateCard(id, { busy: true, failure: null });
    try {
      const { artifact } = await runtime.current.invoke('export', { ...pcgTaskHandle(task), port: 'raster', format });
      const response = await fetch(artifact.url, { credentials: 'same-origin' });
      if (!response.ok) throw new Error(`无法读取${label}。`);
      const blob = await response.blob();
      if (blob.size !== artifact.bytes) throw new Error(`${label}读取不完整。`);
      const url = URL.createObjectURL(blob);
      const download = document.createElement('a');
      download.href = url;
      download.download = png ? (mesh ? 'Refmuse-PCG-terrain-16.png' : 'Refmuse-PCG-height-blend-16.png') : 'heightmap.zip';
      download.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) { showCardError(id, error); }
    finally { updateCard(id, { busy: false }); }
  }
  async function cancelPcgCard(id) {
    if (!getPcgCard(id)?.canCancel) return;
    try { await runtime.current.cancelNode(id); }
    catch (error) { showCardError(id, error); }
  }
  return { ...scene, pcgPreviewPanel, pcgViewport: viewport.current, pcg: runtime.current, getPcgCard, setPcgCardExpanded, runPcgCard, cancelPcgCard, saveHeightPreview, exportHeightRaster,
    getPcgState: id => runtime.current.getState(id),
    getPcgContext: () => ({ projectId: project.id, revision: revisionRef.current, readOnly: project.readOnly, switching: switchingRef.current }) };
}
