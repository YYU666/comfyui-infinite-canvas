"""Browser test transport to the real local PCG/Project handlers. No HTTP listener."""
from base64 import b64decode
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4
from unittest.mock import patch

repo, proof, projects = map(Path, sys.argv[1:4])
os.environ['H3_WORKBENCH_RUNTIME_DIR'] = str(proof / 'runtime')
sys.path.insert(0,str(repo))
from project_store import ProjectStore
from project_api import ProjectAPI
from pcg_api import PCGAPI
from pcg_runtime import HANDLE
from pcg_scene import SceneStore
from pcg_scene_cache import cache_slot
from pcg_export import export_glb
from pcg_geometry import evaluate

store=ProjectStore(projects)
projects_api=ProjectAPI(store)
pcg=PCGAPI(store)

class Handler:
    def __init__(self,req,output):
        self.path=req['path']
        self.command=req['method']
        body=b64decode(req['bodyBase64'],validate=True) if 'bodyBase64' in req else req.get('body','').encode()
        self.headers={'Content-Length':str(len(body))}
        if req.get('ifMatch'):
            self.headers['If-Match'] = req['ifMatch']
        if req.get('contentType'):
            self.headers['Content-Type']=req['contentType']
        self.rfile=io.BytesIO(body)
        self.wfile=output
        self.reply={'headers':{}}

    def send_json(self,status,payload):
        self.send_response(status);self.reply['json']=payload

    def send_response(self,status):
        self.reply['status']=status

    def send_header(self,key,value):
        self.reply['headers'][key]=str(value)

    def end_headers(self):
        pass


def seed():
    graph={'nodes':[],'edges':[],'viewport':{'x':55,'y':50,'zoom':0.74}}
    names=[('base','围栏底梁',[3.9,.22,.54],[0,.11,0]),
           ('left','左立柱',[.27,1.6,.28],[-1.67,1.02,0]),
           ('right','右立柱',[.27,1.6,.28],[1.67,1.02,0]),
           ('rail','横栏',[3.32,.18,.12],[0,1.02,.2])]
    for i,(key,title,size,position) in enumerate(names):
        for id_,op,params,x,suffix in ((key+'-shape','primitive',{'kind':'box','size':size},40,'形体'),
            (key+'-place','transform',{'translation':position},500,'定位')):
            graph['nodes'].append({'id':id_,'type':'pcg','position':{'x':x,'y':i*308+24},'data':{
                'title':title+suffix,'descriptorId':'refmuse.pcg.'+op,'descriptorVersion':1,'operationVersion':1,'parameters':params}})
        graph['edges'].append({'id':key+'-geometry','source':key+'-shape','sourceHandle':'geometry',
                               'target':key+'-place','targetHandle':'geometry','type':'default'})
    doc=store.create('PCG 工序检查器 · 围栏验收',graph,'blank')
    return assemble(doc['id'],doc['revision'],[(name,name+'-place') for name,*_ in names])


