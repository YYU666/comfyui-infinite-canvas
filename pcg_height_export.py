"""Bounded engine handoff for full linear height rasters."""
from __future__ import annotations

import hashlib
import io
import math
import struct
import zlib
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from pcg_contracts import canonical
from pcg_heightmap import PNG_SIGNATURE, raster_bytes, tile_ranges

_FORMAT = {'uint16-le': (2, 'r16', 'code/65535'), 'float32-le': (4, 'r32f', 'sample')}
_BLEND_ORIGIN = b'RefmusePCG-Origin\0heightmap_blend'


def _png_chunk(kind, body):
    return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))


def build_linear_blend_png(raster, calibration=None):
    """Encode the full row-major raster as a single linear grayscale PNG."""
    raw = raster_bytes(raster)
    width, height = raster['width'], raster['height']
    encoding = raster['encoding']
    quantized = encoding == 'float32-le'
    rows = bytearray()
    for row in range(height):
        rows.append(0)  # PNG filter type None.
        if quantized:
            values = struct.unpack_from(f'<{width}f', raw, row * width * 4)
            codes = (math.floor(value * 65535 + .5) for value in values)
        else:
            codes = struct.unpack_from(f'<{width}H', raw, row * width * 2)
        rows.extend(struct.pack(f'>{width}H', *codes))
    header = struct.pack('>IIBBBBB', width, height, 16, 0, 0, 0, 0)
    metadata = _png_chunk(b'tEXt', b'RefmusePCG-HeightCalibration\0' + canonical(calibration)) if calibration else b''
    origin = b'RefmusePCG-Origin\0heightmap_mesh' if calibration else _BLEND_ORIGIN
    png = (PNG_SIGNATURE + _png_chunk(b'IHDR', header) + _png_chunk(b'gAMA', struct.pack('>I', 100000))
           + _png_chunk(b'tEXt', origin) + metadata + _png_chunk(b'IDAT', zlib.compress(rows))
           + _png_chunk(b'IEND', b''))
    return png, {'sizeSamples': [width, height], 'bitDepth': 16, 'transfer': 'linear',
                 'source': 'pcg-heightmap-mesh' if calibration else 'pcg-heightmap-blend', 'sourceEncoding': encoding,
                 **({'calibration': calibration} if calibration else {}),
                 'quantization': 'nearest-u16-ties-up' if quantized else 'exact-u16'}


def height_calibration(raster, parameters):
    width, height = raster['width'], raster['height']
    span_x, span_z = parameters['spanX'], parameters['spanZ']
    return {
        'sampleOrder': 'row-major, top-left origin',
        'coordinates': {'unit': 'meter', 'handedness': 'right', 'up': 'Y', 'columnAxis': '+X', 'rowAxis': '+Z'},
        'sizeSamples': [width, height], 'spanMetersXZ': [span_x, span_z],
        'originMetersXZ': [0, 0], 'spacingMetersXZ': [span_x / (width-1), span_z / (height-1)],
        'elevation': {'rangeMeters': [parameters['heightMin'], parameters['heightMax']],
                      'mapping': 'Y = min + normalizedSample * (max - min)'},
    }


def build_height_pack(raster, parameters):
    """Write the selected row-major tiles, preserving the encoded source samples."""
    raw = raster_bytes(raster)
    width, height = raster['width'], raster['height']
    stride, extension, normalization = _FORMAT[raster['encoding']]
    layout = parameters['layout']
    x_ranges, z_ranges = tile_ranges(width, layout), tile_ranges(height, layout)
    calibration = height_calibration(raster, parameters)
    spacing_x, spacing_z = calibration['spacingMetersXZ']
    manifest = {
        'contractVersion': 1, 'type': 'RefmuseHeightPack', **calibration,
        'encoding': raster['encoding'], 'byteOrder': 'little-endian', 'bytesPerSample': stride,
        'elevation': {**calibration['elevation'], 'normalizedSample': normalization},
        'layout': layout, 'sharedBorderSamples': int(len(x_ranges) > 1),
        'fullRasterSha256': hashlib.sha256(raw).hexdigest(), 'tiles': [],
    }
    buffer = io.BytesIO()
    with ZipFile(buffer, 'w', compression=ZIP_STORED) as archive:
        for row, (z0, z1) in enumerate(z_ranges):
            for col, (x0, x1) in enumerate(x_ranges):
                chunk = b''.join(raw[(z*width+x0)*stride:(z*width+x1+1)*stride] for z in range(z0, z1+1))
                name = f'height_x{col}_z{row}.{extension}'
                manifest['tiles'].append({
                    'file': name, 'gridIndexXZ': [col, row], 'offsetSamplesXZ': [x0, z0],
                    'sizeSamples': [x1-x0+1, z1-z0+1], 'originMetersXZ': [x0*spacing_x, z0*spacing_z],
                    'bytes': len(chunk), 'sha256': hashlib.sha256(chunk).hexdigest(),
                })
                archive.writestr(ZipInfo(name), chunk)
        archive.writestr(ZipInfo('heightmap.json'), canonical(manifest))
    return buffer.getvalue(), manifest
