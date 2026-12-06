"""Independently reconstruct the protocol's exported row-major height samples."""
import hashlib
import io
import json
import struct
import unittest
from zipfile import ZipFile

from pcg_contracts import PCGError
from pcg_geometry import evaluate
from pcg_height_export import build_height_pack, build_linear_blend_png
from pcg_heightmap import decode_png, raster, raster_bytes


def read_height_pack(body):
    with ZipFile(io.BytesIO(body)) as archive:
        info = json.loads(archive.read('heightmap.json'))
        assert set(archive.namelist()) == {'heightmap.json', *(tile['file'] for tile in info['tiles'])}
        width, height = info['sizeSamples']
        stride = info['bytesPerSample']
        raster = bytearray(width * height * stride)
        coverage = [0] * (width*height)
        for tile in info['tiles']:
            raw = archive.read(tile['file'])
            assert hashlib.sha256(raw).hexdigest() == tile['sha256']
            column, row = tile['offsetSamplesXZ']
            w, h = tile['sizeSamples']
            assert len(raw) == tile['bytes'] == w*h*stride
            assert 0 <= column <= width-w and 0 <= row <= height-h
            for local_z in range(h):
                for local_x in range(w):
                    source = (local_z*w+local_x)*stride
                    target = (row+local_z)*width+column+local_x
                    sample = raw[source:source+stride]
                    offset = target*stride
                    if coverage[target]:
                        assert raster[offset:offset+stride] == sample, 'different codes at the same seam point'
                    raster[offset:offset+stride] = sample
                    coverage[target] += 1
        assert min(coverage) >= 1, 'some source samples were omitted'
        assert hashlib.sha256(raster).hexdigest() == info['fullRasterSha256']
        return info, bytes(raster), coverage


def fixture_codes(width, height):
    return [30000+x+31*z for z in range(height) for x in range(width)]