def seed_shelf():
    # Reuse the accepted whole-board recipe inputs and dimensions. The array
    # node itself is created through the normal canvas menu in the browser.
    fixture = os.environ.get('H3_PCG_SHELF_RECIPE')
    if fixture:
        recipe = json.loads(Path(fixture).read_text(encoding='utf-8'))['recipe']
        assert recipe['schema'] == 'refmuse.modeling.recipe' and recipe['version'] == 2 and recipe['asset'] == 'shelf'
        feet, uprights, decks = (step['parameters'] for step in recipe['nodes'])
        assert decks['rule'] == 'whole'
    else:
        feet = {'width': 1.2, 'depth': .54, 'height': .095}
        uprights = {'height': 1.68, 'section': .085}
        decks = {'levels': 3, 'thickness': .048}
    width, depth, base = (feet[key] for key in ('width','depth','height'))
    height, section = (uprights[key] for key in ('height','section'))
    thickness = decks['thickness']
    dx, dz = (width-section)/2, (depth-.16)/2
    graph = {'nodes': [], 'edges': [], 'viewport': {'x': 50, 'y': 40, 'zoom': .75}}

    def step(node, title, op, parameters, x, y, source=None):
        graph['nodes'].append({'id':node,'type':'pcg','position':{'x':x,'y':y},'data':{
            'title':title,'descriptorId':'refmuse.pcg.'+op,
            'descriptorVersion':1,'operationVersion':1,'parameters':parameters}})
        if source:
            graph['edges'].append({'id':node+'-source','source':source,'sourceHandle':'geometry',
                                   'target':node,'targetHandle':'geometry','type':'default'})

    step('base-shape','底梁形体','primitive',{'kind':'box','size':[width,base,.16]},40,40)
    step('base-place','底梁定位','transform',{'translation':[0,base/2,-dz]},440,40,'base-shape')
    step('base-group','两根底梁','mirror',{'axis':'z','offset':0,'keepOriginal':True},840,40,'base-place')
    step('post-shape','支柱形体','primitive',{'kind':'box','size':[section,height,section]},40,300)
    step('post-place','支柱定位','transform',{'translation':[-dx,base+height/2,-dz]},440,300,'post-shape')
    step('post-row','同侧支柱','mirror',{'axis':'x','offset':0,'keepOriginal':True},840,300,'post-place')
    step('post-group','四根支柱','mirror',{'axis':'z','offset':0,'keepOriginal':True},1240,300,'post-row')
    step('deck-shape','整块层板形体','primitive',{'kind':'box','size':[width-2*section,thickness,depth]},40,570)
    step('deck-place','层板基准','transform',{'translation':[0,base+thickness/2,0]},440,570,'deck-shape')
    doc = store.create('PCG 工序检查器 · 模块层架', graph, 'blank')
    return {'projectId':doc['id'],'revision':doc['revision'],'span':height-thickness,
            'count':decks['levels'],'base':base,'height':height,'thickness':thickness,
            'postX':dx,'postFront':dz+section/2,'depth':depth}


def seed_stairs():
    graph = {'nodes': [], 'edges': [], 'viewport': {'x': 55, 'y': 40, 'zoom': .74}}
    span, rise = 1.8, .8
    depth, thickness, width, first_y = .38, .08, 1.12, .16

    def step(node, title, operation, parameters, x, y, source=None):
        graph['nodes'].append({
            'id': node, 'type': 'pcg', 'position': {'x': x, 'y': y},
            'data': {'title': title, 'descriptorId': 'refmuse.pcg.' + operation,
                     'descriptorVersion': 1, 'operationVersion': 1, 'parameters': parameters},
        })
        if source:
            graph['edges'].append({
                'id': node + '-input', 'source': source, 'sourceHandle': 'geometry',
                'target': node, 'targetHandle': 'geometry', 'type': 'default',
            })

    def box(key, title, size, translation, y, rotation=None):
        step(key + '-shape', title + '形体', 'primitive', {'kind': 'box', 'size': size}, 40, y)
        params = {'translation': translation}
        if rotation:
            params['rotation'] = rotation
        step(key + '-place', title, 'transform', params, 440, y, key + '-shape')

    box('entry', '入口基座', [.43, .24, width], [-.025, .12, 0], 30)
    box('landing', '上层平台', [.42, .24, width], [span + .025, first_y + rise - .08, 0], 265)
    box('beam', '侧梁定位', [math.hypot(span, rise), .16, .11], [span / 2, first_y + rise / 2 - .15, -.4],
        500, [0, 0, math.atan2(rise, span)])
    step('beam-pair', '两根侧梁', 'mirror', {'axis': 'z', 'offset': 0, 'keepOriginal': True}, 840, 500, 'beam-place')
    box('tread', '水平踏板基准', [depth, thickness, width], [0, first_y, 0], 735)
    project = store.create('PCG 工序检查器 · 模块化台阶', graph, 'blank')
    return {'projectId': project['id'], 'span': span, 'rise': rise, 'count': 3,
            'depth': depth, 'thickness': thickness, 'width': width, 'firstY': first_y}


