"""Unified Pixal3D contract with a real subprocess and lease, with CUDA never imported."""
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image
import native3d_pixal_unified as pixal
from gpu_lease import alive
from native3d_pixal_glb import inspect_glb
from project_api import ProjectAPI
from project_store import ProjectStore
from test_unified_h3_video import DEVICE, ROOT, VideoFixture, until
import video_workbench_launcher as host


class PixalEntries(VideoFixture):
    def configure(self):
        from gpu_lease import GpuLeases
        self.server.standalone_preview = True
        host.configure_generation(self.server, False, leases=GpuLeases(self.root / "leases", probe_legacy_comfy=False),
                                  device=lambda: DEVICE, path=self.root / "queue.json")
        self.q = self.server.queue_manager
        self.addCleanup(self.q.stop)
        self.addCleanup(self.server.native3d_jobs.close)
        self.driver3d = self.q.drivers["native3d"]
        self.driver3d.pixal_worker_path = ROOT / "tests/pixal_mv_cpu_worker.py"
        self.q.start()

    def setup_views(self):
        pid = self.store.create("Synthetic Pixal CPU contract")["id"]
        self.store.open(pid)
        frames, nodes, paths = [], [], []
        for i, name in enumerate(pixal.NAMES):
            image = Image.new("RGBA", (8, 8))
            image.putpixel((i, i), (25, i+34, 89, 255))
            stream = io.BytesIO()
            image.save(stream, format="PNG")
            stream.seek(0)
            asset = self.store.put_asset(pid, f"view-{i}.png", stream, "image/png")["asset"]
            paths.append(asset["path"])
            nodes.append(dict(id=f"view-{i}", type="media", position=dict(x=0,y=100*i),
                              data=dict(kind="image", assetPath=asset["path"])))
            frames.append(dict(name=name, sourceSha256=asset["sha256"], transform_matrix=[
                [1,0,0,i+1],[0,1,0,0],[0,0,1,4],[0,0,0,1]
            ]))
        self.cam = dict(camera_angle_x=0.35, mesh_scale=0.65, frames=frames)
        self.runtime = dict(common=dict(hfHome=str(self.root), control=str(self.root)), setup={},
                            pythonExecutable=sys.executable, timeoutSeconds=50)
        self.config_id = "a"*64
        self.other_calibrations = {}
        doc=self.store.get(pid)
        doc["canvas"].update(nodes=[*nodes, dict(id="surface",type="native3d",position=dict(x=340,y=60),
            data=dict(operation=pixal.OPERATION, title="Pixal3D · 校准六视角", adapterId=pixal.ADAPTER,
                      nativeParameters=dict(multiView=True,outputMode="textured")))],edges=[])
        self.store.save(pid,doc,doc["revision"])
        return pid, paths

    def fake_config(self, pid):
        return self.runtime, {pid:self.cam, **self.other_calibrations}, self.config_id

    def saved_request(self, pid, paths):
        doc=self.store.get(pid)
        node=next(n for n in doc["canvas"]["nodes"] if n["id"]=="surface")
        config_id = pixal.project_identity(self.config_id,pid,pixal._calibration({pid:self.cam},pid))
        workflow=dict(operation=pixal.OPERATION,adapterId=pixal.ADAPTER,configId=config_id,
                      sourceAssetPath=paths[0],viewAssetPaths=paths,parameters=pixal.parameters({}))
        node["data"]["nativeRun"]={**workflow, "sourceId":"view-0","opId":"test-request"}
        doc["canvas"]["edges"]=[dict(id=f"edge-{i}",source=f"view-{i}",sourceHandle="ref",target="surface",
            targetHandle=port) for i,port in enumerate(pixal.PORTS)]
        self.store.save(pid,doc,doc["revision"])
        return dict(executor="native3d", projectId=pid, nodeId=node["id"], requestId="test-request",workflow=workflow)

    @unittest.skipUnless(os.environ.get("H3_TEST_DIST_DIR"), "set H3_TEST_DIST_DIR to the 0.1.0 build")
    def test_visible_button_and_agent_keep_result_and_cold_reopen(self):
        pid, paths = self.setup_views()
        with patch.object(pixal, "configuration", side_effect=ValueError("测试缺失依赖")):
            denied = self.entry("browser-3d-pixal-missing",project_id=pid)
            self.assertEqual(denied["submitted"],0)
            self.assertEqual(len(self.q.jobs),0)
        with patch.object(pixal, "configuration", side_effect=lambda _: self.fake_config(pid)):
            initial = self.entry("browser-3d-pixal-original", project_id=pid)
            repeat = self.entry("browser-3d-pixal-agent", project_id=pid)
            self.assertNotEqual(initial["job"],repeat["job"])
            bound = [row["workflow"] for row in self.posts]
            self.assertEqual(len(bound), 2)
            self.assertEqual(bound[0],bound[1])
            self.assertEqual(bound[0]["viewAssetPaths"],paths)
            self.assertEqual(self.route("POST","/api/queue",self.posts[-1])[1]["id"], repeat["job"])
            self.assertEqual(len(self.q.jobs),2)
            saved = self.store.get(pid)
            old = next(n["data"]["nativeOutputRecords"] for n in saved["canvas"]["nodes"] if n["id"]=="surface")
            self.assertEqual([item["jobId"] for item in old],[initial["job"],repeat["job"]])
            archived = old[0]["data"]["assetPath"]
            # An older project-local Pixal card has a legacy job ID and already stored bytes.
            saved["canvas"]["nodes"].append(dict(id="legacy-pixal",type="native3d",position=dict(x=730,y=90),data=dict(
                title="已保存的旧 Pixal",status="completed",operation="image_to_3d",adapterId=pixal.ADAPTER,
                nativeJobId="n3d_"+"f"*32,nativeDeliveredJobId="n3d_"+"f"*32,nativeParameters={"multiView":False},
                assetPath=archived,proxyAssetPath=archived,resultAssetPath=archived,
            )))
            self.store.save(pid,saved,saved["revision"])
            (self.root/"fail").touch()
            bad = self.entry("browser-3d-pixal-agent-fail", project_id=pid)
            failure_canvas = self.store.get(pid)["canvas"]
            failure_node = next(n["data"] for n in failure_canvas["nodes"] if n["id"]=="surface")
            self.assertEqual(failure_node["status"],"failed")

            self.q.stop()
            self.store.close()
            self.store = ProjectStore(self.root / "projects")
            self.addCleanup(self.store.close)
            self.server.project_store, self.server.project_api = self.store, ProjectAPI(self.store)
            self.store.open(pid)
            self.configure()
            reopened = self.entry("browser-3d-pixal-reopen", project_id=pid,
                                  job={"legacyAsset":archived,"failedJob":bad["job"]})
            self.assertEqual((reopened["submitted"],reopened["forbidden"]), (0,[]))
            again = next(n["data"]["nativeOutputRecords"] for n in self.store.get(pid)["canvas"]["nodes"]
                         if n["id"]=="surface")
            self.assertEqual(old,again)
            self.assertEqual(len(self.q.jobs),3)
            self.assertEqual(self.q.get(bad["job"])["status"],"error")
        self.assertEqual(self.legacy.call_count,0)
        self.assertEqual(self.http.call_count,0)
        (self.root/"pixal-browser.json").write_text(json.dumps(dict(
            inputPaths=paths, button=initial, agent=repeat, rejected=denied, failed=bad, reopened=reopened,
            transportMatches=True, previousOutputsRetained=True, worker="CPU fixture",
        ),indent=2),encoding="utf-8")

    def test_preflight_deduplicates_and_rejects_changed_config_or_input(self):
        pid, paths = self.setup_views()
        body = self.saved_request(pid,paths)
        original_worker = self.driver3d.pixal_worker_path
        self.driver3d.pixal_worker_path = self.root / "missing-pixal-worker.py"
        try:
            code, reason = self.route("POST", "/api/queue", body)
            self.assertEqual(code, 400)
            self.assertIn("缺少本地 Pixal3D 执行入口", reason["message"])
            self.assertEqual(len(self.q.jobs), 0)
        finally:
            self.driver3d.pixal_worker_path = original_worker
        denied, error = self.route("POST", "/api/native3d/jobs", body)
        self.assertEqual((denied, error["code"]), (409, "PREVIEW_UNAVAILABLE"))
        denied, error = self.route("GET", "/api/comfy/view?filename=model.glb")
        self.assertEqual((denied, error["code"]), (409, "PREVIEW_UNAVAILABLE"))
        for message in ("缺少纹理权重", "缺少 natten 依赖"):
            with patch.object(pixal,"configuration",side_effect=ValueError(message)):
                status, data = self.route("POST","/api/queue",body)
                self.assertEqual(status,400)
                self.assertIn(message,data["message"])
                self.assertEqual(len(self.q.jobs),0)
        with patch.object(pixal,"configuration",side_effect=lambda _: self.fake_config(pid)):
            changed=copy.deepcopy(body)
            changed["workflow"]["configId"]="b"*64
            self.assertEqual(self.route("POST","/api/queue",changed)[0],400)
            invalid=copy.deepcopy(body)
            invalid["workflow"]["viewAssetPaths"][1:3]=reversed(paths[1:3])
            doc=self.store.get(pid)
            next(n for n in doc["canvas"]["nodes"] if n["id"]=="surface")["data"]["nativeRun"]["viewAssetPaths"]=invalid["workflow"]["viewAssetPaths"]
            self.store.save(pid,doc,doc["revision"])
            self.assertIn("校准",self.route("POST","/api/queue",invalid)[1]["message"])
            body=self.saved_request(pid,paths)
            route = "/api/native3d/capabilities?projectId=" + pid
            before = self.route("GET",route)[1]["operations"][pixal.OPERATION]["configId"]
            self.other_calibrations["another-project"] = {**self.cam,"mesh_scale":0.75}
            after = self.route("GET",route)[1]["operations"][pixal.OPERATION]["configId"]
            self.assertEqual(before,after)
            self.assertEqual(after,body["workflow"]["configId"])
            self.q.pause(True)
            code, accepted = self.route("POST","/api/queue",body)
            self.assertEqual(code,201)
            self.assertEqual(self.route("POST","/api/queue",body)[1]["id"],accepted["id"])
            self.assertEqual(len(self.q.jobs),1)
            self.cam["mesh_scale"] = 0.75
            self.q.pause(False)
            self.wait_job(accepted["id"],"error")
            self.assertFalse((self.root/"worker.json").exists())

    def test_standalone_cpu_asset_precheck_does_not_submit_incompatible_glb(self):
        from tests.pixal_mv_cpu_worker import fixture_glb

        pid, _ = self.setup_views()
        path = self.root / 'valid.glb'
        fixture_glb(path, 7)
        raw = path.read_bytes()
        size = struct.unpack_from('<I', raw, 12)[0]
        base = json.loads(raw[20:20 + size])
        route = '/api/native3d/processing/jobs'
        status, capabilities = self.route('GET', '/api/native3d/capabilities?projectId=' + pid)
        self.assertEqual(status, 200)
        self.assertTrue(capabilities['processingEnabled'])
        self.assertEqual(set(capabilities['operations']), {'image_to_3d', 'analyze', 'inspect_fbx'})
        responses = []
        for materials, primitives in ((2, 1), (1, 2), (2, 2)):
            doc = copy.deepcopy(base)
            if materials > 1:
                doc['materials'].append({})
            if primitives > 1:
                doc['meshes'][0]['primitives'].append(copy.deepcopy(doc['meshes'][0]['primitives'][0]))
            if materials > 1:
                doc['meshes'][0]['primitives'][-1]['material'] = 1
            data = json.dumps(doc).encode()
            data += b' ' * (-len(data) % 4)
            content = struct.pack('<4sIIII', b'glTF', 2, len(raw) - size + len(data), len(data), 0x4e4f534a)
            content += data + raw[20 + size:]
            asset = self.store.put_asset(pid, 'incompatible.glb', io.BytesIO(content))['asset']
            status, response = self.route('POST', route, {
                'projectId': pid, 'nodeId': 'surface', 'opId': f'precheck-{materials}-{primitives}',
                'operation': 'analyze', 'source': {'assetPath': asset['path']}, 'parameters': {},
            })
            self.assertEqual(status, 422)
            self.assertEqual(response['code'], 'NATIVE3D_SOURCE_INCOMPATIBLE')
            self.assertEqual(response['details'], {
                'materialCount': materials, 'primitiveCount': primitives, 'meshCount': 1,
            })
            self.assertIn(f'材质 {materials} 个', response['message'])
            self.assertIn(f'primitive {primitives} 个', response['message'])
            responses.append({'asset': asset['path'], 'status': status, 'response': response})
        (self.root / 'glb-preflight.json').write_text(json.dumps(responses, ensure_ascii=False, indent=2), encoding='utf-8')
        if os.environ.get('H3_TEST_DIST_DIR'):
            doc = self.store.get(pid)
            doc['canvas'].update(nodes=[dict(id='surface', type='native3d', position={'x':100,'y':100},
                data=dict(operation='analyze', title='不兼容 CPU 模型', kind='model', assetPath=asset['path'],
                          nativeImportedOnly=True, status='idle', nativeParameters={}))], edges=[])
            self.store.save(pid, doc, doc['revision'])
            with patch.dict(os.environ, {'H3_NATIVE3D_PYTHON': sys.executable}), \
                 patch.object(self.server.native3d_jobs, '_probe', return_value=[]):
                receipt = self.entry('browser-3d-pixal-cpu-preflight', project_id=pid)
            self.assertEqual(receipt['submitted'], 1)
            (self.root / 'glb-browser.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding='utf-8')
        self.assertEqual(self.server.native3d_jobs.list(pid), [])
        self.assertEqual(self.q.jobs, [])

    def test_cancel_holds_real_lease_until_cpu_subprocess_exits(self):
        pid, paths = self.setup_views()
        body = self.saved_request(pid,paths)
        (self.root/"hold").touch()
        with patch.object(pixal,"configuration",side_effect=lambda _: self.fake_config(pid)):
            code, job = self.route("POST","/api/queue",body)
            self.assertEqual(code,201)
            worker=self.root/"worker.json"
            until(worker.is_file)
            identity=json.loads(worker.read_bytes())
            self.assertTrue(alive(identity))
            lease = self.q.leases
            with lease._row(DEVICE) as (_, row):
                self.assertEqual((row["phase"],row["worker"],row["owner"]["jobId"]),("worker",identity,job["id"]))
            self.assertEqual(self.route("POST","/api/queue/"+job["id"]+"/cancel")[0],200)
            until((self.root/"cancel-seen").is_file)
            self.assertTrue(alive(identity))
            self.assertNotEqual(self.q.get(job["id"])["status"],"cancelled")
            contender,_=lease.claim(DEVICE,{"jobId":"test-contender"},probe_legacy_comfy=False)
            self.assertIsNone(contender)
            (self.root/"exit-now").touch()
            self.wait_job(job["id"],"cancelled")
            self.assertFalse(alive(identity))
            self.assertFalse(lease.has_owner(DEVICE))
            self.assertFalse(list(self.driver3d.root.glob("*/delivery.json")))

    def test_rejects_wrong_result_ownership_before_publication(self):
        pid, paths = self.setup_views()
        body = self.saved_request(pid,paths)
        (self.root/"wrong-result").touch()
        with patch.object(pixal,"configuration",side_effect=lambda _: self.fake_config(pid)):
            code, job=self.route("POST","/api/queue",body)
            self.assertEqual(code,201)
            self.wait_job(job["id"],"error")
            self.assertIn("回执不匹配",self.q.get(job["id"])["error"]["message"])
            self.assertEqual(self.route("GET","/api/native3d/jobs/"+job["id"]+"/files/model.glb")[0],404)
            self.assertFalse(self.q.leases.has_owner(DEVICE))


class PixalValidation(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("REFMUSE_TEST_PIXAL_GLB"),"requires retained old Pixal3D GLB")
    def test_read_historical_output_without_reexporting(self):
        path=Path(os.environ["REFMUSE_TEST_PIXAL_GLB"])
        expected="a77dfd440cde916632c2f125c3572048408c1ad1ed99feb4e53aa12d8624cabf"
        before=hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(before,expected)
        report=inspect_glb(path)
        self.assertEqual((report["triangles"],report["materialCount"]),(962988,1))
        self.assertEqual(set(report["materials"]["0"]),{"baseColor","metallicRoughness"})
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),expected)

    def test_missing_weight_and_dependency_readiness_checks_real_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            raw = b"synthetic, no model"
            digest = hashlib.sha256(raw).hexdigest()
            weights = {
                "GEOMETRY": {name: (len(raw), digest) for name in pixal.GEOMETRY},
                "TEXTURE": {name: (len(raw), digest) for name in pixal.TEXTURE},
                "DECODERS": {name: (len(raw), digest) for name in pixal.DECODERS},
            }
            with patch.multiple(pixal, **weights, DINO_BYTES=len(raw), ENTRY_SHA=digest, PIPELINE_SHA=digest):
                files = ["inference_mv.py", "pipeline_mv.json", "hubconf.py", "pixal3d/pipelines/__init__.py", "naf.bin"]
                dino = "hub/models--camenduru--dinov3-vitl16-pretrain-lvd1689m"
                snapshot = f"{dino}/snapshots/{pixal.DINO_REVISION}"
                files.extend([f"{snapshot}/config.json", f"{snapshot}/model.safetensors"])
                for group in weights.values():
                    for weight in pixal._rows(group):
                        files.extend([weight["path"], str(Path(weight["path"]).with_suffix(".json"))])
                for filename in files:
                    path = root / filename
                    path.parent.mkdir(parents=True,exist_ok=True)
                    path.write_bytes(raw)
                (root / dino / "refs").mkdir()
                (root / dino / "refs/main").write_text(pixal.DINO_REVISION,encoding="ascii")
                exe = str(Path(sys.executable).resolve())
                common = dict(pythonExecutable=exe,sourceDirectory=folder,sourceRevision=pixal.SOURCE_REVISION,
                              hfHome=folder,nafDirectory=folder,nafCheckpoint=str(root/"naf.bin"),
                              nafCheckpointSha256=pixal.NAF_SHA)
                config = dict(modelDirectory=folder,modelRevision=pixal.MODEL_REVISION,inferenceSha256=digest,
                              pipelineSha256=digest,weights=pixal._rows(pixal.GEOMETRY),textureWeight=pixal._rows(pixal.TEXTURE)[0])
                host = Mock()
                host._comfy_python.return_value=False
                host.config.return_value={"pixal3D":common,"pixal3DMV":config}
                host._probe.return_value=[]
                self.assertTrue(pixal.capability(host)["ready"])
                (root/config["textureWeight"]["path"]).write_bytes(b"partial")
                rejected=pixal.capability(host)
                self.assertFalse(rejected["ready"])
                self.assertIn("不完整",rejected["reason"])
                (root/config["textureWeight"]["path"]).write_bytes(raw)
                host._probe.return_value=["Missing dependency: natten"]
                rejected=pixal.capability(host)
                self.assertFalse(rejected["ready"])
                self.assertIn("natten",rejected["reason"])

    def test_rejects_invalid_png_and_calibration(self):
        with tempfile.TemporaryDirectory() as folder:
            image=Path(folder)/"opaque.png"
            Image.new("RGBA",(8,8),(1,2,3,255)).save(image)
            with self.assertRaisesRegex(ValueError,"透明背景"):
                pixal._png(image,hashlib.sha256(image.read_bytes()).hexdigest())
            with self.assertRaisesRegex(ValueError,"不一致"):
                pixal._png(image,"0"*64)
        for value in (float("nan"),False,0,4):
            with self.subTest(value=value),self.assertRaises(ValueError):
                pixal._calibration({"test":dict(camera_angle_x=value,mesh_scale=1,frames=[])},"test")
