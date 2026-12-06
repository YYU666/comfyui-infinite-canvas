"""Read the registered, current v1 procedural preview with no worker or cache."""
import hashlib
import json
import os
import re
import stat
import struct

from project_store import StoreError, project_path_has_links

JSON_LIMIT = 64 * 1024
MODEL_LIMIT = 8 * 1024 * 1024
OPS = {'primitive', 'transform', 'mirror', 'linear_distribution'}
DIGEST = re.compile(r'[0-9a-f]{64}')
TOKEN = re.compile(r'[A-Za-z0-9_-]{1,64}')
NAME = re.compile(r'[A-Za-z0-9_.-]{1,32}')
EDIT_SCOPES = {
    'pcgShelfScene': ('shelf-distribution', ('boards', 'base', 'posts')),
    'pcgFenceScene': ('fence-spacing', ('posts', 'base', 'rail')),
}


def require(valid, message, code='PCG_PREVIEW_INVALID', status=409):
    if not valid:
        raise StoreError(code, message, status)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def decode_json(raw):
    def object_pairs(pairs):
        value = dict(pairs)
        require(len(value) == len(pairs), '场景记录存在重复字段。')
        return value

    def invalid_number(_):
        raise StoreError('PCG_PREVIEW_INVALID', '场景记录包含无效数值。', 409)

    return json.loads(raw, object_pairs_hook=object_pairs, parse_constant=invalid_number)


def read_file(path, maximum, message):
    try:
        require(not project_path_has_links(path), message)
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= maximum, message)
        with path.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            fingerprint = (info.st_dev, info.st_ino, info.st_size)
            require(stat.S_ISREG(opened.st_mode) and opened.st_nlink == 1
                    and fingerprint == (opened.st_dev, opened.st_ino, opened.st_size), message)
            body = stream.read(info.st_size + 1)
        require(not project_path_has_links(path) and len(body) == info.st_size, message)
        return body
    except FileNotFoundError as error:
        raise StoreError('PCG_PREVIEW_MISSING', message, 404) from error
    except OSError as error:
        raise StoreError('PCG_PREVIEW_UNREADABLE', message, 409) from error


def object_keys(value, keys):
    return isinstance(value, dict) and set(value) == set(keys.split())


def match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value)


def read_model(directory, ref, message):
    require(object_keys(ref, 'sha256 bytes format') and match(DIGEST, ref['sha256'])
            and ref['format'] == 'glb' and type(ref['bytes']) is int
            and 0 < ref['bytes'] <= MODEL_LIMIT, message)
    body = read_file(directory / (ref['sha256'] + '.glb'), ref['bytes'], message)
    require(len(body) == ref['bytes'] and digest(body) == ref['sha256'], message)
    return body


def glb_nodes(body):
    require(len(body) >= 28, 'GLB 文件头无效。')
    magic, version, size, json_size, kind = struct.unpack_from('<4sIII4s', body)
    require(magic == b'glTF' and version == 2 and size == len(body) and kind == b'JSON'
            and 0 < json_size <= min(JSON_LIMIT, size - 28) and json_size % 4 == 0, 'GLB 场景头无效。')
    metadata = decode_json(body[20:20+json_size])
    require(isinstance(metadata, dict) and isinstance(metadata.get('nodes'), list), 'GLB 未登记部件。')
    return metadata['nodes']


def bindings(directory, sources, canvas_nodes, project_id, revision, edited_part=None):
    nodes = {node['id']: node['data'] for node in canvas_nodes if node.get('type') == 'pcg'}
    require(isinstance(sources, list) and 1 <= len(sources) <= 8, '部件来源数量超出预览范围。')
    seen_names, seen_nodes = set(), set()
    parts = []
    source_bytes = 0
    for source in sources:
        require(object_keys(source, 'name handle resultHash model files'), '部件来源记录无效。')
        name, handle = source['name'], source['handle']
        require(match(NAME, name) and name not in seen_names and isinstance(handle, dict)
                and handle.get('projectId') == project_id and type(handle.get('revision')) is int
                and handle.get('descriptorVersion') == handle.get('operationVersion') == 1
                and match(TOKEN, handle.get('nodeId')), '部件来源与当前项目或版本不匹配。')
        source_revision = handle['revision']
        reused = edited_part is not None and name != edited_part
        require((0 < source_revision < revision) if reused else (source_revision == revision),
                '部件来源与当前项目或版本不匹配。')
        node_id = handle['nodeId']
        descriptor = nodes.get(node_id, {}).get('descriptorId', '')
        require(node_id not in seen_nodes and descriptor in {f'refmuse.pcg.{op}' for op in OPS},
                '该工序无法直接定位到已保存部件。')
        files = source['files']
        require(isinstance(files, list) and len(files) == 1
                and object_keys(files[0], 'artifactId port file')
                and isinstance(source['model'], str)
                and files[0]['artifactId'] == source['model'] and files[0]['port'] == 'geometry',
                '部件缺少已登记的模型文件。')
        model = read_model(directory, files[0]['file'], '部件模型缺失或校验失败。')
        source_bytes += len(model)
        require(source_bytes <= MODEL_LIMIT and glb_nodes(model) == [{'mesh': 0}], '部件模型结构超出预览范围。')
        seen_names.add(name)
        seen_nodes.add(node_id)
        parts.append({'name': name, 'instanceName': f'{name}:0', 'nodeId': node_id})
    return parts


