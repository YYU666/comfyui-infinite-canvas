"""Bounded byte-patch previews of validated, immutable demo-owned GLBs.

Only equal-length GLBs with identical decoded layout and topology qualify.
The target hash authenticates reconstruction; transport hashes cover canonical JSON.
"""
from __future__ import annotations
import base64
import copy
import hashlib
import math
import struct

from pcg_assets import MAX_ASSET_BYTES
from pcg_contracts import canonical, parse_json, require

MAX_PREVIEW_BYTES = 8 * 1024 * 1024
MAX_CHANGES = 65536
COALESCE_GAP = 16


def _parts(body):
    size = struct.unpack_from('<I', body, 12)[0]
    document = parse_json(body[20:20 + size])
    return document, 28 + size, body[28 + size:]


def _mesh_ranges(document, binary_start):
    allowed = []
    for mesh in document.get('meshes', []):
        for primitive in mesh['primitives']:
            for name, index in primitive['attributes'].items():
                if name not in ('POSITION', 'NORMAL'): continue
                item = document['accessors'][index]; view = document['bufferViews'][item['bufferView']]
                start = binary_start + view.get('byteOffset', 0) + item.get('byteOffset', 0)
                allowed.append((start, start + item['count'] * 12))
    return sorted(allowed)


def _immutable_accessor_ranges(document, binary_start):
    mutable = set()
    for mesh in document.get('meshes', []):
        for primitive in mesh['primitives']:
            mutable.update(index for name, index in primitive['attributes'].items() if name in ('POSITION', 'NORMAL'))
    protected = []
    for index, item in enumerate(document.get('accessors', [])):
        if index in mutable: continue
        view = document['bufferViews'][item['bufferView']]
        start = binary_start + view.get('byteOffset', 0) + item.get('byteOffset', 0)
        width = {'SCALAR': 1, 'VEC2': 2, 'VEC3': 3}[item['type']]
        protected.append((start, start + item['count'] * width * 4))
    return protected


def _without_bounds(document):
    result = copy.deepcopy(document)
    for mesh in result.get('meshes', []):
        for primitive in mesh['primitives']:
            for name, index in primitive['attributes'].items():
                if name == 'POSITION':
                    result['accessors'][index].pop('min', None); result['accessors'][index].pop('max', None)
    return result


def _without_transforms(document):
    result = copy.deepcopy(document)
    for node in result.get('nodes', []):
        for name in ('translation', 'rotation', 'scale'): node.pop(name, None)
    return result


def _eligible(base, target):
    if len(base) != len(target): return None, 'byte-length-mismatch'
    left, left_start, left_bin = _parts(base); right, right_start, right_bin = _parts(target)
    if left_start != right_start: return None, 'layout-mismatch'
    # Instance transforms live in JSON nodes in the existing M2 glTF writer.
    if left_bin == right_bin and _without_transforms(left) == _without_transforms(right):
        if any('translation' in node for node in right.get('nodes', [])):
            return 'instance-delta', None
    if _without_bounds(left) != _without_bounds(right): return None, 'topology-or-layout-mismatch'
    allowed = _mesh_ranges(left, left_start)
    if not allowed: return None, 'unsupported-geometry'
    # Imported validated GLBs may alias views; immutable UV/index bytes stay protected even then.
    for start, end in _immutable_accessor_ranges(left, left_start):
        if base[start:end] != target[start:end]: return None, 'immutable-buffer-mismatch'
    cursor = left_start
    for start, end in allowed:
        if start < cursor: return None, 'overlapping-accessors'
        if base[cursor:start] != target[cursor:start]: return None, 'immutable-buffer-mismatch'
        cursor = end
    if base[cursor:] != target[cursor:]: return None, 'immutable-buffer-mismatch'
    return 'mesh-delta', None


def _changes(base, target):
    ranges = []; start = None; last = None
    for index, (old, new) in enumerate(zip(base, target)):
        if old == new: continue
        if start is None: start = index
        elif index - last > COALESCE_GAP + 1:
            ranges.append((start, last + 1)); start = index
            if len(ranges) > MAX_CHANGES: return None
        last = index
    if start is not None: ranges.append((start, last + 1))
    if len(ranges) > MAX_CHANGES: return None
    return [{'offset': start, 'base64': base64.b64encode(target[start:end]).decode('ascii')} for start, end in ranges]


