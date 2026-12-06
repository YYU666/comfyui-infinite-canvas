"""Identity-bound diagnostic and isolated saved-graph tasks with immutable exports."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import uuid
import time

from project_store import StoreError

from pcg_contracts import (AssetBroker, BUILDING_TYPES, PCGError, canonical, content_hash, digest,
                           exact, find_descriptor, geometry_context, integer,
                           load_registry, MODULE_TYPES, ROAD_TYPES, SURFACE_TYPES, parse_json, require, safe_components, token,
                           validate_parameters, validate_value)


IDENTITY = {'projectId', 'nodeId', 'revision', 'descriptorVersion', 'operationVersion', 'runId'}
HANDLE = IDENTITY | {'jobId', 'inputHash'}
WORKER_PATH = Path(__file__).resolve().with_name('pcg_worker.py')


def module_summary(value):
    """Bounded public output; prototype mesh payloads stay in managed artifacts."""
    kind = value['type']
    if kind == 'ModulePrototype':
        return {key: val for key, val in value.items() if key != 'mesh'}
    if kind == 'InstanceBatch':
        return {'contractVersion': 1, 'type': kind, 'coordinates': value['coordinates'],
                'counts': {'Instance': len(value['instances']), 'Prototype': len(value['prototypes'])},
                'prototypes': [module_summary(item) for item in value['prototypes']]}
    if kind == 'ModuleSlots':
        return {**value, 'slots': value['slots'][:16], 'count': len(value['slots'])}
    if kind == 'HeightRaster':
        from pcg_heightmap import raster_summary
        return raster_summary(value)
    if kind == 'HeightPreviewInfo':
        return dict(value)
    if kind == 'HeightField':
        return {**{key: item for key, item in value.items() if key not in {'samples', 'validMask'}},
                'count': len(value['samples']), 'validCount': value['validMask'].count('1')}
    if kind == 'RoadPlan':
        return {**{key: item for key, item in value.items() if key!='edges'},
                'edges': [{key: item for key,item in edge.items() if key!='stations'} for edge in value['edges']]}
    if kind == 'RoadGrade':
        return {**{key: item for key,item in value.items() if key not in {'plan','mask'}},
                'networkId':value['plan']['networkId'],
                'maskCounts':{name: value['mask'].count(code) for code,name in zip('012',('original','road','shoulder'))}}
    if kind in BUILDING_TYPES:
        records=[value['record']] if kind=='BuildingUnit' else value['buildings']
        return {'type':kind,'contractVersion':1,'buildings':[
            {**{key: record[key] for key in ('lotId','template','templateVersion','floors','meshHash','footprint')},
             'moduleCount':len(record['modules']), 'prototypeCount':len(record['prototypes'])} for record in records]}
    return copy.deepcopy(value)


def validate_identity(payload, handle=False, optional=()):
    exact(payload, HANDLE if handle else IDENTITY, optional)
    for name in ('projectId', 'nodeId', 'runId'): token(payload[name], 128 if name != 'runId' else 64)
    integer(payload['revision'], 1, 2**53 - 1)
    for name in ('descriptorVersion', 'operationVersion'):
        require(type(payload[name]) is int and payload[name] == 1, 'Unsupported descriptor/operation version.', 'VERSION_UNSUPPORTED')
    if handle:
        token(payload['jobId'], 40); digest(payload['inputHash'])


class _NodeProgress:
    """Keep a small, ordered, plan-bound window from the bounded stderr pipe."""

    WINDOW_SIZE = 16

    def __init__(self, plan):
        self.node_ids = tuple(node['nodeId'] for node in plan['nodes'])
        self.recent = ()
        self.sequence = 0
        self.pending = b''
        self.discarding_line = False

    def feed(self, chunk):
        # At most 16 bytes per marker. Drop long diagnostic lines, including
        # their continuation, instead of accumulating a second stderr buffer.
        lines = (self.pending + chunk).split(b'\n')
        tail = lines.pop()
        if self.discarding_line and lines:
            lines[0] = b''
            self.discarding_line = False
        self.discarding_line = self.discarding_line or len(tail) > 16
        self.pending = b'' if self.discarding_line else tail
        for line in lines:
            index = self.sequence // 2
            if index >= len(self.node_ids):
                break
            prefix = b'PCGN1:%d:' % index
            if not line.startswith(prefix):
                continue
            phase = line[len(prefix):]
            if self.sequence % 2 == 0:
                if phase != b'start':
                    continue
                label = 'started'
            else:
                if phase not in (b'done', b'cached'):
                    continue
                label = 'completed' if phase == b'done' else 'cache_hit'
            self.sequence += 1
            # The pipe thread swaps an immutable-by-convention snapshot. It
            # never waits for locks held by task reads or asset publication.
            event = {'nodeId': self.node_ids[index], 'sequence': self.sequence, 'phase': label}
            self.recent = (*self.recent, event)[-self.WINDOW_SIZE:]


class PCGRuntime:
    def __init__(self, store):
        self.store = store
        self.registry = load_registry()
        self.broker = AssetBroker(store)
        self.lock = threading.RLock()
        self.tasks = {}
        self.runs = {}
        self.closed = False
        self.slots = threading.BoundedSemaphore(4)
        self.geometry_slot = threading.BoundedSemaphore(1)
        self.model_update_slot = threading.BoundedSemaphore(1)
        from pcg_graph import GraphCache
        from pcg_assets import GeometryAssetBroker
        self.cache = GraphCache()
        self.assets = GeometryAssetBroker(store)
        self.latest = {}

    def _project(self, project_id, revision=None):
        path = self.store._project_path(project_id)
        safe_components(path)
        self.store._require_writable(path)
        self.store.acquire_lock(path)
        document = self.store._read(path, migrate=False)
        require(document.get('id') == project_id, 'Project identity differs.', 'CROSS_PROJECT')
        if revision is not None:
            require(document['revision'] == revision, 'Saved project revision changed.', 'REVISION_CONFLICT', 409)
        return document

    def _node(self, document, node_id):
        matches = [n for n in document['canvas']['nodes'] if n.get('id') == node_id]
        require(len(matches) == 1 and matches[0].get('type') == 'pcg', 'PCG node not found.', 'NODE_NOT_FOUND', 404)
        node = matches[0]
        data = node.get('data', {})
        # Display and graph metadata may coexist; execution fields are closed.
        require(isinstance(data, dict), 'Invalid PCG node data.')
        descriptor = find_descriptor(self.registry, data.get('descriptorId'), data.get('descriptorVersion'), data.get('operationVersion'))
        parameters = validate_parameters(descriptor, data.get('parameters', {}))
        return node, descriptor, parameters

    def _prepare(self, identity, permit_unavailable=False, *, include_worker_cache=True):
        validate_identity(identity)
        document = self._project(identity['projectId'], identity['revision'])
        node, descriptor, parameters = self._node(document, identity['nodeId'])
        require(descriptor['descriptorVersion'] == identity['descriptorVersion'] and descriptor['operationVersion'] == identity['operationVersion'], 'Node version changed.', 'VERSION_UNSUPPORTED')
        if descriptor['id'] not in {'refmuse.pcg.diagnostic', 'refmuse.pcg.geometry_stub'}:
            return self._prepare_graph(identity, document, descriptor, permit_unavailable,
                                       include_worker_cache=include_worker_cache)
        if not permit_unavailable:
            require(descriptor['readiness']['state'] == 'ready', 'Geometry executor is unavailable.', 'EXECUTOR_UNAVAILABLE', 409)
        ports = {p['name']: p for p in descriptor['inputs']}
        inputs, connections = {}, []
        edges = document['canvas']['edges']
        require(len(edges) <= 4096 and len(document['canvas']['nodes']) <= 4096, 'Graph exceeds M1 budget.', 'BUDGET_EXCEEDED')
        # Check all PCG incident edges, including outgoing port declarations.
        for edge in edges:
            if edge.get('source') == node['id']:
                require(edge.get('sourceHandle') in {p['name'] for p in descriptor['outputs']}, 'Unknown source port.', 'PORT_UNKNOWN')
            if edge.get('target') != node['id']: continue
            name = edge.get('targetHandle')
            require(isinstance(name, str) and name in ports and name not in inputs, 'Unknown or duplicate input port.', 'PORT_UNKNOWN')
            source, source_descriptor, _ = self._node(document, edge.get('source'))
            output = next((p for p in source_descriptor['outputs'] if p['name'] == edge.get('sourceHandle')), None)
            require(output is not None, 'Unknown output port.', 'PORT_UNKNOWN')
            require(output['type'] == ports[name]['type'], 'Connected port types differ.', 'PORT_TYPE_MISMATCH')
            edge_data = edge.get('data') or {}
            require(isinstance(edge_data, dict) and edge_data.get('pcgType', output['type']) == output['type'], 'Edge type differs.', 'PORT_TYPE_MISMATCH')
            require(source_descriptor['readiness']['state'] == 'ready', 'Connected geometry executor is unavailable.', 'EXECUTOR_UNAVAILABLE', 409)
            with self.lock:
                candidates = [t for t in self.tasks.values() if t['projectId'] == identity['projectId'] and t['nodeId'] == source['id'] and t['revision'] == identity['revision'] and t['status'] == 'succeeded']
                task = candidates[-1] if candidates else None
            require(task is not None and output['name'] in task['result'], 'Connected input has no successful current output.', 'INPUT_UNAVAILABLE', 409)
            inputs[name] = copy.deepcopy(task['result'][output['name']])
            connections.append({'source': source['id'], 'sourceHandle': output['name'], 'targetHandle': name, 'jobId': task['jobId'], 'resultHash': task['resultHash']})
        for name, port in ports.items():
            require(not port['required'] or name in inputs, 'Required input is missing.', 'INPUT_UNAVAILABLE', 409)
        context = geometry_context(inputs['geometry']) if 'geometry' in inputs else None
        for name, value in inputs.items():
            validate_value(value, ports[name]['type'], identity['projectId'], context)
            if ports[name]['type'] in {'GeometryArtifact', 'InstanceSet'}:
                self.broker.read(identity['projectId'], value)
        input_hash = content_hash({'identity': {k: v for k, v in identity.items() if k != 'runId'}, 'descriptorId': descriptor['id'], 'parameters': parameters, 'inputs': inputs, 'connections': connections})
        request = {'protocolVersion': 1, 'descriptorId': descriptor['id'], 'descriptorVersion': identity['descriptorVersion'], 'operationVersion': identity['operationVersion'], 'projectId': identity['projectId'], 'parameters': parameters, 'inputs': inputs, 'inputHash': input_hash}
        require(len(canonical(request)) <= descriptor['budget']['maxInputBytes'], 'Worker input exceeds budget.', 'BUDGET_EXCEEDED')
        return descriptor, request, input_hash

    @staticmethod
    def _isolation():
        try:
            from pcg_isolation import preflight
            return preflight()
        except (ImportError, OSError):
            return {'available': False, 'code': 'ISOLATION_UNAVAILABLE', 'message': 'Required OS boundary is unavailable.'}

    def _prepare_graph(self, identity, document, descriptor, permit_unavailable, *, include_worker_cache):
        from pcg_graph import plan_graph
        plan, _ = plan_graph(document, identity['nodeId'], self.registry, permit_unavailable)
        pngs = {}
        png_bytes = 0
        for node in plan['nodes']:
            if node['descriptorId'] == 'refmuse.pcg.heightmap_source' and node['parameters']['source'] == 'png':
                path = node['parameters']['assetPath']
                if path not in pngs:
                    pngs[path] = self.assets.read_heightmap(document, path)
                png_bytes += len(pngs[path])
                require(png_bytes <= 2 * 1024 * 1024, 'Height PNG graph inputs exceed the byte budget.', 'BUDGET_EXCEEDED')
                node['sourcePng'] = pngs[path]
        if not permit_unavailable:
            require(self._isolation()['available'], 'Required OS isolation is unavailable.', 'ISOLATION_UNAVAILABLE', 409)
        input_hash = content_hash({'identity': {k: v for k, v in identity.items() if k != 'runId'}, 'plan': plan})
        cache = {}
        if include_worker_cache:
            with self.lock:
                cache = self.cache.snapshot(identity['projectId'], plan=plan)
        request = {'protocolVersion': 2, 'projectId': identity['projectId'], 'inputHash': input_hash, 'plan': plan, 'cache': cache}
        # Cache reuse is optional; drop the oldest snapshot entries to bound IPC.
        while cache and len(canonical(request)) > 32 * 1024 * 1024: cache.pop(next(iter(cache)))
        require(len(canonical(request)) <= 32 * 1024 * 1024, 'Graph worker input exceeds budget.', 'BUDGET_EXCEEDED')
        return descriptor, request, input_hash

    def preflight(self, identity):
        validate_identity(identity)
        with self.store._guard(self.store._project_path(identity['projectId'])):
            descriptor, _, input_hash = self._prepare(identity)
            result = {'ok': True, 'identity': dict(identity), 'descriptorId': descriptor['id'], 'inputHash': input_hash, 'readiness': descriptor['readiness']}
            if _['protocolVersion'] == 2:
                from pcg_graph import dirty_nodes
                result.update(dirty_nodes(_['plan'], _['cache']))
                result['executionOrder'] = [n['nodeId'] for n in _['plan']['nodes']]
                result['isolation'] = self._isolation()
            return result

    def run(self, identity):
        validate_identity(identity)
        with self.store._guard(self.store._project_path(identity['projectId'])):
            return self._run_locked(identity)

    def _run_locked(self, identity):
        descriptor, request, input_hash = self._prepare(identity, permit_unavailable=True)
        key = (identity['projectId'], identity['runId'])
        with self.lock:
            require(not self.closed, 'PCG host is closed.', 'RUNTIME_CLOSED', 503)
            existing = self.runs.get(key)
            if existing:
                task = self.tasks[existing]
                require(all(task[k] == identity[k] for k in IDENTITY) and task['inputHash'] == input_hash, 'runId is already bound to different inputs.', 'IDEMPOTENCY_CONFLICT', 409)
                return self._public(task, self.latest.get((task['projectId'], task['nodeId'])) != task['jobId'])
            require(len(self.tasks) < 256, 'Retained task capacity reached; restart host after reviewing tasks.', 'TASK_CAPACITY', 503)
            require(self.slots.acquire(blocking=False), 'Four PCG tasks are already active.', 'TASK_CAPACITY', 503)
            task = {**identity, 'jobId': 'pcg_' + uuid.uuid4().hex, 'inputHash': input_hash, 'descriptorId': descriptor['id'], 'status': 'queued', 'progress': 0, 'result': None, 'resultHash': None, 'error': None, '_event': threading.Event(), '_process': None, '_thread': None, '_cancel': threading.Event(), '_outputs': None, '_node_progress': None, '_created': time.monotonic()}
            self.tasks[task['jobId']] = task; self.runs[key] = task['jobId']
            self.latest[(task['projectId'], task['nodeId'])] = task['jobId']
            if descriptor['readiness']['state'] != 'ready' or (request['protocolVersion'] == 2 and not self._isolation()['available']):
                task.update(status='failed', error={'code': descriptor['readiness']['code'] if descriptor['readiness']['state'] != 'ready' else 'ISOLATION_UNAVAILABLE', 'message': 'Geometry executor or required OS isolation is unavailable.'})
                task['_event'].set(); self.slots.release()
            else:
                thread = threading.Thread(target=self._execute, args=(task, request, descriptor), daemon=True, name='pcg-diagnostic')
                task['_thread'] = thread
                thread.start()
            return self._public(task)

    @staticmethod
    def _public(task, stale=False):
        public = {**copy.deepcopy({k: v for k, v in task.items() if not k.startswith('_')}), 'stale': stale}
        progress = task.get('_node_progress')
        if not stale and public['status'] == 'running' and progress is not None:
            recent = progress.recent
            if recent:
                public['nodeProgress'] = dict(recent[-1])
                public['recentNodeProgress'] = [dict(event) for event in recent]
        return public

    def _execute(self, task, request, descriptor):
        if request['protocolVersion'] == 2:
            return self._execute_graph(task, request, descriptor)
        try:
            with tempfile.TemporaryDirectory(prefix='refmuse-pcg-') as working:
                environment = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
                environment.update({'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'})
                with self.lock:
                    require(not self.closed and not task['_cancel'].is_set(), 'Host closed or task cancelled before worker started.', 'WORKER_CANCELLED', 409)
                    process = subprocess.Popen([sys.executable, '-I', str(WORKER_PATH)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=working, env=environment, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    task['_process'] = process; task['status'] = 'running'
                try:
                    stdout, stderr = process.communicate(canonical(request), timeout=descriptor['budget']['timeoutMs'] / 1000)
                except subprocess.TimeoutExpired:
                    process.kill(); process.communicate()
                    raise PCGError('WORKER_TIMEOUT', 'Diagnostic worker exceeded its time budget.', 504)
                require(process.returncode == 0, 'Diagnostic worker exited unexpectedly.', 'WORKER_CRASH', 502)
                require(0 < len(stdout) <= descriptor['budget']['maxOutputBytes'] and not stderr, 'Invalid diagnostic worker response.', 'WORKER_PROTOCOL', 502)
                try: response = parse_json(stdout)
                except PCGError as exc: raise PCGError('WORKER_PROTOCOL', 'Malformed worker response.', 502) from exc
                require(isinstance(response, dict), 'Malformed worker response.', 'WORKER_PROTOCOL', 502)
                exact(response, {'ok', 'result'} if response.get('ok') is True else {'ok', 'error'})
                require(response.get('ok') is True, 'Diagnostic worker rejected its contract.', 'WORKER_PROTOCOL', 502)
                result = response['result']
                exact(result, {'report'})
                report = result['report']
                exact(report, {'contractVersion', 'type', 'operation', 'label', 'inputCount', 'inputTypes', 'workerPid', 'inputHash'})
                require(report == {'contractVersion': 1, 'type': 'DiagnosticReport', 'operation': descriptor['id'], 'label': request['parameters']['label'], 'inputCount': len(request['inputs']), 'inputTypes': {name: next(p['type'] for p in descriptor['inputs'] if p['name'] == name) for name in request['inputs']}, 'workerPid': process.pid, 'inputHash': task['inputHash']}, 'Worker report identity differs.', 'WORKER_PROTOCOL', 502)
                with self.lock:
                    require(not self.closed and not task['_cancel'].is_set(), 'Host closed or task cancelled during worker run.', 'WORKER_CANCELLED', 409)
                    task.update(status='succeeded', progress=1, result=result, resultHash=content_hash(result))
        except PCGError as exc:
            code = 'WORKER_PROTOCOL' if exc.code == 'INVALID_CONTRACT' else exc.code
            with self.lock: task.update(status='cancelled' if task['_cancel'].is_set() else 'failed', error={'code': 'WORKER_CANCELLED' if task['_cancel'].is_set() else code, 'message': exc.message})
        except (OSError, ValueError, TypeError, KeyError) as exc:
            with self.lock: task.update(status='failed', error={'code': 'WORKER_CRASH', 'message': 'Diagnostic worker could not complete.'})
        finally:
            task['_event'].set(); self.slots.release()

    def _execute_graph(self, task, request, descriptor):
        started = time.perf_counter()
        geometry_owned = False
        try:
            from pcg_isolation import execute, IsolationError
            from pcg_graph import computation_key
            from pcg_geometry import summarize
            from pcg_contracts import validate_engine_value
            while not self.geometry_slot.acquire(timeout=0.05):
                require(not self.closed and not task['_cancel'].is_set(), 'Queued task cancelled.', 'WORKER_CANCELLED', 409)
            geometry_owned = True
            queue_wait_ms = (time.perf_counter() - started) * 1000
            progress = _NodeProgress(request['plan'])
            with self.lock:
                require(not self.closed and not task['_cancel'].is_set(), 'Task cancelled.', 'WORKER_CANCELLED', 409)
                task['status'] = 'running'
                task['_node_progress'] = progress
            try:
                stdout = execute(canonical(request), cancelled=lambda: self.closed or task['_cancel'].is_set(),
                                 timeout=descriptor['budget']['timeoutMs'] / 1000,
                                 memory_bytes=512 * 1024 * 1024, max_output_bytes=64 * 1024 * 1024,
                                 on_stderr=progress.feed)
            except IsolationError as exc:
                mapping = {'CANCELLED': 'WORKER_CANCELLED', 'TIMEOUT': 'WORKER_TIMEOUT', 'WORKER_FAILED': 'WORKER_CRASH'}
                raise PCGError(mapping.get(exc.code, exc.code), str(exc), 409) from exc
            require(isinstance(stdout, bytes) and 0 < len(stdout) <= 64 * 1024 * 1024, 'Graph response exceeds budget.', 'WORKER_PROTOCOL')
            response = parse_json(stdout)
            require(isinstance(response, dict), 'Malformed graph response.', 'WORKER_PROTOCOL')
            exact(response, {'ok', 'result'} if response.get('ok') is True else {'ok', 'error'})
            if response.get('ok') is not True:
                exact(response['error'], {'code', 'message'})
                raise PCGError(response['error']['code'], response['error']['message'], 409)
            result = response['result']; exact(result, {'outputs', 'records', 'computedNodes', 'cacheHits', 'inputHash'})
            require(result['inputHash'] == task['inputHash'] and isinstance(result['records'], list) and len(result['records']) == len(request['plan']['nodes']), 'Graph identity differs.', 'WORKER_PROTOCOL')
            values, accepted, computed, hits, timings, geometries = {}, [], [], [], [], {}
            geometry_keys = {}
            for node, record in zip(request['plan']['nodes'], result['records']):
                exact(record, {'nodeId', 'key', 'outputs', 'outputHash', 'cacheHit', 'elapsedMs'})
                require(record['nodeId'] == node['nodeId'] and type(record['cacheHit']) is bool and type(record['elapsedMs']) in (float, int) and 0 <= record['elapsedMs'] <= 60000, 'Invalid node trace.', 'WORKER_PROTOCOL')
                inputs = {name: values[ref['nodeId']][ref['port']] for name, ref in node['inputs'].items()}
                key = computation_key(node, inputs)
                output_bytes = canonical(record['outputs'])
                require(key == record['key'] and hashlib.sha256(output_bytes).hexdigest() == record['outputHash'], 'Node hash differs.', 'WORKER_PROTOCOL')
                d = find_descriptor(self.registry, node['descriptorId']); ports = {p['name']: p for p in d['outputs']}
                exact(record['outputs'], {p['name'] for p in d['outputs'] if p['required']}, ports)
                require(len(canonical(inputs)) <= d['budget']['maxInputBytes'] and len(output_bytes) <= d['budget']['maxOutputBytes'], 'Node byte budget exceeded.', 'BUDGET_EXCEEDED')
                from pcg_fields import binding, validate_field
                for name, value in record['outputs'].items():
                    validate_engine_value(value, ports[name]['type'])
                    if value.get('type') == 'HeightPreviewInfo':
                        from pcg_heightmap import preview_info
                        require(value == preview_info(inputs['raster'], node['parameters']['layout']),
                                'Preview does not match the source raster.', 'WORKER_PROTOCOL')
                    if value.get('type') == 'HeightRaster' and node['descriptorId'] == 'refmuse.pcg.heightmap_mesh':
                        from pcg_heightmap import terrain_raster
                        expected = terrain_raster(inputs['raster'], node['parameters'])
                        require(value == expected, 'Terrain raster differs from the saved elevation settings.', 'WORKER_PROTOCOL')
                    if value.get('type') in {'Mesh', 'PointSet', 'InstanceSet'}:
                        geometry_binding = binding(value)
                        geometries[content_hash(geometry_binding)] = value
                        geometry_keys[(record['nodeId'], name)] = geometry_binding['contentHash']
                for value in record['outputs'].values():
                    if value.get('type') in {'Field', 'Selection'}:
                        source = geometries.get(content_hash(value['binding']))
                        require(source is not None, 'Field has no evaluated source geometry.', 'FIELD_BINDING_MISMATCH')
                        validate_field(value, source)
                        expected = [binding(v) if v.get('type') in {'Mesh', 'PointSet', 'InstanceSet'} else v.get('binding') for v in inputs.values() if v.get('type') in {'Mesh', 'PointSet', 'InstanceSet', 'Field', 'Selection'}]
                        require(value['binding'] in expected, 'Field binding differs from node inputs.', 'FIELD_BINDING_MISMATCH')
                    if value.get('type') == 'DiagnosticReport':
                        source = geometries.get(content_hash(value.get('binding')))
                        require(source is not None and value == summarize(source), 'Geometry report differs from evaluated geometry.', 'WORKER_PROTOCOL')
                if record['cacheHit']:
                    require(key in request['cache'] and record['outputs'] == request['cache'][key], 'Worker cache claim differs.', 'WORKER_PROTOCOL'); hits.append(node['nodeId'])
                else: computed.append(node['nodeId'])
                values[node['nodeId']] = record['outputs']; accepted.append((key, record['outputs']))
                timings.append({'nodeId': node['nodeId'], 'elapsedMs': record['elapsedMs'], 'cacheHit': record['cacheHit'], 'outputBytes': len(output_bytes)})
            require(result['computedNodes'] == computed and result['cacheHits'] == hits and result['outputs'] == values[request['plan']['target']], 'Execution set differs.', 'WORKER_PROTOCOL')
            from pcg_preview import render_preview_svg
            previews, preview_bytes = {}, 0
            for (node_id, port), key in geometry_keys.items():
                if key not in previews:
                    previews[key] = render_preview_svg(values[node_id][port])
                # Charge each logical preview, even when backing bytes repeat.
                preview_bytes += len(previews[key])
                require(preview_bytes <= 16 * 1024 * 1024, 'Stage previews exceed the aggregate byte budget.', 'BUDGET_EXCEEDED')
            with self.store._guard(self.store._project_path(task['projectId'])):
                document = self._project(task['projectId'], task['revision'])
                with self.lock:
                    require(not self.closed and not task['_cancel'].is_set(), 'Task cancelled.', 'WORKER_CANCELLED', 409)
                    require(self.latest.get((task['projectId'], task['nodeId'])) == task['jobId'], 'Newer run superseded this task.', 'STALE_RUN', 409)
                    outputs = result['outputs']; summaries = {}; artifacts = []; stages = []
                    # Only the newest successful raw output for a node is usable
                    # by export. Keep older immutable receipts and disk artifacts.
                    superseded = [
                        old for old in self.tasks.values()
                        if old is not task and old['projectId'] == task['projectId']
                        and old['nodeId'] == task['nodeId'] and old['_outputs'] is not None
                    ]
                    raw_bytes = len(canonical(outputs))
                    retained = sum(old.get('_output_bytes', 0) for old in self.tasks.values())
                    replaced = sum(old.get('_output_bytes', 0) for old in superseded)
                    require(retained - replaced + raw_bytes <= 64 * 1024 * 1024,
                            'Retained geometry capacity reached.', 'TASK_CAPACITY', 503)
                    geometry_summaries = {}

                    def summary_for(key, value):
                        if key not in geometry_summaries:
                            geometry_summaries[key] = self.assets.summary(task['projectId'], value)
                        return copy.deepcopy(geometry_summaries[key])

                    from pcg_fields import digest as geometry_digest
                    for name, value in outputs.items():
                        if value.get('type') in {'Mesh', 'PointSet', 'InstanceSet'}:
                            # The response's final outputs are separately parsed.
                            # Key by exact content, not Python's numeric equality.
                            summary = summaries[name] = summary_for(geometry_digest(value), value)
                            artifacts.append(self.assets.publish(task, name, value, 'glb', prepared_summary=summary))
                            artifacts.append(self.assets.publish(task, name, value, 'json', prepared_summary=summary))
                            body = previews[geometry_keys[(request['plan']['target'], name)]]
                            artifacts.append(self.assets.publish(task, name, value, 'svg', prepared_body=body, prepared_summary=summary))
                        elif value.get('type') == 'InstanceBatch':
                            summaries[name] = module_summary(value)
                            artifacts.extend(self._publish_batch(task, name, value, summaries[name]))
                        elif value.get('type') == 'ModulePrototype':
                            summaries[name] = module_summary(value)
                            artifacts.append(self.assets.publish(task, name, value['mesh'], 'glb'))
                        elif value.get('type') in ROAD_TYPES | BUILDING_TYPES | {'HeightField', 'HeightRaster', 'HeightPreviewInfo'}:
                            summaries[name] = module_summary(value)
                            if value['type']=='BuildingUnit':
                                artifacts.append(self.assets.publish(task, name, value['mesh'], 'glb'))
                            artifacts.append(self.assets.publish(task, name, value, 'json', prepared_summary=summaries[name]))
                            if value.get('type') == 'HeightRaster':
                                from pcg_heightmap import REGION_MASK_DESCRIPTOR, render_region_mask_svg
                                if task['descriptorId'] == REGION_MASK_DESCRIPTOR:
                                    artifacts.append(self.assets.publish(task, name, value, 'svg',
                                                           prepared_body=render_region_mask_svg(value),
                                                           prepared_summary=summaries[name]))
                        elif value.get('type') in MODULE_TYPES | SURFACE_TYPES: summaries[name] = module_summary(value)
                        elif value.get('type') == 'DiagnosticReport': summaries[name] = copy.deepcopy(value)
                        else:
                            summaries[name] = {k: copy.deepcopy(v) for k, v in value.items() if k not in {'values', 'pixels'}}
                            items = value.get('values', value.get('pixels', []))
                            summaries[name].update(count=len(items), sample=copy.deepcopy(items[:64]))
                    if descriptor['id'] == 'refmuse.pcg.heightmap_mesh':
                        from pcg_height_tile_stats import HEIGHT_TILE_STATS_PORT, height_tile_ranges
                        _, _, parameters = self._node(document, task['nodeId'])
                        raster_asset = next(asset for asset in artifacts if asset['port'] == 'raster' and asset['format'] == 'json')
                        tile_ranges = height_tile_ranges(outputs['raster'], parameters, raster_asset['sha256'])
                        artifacts.append(self.assets.publish(
                            task, HEIGHT_TILE_STATS_PORT, outputs['previewInfo'], 'json',
                            prepared_body=canonical(tile_ranges), prepared_summary=tile_ranges))
                    for record in result['records']:
                        stage = {'nodeId': record['nodeId'], 'runId': task['runId'], 'jobId': task['jobId'], 'inputHash': task['inputHash'], 'outputHash': record['outputHash'], 'cacheHit': record['cacheHit'], 'elapsedMs': record['elapsedMs'], 'outputs': {}, 'assets': []}
                        for port, value in record['outputs'].items():
                            if value.get('type') in {'Mesh', 'PointSet', 'InstanceSet'}:
                                key = geometry_keys[(record['nodeId'], port)]
                                summary = stage['outputs'][port] = summary_for(key, value)
                                stage['assets'].append(self.assets.publish(task, port, value, 'svg', producer_node_id=record['nodeId'], prepared_body=previews[key], prepared_summary=summary))
                            elif value.get('type') in MODULE_TYPES | SURFACE_TYPES | ROAD_TYPES | BUILDING_TYPES | {'HeightRaster', 'HeightPreviewInfo'}: stage['outputs'][port] = module_summary(value)
                            elif value.get('type') == 'DiagnosticReport': stage['outputs'][port] = copy.deepcopy(value)
                            else:
                                stage['outputs'][port] = {k: copy.deepcopy(v) for k, v in value.items() if k not in {'values', 'pixels'}}
                                items = value.get('values', value.get('pixels', []))
                                stage['outputs'][port].update(count=len(items), sample=copy.deepcopy(items[:64]))
                        stages.append(stage)
                    public = {'stagePreviews': stages, 'outputs': summaries, 'assets': artifacts, 'report': {'contractVersion': 1, 'type': 'DiagnosticReport', 'operation': descriptor['id'], 'inputHash': task['inputHash'], 'outputHash': content_hash(outputs), 'computedNodes': computed, 'cacheHits': hits, 'timings': timings, 'queueWaitMs': queue_wait_ms, 'workerElapsedMs': sum(t['elapsedMs'] for t in timings), 'elapsedMs': (time.perf_counter() - started) * 1000}}
                    task.update(status='succeeded', progress=1, result=public, resultHash=content_hash(public),
                                _outputs=outputs, _output_bytes=raw_bytes)
                    for old in superseded:
                        old.update(_outputs=None, _output_bytes=0)
                    for key, value in accepted: self.cache.put(task['projectId'], key, value)
        except PCGError as exc:
            with self.lock: task.update(status='cancelled' if task['_cancel'].is_set() else 'failed', error={'code': 'WORKER_CANCELLED' if task['_cancel'].is_set() else exc.code, 'message': exc.message})
        except StoreError as exc:
            with self.lock: task.update(status='failed', error={'code': exc.code, 'message': exc.message})
        except (OSError, ValueError, TypeError, KeyError, ImportError, RecursionError):
            with self.lock: task.update(status='failed', error={'code': 'WORKER_PROTOCOL', 'message': 'Geometry worker response could not be validated.'})
        except Exception as exc:
            # An unexpected host exception must still complete the task as failed.
            # Expose its type, never exception arguments containing request data.
            with self.lock:
                task.update(status='cancelled' if task['_cancel'].is_set() else 'failed',
                            error={'code': 'WORKER_CANCELLED' if task['_cancel'].is_set() else 'WORKER_CRASH',
                                   'message': 'Geometry host failed: ' + type(exc).__name__})
        finally:
            task['_node_progress'] = None
            if geometry_owned: self.geometry_slot.release()
            self.slots.release(); task['_event'].set()

    def cancel(self, handle):
        validate_identity(handle, handle=True)
        with self.store._guard(self.store._project_path(handle['projectId'])):
            task, stale = self._owned(handle)
            require(not stale, 'Cannot mutate a stale task.', 'REVISION_CONFLICT', 409)
            with self.lock:
                if task['status'] in {'queued', 'running'}:
                    task['_cancel'].set()
                    process = task['_process']
                    if process is not None and process.poll() is None: process.kill()
                return {'task': self._public(task)}

    def cancel_obsolete(self, handle):
        """Cancel only this host's exact task, even after its saved graph changed.

        Viewport invalidation can race the save or remove the original node. The
        complete runtime-owned handle remains the cancellation capability; it
        grants no result validation, artifact reads, or execution at an old revision.
        """
        validate_identity(handle, handle=True)
        with self.store._guard(self.store._project_path(handle['projectId'])):
            task, stale = self._owned(handle)
            with self.lock:
                if task['status'] in {'queued', 'running'}:
                    task['_cancel'].set()
                    process = task['_process']
                    if process is not None and process.poll() is None: process.kill()
                return {'task': self._public(task, stale)}

    def _publish_batch(self, task, port, value, summary):
        model = self.assets.publish(task, port, value, 'glb', prepared_summary=summary)
        prototypes = []
        files = []
        for index, prototype in enumerate(value['prototypes'], start=1):
            artifact = self.assets.publish(task, f'prototype{index}', prototype['mesh'], 'glb')
            prototypes.append(artifact)
            files.append({**module_summary(prototype), 'port': artifact['port'], 'sha256': artifact['sha256'],
                          'bytes': artifact['bytes'], 'file': artifact['sha256'] + '.glb'})
        manifest = {'contractVersion': 1, 'type': 'InstanceBatchManifest', 'coordinates': value['coordinates'],
                    'batchHash': content_hash(value), 'prototypes': files, 'instances': value['instances']}
        document = self.assets.publish(task, port, value, 'json', prepared_body=canonical(manifest), prepared_summary=summary)
        return [model, document, *prototypes]

    def export(self, payload):
        validate_identity(payload, handle=True, optional={'format', 'port'})
        handle = {k: payload[k] for k in HANDLE}
        with self.store._guard(self.store._project_path(handle['projectId'])):
            self._verify_locked(handle)
            task, _ = self._owned(handle)
            require(task['_outputs'] is not None, 'Diagnostic reports cannot export geometry.', 'RESULT_UNAVAILABLE', 409)
            candidates = [name for name, value in task['_outputs'].items() if value.get('type') in ROAD_TYPES | BUILDING_TYPES |
                          {'Mesh', 'PointSet', 'InstanceSet', 'InstanceBatch', 'ModulePrototype', 'HeightField', 'HeightRaster'}]
            port = payload.get('port', candidates[0] if candidates else None)
            format = payload.get('format', 'glb')
            require(format in {'glb', 'json', 'zip', 'png'}, 'Unsupported export format.', 'FORMAT_UNSUPPORTED')
            if format == 'png':
                require(task['descriptorId'] in {'refmuse.pcg.heightmap_blend', 'refmuse.pcg.heightmap_mesh'}
                        and (payload.get('port', 'raster') == 'raster'),
                        'Linear PNG export requires a blend or calibrated terrain raster.', 'FORMAT_UNSUPPORTED')
                from pcg_height_export import build_linear_blend_png, height_calibration
                raster = task['_outputs']['raster']
                calibration = None
                if task['descriptorId'] == 'refmuse.pcg.heightmap_mesh':
                    require(raster['encoding'] == 'uint16-le',
                            'Calibrated PNG requires exact 16-bit samples. Export the R32F pack to preserve fractional heights.',
                            'HEIGHT_PNG_PRECISION', 409)
                    document = self._project(handle['projectId'], handle['revision'])
                    _, _, parameters = self._node(document, handle['nodeId'])
                    calibration = height_calibration(raster, parameters)
                    calibration['elevation']['normalizedSample'] = 'code/65535'
                body, summary = build_linear_blend_png(raster, calibration)
                artifact = self.assets.publish(task, 'raster', raster, 'png',
                                               prepared_body=body, prepared_summary=summary)
                return {'ok': True, 'artifact': artifact}
            if format == 'zip':
                require(task['descriptorId'] == 'refmuse.pcg.heightmap_mesh'
                        and (payload.get('port', 'raster') == 'raster'),
                        'Height packs require the calibrated terrain node and its raster port.', 'FORMAT_UNSUPPORTED')
                from pcg_height_export import build_height_pack
                document = self._project(handle['projectId'], handle['revision'])
                _, _, parameters = self._node(document, handle['nodeId'])
                raster = task['_outputs']['raster']
                body, manifest = build_height_pack(raster, parameters)
                artifact = self.assets.publish(task, 'raster', raster, 'zip',
                                               prepared_body=body, prepared_summary=manifest)
                return {'ok': True, 'artifact': artifact}
            if any(value.get('type') == 'InstanceBatch' for value in task['_outputs'].values()):
                published = next((item for item in task['result']['assets'] if item['port'] == port and item['format'] == format), None)
                if published is not None:
                    return {'ok': True, 'artifact': copy.deepcopy(published)}
            require(isinstance(port, str) and port in candidates, 'No geometry output on this port.', 'PORT_UNKNOWN')
            require(task['_outputs'][port].get('type') != 'InstanceBatch', 'Unsupported batch export.', 'FORMAT_UNSUPPORTED')
            value = task['_outputs'][port]
            summary = module_summary(value) if value.get('type') in ROAD_TYPES | BUILDING_TYPES | {'HeightField', 'HeightRaster'} else None
            export_value=value['mesh'] if value.get('type')=='ModulePrototype' or (value.get('type')=='BuildingUnit' and format=='glb') else value
            artifact = self.assets.publish(task, port, export_value, format,
                                           prepared_summary=summary)
            return {'ok': True, 'artifact': artifact}

    def download(self, handle, artifact_id):
        validate_identity(handle, handle=True)
        with self.store._guard(self.store._project_path(handle['projectId'])):
            task, stale = self._owned(handle)
            require(not stale and task['status'] == 'succeeded', 'Artifact belongs to a stale or unsuccessful task.', 'REVISION_CONFLICT', 409)
            return self.assets.read(task, artifact_id)

    @staticmethod
    def _task_model(task, artifact_id):
        return next((asset for asset in task['result'].get('assets', [])
                     if asset['artifactId'] == artifact_id and asset['format'] == 'glb' and
                     asset['role'] == 'model' and asset['producerNodeId'] == task['nodeId']), None)

    def model_update(self, payload):
        """Read the current model and an exact same-target base for one response."""
        from pcg_preview_stream import MAX_PREVIEW_BYTES, build_preview
        exact(payload, {'target', 'base'})
        target, base = payload['target'], payload['base']
        for ref in (target, base):
            exact(ref, {'handle', 'artifactId'})
            validate_identity(ref['handle'], handle=True)
            token(ref['artifactId'])
        current, prior = target['handle'], base['handle']
        require(current['projectId'] == prior['projectId'] and current['nodeId'] == prior['nodeId'],
                'Model update belongs to a different target.', 'TASK_IDENTITY_MISMATCH', 409)
        require(self.model_update_slot.acquire(blocking=False), 'Model update comparison is busy.', 'TASK_CAPACITY', 503)
        try:
            project = self.store._project_path(current['projectId'])
            with self.store._guard(project):
                task, stale = self._owned(current)
                require(not stale and task['status'] == 'succeeded',
                        'Artifact belongs to a stale or unsuccessful task.', 'REVISION_CONFLICT', 409)
                model = self._task_model(task, target['artifactId'])
                require(model is not None, 'No managed final GLB for this target.', 'ASSET_UNMANAGED', 404)
                body, _ = self.assets.read(task, model['artifactId'])
                if len(body) > MAX_PREVIEW_BYTES:
                    return body, None
                with self.lock:
                    previous = self.tasks.get(prior['jobId'])
                    if (previous is None or previous is task or previous['status'] != 'succeeded' or
                            prior['revision'] > current['revision'] or any(previous[k] != prior[k] for k in HANDLE)):
                        return body, None
                    base_model = self._task_model(previous, base['artifactId'])
                if (base_model is None or base_model['port'] != model['port'] or base_model['bytes'] != len(body)):
                    return body, None
                try:
                    base_body, _ = self.assets.read(previous, base_model['artifactId'])
                except (PCGError, OSError):
                    return body, None

            # Compare independently re-read bytes outside the project guard.
            # Adapt only the asset ID and logical URL fields of preview-stream v1.
            def metadata(asset):
                asset_id = asset['artifactId']
                return {'assetId': asset_id, 'sha256': asset['sha256'], 'bytes': asset['bytes'],
                        'url': f'/api/assets/{asset_id}.glb'}
            try:
                descriptor, patch = build_preview(body, metadata(model), base_body, metadata(base_model))
            except (PCGError, ValueError, TypeError, KeyError, IndexError, RecursionError):
                descriptor, patch = None, None
            with self.store._guard(project):
                rechecked, stale = self._owned(current)
                require(rechecked is task and not stale and task['status'] == 'succeeded',
                        'Model update target changed.', 'REVISION_CONFLICT', 409)
            # Include the descriptor in the wire-size comparison.
            if patch is not None and len(patch) + len(canonical(descriptor)) < len(body):
                return patch, descriptor
            return body, None
        finally:
            self.model_update_slot.release()

    def _owned(self, handle):
        validate_identity(handle, handle=True)
        document = self._project(handle['projectId'])
        with self.lock:
            task = self.tasks.get(handle['jobId'])
            require(task is not None, 'Task not found in this host.', 'TASK_NOT_FOUND', 404)
            require(all(task[k] == handle[k] for k in HANDLE), 'Task handle identity differs.', 'TASK_IDENTITY_MISMATCH', 409)
            return task, document['revision'] != task['revision'] or self.latest.get((task['projectId'], task['nodeId'])) != task['jobId']

    def read(self, handle):
        task, stale = self._owned(handle)
        with self.lock: return {'task': self._public(task, stale)}

    def wait(self, payload):
        validate_identity(payload, handle=True, optional={'timeoutMs'})
        timeout = payload.get('timeoutMs', 1000); integer(timeout, 0, 20000)
        handle = {k: payload[k] for k in HANDLE}
        task, _ = self._owned(handle)
        task['_event'].wait(timeout / 1000)
        return self.read(handle)

    def verify(self, handle):
        validate_identity(handle, handle=True)
        with self.store._guard(self.store._project_path(handle['projectId'])):
            return self._verify_locked(handle)

    def _verify_locked(self, handle):
        task, stale = self._owned(handle)
        require(not stale, 'Result belongs to an old saved revision.', 'REVISION_CONFLICT', 409)
        with self.lock:
            require(task['status'] == 'succeeded', 'Task has no successful report.', 'RESULT_UNAVAILABLE', 409)
            require(task['resultHash'] == content_hash(task['result']), 'Result identity changed.', 'RESULT_HASH_MISMATCH', 409)
            if task['_outputs'] is None:
                require(task['result']['report']['inputHash'] == task['inputHash'], 'Report identity changed.', 'RESULT_HASH_MISMATCH', 409)
            else:
                # Verification needs the fresh saved plan and its identity,
                # not optional cache entries for a worker it never submits.
                _, _, current_hash = self._prepare({k: task[k] for k in IDENTITY}, include_worker_cache=False)
                require(current_hash == task['inputHash'], 'Saved graph inputs changed.', 'RESULT_HASH_MISMATCH', 409)
                require(content_hash(task['_outputs']) == task['result']['report']['outputHash'], 'Internal geometry changed.', 'RESULT_HASH_MISMATCH', 409)
                for artifact in task['result']['assets']: self.assets.read(task, artifact['artifactId'])
                for stage in task['result'].get('stagePreviews', []):
                    for artifact in stage['assets']: self.assets.read(task, artifact['artifactId'])
            return {'ok': True, 'verified': True, 'jobId': task['jobId'], 'inputHash': task['inputHash'], 'resultHash': task['resultHash']}

    def list_tasks(self, project_id, node_id):
        token(project_id); token(node_id)
        document = self._project(project_id)
        self._node(document, node_id)
        with self.lock:
            return {'tasks': [self._public(t, document['revision'] != t['revision'] or self.latest.get((t['projectId'], t['nodeId'])) != t['jobId']) for t in reversed(list(self.tasks.values())) if t['projectId'] == project_id and t['nodeId'] == node_id]}

    def active_count(self):
        with self.lock:
            return sum(t['status'] in {'queued', 'running'} for t in self.tasks.values())

    def close(self):
        with self.lock:
            self.closed = True
            tasks = list(self.tasks.values())
            for task in tasks:
                task['_cancel'].set()
                process = task['_process']
                if process and process.poll() is None: process.kill()
        for task in tasks:
            thread = task['_thread']
            if thread: thread.join(timeout=6)
        self.assets.clear_summary_cache()