def load_registered_scene(path, project_id):
    try:
        document = decode_json(read_file(path, 32 * 1024 * 1024, '项目记录无法读取。'))
        require(document['id'] == project_id, '项目身份不匹配。')
        revision = document['revision']
        root = path.parent / 'outputs' / 'pcg-scenes'
        settings = document.get('settings', {})
        edits = [key for key in EDIT_SCOPES if key in settings]
        require(len(edits) <= 1, '工序场景包含多个编辑记录。')
        envelope = (settings[edits[0]] if edits else
                    decode_json(read_file(root / '.inspector-recovery.json', JSON_LIMIT, '没有可读取的已保存工序场景。')))
        require(object_keys(envelope, 'receipt sha256') and digest(canonical(envelope['receipt'])) == envelope['sha256'],
                '工序发布记录校验失败。')
        receipt = envelope['receipt']
        require(object_keys(receipt, 'projectId revision graphHash baseSceneHash sceneId nodeId sources published')
                and receipt['projectId'] == project_id and type(revision) is int and revision > 0
                and receipt['revision'] == revision, '工序发布记录与当前项目版本不匹配。')
        nodes, edges = document['canvas']['nodes'], document['canvas']['edges']
        graph_hash = digest(canonical({'nodes': nodes, 'edges': edges}))
        require(graph_hash == receipt['graphHash'], '已保存工序与当前节点或连线不匹配。')
        scene_hash = receipt['published']
        require(match(DIGEST, scene_hash), '工序记录尚无已发布模型。')
        directory = root / scene_hash
        raw = read_file(directory / 'manifest.json', JSON_LIMIT, '已发布场景清单缺失或无法读取。')
        require(digest(raw) == scene_hash, '场景清单校验失败。')
        scene = decode_json(raw)
        require(object_keys(scene, 'contractVersion type sceneId projectId sourceRevision graphHash coordinates production sources model')
                and scene['contractVersion'] == 1 and scene['type'] == 'PcgGeometryScene'
                and scene['coordinates'] == {'unit': 'meter', 'up': 'Y', 'handedness': 'right'}
                and scene['sceneId'] == receipt['sceneId'] and scene['projectId'] == project_id
                and scene['sourceRevision'] == revision and scene['graphHash'] == graph_hash
                and scene['sources'] == receipt['sources'], '场景清单与发布记录不匹配。')
        edited_part = None
        if edits:
            scene_id, names = EDIT_SCOPES[edits[0]]
            require(scene['sceneId'] == scene_id and
                    tuple(source['name'] for source in scene['sources']) == names and
                    scene['sources'][0]['handle']['nodeId'] == receipt['nodeId'] and
                    match(DIGEST, receipt['baseSceneHash']), '保存的工序编辑来源无效。')
            edited_part = names[0]
        parts = bindings(directory, scene['sources'], nodes, project_id, revision, edited_part)
        model = read_model(directory, scene['model'], '场景 GLB 缺失或校验失败。')
        assembly = [{'mesh': index, 'name': part['instanceName']} for index, part in enumerate(parts)]
        require(glb_nodes(model) == assembly, '场景 GLB 无法准确对应已登记部件。')
        return document, directory, receipt, scene, parts, model
    except (KeyError, TypeError, ValueError, UnicodeError, RecursionError, AttributeError) as error:
        raise StoreError('PCG_PREVIEW_INVALID', '保存的项目或场景记录格式无效。', 409) from error
