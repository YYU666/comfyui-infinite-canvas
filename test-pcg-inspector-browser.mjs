import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {createHash} from 'node:crypto';
import {mkdir,readFile,writeFile,unlink} from 'node:fs/promises';
import path from 'node:path';
import readline from 'node:readline';
import {chromium} from './test-browser.mjs';
import {parseGlb} from './pcg_demo_viewer/glb.js';

const [outputDirectory, python, ...options] = process.argv.slice(2);
const root=process.cwd(),proof=path.resolve(outputDirectory);
const plainModelOverride=options.find(value=>!value.startsWith('--'));
const priorUi=process.argv.includes('--previous-ui');
const keepsSelection=!priorUi&&!process.argv.includes('--unretained-ui');
const portablePrefix='--open-portable-project=';
const portableReceipt=options.find(value=>value.startsWith(portablePrefix))?.slice(portablePrefix.length);
const examplesPrefix='--open-pcg-examples=';
const examples=options.find(value=>value.startsWith(examplesPrefix))?.slice(examplesPrefix.length);
const locateExampleParts=options.includes('--locate-example-parts');
const projects=path.join(proof,'projects');
await mkdir(projects,{recursive:true});
const origin='http://127.0.0.1:49271';
const evidence={requests:[],pageErrors:[],outside:[],steps:[]};
let backend;
function launch({backendRoot=root,projectRoot=projects}={}){
  const child=spawn(python,['-B','-X','utf8','inspector-transport.py',backendRoot,proof,projectRoot],
    {cwd:backendRoot,stdio:['pipe','pipe','inherit'],windowsHide:true});
  const rows=readline.createInterface({input:child.stdout})[Symbol.asyncIterator]();
  let serial=Promise.resolve();
  return {pid:child.pid,send(request){
    const work=serial.then(async()=>{
      child.stdin.write(JSON.stringify(request)+'\n');
      const row=await rows.next();
      assert(!row.done,'Python fixture unexpectedly closed');
      const message=JSON.parse(row.value);
      if(message.error)throw Error(message.error);
      return message.ok;
    });
    serial=work.catch(()=>{});return work;
  },async close(){
    if(child.exitCode!==null)return;
    const exit=once(child,'exit');child.stdin.end();assert.equal((await exit)[0],0);
  }};
}
const rec=(name,data={})=>{evidence.steps.push({name,...data});console.log(name);};
const browser=await chromium.launch({headless:true,args:['--disable-gpu','--use-angle=swiftshader',
  '--enable-unsafe-swiftshader','--disable-background-networking','--disable-sync']});
let context;
let blockedSave=false, blockedPackaging=false, readonlyOpen=false;
async function createContext(storageState){
  const ctx=await browser.newContext({storageState,viewport:{width:1615,height:1050},serviceWorkers:'block'});
  await ctx.addInitScript(()=>{
    window.fixtureTools=new Map();
    Object.defineProperty(document,'modelContext',{value:{registerTool(tool){fixtureTools.set(tool.name,tool);}}});
    window.EventSource=class{addEventListener(){}close(){}};
  });
  await ctx.route('**/*',async route=>{
    const request=route.request(),url=new URL(request.url()),method=request.method();
    if(url.origin!==origin){evidence.outside.push(url.origin);return route.abort();}
    const pathname=url.pathname;
    if (readonlyOpen && method === 'POST' && pathname === '/api/projects/open' && !request.postDataJSON().readOnly) {
      return route.fulfill({status:423,json:{code:'LOCKED',message:'Fixture represents an existing write owner.'}});
    }
    if(pathname.startsWith('/api/projects')||pathname.startsWith('/api/pcg')){
      const save=method==='PUT'&&/^\/api\/projects\/[^/]+$/.test(pathname);
      if(blockedSave&&save){
        blockedSave=false;
        evidence.requests.push({method,path:pathname,status:500,injected:true});
        return route.fulfill({status:500,json:{ok:false,error:{code:'FIXTURE_IO',message:'隔离测试：暂时无法写入'}}});
      }
      const failPublish=blockedPackaging&&pathname==='/api/pcg/scene-recover';
      if(failPublish)blockedPackaging=false;
      const payload=method==='POST'&&pathname==='/api/projects/import'&&request.headers()['content-type']==='application/zip'
        ? {bodyBase64:request.postDataBuffer().toString('base64'),contentType:'application/zip'} : {body:request.postData()||''};
      const reply=await backend.send({path:pathname+url.search,method,...payload,ifMatch:request.headers()['if-match'],failPublish});
      const trace = pathname==='/api/pcg/wait' && reply.json?.task?.result?.report;
      evidence.requests.push({method,path:pathname,status:reply.status,...(failPublish?{failPublish:true}:{}),
        ...(reply.json?.sceneHash?{sceneHash:reply.json.sceneHash}:{}),
        ...(trace?{pcgTrace:{computed:trace.computedNodes,cached:trace.cacheHits}}:{})});
      if(reply.file){
        try{await route.fulfill({status:reply.status,headers:reply.headers,contentType:reply.headers['Content-Type'],path:reply.file});}
        finally{await unlink(reply.file);}
      }else await route.fulfill({status:reply.status,json:reply.json});
      return;
    }
    if(pathname==='/api/health')return route.fulfill({json:{ok:true,runtimeMode:'unified-native',comfy:{enabled:false,running:false}}});
    if(pathname==='/api/settings')return route.fulfill({json:{notifications:false,checkUpdatesOnLaunch:false}});
    if(pathname.startsWith('/api/'))return route.fulfill({json:{}});
    if(pathname==='/favicon.ico')return route.fulfill({status:204});
    const filename=pathname==='/'?'index.html':pathname.slice(1);
    return route.fulfill({path:path.join(root,'dist',filename)});
  });
  return ctx;
}
async function openProject(page,actions,projectName='PCG 工序检查器'){
  page.setDefaultTimeout(9500);
  page.on('pageerror',error=>evidence.pageErrors.push(error.message));
  await page.goto(origin);
  await page.locator('.project-entry').filter({hasText:projectName}).dblclick({timeout:8000});
  actions?.push('双击打开项目');
  await page.waitForFunction(()=>fixtureTools.has('canvas_pcg_scene_open'));
}
async function call(page,tool,args){
  const answer=await page.evaluate(async ({tool,args})=>JSON.parse(await fixtureTools.get(tool).execute(args)),{tool,args});
  assert.equal(answer.ok,true,JSON.stringify(answer));return answer;
}
const panel=page=>page.locator('[data-pcg-viewport-panel]');
const inspector=page=>page.getByRole('complementary',{name:'工序检查器'});
async function modelReady(page){
  await panel(page).filter({hasText:'已恢复磁盘几何包'}).waitFor({timeout:16000});
  await inspector(page).waitFor();
}
const surface=page=>page.locator('[data-pcg-viewport-canvas]');
async function pickGeometry(page,geometry,title,actions,point){
  const canvas=surface(page);
  const size=await canvas.boundingBox();
  // The fixture uses the viewer's default camera. Aim at the upper part of
  // this GLB instance's front face, above its crossing rail.
  const target=point??[geometry.center[0],geometry.min[1]+.74*(geometry.max[1]-geometry.min[1]),geometry.max[2]];
  const center=geometry.sceneBounds.min.map((v,i)=>(v+geometry.sceneBounds.max[i])/2);
  const radius=Math.hypot(...geometry.sceneBounds.max.map((v,i)=>v-center[i]));
  const [dx,dy,dz]=target.map((v,i)=>(v-center[i])/radius);
  const tilt=.32,cosine=Math.sqrt(1-tilt*tilt),aspect=size.width/size.height,halfFov=Math.PI/8;
  const half=Math.tan(halfFov),distance=1.15/Math.sin(Math.min(halfFov,Math.atan(half*aspect)));
  const extent=2*half*(distance-tilt*dy-cosine*dz);
  const x=.5+dx/(extent*aspect),y=.5-(cosine*dy-tilt*dz)/extent;
  await canvas.click({position:{x:size.width*x,y:size.height*y}});
  const hit=(await inspector(page).textContent()).includes(title);
  actions?.push(hit?'点击左立柱':'点击未命中左立柱');
  assert.equal(hit,true,JSON.stringify({x,y,geometry}));
  return {x,y};
}
const pickLeft=(page,geometry,actions)=>pickGeometry(page,geometry,'左立柱定位',actions);
async function snapshot(page,name){await page.screenshot({path:path.join(proof,name),animations:'disabled'});}
async function reopen(page,id){const doc=await backend.send({path:'/api/projects/'+id,method:'GET'});return doc.json;}
function shape(doc){return doc.canvas.nodes.map(({id,position,data})=>({id,position,parameters:data.parameters}));}
const count=(endpoint)=>evidence.requests.filter(r=>r.path==='/api/pcg/'+endpoint).length;
const callScene=(endpoint,body)=>backend.send({path:'/api/pcg/'+endpoint,method:'POST',body:JSON.stringify(body)});
const leftNode=page=>page.locator('.react-flow__node[data-id="left-place"]');
const step=page=>inspector(page).locator('[data-pcg-step-node="left-place"]');
async function assertSelectedPart(page,{binding}){
  assert.equal(await surface(page).getAttribute('data-pcg-selected-part'),binding.instanceName);
  assert.equal(await surface(page).getAttribute('data-pcg-selected-source'),binding.nodeId);
}
async function checkResizedProjectViewport(page, geometry, scenario) {
  const before = page.viewportSize();
  assert(before);
  const oldBounds = await surface(page).boundingBox();
  const jobs = count('run');
  for (const viewport of [{width: 980, height: 770}, before]) {
    await page.setViewportSize(viewport);
    await page.waitForFunction(({width, height}) => {
      const r = document.querySelector('[data-pcg-viewport-panel]')?.getBoundingClientRect();
      const host = document.querySelector('[data-pcg-viewport-panel]')?.parentElement?.getBoundingClientRect();
      return r && host && r.left >= host.left - 1 && r.top >= host.top - 1 && r.right <= width
        && r.bottom <= height && r.right <= host.right+1 && r.bottom <= host.bottom+1;
    }, viewport);
    await assertSelectedPart(page, geometry);
    const box = await surface(page).boundingBox();
    assert(box?.width > 80 && box.height > 45);
  }
  const now = await surface(page).boundingBox();
  assert(Math.abs(now.width - oldBounds.width) <= 1);
  assert.equal(count('run'), jobs);
  rec('resize-keeps-drawn-part-identity', { scenario, before, after: { width: 980, height: 770 },
    selected: geometry.binding, originalSurface: oldBounds, restoredSurface: now, submitted: 0 });
}
async function observeGeometry(identity,nodeId='left-place',includePartHashes=false){
  const {json:scene}=await callScene('scene-open',identity);
  const {file}=await backend.send({path:scene.model.url,method:'GET'});
  let glb,sha256;
  try{const raw=await readFile(file);sha256=createHash('sha256').update(raw).digest('hex');glb=parseGlb(Uint8Array.from(raw).buffer);}finally{await unlink(file);}
  const binding=scene.process.parts.find(part=>part.nodeId===nodeId);
  assert.ok(binding);
  const instance=glb.instances.find(part=>part.name===binding.instanceName);
  const min=[Infinity,Infinity,Infinity],max=[-Infinity,-Infinity,-Infinity];
  const transform=instance.worldMatrix;
  for(const {positions} of glb.meshes[instance.mesh].primitives){
    for(let v=0;v<positions.length;v+=3)for(let i=0;i<3;i++){
      const coordinate=transform[i]*positions[v]+transform[i+4]*positions[v+1]
        +transform[i+8]*positions[v+2]+transform[i+12];
      min[i]=Math.min(min[i],coordinate);max[i]=Math.max(max[i],coordinate);
    }
  }
  const stats={};
  if(includePartHashes){
    const selectedMesh=glb.meshes[instance.mesh];
    for(const [axis,property] of [[0,'xPlanes'],[1,'yPlanes']]){
      const planes=new Set();
      for(const primitive of selectedMesh.primitives)for(let i=0;i<primitive.positions.length;i+=3)
        planes.add(Number((transform[axis]*primitive.positions[i]+transform[axis+4]*primitive.positions[i+1]
          +transform[axis+8]*primitive.positions[i+2]+transform[axis+12]).toFixed(6)));
      stats[property]=[...planes].sort((a,b)=>a-b);
    }
    stats.faces=selectedMesh.primitives.reduce((sum,p)=>sum+p.triangleCount,0);
    stats.stablePartHashes=Object.fromEntries(glb.instances.filter(part=>part!==instance).map(part=>{
      const digest=createHash('sha256');
      digest.update(JSON.stringify(part.worldMatrix));
      for(const primitive of glb.meshes[part.mesh].primitives){
        for(const data of [primitive.positions,primitive.indices,primitive.normals,primitive.uvs]){
          if(data)digest.update(Buffer.from(data.buffer,data.byteOffset,data.byteLength));
        }
      }
      return [part.name,digest.digest('hex')];
    }));
  }
  return {binding,min,max,center:min.map((v,i)=>(v+max[i])/2),sceneBounds:glb.bounds,sha256,...stats};
}
async function coldOpen(page,{forgetViewport=false,actions,projectName='PCG 工序检查器'}={}){
  await page.getByTitle('返回项目启动器',{exact:true}).click();
  actions?.push('返回项目启动器');
  await page.locator('.project-entry').filter({hasText:projectName}).waitFor();
  const session=await context.storageState();
  if(forgetViewport)for(const origin of session.origins){
    origin.localStorage=origin.localStorage.filter(entry=>!entry.name.startsWith('refmuse.pcg.viewport.v1:'));
  }
  await context.close();context=null;
  const oldPid=backend.pid;await backend.close();backend=launch();
  context=await createContext(session);
  page=await context.newPage();await openProject(page,actions,projectName);
  assert.notEqual(backend.pid,oldPid);
  return {page,oldPid};
}
function colorSamples(page){
  return surface(page).evaluate(canvas=>{
    const gl=canvas.getContext('webgl2'),{width,height}=canvas;
    const pixels=new Uint8Array(width*height*4);
    gl.readPixels(0,0,width,height,gl.RGBA,gl.UNSIGNED_BYTE,pixels);
    let left=0,right=0,rightSignature=2166136261;
    for(let y=0;y<height;y+=4)for(let x=0;x<width;x+=4){
      const i=(y*width+x)*4,[r,g,b]=pixels.subarray(i,i+3);
      if(r>65&&r>g*1.32&&g>b*1.6){if(x<width/2)left++;else right++;}
      if(x>=width/2) rightSignature=Math.imul(rightSignature^((r<<16)|(g<<8)|b),16777619);
    }
    return {left,right,width,height,rightSignature};
  });
}

