"""Exact grayscale PNG and linear terrain sample checks."""
import hashlib
import struct
import unittest
import zlib

from pcg_contracts import PCGError, validate_engine_value
from pcg_geometry import evaluate
from pcg_heightmap import PNG_SIGNATURE, decode_png, preset_samples, raster, raster_bytes, unpack_raster
from pcg_export import export_glb
import json
import math

def decode(data):
    magic,version,total=struct.unpack_from('<4sII',data)
    assert magic==b'glTF' and version==2 and total==len(data)
    offset=12;parts={}
    while offset<len(data):
        length,kind=struct.unpack_from('<I4s',data,offset);offset+=8
        assert length%4==0 and offset+length<=len(data)
        parts[kind]=data[offset:offset+length];offset+=length
    doc=json.loads(parts[b'JSON']);binary=parts.get(b'BIN\x00',b'')
    if 'buffers' in doc:assert len(binary)-3<=doc['buffers'][0]['byteLength']<=len(binary)
    decoded=[]
    for a in doc.get('accessors',[]):
        view=doc['bufferViews'][a['bufferView']];start=view.get('byteOffset',0)+a.get('byteOffset',0)
        width={'SCALAR':1,'VEC2':2,'VEC3':3}[a['type']];fmt={5126:'f',5125:'I'}[a['componentType']]
        assert start%4==0
        assert start+a['count']*width*4<=view.get('byteOffset',0)+view['byteLength']<=len(binary)
        values=struct.unpack_from('<'+str(a['count']*width)+fmt,binary,start)
        rows=[list(values[i:i+width]) for i in range(0,len(values),width)]
        if 'min' in a:
            assert all(abs(min(row[k] for row in rows)-a['min'][k])<1e-5 for k in range(width))
            assert all(abs(max(row[k] for row in rows)-a['max'][k])<1e-5 for k in range(width))
        assert all(math.isfinite(v) for v in values)
        decoded.append(rows)
    return doc,decoded

INVERSION_CODES = [0, 1, 8192, 32768, 65535, 65534, 50001, 42, 16384, 1000, 32767, 65533]


def chunk(kind, body):
    return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))


def png16(width, height, samples, *, profile=None, bits=16, filters=False):
    rows = []
    previous = bytes(width * 2)
    samples = tuple(samples)
    for y in range(height):
        row = struct.pack('>' + 'H'*width, *samples[y*width:(y+1)*width])
        mode = y % 5 if filters else 0
        filtered = bytearray()
        for i, value in enumerate(row):
            a, b, c = (row[i-2] if i >= 2 else 0), previous[i], (previous[i-2] if i >= 2 else 0)
            paeth = min((a, b, c), key=lambda n: abs(a+b-c-n))
            predictor = (0, a, b, (a+b)//2, paeth)[mode]
            filtered.append((value-predictor) & 255)
        rows.append(bytes([mode]) + filtered)
        previous = row
    ihdr = chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, bits, 0, 0, 0, 0))
    metadata = chunk(*(profile or (b'gAMA', struct.pack('>I', 100000))))
    compressed = zlib.compress(b''.join(rows))
    cut = len(compressed)//2
    return PNG_SIGNATURE + ihdr + metadata + chunk(b'IDAT', compressed[:cut]) + chunk(b'IDAT', compressed[cut:]) + chunk(b'IEND', b'')


def rectangle_samples(offset=0):
    return [1024 + offset + z*8192 + x*257 for z in range(5) for x in range(9)]


