"""Project-scoped PCG geometry packages, assembled from verified native exports."""
from __future__ import annotations

import hashlib
from itertools import islice
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
import urllib.parse

from pcg_assets import MAX_ASSET_BYTES
from pcg_runtime import HANDLE
from pcg_legacy_scene import EDIT_SCOPES, load_registered_scene
from pcg_contracts import PCGError, canonical, content_hash, exact, parse_json, require, safe_components, token
from pcg_height_tile_stats import HEIGHT_TILE_STATS_PORT, MAX_RASTER_JSON_BYTES, MAX_STATS_BYTES, height_tile_ranges, verify_height_tile_ranges
from pcg_scene_cache import CHECKSUM_BYTES, MAX_CACHE_BYTES, cache_slot, restore_scene_cache, store_scene_cache
from workbench_lifecycle import atomic_write_json

MAX_PARTS = 24
MAX_FILES = 96
MAX_PACKAGE_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 65536
MAX_STEP_COMPARISON_BYTES = 2 * 1024 * 1024
COORDINATES = {'unit': 'meter', 'up': 'Y', 'handedness': 'right'}
PRODUCTION = {'materials': 'M3_BRIDGE_UNAVAILABLE',
              'collision': 'ENGINE_ASSETS_UNVERIFIED', 'lod': 'M3_BRIDGE_UNAVAILABLE'}


def digest(value):
    require(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value),
            'Expected a lowercase SHA-256.', 'INVALID_SCENE')
    return value


def graph_hash(document):
    canvas = document['canvas']
    return content_hash({key: canvas[key] for key in ('nodes', 'edges')})


def compose_models(models):
    """Relocate table indices in the native export subset. Keep instance TRS and mesh sharing."""
    out = {'asset': {'version': '2.0', 'generator': 'Refmuse PCG scene v1'},
           'scene': 0, 'scenes': [{'nodes': []}], 'extras': COORDINATES,
           'nodes': [], 'meshes': [], 'accessors': [], 'bufferViews': []}
    binary = bytearray()
    vertices = triangles = rendered = 0
    names = set()
    for name, body in models:
        json_length, kind = struct.unpack_from('<I4s', body, 12)
        end = 20 + json_length
        require(kind == b'JSON' and end + 8 <= len(body),
                f'{name}: expected a nonempty native model.', 'INVALID_SCENE_MODEL')
        doc = parse_json(body[20:end])
        exact(doc, {'asset', 'scene', 'scenes', 'nodes', 'meshes', 'accessors', 'bufferViews', 'buffers', 'extras'})
        size, chunk = struct.unpack_from('<I4s', body, end)
        require(doc['asset']['generator'] == 'Refmuse PCG stdlib M2' and doc['extras'] == COORDINATES and
                chunk == b'BIN\x00' and size % 4 == 0 and end + 8 + size == len(body) and
                doc['buffers'] == [{'byteLength': size}],
                f'{name}: unsupported native GLB layout.', 'INVALID_SCENE_MODEL')
        offsets = {key: len(out[key]) for key in ('nodes', 'meshes', 'accessors', 'bufferViews')}
        face_counts = []
        for mesh in doc['meshes']:
            count = 0
            for primitive in mesh['primitives']:
                require(primitive['mode'] == 4, f'{name}: expected a triangle mesh.', 'INVALID_SCENE_MODEL')
                vertices += doc['accessors'][primitive['attributes']['POSITION']]['count']
                count += doc['accessors'][primitive['indices']]['count'] // 3
                primitive['attributes'] = {k: i + offsets['accessors'] for k, i in primitive['attributes'].items()}
                primitive['indices'] += offsets['accessors']
            triangles += count
            face_counts.append(count)
        for index, node in enumerate(doc['nodes']):
            rendered += face_counts[node['mesh']]
            node['mesh'] += offsets['meshes']
            node.setdefault('name', f'{name}:{index}')
            require(node['name'] not in names, f"Duplicate scene element '{node['name']}'.", 'SCENE_ID_COLLISION')
            names.add(node['name'])
        for accessor in doc['accessors']:
            accessor['bufferView'] += offsets['bufferViews']
        for view in doc['bufferViews']:
            view['byteOffset'] += len(binary)
        for key in offsets:
            out[key].extend(doc[key])
        out['scenes'][0]['nodes'].extend(i + offsets['nodes'] for i in doc['scenes'][doc['scene']]['nodes'])
        require(len(binary) + size <= MAX_ASSET_BYTES and len(out['meshes']) <= 64 and
                len(out['nodes']) <= 10000 and vertices <= 360000 and triangles <= 100000 and rendered <= 2000000,
                f'{name}: combined scene exceeds the viewer budget.', 'BUDGET_EXCEEDED')
        binary.extend(body[end + 8:])
    require(out['nodes'], 'Select at least one nonempty model.', 'INVALID_SCENE')
    out['buffers'] = [{'byteLength': len(binary)}]
    header = canonical(out)
    header += b' ' * (-len(header) % 4)
    size = 28 + len(header) + len(binary)
    require(len(header) <= 8 * 1024 * 1024 and size <= MAX_ASSET_BYTES,
            'Combined model exceeds the viewer byte budget.', 'BUDGET_EXCEEDED')
    return (struct.pack('<4sIII4s', b'glTF', 2, size, len(header), b'JSON') + header +
            struct.pack('<I4s', len(binary), b'BIN\x00') + binary)