async function compareStep(page, {beforeFaces, afterFaces, screenshot}) {
  const scope=inspector(page).locator('.pcg-step-comparison');
  await scope.getByText('工序几何前后对照',{exact:true}).click();
  const pair=scope.getByLabel('同机位、同尺度的工序几何');
  await pair.waitFor();
  await pair.scrollIntoViewIfNeeded();
  assert(await pair.locator('svg').evaluateAll(charts=>charts.every(chart=>{
    const bounds=chart.getBoundingClientRect();
    const clip=chart.closest('.pcg-process-inspector').getBoundingClientRect();
    return bounds.width>=80&&bounds.height>=80&&bounds.top>=clip.top-1&&bounds.bottom<=clip.bottom+1;
  })), 'both projections must be visible in the inspector');
  const before=pair.locator('figure').nth(0), after=pair.locator('figure').nth(1);
  const a=await before.locator('figcaption').textContent(), b=await after.locator('figcaption').textContent();
  assert.match(a,/^重算前 · r[1-9][0-9]*$/);
  assert.match(b,/^重算后 · r[1-9][0-9]*$/);
  assert(Number(a.split('r').at(-1))<Number(b.split('r').at(-1)));
  assert.equal(await before.locator('polygon').count(),beforeFaces);
  assert.equal(await after.locator('polygon').count(),afterFaces);
  assert.notDeepEqual(await before.locator('polygon').evaluateAll(rows=>rows.map(row=>row.getAttribute('points'))),
    await after.locator('polygon').evaluateAll(rows=>rows.map(row=>row.getAttribute('points'))));
  await panel(page).screenshot({path:path.join(proof,screenshot),animations:'disabled'});
  await scope.getByText('工序几何前后对照',{exact:true}).click();
  await pair.waitFor({state:'detached'});
  return {before:a,after:b,beforeFaces,afterFaces};
}

async function emptyComparison(page) {
  const scope=inspector(page).locator('.pcg-step-comparison');
  const summary=scope.getByText('工序几何前后对照',{exact:true});
  await summary.click();
  await scope.getByText('此工序还没有可对照的已保存重算结果。',{exact:true}).waitFor();
  await summary.click();
}

async function openSceneForParts(page,projectId,revision,sceneId,parts){
  const sources=[];
  for(const [name,nodeId] of parts){
    const request={projectId,nodeId,revision,runId:crypto.randomUUID(),descriptorVersion:1,operationVersion:1};
    let {task}=await call(page,'canvas_pcg_run',request);
    const handle={...request,jobId:task.jobId,inputHash:task.inputHash};
    for(let i=0;i<12&&['queued','running'].includes(task.status);i++){
      ({task}=await call(page,'canvas_pcg_wait',{...handle,timeoutMs:2000}));
    }
    assert.equal(task.status,'succeeded',JSON.stringify(task.error));
    const model=task.result.assets.find(item=>item.role==='model'&&item.format==='glb').artifactId;
    sources.push({name,handle,model,artifacts:[model]});
  }
  const original=await call(page,'canvas_pcg_scene_save',{projectId,revision,sceneId,sources});
  await call(page,'canvas_pcg_scene_open',{projectId,revision,sceneHash:original.sceneHash});
  await call(page,'canvas_pcg_preview_layout',{projectId,x:910,y:55,width:675,height:625});
  await modelReady(page);
}

