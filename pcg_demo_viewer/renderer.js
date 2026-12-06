import { pickScenePart } from './pick.js';
/** Local read-only WebGL2 viewer. No assets, shaders, or materials are fetched. */
import { parseGlb, fail, identity4, multiply4 } from './glb.js';

const VERTEX=`#version 300 es
precision highp float;
layout(location=0) in vec3 aPosition;
layout(location=1) in vec3 aNormal;
layout(location=2) in mat4 aModel;
layout(location=6) in mat3 aNormalMatrix;
uniform mat4 uViewProjection;
uniform vec3 uDisplayTranslation;
uniform mat3 uTurnNormal;
uniform float uSelectedInstance;
out vec3 vNormal;
flat out float vSelected;
void main(){
  vec4 position=aModel*vec4(aPosition,1.0);
  gl_Position=uViewProjection*vec4(position.xyz+uDisplayTranslation,position.w);
  vNormal=uTurnNormal*aNormalMatrix*aNormal;
  vSelected=abs(float(gl_InstanceID)-uSelectedInstance)<0.5?1.0:0.0;
  gl_PointSize=5.0;
}`;
const FRAGMENT=`#version 300 es
precision highp float;
in vec3 vNormal;
flat in float vSelected;
uniform float uPoints;
out vec4 outColor;
void main(){
  if(uPoints>0.5 && length(gl_PointCoord-vec2(0.5))>0.5) discard;
  vec3 n=normalize(vNormal);
  float light=0.30+0.62*max(dot(n,normalize(vec3(-0.4,0.8,0.65))),0.0)+0.08*abs(n.z);
  vec3 base=mix(vec3(0.34,0.66,0.74),vec3(0.45,0.85,0.81),uPoints);
  base=mix(base,vec3(1.0,0.68,0.24),vSelected);
  outColor=vec4(base*light,1.0);
}`;
const EMPTY={meshCount:0,instanceCount:0,primitiveCount:0,drawCalls:0,triangleCount:0,pointCount:0,vertexCount:0,gpuBytes:0};
function clone(value) { return value===null?null:JSON.parse(JSON.stringify(value)); }
function validateIdentity(value,depth=0) {
  check(depth<=8,'Identity nesting exceeds budget.','INVALID_IDENTITY');
  if(value===null||typeof value==='boolean')return;
  if(typeof value==='number'){check(Number.isFinite(value),'Identity must be finite JSON.','INVALID_IDENTITY');return;}
  if(typeof value==='string'){check(value.length<=1024,'Identity string exceeds budget.','INVALID_IDENTITY');return;}
  check(typeof value==='object' && (Array.isArray(value)||Object.getPrototypeOf(value)===Object.prototype||Object.getPrototypeOf(value)===null),'Identity must be plain JSON.','INVALID_IDENTITY');
  const values=Object.values(value);check(values.length<=64,'Identity item count exceeds budget.','INVALID_IDENTITY');
  for(const key of Object.keys(value))check(key.length<=64,'Identity key exceeds budget.','INVALID_IDENTITY');
  values.forEach(v=>validateIdentity(v,depth+1));
}
function errorValue(error) { return {code:error.code??'RENDER_ERROR',message:String(error.message??error).slice(0,240)}; }
function check(test,message,code='GPU_UPLOAD_FAILED') { if(!test)fail(code,message); }
function perspective(fov,aspect,near,far) {
  const f=1/Math.tan(fov/2),m=new Float64Array(16);m[0]=f/aspect;m[5]=f;m[10]=(far+near)/(near-far);m[11]=-1;m[14]=2*far*near/(near-far);return m;
}
function lookAt(eye) {
  const length=Math.hypot(...eye),z=eye.map(v=>v/length);
  let x=[z[2],0,-z[0]],l=Math.hypot(...x);x=x.map(v=>v/l);
  const y=[z[1]*x[2]-z[2]*x[1],z[2]*x[0]-z[0]*x[2],z[0]*x[1]-z[1]*x[0]];
  return new Float64Array([x[0],y[0],z[0],0,x[1],y[1],z[1],0,x[2],y[2],z[2],0,0,0,-length,1]);
}
function rotationY(angle) {
  const m=identity4(),c=Math.cos(angle),s=Math.sin(angle);m[0]=c;m[2]=-s;m[8]=s;m[10]=c;return m;
}
function compileProgram(gl) {
  const shaders=[],program=gl.createProgram();
  try {
    check(program,'Cannot allocate shader program.');
    for(const [type,source] of [[gl.VERTEX_SHADER,VERTEX],[gl.FRAGMENT_SHADER,FRAGMENT]]) {
      const shader=gl.createShader(type);check(shader,'Cannot allocate shader.');shaders.push(shader);
      gl.shaderSource(shader,source);gl.compileShader(shader);
      check(gl.getShaderParameter(shader,gl.COMPILE_STATUS),`Shader compilation failed: ${String(gl.getShaderInfoLog(shader)).slice(0,180)}`,'WEBGL_UNAVAILABLE');gl.attachShader(program,shader);
    }
    gl.linkProgram(program);check(gl.getProgramParameter(program,gl.LINK_STATUS),`Shader link failed: ${String(gl.getProgramInfoLog(program)).slice(0,180)}`,'WEBGL_UNAVAILABLE');
    return {program,viewProjection:gl.getUniformLocation(program,'uViewProjection'),displayTranslation:gl.getUniformLocation(program,'uDisplayTranslation'),turnNormal:gl.getUniformLocation(program,'uTurnNormal'),points:gl.getUniformLocation(program,'uPoints'),selectedInstance:gl.getUniformLocation(program,'uSelectedInstance')};
  } catch(error) { if(program)gl.deleteProgram(program);throw error; }
  finally {for(const shader of shaders)gl.deleteShader(shader);}
}
function sameArray(a,b) {
  return a===null||b===null?a===b:a.length===b.length&&a.every((v,i)=>v===b[i]);
}
function compatible(old,cpu,kind) {
  check(old,'A delta requires a displayed base.','DELTA_MISMATCH');
  const previous=old.cpu;
  check(previous.meshes.length===cpu.meshes.length&&previous.instances.length===cpu.instances.length,'Delta topology changed.','DELTA_MISMATCH');
  previous.instances.forEach((a,i)=>{
    const b=cpu.instances[i];
    check(a.mesh===b.mesh&&a.name===b.name,'Delta instance identity changed.','DELTA_MISMATCH');
    if(kind==='mesh-delta')check(sameArray(a.worldMatrix,b.worldMatrix),'Mesh delta changed instance transforms.','DELTA_MISMATCH');
  });
  previous.meshes.forEach((mesh,i)=>{
    check(mesh.primitives.length===cpu.meshes[i].primitives.length,'Delta primitive count changed.','DELTA_MISMATCH');
    mesh.primitives.forEach((a,j)=>{
      const b=cpu.meshes[i].primitives[j];
      check(a.mode===b.mode&&a.vertexCount===b.vertexCount&&!!a.normals===!!b.normals&&sameArray(a.indices,b.indices)&&sameArray(a.uvs,b.uvs),'Delta topology or UVs changed.','DELTA_MISMATCH');
      if(kind==='instance-delta')check(sameArray(a.positions,b.positions)&&sameArray(a.normals,b.normals),'Instance delta changed prototype geometry.','DELTA_MISMATCH');
    });
  });
}
function release(gl,scene,resources) {
  if(!scene)return;
  for(const vao of scene.vaos){gl.deleteVertexArray(vao);resources.vaoDeletions++;resources.liveVaos--;}
  for(const resource of scene.buffers)if(--resource.refs===0){
    gl.deleteBuffer(resource.buffer);resources.bufferDeletions++;resources.deletedBytes+=resource.bytes;resources.liveBuffers--;resources.liveBytes-=resource.bytes;
  }
  scene.vaos.length=0;scene.buffers.length=0;
}
function upload(gl,cpu,resources,old=null,kind='snapshot') {
  const scene={cpu,buffers:[],vaos:[],draws:[],geometry:new Map(),bounds:cpu.bounds,metrics:{...cpu.metrics},center:cpu.bounds.min.map((v,i)=>(v+cpu.bounds.max[i])/2)};
  scene.radius=Math.hypot(...cpu.bounds.max.map((v,i)=>(v-cpu.bounds.min[i])/2));if(scene.radius<1e-12)scene.radius=1;
  const groups=new Map();
  for(const instance of cpu.instances) {
    if(!groups.has(instance.mesh))groups.set(instance.mesh,[]);
    groups.get(instance.mesh).push(instance);
  }
  let actualBytes=0;
  function buffer(target,data,reuse=null) {
    if(reuse){
      reuse.refs++;scene.buffers.push(reuse);actualBytes+=reuse.bytes;
      resources.reusedBuffers++;resources.reusedBytes+=reuse.bytes;gl.bindBuffer(target,reuse.buffer);return reuse;
    }
    const b=gl.createBuffer();check(b,'GPU buffer allocation failed.');
    const resource={buffer:b,bytes:data.byteLength,refs:1};scene.buffers.push(resource);
    resources.bufferAllocations++;resources.allocatedBytes+=resource.bytes;resources.liveBuffers++;resources.liveBytes+=resource.bytes;
    gl.bindBuffer(target,b);gl.bufferData(target,data,gl.STATIC_DRAW);actualBytes+=data.byteLength;return resource;
  }
  try {
    check(!gl.isContextLost(),'WebGL context is lost.','CONTEXT_LOST');
    for(let i=0;i<16 && gl.getError()!==gl.NO_ERROR;i++) { /* Discard errors from an earlier frame. */ }
    for(const [meshIndex,instances] of groups) {
      const models=new Float32Array(instances.length*16),normals=new Float32Array(instances.length*9);
      instances.forEach((instance,index)=>{
        const m=new Float32Array(instance.worldMatrix);
        for(let c=0;c<3;c++)for(let r=0;r<3;r++)m[c*4+r]=instance.worldMatrix[c*4+r]/scene.radius;
        for(let r=0;r<3;r++)m[12+r]=(instance.worldMatrix[12+r]-scene.center[r])/scene.radius;
        models.set(m,index*16);normals.set(instance.normalMatrix,index*9);
      });
      const modelBuffer=buffer(gl.ARRAY_BUFFER,models),normalBuffer=buffer(gl.ARRAY_BUFFER,normals);
      const geometry=[];scene.geometry.set(meshIndex,geometry);
      cpu.meshes[meshIndex].primitives.forEach((primitive,index)=>{
        const prior=old?.geometry.get(meshIndex)?.[index];
        const vao=gl.createVertexArray();check(vao,'GPU vertex array allocation failed.');scene.vaos.push(vao);resources.vaoAllocations++;resources.liveVaos++;gl.bindVertexArray(vao);
        const positions=buffer(gl.ARRAY_BUFFER,primitive.positions,kind==='instance-delta'?prior?.positions:null);gl.enableVertexAttribArray(0);gl.vertexAttribPointer(0,3,gl.FLOAT,false,0,0);
        let normal=null;
        if(primitive.normals) {normal=buffer(gl.ARRAY_BUFFER,primitive.normals,kind==='instance-delta'?prior?.normals:null);gl.enableVertexAttribArray(1);gl.vertexAttribPointer(1,3,gl.FLOAT,false,0,0);}
        else {gl.disableVertexAttribArray(1);gl.vertexAttrib3f(1,0,1,0);}
        gl.bindBuffer(gl.ARRAY_BUFFER,modelBuffer.buffer);
        for(let c=0;c<4;c++){const location=2+c;gl.enableVertexAttribArray(location);gl.vertexAttribPointer(location,4,gl.FLOAT,false,64,c*16);gl.vertexAttribDivisor(location,1);}
        gl.bindBuffer(gl.ARRAY_BUFFER,normalBuffer.buffer);
        for(let c=0;c<3;c++){const location=6+c;gl.enableVertexAttribArray(location);gl.vertexAttribPointer(location,3,gl.FLOAT,false,36,c*12);gl.vertexAttribDivisor(location,1);}
        const indices=primitive.indices?buffer(gl.ELEMENT_ARRAY_BUFFER,primitive.indices,kind!=='snapshot'?prior?.indices:null):null;
        geometry.push({positions,normals:normal,indices});
        scene.draws.push({vao,mode:primitive.mode===4?gl.TRIANGLES:gl.POINTS,indexed:!!primitive.indices,count:primitive.indices?.length??primitive.vertexCount,instances});
      });
    }
    gl.bindVertexArray(null);gl.bindBuffer(gl.ARRAY_BUFFER,null);
    check(!gl.isContextLost(),'WebGL context was lost during upload.','CONTEXT_LOST');
    check(gl.getError()===gl.NO_ERROR,'GPU rejected geometry upload.');
    scene.metrics.gpuBytes=actualBytes;return scene;
  } catch(error) { release(gl,scene,resources);throw error; }
}