def file_ref(body, format):
    return {'sha256': hashlib.sha256(body).hexdigest(), 'bytes': len(body), 'format': format}


def filename(ref):
    exact(ref, {'sha256', 'bytes', 'format'})
    require(ref['format'] in ('glb', 'json') and type(ref['bytes']) is int and 0 < ref['bytes'] <= MAX_ASSET_BYTES,
            'Invalid packaged file.', 'INVALID_SCENE')
    return f"{digest(ref['sha256'])}.{ref['format']}"


def read_file(path, size=None, limit=MAX_ASSET_BYTES):
    require(path.exists(), 'Scene file is missing.', 'SCENE_FILE_MISSING', 404)
    safe_components(path)
    expected = path.lstat()
    require(stat.S_ISREG(expected.st_mode) and expected.st_nlink == 1,
            'Unsafe scene file.', 'ASSET_PATH_FORBIDDEN')
    with path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        require((info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino) and
                info.st_nlink == 1 and 0 < info.st_size <= limit,
                'Unsafe scene file.', 'ASSET_PATH_FORBIDDEN')
        require(size is None or info.st_size == size, 'Scene file length differs.', 'ASSET_HASH_MISMATCH')
        body = stream.read(info.st_size + 1)
    safe_components(path)
    require(len(body) == info.st_size, 'Scene file length changed.', 'ASSET_HASH_MISMATCH')
    return body


