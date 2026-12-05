"""Local mask weight, linear feather, and legacy exact-output regressions."""
import struct
import unittest

from pcg_contracts import PCGError
from pcg_geometry import evaluate
from pcg_heightmap import raster, render_region_mask_svg, unpack_raster, raster_bytes


WIDTH, HEIGHT = 17, 9
REGION = {'minX': .375, 'maxX': .625, 'minZ': .375, 'maxZ': .625, 'feather': .125}


def mask_fixture_samples():
    a = [18000 + x + 5*z for z in range(HEIGHT) for x in range(WIDTH)]
    b = [sample+20000 for sample in a]
    horizontal = [0,0,0,16384,32768,49151,65535,65535,65535,65535,65535,49151,32768,16384,0,0,0]
    vertical = [0,0,32768,65535,65535,65535,32768,0,0]
    mask = [min(x,z) for z in vertical for x in horizontal]
    return a, b, mask


class HeightMaskTests(unittest.TestCase):
    def test_unmasked_and_uniform_masks_keep_original_exact_contract(self):
        a = raster(3,2,'uint16-le',[20000,20001,20002,20003,20004,20005])
        b = raster(3,2,'uint16-le',[40000,40001,40002,40003,40004,40005])
        values = {'a':a,'b':b}
        black = raster(3,2,'uint16-le',[0]*6)
        white = raster(3,2,'uint16-le',[65535]*6)
        self.assertIs(evaluate('heightmap_blend',{'mix':.5},dict(values,mask=black))['raster'],a)
        self.assertIs(evaluate('heightmap_blend',{'mix':0},values)['raster'],a)
        self.assertIs(evaluate('heightmap_blend',{'mix':1},values)['raster'],b)
        self.assertIs(evaluate('heightmap_blend',{'mix':1},dict(values,mask=white))['raster'],b)
        legacy_samples = [(20000+i)/65535+((40000+i)/65535-(20000+i)/65535)*.5 for i in range(6)]
        old = struct.pack('<6f',*legacy_samples)
        self.assertEqual(raster_bytes(evaluate('heightmap_blend',{'mix':.5},values)['raster']),old)
        self.assertEqual(raster_bytes(evaluate('heightmap_blend',{'mix':.5},dict(values,mask=white))['raster']),old)

    def test_region_feathers_outward_on_both_axes_without_jumps(self):
        tiles = raster(WIDTH,HEIGHT,'uint16-le',[0]*WIDTH*HEIGHT)
        region = evaluate('heightmap_region_mask',REGION,{'reference':tiles})['raster']
        self.assertEqual((region['width'],region['height'],region['encoding']),(WIDTH,HEIGHT,'float32-le'))
        direction = unpack_raster(region)
        self.assertEqual(direction[4*WIDTH:5*WIDTH],
                         (0,0,0,0,0,.5,1,1,1,1,1,.5,0,0,0,0,0))
        self.assertEqual(direction[8::WIDTH],(0,0,0,1,1,1,0,0,0))
        tapered = evaluate('heightmap_region_mask',dict(REGION,feather=.25),{'reference':tiles})['raster']
        wider = unpack_raster(tapered)
        self.assertEqual(wider[8::WIDTH],(0,0,.5,1,1,1,.5,0,0))
        self.assertIn(b'fill="rgb(128,128,128)"', render_region_mask_svg(region))
        self.assertIn(b'width="1" height="1" fill="rgb(255,255,255)"', render_region_mask_svg(region))
        with self.assertRaises(PCGError) as error:
            evaluate('heightmap_region_mask',dict(REGION,minX=.8),{'reference':tiles})
        self.assertEqual(error.exception.code,'HEIGHTMAP_MASK_BOUNDS')

    def test_imported_mask_multiplies_mix_at_each_matching_sample(self):
        a,b,mask = mask_fixture_samples()
        inputs = {k:raster(WIDTH,HEIGHT,'uint16-le',v) for k,v in zip(('a','b','mask'),(a,b,mask))}
        actual = evaluate('heightmap_blend',{'mix':.5},inputs)['raster']
        expected = [x/65535 + (y/65535-x/65535)*(.5*m/65535) for x,y,m in zip(a,b,mask)]
        self.assertEqual(raster_bytes(actual),struct.pack(f'<{WIDTH*HEIGHT}f',*expected))
        self.assertEqual(inputs['mask'],raster(WIDTH,HEIGHT,'uint16-le',mask))
        wrong = raster(2,2,'uint16-le',[0]*4)
        with self.assertRaises(PCGError) as error:
            evaluate('heightmap_blend',{'mix':0},dict(inputs,mask=wrong))
        self.assertEqual(error.exception.code,'HEIGHTMAP_MASK_MISMATCH')