const DEFAULT_ELEVATION=Math.asin(.32);
const clamp=(value,min,max)=>Math.min(max,Math.max(min,value));

export function createViewer(canvas,{onFrame,manualOrbit=false}={}) {
  check(canvas && typeof canvas.getContext==='function','A canvas is required.','WEBGL_UNAVAILABLE');
  const gl=canvas.getContext('webgl2',{alpha:false,antialias:true,preserveDrawingBuffer:true,powerPreference:'low-power'});
  check(gl,'WebGL2 is unavailable.','WEBGL_UNAVAILABLE');
  const doc=canvas.ownerDocument??globalThis.document;
  const win=doc?.defaultView??globalThis;
  const request=win.requestAnimationFrame?.bind(win),cancel=win.cancelAnimationFrame?.bind(win);
  check(request&&cancel,'Animation frame support is unavailable.','WEBGL_UNAVAILABLE');
  let program=compileProgram(gl),scene=null,disposed=false,contextLost=false,epoch=0,raf=null,lastTime=null;
  let selectedPart=null;
  const resources={bufferAllocations:0,bufferDeletions:0,allocatedBytes:0,deletedBytes:0,liveBuffers:0,liveBytes:0,reusedBuffers:0,reusedBytes:0,vaoAllocations:0,vaoDeletions:0,liveVaos:0};
  const state={updateKind:null,status:'ready',loadedIdentity:null,frameCount:0,sceneFrameCount:0,yaw:0,angle:0,rotating:!manualOrbit,visible:!doc?.hidden,cameraFramed:false,camera:null,bounds:null,error:null,contextLost:false,metrics:{...EMPTY}};
  const orbit={elevation:DEFAULT_ELEVATION,distance:null,panX:0,panY:0};
  const noTranslation=new Float32Array(3);
  let pointer=null,displayTranslation=null;
  function getState(){return {...clone(state),...state.metrics,resources:{...resources}};}
  function notify(){if(typeof onFrame==='function'){try{onFrame(getState());}catch{/* Caller callbacks cannot corrupt viewer state. */}}}
  function stop(){if(raf!==null){cancel(raf);raf=null;}lastTime=null;}
  function visible(){return !disposed&&!contextLost&&!doc?.hidden;}
  function camera() {
    const dpr=Math.max(1,Math.min(2,Number(win.devicePixelRatio)||1));
    const rawWidth=Math.max(1,Math.round((canvas.clientWidth||640)*dpr)),rawHeight=Math.max(1,Math.round((canvas.clientHeight||480)*dpr));
    const resolutionScale=Math.min(1,2048/Math.max(rawWidth,rawHeight));
    const width=Math.max(1,Math.round(rawWidth*resolutionScale)),height=Math.max(1,Math.round(rawHeight*resolutionScale));
    if(canvas.width!==width)canvas.width=width;if(canvas.height!==height)canvas.height=height;
    const aspect=width/height,fov=Math.PI/4,minFov=Math.min(fov,2*Math.atan(Math.tan(fov/2)*aspect));
    const distance=manualOrbit && orbit.distance!==null?orbit.distance:1.15/Math.sin(minFov/2);
    const azimuth=manualOrbit?state.yaw:0,elevation=manualOrbit?orbit.elevation:DEFAULT_ELEVATION;
    const horizontal=distance*Math.cos(elevation);
    const eye=[horizontal*Math.sin(azimuth),distance*Math.sin(elevation),horizontal*Math.cos(azimuth)];
    const near=Math.max(.01,distance-1.5),far=distance+2;
    const projection=perspective(fov,aspect,near,far),view=lookAt(eye);
    const center=[...scene.center];
    if(manualOrbit) {
      view[12]=orbit.panX;
      view[13]=orbit.panY;
      for(let i=0;i<3;i++)center[i]-=(view[4*i]*orbit.panX+view[4*i+1]*orbit.panY)*scene.radius;
    }
    return {matrix:multiply4(projection,view),normalMatrix:view,width,height,public:{center,radius:scene.radius,distance:distance*scene.radius,near:near*scene.radius,far:far*scene.radius,fovDegrees:45,aspect,eye:eye.map((v,i)=>center[i]+v*scene.radius)}};
  }
  function draw() {
    if(!scene||!visible()||!program)return false;
    check(!gl.isContextLost(),'WebGL context is lost.','CONTEXT_LOST');
    const frame=camera(),normal=manualOrbit?frame.normalMatrix:rotationY(state.yaw);
    const viewProjection=manualOrbit?frame.matrix:multiply4(frame.matrix,normal);
    gl.viewport(0,0,frame.width,frame.height);gl.clearColor(.035,.055,.075,1);gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.DEPTH_TEST);gl.depthFunc(gl.LEQUAL);gl.disable(gl.CULL_FACE);gl.disable(gl.BLEND);gl.useProgram(program.program);
    gl.uniformMatrix4fv(program.viewProjection,false,new Float32Array(viewProjection));
    gl.uniform3fv(program.displayTranslation,displayTranslation?.scene===scene?displayTranslation.offset:noTranslation);
    gl.uniformMatrix3fv(program.turnNormal,false,new Float32Array([normal[0],normal[1],normal[2],normal[4],normal[5],normal[6],normal[8],normal[9],normal[10]]));
    for(const item of scene.draws) {
      gl.bindVertexArray(item.vao);gl.uniform1f(program.points,item.mode===gl.POINTS?1:0);
      const selected=selectedPart?.scene===scene?item.instances.indexOf(selectedPart.instance):-1;
      gl.uniform1f(program.selectedInstance,selected);
      if(item.indexed)gl.drawElementsInstanced(item.mode,item.count,gl.UNSIGNED_INT,0,item.instances.length);
      else gl.drawArraysInstanced(item.mode,0,item.count,item.instances.length);
    }
    gl.bindVertexArray(null);check(gl.getError()===gl.NO_ERROR,'GPU draw failed.','GPU_DRAW_FAILED');
    state.frameCount++;state.sceneFrameCount++;state.cameraFramed=true;state.camera=frame.public;state.angle=state.yaw;
    state.status='displaying';return true;
  }
  function schedule(){if(raf===null && scene && visible() && state.rotating)raf=request(tick);}
  function tick(time) {
    raf=null;if(!visible()||!scene)return;
    try{
      // Bound turntable work; model/resize refreshes still draw immediately.
      if(lastTime===null||time-lastTime>=50){
        if(lastTime!==null)state.yaw=(state.yaw+Math.min(.1,Math.max(0,(time-lastTime)/1000))*.35)%(Math.PI*2);
        lastTime=time;draw();notify();
      }
      schedule();
    }catch(error){state.error=errorValue(error);state.status='error';stop();notify();}
  }
  function refresh(){if(!visible())return;try{draw();notify();schedule();}catch(error){state.error=errorValue(error);state.status='error';stop();notify();}}
  function setDisplayTranslation(delta, identity) {
    if(!manualOrbit||!scene||disposed||contextLost)return false;
    // Use the uploaded scene's units and keep temporary movement within its framing.
    const offset=delta&&JSON.stringify(identity)===JSON.stringify(state.loadedIdentity)
      ?delta.map(value=>value/scene.radius):null;
    const distance=offset?Math.hypot(...offset):0;
    const next=distance>0&&distance<=.65?new Float32Array(offset):null;
    if(sameArray(displayTranslation?.offset??null,next))return next!==null;
    displayTranslation=next?{scene,offset:next}:null;
    refresh();
    return next!==null&&state.status!=='error';
  }
  function captureDistance(){
    if(orbit.distance===null)orbit.distance=state.camera.distance/scene.radius;
  }
  function pointerDown(event){
    if(!scene||!visible()||!state.camera||pointer||event.isPrimary===false||![0,1].includes(event.button))return;
    event.preventDefault();event.stopPropagation();
    canvas.focus?.({preventScroll:true});
    pointer={id:event.pointerId,x:event.clientX,y:event.clientY,pan:event.button===1||event.shiftKey};
    canvas.setPointerCapture?.(event.pointerId);
  }
  function pointerMove(event){
    if(pointer?.id!==event.pointerId||!scene||!visible()||!state.camera)return;
    event.preventDefault();event.stopPropagation();
    const dx=event.clientX-pointer.x,dy=event.clientY-pointer.y;
    pointer.x=event.clientX;pointer.y=event.clientY;
    if(!dx&&!dy)return;
    captureDistance();
    if(pointer.pan){
      const units=2*orbit.distance*Math.tan(Math.PI/8)/Math.max(1,canvas.clientHeight||480);
      orbit.panX=clamp(orbit.panX+dx*units,-120,120);
      orbit.panY=clamp(orbit.panY-dy*units,-120,120);
    }else{
      state.yaw=(state.yaw-dx*.008)%(2*Math.PI);
      orbit.elevation=clamp(orbit.elevation+dy*.008,-Math.PI/2+.02,Math.PI/2-.02);
    }
    refresh();
  }
  function releasePointer(){
    if(!pointer)return;
    const {id}=pointer;pointer=null;
    if(canvas.hasPointerCapture?.(id))canvas.releasePointerCapture(id);
  }
  function finishPointer(event){
    if(pointer?.id!==event.pointerId)return;
    event.stopPropagation();releasePointer();
  }
  function wheel(event){
    event.preventDefault();event.stopPropagation();
    if(!scene||!visible()||!state.camera||!Number.isFinite(event.deltaY)||event.deltaY===0)return;
    captureDistance();
    const pixels=event.deltaY*(event.deltaMode===1?16:event.deltaMode===2?canvas.clientHeight||480:1);
    orbit.distance=clamp(orbit.distance*Math.exp(clamp(pixels,-300,300)*.002),1.15,100);
    refresh();
  }
  function contextMenu(event){event.preventDefault();event.stopPropagation();}
  const cameraListeners={pointerdown:pointerDown,pointermove:pointerMove,pointerup:finishPointer,pointercancel:finishPointer,lostpointercapture:finishPointer,wheel,contextmenu:contextMenu};
  if(manualOrbit)for(const [name,listener] of Object.entries(cameraListeners))canvas.addEventListener(name,listener,{passive:false});
  function resetCamera(){
    if(!manualOrbit||disposed)return;
    releasePointer();
    state.yaw=0;orbit.elevation=DEFAULT_ELEVATION;orbit.distance=null;orbit.panX=0;orbit.panY=0;
    refresh();
  }
  function visibility(){state.visible=!doc?.hidden;stop();if(!state.visible){releasePointer();if(scene)state.status='hidden';notify();}else refresh();}
  function loss(event) {
    event.preventDefault?.();contextLost=true;epoch++;stop();
    releasePointer();
    release(gl,scene,resources);scene=null;displayTranslation=null;selectedPart=null;
    if(program)gl.deleteProgram(program.program);program=null;
    state.status='error';state.contextLost=true;state.error={code:'CONTEXT_LOST',message:'WebGL context lost. Reload a managed asset after context restoration.'};
    state.loadedIdentity=null;state.metrics={...EMPTY};state.cameraFramed=false;state.camera=null;state.bounds=null;notify();
  }
  function restore(){
    if(disposed)return;
    try{program=compileProgram(gl);contextLost=false;state.contextLost=false;state.status='ready';state.error=null;notify();}
    catch(error){state.status='error';state.error=errorValue(error);notify();}
  }
  doc?.addEventListener?.('visibilitychange',visibility);canvas.addEventListener('webglcontextlost',loss);canvas.addEventListener('webglcontextrestored',restore);
  win.addEventListener?.('resize',refresh);
  const observer=typeof win.ResizeObserver==='function'?new win.ResizeObserver(refresh):null;observer?.observe(canvas);
  async function update(buffer,identity,kind='snapshot',signal,canPresent) {
    check(!disposed,'Viewer is disposed.','VIEWER_DISPOSED');check(!contextLost,'WebGL context is lost.','CONTEXT_LOST');
    const ownEpoch=++epoch;let candidate=null;
    const current=()=>ownEpoch===epoch&&!disposed&&!contextLost&&!signal?.aborted;
    // React may not have committed the controller's latest invalidation yet.
    const ensureCurrent=()=>check(current()&&(!canPresent||canPresent()),'A newer load superseded this asset.','STALE_LOAD');
    async function beforePresent(){
      // Canvas requests stay cancellable until their first visible draw.
      while(signal&&doc?.hidden&&current())await new Promise(resolve=>{
        const done=()=>{
          doc.removeEventListener('visibilitychange',onVisibility);
          signal.removeEventListener('abort',done);
          resolve();
        };
        const onVisibility=()=>{if(!doc.hidden)done();};
        doc.addEventListener('visibilitychange',onVisibility);
        signal.addEventListener('abort',done,{once:true});
      });
    }
    try {
      check(['snapshot','mesh-delta','instance-delta'].includes(kind),'Unknown preview update kind.','DELTA_MISMATCH');
      validateIdentity(identity);
      const encoded=JSON.stringify(identity);check(encoded!==undefined&&encoded.length<=4096,'Loaded identity must be bounded JSON.','INVALID_IDENTITY');
      const loadedIdentity=JSON.parse(encoded),cpu=parseGlb(buffer);
      // Yield before allocation and before publication so overlapping loads have a clear latest winner.
      await beforePresent();
      ensureCurrent();
      if(kind!=='snapshot')compatible(scene,cpu,kind);
      candidate=upload(gl,cpu,resources,scene,kind);
      await beforePresent();
      ensureCurrent();
      const old=scene,previous=clone(state);scene=candidate;
      state.updateKind=kind;state.loadedIdentity=loadedIdentity;state.metrics={...candidate.metrics};state.bounds=clone(cpu.bounds);state.sceneFrameCount=0;
      if(!manualOrbit){state.yaw=0;state.angle=0;}
      state.cameraFramed=false;state.camera=null;state.error=null;state.status=doc?.hidden?'hidden':'ready';
      try{
        const rendered=draw();
        check(!signal||rendered,'A visible frame is required before presenting this asset.','STALE_LOAD');
      }catch(error){
        scene=old;Object.assign(state,previous);
        if(old&&visible()){try{draw();}catch{/* Preserve the original upload/draw error. */}}
        throw error;
      }
      candidate=null;displayTranslation=null;selectedPart=null;release(gl,old,resources);stop();notify();schedule();return getState();
    } catch(error) {
      release(gl,candidate,resources);
      if(error.code!=='STALE_LOAD'&&current()) {state.error=errorValue(error);if(!scene)state.status='error';notify();}
      throw error;
    }
  }
  function setRotating(value) {
    check(typeof value==='boolean','Rotating must be boolean.','INVALID_OPTION');if(disposed||manualOrbit)return;
    state.rotating=value;stop();refresh();
  }
  function dispose() {
    if(disposed)return;disposed=true;epoch++;stop();observer?.disconnect();
    if(manualOrbit)for(const [name,listener] of Object.entries(cameraListeners))canvas.removeEventListener(name,listener);
    releasePointer();
    doc?.removeEventListener?.('visibilitychange',visibility);canvas.removeEventListener('webglcontextlost',loss);canvas.removeEventListener('webglcontextrestored',restore);win.removeEventListener?.('resize',refresh);
    release(gl,scene,resources);scene=null;displayTranslation=null;selectedPart=null;if(program)gl.deleteProgram(program.program);program=null;
    state.status='disposed';state.loadedIdentity=null;state.metrics={...EMPTY};state.cameraFramed=false;state.camera=null;state.bounds=null;notify();
  }
  const load=(buffer,identity,signal,canPresent)=>update(buffer,identity,'snapshot',signal,canPresent);
  function pick(x,y){
    if(!manualOrbit||!scene||disposed||contextLost||!state.cameraFramed||displayTranslation)return null;
    return pickScenePart(scene.cpu,state.camera,x,y);
  }
  function setSelectedPart(name,identity){
    if(!manualOrbit||!scene||disposed||contextLost)return;
    const instance=name&&JSON.stringify(identity)===JSON.stringify(state.loadedIdentity)
      ?scene.cpu.instances.find(value=>value.name===name):null;
    if((selectedPart?.scene===scene?selectedPart.instance:null)===(instance||null))return;
    selectedPart=instance?{scene,instance}:null;
    refresh();
  }
  return {load,update,setRotating,resetCamera,setDisplayTranslation,setSelectedPart,getState,dispose,pick};
}