def _glb_summary(body):
    """Validate the bounded M2 GLB subset without resolving any external resource."""
    require(type(body) is bytes and 20 <= len(body) <= MAX_ASSET_BYTES, 'GLB byte budget exceeded.', 'GLB_INVALID')
    require(struct.unpack_from('<4sII', body) == (b'glTF', 2, len(body)), 'Invalid GLB header.', 'GLB_INVALID')
    cursor = 12; chunks = []
    while cursor < len(body):
        require(cursor + 8 <= len(body), 'Truncated GLB chunk.', 'GLB_INVALID')
        require(len(chunks) < 2, 'GLB chunk count exceeds budget.', 'GLB_INVALID')
        size, kind = struct.unpack_from('<I4s', body, cursor); cursor += 8
        require((not chunks and kind == b'JSON' and size <= 8 * 1024 * 1024) or (len(chunks) == 1 and kind == b'BIN\x00'), 'Unsupported GLB chunk.', 'GLB_INVALID')
        require(size % 4 == 0 and cursor + size <= len(body), 'Invalid GLB chunk length.', 'GLB_INVALID')
        chunks.append((kind, body[cursor:cursor + size])); cursor += size
    require(1 <= len(chunks) <= 2 and chunks[0][0] == b'JSON' and len(chunks[0][1]) <= 8 * 1024 * 1024,
            'Unsupported GLB chunks.', 'GLB_INVALID')
    require(len(chunks) == 1 or chunks[1][0] == b'BIN\x00', 'Unsupported GLB binary chunk.', 'GLB_INVALID')
    document = parse_json(chunks[0][1]); binary = chunks[1][1] if len(chunks) == 2 else b''
    require(isinstance(document, dict) and isinstance(document.get('asset'), dict) and document['asset'].get('version') == '2.0', 'Invalid glTF version.', 'GLB_INVALID')
    def no_resources(value, depth=0):
        require(depth <= 24, 'GLB JSON nesting exceeds budget.', 'GLB_INVALID')
        if isinstance(value, dict):
            require(not any(k in value for k in ('uri', 'extensions', 'extensionsRequired', 'extensionsUsed')),
                    'External resources/extensions are forbidden.', 'GLB_EXTERNAL_RESOURCE')
            for v in value.values(): no_resources(v, depth + 1)
        elif isinstance(value, list):
            for v in value: no_resources(v, depth + 1)
        elif type(value) in (float, int): require(math.isfinite(value) and abs(value) <= 1e12, 'Nonfinite GLB value.', 'GLB_INVALID')
    no_resources(document)
    require(not any(k in document for k in ('images', 'textures', 'skins', 'animations', 'cameras')), 'Unsupported M2 GLB resource.', 'GLB_INVALID')
    meshes = document.get('meshes', []); nodes = document.get('nodes', []); accessors = document.get('accessors', []); views = document.get('bufferViews', [])
    require(isinstance(meshes, list) and len(meshes) <= 1 and isinstance(nodes, list) and len(nodes) <= 10000 and
            isinstance(accessors, list) and len(accessors) <= 8 and isinstance(views, list) and len(views) <= 8,
            'GLB structure exceeds M2 limits.', 'GLB_INVALID')
    buffers = document.get('buffers', [])
    require(isinstance(buffers, list) and len(buffers) <= 1 and bool(buffers) == bool(binary), 'Invalid GLB buffer.', 'GLB_INVALID')
    if buffers:
        require(isinstance(buffers[0], dict) and set(buffers[0]) == {'byteLength'} and type(buffers[0]['byteLength']) is int and
                0 <= buffers[0]['byteLength'] <= len(binary) <= buffers[0]['byteLength'] + 3, 'Invalid GLB buffer size.', 'GLB_INVALID')
    decoded = {}
    for index, accessor in enumerate(accessors):
        require(isinstance(accessor, dict) and not ('sparse' in accessor) and accessor.get('componentType') in (5126, 5125) and
                accessor.get('type') in ('SCALAR', 'VEC2', 'VEC3') and type(accessor.get('count')) is int and 0 < accessor['count'] <= 600000,
                'Unsupported GLB accessor.', 'GLB_INVALID')
        view_index = accessor.get('bufferView'); require(type(view_index) is int and 0 <= view_index < len(views), 'Invalid buffer view index.', 'GLB_INVALID')
        view = views[view_index]; require(isinstance(view, dict) and view.get('buffer') == 0 and 'byteStride' not in view, 'Unsupported GLB view.', 'GLB_INVALID')
        width = {'SCALAR': 1, 'VEC2': 2, 'VEC3': 3}[accessor['type']]
        offset = accessor.get('byteOffset', 0); view_offset = view.get('byteOffset', 0); length = view.get('byteLength')
        require(all(type(v) is int and v >= 0 for v in (offset, view_offset, length)) and buffers and
                offset + accessor['count'] * width * 4 <= length and view_offset + length <= buffers[0]['byteLength'], 'Accessor exceeds binary bounds.', 'GLB_INVALID')
        fmt = 'f' if accessor['componentType'] == 5126 else 'I'
        values = struct.unpack_from('<' + str(accessor['count'] * width) + fmt, binary, view_offset + offset)
        require(all(math.isfinite(v) and abs(v) <= 1e12 for v in values), 'Invalid GLB component.', 'GLB_INVALID')
        decoded[index] = [list(values[i:i + width]) for i in range(0, len(values), width)] if width > 1 else list(values)
    primitive = None; positions = []; face_count = 0; mode = 0
    if meshes:
        primitives = meshes[0].get('primitives') if isinstance(meshes[0], dict) else None
        require(isinstance(primitives, list) and len(primitives) == 1, 'Unsupported M2 mesh.', 'GLB_INVALID')
        primitive = primitives[0]; require(isinstance(primitive, dict), 'Invalid GLB primitive.', 'GLB_INVALID'); attrs = primitive.get('attributes', {})
        require(isinstance(attrs, dict) and set(attrs) <= {'POSITION', 'NORMAL', 'TEXCOORD_0'} and 'POSITION' in attrs,
                'Invalid geometry attributes.', 'GLB_INVALID')
        for name, index in attrs.items():
            require(type(index) is int and index in decoded and accessors[index]['componentType'] == 5126 and
                    accessors[index]['type'] == ('VEC2' if name == 'TEXCOORD_0' else 'VEC3'), 'Invalid geometry accessor.', 'GLB_INVALID')
        positions = decoded[attrs['POSITION']]; require(len(positions) <= 300000, 'Vertex budget exceeded.', 'GLB_INVALID')
        for index in attrs.values(): require(accessors[index]['count'] == len(positions), 'Attribute count differs.', 'GLB_INVALID')
        mode = primitive.get('mode', 4); require(mode in (0, 4), 'Unsupported primitive mode.', 'GLB_INVALID')
        if mode == 4:
            index = primitive.get('indices'); require(type(index) is int and index in decoded and accessors[index]['componentType'] == 5125 and accessors[index]['type'] == 'SCALAR', 'Invalid triangle indices.', 'GLB_INVALID')
            indices = decoded[index]; require(len(indices) % 3 == 0 and len(indices) <= 300000 and all(i < len(positions) for i in indices), 'Triangle indices exceed bounds.', 'GLB_INVALID')
            face_count = len(indices) // 3
    require(all(isinstance(n, dict) and type(n.get('mesh')) is int and n['mesh'] == 0 and not ('children' in n or 'matrix' in n) for n in nodes), 'Unsupported GLB node.', 'GLB_INVALID')
    scenes = document.get('scenes'); scene = document.get('scene', 0)
    require(isinstance(scenes, list) and len(scenes) == 1 and scene == 0 and isinstance(scenes[0], dict), 'Invalid GLB scene.', 'GLB_INVALID')
    require(scenes[0].get('nodes', []) == list(range(len(nodes))) and bool(meshes) == bool(nodes), 'Unreferenced GLB scene data.', 'GLB_INVALID')
    low = [min(p[i] for p in positions) for i in range(3)] if positions else [0, 0, 0]
    high = [max(p[i] for p in positions) for i in range(3)] if positions else [0, 0, 0]
    from pcg_geometry import transform_point
    transformed = []
    for node in nodes:
        translation = node.get('translation', [0, 0, 0]); rotation = node.get('rotation', [0, 0, 0, 1]); scale = node.get('scale', [1, 1, 1])
        for values, count in ((translation, 3), (rotation, 4), (scale, 3)):
            require(isinstance(values, list) and len(values) == count and all(type(v) in (int, float) and math.isfinite(v) and abs(v) <= 1e6 for v in values), 'Invalid node transform.', 'GLB_INVALID')
        require(abs(sum(v*v for v in rotation) - 1) <= 1e-5 and all(abs(v) >= 1e-8 for v in scale), 'Invalid node transform normalization.', 'GLB_INVALID')
        for x in (low[0], high[0]):
            for y in (low[1], high[1]):
                for z in (low[2], high[2]): transformed.append(transform_point([x, y, z], translation, rotation, scale))
    bounds = {'min': [min(p[i] for p in transformed) for i in range(3)] if transformed else [0, 0, 0],
              'max': [max(p[i] for p in transformed) for i in range(3)] if transformed else [0, 0, 0]}
    instances = len(nodes) > 1 or bool(nodes and 'translation' in nodes[0])
    kind = 'InstanceSet' if instances else 'Mesh' if mode == 4 else 'PointSet'
    counts = {'Instance': len(nodes), 'Detail': 1} if instances else {'Point': len(positions), 'Detail': 1}
    if kind == 'Mesh': counts.update(Face=face_count, Corner=face_count * 3)
    return {'geometryType': kind, 'counts': counts, 'bounds': bounds, 'boundsKind': 'conservative' if instances else 'exact'}



