import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from native3d_jobs import Native3DJobs, validate_parameters
from project_store import ProjectStore, StoreError

class Native3DJobsTests(unittest.TestCase):
    def test_failed_uv_diagnostic_png_whitelist_and_identity(self):
        import base64
        job_id='n3d_'+'d'*32
        job={'id':job_id,'projectId':self.doc['id'],'nodeId':'failed_uv','operation':'uv','status':'failed'}
        self.jobs.jobs[job_id]=job
        output=self.root/'jobs'/job_id/'output';output.mkdir(parents=True)
        png=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jr1sAAAAASUVORK5CYII=')
        (output/'uv-rejected-atlas.png').write_bytes(png)
        (output/'uv-rejected-checker.png').write_bytes(png)
        report=output/'uv-rejected-report.json'
        report.write_text(json.dumps({'status':'rejected_needs_review','acceptedUV':False,'bakeAllowed':False}))
        self.assertEqual(self.jobs.diagnostic_preview(job_id,'layout',self.doc['id'],'failed_uv').name,'uv-rejected-atlas.png')
        self.assertEqual(self.jobs.diagnostic_preview(job_id,'checker',self.doc['id'],'failed_uv').name,'uv-rejected-checker.png')
        for mode,project,node in [('layout','prj_other','failed_uv'),('layout',self.doc['id'],'wrong'),('../request.json',self.doc['id'],'failed_uv')]:
            with self.assertRaises(StoreError):self.jobs.diagnostic_preview(job_id,mode,project,node)
        for key,value in [('operation','bake'),('status','succeeded')]:
            original=job[key];job[key]=value
            with self.assertRaises(StoreError):self.jobs.diagnostic_preview(job_id,'layout',self.doc['id'],'failed_uv')
            job[key]=original
        report.write_text(json.dumps({'status':'rejected_needs_review','acceptedUV':True,'bakeAllowed':False}))
        with self.assertRaises(StoreError):self.jobs.diagnostic_preview(job_id,'layout',self.doc['id'],'failed_uv')
        self.assertEqual(job['status'],'failed');self.assertNotIn('result',job)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = ProjectStore(self.root / 'projects')
        self.doc = self.store.create('fixture')
        self.asset = self.store.put_asset(self.doc['id'], 'fixture.obj', io.BytesIO(b'v 0 0 0\n'))['asset']
        self.config = self.root / 'native3d-config.json'
        self.config.write_text(json.dumps({'pythonExecutable':sys.executable}))
        self.engine = self.root / 'engine.py'
        self.engine.write_text("import argparse,json,pathlib,time\np=argparse.ArgumentParser();p.add_argument('--request');p.add_argument('--output');a=p.parse_args();r=json.load(open(a.request));o=pathlib.Path(a.output)\nif r['nodeId']=='sleep': time.sleep(20)\n(o/'mesh.obj').write_text('v 0 0 0');(o/'result.json').write_text(json.dumps({'metadata':{},'quality':{},'files':[{'name':'mesh.obj','role':'model','mime':'text/plain'}],'warnings':[]}))\n")
        self.jobs = Native3DJobs(self.root / 'jobs', self.store, self.config, self.engine, autostart=False)
        self.jobs._probe = lambda python, modules: []
        self.payload = {'opId':'test_1','projectId':self.doc['id'],'nodeId':'node_1','operation':'analyze','source':{'assetPath':self.asset['path']},'parameters':{}}
    def tearDown(self):
        self.jobs.close()
        self.store.close()
        self.temp.cleanup()
    def test_snapshot_idempotence_and_project_unchanged(self):
        before = self.store.get(self.doc['id'])
        job = self.jobs.submit(self.payload)
        self.assertEqual(job['id'], self.jobs.submit(self.payload)['id'])
        self.assertEqual(before, self.store.get(self.doc['id']))
        self.assertEqual(self.asset['sha256'], job['source']['sha256'])
        self.payload['nodeId'] = 'different'
        with self.assertRaises(StoreError) as error:
            self.jobs.submit(self.payload)
        self.assertEqual(409,error.exception.status)
    def test_source_traversal_and_hash(self):
        self.payload['source']['assetPath'] = 'assets/../../evil.obj'
        with self.assertRaises(StoreError): self.jobs.submit(self.payload)
        self.payload['source'] = {'assetPath':self.asset['path'],'sha256':'0'*64}
        with self.assertRaises(StoreError): self.jobs.submit(self.payload)
    def test_result_and_file_allowlist(self):
        job = self.jobs.submit(self.payload)
        self.jobs._run(self.jobs.jobs[job['id']])
        done = self.jobs.get(job['id'])
        self.assertEqual('succeeded', done['status'],done)
        self.assertTrue(self.jobs.output_file(job['id'],'mesh.obj').is_file())
        with self.assertRaises(StoreError): self.jobs.output_file(job['id'],'../request.json')
        with self.assertRaises(StoreError): self.jobs.output_file(job['id'],'result.json')

    def test_fbx_runtime_gate_and_immutable_snapshot(self):
        asset = self.store.put_asset(self.doc['id'], 'fixture.fbx', io.BytesIO(b'opaque FBX asset'))['asset']
        self.payload['source'] = {'assetPath': asset['path']}
        with patch('native3d_jobs.fbx_capabilities', return_value={'available': False}):
            self.assertNotIn('.fbx', self.jobs.capabilities()['sourceFormats'])
            with self.assertRaises(StoreError) as error:
                self.jobs.submit(self.payload)
            self.assertEqual(error.exception.code, 'NATIVE3D_FBX_NOT_READY')
        with patch('native3d_jobs.fbx_capabilities', return_value={'available': True, 'scope': 'bounded fixture'}):
            self.assertIn('.fbx', self.jobs.capabilities()['sourceFormats'])
            with self.assertRaises(StoreError) as error:
                self.jobs.submit(self.payload)
            self.assertEqual(error.exception.code, 'NATIVE3D_FBX_PREFLIGHT_REQUIRED')
            job = self.jobs.submit({**self.payload, 'operation': 'inspect_fbx'})
        request = json.loads((self.root/'jobs'/job['id']/'request.json').read_text())
        self.assertEqual(Path(request['sourcePath']).suffix, '.fbx')
        self.assertEqual(Path(request['sourcePath']).read_bytes(), b'opaque FBX asset')

    def test_fbx_export_role_only(self):
        for role in ['export', 'model', 'proxy']:
            self.payload['opId'] = 'fbx_' + role
            self.engine.write_text("import argparse,json,pathlib\np=argparse.ArgumentParser();p.add_argument('--request');p.add_argument('--output');a=p.parse_args();o=pathlib.Path(a.output)\n(o/'mesh.fbx').write_bytes(b'fixture');(o/'result.json').write_text(json.dumps({'metadata':{},'quality':{},'files':[{'name':'mesh.fbx','role':%r,'mime':'application/octet-stream'}],'warnings':[]}))\n" % role)
            job = self.jobs.submit(self.payload)
            self.jobs._run(self.jobs.jobs[job['id']])
            self.assertEqual(self.jobs.get(job['id'])['status'], 'succeeded' if role == 'export' else 'failed')
    def test_restart_does_not_rerun(self):
        job = self.jobs.submit(self.payload)
        restarted = Native3DJobs(self.root/'jobs',self.store,self.config,self.engine,autostart=False)
        self.assertEqual('failed', restarted.get(job['id'])['status'])
        self.assertEqual('interrupted', restarted.get(job['id'])['stage'])
        restarted.close()
    def test_cancel_running_own_process(self):
        import threading
        self.payload['nodeId'] = 'sleep'
        job = self.jobs.submit(self.payload)
        thread = threading.Thread(target=self.jobs._run,args=(self.jobs.jobs[job['id']],))
        thread.start()
        deadline=time.time()+5
        while self.jobs.get(job['id'])['status']=='queued' and time.time()<deadline: time.sleep(.01)
        self.jobs.cancel(job['id'])
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual('cancelled', self.jobs.get(job['id'])['status'])
    def test_submission_staging_does_not_block_job_reads(self):
        import threading

        first = self.jobs.submit(self.payload)
        probe_entered = threading.Event()
        release_probe = threading.Event()
        read_completed = threading.Event()
        errors = []

        def slow_capabilities():
            probe_entered.set()
            if not release_probe.wait(5):
                raise TimeoutError('Test did not release the simulated dependency probe')
            return capabilities

        def submit():
            try:
                self.jobs.submit({**self.payload, 'opId': 'slow_probe'})
            except Exception as exc:
                errors.append(exc)

        def read():
            self.jobs.get(first['id'])
            read_completed.set()

        capabilities = self.jobs.capabilities()
        staging = threading.Thread(target=submit)
        reader = threading.Thread(target=read)
        with patch.object(self.jobs, 'capabilities', side_effect=slow_capabilities):
            staging.start()
            try:
                self.assertTrue(probe_entered.wait(5))
                reader.start()
                self.assertTrue(read_completed.wait(1))
            finally:
                release_probe.set()
                staging.join(5)
                if reader.ident is not None:
                    reader.join(5)
        self.assertFalse(staging.is_alive())
        self.assertEqual(errors, [])

    def test_cancel_during_result_verification_prevents_publication(self):
        import threading

        job = self.jobs.submit(self.payload)
        verifying = threading.Event()
        resume = threading.Event()
        cancel_completed = threading.Event()
        safe_file = self.jobs._safe_file

        def slow_safe_file(*args):
            verifying.set()
            if not resume.wait(5):
                raise TimeoutError('Test did not release result verification')
            return safe_file(*args)

        def cancel():
            self.jobs.cancel(job['id'])
            cancel_completed.set()

        runner = threading.Thread(target=self.jobs._run, args=(self.jobs.jobs[job['id']],))
        canceller = threading.Thread(target=cancel)
        with patch.object(self.jobs, '_safe_file', side_effect=slow_safe_file):
            runner.start()
            try:
                self.assertTrue(verifying.wait(5))
                canceller.start()
                self.assertTrue(cancel_completed.wait(1))
            finally:
                resume.set()
                runner.join(5)
                if canceller.ident is not None:
                    canceller.join(5)
        self.assertFalse(runner.is_alive())
        after = self.jobs.get(job['id'])
        self.assertEqual(after['status'], 'cancelled')
        self.assertNotIn('result', after)

    def test_timeout_reaps_nested_worker_without_publishing_early_result(self):
        from gpu_lease import alive
        import threading

        self.config.write_text(json.dumps({'pythonExecutable': sys.executable, 'timeoutSeconds': 2}))
        self.engine.write_text(
            "import json,pathlib,subprocess,sys,time,psutil\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "pathlib.Path('child.json').write_text(json.dumps({'pid':child.pid,'created':psutil.Process(child.pid).create_time()}))\n"
            "pathlib.Path('output/result.json').write_text(json.dumps({'metadata':{},'quality':{},'files':[],'warnings':[]}))\n"
            "time.sleep(30)\n",
            encoding='utf-8',
        )
        job = self.jobs.submit(self.payload)
        runner = threading.Thread(target=self.jobs._run, args=(self.jobs.jobs[job['id']],))
        runner.start()
        runner.join(10)
        self.assertFalse(runner.is_alive())
        child = json.loads((self.jobs.root / job['id'] / 'child.json').read_bytes())
        self.assertFalse(alive(child))
        after = self.jobs.get(job['id'])
        self.assertEqual((after['status'], after['stage']), ('failed', 'timeout'))
        self.assertNotIn('result', after)
        self.assertIsNone(self.jobs.active)

    def test_partfield_timeout_discards_staged_feature_output(self):
        from contextlib import contextmanager
        from native3d_partfield import infer_features

        samples = self.root / 'sample.npz'
        features = self.root / 'features.npy'
        features.write_bytes(b'previous verified file')
        lifecycle = []

        @contextmanager
        def reservation():
            lifecycle.append('claim')
            try:
                yield
            finally:
                lifecycle.append('release')

        def timeout(command, *_):
            self.assertEqual(lifecycle, ['claim'])
            Path(command[-2]).write_bytes(b'partial staged output')
            raise TimeoutError('PartField inference timed out')

        config = {'runtimePath': str(self.root), 'pythonExecutable': sys.executable,
                  'checkpointPath': str(self.root / 'checkpoint.bin')}
        with patch('native3d_partfield.readiness', return_value={'ready': True}), \
             patch('native3d_partfield.sha', return_value='synthetic'), \
             patch('native3d_partfield.CHECKPOINT_SHA', 'synthetic'), \
             patch('native3d_partfield._gpu_reservation', reservation), \
             patch('native3d_partfield._run_worker', side_effect=timeout):
            with self.assertRaisesRegex(TimeoutError, 'timed out'):
                infer_features(samples, features, gpu_authorized=True, config=config)
        self.assertEqual(lifecycle, ['claim', 'release'])
        self.assertEqual(features.read_bytes(), b'previous verified file')
        self.assertEqual(list(self.root.glob('partfield-infer-*')), [])

    def test_strict_schema_before_compute(self):
        for operation, parameters in [('analyze', {'shell':'x'}), ('uv', {'padding':33}), ('bake',{'aoSamples':1}), ('ai_lowpoly', {'seed':True})]:
            self.payload.update(operation=operation,parameters=parameters)
            with self.assertRaises(StoreError): self.jobs.submit(self.payload)
        self.assertEqual([], list((self.root/'jobs').glob('n3d_*')))

    def test_high_source_snapshot(self):
        self.payload.update(operation='bake')
        self.payload['parameters']={'externalGeometryReviewed':True}
        self.payload['source']['highAssetPath'] = self.asset['path']
        job = self.jobs.submit(self.payload)
        request = json.loads((self.root/'jobs'/job['id']/'request.json').read_text())
        self.assertTrue(Path(request['highSourcePath']).is_file())
        self.assertEqual(self.asset['sha256'],job['source']['highSha256'])

    def test_repair_high_source_snapshot(self):
        self.payload.update(operation='repair_lod')
        self.payload['source']['highAssetPath']=self.asset['path']
        job=self.jobs.submit(self.payload)
        request=json.loads((self.root/'jobs'/job['id']/'request.json').read_text())
        self.assertTrue(Path(request['highSourcePath']).is_file())
        self.assertEqual(job['source']['highSha256'],self.asset['sha256'])
        self.assertEqual(job['parameters']['selectedLod'],800)

    def test_lod_schema(self):
        for op,values in [('ai_lowpoly',{'conditioningProfile':'anything'}),('repair_lod',{'reviewedBoundaryMeshHash':'approve'}),('repair_lod',{'lod2':1400}),('repair_lod',{'selectedLod':777}),('repair_lod',{'lod1':True})]:
            with self.assertRaises(StoreError):validate_parameters(op,values)
        self.assertEqual(validate_parameters('repair_lod',{'reviewedBoundaryMeshHash':'a'*64})['reviewedBoundaryMeshHash'],'a'*64)

    def test_explicit_repair_plan_schema_is_bounded(self):
        plan=json.dumps({'version':1,'sourceMeshHash':'a'*64,'patches':[],'remainingBoundaryEdges':[]})
        valid=validate_parameters('repair_lod',{'reviewedRepairPlan':plan,'reviewedBoundaryMeshHash':'a'*64,'fitBoundaryMode':'reviewed_bounded'})
        self.assertEqual(valid['reviewedRepairPlan'],plan)
        self.assertEqual(validate_parameters('repair_lod',{})['fitBoundaryMode'],'fixed')
        for values in [{'fitBoundaryMode':'reviewed_bounded'}, {'reviewedRepairPlan':'x'*16385},
                       {'reviewedRepairPlan':'['*1100+'0'+']'*1100}, {'reviewedRepairPlan':'{}'},
                       {'reviewedRepairPlan':json.dumps({'version':True,'sourceMeshHash':'a'*64})}]:
            with self.subTest(values=str(values)[:80]),self.assertRaises(StoreError):
                validate_parameters('repair_lod',values)

    def test_blocked_geometry_cannot_submit_uv(self):
        document=self.store.get(self.doc['id'])
        document['nodes']=[{'id':'diagnostic','type':'native3d','data':{'assetPath':self.asset['path'],'metadata':{'geometry':{'status':'blocked'}}}}]
        self.payload.update(operation='uv')
        with patch.object(self.store,'get',return_value=document):
            with self.assertRaises(StoreError) as error:self.jobs.submit(self.payload)
        self.assertEqual(error.exception.code,'GEOMETRY_BLOCKED')

    def test_hash_provenance_survives_node_metadata_removal(self):
        self.jobs.jobs['historical']={'id':'historical','projectId':self.doc['id'],'opId':'older','status':'succeeded','operation':'ai_lowpoly','source':{},'result':{'metadata':{},'files':[{'name':'model.glb','role':'model','sha256':self.asset['sha256']}]}}
        self.payload.update(operation='uv',parameters={'externalGeometryReviewed':True})
        with self.assertRaises(StoreError) as error:self.jobs.submit(self.payload)
        self.assertEqual(error.exception.code,'GEOMETRY_BLOCKED')

    def test_accepted_selected_lod_and_uv_ancestry(self):
        geometry={'status':'accepted','selectedLod':800,'stages':[{'stage':'lod_800','mesh_hash':'f'*64}]}
        self.jobs.jobs['accepted']={'id':'accepted','status':'succeeded','operation':'repair_lod','result':{'metadata':{'geometry':geometry},'files':[{'name':'model.glb','role':'model','sha256':'a'*64},{'name':'raw_ai.glb','role':'export','sha256':'b'*64}]}}
        self.assertEqual(self.jobs._geometry_origin('a'*64),'accepted')
        self.assertEqual(self.jobs._geometry_origin('b'*64),'blocked')
        self.jobs.jobs['uv']={'id':'uv','status':'succeeded','operation':'uv','source':{'sha256':'a'*64},'result':{'files':[{'name':'model.glb','role':'model','sha256':'c'*64}]}}
        self.assertEqual(self.jobs._geometry_origin('c'*64),'accepted')

    def test_each_accepted_fit_lod_export_requires_recorded_stage(self):
        geometry={'status':'accepted','selectedLod':800,'stages':[{'stage':name,'filename':name+'.glb','mesh_hash':'f'*64} for name in ['fit','lod_1200','lod_800','lod_500','lod_300']]}
        files=[{'name':name+'.glb','role':'export','sha256':str(i)*64} for i,name in enumerate(['fit','lod_1200','lod_800','lod_500','lod_300','raw_ai','repair','lod_123'],1)]
        self.jobs.jobs['chain']={'id':'chain','status':'succeeded','operation':'repair_lod','result':{'metadata':{'geometry':geometry},'files':files}}
        for i in range(1,6):self.assertEqual(self.jobs._geometry_origin(str(i)*64),'accepted')
        for i in range(6,9):self.assertEqual(self.jobs._geometry_origin(str(i)*64),'blocked')
        geometry['status']='blocked'
        self.assertEqual(self.jobs._geometry_origin('1'*64),'blocked')

    def test_corrupt_manifest_retained_without_crashing_service(self):
        broken = self.root/'jobs'/('n3d_'+'0'*32)
        broken.mkdir()
        manifest = broken/'manifest.json'
        manifest.write_text('{broken')
        restarted = Native3DJobs(self.root/'jobs',self.store,self.config,self.engine,autostart=False)
        self.assertEqual({}, restarted.jobs)
        self.assertEqual(1,len(restarted.recovery_warnings))
        self.assertEqual('{broken',manifest.read_text())
        restarted.close()

    def test_malformed_runtime_returns_not_ready(self):
        self.config.write_text('{broken')
        capabilities = self.jobs.capabilities()
        self.assertFalse(capabilities['ready'])
        self.assertIn('malformed',capabilities['operations']['analyze']['reason'])
        self.config.write_text('[]')
        self.assertFalse(self.jobs.capabilities()['ready'])

    def test_actionable_worker_error_is_bounded_and_scrubbed(self):
        self.engine.write_text("import sys,json; print(json.dumps({'error':'Unsupported material at C:/private/mesh.glb'}),file=sys.stderr);sys.exit(1)")
        job = self.jobs.submit(self.payload)
        self.jobs._run(self.jobs.jobs[job['id']])
        error = self.jobs.get(job['id'])['error']
        self.assertIn('Unsupported material',error)
        self.assertNotIn('C:/private',error)
        self.assertLessEqual(len(error),1000)

    def test_release_exposes_algorithm_lod_only_even_with_legacy_adapter_config(self):
        config = {'pythonExecutable':sys.executable,'adapterConfig':{
            'meshanythingRuntime': str(self.root), 'pythonExecutable': sys.executable}}
        self.config.write_text(json.dumps(config))
        capability = self.jobs.capabilities()
        self.assertTrue(capability['operations']['analyze']['ready'])
        self.assertTrue(capability['operations']['source_lod']['ready'])
        self.assertNotIn('ai_lowpoly', capability['operations'])
        self.assertEqual([], capability['adapters'])

        with self.assertRaisesRegex(StoreError, 'Unsupported operation'):
            self.jobs.submit({**self.payload, 'operation':'ai_lowpoly'})
        with self.assertRaisesRegex(StoreError, 'Unsupported adapterId'):
            self.jobs.submit({**self.payload, 'adapterId':'meshanything-v2-local'})
        self.assertEqual([], list((self.root/'jobs').glob('n3d_*')))

        job = self.jobs.submit({**self.payload, 'operation':'source_lod'})
        self.assertEqual('source_lod', job['operation'])
        directory = self.root/'jobs'/job['id']
        self.assertNotIn('adapterConfig', json.loads((directory/'request.json').read_text()))
        self.assertNotIn('adapterConfig', json.loads((directory/'runtime.json').read_text()))

    def test_independent_venv_inside_comfy_portable_checkout_is_allowed(self):
        portable = self.root/'ComfyUI_windows_portable'
        venv = portable/'video-workbench'/'.cache'/'native3d-venv'
        python = venv/'Scripts'/'python.exe'
        python.parent.mkdir(parents=True)
        python.write_bytes(b'fixture')
        (venv/'pyvenv.cfg').write_text('home = fixture')
        self.config.write_text(json.dumps({'pythonExecutable':str(python)}))
        self.assertTrue(self.jobs.capabilities()['operations']['analyze']['ready'])
        embedded = portable/'python_embeded'/'python.exe'
        embedded.parent.mkdir()
        embedded.write_bytes(b'fixture')
        self.config.write_text(json.dumps({'pythonExecutable':str(embedded)}))
        self.assertFalse(self.jobs.capabilities()['operations']['analyze']['ready'])
        comfy_env = portable/'ComfyUI'/'.venv'
        comfy_python = comfy_env/'Scripts'/'python.exe'
        comfy_python.parent.mkdir(parents=True)
        comfy_python.write_bytes(b'fixture')
        (comfy_env/'pyvenv.cfg').write_text('home = fixture')
        (comfy_env.parent/'main.py').write_text('# fixture')
        (comfy_env.parent/'custom_nodes').mkdir()
        self.config.write_text(json.dumps({'pythonExecutable':str(comfy_python)}))
        self.assertFalse(self.jobs.capabilities()['operations']['analyze']['ready'])

    def test_rejects_comfy_python_and_missing_runtime(self):
        with patch.dict(os.environ,{'H3_NATIVE3D_PYTHON':''}):
            self.config.write_text('{}')
            self.assertFalse(self.jobs.capabilities()['ready'])
            with self.assertRaises(StoreError): self.jobs.submit(self.payload)

if __name__=='__main__': unittest.main()