class HeightmapTests(unittest.TestCase):
    def test_png_keeps_u16_and_filters(self):
        expected = rectangle_samples()
        body = png16(9, 5, expected, filters=True)
        self.assertEqual(decode_png(body), (9, 5, tuple(expected)))
        without_gamma = png16(9, 5, expected, profile=(b'tEXt', b'purpose\x00height'))
        self.assertEqual(decode_png(without_gamma), (9, 5, tuple(expected)))
        import base64
        source = evaluate('heightmap_source', {'source': 'png', 'assetPath': 'assets/'+hashlib.sha256(body).hexdigest()+'.png'},
                          {}, source_png=base64.b64encode(body).decode())['raster']
        self.assertEqual(source['encoding'], 'uint16-le')
        self.assertEqual(unpack_raster(source), tuple(n/65535 for n in expected))
        corrupted = body[:-1] + bytes([body[-1] ^ 1])
        for wrong, code in (
            (corrupted, 'HEIGHTMAP_FORMAT'), (body+b'!', 'HEIGHTMAP_FORMAT'),
            (png16(9, 5, expected, bits=8), 'HEIGHTMAP_FORMAT'),
            (png16(9, 5, expected, profile=(b'sRGB', b'\x00')), 'HEIGHTMAP_NOT_LINEAR'),
            (png16(9, 5, expected, profile=(b'gAMA', struct.pack('>I', 45455))), 'HEIGHTMAP_NOT_LINEAR'),
            (png16(506, 2, [0]*1012), 'HEIGHTMAP_SIZE'),
        ):
            with self.subTest(code=code), self.assertRaises(PCGError) as error:
                decode_png(wrong)
            self.assertEqual(error.exception.code, code)

    def test_precision_mix_and_rectangular_mesh_mapping(self):
        a = raster(9, 5, 'uint16-le', rectangle_samples())
        b = raster(9, 5, 'uint16-le', rectangle_samples(1))
        self.assertEqual(evaluate('heightmap_blend', {'mix': 0}, {'a': a, 'b': b})['raster'], a)
        self.assertEqual(evaluate('heightmap_blend', {'mix': 1}, {'a': a, 'b': b})['raster'], b)
        mixed = evaluate('heightmap_blend', {}, {'a': a, 'b': b})['raster']
        self.assertEqual(mixed['encoding'], 'float32-le')
        validate_engine_value(mixed, 'HeightRaster')
        self.assertAlmostEqual(unpack_raster(mixed)[0], 1024.5/65535, places=8)
        geom = evaluate('heightmap_mesh', {'spanX': 32, 'spanZ': 12, 'heightMin': -20, 'heightMax': 300},
                        {'raster': mixed})['geometry']
        self.assertEqual(len(geom['positions']), 45)
        self.assertEqual(len(geom['triangles']), 64)
        self.assertAlmostEqual(geom['positions'][0][1], -20+320*1024.5/65535, places=6)
        self.assertEqual([geom['positions'][-1][0], geom['positions'][-1][2]], [32, 12])
        self.assertTrue(all(n[1] > 0 for n in geom['normals']))
        doc, positions = decode(export_glb(geom))
        self.assertEqual(doc['extras'], {'unit': 'meter', 'up': 'Y', 'handedness': 'right'})
        self.assertAlmostEqual(positions[doc['meshes'][0]['primitives'][0]['attributes']['POSITION']][0][1],
                               geom['positions'][0][1], places=6)
        self.assertEqual(unpack_raster(a)[0], 1024/65535)
        with self.assertRaises(PCGError) as error:
            evaluate('heightmap_blend', {}, {'a': a, 'b': raster(5, 9, 'uint16-le', [0]*45)})
        self.assertEqual(error.exception.code, 'HEIGHTMAP_GRID_MISMATCH')

    def test_full_505_raster_and_independent_preview_keep_axes_and_code_steps(self):
        side = 505
        heights = [30000+x+3*z for z in range(side) for x in range(side)]
        raw = png16(side, side, heights)
        self.assertEqual(decode_png(raw), (side, side, tuple(heights)))
        a = raster(side, side, 'uint16-le', heights)
        b = raster(side, side, 'uint16-le', [value+200 for value in heights])
        mixed = evaluate('heightmap_blend', {'mix': .25}, {'a': a, 'b': b})['raster']
        self.assertEqual((mixed['width'], mixed['height'], mixed['encoding']), (505,505,'float32-le'))
        check = unpack_raster(mixed)
        for index, expected in [(0,30050), (1,30051), (504,30554), (-505,31562), (-1,32066)]:
            self.assertAlmostEqual(check[index]*65535, expected, delta=.002)
        self.assertEqual(unpack_raster(a)[1]*65535, 30001)
        result = evaluate('heightmap_mesh', {'spanX':504, 'spanZ':504, 'heightMax':100}, {'raster':mixed})
        validate_engine_value(result['previewInfo'], 'HeightPreviewInfo')
        self.assertEqual(result['previewInfo']['sourceSize'], [505,505])
        self.assertEqual(result['previewInfo']['previewSize'], [129,129])
        self.assertEqual(result['previewInfo']['sampling'], 'nearest-source')
        geometry = result['geometry']
        self.assertEqual(len(geometry['positions']), 16641)
        self.assertEqual(len(geometry['triangles']), 32768)
        samples = {(x,z):y*65535/100 for x,y,z in geometry['positions']}
        for cell, expected in [((0,0),30050), ((4,0),30054), ((0,4),30062),
                               ((504,0),30554), ((0,504),31562), ((504,504),32066)]:
            self.assertAlmostEqual(samples[cell], expected, delta=.002)
        self.assertNotIn((1,0), samples)

    def test_fixed_presets_match_png_and_declared_grid(self):
        for name in ('ridge', 'basin'):
            expected = tuple(preset_samples(name))
            self.assertEqual(decode_png(png16(65, 65, expected, filters=True)), (65, 65, expected))
            value = evaluate('heightmap_source', {'source': name}, {})['raster']
            self.assertEqual(unpack_raster(value), tuple(n/65535 for n in expected))
        self.assertNotEqual(list(preset_samples('ridge')), list(preset_samples('basin')))

    def test_inversion_complements_full_r16_before_mapping_meters(self):
        source = raster(4, 3, 'uint16-le', INVERSION_CODES)
        original = raster_bytes(source)
        settings = {'layout': '2x2', 'spanX': 9, 'spanZ': 14, 'heightMin': -12, 'heightMax': 28}
        old = evaluate('heightmap_mesh', settings, {'raster': source})
        disabled = evaluate('heightmap_mesh', settings | {'invertHeight': False}, {'raster': source})
        self.assertEqual(old, disabled)
        result = evaluate('heightmap_mesh', settings | {'invertHeight': True}, {'raster': source})
        self.assertEqual(result['raster']['encoding'], 'uint16-le')
        codes = [65535-code for code in INVERSION_CODES]
        self.assertEqual(raster_bytes(result['raster']), struct.pack('<12H', *codes))
        self.assertEqual(raster_bytes(source), original)
        for index, (x, y, z) in enumerate(result['geometry']['positions']):
            self.assertEqual((x, z), (3*(index%4), 7*(index//4)))
            self.assertAlmostEqual(y, -12 + codes[index]/65535*40)
        self.assertEqual(result['geometry']['positions'][0][1], 28)
        self.assertEqual(result['geometry']['positions'][4][1], -12)

    def test_inversion_after_blending_keeps_r32f_and_uses_current_elevation_range(self):
        a = raster(2, 2, 'uint16-le', [0, 1000, 2000, 65535])
        b = raster(2, 2, 'uint16-le', [0, 1001, 2000, 65535])
        mixed = evaluate('heightmap_blend', {'mix': .25}, {'a': a, 'b': b})['raster']
        result = evaluate('heightmap_mesh', {'invertHeight':True, 'heightMin':100, 'heightMax':140},
                          {'raster': mixed})
        self.assertEqual(result['raster']['encoding'], 'float32-le')
        complement = struct.pack('<4f', *(1-sample for sample in unpack_raster(mixed)))
        self.assertEqual(raster_bytes(result['raster']), complement)
        for position, (sample,) in zip(result['geometry']['positions'], struct.iter_unpack('<f', complement)):
            self.assertEqual(position[1], 100+40*sample)
