import { pcgNodeDescriptor, isPcgNode, pcgError } from './pcg-registry.js';
import { pcgTaskHandle, pcgTaskRegressed } from './pcg-runtime.js';

const active=task=>['queued','running'].includes(task?.status);
const clone=value=>structuredClone(value);
const EDIT_QUIET_MS=500;
export function pcgGraphSignature(graph) {
  return JSON.stringify({nodes:graph.nodes.filter(isPcgNode).map(n=>({id:n.id,data:{descriptorId:n.data.descriptorId,descriptorVersion:n.data.descriptorVersion,operationVersion:n.data.operationVersion,parameters:n.data.parameters}})).sort((a,b)=>a.id.localeCompare(b.id)),edges:graph.edges.filter(e=>graph.nodes.some(n=>n.id===e.source&&isPcgNode(n))||graph.nodes.some(n=>n.id===e.target&&isPcgNode(n))).map(({id,source,target,sourceHandle,targetHandle})=>({id,source,target,sourceHandle,targetHandle})).sort((a,b)=>a.id.localeCompare(b.id))});
}

function invertedTerrainSources(signature, nodeId) {
  const {nodes, edges} = JSON.parse(signature);
  const inverted = new Set(nodes.filter(({data})=>data.descriptorId==='refmuse.pcg.heightmap_mesh'
    && data.parameters?.invertHeight===true).map(node=>node.id));
  if (!inverted.size) return [];
  const inputs = new Map();
  for (const {source, target} of edges) {
    const sources = inputs.get(target) ?? [];
    sources.push(source);
    inputs.set(target, sources);
  }
  const pending = new Set([nodeId]);
  for (const id of pending) {
    for (const source of inputs.get(id) ?? []) pending.add(source);
  }
  return [...inverted].filter(id=>pending.has(id));
}

export function pcgSelectedPart(process,selection) {
  if(!selection||process?.sceneId!==selection.sceneId)return null;
  return process.parts.find(part=>part.nodeId===selection.nodeId&&part.instanceName===selection.instanceName)||null;
}
const partSelection=(process,part)=>({sceneId:process.sceneId,nodeId:part.nodeId,instanceName:part.instanceName});
function readPartSelection(value){
  return value&&/^[A-Za-z0-9_.:-]{1,64}$/.test(value.sceneId||'')
    &&/^[A-Za-z0-9_-]{1,64}$/.test(value.nodeId||'')
    &&/^[A-Za-z0-9_.:-]{1,66}$/.test(value.instanceName||'')
    &&[value.sceneId,value.nodeId,value.instanceName].every(item=>typeof item==='string')
    ?{sceneId:value.sceneId,nodeId:value.nodeId,instanceName:value.instanceName}:null;
}

// Only a directly bound terminal v1 transform has a known world-space offset.
// Compare the entire observed graph with just that one parameter removed.
function translationBasis(signature, nodeId) {
  const graph = JSON.parse(signature);
  const data = graph.nodes.find(node => node.id === nodeId)?.data;
  if (!data || !['refmuse.pcg.transform', 'refmuse.pcg.instance_transform'].includes(data.descriptorId) ||
      data.descriptorVersion !== 1 || data.operationVersion !== 1) return null;
  if (graph.edges.some(edge => edge.source === nodeId) ||
      graph.edges.filter(edge => edge.target === nodeId).length !== 1) return null;
  const { translation = [0, 0, 0], ...otherParameters } = data.parameters ?? {};
  if (!Array.isArray(translation) || translation.length !== 3 || !translation.every(Number.isFinite)) return null;
  data.parameters = otherParameters;
  return { rest: JSON.stringify(graph), translation };
}

