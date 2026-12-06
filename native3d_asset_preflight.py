"""Header-only input checks shared by Native3D submission and the mesh worker."""
import json
import struct
from pathlib import Path


class GLBIncompatible(ValueError):
    def __init__(self, counts):
        self.counts = counts
        super().__init__(
            f"GLB 不兼容：材质 {counts['materialCount']} 个，"
            f"primitive {counts['primitiveCount']} 个，网格 {counts['meshCount']} 个。"
            "加工要求最多 1 个材质和恰好 1 个静态三角形 primitive。"
        )


def read_processing_glb(path):
    path = Path(path)
    with path.open('rb') as stream:
        header = stream.read(20)
        if len(header) != 20:
            raise ValueError('Invalid GLB 2.0 header')
        magic, version, total, size, kind = struct.unpack('<4s4I', header)
        if magic != b'glTF' or version != 2 or total != path.stat().st_size:
            raise ValueError('Invalid GLB 2.0 header')
        if kind != 0x4e4f534a or not 0 < size <= min(32 * 1024**2, total - 20) or size % 4:
            raise ValueError('Invalid GLB JSON chunk')
        try:
            doc = json.loads(stream.read(size))
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise ValueError('Invalid GLB JSON chunk') from exc
    if not isinstance(doc, dict):
        raise ValueError('Invalid GLB JSON document')
    materials, meshes = doc.get('materials', []), doc.get('meshes', [])
    if not all(isinstance(items, list) and all(isinstance(item, dict) for item in items)
               for items in (materials, meshes)):
        raise ValueError('Invalid GLB material or mesh list')
    groups = [mesh.get('primitives') for mesh in meshes]
    if not all(isinstance(group, list) and all(isinstance(item, dict) for item in group) for group in groups):
        raise ValueError('Invalid GLB primitive list')
    counts = dict(materialCount=len(materials), meshCount=len(meshes), primitiveCount=sum(map(len, groups)))
    if counts['materialCount'] > 1 or counts['meshCount'] != 1 or counts['primitiveCount'] != 1:
        raise GLBIncompatible(counts)
    primitive = groups[0][0]
    if primitive.get('mode', 4) != 4 or primitive.get('targets'):
        raise GLBIncompatible(counts)
    return doc
