"""Bounded linear height rasters from fixed inputs or managed 16-bit PNGs."""
from __future__ import annotations

import base64
import binascii
import hashlib
import math
import struct
import zlib

from pcg_contracts import HEIGHT_RASTER_MAX_AXIS, PCGError, exact, require

PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
MAX_PNG_BYTES = 1024 * 1024
MAX_PREVIEW_AXIS = 129
PRESET_SIZE = 65
HEIGHTMAP_OPERATIONS = {'heightmap_source', 'heightmap_blend', 'heightmap_mesh', 'heightmap_region_mask'}
REGION_MASK_DESCRIPTOR = 'refmuse.pcg.heightmap_region_mask'
ENCODINGS = {'uint16-le': 'H', 'float32-le': 'f'}
TILE_COUNTS = {'single': 1, '2x2': 2, '4x4': 4}


def dimensions(width, height):
    require(all(type(n) is int and 2 <= n <= HEIGHT_RASTER_MAX_AXIS for n in (width, height)),
            f'Height maps require 2 to {HEIGHT_RASTER_MAX_AXIS} pixels on each axis.', 'HEIGHTMAP_SIZE')
    return width, height


def png_dimensions(body):
    require(PNG_SIGNATURE == body[:8] and 33 <= len(body) <= MAX_PNG_BYTES
            and body[8:16] == b'\x00\x00\x00\x0dIHDR', 'Expected a bounded PNG.', 'HEIGHTMAP_FORMAT')
    width, height, depth, color, compress, filtering, interlace = struct.unpack_from('>IIBBBBB', body, 16)
    require((depth, color, compress, filtering, interlace) == (16, 0, 0, 0, 0),
            'Use a non-interlaced, single-channel 16-bit grayscale PNG.', 'HEIGHTMAP_FORMAT')
    return dimensions(width, height)