def assemble(project,revision,parts):
    archive=[]
    for name,node_id in parts:
        submitted=pcg.runtime.run({'projectId':project,'revision':revision,'nodeId':node_id,
            'descriptorVersion':1,'operationVersion':1,'runId':uuid4().hex})
        handle={key:submitted[key] for key in HANDLE}
        for _ in range(6):
            waited=pcg.runtime.wait({**handle,'timeoutMs':2000})['task']
            if waited['status'] not in ('queued','running'):
                break
        if waited['status']!='succeeded':
            raise RuntimeError(str(waited.get('error') or waited['status']))
        artifact=next(item for item in waited['result']['assets'] if item['format']=='glb' and item['role']=='model')
        model=artifact['artifactId']
        archive.append({'name':name,'handle':handle,'model':model,'artifacts':[model]})
    packed=SceneStore(pcg.runtime).save({'projectId':project,'revision':revision,'sceneId':'fence-inspector','sources':archive})
    return {'projectId':project,'revision':revision,'sceneHash':packed['sceneHash']}

def handle(req):
    if req.get('plainGlbFixture'):
        mesh = evaluate('primitive', {'kind': 'box', 'size': [1, .8, .4]}, {})['geometry']
        output = proof / 'plain-fixture.glb'
        output.write_bytes(export_glb(mesh))
        return {'file': str(output)}
    if req.get('shelf'):
        return seed_shelf()
    if req.get('stairs'):
        return seed_stairs()
    if req.get('sceneCacheFault'):
        scene = SceneStore(pcg.runtime)
        directory, manifest = scene._stored_manifest(req['projectId'], req['sceneHash'])
        path, _ = cache_slot(directory.parents[2], req['projectId'], manifest['sceneId'])
        original = path.read_bytes()
        fault = req['sceneCacheFault']
        if fault == 'corrupt':
            offset = len(original) // 2
            path.write_bytes(original[:offset] + bytes([original[offset] ^ 1]) + original[offset + 1:])
        elif fault == 'missing':
            path.unlink()
        else:
            raise ValueError('unknown cache test fault')
        return {'fault': fault, 'sha256': hashlib.sha256(original).hexdigest(), 'bytes': len(original)}
    if req.get('blankFence'):
        project = store.create('PCG 工序检查器 · 围栏间距')
        return {'projectId': project['id'], 'revision': project['revision']}
    if req.get('seed'):
        return seed()
    if req.get('replaceSelectedPart'):
        return assemble(req['projectId'],req['revision'],
                        [('base','base-place'),('left','right-place'),('rail','rail-place')])
    path=urlsplit(req['path']).path
    method=req['method']
    with tempfile.NamedTemporaryFile(mode='wb',dir=proof,suffix='.frame',delete=False) as output:
        handler=Handler(req,output)
        if path.startswith('/api/projects'):
            assert getattr(projects_api,'handle_'+method.lower())(handler,path)
        elif path.startswith('/api/pcg'):
            if req.get('failPublish') and path == '/api/pcg/scene-recover':
                real_replace = os.replace
                def fail_scene_rename(source, target):
                    if Path(source).name.startswith('.scene-'):
                        raise OSError('isolated fixture: cannot publish scene directory')
                    return real_replace(source, target)
                with patch('pcg_scene.os.replace', side_effect=fail_scene_rename):
                    assert pcg.handle(handler,method,path)
            else:
                assert pcg.handle(handler,method,path)
        else:
            raise ValueError('out-of-fixture route')
    if 'json' not in handler.reply:
        handler.reply['file']=output.name
    else:
        Path(output.name).unlink()
    return handler.reply

try:
    for line in sys.stdin:
        try:
            print(json.dumps({'ok':handle(json.loads(line))},ensure_ascii=True),flush=True)
        except Exception as exc:
            print(json.dumps({'error':str(exc)},ensure_ascii=True),flush=True)
finally:
    pcg.close()
    store.close()