class HeightExportTests(unittest.TestCase):
    def test_single_linear_png16_preserves_uint16_order_and_endpoints(self):
        codes = (0, 1, 257, 65535, 40115, 1234)
        value = raster(3, 2, 'uint16-le', codes)
        png, info = build_linear_blend_png(value)
        self.assertEqual(png[37:45], b'gAMA' + struct.pack('>I', 100000))
        self.assertEqual(decode_png(png), (3, 2, codes))
        self.assertEqual(info['quantization'], 'exact-u16')

    def test_single_linear_png16_rounds_fractional_samples_once(self):
        value = raster(3, 2, 'float32-le', (0, .5, 1, 100.25/65535, 32100.75/65535, 130.3/65535))
        png, info = build_linear_blend_png(value)
        _, _, codes = decode_png(png)
        self.assertEqual(codes, (0, 32768, 65535, 100, 32101, 130))
        self.assertEqual(info['quantization'], 'nearest-u16-ties-up')
        for (sample,), code in zip(struct.iter_unpack('<f', raster_bytes(value)), codes):
            self.assertLessEqual(abs(sample*65535-code), .5)

    def test_tiles_share_identical_samples_and_reconstruct_the_entire_u16_raster(self):
        for width, height in ((7, 5), (6, 5)):
            codes = fixture_codes(width, height)
            value = raster(width,height,'uint16-le',codes)
            parameters = {'layout':'2x2','spanX':30,'spanZ':12,'heightMin':-12,'heightMax':16}
            body, meta = build_height_pack(value,parameters)
            self.assertEqual(body, build_height_pack(value,parameters)[0])
            info, raw, coverage = read_height_pack(body)
            self.assertEqual(info,meta)
            self.assertEqual(raw,struct.pack(f'<{width*height}H',*codes))
            self.assertEqual(info['elevation']['rangeMeters'], [-12,16])
            self.assertEqual(info['coordinates']['rowAxis'], '+Z')
            self.assertEqual(info['coordinates']['columnAxis'], '+X')
            self.assertEqual(info['coordinates']['up'], 'Y')
            seam_x, seam_z = (width-1)//2, (height-1)//2
            self.assertEqual(coverage,[(2 if x==seam_x else 1)*(2 if z==seam_z else 1)
                                      for z in range(height) for x in range(width)])
            self.assertEqual(info['layout'],'2x2')
            self.assertEqual([t['offsetSamplesXZ'] for t in info['tiles']], [[0,0],[seam_x,0],[0,seam_z],[seam_x,seam_z]])
            self.assertEqual(info['tiles'][-1]['originMetersXZ'],[seam_x*30/(width-1),6])

    def test_fractional_blend_preserves_its_float32_samples(self):
        a = raster(3,3,'uint16-le',list(range(30000,30009)))
        b = raster(3,3,'uint16-le',list(range(30001,30010)))
        value = evaluate('heightmap_blend',{'mix':.5},{'a':a,'b':b})['raster']
        body,_ = build_height_pack(value,{'layout':'single','spanX':2,'spanZ':2,'heightMin':0,'heightMax':100})
        info,raw,coverage = read_height_pack(body)
        self.assertEqual(info['tiles'][0]['sizeSamples'],[3,3])
        self.assertTrue(info['tiles'][0]['file'].endswith('.r32f'))
        self.assertEqual(info['encoding'],'float32-le')
        self.assertEqual(info['sharedBorderSamples'],0)
        self.assertEqual(coverage,[1]*9)
        self.assertEqual(raw,struct.pack('<9f',*((i+.5)/65535 for i in range(30000,30009))))

    def test_4x4_reconstructs_the_full_r16_and_float32_raster_on_uneven_grids(self):
        width, height = 10, 7
        codes = fixture_codes(width, height)
        parameters = {'layout': '4x4', 'spanX': 18, 'spanZ': 3, 'heightMin': -12, 'heightMax': 16}
        x_seams, z_seams = [0, 2, 4, 6, 9], [0, 1, 3, 4, 6]
        for encoding, samples, fmt in (('uint16-le', codes, 'H'),
                                       ('float32-le', [(value+.5)/65535 for value in codes], 'f')):
            with self.subTest(encoding=encoding):
                body, _ = build_height_pack(raster(width, height, encoding, samples), parameters)
                info, raw, coverage = read_height_pack(body)
                self.assertEqual(raw, struct.pack(f'<{width*height}{fmt}', *samples))
                self.assertEqual(info['contractVersion'], 1)
                self.assertEqual(info['encoding'], encoding)
                self.assertEqual(info['sharedBorderSamples'], 1)
                self.assertEqual(info['spacingMetersXZ'], [2, .5])
                self.assertEqual(coverage, [(2 if x in x_seams[1:-1] else 1)*(2 if z in z_seams[1:-1] else 1)
                                            for z in range(height) for x in range(width)])
                self.assertEqual(len(info['tiles']), 16)
                for tile in info['tiles']:
                    col, row = tile['gridIndexXZ']
                    x, z = x_seams[col], z_seams[row]
                    self.assertEqual(tile['offsetSamplesXZ'], [x, z])
                    self.assertEqual(tile['sizeSamples'], [x_seams[col+1]-x+1, z_seams[row+1]-z+1])
                    self.assertEqual(tile['originMetersXZ'], [2*x, .5*z])

    def test_4x4_preview_keeps_all_six_seams_and_rejects_invalid_sizes_and_layout(self):
        parameters = {'layout': '4x4', 'spanX': 259, 'spanZ': 504}
        grid = raster(260, 505, 'uint16-le', fixture_codes(260, 505))
        result = evaluate('heightmap_mesh', parameters, {'raster': grid})
        self.assertEqual(result['raster'], grid)
        self.assertEqual(result['previewInfo']['previewSize'], [129, 129])
        positions = result['geometry']['positions']
        for axis, seams in ((0, [64, 129, 194]), (2, [126, 252, 378])):
            coordinates = {round(p[axis], 8) for p in positions}
            self.assertTrue(set(seams).issubset(coordinates))
        self.assertEqual(len(result['geometry']['triangles']), 32768)
        for width, height, layout in ((4, 5, '4x4'), (5, 4, '4x4'), (5, 5, '8x8')):
            with self.subTest(width=width, height=height, layout=layout), self.assertRaises(PCGError):
                evaluate('heightmap_mesh', parameters | {'layout': layout},
                         {'raster': raster(width, height, 'uint16-le', [0]*(width*height))})

    def test_tiled_preview_keeps_the_source_seam_with_asymmetric_downsampling(self):
        width, height = 260, 7
        codes = [30000+x+31*z for z in range(height) for x in range(width)]
        grid = raster(width,height,'uint16-le',codes)
        result = evaluate('heightmap_mesh', {'layout':'2x2','spanX':259,'spanZ':6,
                                             'heightMin':0,'heightMax':100}, {'raster':grid})
        self.assertEqual(result['raster'],grid)
        self.assertEqual(result['previewInfo']['previewSize'],[129,7])
        self.assertEqual(result['previewInfo']['layout'],'2x2')
        mesh = result['geometry']
        self.assertIn(129.0,[x for x,_,_ in mesh['positions']])
        self.assertAlmostEqual(mesh['positions'][-1][1],(30000+259+31*6)*100/65535)
        self.assertEqual(len(mesh['triangles']),128*6*2)
        too_small = raster(2,3,'uint16-le',[0]*6)
        with self.assertRaises(PCGError) as error:
            evaluate('heightmap_mesh',{'layout':'2x2'},{'raster':too_small})
        self.assertEqual(error.exception.code,'HEIGHTMAP_TILES')