def build_preview(target, target_metadata, base=None, base_metadata=None):
    """Return (small descriptor, optional immutable canonical patch bytes)."""
    _glb_summary(target)
    target_sha = hashlib.sha256(target).hexdigest()
    require(target_metadata['sha256'] == target_sha and target_metadata['bytes'] == len(target),
            'Preview target identity differs.', 'ASSET_HASH_MISMATCH')
    base_sha = None
    if base is not None:
        _glb_summary(base); base_sha = hashlib.sha256(base).hexdigest()
        require(base_metadata is not None and base_metadata['sha256'] == base_sha and base_metadata['bytes'] == len(base),
                'Preview base identity differs.', 'ASSET_HASH_MISMATCH')
    descriptor = {'contractVersion': 1, 'kind': 'snapshot', 'targetAssetId': target_metadata['assetId'],
                  'baseAssetId': base_metadata['assetId'] if base_metadata else None, 'baseSha256': base_sha,
                  'targetSha256': target_sha, 'targetBytes': len(target), 'bytes': len(target), 'sha256': target_sha,
                  'url': target_metadata['url']}
    kind, reason = ((None, 'identical-content') if base == target else _eligible(base, target)) if base is not None else (None, 'base-unavailable')
    if kind is not None:
        changes = _changes(base, target)
        if changes is None: reason = 'patch-range-budget'
        elif not changes: reason = 'identical-content'
        else:
            payload = canonical({'contractVersion': 1, 'kind': kind, 'baseSha256': base_sha,
                                 'targetSha256': target_sha, 'targetBytes': len(target), 'changes': changes})
            if len(payload) < len(target) and len(payload) <= MAX_PREVIEW_BYTES:
                sha = hashlib.sha256(payload).hexdigest()
                descriptor.update(kind=kind, bytes=len(payload), sha256=sha, url='/api/previews/' + sha + '.json')
                return descriptor, payload
            reason = 'patch-byte-budget' if len(payload) > MAX_PREVIEW_BYTES else 'patch-not-smaller'
    descriptor['reason'] = reason
    return descriptor, None