async function fenceSpacingScenario() {
  const {projectId}=await backend.send({blankFence:true});
  const versions={descriptorVersion:1,operationVersion:1};
  context=await createContext();
  let page=await context.newPage();
  await openProject(page);
  const card=id=>page.locator('.react-flow__node[data-id="'+id+'"]');
  const set=async (nodeId,parameters)=>call(page,'canvas_pcg_set_parameters',{projectId,nodeId,...versions,parameters});
  const create=async (operation,params,x,y)=>{
    const {node}=await call(page,'canvas_pcg_create_node',{projectId,...versions,descriptorId:'refmuse.pcg.'+operation,x,y});
    const id=node.nodeId??node.id;
    await set(id,params);
    return id;
  };
  const shape=(size,x,y)=>create('primitive',{kind:'box',size},x,y);
  const place=(translation,x,y)=>create('transform',{translation},x,y);
  const post=await shape([.28,1.6,.28],55,85);
  const base=await shape([4.6,.18,.54],55,357);
  const basePlace=await place([1.6,-.71,0],435,357);
  const rail=await shape([4,.16,.12],55,632);
  const railPlace=await place([1.6,0,.18],435,632);
  await page.locator('.react-flow__pane').click({button:'right',position:{x:510,y:110}});
  await page.getByRole('menu',{name:'添加节点'}).getByRole('group',{name:'3D · 基础建模'})
    .getByRole('button',{name:/^镜像/}).click();
  const mirror=await page.locator('.react-flow__node').filter({has:page.getByText('PCG · 镜像',{exact:true})}).getAttribute('data-id');
  assert.ok(mirror);
  await set(mirror,{axis:'x',offset:1.67,keepOriginal:true});
  await page.getByTitle('适应画布',{exact:true}).click();
  rec('placed-procedural-nodes',{post, mirror, handles:await page.locator('.react-flow__handle').evaluateAll(els=>els.map(el=>[el.dataset.nodeid,el.dataset.handleid,el.className]))});
  for(const [source,target] of [[post,mirror],[base,basePlace],[rail,railPlace]]){
    await card(source).locator('.react-flow__handle.source[data-handleid="geometry"]').click();
    await card(target).locator('.react-flow__handle.target[data-handleid="geometry"]').click();
  }
  await page.waitForFunction(()=>document.querySelectorAll('.react-flow__edge').length===3);
  const persisted=()=>reopen(page,projectId);
  let baseline=await persisted();
  for(let i=0;baseline.canvas.edges.length!==3&&i<30;i++){
    await new Promise(resolve=>setTimeout(resolve,100));
    baseline=await persisted();
  }
  assert.equal(baseline.canvas.edges.length,3);
  await openSceneForParts(page,projectId,baseline.revision,'fence-spacing',
    [['posts',mirror],['base',basePlace],['rail',railPlace]]);
  const renderer=await surface(page).evaluate(el=>{
    const gl=el.getContext('webgl2'),extension=gl.getExtension('WEBGL_debug_renderer_info');
    return gl.getParameter(extension.UNMASKED_RENDERER_WEBGL);
  });
  assert.match(renderer,/SwiftShader/i);
  const geometry=async ()=>{
    const {panel:state}=await call(page,'canvas_pcg_preview_state',{projectId});
    return observeGeometry({projectId,revision:state.displayed.graphRevision,sceneHash:state.displayed.sceneHash},mirror);
  };
  const near=(actual,expected)=>assert(Math.abs(actual-expected)<1e-5,actual+' != '+expected);
  const spacing=geo=>geo.max[0]-geo.min[0]-.28;
  const input=()=>inspector(page).getByLabel(/两(立柱|部件)中心?间距（米）|两立柱间距（米）/);
  const snap=(filename)=>panel(page).screenshot({path:path.join(proof,filename),animations:'disabled'});
  const initial=await geometry();
  near(spacing(initial),3.34);
  // Aim directly at the reflected post's rendered front face above the rail.
  await pickGeometry(page,initial,'镜像',null,[initial.max[0]-.14,.52,initial.max[2]]);
  near(Number(await input().inputValue()),3.34);
  await assertSelectedPart(page,initial);
  await snap('01-spacing-before.png');
  await emptyComparison(page);
  const beforeRuns=count('run');
  await input().fill('0');
  await inspector(page).getByRole('button',{name:'保存并重算'}).click();
  await inspector(page).getByRole('alert').filter({hasText:'请输入大于零的米制间距'}).waitFor();
  assert.equal(count('run'),beforeRuns);
  assert.equal((await persisted()).revision,baseline.revision);
  const editRequestStart=evidence.requests.length;
  const waitStatus=async text=>{
    await inspector(page).getByRole('status').filter({hasText:text}).waitFor({timeout:30000});
    await modelReady(page);
  };
  const edit=async target=>{
    await input().fill(String(target));
    await inspector(page).getByRole('button',{name:'保存并重算'}).click();
    await waitStatus('实算 1 步 · 缓存复用 5 步');
  };
  await edit(2.8);
  const changed=await geometry();
  near(spacing(changed),2.8);
  assert.equal(changed.min[0],initial.min[0]);
  assert.notEqual(initial.sha256,changed.sha256);
  await assertSelectedPart(page,changed);
  const after=await persisted();
  const params=doc=>doc.canvas.nodes.find(item=>item.id===mirror).data.parameters;
  assert.deepEqual(params(after),{axis:'x',offset:1.4,keepOriginal:true});
  assert.deepEqual(after.canvas.nodes.filter(item=>item.id!==mirror),baseline.canvas.nodes.filter(item=>item.id!==mirror));
  assert.deepEqual(after.canvas.edges,baseline.canvas.edges);
  assert.equal(count('run')-beforeRuns,3);
  const actualComputed=[...new Set(evidence.requests.slice(editRequestStart).flatMap(row=>row.pcgTrace?.computed||[]))];
  assert.deepEqual(actualComputed,[mirror]);
  const info=await call(page,'canvas_pcg_card_read',{projectId,nodeId:mirror});
  assert(info.group.edges.some(item=>item.source===post&&item.target===mirror));
  assert(info.card.mainFields.some(item=>item.key==='offset'&&item.value===1.4));
  await snap('02-spacing-edited.png');
  const savedComparison=await compareStep(page,{beforeFaces:24,afterFaces:24,screenshot:'comparison-fence.png'});
  await inspector(page).getByRole('button',{name:'展开节点图'}).click();
  await card(mirror).locator('.pcg-card-group').getByText(/geometry → /).waitFor();
  await card(mirror).screenshot({path:path.join(proof,'03-shared-dependencies.png'),animations:'disabled'});
  await inspector(page).getByRole('button',{name:'收起节点图'}).click();
  const undo=()=>inspector(page).getByRole('button',{name:'撤销上次工序修改'});
  await undo().click();
  await waitStatus('实算 0 步 · 缓存复用 6 步');
  const undone=await geometry();
  assert.equal(undone.sha256,initial.sha256);
  assert.deepEqual(params(await persisted()),params(baseline));
  await assertSelectedPart(page,undone);
  await snap('04-spacing-undone.png');
  // Reapply without assuming that a previous cache entry is still present.
  await input().fill('2.8');
  await inspector(page).getByRole('button',{name:'保存并重算'}).click();
  await waitStatus('已保存 · 实算');
  const last=await persisted();
  assert.equal((await geometry()).sha256,changed.sha256);
  const revived=await coldOpen(page);
  page=revived.page;
  await modelReady(page);
  await assertSelectedPart(page,changed);
  await checkResizedProjectViewport(page,changed,'fence');
  near(Number(await input().inputValue()),2.8);
  assert.deepEqual(await persisted(),last);
  assert.equal((await geometry()).sha256,changed.sha256);
  assert.equal(await undo().count(),0);
  await snap('05-spacing-cold-reopen.png');
  const coldComparison=await compareStep(page,{beforeFaces:24,afterFaces:24,screenshot:'comparison-fence-cold.png'});
  await input().fill('2.95');
  await inspector(page).getByRole('button',{name:'保存并重算'}).click();
  await waitStatus('已保存 · 实算');
  const postCold=await geometry();
  near(spacing(postCold),2.95);
  assert.equal(params(await persisted()).offset,1.475);
  await snap('06-spacing-edit-after-reopen.png');
  await panel(page).getByRole('button',{name:'关闭 PCG 预览',exact:true}).click();
  await page.getByTitle('返回项目启动器',{exact:true}).click();
  await page.locator('.project-entry').filter({hasText:'PCG 工序检查器'}).waitFor();
  rec('menu-mirror-real-pick-edit-undo-cold-reopen',{projectId,sourceNode:mirror,prototype:post,renderer,
    oldPid:revived.oldPid,newPid:backend.pid,firstRevision:baseline.revision,lastRevision:last.revision,
    initial,changed,undone,postCold,savedComparison,coldComparison,actualComputed,invalidZeroRejected:true,editComputedNodes:1,editCachedNodes:5,undoComputedNodes:0,undoCachedNodes:6});
}

