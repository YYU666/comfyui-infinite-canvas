import { useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { pcgGraphSignature, pcgSelectedPart } from './pcg-viewport-controller.js';
import { pcgRequest, pcgTaskHandle } from './pcg-runtime.js';
import { pcgNodeData } from './pcg-registry.js';

function affectedParts(parts,nodeId,cards) {
  const downstream=new Set([nodeId]), queue=[nodeId];
  for(let i=0;i<queue.length;i++){
    for(const {target} of cards.get(queue[i])?.outgoing||[]){
      if(!cards.has(target)||downstream.has(target))continue;
      downstream.add(target);
      queue.push(target);
    }
  }
  return parts.filter(part=>downstream.has(part.nodeId))
    .map(part=>part.name);
}

function isV1Step(node, operation) {
  return node?.data.descriptorId === `refmuse.pcg.${operation}`
    && node.data.descriptorVersion === 1 && node.data.operationVersion === 1;
}

function inspectorParameter(node, cards) {
  if (isV1Step(node, 'transform')) {
    const [x, y, z] = node.data.parameters.translation || [0, 0, 0];
    return { label: '位置 X（米）', value: x, action: '沿 X 轴移动部件',
      parameters: value => ({ ...node.data.parameters, translation: [value, y, z] }) };
  }
  if (isV1Step(node, 'linear_distribution')) {
    const field = cards.get(node.id).fields.find(field => field.key === 'count');
    if (!field || field.error || field.schema.type !== 'integer') return null;
    const rising = Boolean(node.data.parameters.rise);
    const shelf = node.data.parameters.axis === 'y' && !rising;
    if (shelf && (field.value < 3 || field.value > 5)) return null;
    return { label: shelf ? '层板数量' : rising ? '踏板数量' : field.label, value: field.value,
      minimum: shelf ? 3 : field.schema.minimum, maximum: shelf ? 5 : field.schema.maximum, step: 1,
      action: rising ? '沿所选轴等距复制，并按总高差逐级升降' : '沿所选轴等距复制',
      parameters: value => ({ ...node.data.parameters, [field.key]: value }) };
  }
  if (!isV1Step(node, 'mirror')) return null;
  const { axis, offset, keepOriginal } = node.data.parameters;
  const geometry = cards.get(node.id).incoming.filter(edge => edge.targetHandle === 'geometry');
  if (axis !== 'x' || !keepOriginal || !(offset > 0) || geometry.length !== 1
    || geometry[0].sourceHandle !== 'geometry') return null;
  const source = cards.get(geometry[0].source)?.node;
  // This v1 box is centred at X=0. Keeping the original and reflecting it
  // across X=offset places the other centre at X=2*offset.
  if (!isV1Step(source, 'primitive') || source.data.parameters.kind !== 'box') return null;
  return { label: '两部件中心间距（米）', value: offset * 2, minimum: 0, maximum: 2000, positiveSpacing: true,
    action: '镜像并保留原件，调整两件中心间距',
    parameters: value => ({ ...node.data.parameters, offset: value / 2 }) };
}


export function usePcgSceneInspector({ project, revisionRef, switchingRef, nodesRef, edgesRef,
  persistProject, updateNode, focusNode, runtime, viewport, panelState, cards, cardUi, setPcgCardExpanded }) {
  const [sourceDetails, setSourceDetails] = useState(null);
  const [inspectorStatus, setInspectorStatus] = useState(null);
  const [plainModel, setPlainModel] = useState(null);
  const editing = useRef(false), pending = useRef(null), undoEntry = useRef(null);
  const latest = useRef(null);
  latest.current = { project, persistProject, updateNode };
  const savedRevision = revisionRef.current;
  const recoveryModel = panelState.open && panelState.desired?.recovery &&
    panelState.desired.graphRevision===savedRevision && panelState.desired.generation===panelState.generation
    ? panelState.desired : null;
  const currentScene = panelState.desired?.sceneHash && panelState.displayed?.generation === panelState.generation
    && panelState.displayed?.sceneHash === panelState.desired.sceneHash && panelState.desired.graphRevision === savedRevision
    ? panelState.desired : null;
  const inspectorAvailable = Boolean(currentScene?.process?.parts.length && !plainModel && panelState.metrics?.triangleCount<=4096
    && panelState.metrics?.instanceCount<=24 && !panelState.metrics?.pointCount);
  const chosen = pcgSelectedPart(currentScene?.process,panelState.selection);
  const node = chosen && cards.get(chosen.nodeId)?.node;
  const parameter = inspectorParameter(node, cards);
  const editable = Boolean(parameter && !project.readOnly && !switchingRef.current && !currentScene?.legacyReadOnly);
  const detailsOpen = Boolean(node&&sourceDetails===node.id&&cardUi.current.get(node.id)?.expanded);
  const displayedProcess=panelState.displayed?.process||panelState.displayed?.recoveryProcess;
  const highlightedPart=pcgSelectedPart(displayedProcess,panelState.selection);
  const graphSignature = () => pcgGraphSignature({nodes:nodesRef.current,edges:edgesRef.current});
  const matchesEdit = (edit, view) => edit && latest.current.project.id===edit.projectId
    && !latest.current.project.readOnly && !switchingRef.current && view.open && !view.autoRun
    && view.desired?.sceneHash===edit.scene.sceneHash && view.displayed?.sceneHash===edit.scene.sceneHash
    && graphSignature()===edit.signature && (edit.revision===null || edit.revision===revisionRef.current);
  async function checkpointParts(edit, assertCurrent) {
    const {revision,projectId,scene}=edit;
    const sources=[], computed=new Set(), hits=new Set();
    for (const part of scene.process.parts) {
      assertCurrent();
      const runId=edit.runIds.get(part.nodeId)||globalThis.crypto.randomUUID();
      edit.runIds.set(part.nodeId,runId);
      let {task}=runtime.current.getState(part.nodeId);
      if (task?.runId!==runId || task.revision!==revision || task.stale) {
        ({task}=await runtime.current.runNode(part.nodeId,{revision,runId,canSubmit:()=>{assertCurrent();return true;}}));
      }
      for (let attempt=0;attempt<12 && ['queued','running'].includes(task.status);attempt++) {
        assertCurrent();
        ({task}=await runtime.current.invoke('wait',{...pcgTaskHandle(task),timeoutMs:2000}));
      }
      if (['failed','cancelled'].includes(task.status)) edit.runIds.delete(part.nodeId);
      if (task.status!=='succeeded'||task.stale) throw Error(task.error?.message||'工序尚未成功。');
      const model=task.result?.assets?.find(asset=>asset.format==='glb'&&asset.role==='model');
      if (!model) throw Error('工序没有可用 GLB。');
      task.result.report.computedNodes.forEach(id=>computed.add(id));
      task.result.report.cacheHits.forEach(id=>hits.add(id));
      sources.push({name:part.name,handle:pcgTaskHandle(task),model:model.artifactId,artifacts:[model.artifactId]});
    }
    assertCurrent();
    await pcgRequest('/scene-checkpoint',{projectId,revision,baseSceneHash:scene.sceneHash,
      baseRevision:scene.graphRevision,nodeId:edit.nodeId,sources});
    return '已保存 · 实算 '+computed.size+' 步 · 缓存复用 '+hits.size+' 步';
  }
  function currentUndo() {
    const entry = undoEntry.current;
    const view = viewport.current.snapshot();
    return editable && currentScene && !editing.current && !matchesEdit(pending.current, view) && entry
      && entry.projectId === latest.current.project.id && entry.nodeId === node.id
      && entry.revision === revisionRef.current && entry.signature === graphSignature()
      && view.desired?.sceneHash === entry.sceneHash && view.displayed?.sceneHash === entry.sceneHash
      ? entry : null;
  }
  async function editPart(value, { undo = false } = {}) {
    if (!editable || !currentScene || editing.current) return;
    const scene = viewport.current.snapshot();
    if (matchesEdit(pending.current, scene) || scene.generation !== panelState.generation
      || scene.displayed?.sceneHash !== currentScene.sceneHash
      || revisionRef.current !== currentScene.graphRevision || latest.current.project.id !== project.id) return;
    try {
      const now = nodesRef.current.find(item => item.id === chosen.nodeId);
      if (!now || now.data.parameters !== node.data.parameters) throw Error('来源步骤已改变。请重新选择部件。');
      const before = now.data.parameters;
      const previous = undo ? currentUndo() : null;
      if (undo && !previous) return;
      if (!undo && value === parameter.value) { setInspectorStatus(null); return; }
      if (!undo && parameter.positiveSpacing && !(value / 2 > 0)) {
        throw Error('请输入大于零的米制间距。');
      }
      if (!undo && (!Number.isFinite(value) || value < (parameter.minimum ?? -Infinity)
          || value > (parameter.maximum ?? Infinity) || (parameter.step === 1 && !Number.isInteger(value)))) {
        throw Error('参数超出当前工序允许的范围。');
      }
      const parameters = undo ? previous.parameters : parameter.parameters(value);
      pcgNodeData(now.data.descriptorId, parameters, now.data);
      flushSync(() => latest.current.updateNode(chosen.nodeId, { parameters }));
      if (nodesRef.current.find(item => item.id === chosen.nodeId)?.data.parameters !== parameters)
        throw Error('画布未接收参数，未提交任务。');
      const edit = { projectId: project.id, nodeId: chosen.nodeId, scene: currentScene, signature: graphSignature(),
        revision: null, runIds: new Map(), checkpoint: null, before, undo };
      pending.current = edit;
      await finishEdit(edit);
    } catch (error) { setInspectorStatus({ busy: false, text: error.message, error: true }); }
  }

  async function finishEdit(edit,retry=false) {
    if (editing.current || !matchesEdit(edit,viewport.current.snapshot())) return;
    editing.current=true;
    setInspectorStatus({busy:true,text:edit.revision===null?'正在保存并重算…':'参数已保存，正在重算…'});
    try {
      const assertCurrent=()=>{
        if (!matchesEdit(edit,viewport.current.snapshot()))
          throw Error('项目、预览或工序已改变，保留上次显示。');
      };
      if (edit.revision===null) {
        await latest.current.persistProject(retry);
        assertCurrent();
        edit.revision=revisionRef.current;
      }
      const {revision,projectId,scene}=edit;
      if(!edit.checkpoint)edit.checkpoint=await checkpointParts(edit,assertCurrent);
      assertCurrent();
      const packed=await pcgRequest('/scene-recover',{projectId,revision,sceneHash:scene.sceneHash});
      assertCurrent();
      await viewport.current.openScene({revision,sceneHash:packed.sceneHash},()=>Promise.resolve(packed));
      undoEntry.current = edit.undo ? null : { projectId, nodeId: edit.nodeId, revision,
        sceneHash: packed.sceneHash, signature: edit.signature, parameters: edit.before };
      pending.current=null;
      setInspectorStatus({busy:false,text:edit.checkpoint});
    } catch(error) {
      const step=edit.revision===null?'保存尚未确认，画布保留本页修改':'参数已保存，几何包尚未更新';
      setInspectorStatus({busy:false,text:step+'。'+error.message,error:true});
    }
    finally { editing.current=false; }
  }
  async function resumePackaging() {
    if (!recoveryModel || editing.current || project.readOnly || switchingRef.current) return;
    const revision=revisionRef.current, signature=graphSignature();
    const stillHere=()=>{
      const view=viewport.current.snapshot();
      return latest.current.project.id===project.id && !latest.current.project.readOnly && !switchingRef.current
        && revisionRef.current===revision && view.open && view.desired?.recovery
        && view.generation===recoveryModel.generation && graphSignature()===signature;
    };
    if(!stillHere())return;
    editing.current=true;
    setInspectorStatus({busy:true,text:'正在用已完成的工序结果打包…'});
    try {
      const result=await pcgRequest('/scene-recover',{projectId:project.id,revision,sceneHash:recoveryModel.sceneHash});
      if(stillHere()){
        await viewport.current.openScene({revision,sceneHash:result.sceneHash},()=>Promise.resolve(result));
        setInspectorStatus({busy:false,text:'已恢复当前版本的模型。'});
      }else setInspectorStatus(null);
    } catch(error) {
      setInspectorStatus(stillHere()?{busy:false,text:'几何包尚未更新。'+error.message,error:true}:null);
    } finally { editing.current=false; }
  }
  function pickPart(name) {
    if(name!==panelState.selection?.instanceName)setSourceDetails(null);
    viewport.current.selectPart(name);
    setInspectorStatus(null);
  }
  function getPcgPartLocator(id) {
    if (!inspectorAvailable) return undefined;
    const part = currentScene.process.parts.find(part => part.nodeId === id);
    if (!part) return null;
    return {
      disabled: Boolean(inspectorStatus?.busy),
      locate: () => {
        if (!editing.current && viewport.current.canPresent({...currentScene, revision: currentScene.graphRevision})) {
          pickPart(part.instanceName);
        }
      },
    };
  }
  const inspector = {
      available: inspectorAvailable,
        highlightedPart,
        selectionMissing:panelState.selectionMissing,
        selected:node?{id:node.id,partName:chosen.name,
          title:node.data.title||cards.get(node.id).descriptor?.label||node.id,editable,
          action:parameter?.action || '提供部件的几何',
          impact:affectedParts(currentScene.process.parts,node.id,cards),
          parameter,readOnly:project.readOnly || currentScene?.legacyReadOnly,detailsOpen}:null,
        canUndo: Boolean(currentUndo()),
        undo: () => void editPart(undefined, { undo: true }),
        status: inspectorStatus,
        retryLabel: matchesEdit(pending.current,panelState) && inspectorStatus?.error
          ? (pending.current.revision===null?'重试保存并重算':'重试重算') : null,
        retry: ()=>void finishEdit(pending.current,true),
        pick: pickPart,
        toggleDetails: ()=>{
          if(!node)return;
          setSourceDetails(detailsOpen?null:node.id);
          setPcgCardExpanded(node.id,!detailsOpen);
          if(!detailsOpen)focusNode?.(node.id);
        },
        apply:editPart,
  };
  const recovery = recoveryModel && {
    nodeId: recoveryModel.nodeId, busy: Boolean(inspectorStatus?.busy),
    readOnly: project.readOnly || switchingRef.current, resume: resumePackaging,
  };
  return { inspector, plainModel, setPlainModel, getPcgPartLocator, recovery,
    pcgSourceId: (detailsOpen ? node.id : null) || recoveryModel?.nodeId,
    hasActiveSceneEdit: () => editing.current };
}
