"""Immutable, job-bound geometry exports. Only the host writes managed outputs."""
from __future__ import annotations
import hashlib
import copy
import os
from pathlib import Path
import stat
import threading
import urllib.parse
from collections import OrderedDict
from pcg_contracts import BUILDING_TYPES, PCGError, ROAD_TYPES, canonical, require, safe_components, token, validate_engine_value

MAX_ASSET_BYTES = 64 * 1024 * 1024


class GeometryAssetBroker:
    def __init__(self, store):
        self.store = store
        self.records = {}
        self._summaries = OrderedDict()
        self._summary_bytes = 0
        self._summary_lock = threading.Lock()

    def read_heightmap(self, document, path):
        import base64
        import re
        from pcg_heightmap import MAX_PNG_BYTES, png_dimensions
        require(isinstance(path, str) and re.fullmatch(r'assets/[a-f0-9]{64}\.png', path),
                'Select a height PNG from this project.', 'INPUT_UNAVAILABLE', 409)
        asset = next((item for item in document['assets'] if item['path'] == path), None)
        require(asset and 0 < asset['bytes'] <= MAX_PNG_BYTES and asset['sha256'] == path[7:-4],
                'Height PNG must be a registered project asset of at most 1 MiB.', 'HEIGHTMAP_FORMAT')
        candidate = self.store._project_path(document['id']).parent / path
        try:
            safe_components(candidate)
            info = candidate.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == asset['bytes'],
                    'Height PNG is not a regular project file of the registered size.', 'ASSET_HASH_MISMATCH')
            with candidate.open('rb') as stream:
                opened = os.fstat(stream.fileno())
                require((opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino) and opened.st_nlink == 1,
                        'Height PNG was replaced or linked.', 'ASSET_PATH_FORBIDDEN')
                body = stream.read(MAX_PNG_BYTES + 1)
            safe_components(candidate)
        except OSError as exc:
            raise PCGError('INPUT_UNAVAILABLE', 'The saved height PNG is missing or unreadable.', 409) from exc
        require(len(body) == asset['bytes'] and hashlib.sha256(body).hexdigest() == asset['sha256'],
                'Height PNG has changed.', 'ASSET_HASH_MISMATCH')
        png_dimensions(body)
        return base64.b64encode(body).decode('ascii')

    def summary(self, project_id, value):
        from pcg_geometry import validate_geometry, summarize
        token(project_id)
        validate_geometry(value)
        key = (project_id, hashlib.sha256(canonical(value)).hexdigest())
        with self._summary_lock:
            cached = self._summaries.get(key)
            if cached is not None:
                self._summaries.move_to_end(key)
                return copy.deepcopy(cached[0])
        report = summarize(value)
        size = len(canonical(report))
        with self._summary_lock:
            if size <= 4 * 1024 * 1024:
                previous = self._summaries.pop(key, None)
                if previous is not None: self._summary_bytes -= previous[1]
                self._summaries[key] = (copy.deepcopy(report), size)
                self._summary_bytes += size
                while len(self._summaries) > 32 or self._summary_bytes > 4 * 1024 * 1024:
                    _, (_, removed) = self._summaries.popitem(last=False)
                    self._summary_bytes -= removed
        return copy.deepcopy(report)

    def clear_summary_cache(self):
        with self._summary_lock:
            self._summaries.clear()
            self._summary_bytes = 0

    @staticmethod
    def _handle(task):
        from pcg_runtime import HANDLE
        return {k: task[k] for k in HANDLE}

    def publish(self, task, port, value, format, producer_node_id=None, prepared_body=None, *, prepared_summary=None):
        from pcg_geometry import validate_geometry
        from pcg_export import export_glb
        if value.get('type') in ROAD_TYPES | BUILDING_TYPES | {'HeightField', 'HeightRaster', 'HeightPreviewInfo'}:
            validate_engine_value(value, value['type'])
            derived_raster = value.get('type') == 'HeightRaster' and format in {'zip', 'svg', 'png'} and isinstance(prepared_body, bytes)
            require(prepared_summary is not None and (format == 'json' or derived_raster),
                    'Structured publication requires a bounded summary and a compatible format.', 'FORMAT_UNSUPPORTED')
        elif value.get('type') == 'InstanceBatch':
            validate_engine_value(value, 'InstanceBatch')
            require(prepared_summary is not None and format in {'glb', 'json'},
                    'Batch publication requires a bounded summary and GLB or manifest.', 'FORMAT_UNSUPPORTED')
        else:
            validate_geometry(value)
        producer_node_id = producer_node_id or task['nodeId']; token(producer_node_id)
        token(port, 32)
        require(format in {'glb', 'json', 'svg'} or (format in {'zip', 'png'} and value.get('type') == 'HeightRaster'),
                'Unsupported export format.', 'FORMAT_UNSUPPORTED')
        if format == 'svg':
            from pcg_preview import render_preview_svg
            body = render_preview_svg(value) if prepared_body is None else prepared_body
        elif format == 'glb':
            body = export_glb(value)
        else:
            body = canonical(value) if prepared_body is None else prepared_body
        require(isinstance(body, bytes) and 0 < len(body) <= MAX_ASSET_BYTES, 'Export exceeds byte budget.', 'BUDGET_EXCEEDED')
        if format == 'glb':
            import struct
            require(len(body) >= 20 and body[:4] == b'glTF' and struct.unpack_from('<II', body, 4) == (2, len(body)), 'Exporter returned an invalid GLB.', 'WORKER_PROTOCOL')
        sha = hashlib.sha256(body).hexdigest()
        # Unique ID binds run+port+format even when immutable bytes are shared.
        artifact_id = 'pcga_' + hashlib.sha256(canonical({'handle': self._handle(task), 'producerNodeId': producer_node_id, 'port': port, 'format': format, 'sha256': sha})).hexdigest()
        existing = self.records.get(artifact_id)
        if existing:
            self.read(task, artifact_id); return copy.deepcopy(existing['public'])
        project = self.store._project_path(task['projectId']); safe_components(project)
        directory = project.parent / 'outputs' / 'pcg'
        outputs = project.parent / 'outputs'; safe_components(outputs)
        directory.mkdir(exist_ok=True); safe_components(directory)
        directory = directory / task['jobId']; directory.mkdir(exist_ok=True); safe_components(directory)
        target = directory / (sha + '.' + format)
        if os.path.lexists(target):
            safe_components(target)
            require(target.is_file() and target.stat().st_nlink == 1 and target.read_bytes() == body, 'Managed output differs.', 'ASSET_HASH_MISMATCH')
        else:
            temporary = directory / ('.' + artifact_id + '.tmp')
            try:
                with temporary.open('xb') as stream:
                    stream.write(body); stream.flush(); os.fsync(stream.fileno())
                os.replace(temporary, target)
            finally:
                if temporary.exists(): temporary.unlink()
        query = urllib.parse.urlencode(self._handle(task))
        public = {'artifactId': artifact_id, 'sha256': sha, 'bytes': len(body), 'format': format,
                  'mime': {'glb': 'model/gltf-binary', 'json': 'application/json', 'svg': 'image/svg+xml',
                           'zip': 'application/zip', 'png': 'image/png'}[format],
                  'role': {'glb': 'model', 'json': 'data', 'svg': 'preview', 'zip': 'data', 'png': 'data'}[format],
                  'producerNodeId': producer_node_id, 'port': port, 'jobId': task['jobId'], 'runId': task['runId'], 'inputHash': task['inputHash'],
                  'projectId': task['projectId'], 'revision': task['revision'],
                  # Callers that publish one verified graph may supply this
                  # exact content's summary from that publication only.
                  'summary': self.summary(task['projectId'], value) if prepared_summary is None else copy.deepcopy(prepared_summary),
                  'url': '/api/pcg/artifacts/' + artifact_id + '?' + query}
        self.records[artifact_id] = {'public': public, 'handle': self._handle(task), 'path': target}
        return copy.deepcopy(public)

    def read(self, task, artifact_id):
        token(artifact_id)
        record = self.records.get(artifact_id)
        require(record is not None and record['handle'] == self._handle(task), 'Artifact is not owned by this task.', 'ASSET_UNMANAGED', 404)
        target = record['path']; safe_components(target); info = target.stat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == record['public']['bytes'] and info.st_size <= MAX_ASSET_BYTES, 'Unsafe managed output.', 'ASSET_PATH_FORBIDDEN')
        with target.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            require((opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino) and opened.st_nlink == 1, 'Output changed during open.', 'ASSET_CHANGED')
            # Use the already checked length, with one extra byte to detect growth.
            body = stream.read(info.st_size + 1)
        safe_components(target)
        require(len(body) == info.st_size, 'Export length differs.', 'ASSET_HASH_MISMATCH')
        require(hashlib.sha256(body).hexdigest() == record['public']['sha256'], 'Export hash differs.', 'ASSET_HASH_MISMATCH')
        return body, copy.deepcopy(record['public'])