async function shelfDistributionScenario(){
  const seed=await backend.send({shelf:true});
  const {projectId}=seed;
  context=await createContext();
  let page=await context.newPage();
  await openProject(page);
  await page.locator('.react-flow__pane').click({button:'right',position:{x:790,y:660}});
  await page.getByRole('menu',{name:'添加节点'}).getByRole('group',{name:'3D · 基础建模'})
    .getByRole('button',{name:/^线性均布/}).click();
  const array=await page.locator('.react-flow__node').filter({has:page.getByText('PCG · 线性均布',{exact:true})}).getAttribute('data-id');
  const card=id=>page.locator('.react-flow__node[data-id="'+id+'"]');
  await call(page,'canvas_pcg_set_parameters',{projectId,nodeId:array,descriptorVersion:1,operationVersion:1,
    parameters:{axis:'y',count:seed.count,span:seed.span}});
  await page.getByTitle('适应画布',{exact:true}).click();
  await card('deck-place').locator('.react-flow__handle.source[data-handleid="geometry"]').click();
  await card(array).locator('.react-flow__handle.target[data-handleid="geometry"]').click();
  const persisted=()=>reopen(page,projectId);
  let baseline=await persisted();
  for(let i=0;baseline.canvas.edges.length!==7&&i<30;i++){
    await new Promise(resolve=>setTimeout(resolve,100));
    baseline=await persisted();
  }
  assert.equal(baseline.canvas.edges.length,7);
  await openSceneForParts(page,projectId,baseline.revision,'shelf-distribution',
    [['boards',array],['base','base-group'],['posts','post-group']]);
  const renderer=await surface(page).evaluate(el=>{
    const gl=el.getContext('webgl2'), extension=gl.getExtension('WEBGL_debug_renderer_info');
    return gl.getParameter(extension.UNMASKED_RENDERER_WEBGL);
  });
  assert.match(renderer,/SwiftShader/i);
  const measure=async ()=>{
    const {panel:state}=await call(page,'canvas_pcg_preview_state',{projectId});
    return observeGeometry({projectId,revision:state.displayed.graphRevision,sceneHash:state.displayed.sceneHash},array,true);
  };
  const snap=filename=>panel(page).screenshot({path:path.join(proof,filename),animations:'disabled'});
  const input=()=>inspector(page).getByLabel('层板数量',{exact:true});
  const selection=async (partName, source, action, count=null)=>{
    const summary=inspector(page).locator('.pcg-step-summary');
    await summary.getByText(partName,{exact:true}).waitFor();
    assert.deepEqual(await summary.locator('dt').allTextContents(),['选中部件','来源工序','操作']);
    const values=await summary.locator('dd').allTextContents();
    assert.deepEqual(values,[partName,source,action]);
    assert.equal(await input().count(),count===null?0:1);
    if(count!==null)assert.equal(Number(await input().inputValue()),count);
    await inspector(page).getByText('本模型影响 · '+partName,{exact:true}).waitFor();
    return {partName,source,action,count};
  };
  const readBoards=count=>selection('boards','线性均布','沿所选轴等距复制',count);
  const centres=(geo,n)=>{
    const expected=Array.from({length:n},(_,i)=>seed.base+seed.thickness/2+(i+1)*seed.span/(n+1));
    assert.equal(geo.faces,n*12);
    assert.equal(geo.yPlanes.length,n*2);
    for(let i=0;i<n;i++)assert(Math.abs((geo.yPlanes[i*2]+geo.yPlanes[i*2+1])/2-expected[i])<1e-5);
    return expected;
  };
  const initial=await measure();
  const originalHeights=centres(initial,seed.count);
  await pickGeometry(page,initial,'四根支柱',null,[seed.postX,seed.base+seed.height*.92,seed.postFront]);
  const supportSelection=await selection('posts','四根支柱','提供部件的几何');
  await inspector(page).getByText('此工序暂不支持在预览中编辑。',{exact:true}).waitFor();
  assert.equal(await inspector(page).locator('input').count(),0);
  assert.equal(await inspector(page).locator('.pcg-step-comparison').count(),0);
  await snap('00-support-read-only.png');
  await pickGeometry(page,initial,'线性均布',null,[0,originalHeights.at(-1),seed.depth/2]);
  await assertSelectedPart(page,initial);
  const initialSelection=await readBoards(seed.count);
  await snap('01-three-boards.png');
  await emptyComparison(page);
  const waitStatus=async text=>{
    await inspector(page).getByRole('status').filter({hasText:text}).waitFor({timeout:30000});
    await modelReady(page);
  };
  const edit=async (value,status='已保存 · 实算')=>{
    await input().fill(String(value));
    await inspector(page).getByRole('button',{name:'保存并重算'}).click();
    await waitStatus(status);
  };
  const traceStart=evidence.requests.length;
  await edit(4,'实算 1 步 · 缓存复用 9 步');
  const changed=await measure();
  const editedSelection=await readBoards(4);
  const revisedHeights=centres(changed,4);
  assert.notEqual(changed.sha256,initial.sha256);
  assert.deepEqual(changed.stablePartHashes,initial.stablePartHashes);
  assert.deepEqual([...new Set(evidence.requests.slice(traceStart).flatMap(row=>row.pcgTrace?.computed||[]))],[array]);
  const draft=await persisted();
  const params=doc=>doc.canvas.nodes.find(item=>item.id===array).data.parameters;
  assert.deepEqual(params(draft),{axis:'y',count:4,span:seed.span});
  assert.deepEqual(draft.canvas.nodes.filter(item=>item.id!==array),baseline.canvas.nodes.filter(item=>item.id!==array));
  assert.deepEqual(draft.canvas.edges,baseline.canvas.edges);
  await snap('02-four-boards.png');
  const savedComparison=await compareStep(page,{beforeFaces:36,afterFaces:48,screenshot:'comparison-shelf.png'});
  const {panel:mounted}=await call(page,'canvas_pcg_preview_state',{projectId});
  const refused=await callScene('scene-step-comparison',{projectId,sceneHash:mounted.displayed.sceneHash,
    revision:mounted.displayed.graphRevision,nodeId:'post-group'});
  assert.equal(refused.status,404);
  assert.equal(refused.json.code,'SCENE_COMPARISON_UNAVAILABLE');
  await inspector(page).getByRole('button',{name:'展开节点图'}).click();
  const info=await call(page,'canvas_pcg_card_read',{projectId,nodeId:array});
  assert(info.card.mainFields.some(item=>item.key==='count'&&item.value===4&&item.source==='node-parameters'));
  assert(info.group.edges.some(edge=>edge.source==='deck-place'&&edge.target===array));
  await card(array).locator('.pcg-card-group').getByText(/geometry → /).first().waitFor();
  await card(array).screenshot({path:path.join(proof,'03-array-dependencies.png'),animations:'disabled'});
  await inspector(page).getByRole('button',{name:'收起节点图'}).click();
  await inspector(page).getByRole('button',{name:'撤销上次工序修改'}).click();
  await waitStatus('实算 0 步 · 缓存复用 10 步');
  const undone=await measure();
  const undoneSelection=await readBoards(seed.count);
  assert.equal(undone.sha256,initial.sha256);
  assert.deepEqual(params(await persisted()),params(baseline));
  await snap('04-undo-three-boards.png');
  await edit(4);
  const saved=await persisted();
  const viewportLayout=()=>page.evaluate(id=>JSON.parse(localStorage.getItem('refmuse.pcg.viewport.v1:'+id)).layout,projectId);
  const beforeDrag=await viewportLayout();
  const title=await panel(page).locator('[data-pcg-viewport-drag] > span').first().boundingBox();
  assert(title);
  await page.mouse.move(title.x+12,title.y+8);
  await page.mouse.down();
  await page.mouse.move(title.x-108,title.y+8,{steps:4});
  await page.mouse.up();
  const preferred=await viewportLayout();
  assert.equal(preferred.x,beforeDrag.x-120);
  assert.equal(preferred.y,beforeDrag.y);
  const runsBeforeCold=count('run');
  const cold=await coldOpen(page);
  page=cold.page;
  await modelReady(page);
  const panelSize=()=>panel(page).evaluate(el=>({x:el.offsetLeft,y:el.offsetTop,width:el.offsetWidth,height:el.offsetHeight}));
  assert.deepEqual(await panelSize(),preferred);
  const fitHost=compact=>panel(page).evaluate((element,compact)=>{
    const host=element.parentElement;
    host.style.width=compact?'300px':'';
    host.style.height=compact?'240px':'';
    host.style.flex=compact?'none':'';
  },compact);
  await fitHost(true);
  await page.waitForFunction(()=>document.querySelector('[data-pcg-viewport-panel]')?.offsetWidth===300
    &&document.querySelector('[data-pcg-viewport-panel]')?.offsetHeight===240);
  assert.deepEqual(await panelSize(),{x:0,y:0,width:300,height:240});
  assert.deepEqual(await viewportLayout(),preferred);
  await fitHost(false);
  await page.waitForFunction(({x,y,width,height})=>{
    const element=document.querySelector('[data-pcg-viewport-panel]');
    return element?.offsetLeft===x&&element.offsetTop===y&&element.offsetWidth===width&&element.offsetHeight===height;
  },preferred);
  rec('transient-small-canvas-does-not-overwrite-window',{preferred,compact:{x:0,y:0,width:300,height:240},restored:await panelSize()});
  await assertSelectedPart(page,changed);
  await checkResizedProjectViewport(page,changed,'shelf');
  const coldSelection=await readBoards(4);
  assert.equal(count('run'),runsBeforeCold);
  assert.deepEqual(await persisted(),saved);
  assert.equal((await measure()).sha256,changed.sha256);
  await snap('05-cold-four-boards.png');
  const beforeRead=count('run');
  const coldComparison=await compareStep(page,{beforeFaces:36,afterFaces:48,screenshot:'comparison-shelf-cold.png'});
  assert.equal(count('run'),beforeRead);
  const coldTraceStart=evidence.requests.length;
  await edit(5,'实算 1 步 · 缓存复用 9 步');
  const coldActualComputed=[...new Set(evidence.requests.slice(coldTraceStart).flatMap(row=>row.pcgTrace?.computed||[]))];
  assert.deepEqual(coldActualComputed,[array]);
  const coldEditedSelection=await readBoards(5);
  const postCold=await measure(),final=await persisted();
  const finalHeights=centres(postCold,5);
  assert.deepEqual(postCold.stablePartHashes,initial.stablePartHashes);
  assert.equal(params(final).count,5);
  await snap('06-cold-edit-five-boards.png');
  rec('shelf-array-visible-edit-undo-cold',{projectId,nodeId:array,renderer,baseRevision:baseline.revision,
    finalRevision:final.revision,actualComputed:[array],coldActualComputed,originalHeights,revisedHeights,finalHeights,
    selection:{supportSelection,initialSelection,editedSelection,undoneSelection,coldSelection,coldEditedSelection},
    initial,changed,undone,postCold,savedComparison,coldComparison,readOnlySource:'post-group',storagePids:[cold.oldPid,backend.pid]});
  await page.getByTitle('返回项目启动器',{exact:true}).click();
  await page.locator('.project-entry').filter({hasText:'PCG 工序检查器'}).waitFor();
}