export function createPcgViewportController({getContext,getNode,getGraph,runtime,persistProject,onChange=()=>{},storage=globalThis.localStorage,loadScene,debounceMs=EDIT_QUIET_MS}) {
  const projectId=getContext().projectId,key=`refmuse.pcg.viewport.v1:${projectId}`;
  let saved={};try{const value=JSON.parse(storage?.getItem(key)||'{}');if(value&&typeof value==='object'&&!Array.isArray(value))saved=value;}catch{}
  let disposed=false,timer=null,signature=pcgGraphSignature(getGraph()),observedRevision=getContext().revision,savingEpoch=null,epoch=0,monitorKey=null,cancelling=null,expectedRunId=null;
  let submission=null;
  let sceneRequest=0, restoreScene=loadScene&&/^[a-f0-9]{64}$/.test(saved.sceneHash||'')?saved.sceneHash:null;
  let submittedGraph=null, displayedBasis=null, pendingTranslation=null;
  let state={contractVersion:1,projectId,open:saved.open===true,nodeId:typeof saved.nodeId==='string'?saved.nodeId:null,autoRun:saved.autoRun!==false,layout:{x:32,y:60,width:440,height:360,...saved.layout},generation:0,run:null,desired:null,displayed:null,error:null,stage:null,metrics:null,resources:null,graphRevision:getContext().revision,
    selection:readPartSelection(saved.selection),selectionMissing:false};
  function current(writable=true){const context=getContext();if(disposed||context.projectId!==projectId)throw pcgError('PROJECT_MISMATCH','Preview belongs to a different or closed project.');if((context.readOnly&&writable)||context.switching)throw pcgError('READ_ONLY','Current project is not writable.');return context;}
  function matchesDesired(identity){
    return !disposed&&state.open&&identity?.projectId===projectId&&identity.generation===epoch&&identity.artifactId===state.desired?.artifactId;
  }
  function publish(patch,persist=false){if(disposed)return;if(patch.error||patch.stage?.phase==='cancelled')pendingTranslation=null;state={...state,...patch};if(persist)try{storage?.setItem(key,JSON.stringify({open:state.open,nodeId:state.nodeId,autoRun:state.autoRun,layout:state.layout,...(restoreScene?{sceneHash:restoreScene}:{}),...(state.selection?{selection:state.selection}:{})}));}catch{}onChange();}
  function cancelOwned(){
    const task=state.run;
    if(!active(task))return cancelling||Promise.resolve();
    if(cancelling)return cancelling;
    cancelling=runtime.cancelObsolete(task).then(({task:terminal})=>{
      // A pending edit ignores the old task's sync notifications. Remember its
      // terminal status so subsequent edits do not cancel the same job again.
      if(state.run?.jobId===task.jobId)publish({run:clone(terminal)});
    }).catch(error=>{if(!disposed)publish({error:{code:error.code||'CANCEL_FAILED',message:error.message,phase:'cancel',nodeId:task.nodeId}});throw error;}).finally(()=>{cancelling=null;});
    return cancelling;
  }
  function desired(task){
    if(task.status!=='succeeded'||task.stale||task.revision!==getContext().revision)return null;
    const asset=task.result?.assets?.find(a=>a.format==='glb'&&a.role==='model');if(!asset)return null;
    const handle=pcgTaskHandle(task);
    if(['projectId','revision','jobId','runId','inputHash'].some(k=>asset[k]!==handle[k])||asset.producerNodeId!==task.nodeId)throw pcgError('ASSET_IDENTITY_MISMATCH','Preview artifact differs from the actual task.');
    const heightPreview=task.result?.outputs?.previewInfo;
    const heightTileRanges=heightPreview&&task.result.assets.find(item=>item.port==='heightTileRanges')?.summary;
    return {...clone(asset),handle,graphRevision:task.revision,generation:epoch,
      ...(heightPreview?{heightPreview:clone(heightPreview)}:{}),
      ...(heightTileRanges?{heightTileRanges:clone(heightTileRanges)}:{})};
  }
  function accept(task,ownEpoch){
    const context=getContext();
    if(disposed||ownEpoch!==epoch||context.projectId!==projectId||task.nodeId!==state.nodeId||task.projectId!==projectId||task.revision!==context.revision||task.stale||pcgTaskRegressed(state.run,task))return;
    const value=desired(task);
    // Task readback can repeat while the same artifact is missing or rejected.
    const sameArtifact=value&&value.artifactId===state.desired?.artifactId&&value.generation===state.desired?.generation;
    const renderError=sameArtifact&&state.error?.phase==='render'?state.error:null;
    publish({run:clone(task),graphRevision:getContext().revision,stage:{phase:task.status,nodeId:task.nodeId,revision:task.revision,computedNodes:task.result?.report?.computedNodes||[],cacheHits:task.result?.report?.cacheHits||[]},...(value?{desired:value}:{}),error:task.error?{...task.error,phase:task.status,nodeId:task.nodeId}:renderError});
  }
  async function monitor(task,ownEpoch){
    const ownKey=task.jobId+':'+ownEpoch;if(monitorKey===ownKey)return;monitorKey=ownKey;
    try{
      while(active(task)&&!disposed&&ownEpoch===epoch&&state.open){
        const result=await runtime.invoke('wait',{...pcgTaskHandle(task),timeoutMs:1000});task=result.task;accept(task,ownEpoch);
      }
    }catch(error){if(!disposed&&ownEpoch===epoch)publish({error:{code:error.code||'WAIT_FAILED',message:error.message,phase:'wait',nodeId:task.nodeId}});}
    finally{if(monitorKey===ownKey)monitorKey=null;}
  }
  function sync(){
    if(disposed||!state.open||!state.nodeId)return;
    if(pcgGraphSignature(getGraph())!==signature){controller.observeGraph();return;}
    if(state.desired?.sceneHash)return;
    let task;try{task=runtime.getState(state.nodeId).task;}catch{return;}
    if(!task||task.projectId!==projectId||task.revision!==getContext().revision||task.stale)return;
    // Saving can lag an edit. A task for the old graph can still have the
    // current disk revision while the latest edit is waiting to be submitted.
    const phase=state.stage?.phase;
    if(['pending','preflight'].includes(phase)||
       (phase==='submitting'&&task.runId!==expectedRunId)||
       (task.runId===submission?.runId&&task.runId!==expectedRunId))return;
    if(state.run?.jobId!==task.jobId&&task.runId!==expectedRunId){epoch++;publish({generation:epoch});}
    accept(task,epoch);if(active(task))void monitor(task,epoch);
  }
  async function evaluate(ownEpoch){
    const canSubmit=()=>!disposed&&ownEpoch===epoch&&state.open&&getContext().projectId===projectId&&pcgGraphSignature(getGraph())===signature;
    if(!canSubmit()||!state.nodeId)return;
    const target=state.nodeId;
    try{
      // An older request may already be on the wire without a job handle.
      // Wait for its exact-handle cancellation before attempting replacement.
      await submission?.promise;
      if(!canSubmit())return;
      await cancelOwned();if(!canSubmit())return;
      current();const descriptor=pcgNodeDescriptor(getNode(target));
      savingEpoch=ownEpoch;
      try{await persistProject();}finally{if(savingEpoch===ownEpoch){if(ownEpoch===epoch)observedRevision=getContext().revision;savingEpoch=null;}}
      if(!canSubmit())return;const context=current();
      const identity={projectId,nodeId:target,revision:context.revision,descriptorVersion:descriptor.descriptorVersion,operationVersion:descriptor.operationVersion,runId:crypto.randomUUID()};
      publish({graphRevision:context.revision,error:null,stage:{phase:'preflight',nodeId:target,revision:context.revision}});
      const preflight=await runtime.invoke('preflight',identity,canSubmit);
      if(!canSubmit())return;
      expectedRunId=identity.runId;
      submittedGraph={runId:identity.runId,signature};
      publish({stage:{phase:'submitting',nodeId:target,revision:context.revision,preflight}});
      const request={runId:identity.runId};submission=request;
      request.promise=(async()=>{
        let result;
        try{result=await runtime.runNode(target,{runId:identity.runId,revision:identity.revision,canSubmit,wait:false});}
        catch(error){
          // These refusals occur before a job exists. A late refusal for an
          // older edit must not block the newer saved graph from running.
          if(!canSubmit()&&!error.task&&['SUBMISSION_SUPERSEDED','REVISION_CONFLICT'].includes(error.code))return null;
          throw error;
        }
        if(!canSubmit()&&active(result.task))await runtime.cancelObsolete(result.task);
        return result;
      })();
      let result;
      try{result=await request.promise;}finally{if(submission===request)submission=null;}
      if(!result||!canSubmit())return;
      accept(result.task,ownEpoch);await monitor(result.task,ownEpoch);
    }catch(error){if(canSubmit())publish({error:{code:error.code||'PREFLIGHT_FAILED',message:error.message,phase:'preflight/run',nodeId:target},stage:{phase:'failed',nodeId:target,revision:getContext().revision}});}
  }
  function schedule(){expectedRunId=null;clearTimeout(timer);const ownEpoch=++epoch;publish({generation:ownEpoch,graphRevision:getContext().revision,error:null,stage:{phase:'pending',nodeId:state.nodeId,revision:getContext().revision}});void cancelOwned().catch(()=>{});timer=setTimeout(()=>void evaluate(ownEpoch),debounceMs);}
  const controller={
    snapshot:()=>clone(state),
    canPresent(identity){
      if(!matchesDesired(identity))return false;
      const context=getContext();
      return context.projectId===projectId&&!context.switching&&identity.revision===context.revision&&
        (!identity.sceneHash||pcgGraphSignature(getGraph())===signature);
    },
    // The transient offset is never part of the task or Agent snapshot.
    displayTranslation(){
      const context=getContext();
      if(disposed||!state.open||!state.autoRun||context.projectId!==projectId||context.switching||context.readOnly||state.error||
        !pendingTranslation||!state.displayed||state.displayed.generation===epoch||
        !['pending','preflight','submitting','queued','running','succeeded'].includes(state.stage?.phase))return null;
      return pendingTranslation;
    },
    open({publishedPreview=false}={}){
      current(false);publish({open:true},true);void controller.restore({publishedPreview});return controller.snapshot();
    },
    close(){current(false);restoreScene=null;clearTimeout(timer);expectedRunId=null;submittedGraph=null;displayedBasis=null;pendingTranslation=null;epoch++;publish({open:false,generation:epoch,displayed:null,stage:null,...(state.desired?.sceneHash?{desired:null}:{})},true);void cancelOwned().catch(()=>{});return controller.snapshot();},
    bind(nodeId,autoRun=true){
      current();restoreScene=null;pcgNodeDescriptor(getNode(nodeId));clearTimeout(timer);
      expectedRunId=null;submittedGraph=null;displayedBasis=null;pendingTranslation=null;epoch++;
      autoRun=autoRun&&!invertedTerrainSources(pcgGraphSignature(getGraph()),nodeId).length;
      void cancelOwned().catch(()=>{});
      publish({nodeId,autoRun,error:null,generation:epoch,stage:null,selection:null,selectionMissing:false,
        ...(state.desired?.sceneHash?{desired:null}:{})},true);
      if(autoRun)schedule();else sync();
      return controller.snapshot();
    },
    pauseAutoRun(){
      if(disposed||!state.autoRun)return;
      clearTimeout(timer);expectedRunId=null;submittedGraph=null;pendingTranslation=null;
      publish({autoRun:false,generation:++epoch},true);
    },
    selectPart(instanceName){
      if(disposed||!state.open)return;
      const process=state.displayed?.generation===state.generation?state.displayed.process:null;
      const part=instanceName&&process?.parts.find(item=>item.instanceName===instanceName);
      if(instanceName&&!part)return;
      const selection=part?partSelection(process,part):null;
      if(JSON.stringify(selection)===JSON.stringify(state.selection)&&!state.selectionMissing)return;
      publish({selection,selectionMissing:false},true);
    },
    async openScene({revision, sceneHash, recoveryPreview=false}, fetchScene){
      if(current(false).revision!==revision)throw pcgError('REVISION_CONFLICT','Read the current saved revision.');
      const before=pcgGraphSignature(getGraph()), start=epoch, request=++sceneRequest;
      const result=await fetchScene();
      if(request!==sceneRequest||start!==epoch||current(false).revision!==revision||pcgGraphSignature(getGraph())!==before)
        throw pcgError('REVISION_CONFLICT','Scene open was superseded by a graph or preview change.');
      const {model}=result;
      if((result.sceneHash!==sceneHash&&!(recoveryPreview&&result.recoveredFromSceneHash===sceneHash))
        ||model?.sceneHash!==result.sceneHash||model.projectId!==projectId||model.graphRevision!==revision
        ||Boolean(model.recovery)!==Boolean(result.recovery)|| (result.recovery&&!recoveryPreview))
        throw pcgError('ASSET_IDENTITY_MISMATCH','Verified scene identity differs from the request.');
      pcgNodeDescriptor(getNode(model.nodeId));
      clearTimeout(timer);expectedRunId=null;submittedGraph=null;displayedBasis=null;pendingTranslation=null;
      const generation=++epoch;
      void cancelOwned().catch(()=>{});
      signature=before;observedRevision=revision;
      restoreScene=(result.process||result.recovery)&&loadScene?result.sceneHash:null;
      publish({open:true,nodeId:model.nodeId,autoRun:false,generation,graphRevision:revision,run:null,error:null,
        desired:{...model,generation,process:result.process??null,legacyReadOnly:result.legacyReadOnly===true,
          ...(result.recovery?.priorProcess?{recoveryProcess:result.recovery.priorProcess}:{})},
        stage:{phase:result.recovery?'stale':'succeeded',nodeId:model.nodeId,revision}},Boolean(restoreScene));
      return result;
    },
    layout(layout){current(false);for(const [k,v] of Object.entries(layout))if(!['x','y','width','height'].includes(k)||!Number.isFinite(v)||Math.abs(v)>100000)throw pcgError('INVALID_CONTRACT','Invalid viewport layout.');publish({layout:{...state.layout,...layout}},true);return controller.snapshot();},
    observeGraph(){
      if(disposed)return;
      const next=pcgGraphSignature(getGraph()),revision=getContext().revision,changed=next!==signature;
      if(!changed&&revision===observedRevision)return;
      const inverted=state.nodeId ? invertedTerrainSources(next,state.nodeId) : [];
      const inversionChanged=Boolean(changed&&state.nodeId&&
        JSON.stringify(inverted)!==JSON.stringify(invertedTerrainSources(signature,state.nodeId)));
      const pauseForInversion=state.autoRun&&(inversionChanged||inverted.length>0);
      signature=next;observedRevision=revision;
      // The old GLB can stay visible, but its saved scene belongs to the previous recipe.
      if(inversionChanged)restoreScene=null;
      if(changed&&displayedBasis){
        const edit=translationBasis(next,state.nodeId);
        pendingTranslation=null;
        if(edit?.rest===displayedBasis.rest){
          const delta=edit.translation.map((value,index)=>value-displayedBasis.translation[index]);
          if(delta.some(value=>value!==0))pendingTranslation=delta;
        }else displayedBasis=null;
      }
      if(!changed&&savingEpoch===epoch)return;
      // A bind can arm a timer before the viewport opens. Consume inversion edits even while closed.
      if(!state.nodeId||(!state.open&&!pauseForInversion&&!inversionChanged))return;
      if(state.open&&state.autoRun&&!pauseForInversion){
        // The save of an already observed edit updates identity without
        // resetting the pause measured from the latest graph edit.
        if(!changed&&state.stage?.phase==='pending')publish({graphRevision:revision,stage:{...state.stage,revision}});
        else schedule();
      }else{
        clearTimeout(timer);epoch++;
        publish({...(pauseForInversion?{autoRun:false}:{}),
          ...(inversionChanged&&state.desired?.sceneHash?{desired:null}:{}),
          generation:epoch,graphRevision:revision,stage:{phase:'stale',nodeId:state.nodeId,revision}},
          pauseForInversion||inversionChanged);
        void cancelOwned().catch(()=>{});
      }
    },
    sync,
    async restore({publishedPreview=false}={}){
      if(disposed)return;
      try{
        if(loadScene&&!state.desired){
          const args={projectId,revision:getContext().revision,recoveryPreview:true};
          if(state.open&&restoreScene){
            args.sceneHash=restoreScene;
            await controller.openScene(args,()=>loadScene(args));return;
          }
          if(getGraph().nodes.some(isPcgNode)){
            const start=epoch, result=await loadScene(publishedPreview?{...args,publishedPreview:true}:args);
            if(disposed||start!==epoch||state.desired)return;
            if(result.recovery||(publishedPreview&&result.sceneHash)){
              await controller.openScene({...args,sceneHash:result.sceneHash},()=>Promise.resolve(result));return;
            }
          }
        }
        if(!state.open||!state.nodeId||getContext().readOnly)return;
        await runtime.listTasks({projectId,nodeId:state.nodeId});sync();
      }catch(error){if(!disposed)publish({error:{code:error.code||'RESTORE_FAILED',message:error.message,phase:'restore',nodeId:state.nodeId}});}
    },
    rendered(report){
      if(disposed)return;
      if(report.status==='disposed'){publish({displayed:null,metrics:report.metrics,resources:report.resources});return;}
      if(report.status==='context-lost' && report.identity?.projectId===projectId){publish({displayed:null,error:{code:'CONTEXT_LOST',message:'3D context lost; restoring the selected managed model.',phase:'render',nodeId:state.nodeId},metrics:report.metrics,resources:report.resources});return;}
      if(!matchesDesired(report.identity))return;
      if(report.error){publish({error:{...report.error,phase:'render',nodeId:state.nodeId},metrics:report.metrics,resources:report.resources});return;}
      if(report.rendered===false)return;
      if(state.displayed?.artifactId===state.desired.artifactId&&state.displayed?.generation===state.desired.generation&&JSON.stringify(state.resources)===JSON.stringify(report.resources))return;
      displayedBasis=submittedGraph&&submittedGraph.runId===report.identity.runId&&submittedGraph.signature===signature
        ?translationBasis(signature,state.nodeId):null;
      pendingTranslation=null;
      const process=state.desired.process||state.desired.recoveryProcess;
      const recoveryPart=state.desired.recoveryProcess?.parts.find(part=>part.nodeId===state.desired.nodeId);
      const previous=state.selection||(recoveryPart?partSelection(process,recoveryPart):null);
      const selection=pcgSelectedPart(process,previous)?previous:null;
      const selectionMissing=Boolean(previous&&!selection&&state.desired.sceneHash&&
        (!process||process.sceneId===previous.sceneId));
      publish({displayed:clone(state.desired),metrics:report.metrics,resources:report.resources,selection,selectionMissing,
        ...(state.error?.code==='CONTEXT_LOST'?{error:null}:{})},Boolean(restoreScene)||Boolean(state.selection));
    },
    dispose(){if(disposed)return;clearTimeout(timer);void cancelOwned().catch(()=>{});disposed=true;epoch++;},
  };
  return controller;
}
