import unittest

from pcg_contracts import PCGError, canonical, content_hash
from pcg_heightmap import preview_info, raster
from pcg_height_tile_stats import MAX_STATS_BYTES, height_tile_ranges, verify_height_tile_ranges


class HeightTileStatsTests(unittest.TestCase):
    def test_full_r16_includes_extrema_between_preview_samples_and_on_shared_edge(self):
        values = [32768]*(505*505)
        values[505+1] = 0  # Inside X0/Z0 but skipped by the 129-point preview on both axes.
        values[505+126] = 65535  # On the shared edge of X0/Z0 and X1/Z0.
        raster_value = raster(505, 505, 'uint16-le', values)
        parameters = {'heightMin': -20, 'heightMax': 80}
        result = height_tile_ranges(raster_value, parameters, content_hash(raster_value))
        self.assertEqual(result['layouts']['4x4'][0], [-20, 80])
        self.assertEqual(result['layouts']['4x4'][1], [-20 + 32768/65535*100, 80])
        self.assertEqual(result['layouts']['2x2'][0], [-20, 80])
        self.assertEqual(result['layouts']['single'], [[-20, 80]])
        self.assertLess(len(canonical(result)), MAX_STATS_BYTES)
        preview = preview_info(raster_value, '4x4')
        self.assertEqual(verify_height_tile_ranges(result, preview, parameters), result)
        result['layouts']['4x4'][0] = [80, -20]
        with self.assertRaises(PCGError):
            verify_height_tile_ranges(result, preview, parameters)

    def test_r32f_keeps_fractional_samples_and_rejects_a_different_grid(self):
        values = [.125]*(5*5)
        values[2*5+2] = .3751220703125
        raster_value = raster(5, 5, 'float32-le', values)
        parameters = {'heightMin': -55, 'heightMax': 25}
        result = height_tile_ranges(raster_value, parameters, content_hash(raster_value))
        expected = [-45, -55 + values[12]*80]
        self.assertEqual([result['layouts']['4x4'][i] for i in (5, 6, 9, 10)], [expected]*4)
        self.assertEqual(result['layouts']['2x2'], [expected]*4)
        preview = preview_info(raster(7, 5, 'float32-le', [.5]*35),'4x4')
        with self.assertRaises(PCGError):
            verify_height_tile_ranges(result, preview, parameters)