async function stairDistributionScenario({cacheFault=null,exportProject=false,exportGameProp=false}={}){
  const {projectId,span,rise,count:initialCount,depth,thickness,width,firstY}=await backend.send({stairs:true});
  const version={descriptorVersion:1,operationVersion:1};
  context=await createContext();
  let page=await context.newPage();
  await openProject(page);
  await page.locator('.react-flow__pane').click({button:'right',position:{x:820,y:664}});
  await page.getByRole('menu',{name:'添加节点'}).getByRole('group',{name:'3D · 基础建模'})
    .getByRole('button',{name:/^线性均布/}).click();
  const nodes=page.locator('.react-flow__node');
  const sourceNode=await nodes.filter({has:page.getByText('PCG · 线性均布',{exact:true})}).getAttribute('data-id');
  const params={axis:'x',count:initialCount,span,rise};
  await call(page,'canvas_pcg_set_parameters',{projectId,nodeId:sourceNode,...version,parameters:params});
  await page.getByTitle('适应画布',{exact:true}).click();
  await page.locator('[data-id="tread-place"] .react-flow__handle.source[data-handleid="geometry"]').click();
  await page.locator('.react-flow__node[data-id="'+sourceNode+'"] .react-flow__handle.target[data-handleid="geometry"]').click();
  let saved=await reopen(page,projectId);
  for(let i=0;saved.canvas.edges.length!==6&&i<30;i++){
    await new Promise(resolve=>setTimeout(resolve,100));
    saved=await reopen(page,projectId);
  }
  assert.equal(saved.canvas.edges.length,6);
  let grounding=null;
  if(exportGameProp){
    const parameters=id=>saved.canvas.nodes.find(node=>node.id===id).data.parameters;
    const source=parameters('beam-shape'),transform=parameters('beam-place');
    const angle=transform.rotation[2];
    // Simply lifting the original 16 cm beam causes it to protrude through the treads.
    const size=[source.size[0],.10,source.size[2]];
    const halfHeight=(size[0]*Math.abs(Math.sin(angle))+size[1]*Math.abs(Math.cos(angle)))/2;
    const translation=[transform.translation[0],halfHeight,transform.translation[2]];
    grounding={sizeBefore:source.size,sizeAfter:size,translationBefore:transform.translation,translationAfter:translation};
    await call(page,'canvas_pcg_set_parameters',{projectId,nodeId:'beam-shape',...version,parameters:{...source,size}});
    await call(page,'canvas_pcg_set_parameters',{projectId,nodeId:'beam-place',...version,parameters:{...transform,translation}});
    saved=await reopen(page,projectId);
    assert.deepEqual(parameters('beam-shape').size,size);
    assert.deepEqual(parameters('beam-place').translation,translation);
  }
  await openSceneForParts(page,projectId,saved.revision,'modular-stairs',[
    ['treads',sourceNode],['entry','entry-place'],['landing','landing-place'],['beams','beam-pair'],
  ]);
  const renderer=await surface(page).evaluate(el=>{
    const gl=el.getContext('webgl2');
    return gl.getParameter(gl.getExtension('WEBGL_debug_renderer_info').UNMASKED_RENDERER_WEBGL);
  });
  assert.match(renderer,/SwiftShader/i);
  const identity=async()=>{
    const {panel:state}=await call(page,'canvas_pcg_preview_state',{projectId});
    return {projectId,revision:state.displayed.graphRevision,sceneHash:state.displayed.sceneHash};
  };
  const measure=async()=>observeGeometry(await identity(),sourceNode,true);
  const input=()=>inspector(page).getByLabel('踏板数量',{exact:true});
  const checkTreads=(geometry,count)=>{
    assert.equal(geometry.faces,12*count);
    const centres=Array.from({length:count},(_,i)=>[(i+1)*span/(count+1),firstY+(i+1)*rise/(count+1)]);
    for(const [i,[x,y]] of centres.entries()){
      assert(Math.abs(geometry.yPlanes[2*i]-(y-thickness/2))<1e-5);
      assert(Math.abs(geometry.yPlanes[2*i+1]-(y+thickness/2))<1e-5);
      for(const edge of [x-depth/2,x+depth/2])assert(geometry.xPlanes.some(measured=>Math.abs(measured-edge)<1e-5));
    }
    assert.equal(geometry.yPlanes.length,2*count);
    assert(Math.abs((geometry.max[2]-geometry.min[2])-width)<1e-5);
    return centres;
  };
  const initial=await measure();
  const before=checkTreads(initial,3);
  await pickGeometry(page,initial,'线性均布',null,[before[1][0],before[1][1],width/2]);
  await assertSelectedPart(page,initial);
  await inspector(page).getByText('沿所选轴等距复制，并按总高差逐级升降',{exact:true}).waitFor();
  assert.equal(await input().inputValue(),'3');
  await emptyComparison(page);
  const beforeCold=await identity();
  const fault=cacheFault?await backend.send({sceneCacheFault:cacheFault,...beforeCold}):null;
  const beforeOpen=count('run');
  const firstCold=await coldOpen(page);
  page=firstCold.page;
  await modelReady(page);
  await assertSelectedPart(page,initial);
  assert.equal(await input().inputValue(),'3');
  assert.equal((await measure()).sha256,initial.sha256);
  assert.equal(count('run'),beforeOpen);
  const status=async pattern=>{
    await inspector(page).getByRole('status').filter({hasText:pattern}).waitFor({timeout:30000});
    await modelReady(page);
  };
  const update=async (value,report='实算 1 步 · 缓存复用 9 步')=>{
    await input().fill(String(value));
    await inspector(page).getByRole('button',{name:'保存并重算'}).click();
    await status(report);
  };
  const traceStart=evidence.requests.length;
  await update(4,fault?'实算 10 步 · 缓存复用 0 步':'实算 1 步 · 缓存复用 9 步');
  const changed=await measure(), after=checkTreads(changed,4);
  const computed=[...new Set(evidence.requests.slice(traceStart).flatMap(row=>row.pcgTrace?.computed||[]))];
  if(fault){
    assert.deepEqual([...computed].sort(), saved.canvas.nodes.map(node=>node.id).sort());
  }else assert.deepEqual(computed,[sourceNode]);
  assert.deepEqual(changed.stablePartHashes,initial.stablePartHashes);
  assert.notEqual(changed.sha256,initial.sha256);
  const draft=await reopen(page,projectId);
  const graphParameters=doc=>doc.canvas.nodes.find(node=>node.id===sourceNode).data.parameters;
  assert.deepEqual(graphParameters(draft),{...params,count:4});
  // React Flow materializes the omitted default edge type after reopening.
  const edgeTypes=edges=>edges.map(edge=>({type:'default',...edge}));
  assert.deepEqual(edgeTypes(draft.canvas.edges),edgeTypes(saved.canvas.edges));
  assert.deepEqual(draft.canvas.nodes.filter(node=>node.id!==sourceNode),saved.canvas.nodes.filter(node=>node.id!==sourceNode));
  const comparison=await compareStep(page,{beforeFaces:36,afterFaces:48,screenshot:'stairs-comparison.png'});
  await inspector(page).getByRole('button',{name:'展开节点图'}).click();
  const details=await call(page,'canvas_pcg_card_read',{projectId,nodeId:sourceNode});
  assert(details.group.edges.some(edge=>edge.source==='tread-place'&&edge.target===sourceNode));
  await inspector(page).getByRole('button',{name:'收起节点图'}).click();
  await inspector(page).getByRole('button',{name:'撤销上次工序修改'}).click();
  await status(fault?'实算 1 步 · 缓存复用 9 步':'实算 0 步 · 缓存复用 10 步');
  const undone=await measure();
  assert.equal(undone.sha256,initial.sha256);
  assert.deepEqual(graphParameters(await reopen(page,projectId)),params);
  await update(4,'实算 0 步 · 缓存复用 10 步');
  saved=await reopen(page,projectId);
  const cold=await coldOpen(page);
  page=cold.page;
  await modelReady(page);
  await assertSelectedPart(page,changed);
  await checkResizedProjectViewport(page,changed,'stairs');
  assert.equal(await input().inputValue(),'4');
  assert.deepEqual(await reopen(page,projectId),saved);
  assert.equal((await measure()).sha256,changed.sha256);
  const beforeRead=count('run');
  const reopenedComparison=await compareStep(page,{beforeFaces:36,afterFaces:48,screenshot:'stairs-comparison-cold.png'});
  const binary=await callScene('scene-step-comparison',{...await identity(),nodeId:sourceNode});
  assert.equal(binary.status,200);
  const stepPair=await readFile(binary.file);
  await unlink(binary.file);
  const archive='stairs-intermediate-pair.glb';
  await writeFile(path.join(proof,archive),stepPair);
  assert.equal(count('run'),beforeRead);
  const postColdTrace=evidence.requests.length;
  await update(5);
  const postColdComputed=[...new Set(evidence.requests.slice(postColdTrace).flatMap(row=>row.pcgTrace?.computed||[]))];
  assert.deepEqual(postColdComputed,[sourceNode]);
  const postCold=await measure(),last=await reopen(page,projectId);
  checkTreads(postCold,5);
  assert.deepEqual(postCold.stablePartHashes,initial.stablePartHashes);
  assert.deepEqual(graphParameters(last),{...params,count:5});
  let prop=null,portable=null;
  if(exportGameProp){
    const scope=await identity();
    const ready=await callScene('scene-open',scope);
    assert.equal(ready.status,200);
    const model=await backend.send({method:'GET',path:ready.json.model.url});
    assert.equal(model.status,200);
    assert.equal(model.headers['Content-Type'],'model/gltf-binary');
    const body=await readFile(model.file);
    await unlink(model.file);
    const file='modular-stairs.glb';
    const sha256=createHash('sha256').update(body).digest('hex');
    assert.equal(sha256,ready.json.model.sha256);
    assert.equal(sha256,postCold.sha256);
    assert(Math.abs(postCold.sceneBounds.min[1])<1e-6,'The prop must stand on the scene origin plane.');
    const paramsOf=id=>last.canvas.nodes.find(node=>node.id===id).data.parameters;
    assert.deepEqual(paramsOf('beam-shape').size,grounding.sizeAfter);
    assert.deepEqual(paramsOf('beam-place').translation,grounding.translationAfter);
    await writeFile(path.join(proof,file),body);
    await snapshot(page,'game-prop-ready.png');
    prop={...scope,file,bytes:body.length,sha256,source:ready.json.model.url,grounding};
  }
  if(exportProject||exportGameProp){
    const exported=await backend.send({path:'/api/projects/'+projectId+'/export',method:'POST'});
    assert.equal(exported.status,200);
    portable={...await identity(),...exported.json,modelSha256:postCold.sha256};
  }
  rec('stairs-real-pick-edit-undo-cold-reopen',{
    projectId,sourceNode,renderer,beforeCentres:before,afterCentres:after,
    initial,changed,undone,postCold,computed,postColdComputed,comparison,reopenedComparison,lastRevision:last.revision,
    recheckJobCount:0,storagePids:[firstCold.oldPid,cold.oldPid,backend.pid], cacheFault:fault,portable,prop,
    stepPair:{file:archive,bytes:stepPair.length,sha256:createHash('sha256').update(stepPair).digest('hex')},
  });
}

