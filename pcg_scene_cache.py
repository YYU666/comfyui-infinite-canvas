"""Disposable local compute data for small verified mesh scenes."""

import hashlib
import os
from pathlib import Path
import sys
import tempfile

from pcg_contracts import PCGError, canonical, content_hash, exact, parse_json, require, safe_components, validate_engine_value
from pcg_export import export_glb
from pcg_graph import computation_key, plan_graph
from pcg_isolation import WORKER_SOURCES
from workbench_lifecycle import runtime_dir

MAX_CACHE_BYTES = 1024 * 1024
CHECKSUM_BYTES = hashlib.sha256().digest_size
MAX_CACHE_ENTRIES = 64
MAX_SCENE_PARTS = 8
OPERATIONS = frozenset('refmuse.pcg.' + name for name in
                       ('primitive', 'transform', 'mirror', 'linear_distribution'))


def engine_fingerprint():
    root = Path(__file__).resolve().parent
    files = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in WORKER_SOURCES}
    return content_hash({'sources': files, 'python': sys.version, 'platform': sys.platform})


def _targets(runtime, document, sources):
    for source in sources:
        handle = source['handle']
        if (handle['projectId'], handle['revision']) != (document['id'], document['revision']):
            continue
        model = next((item['file'] for item in source['files'] if item['artifactId'] == source['model']), None)
        if not model or model['format'] != 'glb' or model['bytes'] > MAX_CACHE_BYTES:
            continue
        plan, _ = plan_graph(document, handle['nodeId'], runtime.registry)
        if (len(plan['nodes']) <= MAX_CACHE_ENTRIES
                and all(node['descriptorId'] in OPERATIONS for node in plan['nodes'])):
            yield plan, model


def _verified_branch(plan, entries, model):
    values, verified = {}, {}
    for node in plan['nodes']:
        inputs = {name: values[ref['nodeId']][ref['port']] for name, ref in node['inputs'].items()}
        key = computation_key(node, inputs)
        if key not in entries:
            return {}
        outputs = entries[key]
        exact(outputs, {'geometry'})
        validate_engine_value(outputs['geometry'], 'Mesh')
        values[node['nodeId']] = verified[key] = outputs
    # Bind typed compute data to the GLB actually published in the scene.
    body = export_glb(values[plan['target']]['geometry'])
    if len(body) != model['bytes'] or hashlib.sha256(body).hexdigest() != model['sha256']:
        return {}
    return verified


def cache_slot(project_dir, project, scene_id):
    project_dir = project_dir.resolve()
    root = runtime_dir().resolve()
    require(not root.is_relative_to(project_dir), 'The compute cache must be outside the project.')
    scope = content_hash([os.path.normcase(str(project_dir)), project, scene_id])
    # At most 256 disposable slots. Collisions can only cause a cache miss.
    return root / 'pcg-scene-cache-v1' / f'{scope[:2]}.cache', scope


def _encode(runtime, document, sources, scope, scene):
    if not 1 <= len(sources) <= MAX_SCENE_PARTS:
        return None
    try:
        project = document['id']
        packet = {'version': 1, 'engine': engine_fingerprint(), 'scope': scope,
                  'sceneHash': scene, 'entries': {}}
        body = None
        for plan, model in _targets(runtime, document, sources):
            with runtime.lock:
                candidate = runtime.cache.snapshot(project, plan, max_bytes=MAX_CACHE_BYTES)
            branch = _verified_branch(plan, candidate, model)
            if branch:
                merged = {**packet['entries'], **branch}
                if len(merged) <= MAX_CACHE_ENTRIES:
                    encoded = canonical({**packet, 'entries': merged})
                    if len(encoded) <= MAX_CACHE_BYTES:
                        packet['entries'], body = merged, encoded
        return body
    except (PCGError, OSError, ValueError, KeyError, TypeError, RecursionError):
        # Scene publication does not depend on this optional acceleration.
        return None


def store_scene_cache(runtime, document, manifest, scene, project_dir):
    temporary = None
    try:
        path, scope = cache_slot(project_dir, document['id'], manifest['sceneId'])
        body = _encode(runtime, document, manifest['sources'], scope, scene)
        if body is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        safe_components(path.parent)
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.cache-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(hashlib.sha256(body).digest())
            stream.write(body)
        os.replace(temporary, path)
    except (OSError, PCGError, RuntimeError):
        # A cache write error cannot invalidate a published scene.
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def restore_scene_cache(runtime, document, sources, scope, scene, raw):
    if not 1 <= len(sources) <= MAX_SCENE_PARTS or not CHECKSUM_BYTES < len(raw) <= MAX_CACHE_BYTES + CHECKSUM_BYTES:
        return
    checksum, body = raw[:CHECKSUM_BYTES], raw[CHECKSUM_BYTES:]
    if hashlib.sha256(body).digest() != checksum:
        return
    try:
        packet = parse_json(body)
        exact(packet, {'version', 'engine', 'scope', 'sceneHash', 'entries'})
        project = document['id']
        require(type(packet['version']) is int and packet['version'] == 1
                and packet['scope'] == scope and packet['sceneHash'] == scene
                and packet['engine'] == engine_fingerprint(),
                'Scene compute cache identity differs.')
        entries = packet['entries']
        require(isinstance(entries, dict) and 0 < len(entries) <= MAX_CACHE_ENTRIES,
                'Scene compute cache exceeds the entry budget.')
        verified = {}
        for plan, model in _targets(runtime, document, sources):
            verified.update(_verified_branch(plan, entries, model))
        with runtime.lock:
            for key, outputs in verified.items():
                runtime.cache.put(project, key, outputs)
    except (PCGError, OSError, ValueError, KeyError, TypeError, RecursionError):
        # No cached value is inserted until validation is complete.
        return