def _predict(a, b, c):
    prediction = a + b - c
    pa, pb, pc = abs(prediction - a), abs(prediction - b), abs(prediction - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def decode_png(body):
    width, height = png_dimensions(body)
    pos, data, phase, gamma, ended = 8, bytearray(), 'header', False, False
    for index in range(128):
        require(pos + 12 <= len(body), 'Truncated PNG chunk.', 'HEIGHTMAP_FORMAT')
        size, kind = struct.unpack_from('>I4s', body, pos)
        end = pos + 8 + size
        require(end + 4 <= len(body) and zlib.crc32(body[pos+4:end]) == struct.unpack_from('>I', body, end)[0],
                'Invalid PNG chunk size or CRC.', 'HEIGHTMAP_FORMAT')
        content = body[pos+8:end]
        pos = end + 4
        if kind == b'IDAT':
            require(phase in {'metadata', 'image'}, 'Unexpected PNG image chunk.', 'HEIGHTMAP_FORMAT')
            data.extend(content)
            phase = 'image'
            continue
        if phase == 'image':
            phase = 'end'
        if kind == b'IEND':
            require(phase == 'end' and not content and pos == len(body), 'Invalid PNG ending.', 'HEIGHTMAP_FORMAT')
            ended = True
            break
        if kind == b'IHDR':
            require(index == 0, 'Repeated PNG header.', 'HEIGHTMAP_FORMAT')
            phase = 'metadata'
        elif kind == b'gAMA':
            require(phase == 'metadata' and not gamma and content == struct.pack('>I', 100000),
                    'Height PNG gamma must be 1.0 or absent.', 'HEIGHTMAP_NOT_LINEAR')
            gamma = True
        elif kind in {b'sRGB', b'iCCP', b'cICP'}:
            raise PCGError('HEIGHTMAP_NOT_LINEAR', 'Remove embedded display color profiles; supply linear height data.')
        else:
            require(kind[0] & 32 and kind != b'tRNS',
                    'Unsupported critical PNG chunk or transparency.', 'HEIGHTMAP_FORMAT')
    require(ended and data, 'PNG image is incomplete or has too many chunks.', 'HEIGHTMAP_FORMAT')
    stride = width * 2
    expected = height * (stride + 1)
    try:
        inflater = zlib.decompressobj()
        filtered = inflater.decompress(data, expected + 1)
        require(len(filtered) == expected and inflater.eof and not inflater.unused_data,
                'PNG decompressed length does not match its dimensions.', 'HEIGHTMAP_FORMAT')
    except zlib.error as exc:
        raise PCGError('HEIGHTMAP_FORMAT', 'Invalid PNG image stream.') from exc

    rows = bytearray()
    previous = bytearray(stride)
    for offset in range(0, expected, stride + 1):
        mode = filtered[offset]
        require(mode <= 4, 'Invalid PNG row filter.', 'HEIGHTMAP_FORMAT')
        row = bytearray(filtered[offset+1:offset+1+stride])
        if mode:
            for i in range(stride):
                left, above, corner = (row[i-2] if i >= 2 else 0), previous[i], (previous[i-2] if i >= 2 else 0)
                delta = left if mode == 1 else above if mode == 2 else (left + above)//2 if mode == 3 else _predict(left, above, corner)
                row[i] = (row[i] + delta) & 255
        rows.extend(row)
        previous = row
    return width, height, tuple(value for (value,) in struct.iter_unpack('>H', rows))


def preset_samples(preset):
    # Integer functions keep the supplied fixture byte-for-byte reproducible.
    for row in range(PRESET_SIZE):
        for col in range(PRESET_SIZE):
            x, z = col - 32, row - 32
            if preset == 'ridge':
                yield max(1100, 65000 - 42*(2*x-z)**2 - 17*z*z)
            else:
                yield min(65000, 1330 + 27*(x*x+z*z) + 2*x*z)


def raster(width, height, encoding, samples):
    raw = struct.pack(f'<{width*height}{ENCODINGS[encoding]}', *samples)
    return {'contractVersion': 1, 'type': 'HeightRaster', 'width': width, 'height': height,
            'encoding': encoding, 'samples': base64.b64encode(raw).decode('ascii')}


def raster_bytes(value):
    exact(value, {'contractVersion', 'type', 'width', 'height', 'encoding', 'samples'})
    require(type(value['contractVersion']) is int and value['contractVersion'] == 1
            and value['type'] == 'HeightRaster', 'Invalid height raster version.')
    width, height = dimensions(value['width'], value['height'])
    encoding = value['encoding']
    require(isinstance(encoding, str) and encoding in ENCODINGS, 'Invalid height sample encoding.')
    fmt = ENCODINGS[encoding]
    n = width * height
    byte_count = n * struct.calcsize(fmt)
    encoded = value['samples']
    require(isinstance(encoded, str) and len(encoded) == (byte_count+2)//3*4, 'Invalid height sample length.')
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise PCGError('INVALID_CONTRACT', 'Invalid height sample encoding.') from exc
    require(len(raw) == byte_count, 'Invalid height sample length.')
    if fmt == 'f':
        require(all(math.isfinite(sample) and 0 <= sample <= 1 for (sample,) in struct.iter_unpack('<f', raw)),
                'Invalid normalized elevation.')
    return raw


def unpack_raster(value):
    raw = raster_bytes(value)
    fmt = ENCODINGS[value['encoding']]
    samples = struct.unpack(f"<{value['width']*value['height']}{fmt}", raw)
    return tuple(sample / 65535 for sample in samples) if fmt == 'H' else samples


def terrain_raster(value, parameters):
    if not parameters.get('invertHeight', False):
        return value
    raw = raster_bytes(value)
    encoding = value['encoding']
    fmt = ENCODINGS[encoding]
    ceiling = 65535 if fmt == 'H' else 1
    return raster(value['width'], value['height'], encoding,
                  (ceiling - sample for (sample,) in struct.iter_unpack('<'+fmt, raw)))


def raster_summary(value):
    heights = unpack_raster(value)
    return {key: value[key] for key in ('type', 'width', 'height', 'encoding')} | {
        'transfer': 'linear', 'range': [min(heights), max(heights)]}


def tile_ranges(samples, layout):
    require(isinstance(layout, str) and layout in TILE_COUNTS, 'Unknown height tile layout.', 'HEIGHTMAP_TILES')
    count = TILE_COUNTS[layout]
    require(samples >= count+1, f'A {count}×{count} layout needs at least {count+1} samples on each axis.',
            'HEIGHTMAP_TILES')
    seams = [i*(samples-1)//count for i in range(count+1)]
    return list(zip(seams, seams[1:]))


def preview_info(value, layout='single'):
    width, height = dimensions(value['width'], value['height'])
    source = [width, height]
    preview = [len(_preview_indices(size, layout)) for size in source]
    return {'contractVersion': 1, 'type': 'HeightPreviewInfo', 'sourceSize': source,
            'previewSize': preview, 'encoding': value['encoding'],
            'sampling': 'all-samples' if source == preview else 'nearest-source',
            **({'layout': layout} if layout != 'single' else {})}


def validate_preview_info(value):
    exact(value, {'contractVersion', 'type', 'sourceSize', 'previewSize', 'encoding', 'sampling'}, {'layout'})
    require(type(value['contractVersion']) is int and value['contractVersion'] == 1
            and value['type'] == 'HeightPreviewInfo', 'Invalid height preview contract version.')
    source = value['sourceSize']
    require(isinstance(source, list) and len(source) == 2, 'Invalid source raster dimensions.')
    require(isinstance(value['encoding'], str) and value['encoding'] in ENCODINGS, 'Invalid raster encoding.')
    require(isinstance(value['previewSize'], list) and all(type(n) is int for n in value['previewSize'])
            and value == preview_info({'width': source[0], 'height': source[1], 'encoding': value['encoding']},
                                      value.get('layout', 'single')),
            'Height preview metadata differs from the sampling contract.')
    return value


def _preview_indices(source, layout):
    # Sample each interval independently so the shared border survives lowering
    # preview resolution. One vertex serves both sides in the preview mesh.
    ranges = tile_ranges(source, layout)
    indices = [0]
    cell_budget = (MAX_PREVIEW_AXIS - 1)//len(ranges)
    for first, last in ranges:
        cells = min(last-first, cell_budget)
        indices.extend(first+(2*i*(last-first)+cells)//(2*cells) for i in range(1, cells+1))
    return indices


def _region_mask(reference, controls):
    width, height = reference['width'], reference['height']
    x = [i/(width-1) for i in range(width)]
    z = [i/(height-1) for i in range(height)]
    distance_x = [max(controls['minX']-u, 0, u-controls['maxX']) for u in x]
    distance_z = [max(controls['minZ']-v, 0, v-controls['maxZ']) for v in z]
    samples = (max(0, 1-math.hypot(dx, dz)/controls['feather']) for dz in distance_z for dx in distance_x)
    return raster(width, height, 'float32-le', samples)


def render_region_mask_svg(value):
    # This bounded UI thumbnail is derived from the actual mask, never used for blending.
    width, height = value['width'], value['height']
    columns = [round(i*(width-1)/(min(width,32)-1)) for i in range(min(width,32))]
    rows = [round(i*(height-1)/(min(height,32)-1)) for i in range(min(height,32))]
    values = unpack_raster(value)
    pixels = []
    for z, row in enumerate(rows):
        for x, column in enumerate(columns):
            color = round(255 * values[row*width+column])
            pixels.append(f'<rect x="{x}" y="{z}" width="1" height="1" fill="rgb({color},{color},{color})"/>')
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {len(columns)} {len(rows)}" '
           f'shape-rendering="crispEdges">{"".join(pixels)}</svg>')
    return svg.encode('ascii')


def evaluate_heightmap(operation, p, inputs, source_png=None):
    if operation == 'heightmap_source':
        if p['source'] == 'png':
            asset = p['assetPath']
            require(asset and isinstance(source_png, str) and len(source_png) <= (MAX_PNG_BYTES+2)//3*4,
                    'Choose a saved height PNG in this project.', 'INPUT_UNAVAILABLE')
            try:
                body = base64.b64decode(source_png, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise PCGError('HEIGHTMAP_FORMAT', 'Invalid height PNG transport.') from exc
            require(hashlib.sha256(body).hexdigest() == asset[7:-4],
                    'Height PNG has changed.', 'ASSET_HASH_MISMATCH')
            width, height, samples = decode_png(body)
            return {'raster': raster(width, height, 'uint16-le', samples)}
        return {'raster': raster(PRESET_SIZE, PRESET_SIZE, 'uint16-le', preset_samples(p['source']))}
    if operation == 'heightmap_region_mask':
        return {'raster': _region_mask(inputs['reference'], p)}
    if operation == 'heightmap_blend':
        a, b = inputs['a'], inputs['b']
        width, height = a['width'], a['height']
        require((width, height) == (b['width'], b['height']),
                f"Connected height maps differ: {width}×{height} vs {b['width']}×{b['height']}. Use matching dimensions.",
                'HEIGHTMAP_GRID_MISMATCH')
        ratio = p['mix']
        mask = inputs.get('mask')
        weights = None
        if mask is not None:
            require((width, height) == (mask['width'], mask['height']),
                    f"Mask dimensions {mask['width']}×{mask['height']} must match terrain {width}×{height}.",
                    'HEIGHTMAP_MASK_MISMATCH')
            weights = unpack_raster(mask)
        if ratio == 0 or (weights is not None and not any(weights)):
            return {'raster': a}
        if weights is None or all(weight == 1 for weight in weights):
            if ratio == 1:
                return {'raster': b}
            mixed = (x + (y-x)*ratio for x, y in zip(unpack_raster(a), unpack_raster(b)))
        else:
            mixed = (x + (y-x)*(ratio*weight) for x, y, weight in zip(unpack_raster(a), unpack_raster(b), weights))
        return {'raster': raster(width, height, 'float32-le', mixed)}
    from pcg_geometry import mesh, recompute_normals
    value = terrain_raster(inputs['raster'], p)
    layout = p['layout']
    info = preview_info(value, layout)
    source_width, source_height = info['sourceSize']
    width, height = info['previewSize']
    start, end = p['heightMin'], p['heightMax']
    require(end >= start, 'Maximum elevation must be at least the minimum.', 'INVALID_CONTRACT')
    columns = _preview_indices(source_width, layout)
    rows = _preview_indices(source_height, layout)
    x = [col/(source_width-1) for col in columns]
    z = [row/(source_height-1) for row in rows]
    coords = [[u, v] for v in z for u in x]
    raster_samples = unpack_raster(value)
    samples = (raster_samples[row*source_width+col] for row in rows for col in columns)
    positions = [[u*p['spanX'], start + sample*(end-start), v*p['spanZ']]
                 for (u, v), sample in zip(coords, samples)]
    triangles = []
    for row in range(height-1):
        for col in range(width-1):
            top = row*width+col
            bottom = top+width
            triangles.extend(([top, bottom, top+1], [top+1, bottom, bottom+1]))
    uvs = [coords[i] for face in triangles for i in face]
    return {'geometry': recompute_normals(mesh(positions, triangles, uvs=uvs)), 'previewInfo': info, 'raster': value}