async function openPortableScenario(receiptPath){
  const {oldTree,projectId,revision,sceneHash,modelSha256,treadNodeId}=JSON.parse(await readFile(receiptPath,'utf8'));
  backend=launch({backendRoot:oldTree,projectRoot:path.join(path.dirname(receiptPath),'old-imported-projects')});
  context=await createContext();
  const page=await context.newPage();
  await openProject(page);
  const scope={projectId,revision,sceneHash};
  await call(page,'canvas_pcg_scene_open',scope);
  await modelReady(page);
  const geometry=await observeGeometry(scope,treadNodeId,true);
  assert.equal(geometry.sha256,modelSha256);
  assert.equal(geometry.faces,60);
  assert.equal(count('run'),0);
  await snapshot(page,'old-reader-open.png');
  rec('older-canvas-opens-new-export',{oldTree,...scope,modelSha256,faces:geometry.faces,submitted:0});
}

async function verifyStepToPart(page,{projectId,revision,sceneHash,nodeId,file},document,geometry){
  const requestStart=evidence.requests.length;
  const initialPixels=await colorSamples(page);
  assert.equal(initialPixels.left+initialPixels.right,0);
  const card=id=>page.locator('.react-flow__node[data-id="'+id+'"]');
  const locator=id=>card(id).getByRole('button',{name:'在视口定位部件',exact:true});
  const scope={projectId,revision,sceneHash};
  const {json:saved}=await callScene('scene-open',scope);
  const base=saved.process.parts.find(part=>part.name==='base');
  const upstream=document.canvas.edges.find(edge=>edge.target===nodeId).source;
  await call(page,'canvas_pcg_preview_layout',{projectId,x:972,y:85,width:600,height:560});
  await call(page,'canvas_focus_node',{nodeId:upstream});
  await card(upstream).getByText('无可直接定位的部件',{exact:true}).waitFor();
  assert.equal(await locator(upstream).count(),0);
  assert.equal(await surface(page).getAttribute('data-pcg-selected-part'),null);
  await call(page,'canvas_focus_node',{nodeId:base.nodeId});
  await locator(base.nodeId).click();
  await assertSelectedPart(page,{binding:base});

  await call(page,'canvas_focus_node',{nodeId});
  await card(nodeId).getByRole('button',{name:/展开(详情|步骤组)/}).focus();
  await page.keyboard.press('Shift+Tab');
  assert.equal(await locator(nodeId).evaluate(button=>document.activeElement===button),true);
  const key=file==='procedural-shelf.zip'?'Enter':'Space';
  await page.keyboard.press(key);
  await assertSelectedPart(page,geometry);
  await inspector(page).getByText(geometry.binding.name,{exact:true}).waitFor();
  const painted=await colorSamples(page);
  assert.ok(painted.left+painted.right>8);
  const image=file.replace('.zip','-located.png');
  await panel(page).screenshot({path:path.join(proof,image),animations:'disabled'});

  let plainVerified=false;
  if(key==='Space'){
    const raw=await backend.send({path:saved.model.url,method:'GET'});
    assert.equal(raw.status,200);
    const localFile=path.join(proof,'same-fence-as-local-glb.glb');
    await writeFile(localFile,await readFile(raw.file));
    await unlink(raw.file);
    await panel(page).locator('input[type=file]').setInputFiles(localFile);
    await panel(page).getByText('普通 GLB · 无可编辑工序',{exact:true}).waitFor();
    assert.equal(await locator(nodeId).count(),0);
    assert.equal(await locator(base.nodeId).count(),0);
    await panel(page).getByRole('button',{name:'返回项目模型',exact:true}).click();
    await modelReady(page);
    await locator(nodeId).waitFor();
    plainVerified=true;
  }
  const requests=evidence.requests.slice(requestStart);
  assert.equal(requests.filter(row=>row.path==='/api/pcg/run'||row.method==='PUT').length,0);
  assert.deepEqual(await reopen(page,projectId),document);
  rec('verified-step-to-part',{file,projectId,revision,sceneHash,mapped:geometry.binding,
    mouse:base,unmappedNode:upstream,key,paintedPixels:painted.left+painted.right,plainVerified,
    submitted:0,projectWrites:0,image});
}

async function readonlyExample(catalogue) {
  const [fixture] = JSON.parse(await readFile(catalogue, 'utf8'));
  const source = path.join(path.dirname(catalogue), fixture.file);
  assert.equal(createHash('sha256').update(await readFile(source)).digest('hex'), fixture.sha256);
  context = await createContext();
  const page = await context.newPage();
  await page.goto(origin);
  const [chooser] = await Promise.all([page.waitForEvent('filechooser'), page.locator('header.launcher-topbar').getByRole('button',{name:'导入项目',exact:true}).click()]);
  await chooser.setFiles(source);
  const entry = page.locator('.project-entry').filter({hasText:fixture.name});
  await entry.waitFor();
  // Restart the fixture host so the import lock is released before opening read-only.
  await page.close();
  await backend.close();
  backend = launch();
  const read = await context.newPage();
  await read.goto(origin);
  readonlyOpen = true;
  const requestStart = evidence.requests.length;
  await read.locator('.project-entry').filter({hasText:fixture.name}).dblclick();
  await read.getByRole('button',{name:'打开 PCG 3D 预览'}).click();
  await modelReady(read);
  await panel(read).getByText('PCG 模型预览 · 只读',{exact:true}).waitFor();
  const {projectId,revision,sceneHash,nodeId} = fixture;
  const geometry = await observeGeometry({projectId,revision,sceneHash},nodeId,true);
  const before = await reopen(read, projectId);
  const target = [geometry.center[0], (geometry.yPlanes.at(-2)+geometry.yPlanes.at(-1))/2, geometry.max[2]];
  await pickGeometry(read, geometry, '线性均布', null, target);
  await assertSelectedPart(read,geometry);
  assert.equal(await inspector(read).getByRole('button',{name:'保存并重算'}).count(),0);
  assert.equal(await panel(read).getByRole('button',{name:'保存选中部件为场景'}).count(),0);
  const rejected = await callScene('scene-save',{projectId,revision,sceneId:'denied',sources:[]});
  assert.equal(rejected.status,403);
  assert.deepEqual(await reopen(read,projectId),before);
  assert(!evidence.requests.slice(requestStart).some(row=>row.method==='PUT'||row.path==='/api/pcg/run'));
  await panel(read).screenshot({path:path.join(proof,'readonly-shelf.png'),animations:'disabled'});
  rec('read-only-project-renders-and-picks-without-write',{projectId,revision,sceneHash,selected:geometry.binding,serverWriteRejected:403});
}

