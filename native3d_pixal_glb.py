"""Bounded inspection of the official Pixal3D PBR GLB, preserving its original bytes."""
import hashlib
import io
import json
import os
import struct

MAX_GLB_BYTES = 512 * 1024**2

def read_glb_document(path):
    with path.open('rb') as stream:
        header = stream.read(20)
        if len(header) != 20:
            raise ValueError('Invalid GLB2 header')
        magic, version, length, size, kind = struct.unpack('<4sIIII', header)
        if magic != b'glTF' or version != 2:
            raise ValueError('Invalid GLB2 header')
        if kind != 0x4e4f534a or size > 32 * 1024**2 or size > length - 20:
            raise ValueError('Invalid GLB JSON chunk')
        data = stream.read(size)
        if len(data) != size:
            raise ValueError('Truncated GLB JSON chunk')
        return json.loads(data)


def _file_sha256(path):
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def _checked_file(path, expected):
    digest = _file_sha256(path)
    if digest != expected.lower():
        raise ValueError(f'Pixal3D 文件 SHA-256 校验失败：{path.name}')
    return digest


def inspect_glb(path):
    """Read the official GLB without re-exporting or dropping embedded PBR texture data."""
    import numpy as np
    from PIL import Image

    if not path.is_file() or not 28 < path.stat().st_size <= MAX_GLB_BYTES:
        raise ValueError('Pixal3D 未产出大小合规的 GLB。')
    doc = read_glb_document(path)
    if len(doc.get('buffers', [])) != 1 or any('uri' in item for item in doc['buffers'] + doc.get('images', [])):
        raise ValueError('Pixal3D GLB 必须内嵌网格与纹理。')
    with path.open('rb') as stream:
        stream.seek(12)
        json_size = struct.unpack('<I4s', stream.read(8))[0]
        stream.seek(json_size, os.SEEK_CUR)
        binary_size, binary_kind = struct.unpack('<I4s', stream.read(8))
        binary_start = stream.tell()
        if binary_kind != b'BIN\x00' or binary_start + binary_size != path.stat().st_size:
            raise ValueError('Pixal3D GLB 二进制数据长度无效。')

        def indexed(section, index):
            values = doc.get(section, [])
            if not isinstance(values, list) or type(index) is not int or not 0 <= index < len(values):
                raise ValueError(f'Pixal3D GLB {section} 索引无效。')
            return values[index]

        def buffer_view(index):
            view = indexed('bufferViews', index)
            start = view.get('byteOffset', 0)
            size = view['byteLength']
            if view.get('buffer') != 0 or start < 0 or size < 1 or start + size > binary_size:
                raise ValueError('Pixal3D GLB 包含越界 bufferView。')
            stream.seek(binary_start + start)
            return stream.read(size), view

        def accessor(index, kind, component_types):
            field = indexed('accessors', index)
            component = field['componentType']
            count, width = field['count'], {'SCALAR': 1, 'VEC2': 2, 'VEC3': 3}[kind]
            if field['type'] != kind or component not in component_types or 'sparse' in field or not 0 < count <= 9000000:
                raise ValueError('Pixal3D GLB 网格访问器格式无效。')
            dtype = np.dtype({5121: 'u1', 5123: '<u2', 5125: '<u4', 5126: '<f4'}[component])
            data, view = buffer_view(field['bufferView'])
            stride = view.get('byteStride', width * dtype.itemsize)
            offset = field.get('byteOffset', 0)
            if stride < width * dtype.itemsize or offset < 0 or offset + (count-1)*stride + width*dtype.itemsize > len(data):
                raise ValueError('Pixal3D GLB 访问器越界。')
            return np.ndarray((count, width), dtype=dtype, buffer=data, offset=offset,
                              strides=(stride, dtype.itemsize))

        images = {}
        def material_texture(entry):
            if entry.get('texCoord', 0) != 0:
                raise ValueError('Pixal3D GLB 材质使用了未验证的 UV 集合。')
            texture = indexed('textures', entry['index'])
            webp = texture.get('extensions', {}).get('EXT_texture_webp', {})
            index = webp.get('source', texture.get('source'))
            if type(index) is not int or index < 0:
                raise ValueError('Pixal3D GLB 材质缺少嵌入贴图来源。')
            if index not in images:
                definition = indexed('images', index)
                data, _ = buffer_view(definition['bufferView'])
                with Image.open(io.BytesIO(data)) as image:
                    mime = {'WEBP': 'image/webp', 'PNG': 'image/png', 'JPEG': 'image/jpeg'}.get(image.format)
                    if mime is None or mime != definition.get('mimeType') or not 1 <= max(image.size) <= 8192:
                        raise ValueError('Pixal3D GLB 贴图的数据或 MIME 无效。')
                    image.load()
                    images[index] = {'mime': mime, 'size': list(image.size),
                                     'sha256': hashlib.sha256(data).hexdigest()}
            return {'image': index, **images[index]}

        vertices = triangles = collapsed_uv = 0
        textures = {}
        materials = set()
        for mesh in doc.get('meshes', []):
            for primitive in mesh.get('primitives', []):
                if primitive.get('mode', 4) != 4:
                    raise ValueError('Pixal3D GLB 有非三角形图元。')
                attrs = primitive['attributes']
                positions = accessor(attrs['POSITION'], 'VEC3', (5126,))
                uv = accessor(attrs['TEXCOORD_0'], 'VEC2', (5126,))
                indices = (accessor(primitive['indices'], 'SCALAR', (5121, 5123, 5125)).ravel()
                           if 'indices' in primitive else np.arange(len(positions)))
                if (len(positions) != len(uv) or len(indices) % 3 or indices.max() >= len(positions)
                        or not np.isfinite(positions).all() or not np.isfinite(uv).all()):
                    raise ValueError('Pixal3D GLB 网格或 UV 无效。')
                corners = uv[indices.reshape(-1, 3)].astype(np.float64)
                ab, ac = (corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
                collapsed_uv += int(np.count_nonzero(np.abs(ab[:, 0]*ac[:, 1]-ab[:, 1]*ac[:, 0]) < 1e-12))
                vertices += len(positions)
                triangles += len(indices) // 3
                index = primitive['material']
                if index in materials:
                    continue
                materials.add(index)
                material = indexed('materials', index)
                pbr = material.get('pbrMetallicRoughness') or {}
                if not {'baseColorTexture', 'metallicRoughnessTexture'}.issubset(pbr):
                    raise ValueError('Pixal3D GLB 材质缺少底色或金属粗糙度 PBR 贴图。')
                channels = {'baseColor': pbr['baseColorTexture'], 'metallicRoughness': pbr['metallicRoughnessTexture']}
                for field in ('normalTexture', 'occlusionTexture', 'emissiveTexture'):
                    if field in material:
                        channels[field] = material[field]
                textures[str(index)] = {name: material_texture(entry) for name, entry in channels.items()}
    if not triangles or triangles == collapsed_uv or not textures:
        raise ValueError('Pixal3D GLB 未交付可用 UV 或 PBR 贴图。')
    return {'vertices': vertices, 'triangles': triangles, 'degenerateUVTriangles': collapsed_uv,
            'materialCount': len(materials), 'materials': textures, 'glbBytes': path.stat().st_size}
