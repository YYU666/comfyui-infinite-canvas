import { projectStepComparison, STEP_COMPARISON_VIEWBOX } from './pcg-step-comparison.js';
import React, { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { createViewer } from '../pcg_demo_viewer/renderer.js';
import { MAX_PREVIEW_BYTES, reconstructPreview } from '../pcg_demo_viewer/preview-stream.js';
import { clampPcgViewportLayout, movePcgViewportLayout, resizePcgViewportLayout, pcgArtifactRequest, pcgSceneModelRequest, PCG_HANDLE_KEYS } from './pcg-viewport-layout.js';
import TerrainTilePreview from './TerrainTilePreview.jsx';
import './pcg-viewport.css';

const stop=event=>event.stopPropagation();
const errorValue=error=>({code:error?.code||'VIEWPORT_ERROR',message:String(error?.message||error).slice(0,240)});
const equalLayout=(a,b)=>a&&b&&['x','y','width','height'].every(key=>a[key]===b[key]);
const sameIdentity=(a,b)=>a&&b&&JSON.stringify(a)===JSON.stringify(b);
const stageLabel={
  idle:'等待运行',pending:'等待最新编辑',preflight:'正在预检已保存图',submitting:'已预检 · 正在提交',
  queued:'已排队',running:'任务执行中',stale:'图已更新 · 等待手动运行',
  succeeded:'任务已完成',failed:'运行失败',cancelled:'任务已取消',
};
const nodePhaseLabel={started:'开始处理节点',completed:'节点计算完成',cache_hit:'节点复用缓存'};
async function readBounded(response,request,signal){
  if(!response.ok)throw new Error(`PCG artifact request failed (${response.status}).`);
  const declared=response.headers.get('content-length');
  if(declared!==null&&Number(declared)!==request.bytes)throw new Error('PCG artifact length header mismatch.');
  const reader=response.body?.getReader();
  if(!reader)throw new Error('Bounded PCG artifact streaming is unavailable.');
  const bytes=new Uint8Array(request.bytes);let offset=0;
  try{
    while(true){
      if(signal.aborted)throw new DOMException('Aborted','AbortError');
      const {done,value}=await reader.read();if(done)break;
      if(offset+value.byteLength>bytes.length)throw new Error('PCG artifact exceeds declared byte count.');
      bytes.set(value,offset);offset+=value.byteLength;
    }
    if(offset!==bytes.length)throw new Error('PCG artifact byte count mismatch.');
  }catch(error){await reader.cancel().catch(()=>{});throw error;}finally{reader.releaseLock();}
  return bytes.buffer;
}

async function readArtifact(response,request,signal){
  const buffer=await readBounded(response,request,signal);
  const digest=[...new Uint8Array(await crypto.subtle.digest('SHA-256',buffer))].map(v=>v.toString(16).padStart(2,'0')).join('');
  if(digest!==request.sha256)throw new Error('PCG artifact SHA-256 mismatch.');
  return buffer;
}

async function readModelUpdate(base,request,signal) {
  const ref=({identity})=>({artifactId:identity.artifactId,handle:Object.fromEntries(PCG_HANDLE_KEYS.map(key=>[key,identity[key]]))});
  const response=await fetch('/api/pcg/model-update',{
    method:'POST',credentials:'same-origin',signal,headers:{'Content-Type':'application/json'},
    body:JSON.stringify({base:ref(base.request),target:ref(request)}),
  });
  try{
    const encoded=response.headers.get('X-PCG-Preview');
    if(encoded===null)return {kind:'snapshot',buffer:await readArtifact(response,request,signal)};
    if(encoded.length>1024)throw new Error('PCG preview descriptor exceeds its byte budget.');
    const descriptor=JSON.parse(encoded);
    if(!descriptor||!['mesh-delta','instance-delta'].includes(descriptor.kind)||
      descriptor.baseAssetId!==base.request.identity.artifactId||descriptor.baseSha256!==base.request.sha256||
      descriptor.targetAssetId!==request.identity.artifactId||descriptor.targetSha256!==request.sha256||
      descriptor.targetBytes!==request.bytes||!Number.isSafeInteger(descriptor.bytes)||
      descriptor.bytes<=0||descriptor.bytes>=request.bytes||descriptor.bytes>MAX_PREVIEW_BYTES){
      throw new Error('PCG preview identity or byte budget mismatch.');
    }
    const patch=await readBounded(response,descriptor,signal);
    return {kind:descriptor.kind,buffer:await reconstructPreview(base.buffer,descriptor,patch)};
  }catch(error){
    await response.body?.cancel().catch(()=>{});
    throw error;
  }
}

const MAX_STEP_COMPARISON_BYTES = 2 * 1024 * 1024;

function StepComparisonContent({ projectId, nodeId, revision, sceneHash }) {
  const [result, setResult] = useState({status: 'loading'});
  useEffect(() => {
    const controller = new AbortController();
    const {signal} = controller;
    (async () => {
      const response = await fetch('/api/pcg/scene-step-comparison', {
        method: 'POST', credentials: 'same-origin', signal, headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({projectId, nodeId, revision, sceneHash}),
      });
      if (!response.ok) {
        const error = await response.json().catch(() => null);
        if (response.status === 404 && error?.code === 'SCENE_COMPARISON_UNAVAILABLE') {
          if (!signal.aborted) setResult({status: 'empty'});
          return;
        }
        throw new Error(error?.code);
      }
      try {
        const header = response.headers.get('X-PCG-Step-Comparison');
        const meta = header?.length <= 512 ? JSON.parse(header) : null;
        if (!meta || meta.nodeId !== nodeId || meta.sceneHash !== sceneHash || meta.revision !== revision
            || !Number.isSafeInteger(meta.beforeRevision) || meta.beforeRevision < 1 || meta.beforeRevision >= revision
            || !Number.isSafeInteger(meta.bytes) || meta.bytes < 1 || meta.bytes > MAX_STEP_COMPARISON_BYTES
            || !/^[a-f0-9]{64}$/.test(meta.sha256)) throw new Error('PCG step comparison identity differs.');
        const buffer = await readArtifact(response, meta, signal);
        const stages = projectStepComparison(buffer);
        if (!signal.aborted) setResult({status: 'ready', beforeRevision: meta.beforeRevision, stages});
      } catch (error) {
        await response.body?.cancel().catch(() => {});
        throw error;
      }
    })().catch(() => {
      if (!signal.aborted) setResult({status: 'error'});
    });
    return () => controller.abort();
  }, [projectId, nodeId, revision, sceneHash]);

  if (result.status === 'empty') return <small>此工序还没有可对照的已保存重算结果。</small>;
  if (result.status === 'loading') return <small role="status">正在读取两版工序几何…</small>;
  if (result.status === 'error') return <small role="alert">暂时无法读取工序几何对照。</small>;
  return <div className="pcg-step-comparison-pair" aria-label="同机位、同尺度的工序几何">
    {result.stages.map((polygons, index) => <figure key={index}>
      <figcaption>{index ? '重算后' : '重算前'} · r{index ? revision : result.beforeRevision}</figcaption>
      <svg viewBox={STEP_COMPARISON_VIEWBOX} aria-hidden="true">
        {polygons.map((points, face) => <polygon key={face} points={points}/>)}
      </svg>
    </figure>)}
  </div>;
}

function StepComparison({ selection }) {
  const [expanded, setExpanded] = useState(false);
  return <details className="pcg-step-comparison" onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary>工序几何前后对照</summary>
    {expanded && <StepComparisonContent {...selection}/>}
  </details>;
}

/** Read-only, canvas-local PCG viewer. The parent owns graph, jobs and saved layout. */
export default function PcgViewportPanel({state,translation,getNodeTitle,canPresent,onLayout,onClose,onRendered,inspector,plain,setPlain,allowSave,onSaveScene}){
  const panelRef=useRef(null),canvasRef=useRef(null),viewerRef=useRef(null),dragRef=useRef(null),sequence=useRef(0),callbacks=useRef({canPresent,onLayout,onClose,onRendered});
  callbacks.current={canPresent,onLayout,onClose,onRendered};
  const fileInput=useRef(null),pickStart=useRef(null);
  const [sceneSave, setSceneSave] = useState(null);
  const [layout,setLayout]=useState(state?.layout||{x:16,y:16,width:480,height:360});
  const [display,setDisplay]=useState({status:'ready',error:null,identity:null,metrics:null});
  const [reloadNonce,setReloadNonce]=useState(0);
  const [shifted,setShifted]=useState(false);
  const [tilePreviewArtifact,setTilePreviewArtifact]=useState(null);
  const tilePreviewId=useId();
  const [fileError,setFileError]=useState('');
  const currentLayout=useRef(layout);currentLayout.current=layout;
  const hostBounds=()=>({width:panelRef.current?.parentElement?.clientWidth||1,height:panelRef.current?.parentElement?.clientHeight||1});
  const showLayout=next=>{
    if(equalLayout(currentLayout.current,next))return;
    currentLayout.current=next;
    setLayout(next);
  };
  const open=Boolean(state?.open),projectId=state?.projectId;
  const layoutKey=JSON.stringify(state?.layout??null);
  useEffect(()=>{
    if(!open)return;
    const host=panelRef.current?.parentElement;
    if(!host)return;
    const fit=()=>{
      if(!dragRef.current)showLayout(clampPcgViewportLayout(state?.layout,hostBounds()));
    };
    // A host can be temporarily small during project mount or window resizing.
    // Fit for display only. Store the preferred placement after a user gesture.
    fit();
    const observer=typeof ResizeObserver==='function'?new ResizeObserver(fit):null;
    observer?.observe(host);
    return ()=>observer?.disconnect();
  },[open,projectId,layoutKey]);
  useEffect(()=>{
    if(!open||!canvasRef.current)return;
    let record;
    try{
      const viewer=createViewer(canvasRef.current,{manualOrbit:true,onFrame:frame=>{
        if(viewerRef.current!==record)return;
        // Loss clears the renderer identity, so handle it before the rendered-frame identity gate.
        if(frame.contextLost||frame.error?.code==='CONTEXT_LOST'){
          setShifted(false);
          if(!record.contextLost){
            record.contextLost=true;record.hasBase=false;record.base=null;record.acknowledged=null;record.abort?.abort();
          }
          // A draw can detect loss before the DOM loss event releases GPU ownership.
          // Publish the later notification too so the parent sees the released counters.
          const error=frame.error||{code:'CONTEXT_LOST',message:'WebGL context lost.'};
          setDisplay({status:'context-lost',error,identity:null,metrics:null});
          callbacks.current.onRendered?.({identity:record.request?.identity??null,metrics:frame.metrics,resources:frame.resources,error,rendered:false,status:'context-lost'});
          return;
        }
        if(record.contextLost){
          // Restore creates an empty GPU context. Re-fetch the unchanged desired artifact.
          record.contextLost=false;record.hasBase=false;record.acknowledged=null;
          setDisplay({status:'ready',error:null,identity:null,metrics:null});setReloadNonce(value=>value+1);
          return;
        }
        if(!record.request||!sameIdentity(frame.loadedIdentity,record.request.identity)||frame.sceneFrameCount<1||!frame.cameraFramed)return;
        const key=JSON.stringify(frame.loadedIdentity);
        if(record.acknowledged===key)return;
        record.acknowledged=key;
        setShifted(false);
        const result={identity:frame.loadedIdentity,metrics:frame.metrics,resources:frame.resources,error:frame.error,rendered:true,status:frame.status,frameCount:frame.frameCount,sceneFrameCount:frame.sceneFrameCount,cameraFramed:frame.cameraFramed,updateKind:frame.updateKind};
        setDisplay({status:frame.status,error:frame.error,identity:frame.loadedIdentity,metrics:frame.metrics});
        if(!frame.loadedIdentity.ordinaryModel)callbacks.current.onRendered?.(result);
      }});
      record={viewer,request:null,acknowledged:null,projectId,hasBase:false,base:null,contextLost:false,abort:null};viewerRef.current=record;setShifted(false);setDisplay({status:'ready',error:null,identity:null,metrics:null});
    }catch(error){const value=errorValue(error);setDisplay(previous=>({...previous,status:'error',error:value}));callbacks.current.onRendered?.({identity:null,error:value,rendered:false,status:'error'});}
    return ()=>{
      sequence.current++;dragRef.current=null;
      if(record){
        if(viewerRef.current===record)viewerRef.current=null;
        record.viewer.dispose();const released=record.viewer.getState();
        callbacks.current.onRendered?.({identity:null,metrics:released.metrics,resources:released.resources,error:null,rendered:false,status:'disposed',projectId:record.projectId});
      }
    };
  },[open,projectId]);
  const desiredKey=JSON.stringify(state?.desired??null),generation=state?.generation??state?.desired?.generation;
  // Invalidate the previous frame candidate at commit, before passive effects.
  useLayoutEffect(()=>()=>viewerRef.current?.abort?.abort(),
    [open,projectId,desiredKey,generation,state?.nodeId,reloadNonce,plain]);
  const identity=display.identity, verified=state?.displayed;
  useLayoutEffect(()=>{
    const record=viewerRef.current;
    if(!open||!record||record.projectId!==projectId)return;
    const matches=identity&&verified&&identity.projectId===projectId&&identity.nodeId===state.nodeId&&
      identity.generation===verified.generation&&identity.artifactId===verified.artifactId&&identity.sha256===verified.sha256;
    setShifted(record.viewer.setDisplayTranslation(matches?translation:null,identity));
  },[open,projectId,state?.nodeId,translation,identity,verified?.generation,verified?.artifactId,verified?.sha256]);
  const highlightedPart=plain?null:inspector?.highlightedPart;
  useLayoutEffect(()=>{
    if(open)viewerRef.current?.viewer.setSelectedPart?.(highlightedPart?.instanceName,identity);
  },[open,projectId,highlightedPart?.instanceName,identity]);
  useEffect(()=>{
    const record=viewerRef.current;
    if(!open||!record||record.contextLost||(!plain&&(!state?.desired||state.desired.generation!==generation)))return;
    const own=++sequence.current,controller=new AbortController();let request;record.abort=controller;
    const active=()=>!controller.signal.aborted&&own===sequence.current&&viewerRef.current===record;
    const canDraw=()=>callbacks.current.canPresent?.(request.identity)!==false;
    (async()=>{
      try{
        if(plain){
          const plainIdentity={projectId,ordinaryModel:true,generation:own};
          record.request={identity:plainIdentity};
          record.base=null;
          setDisplay(previous=>({...previous,status:'loading',error:null}));
          const bytes=await plain.arrayBuffer();
          if(!active())return;
          await record.viewer.load(bytes,plainIdentity,controller.signal,active);
          if(active())record.hasBase=true;
          return;
        }
        const prepare = state.desired.sceneHash ? pcgSceneModelRequest : pcgArtifactRequest;
        request=prepare(state.desired,projectId,window.location.origin,generation??own);
        if(state.nodeId&&request.identity.nodeId!==state.nodeId)throw new Error('PCG viewport target node mismatch.');
        record.request=request;setDisplay(previous=>({...previous,status:'loading',error:null}));
        const base=record.base;
        let buffer;
        if(base&&record.acknowledged===JSON.stringify(base.request.identity)&&base.request.bytes===request.bytes&&
          !base.request.identity.sceneHash&&!request.identity.sceneHash&&
          base.request.identity.nodeId===request.identity.nodeId&&base.request.identity.artifactId!==request.identity.artifactId){
          try{
            const update=await readModelUpdate(base,request,controller.signal);
            if(!active())return;
            if(update.kind!=='snapshot'){
              await record.viewer.update(update.buffer,request.identity,update.kind,controller.signal,canDraw);
              if(active())record.base={request,buffer:update.buffer};
              return;
            }
            buffer=update.buffer;
          }catch(error){if(!active()||error.code==='STALE_LOAD')return;}
        }
        if(!buffer){
          const response=await fetch(request.url,{credentials:'same-origin',signal:controller.signal,headers:{Accept:'model/gltf-binary'}});
          buffer=await readArtifact(response,request,controller.signal);
        }
        if(!active())return;
        if(record.hasBase){
          let accepted=false;
          for(const kind of ['instance-delta','mesh-delta']){
            try{await record.viewer.update(buffer,request.identity,kind,controller.signal,canDraw);accepted=true;break;}
            catch(error){if(!active())return;if(error.code!=='DELTA_MISMATCH')throw error;}
          }
          if(!accepted&&active())await record.viewer.load(buffer,request.identity,controller.signal,canDraw);
        }else await record.viewer.load(buffer,request.identity,controller.signal,canDraw);
        if(active()){
          record.hasBase=true;
          record.base=buffer.byteLength<=MAX_PREVIEW_BYTES?{request,buffer}:null;
        }
      }catch(error){
        if(!active()||error.name==='AbortError'||error.code==='STALE_LOAD')return;
        const value=errorValue(error),frame=record.viewer.getState();
        if(plain)setFileError(value.message);
        setDisplay(previous=>({...previous,status:'error',error:value,errorGeneration:generation}));
        callbacks.current.onRendered?.({identity:request?.identity??null,metrics:frame.metrics,resources:frame.resources,error:value,rendered:false,status:'error'});
      }
    })();
    return ()=>{controller.abort();if(record.abort===controller)record.abort=null;if(sequence.current===own)sequence.current++;};
  },[open,projectId,desiredKey,generation,state?.nodeId,reloadNonce,plain]);
  if(!open)return null;
  function begin(event,direction){
    if(event.button!==0||event.target.closest('button'))return;
    event.preventDefault();event.stopPropagation();panelRef.current?.focus({preventScroll:true});
    dragRef.current={pointerId:event.pointerId,target:event.currentTarget,direction,x:event.clientX,y:event.clientY,layout:{...currentLayout.current}};
    event.currentTarget.setPointerCapture?.(event.pointerId);
  }
  function move(event){
    const drag=dragRef.current;if(!drag||event.pointerId!==drag.pointerId)return;
    event.preventDefault();event.stopPropagation();
    const dx=event.clientX-drag.x,dy=event.clientY-drag.y;
    showLayout(drag.direction?resizePcgViewportLayout(drag.layout,drag.direction,dx,dy,hostBounds()):movePcgViewportLayout(drag.layout,dx,dy,hostBounds()));
  }
  function finish(event){
    const drag=dragRef.current;
    if(!drag||event.pointerId!==drag.pointerId)return;
    event.stopPropagation();
    dragRef.current=null;
    if(drag.target.hasPointerCapture?.(event.pointerId))drag.target.releasePointerCapture(event.pointerId);
    if(!equalLayout(drag.layout,currentLayout.current))callbacks.current.onLayout?.(currentLayout.current);
  }
  const stage=typeof state.stage==='string'?state.stage:state.stage?.phase||state.stage?.status||state.run?.status||'idle';
  const error=state.error||(display.errorGeneration==null||display.errorGeneration===generation?display.error:null);
  const artifactId=identity?.artifactId||'';
  const desiredNode = state.desired?.sceneHash ? state.desired.nodeId : state.desired?.handle?.nodeId;
  const currentDesired=state.desired?.generation===generation&&desiredNode===state.nodeId?state.desired:null;
  const currentFrame=Boolean(artifactId&&currentDesired?.artifactId===artifactId&&identity.generation===generation);
  const loading=Boolean(currentDesired&&!currentFrame&&!error);
  const heightPreview=!plain&&currentFrame&&currentDesired?.heightPreview;
  const tilePreviewOpen=Boolean(heightPreview&&tilePreviewArtifact===artifactId);
  const status=plain?(fileError||'普通 GLB · 无可编辑工序'):error?String(error.message||error).slice(0,240)
    :loading?'任务已完成 · 正在校验并加载模型'
    :currentFrame&&identity.recovery?`参数已保存 · 正在预览旧版模型（修订 ${identity.sourceRevision}）`
    :currentFrame&&stage==='succeeded'?(identity.sceneHash?'已恢复磁盘几何包 · 生产资产待验':'已显示当前模型'):stageLabel[stage]||stage;
  const nodeProgress=!error&&stage==='running'&&!state.run?.stale?state.run?.nodeProgress:null;
  return <section ref={panelRef} className="pcg-viewport-panel" data-pcg-viewport-panel="true" data-project-id={projectId} data-node-id={state.nodeId||''} data-stage={stage} data-status={display.status} data-artifact-id={artifactId} tabIndex={0} role="dialog" aria-label="PCG 模型预览" style={{left:layout.x,top:layout.y,width:layout.width,height:layout.height}} onClick={stop} onMouseDown={stop} onMouseUp={stop} onTouchStart={stop} onPointerDown={stop} onPointerMove={move} onPointerUp={finish} onPointerCancel={finish} onKeyDown={stop} onKeyUp={stop} onPaste={stop} onCopy={stop} onCut={stop} onWheel={stop} onDoubleClick={stop} onContextMenu={stop}>
    <header className="pcg-viewport-title" data-pcg-viewport-drag="true" data-terrain-preview={heightPreview?'true':undefined}
      onPointerDown={event=>begin(event,null)}>
      <span>PCG 模型预览{(!allowSave || currentDesired?.legacyReadOnly) && " · 只读"}</span><span className="pcg-viewport-controls">
        <input ref={fileInput} type="file" accept=".glb,model/gltf-binary" hidden onChange={event=>{
          const file=event.target.files?.[0];event.target.value='';
          if(!file)return;
          if(!/\.glb$/i.test(file.name)||file.size<20||file.size>16*1024*1024){setFileError('仅可查看 16 MiB 内的本地 GLB。');return;}
          inspector?.pick?.(null);setFileError('');setPlain(file);
        }} />
        <button type="button" onClick={()=>{if(plain){setPlain(null);setFileError('');}else fileInput.current?.click();}}>{plain?'返回项目模型':'查看本地 GLB'}</button>
        {allowSave && !plain && <button type="button" disabled={sceneSave?.busy || inspector?.status?.busy}
          onClick={async () => {
            setSceneSave({busy:true});
            try { await onSaveScene(); setSceneSave(null); }
            catch (error) { setSceneSave({error:error.message}); }
          }}>保存选中部件为场景</button>}
        {!plain && currentFrame && identity.sceneHash && !identity.recovery &&
          <a href={currentDesired.url} download="pcg-scene.glb">下载场景 GLB</a>}
        <button type="button" onClick={()=>viewerRef.current?.viewer.resetCamera()}>重新取景</button>
        {heightPreview&&<button type="button" aria-expanded={tilePreviewOpen} aria-controls={tilePreviewOpen?tilePreviewId:undefined}
          onClick={()=>setTilePreviewArtifact(tilePreviewOpen?null:artifactId)}>分块定位</button>}
        <button type="button" data-pcg-viewport-close="true" aria-label="关闭 PCG 预览" onClick={()=>callbacks.current.onClose?.()}>×</button>
      </span>
    </header>
    <div className="pcg-viewport-body">
      <div className="pcg-viewport-surface">
        <canvas ref={canvasRef} data-pcg-viewport-canvas="true"
      data-pcg-selected-part={highlightedPart?.instanceName} data-pcg-selected-source={highlightedPart?.nodeId}
      tabIndex={0} aria-label="PCG 三维模型，左拖旋转，滚轮缩放，单击部件查看工序"
      onPointerDownCapture={event=>{if(event.button===0)pickStart.current=[event.clientX,event.clientY];}}
      onPointerUpCapture={event=>{
        const start=pickStart.current;pickStart.current=null;
        if(!start||plain||!inspector?.available||inspector.status?.busy||!currentFrame||Math.hypot(event.clientX-start[0],event.clientY-start[1])>4)return;
        const box=event.currentTarget.getBoundingClientRect();
        inspector.pick?.(viewerRef.current?.viewer.pick((event.clientX-box.left)/box.width,(event.clientY-box.top)/box.height));
      }} />
        {!artifactId&&!plain&&<span className="pcg-viewport-empty">{loading?'正在校验模型…':'等待实际模型产物'}</span>}
        {shifted&&<span className="pcg-viewport-temporary" role="status">临时位移 · 正式模型待校验</span>}
      </div>
      {tilePreviewOpen&&<TerrainTilePreview key={artifactId} preview={heightPreview}
        elevations={currentDesired.heightTileRanges} id={tilePreviewId}/>}
    </div>
    {!plain&&(inspector?.available||inspector?.status||inspector?.selectionMissing)&&<aside className="pcg-process-inspector" aria-label="工序检查器">
      {inspector.selected?<div className="pcg-step" data-pcg-step-node={inspector.selected.id}>
        <dl className="pcg-step-summary">
          <div><dt>选中部件</dt><dd><strong>{inspector.selected.partName}</strong></dd></div>
          <div><dt>来源工序</dt><dd>{inspector.selected.title}</dd></div>
          <div><dt>操作</dt><dd>{inspector.selected.action}</dd></div>
        </dl>
        {inspector.selected.editable&&<form key={inspector.selected.id+'|'+inspector.selected.parameter.value} onSubmit={event=>{
          event.preventDefault();
          const input=event.currentTarget.elements.namedItem('step-value');
          inspector.apply(input.valueAsNumber);
        }}>
          <label>{inspector.selected.parameter.label} <input name="step-value" type="number" step={inspector.selected.parameter.step ?? "any"} required
            min={inspector.selected.parameter.minimum} max={inspector.selected.parameter.maximum} defaultValue={inspector.selected.parameter.value} /></label>
          <button type="submit" disabled={inspector.status?.busy}>保存并重算</button>
          {inspector.canUndo&&<button type="button" onClick={inspector.undo}>撤销上次工序修改</button>}
        </form>}
        {!inspector.selected.editable && <small>{inspector.selected.readOnly ? "当前项目只读。" : "此工序暂不支持在预览中编辑。"}</small>}
        <div className="pcg-step-impact">
          <span>本模型影响 · {inspector.selected.impact.join('、')}</span>
          <button type="button" aria-expanded={inspector.selected.detailsOpen} onClick={inspector.toggleDetails}>
            {inspector.selected.detailsOpen?'收起节点图':'展开节点图'}
          </button>
        </div>
        {inspector.selected.editable && state.desired?.sceneHash && <StepComparison
          key={state.desired.sceneHash + '|' + inspector.selected.id}
          selection={{projectId, nodeId: inspector.selected.id, revision: state.desired.graphRevision, sceneHash: state.desired.sceneHash}}/>}
      </div>:inspector.selectionMissing?<span role="status">上次选中的部件在当前模型中不可定位。</span>
        :inspector.available&&!inspector.status?.busy&&<span>点一个部件，查看工序</span>}
      {(inspector.selected||inspector.status)&&<small className="pcg-step-status" role={inspector.status?(inspector.status.error?'alert':'status'):undefined}>
        {inspector.status?.text}
      </small>}
      {inspector.retryLabel&&<button type="button" onClick={inspector.retry}>{inspector.retryLabel}</button>}
    </aside>}
    {!plain && sceneSave?.error && <small className="pcg-process-inspector" role="alert">{sceneSave.error}</small>}
    {!plain&&fileError&&<small className="pcg-process-inspector" role="alert">{fileError}</small>}
    {heightPreview&&<div className="pcg-viewport-gestures" role="note">
      源栅格 {heightPreview.sourceSize.join('×')} · {heightPreview.encoding==='uint16-le'?'uint16':'float32'} ·
      {' '}GLB 预览 {heightPreview.previewSize.join('×')} · {heightPreview.sampling==='nearest-source'?'近邻采样':'原格点'}
      {['2x2', '4x4'].includes(heightPreview.layout)&&` · ${heightPreview.layout.replace('x', '×')} 共边`}
    </div>}
    {artifactId&&<div className="pcg-viewport-gestures">左拖旋转 · 滚轮缩放 · Shift＋左拖平移</div>}
    <footer className="pcg-viewport-status" role="status"><span>{status}{nodeProgress&&nodePhaseLabel[nodeProgress.phase]&&
      <span title={nodeProgress.nodeId}> · {nodePhaseLabel[nodeProgress.phase]}「{getNodeTitle?.(nodeProgress.nodeId)||nodeProgress.nodeId}」</span>
    }{artifactId&&!plain&&!currentFrame&&<> · 保留上次已验证模型（修订 {identity.revision}）</>}</span>{display.metrics&&<span>{display.metrics.triangleCount.toLocaleString()} 面 · {display.metrics.instanceCount.toLocaleString()} 实例</span>}</footer>
    {['n','ne','e','se','s','sw','w','nw'].map(direction=><span key={direction} className={`pcg-viewport-resize pcg-viewport-resize-${direction}`} data-pcg-resize={direction} aria-hidden="true" onPointerDown={event=>begin(event,direction)} />)}
  </section>;
}