async function importedExamplesScenario(catalogue){
  const packages=JSON.parse(await readFile(catalogue,'utf8'));
  assert.equal(packages.length,2);
  for(const {name,file,sha256,projectId,revision,sceneHash,modelSha256,nodeId,nodes,edges} of packages){
    const source=path.join(path.dirname(catalogue),file);
    assert.equal(createHash('sha256').update(await readFile(source)).digest('hex'),sha256);
    const shelf=file==='procedural-shelf.zip';
    const parameter=shelf?'层板数量':'两部件中心间距（米）';
    const starter=shelf?5:2.95, edited=shelf?4:2.8;
    context=await createContext();
    let page=await context.newPage();
    await page.goto(origin);
    const [chooser]=await Promise.all([
      page.waitForEvent('filechooser'),page.locator('header.launcher-topbar').getByRole('button',{name:'导入项目',exact:true}).click()]);
    await chooser.setFiles(source);
    await page.locator('.project-entry').filter({hasText:name}).waitFor();
    await openProject(page,undefined,name);
    const persisted=()=>reopen(page,projectId);
    const startingGraph=await persisted();
    assert.equal(startingGraph.revision,revision);
    assert.equal(startingGraph.canvas.nodes.length,nodes);
    assert.equal(startingGraph.canvas.edges.length,edges);
    assert.equal(await panel(page).count(),0);
    const actionsBeforePreview=count('run');
    await page.getByRole('button',{name:'打开 PCG 3D 预览'}).click();
    await modelReady(page);
    assert.equal(await panel(page).getAttribute('data-artifact-id'),'pcgs_'+sceneHash);
    const geometry=await observeGeometry({projectId,revision,sceneHash},nodeId,true);
    assert.equal(geometry.sha256,modelSha256);
    assert.equal(count('run'),actionsBeforePreview);
    if(locateExampleParts){
      await verifyStepToPart(page,{projectId,revision,sceneHash,nodeId,file},startingGraph,geometry);
      await context.close();context=null;
      continue;
    }
    const target=shelf?[geometry.center[0],(geometry.yPlanes.at(-2)+geometry.yPlanes.at(-1))/2,geometry.max[2]]
      :[geometry.max[0]-.14,.52,geometry.max[2]];
    await pickGeometry(page,geometry,shelf?'线性均布':'镜像',null,target);
    await assertSelectedPart(page,geometry);
    const input=()=>inspector(page).getByLabel(parameter,{exact:true});
    assert.ok(Math.abs(Number(await input().inputValue())-starter)<1e-8);
    const image=file.replace('.zip','-opened.png');
    await panel(page).screenshot({path:path.join(proof,image),animations:'disabled'});
    const compare=await compareStep(page,{beforeFaces:shelf?48:24,afterFaces:shelf?60:24,
      screenshot:file.replace('.zip','-retained-comparison.png')});
    assert.equal(count('run'),actionsBeforePreview);
    await input().fill(String(edited));
    await inspector(page).getByRole('button',{name:'保存并重算'}).click();
    await inspector(page).getByRole('status').filter({hasText:'已保存 · 实算'}).waitFor({timeout:30000});
    await modelReady(page);
    assert.ok(Math.abs(Number(await input().inputValue())-edited)<1e-8);
    const after=await persisted();
    const stored=doc=>doc.canvas.nodes.find(node=>node.id===nodeId).data.parameters;
    assert.equal(after.revision,revision+1);
    if(shelf){
      assert.equal(stored(after).count,edited);
      await inspector(page).getByRole('button',{name:'撤销上次工序修改'}).click();
      await inspector(page).getByRole('status').filter({hasText:'已保存 · 实算'}).waitFor({timeout:30000});
      await modelReady(page);
      assert.deepEqual(stored(await persisted()),stored(startingGraph));
    }else assert.equal(stored(after).offset,edited/2);
    const saved=await persisted();
    const beforeReopen=count('run');
    const cold=await coldOpen(page,{projectName:name});
    page=cold.page;
    await modelReady(page);
    await assertSelectedPart(page,geometry);
    assert.ok(Math.abs(Number(await input().inputValue())-(shelf?starter:edited))<1e-8);
    assert.deepEqual(await persisted(),saved);
    assert.equal(count('run'),beforeReopen);
    const renderer=await surface(page).evaluate(el=>{
      const gl=el.getContext('webgl2'),info=gl.getExtension('WEBGL_debug_renderer_info');
      return gl.getParameter(info.UNMASKED_RENDERER_WEBGL);
    });
    assert.match(renderer,/SwiftShader/i);
    rec('example-imported-and-edited',{name,file,sha256,sceneHash,modelSha256,revision,
      nodes,edges,part:geometry.binding.name,starter,edited,undo:shelf,reopened:shelf?starter:edited,
      reopenedRevision:saved.revision,compare,importedModelWithoutJobs:true,reopenedWithoutJobs:true,renderer,image});
    await context.close();context=null;
  }
}

