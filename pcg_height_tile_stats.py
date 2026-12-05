"""Small, host-side inspection summaries from the full height raster."""

from pcg_contracts import digest, exact, require
from pcg_heightmap import TILE_COUNTS, tile_ranges, unpack_raster

HEIGHT_TILE_STATS_PORT = 'heightTileRanges'
MAX_STATS_BYTES = 4096
MAX_RASTER_JSON_BYTES = 1_400_000


def height_tile_ranges(raster, parameters, raster_sha256):
    samples = unpack_raster(raster)
    width, height = raster['width'], raster['height']
    bottom, top = parameters['heightMin'], parameters['heightMax']
    layouts = {}
    for layout, count in TILE_COUNTS.items():
        if min(width, height) <= count:
            continue
        ranges = layouts[layout] = []
        for z0, z1 in tile_ranges(height, layout):
            for x0, x1 in tile_ranges(width, layout):
                rows = [samples[z*width+x0:z*width+x1+1] for z in range(z0, z1+1)]
                low, high = min(map(min, rows)), max(map(max, rows))
                ranges.append([bottom+low*(top-bottom), bottom+high*(top-bottom)])
    return {'sourceSize': [width, height], 'encoding': raster['encoding'],
            'rasterSha256': raster_sha256, 'layouts': layouts}


def verify_height_tile_ranges(value, preview, parameters):
    exact(value, {'sourceSize', 'encoding', 'rasterSha256', 'layouts'})
    digest(value['rasterSha256'])
    require(value['sourceSize'] == preview['sourceSize'] and value['encoding'] == preview['encoding'],
            'Height tile ranges do not match the saved raster grid.', 'INVALID_SCENE')
    counts = {layout: count**2 for layout, count in TILE_COUNTS.items() if min(preview['sourceSize']) > count}
    layouts = value['layouts']
    exact(layouts, counts)
    # A calibrated float calculation can round by an ulp at either endpoint.
    bottom = parameters['heightMin'] - 1e-9
    top = parameters['heightMax'] + 1e-9
    for layout, count in counts.items():
        ranges = layouts[layout]
        require(isinstance(ranges, list) and len(ranges) == count
                and all(isinstance(pair, list) and len(pair) == 2
                        and all(type(n) in (int, float) for n in pair)
                        and bottom <= pair[0] <= pair[1] <= top for pair in ranges),
                'Invalid height tile range.', 'INVALID_SCENE')
    return value