class SceneStore:
    def __init__(self, runtime):
        self.runtime = runtime

    def _root(self, project):
        return self.runtime.store._project_path(project).parent / 'outputs' / 'pcg-scenes'

    def _read_project(self, project, revision):
        path = self.runtime.store._project_path(project)
        safe_components(path)
        document = self.runtime.store._read(path, migrate=False)
        require(document.get('id') == project and document.get('revision') == revision,
                'Saved scene project or revision changed.', 'REVISION_CONFLICT', 409)
        return document

    def _manifest(self, project, scene, revision):
        token(project)
        require(type(revision) is int and revision > 0, 'Invalid scene revision.', 'INVALID_SCENE')
        document = self._read_project(project, revision)
        directory, value = self._stored_manifest(project, scene)
        require(value['graphHash'] == graph_hash(document),
                'Scene does not match the saved graph.', 'REVISION_CONFLICT', 409)
        return directory, value, document

    def _stored_manifest(self, project, scene):
        digest(scene)
        directory = self._root(project) / scene
        raw = read_file(directory / 'manifest.json', limit=MAX_MANIFEST_BYTES)
        require(hashlib.sha256(raw).hexdigest() == scene, 'Scene manifest hash differs.', 'ASSET_HASH_MISMATCH')
        value = parse_json(raw)
        # The first isolated cache build wrote an optional manifest member.
        # Accept its scene as geometry, but load compute data only from the local cache.
        exact(value, {'contractVersion', 'type', 'sceneId', 'projectId', 'sourceRevision',
                      'graphHash', 'coordinates', 'production', 'sources', 'model'}, {'computeCache'})
        require(value['type'] == 'PcgGeometryScene' and type(value['contractVersion']) is int and
                value['contractVersion'] == 1 and value['coordinates'] == COORDINATES and
                value['production'] == PRODUCTION, 'Unsupported scene package.', 'INVALID_SCENE')
        require(value['projectId'] == project, 'Scene belongs to a different project.', 'CROSS_PROJECT', 409)
        return directory, value

    @staticmethod
    def _read(directory, ref):
        body = read_file(directory / filename(ref), ref['bytes'])
        require(hashlib.sha256(body).hexdigest() == ref['sha256'], 'Scene file hash differs.', 'ASSET_HASH_MISMATCH')
        return body

    def _open(self, project, revision, scene, *, warm_cache=True):
        directory, value, document = self._manifest(project, scene, revision)
        if any(key in document.get('settings', {}) for key in EDIT_SCOPES) and any(
                set(source.get('handle', {})) != HANDLE for source in value.get('sources', [])
                if isinstance(source, dict)):
            path = self.runtime.store._project_path(project)
            _, _, receipt, older, parts, _ = load_registered_scene(path, project)
            require(receipt['published'] == scene, 'Legacy scene differs from its registered publication.',
                    'REVISION_CONFLICT', 409)
            query = urllib.parse.urlencode({'projectId': project, 'revision': revision})
            return {'scene': older, 'sceneHash': scene, 'legacyReadOnly': True,
                    'process': {'sceneId': value['sceneId'], 'parts': parts},
                    'model': {**value['model'], 'artifactId': 'pcgs_' + scene, 'sceneHash': scene,
                              'projectId': project, 'nodeId': parts[0]['nodeId'], 'graphRevision': revision,
                              'role': 'model', 'url': f'/api/pcg/scene-model/{scene}?{query}'}}
        result = self._describe(project, revision, scene, directory, value, document)
        if warm_cache and result['process']:
            try:
                path, scope = cache_slot(directory.parents[2], project, value['sceneId'])
                body = read_file(path, limit=MAX_CACHE_BYTES + CHECKSUM_BYTES)
                restore_scene_cache(self.runtime, document, value['sources'], scope, scene, body)
            except (OSError, PCGError, RuntimeError):
                pass
        return result

    def _legacy_height_raster(self, directory, source, model_file):
        job = source['handle']['jobId']
        require(re.fullmatch(r'pcg_[a-f0-9]{32}', job), 'Invalid terrain job ID.', 'INVALID_SCENE')
        # The old geometry package points to the exact managed job but didn't
        # copy its raster. Only accept that job's own model and one raster.
        folder = directory.parents[1] / 'pcg' / job
        self._read(folder, model_file)
        candidates = list(islice(folder.iterdir(), 33))
        require(len(candidates) <= 32, 'Terrain job output exceeds inspection limits.', 'BUDGET_EXCEEDED')
        budget = 3*MAX_RASTER_JSON_BYTES
        found = None
        for path in candidates:
            if not re.fullmatch(r'[a-f0-9]{64}\.json', path.name):
                continue
            size = path.lstat().st_size
            if not 0 < size <= MAX_RASTER_JSON_BYTES:
                continue
            budget -= size
            require(budget >= 0, 'Terrain raster inspection exceeds byte limits.', 'BUDGET_EXCEEDED')
            raw = read_file(path, size, MAX_RASTER_JSON_BYTES)
            if b'"type":"HeightRaster"' not in raw[-96:]:
                continue
            require(found is None and hashlib.sha256(raw).hexdigest() == path.stem,
                    'Retained raster is ambiguous or has changed.', 'ASSET_HASH_MISMATCH')
            found = parse_json(raw), path.stem
        return found

    def _terrain_ranges(self, document, directory, source, model_file, preview):
        if document is None:
            return None
        _, descriptor, parameters = self.runtime._node(document, source['handle']['nodeId'])
        if descriptor['id'] != 'refmuse.pcg.heightmap_mesh':
            return None
        by_port = {item['port']: item['file'] for item in source['files'] if item['file']['format'] == 'json'}
        ref = by_port.get(HEIGHT_TILE_STATS_PORT)
        if ref is not None:
            require(ref['bytes'] <= MAX_STATS_BYTES, 'Height statistics exceed the byte limit.', 'INVALID_SCENE')
            return verify_height_tile_ranges(parse_json(self._read(directory, ref)), preview, parameters)
        try:
            ref = by_port.get('raster')
            if ref is not None:
                require(ref['bytes'] <= MAX_RASTER_JSON_BYTES, 'Terrain raster exceeds byte limits.', 'BUDGET_EXCEEDED')
                retained = parse_json(self._read(directory, ref)), ref['sha256']
            else:
                retained = self._legacy_height_raster(directory, source, model_file)
            if retained is not None:
                raster, digest = retained
                return verify_height_tile_ranges(height_tile_ranges(raster, parameters, digest), preview, parameters)
        except (PCGError, OSError):
            # The historical geometry remains usable when its optional raster is missing or damaged.
            pass
        return None

    def _describe(self, project, revision, scene, directory, value, document=None):
        sources = value['sources']
        require(isinstance(sources, list) and 1 <= len(sources) <= MAX_PARTS,
                'Invalid scene sources.', 'INVALID_SCENE')
        refs = {filename(value['model']): value['model']}
        node_id = None
        names = set()
        file_count = 0
        from pcg_runtime import validate_identity
        for source in sources:
            exact(source, {'name', 'handle', 'resultHash', 'model', 'files'})
            token(source['name'], 32)
            require(source['name'] not in names, 'Duplicate scene part.', 'SCENE_ID_COLLISION')
            names.add(source['name'])
            handle = source['handle']
            validate_identity(handle, handle=True)
            require(handle['projectId'] == project and handle['revision'] == value['sourceRevision'],
                    'Scene source project or revision differs.', 'INVALID_SCENE')
            digest(source['resultHash'])
            files = source['files']
            require(isinstance(files, list) and 1 <= len(files) <= MAX_FILES - file_count,
                    'Invalid scene files.', 'INVALID_SCENE')
            file_count += len(files)
            for item in files:
                exact(item, {'artifactId', 'port', 'file'})
                token(item['artifactId'], 80)
                token(item['port'], 32)
                key = filename(item['file'])
                require(key not in refs or refs[key] == item['file'], 'Conflicting scene file metadata.', 'INVALID_SCENE')
                refs[key] = item['file']
            if source['model'] is not None:
                require(any(item['artifactId'] == source['model'] and item['file']['format'] == 'glb' for item in files),
                        'Scene source model is missing.', 'INVALID_SCENE')
                node_id = node_id or handle['nodeId']
        require(node_id and value['model']['format'] == 'glb' and len(refs) <= MAX_FILES + 1 and
                sum(ref['bytes'] for ref in refs.values()) <= MAX_PACKAGE_BYTES, 'Scene file budget exceeded.', 'BUDGET_EXCEEDED')
        models = {item['artifactId']: (source, item['file']) for source in sources for item in source['files']
                  if source['model'] == item['artifactId']}
        by_file = {}
        for model, (source, ref) in models.items():
            by_file.setdefault(filename(ref), []).append(source)
        parts = []
        for key, ref in refs.items():
            raw = self._read(directory, ref)
            if key not in by_file:
                continue
            # Only single unnamed meshes are named by compose_models itself.
            # Named instances have no per-part contract in this first inspector.
            span, kind = struct.unpack_from('<I4s', raw, 12)
            if kind != b'JSON' or span > 1024 * 1024:
                continue
            layout = parse_json(raw[20:20 + span])
            nodes = layout.get('nodes')
            if not isinstance(nodes, list) or nodes != [{'mesh': 0}]:
                continue
            parts.extend({'instanceName': f"{source['name']}:0", 'name': source['name'],
                          'nodeId': source['handle']['nodeId']} for source in by_file[key])
        process = ({'sceneId': value['sceneId'], 'parts': parts}
                   if len(models) == len(parts) and len(parts) == sum(source['model'] is not None for source in sources)
                   and len(parts) == len({part['nodeId'] for part in parts}) and 0 < len(parts) <= 8
                   and all(source['model'] is not None for source in sources) else None)
        terrain = {}
        if len(models) == 1:
            source, model_file = next(iter(models.values()))
            metadata_file = next((item['file'] for item in source['files']
                                  if item['port'] == 'previewInfo'), None)
            if metadata_file is not None:
                from pcg_heightmap import validate_preview_info
                require(metadata_file['format'] == 'json' and metadata_file['bytes'] <= 1024,
                        'Invalid height preview metadata file.', 'INVALID_SCENE')
                terrain['heightPreview'] = validate_preview_info(parse_json(self._read(directory, metadata_file)))
                ranges = self._terrain_ranges(document, directory, source, model_file, terrain['heightPreview'])
                if ranges is not None:
                    terrain[HEIGHT_TILE_STATS_PORT] = ranges
        query = urllib.parse.urlencode({'projectId': project, 'revision': revision})
        return {'scene': value, 'sceneHash': scene, 'process': process,
                'model': {**value['model'], 'artifactId': 'pcgs_' + scene, 'sceneHash': scene,
                          'projectId': project, 'nodeId': node_id, 'graphRevision': revision, 'role': 'model',
                          'url': f'/api/pcg/scene-model/{scene}?{query}', **terrain}}

    def open(self, payload):
        exact(payload, {'projectId', 'revision'}, {'sceneHash', 'recoveryPreview', 'publishedPreview'})
        project, revision, scene = payload['projectId'], payload['revision'], payload.get('sceneHash')
        require('recoveryPreview' not in payload or payload['recoveryPreview'] is True,
                'Invalid recovery preview request.', 'INVALID_SCENE')
        require('publishedPreview' not in payload or (payload['publishedPreview'] is True
                and payload.get('recoveryPreview') is True and 'sceneHash' not in payload),
                'Published preview discovery requires the current project.', 'INVALID_SCENE')
        if 'sceneHash' in payload:
            digest(scene)
        else:
            require(payload.get('recoveryPreview') is True, 'Expected a scene hash.', 'INVALID_SCENE')
        with self.runtime.store._guard(self.runtime.store._project_path(project)):
            if payload.get('recoveryPreview'):
                pending = self._pending(project, revision, scene)
                if pending:
                    if pending['published']:
                        if scene is None:
                            if payload.get('publishedPreview'):
                                return self._open(project, revision, pending['published'])
                            return {'recovery': None}
                        return {**self._open(project, revision, pending['published']), 'recoveredFromSceneHash': scene}
                    scene = pending['baseSceneHash']
                    directory, old = self._stored_manifest(project, scene)
                    # The prior scene can identify its own visible parts. It
                    # still cannot supply editable parameters for the new graph.
                    prior = self._describe(project, revision, scene, directory, old)
                    query = urllib.parse.urlencode({'projectId': project, 'revision': revision})
                    return {'sceneHash': scene, 'process': None, 'recovery': {
                        'baseSceneHash': scene, 'sourceRevision': old['sourceRevision'],
                        'nodeId': pending['nodeId'], 'revision': revision, 'priorProcess': prior['process']},
                        'model': {**old['model'], 'artifactId': 'pcgs_' + scene, 'sceneHash': scene,
                                  'projectId': project, 'nodeId': pending['nodeId'], 'graphRevision': revision,
                                  'sourceRevision': old['sourceRevision'], 'role': 'model', 'recovery': True,
                                  'url': f'/api/pcg/scene-recovery-model/{scene}?{query}'}}
                if scene is None:
                    return {'recovery': None}
            return self._open(project, revision, scene)

    def step_comparison(self, payload):
        exact(payload, {'projectId', 'revision', 'sceneHash', 'nodeId'})
        project, revision, scene, node_id = (payload[key] for key in
                                              ('projectId', 'revision', 'sceneHash', 'nodeId'))
        token(node_id)
        with self.runtime.store._guard(self.runtime.store._project_path(project)):
            current_dir, current, _ = self._manifest(project, scene, revision)
            receipt = self._pending(project, revision, None)
            require(receipt and receipt['published'] == scene and receipt['nodeId'] == node_id
                    and receipt['baseSceneHash'] != scene,
                    'No retained comparison for this step and scene.', 'SCENE_COMPARISON_UNAVAILABLE', 404)
            prior_dir, prior = self._stored_manifest(project, receipt['baseSceneHash'])
            before_revision = prior['sourceRevision']
            require(type(before_revision) is int and 0 < before_revision < revision and
                    current['sourceRevision'] == revision and prior['sceneId'] == current['sceneId'] == receipt['sceneId'],
                    'Step comparison revisions or scene lineage differ.', 'INVALID_SCENE')

            def source_model(directory, manifest):
                rows = [item for item in manifest['sources'] if item['handle']['nodeId'] == node_id]
                require(len(rows) == 1, 'The compared step must have one assembly part.', 'INVALID_SCENE')
                source = rows[0]
                require(source['handle']['projectId'] == project and
                        source['handle']['revision'] == manifest['sourceRevision'],
                        'Comparison source belongs to another revision.', 'SCENE_SOURCE_MISMATCH')
                models = [item['file'] for item in source['files'] if item['artifactId'] == source['model']]
                require(len(models) == 1 and models[0]['format'] == 'glb' and
                        models[0]['bytes'] <= MAX_STEP_COMPARISON_BYTES // 2,
                        'Step model exceeds the comparison budget.', 'BUDGET_EXCEEDED')
                return source['name'], self._read(directory, models[0])

            before_name, before = source_model(prior_dir, prior)
            after_name, after = source_model(current_dir, current)
            require(before_name == after_name, 'The assembly part identity changed.', 'SCENE_SOURCE_MISMATCH')
            body = compose_models([('before', before), ('after', after)])
            require(len(body) <= MAX_STEP_COMPARISON_BYTES,
                    'Step pair exceeds the comparison budget.', 'BUDGET_EXCEEDED')
            return body, {**file_ref(body, 'glb'), 'nodeId': node_id, 'sceneHash': scene,
                          'beforeRevision': before_revision, 'revision': revision}

    def model(self, project, revision, scene):
        with self.runtime.store._guard(self.runtime.store._project_path(project)):
            directory, value, _ = self._manifest(project, scene, revision)
            require(value['model']['format'] == 'glb', 'Scene model is not a GLB.', 'INVALID_SCENE')
            return self._read(directory, value['model'])

    def _collect(self, project, revision, sources):
        from pcg_runtime import validate_identity
        require(isinstance(sources, list) and 1 <= len(sources) <= MAX_PARTS,
                'Invalid number of scene parts.', 'BUDGET_EXCEEDED')
        names, models, files, records = set(), [], {}, []
        file_count = byte_total = 0
        for source in sources:
            exact(source, {'name', 'handle', 'model', 'artifacts'})
            name, handle, model, artifacts = (source[key] for key in ('name', 'handle', 'model', 'artifacts'))
            token(name, 32)
            require(name not in names, f'Duplicate scene part {name}.', 'SCENE_ID_COLLISION')
            names.add(name)
            validate_identity(handle, handle=True)
            require(handle['projectId'] == project and handle['revision'] == revision,
                    'Scene source is from another project or revision.', 'SCENE_SOURCE_MISMATCH', 409)
            result = self.runtime._verify_locked(handle)
            require(isinstance(artifacts, list) and 1 <= len(artifacts) <= MAX_FILES - file_count,
                    f'{name}: invalid scene file count.', 'BUDGET_EXCEEDED')
            for artifact in artifacts:
                token(artifact, 80)
            require(len(set(artifacts)) == len(artifacts) and (model is None or model in artifacts),
                    f'{name}: invalid selected artifact IDs.', 'INVALID_SCENE')
            if model is not None:
                available = self.runtime.read(handle)['task']['result'].get('assets', [])
                if any(asset['port'] == 'previewInfo' and asset['artifactId'] in artifacts for asset in available):
                    stats = next((asset['artifactId'] for asset in available if asset['port'] == HEIGHT_TILE_STATS_PORT), None)
                    if stats and stats not in artifacts:
                        require(len(artifacts) < MAX_FILES - file_count, 'Scene file budget exceeded.', 'BUDGET_EXCEEDED')
                        artifacts = [*artifacts, stats]
            file_count += len(artifacts)
            items = []
            for artifact in artifacts:
                body, meta = self.runtime.download(handle, artifact)
                ref = {k: meta[k] for k in ('sha256', 'bytes', 'format')}
                key = filename(ref)
                if key not in files:
                    byte_total += len(body)
                    require(byte_total <= MAX_PACKAGE_BYTES, 'Scene package exceeds byte budget.', 'BUDGET_EXCEEDED')
                    files[key] = body
                if artifact == model:
                    require(meta['format'] == 'glb' and meta['producerNodeId'] == handle['nodeId'],
                            f'{name}: expected a target model.', 'INVALID_SCENE_MODEL')
                    models.append((name, body))
                items.append({'artifactId': artifact, 'port': meta['port'], 'file': ref})
            records.append({'name': name, 'handle': handle, 'resultHash': result['resultHash'],
                            'model': model, 'files': items})
        return models, files, records

    def _publish(self, project, revision, document, scene_id, models, files, records):
        combined = compose_models(models)
        model_ref = file_ref(combined, 'glb')
        files[filename(model_ref)] = combined
        require(sum(map(len, files.values())) <= MAX_PACKAGE_BYTES,
                'Scene package exceeds byte budget.', 'BUDGET_EXCEEDED')
        manifest = canonical({'contractVersion': 1, 'type': 'PcgGeometryScene', 'sceneId': scene_id,
                              'projectId': project, 'sourceRevision': revision, 'graphHash': graph_hash(document),
                              'coordinates': COORDINATES, 'production': PRODUCTION, 'sources': records,
                              'model': model_ref})
        require(len(manifest) <= MAX_MANIFEST_BYTES, 'Scene manifest exceeds byte budget.', 'BUDGET_EXCEEDED')
        scene = hashlib.sha256(manifest).hexdigest()
        root = self._root(project)
        safe_components(root.parent)
        root.mkdir(exist_ok=True)
        safe_components(root)
        directory = root / scene
        if not os.path.lexists(directory):
            staging = tempfile.mkdtemp(prefix='.scene-', dir=root)
            try:
                for key, body in {**files, 'manifest.json': manifest}.items():
                    with (Path(staging) / key).open('xb') as stream:
                        stream.write(body)
                        stream.flush()
                        os.fsync(stream.fileno())
                os.replace(staging, directory)
            finally:
                if os.path.exists(staging):
                    shutil.rmtree(staging)
        result = self._open(project, revision, scene, warm_cache=False)
        if result['process']:
            store_scene_cache(self.runtime, document, result['scene'], scene, root.parents[1])
        return result

    def save(self, payload):
        exact(payload, {'projectId', 'revision', 'sceneId', 'sources'})
        project, revision = payload['projectId'], payload['revision']
        token(project)
        token(payload['sceneId'], 64)
        require(type(revision) is int and revision > 0, 'Invalid scene revision.', 'INVALID_SCENE')
        with self.runtime.store._guard(self.runtime.store._project_path(project)):
            document = self.runtime._project(project, revision)
            result = self._publish(project, revision, document, payload['sceneId'],
                                   *self._collect(project, revision, payload['sources']))
            if result['process'] and 'heightPreview' not in result['model']:
                scene = result['sceneHash']
                self._write_pending(project, {'projectId': project, 'revision': revision,
                    'graphHash': result['scene']['graphHash'], 'baseSceneHash': scene,
                    'sceneId': payload['sceneId'], 'nodeId': result['model']['nodeId'],
                    'sources': result['scene']['sources'], 'published': scene})
            return result

    def _recovery_path(self, project):
        return self._root(project) / '.inspector-recovery.json'

    def _pending(self, project, revision, base_scene):
        token(project)
        if base_scene is not None:
            digest(base_scene)
        require(type(revision) is int and revision > 0, 'Invalid recovery revision.', 'INVALID_SCENE')
        path = self._recovery_path(project)
        document = self._read_project(project, revision)
        settings = document.get('settings', {})
        registered = [settings[key] for key in EDIT_SCOPES if key in settings]
        require(len(registered) <= 1, 'Ambiguous legacy scene publication.', 'INVALID_SCENE')
        envelopes = ([parse_json(read_file(path, limit=MAX_MANIFEST_BYTES))]
                     if os.path.lexists(path) else []) + registered
        for envelope in envelopes:
            exact(envelope, {'receipt', 'sha256'})
            value = envelope['receipt']
            exact(value, {'projectId', 'revision', 'graphHash', 'baseSceneHash', 'sceneId',
                          'nodeId', 'sources', 'published'})
            require(digest(envelope['sha256']) == content_hash(value),
                    'Geometry recovery record check failed.', 'ASSET_HASH_MISMATCH', 409)
            if (value['projectId'] == project and value['revision'] == revision
                    and (base_scene is None or value['baseSceneHash'] == base_scene)
                    and value['graphHash'] == graph_hash(document)):
                digest(value['baseSceneHash'])
                return value
        return None

    def _write_pending(self, project, receipt):
        path = self._recovery_path(project)
        safe_components(path.parent)
        if os.path.lexists(path):
            safe_components(path)
        envelope = {'receipt': receipt, 'sha256': content_hash(receipt)}
        # Leave room for atomic_write_json's indentation.
        require(len(canonical(envelope)) <= MAX_MANIFEST_BYTES // 2,
                'Recovery record exceeds byte budget.', 'BUDGET_EXCEEDED')
        atomic_write_json(path, envelope)

    def _check_inspector_edit(self, before, document, node_id):
        _, descriptor, parameters = self.runtime._node(document, node_id)
        operation = descriptor['id']
        require(operation in ('refmuse.pcg.transform', 'refmuse.pcg.mirror', 'refmuse.pcg.linear_distribution') and
                descriptor['descriptorVersion'] == descriptor['operationVersion'] == 1,
                'This node does not support inspector recovery.', 'INVALID_SCENE')
        _, _, previous = self.runtime._node(before, node_id)
        field = 'count'
        if operation == 'refmuse.pcg.transform':
            field = 'translation'
            require(previous.get(field, [0, 0, 0])[1:] == parameters[field][1:],
                    'The inspector may only change translation X.', 'INVALID_SCENE')
        if operation == 'refmuse.pcg.linear_distribution' and parameters['axis'] == 'y':
            require(3 <= parameters['count'] <= 5, 'Shelf count must be 3 to 5.', 'INVALID_SCENE')
        if operation == 'refmuse.pcg.mirror':
            inputs = [edge for edge in document['canvas']['edges'] if edge['target'] == node_id
                      and edge.get('targetHandle') == 'geometry']
            require(len(inputs) == 1 and inputs[0].get('sourceHandle') == 'geometry',
                    'Mirror spacing requires one primitive geometry input.', 'INVALID_SCENE')
            _, source, source_params = self.runtime._node(document, inputs[0]['source'])
            require(source['id'] == 'refmuse.pcg.primitive' and
                    source['descriptorVersion'] == source['operationVersion'] == 1 and source_params['kind'] == 'box'
                    and parameters['axis'] == 'x' and parameters['keepOriginal'] and parameters['offset'] > 0
                    and previous.get('offset', 0) > 0,
                    'Mirror spacing requires an X mirror retaining an origin-centred box.', 'INVALID_SCENE')
            field = 'offset'
        require(previous.get(field) != parameters[field],
                'The supported inspector parameter did not change.', 'INVALID_SCENE')

        def unchanged_graph(project):
            graph = project['canvas']
            nodes = []
            for node in graph['nodes']:
                if node['id'] == node_id:
                    data = node['data']
                    params = {key: value for key, value in data.get('parameters', {}).items() if key != field}
                    node = {**node, 'data': {**data, 'parameters': params}}
                nodes.append(node)
            # React Flow writes an explicit default edge type after a cold open.
            # The type default is a presentation normalization. Keep all ports,
            # identities and other edge metadata in the comparison.
            edges = [{'type': 'default', **edge} for edge in graph['edges']]
            return graph_hash({'canvas': {'nodes': nodes, 'edges': edges}})

        require(unchanged_graph(before) == unchanged_graph(document),
                'The inspector edit changed more than the allowed parameter.', 'REVISION_CONFLICT', 409)


    def checkpoint(self, payload):
        exact(payload, {'projectId', 'revision', 'baseSceneHash', 'baseRevision', 'nodeId', 'sources'})
        project, revision, base_scene = (payload[key] for key in ('projectId', 'revision', 'baseSceneHash'))
        base_revision, edited_node = payload['baseRevision'], payload['nodeId']
        token(project)
        token(edited_node)
        require(type(revision) is int and type(base_revision) is int and 0 < base_revision < revision,
                'A saved edit and prior model are required.', 'REVISION_CONFLICT', 409)
        path = self.runtime.store._project_path(project)
        with self.runtime.store._guard(path):
            document = self.runtime._project(project, revision)
            existing = self._pending(project, revision, base_scene)
            if existing:
                require(existing['nodeId'] == edited_node, 'A different edit is already recorded.',
                        'REVISION_CONFLICT', 409)
                return {'saved': True}
            _, old = self._stored_manifest(project, base_scene)
            backup_path = path.parent / 'backups' / f'project-r{base_revision}.json'
            safe_components(backup_path)
            before = self.runtime.store._read(backup_path, migrate=False)
            require(before['id'] == project and before['revision'] == base_revision and
                    graph_hash(before) == old['graphHash'], 'Prior scene does not match its saved graph.',
                    'REVISION_CONFLICT', 409)
            self._check_inspector_edit(before, document, edited_node)
            sources = payload['sources']
            require(isinstance(sources, list) and 1 <= len(sources) <= 8 and
                    all(isinstance(source, dict) and isinstance(source.get('model'), str) and
                        source.get('artifacts') == [source['model']] for source in sources),
                    'Recovery requires one verified model per part.', 'INVALID_SCENE')
            expected = {source['name']: source['handle']['nodeId'] for source in old['sources']}
            _, _, records = self._collect(project, revision, sources)
            require(len(expected) == len(records) and edited_node in expected.values() and
                    all(expected.get(record['name']) == record['handle']['nodeId'] for record in records),
                    'Recovery sources do not match the previous assembly.', 'SCENE_SOURCE_MISMATCH', 409)
            # Task indexes are host-local. Their verified immutable GLBs are
            # already on disk, so the checkpoint stores references, not a copy.
            self._write_pending(project, {'projectId': project, 'revision': revision,
                'graphHash': graph_hash(document), 'baseSceneHash': base_scene, 'sceneId': old['sceneId'],
                'nodeId': edited_node, 'sources': records, 'published': None})
            return {'saved': True}

    def recovery_model(self, project, revision, base_scene):
        with self.runtime.store._guard(self.runtime.store._project_path(project)):
            require(self._pending(project, revision, base_scene), 'Recovery record is unavailable.',
                    'SCENE_RECOVERY_UNAVAILABLE', 404)
            directory, value = self._stored_manifest(project, base_scene)
            require(value['model']['format'] == 'glb', 'Scene model is not a GLB.', 'INVALID_SCENE')
            return self._read(directory, value['model'])

    def recover(self, payload):
        from pcg_runtime import validate_identity
        exact(payload, {'projectId', 'revision', 'sceneHash'})
        project, revision, base_scene = (payload[k] for k in ('projectId', 'revision', 'sceneHash'))
        path = self.runtime.store._project_path(project)
        with self.runtime.store._guard(path):
            document = self.runtime._project(project, revision)
            receipt = self._pending(project, revision, base_scene)
            require(receipt, 'The saved graph or its recovery record has changed.',
                    'SCENE_RECOVERY_UNAVAILABLE', 409)
            if receipt['published']:
                return self._open(project, revision, receipt['published'])
            sources = receipt['sources']
            require(isinstance(sources, list) and 1 <= len(sources) <= 8,
                    'Invalid recovery source count.', 'INVALID_SCENE')
            models, files, total = [], {}, 0
            for source in sources:
                exact(source, {'name', 'handle', 'resultHash', 'model', 'files'})
                token(source['name'], 32)
                digest(source['resultHash'])
                handle = source['handle']
                validate_identity(handle, handle=True)
                require(handle['projectId'] == project and handle['revision'] == revision,
                        'Recovery source project or revision differs.', 'SCENE_SOURCE_MISMATCH', 409)
                require(isinstance(source['files'], list) and len(source['files']) == 1,
                        'Recovery expects one immutable model per part.', 'INVALID_SCENE')
                item = source['files'][0]
                exact(item, {'artifactId', 'port', 'file'})
                ref = item['file']
                key = filename(ref)
                token(item['port'], 32)
                require(ref['format'] == 'glb' and item['artifactId'] == source['model'] ==
                        'pcga_' + content_hash({'handle': handle, 'producerNodeId': handle['nodeId'],
                            'port': item['port'], 'format': 'glb', 'sha256': ref['sha256']}),
                        'Recovery model identity differs.', 'ASSET_HASH_MISMATCH')
                directory = path.parent / 'outputs' / 'pcg' / handle['jobId']
                body = self._read(directory, ref)
                if key not in files:
                    total += len(body)
                    require(total <= MAX_PACKAGE_BYTES, 'Recovery exceeds byte budget.', 'BUDGET_EXCEEDED')
                    files[key] = body
                models.append((source['name'], body))
            result = self._publish(project, revision, document, receipt['sceneId'],
                                   models, files, sources)
            self._write_pending(project, {**receipt, 'published': result['sceneHash']})
            return result