try{
  if(!portableReceipt)backend=launch();
  if(examples && options.includes('--readonly-example'))await readonlyExample(examples);
  else if(examples)await importedExamplesScenario(examples);
  else if(portableReceipt)await openPortableScenario(portableReceipt);
  else if(process.argv.includes('--fence-spacing'))await fenceSpacingScenario();
  else if(process.argv.includes('--shelf-distribution'))await shelfDistributionScenario();
  else if(process.argv.includes('--stairs-distribution'))await stairDistributionScenario({
    cacheFault:options.includes('--damage-scene-cache')?'corrupt':options.includes('--missing-scene-cache')?'missing':null,
    exportProject:options.includes('--export-portable-project'),
    exportGameProp:options.includes('--export-game-prop'),
  });
  else {
  const seed=await backend.send({seed:true});
  rec('real-worker-seeded-verified-scene',seed);
  context=await createContext();
  let page=await context.newPage();
  await openProject(page);
  await call(page,'canvas_pcg_scene_open',seed);
  await call(page,'canvas_pcg_preview_layout',{projectId:seed.projectId,x:940,y:75,width:650,height:540});
  await modelReady(page);
  const software=await page.locator('[data-pcg-viewport-canvas]').evaluate(canvas=>{
    const gl=canvas.getContext('webgl2'),debug=gl.getExtension('WEBGL_debug_renderer_info');
    return debug?gl.getParameter(debug.UNMASKED_RENDERER_WEBGL):'';
  });
  assert.match(software,/SwiftShader/i);
  assert.equal(await page.getByLabel('位置 X（米）').count(),0);
  const firstColors=await colorSamples(page);
  assert.equal(firstColors.left+firstColors.right,0);
  const actions=[];
  const initialGeometry=await observeGeometry(seed);
  const pick=await pickLeft(page,initialGeometry,actions);
  assert.equal(await page.getByLabel('位置 X（米）').inputValue(),'-1.67');
  const selectedColors=await colorSamples(page);
  const cue=inspector(page).getByText('沿 X 轴移动部件',{exact:true});
  if(priorUi){
    assert.equal(selectedColors.left+selectedColors.right,0);
    assert.equal(await cue.count(),0);
  }else{
    await cue.waitFor();
    assert.equal(await inspector(page).getByText('本模型影响 · '+initialGeometry.binding.name,{exact:true}).count(),1);
    assert.equal(await leftNode(page).locator('[data-pcg-source="true"]').count(),0);
    assert.equal(await inspector(page).getByRole('button',{name:'展开节点图'}).getAttribute('aria-expanded'),'false');
    assert.ok(selectedColors.left>8&&selectedColors.right===0,JSON.stringify(selectedColors));
  }
  await snapshot(page,'01-verified-source.png');
  const before=await reopen(page,seed.projectId);
  await page.getByLabel('位置 X（米）').fill('-1.38');
  actions.push('填写 X');
  await page.getByRole('button',{name:'保存并重算'}).click();
  actions.push('点击保存并重算');
  await inspector(page).getByRole('status').filter({hasText:'实算 1 步 · 缓存复用 7 步'}).waitFor({timeout:30000});
  await modelReady(page);
  assert.equal(count('run'),4);
  const edited=await reopen(page,seed.projectId);
  assert.equal(edited.revision,before.revision+1);
  const original=shape(before), items=shape(edited);
  original.find(n=>n.id==='left-place').parameters.translation[0]=-1.38;
  assert.deepEqual(items,original);
  assert.deepEqual(edited.canvas.edges,before.canvas.edges);
  const savedColors=await colorSamples(page);
  if(!priorUi){
    assert.ok(savedColors.left>8&&savedColors.right===0,JSON.stringify(savedColors));
    assert.equal(savedColors.width,selectedColors.width);
    assert.equal(savedColors.height,selectedColors.height);
    assert.equal(savedColors.rightSignature,selectedColors.rightSignature);
    await step(page).waitFor();
  }
  const oldScene=evidence.requests.findLast(r=>r.path==='/api/pcg/scene-recover'&&r.status===200).sceneHash;
  const editedIdentity={projectId:seed.projectId,revision:edited.revision,sceneHash:oldScene};
  const editedGeometry=await observeGeometry(editedIdentity);
  assert.deepEqual(editedGeometry.binding,initialGeometry.binding);
  assert.ok(Math.abs(editedGeometry.center[0]-initialGeometry.center[0]-.29)<1e-5);
  assert.deepEqual(editedGeometry.center.slice(1),initialGeometry.center.slice(1));
  if(keepsSelection)await assertSelectedPart(page,editedGeometry);
  rec('same-source-stays-selected-after-save',{before:initialGeometry,after:editedGeometry,
    matchingUntouchedPixels:savedColors.rightSignature===selectedColors.rightSignature,
    selectionExistsWithoutReclick:await page.getByLabel('位置 X（米）').count()===1});
  await snapshot(page,'02-saved-new-scene.png');
  rec('one-real-step-recomputed', {software,pick,revision:edited.revision,unchangedEdges:edited.canvas.edges.length});
  const opened=await coldOpen(page,{actions});page=opened.page;
  await modelReady(page);
  const directColdSelection=await page.getByLabel('位置 X（米）').count()===1;
  assert.equal(directColdSelection,keepsSelection);
  if(keepsSelection){
    await step(page).waitFor();
    await assertSelectedPart(page,editedGeometry);
    assert.ok((await colorSamples(page)).left>8);
  }else{
    assert.equal((await colorSamples(page)).left,0);
    await pickLeft(page,editedGeometry,actions);
  }
  assert.equal(await page.getByLabel('位置 X（米）').inputValue(),'-1.38');
  assert.equal((await reopen(page,seed.projectId)).revision,edited.revision);
  rec('guided-task-without-low-level-nodes',{variant:priorUi?'previous':'guided',actions,
    actionCount:actions.length,failedClicks:actions.filter(action=>action.includes('未命中')),
    useDetails:false,beforePixels:selectedColors,afterPixels:savedColors,reopenedValue:-1.38,
    automaticColdSelection:directColdSelection,coldSelectionClicks:directColdSelection?0:1});
  if(!priorUi){
  // The advanced action opens the existing source step group, bound to the same X value.
  await inspector(page).getByRole('button',{name:'展开节点图'}).click();
  const sourceCard=leftNode(page).locator('[data-pcg-source="true"]');
  await sourceCard.waitFor();
  await sourceCard.getByText('-1.38 × 1.02 × 0 m',{exact:false}).first().waitFor();
  assert.equal(await sourceCard.getByRole('button',{name:'收起详情'}).getAttribute('aria-expanded'),'true');
  await snapshot(page,'06-source-details-on-demand.png');
  await inspector(page).getByRole('button',{name:'收起节点图'}).click();
  assert.equal(await sourceCard.count(),0);
  assert.equal(await page.getByLabel('位置 X（米）').inputValue(),'-1.38');
  rec('advanced-details-share-the-source-parameter');

  const oldModel=(await callScene('scene-open',editedIdentity)).json.model;
  blockedSave=true;
  await page.getByLabel('位置 X（米）').fill('-1.24');
  await page.getByRole('button',{name:'保存并重算'}).click();
  await inspector(page).getByRole('alert').filter({hasText:'保存尚未确认'}).waitFor();
  assert.equal((await reopen(page,seed.projectId)).revision,edited.revision);
  assert.equal(count('run'),4);
  assert.equal(count('scene-checkpoint'),1);
  rec('save-failure-left-disk-and-jobs-untouched',{revision:edited.revision});
  blockedPackaging=true;
  await inspector(page).getByRole('button',{name:'重试保存并重算'}).click();
  await inspector(page).getByRole('alert').filter({hasText:'参数已保存，几何包尚未更新'}).waitFor({timeout:30000});
  await panel(page).getByText('保留上次已验证模型', {exact:false}).waitFor();
  assert.equal(evidence.requests.findLast(r=>r.failPublish).status,503);
  assert.equal(count('scene-checkpoint'),2);
  assert.equal(count('run'),8);
  const saved=await reopen(page,seed.projectId);
  assert.equal(saved.revision,edited.revision+1);
  const expected=shape(edited);
  expected.find(n=>n.id==='left-place').parameters.translation[0]=-1.24;
  assert.deepEqual(shape(saved),expected);
  assert.deepEqual(saved.canvas.edges,before.canvas.edges);
  rec('package-rename-failed-after-durable-checkpoint',{revision:saved.revision,baseScene:oldScene,baseGlb:oldModel.sha256});

  // Fresh project store and runtime with no in-memory jobs or assets.
  const cold=await coldOpen(page,{forgetViewport:true});page=cold.page;
  const recovery=leftNode(page).getByRole('button',{name:'恢复已完成的几何包'});
  await recovery.waitFor();
  await leftNode(page).getByText('参数已保存，模型仍是旧版',{exact:true}).waitFor();
  await panel(page).getByText('正在预览旧版模型（修订 2）',{exact:false}).waitFor();
  assert.equal(await page.getByLabel('位置 X（米）').count(),0);
  if(keepsSelection){
    await assertSelectedPart(page,editedGeometry);
    assert.ok((await colorSamples(page)).left>8);
  }else assert.equal((await colorSamples(page)).left,0);
  rec('cold-start-discovers-recovery-before-any-viewport-tool');
  await call(page,'canvas_pcg_preview_layout',{projectId:seed.projectId,x:940,y:75,width:650,height:540});
  const recoveryArgs={projectId:seed.projectId,revision:saved.revision,sceneHash:oldScene};
  assert.equal((await callScene('scene-open',recoveryArgs)).status,409);
  const coldInfo=await callScene('scene-open',{...recoveryArgs,recoveryPreview:true});
  assert.equal(coldInfo.json.model.sha256,oldModel.sha256);
  assert.equal(coldInfo.json.model.sourceRevision,edited.revision);
  const taskList=await backend.send({path:'/api/pcg/tasks?'+new URLSearchParams({projectId:seed.projectId,nodeId:'left-place'}),method:'GET'});
  assert.deepEqual(taskList.json.tasks,[]);
  await snapshot(page,'03-cold-prior-model.png');
  rec('cold-restart-shows-saved-parameters-and-verified-prior-model',
      {oldPid:cold.oldPid,pid:backend.pid,jobCount:taskList.json.tasks.length,viewportPreferenceRestored:false});
  const finishCalls=count('scene-recover');
  await recovery.click({trial:true});
  await recovery.evaluate(button=>{button.click();button.click();});
  await panel(page).getByText('已恢复当前版本的模型。',{exact:true}).waitFor();
  await modelReady(page);
  assert.equal(count('scene-recover'),finishCalls+1);
  assert.equal(count('run'),8);
  const newScene=evidence.requests.findLast(r=>r.path==='/api/pcg/scene-recover'&&r.status===200).sceneHash;
  const recoveredGeometry=await observeGeometry({projectId:seed.projectId,revision:saved.revision,sceneHash:newScene});
  assert.deepEqual(recoveredGeometry.binding,initialGeometry.binding);
  assert.ok(Math.abs(recoveredGeometry.center[0]-editedGeometry.center[0]-.14)<1e-5);
  const directRecoverySelection=await page.getByLabel('位置 X（米）').count()===1;
  assert.equal(directRecoverySelection,keepsSelection);
  if(keepsSelection){
    await step(page).waitFor();
    await assertSelectedPart(page,recoveredGeometry);
    assert.ok((await colorSamples(page)).left>8);
  }
  else await pickLeft(page,recoveredGeometry);
  assert.equal(await page.getByLabel('位置 X（米）').inputValue(),'-1.24');
  const retry=await callScene('scene-recover',recoveryArgs);
  assert.equal(retry.json.sceneHash,newScene);
  assert.notEqual(retry.json.model.sha256,oldModel.sha256);
  assert.equal((await reopen(page,seed.projectId)).revision,saved.revision);
  for(const nodeId of ['left-place','right-place','base-place','rail-place']){
    const response=await backend.send({path:'/api/pcg/tasks?'+new URLSearchParams({projectId:seed.projectId,nodeId}),method:'GET'});
    assert.deepEqual(response.json.tasks,[]);
  }
  await snapshot(page,'04-recovered-current-model.png');
  rec('double-click-and-replay-reuse-completed-work',{revision:saved.revision,sceneHash:newScene,
    glb:retry.json.model.sha256,newJobs:0,recoveredGeometry,automaticRecoverySelection:directRecoverySelection});

  // The new checkpoint also covers a lost client acknowledgement after publish.
  const fresh=await coldOpen(page);page=fresh.page;
  const fromEarlierClient=await callScene('scene-open',{...recoveryArgs,recoveryPreview:true});
  assert.equal(fromEarlierClient.json.sceneHash,newScene);
  assert.equal(fromEarlierClient.json.recoveredFromSceneHash,oldScene);
  await modelReady(page);
  if(keepsSelection){
    await step(page).waitFor();
    await assertSelectedPart(page,recoveredGeometry);
  }
  else await pickLeft(page,recoveredGeometry);
  assert.equal(await page.getByLabel('位置 X（米）').inputValue(),'-1.24');
  assert.equal(await leftNode(page).getByRole('button',{name:'恢复已完成的几何包'}).count(),0);
  rec('recovered-scene-cold-reopens-editable',{oldPid:fresh.oldPid,pid:backend.pid,revision:saved.revision});

  if(keepsSelection){
    const replacement=await backend.send({replaceSelectedPart:true,projectId:seed.projectId,revision:saved.revision});
    const result=await callScene('scene-open',replacement);
    const reusedName=result.json.process.parts.find(part=>part.instanceName===recoveredGeometry.binding.instanceName);
    assert.equal(reusedName.nodeId,'right-place');
    assert.ok(!result.json.process.parts.some(part=>part.nodeId===recoveredGeometry.binding.nodeId));
    await call(page,'canvas_pcg_scene_open',replacement);
    await panel(page).getByText('36 面',{exact:false}).waitFor();
    await inspector(page).getByText('上次选中的部件在当前模型中不可定位。',{exact:true}).waitFor();
    assert.equal(await surface(page).getAttribute('data-pcg-selected-part'),null);
    assert.equal(await page.getByLabel('位置 X（米）').count(),0);
    const noTint=await colorSamples(page);
    assert.equal(noTint.left+noTint.right,0);
    await snapshot(page,'07-selected-part-removed.png');
    rec('removed-source-with-reused-name-does-not-select-neighbor',
      {previous:recoveredGeometry.binding,remainingName:reusedName,selected:null,newScene:replacement.sceneHash});
  }

  const oldFile=plainModelOverride||(await backend.send({plainGlbFixture:true})).file;
  const plainBytes=await readFile(oldFile);
  const oldHash=createHash('sha256').update(plainBytes).digest('hex');
  const plain=parseGlb(Uint8Array.from(plainBytes).buffer);
  const faces=plain.instances.reduce((sum, instance)=>sum+plain.meshes[instance.mesh].primitives
    .reduce((count, primitive)=>count+primitive.triangleCount,0),0);
  assert(faces>0);
  await panel(page).locator('input[type=file]').setInputFiles(oldFile);
  await panel(page).filter({hasText:'普通 GLB · 无可编辑工序'}).waitFor();
  await panel(page).getByText(`${faces.toLocaleString()} 面`,{exact:false}).waitFor();
  assert.equal(await inspector(page).count(),0);
  const ordinaryColors=await colorSamples(page);
  assert.equal(ordinaryColors.left+ordinaryColors.right,0);
  assert.equal((await reopen(page,seed.projectId)).revision,saved.revision);
  assert.equal(createHash('sha256').update(await readFile(oldFile)).digest('hex'),oldHash);
  await snapshot(page,'05-old-flat-glb.png');
  await page.getByRole('button',{name:'返回项目模型'}).click();
  await modelReady(page);
  await page.getByTitle('返回项目启动器',{exact:true}).click();
  await page.locator('.project-entry').filter({hasText:'PCG 工序检查器'}).waitFor();
  rec('plain-glb-readable-without-process-claim',{oldHash});
  }
  }
  assert.deepEqual(evidence.outside,[]);assert.deepEqual(evidence.pageErrors,[]);
  evidence.result='pass';
} catch(error){
  evidence.failure=error.stack;throw error;
} finally {
  await context?.close();await browser.close();await backend?.close();
  await writeFile(path.join(proof,'browser-receipt.json'),JSON.stringify(evidence,null,2));
}
