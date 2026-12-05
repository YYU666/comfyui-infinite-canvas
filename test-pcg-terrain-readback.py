"""Independently verify the terrain files downloaded by the T09 browser fixture."""
import hashlib
import io
import json
import math
from pathlib import Path
import struct
import sys
from zipfile import ZipFile
import zlib

WIDTH = 505
COUNT = WIDTH * WIDTH


def read_png(path):
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    cursor, image, text = 8, bytearray(), {}
    while cursor < len(data):
        size, kind = struct.unpack_from(">I4s", data, cursor)
        start = cursor + 8
        body = data[start:start + size]
        assert zlib.crc32(kind + body) == struct.unpack_from(">I", data, start + size)[0]
        if kind == b"IHDR":
            assert struct.unpack(">IIBBBBB", body) == (WIDTH, WIDTH, 16, 0, 0, 0, 0)
        elif kind == b"gAMA":
            assert struct.unpack(">I", body) == (100000,)
        elif kind == b"IDAT":
            image.extend(body)
        elif kind == b"tEXt":
            name, value = body.split(b"\0", 1)
            text[name] = value
        cursor = start + size + 4
    assert cursor == len(data)
    binary = zlib.decompress(image)
    assert len(binary) == WIDTH * (WIDTH * 2 + 1)
    rows = []
    for index in range(0, len(binary), WIDTH * 2 + 1):
        assert not binary[index]
        rows.extend(struct.unpack_from(f">{WIDTH}H", binary, index + 1))
    return rows, json.loads(text[b"RefmusePCG-HeightCalibration"])


def read_tiles(path, encoding):
    with ZipFile(io.BytesIO(path.read_bytes())) as pack:
        manifest = json.loads(pack.read("heightmap.json"))
        assert manifest["encoding"] == encoding
        assert manifest["byteOrder"] == "little-endian"
        assert manifest["sizeSamples"] == [WIDTH, WIDTH] and manifest["layout"] == "4x4"
        assert len(manifest["tiles"]) == 16
        step = manifest["bytesPerSample"]
        data = bytearray(COUNT * step)
        coverage = bytearray(COUNT)
        for tile in manifest["tiles"]:
            payload = pack.read(tile["file"])
            assert hashlib.sha256(payload).hexdigest() == tile["sha256"]
            start_x, start_z = tile["offsetSamplesXZ"]
            width, height = tile["sizeSamples"]
            assert len(payload) == width * height * step
            assert tile["originMetersXZ"] == [start_x * .25, start_z * .5]
            for z in range(height):
                for x in range(width):
                    index = (start_z + z) * WIDTH + start_x + x
                    off = (z * width + x) * step
                    sample = payload[off:off + step]
                    if coverage[index]:
                        assert data[index*step:(index+1)*step] == sample
                    data[index*step:(index+1)*step] = sample
                    coverage[index] += 1
        assert min(coverage) == 1 and max(coverage) == 4
        digest = hashlib.sha256(data).hexdigest()
        assert digest == manifest["fullRasterSha256"]
        kind = "H" if encoding == "uint16-le" else "f"
        return struct.unpack(f"<{COUNT}{kind}", data), manifest, sum(n > 1 for n in coverage)


def check(root):
    source = tuple(30000 + x + 3*z for z in range(WIDTH) for x in range(WIDTH))
    png, calibration = read_png(root / "calibrated.png")
    r16, manifest, shared = read_tiles(root / "terrain-4x4.zip", "uint16-le")
    assert tuple(png) == r16 == source
    assert calibration == {key: manifest[key] for key in calibration}
    assert calibration["originMetersXZ"] == [0, 0] and calibration["spacingMetersXZ"] == [.25, .5]
    assert calibration["spanMetersXZ"] == [126, 252] and calibration["elevation"]["rangeMeters"] == [-20, 300]
    assert calibration["coordinates"] == {"unit": "meter", "handedness": "right", "up": "Y", "columnAxis": "+X", "rowAxis": "+Z"}
    outputs = [
        read_tiles(root / name, "float32-le")[0] for name in [
            "masked-r32f.zip", "redrawn-r32f.zip", "unmasked-r32f.zip",
            "restored-r32f.zip", "inverted-r32f.zip",
        ]
    ]
    masked, redrawn, unmasked, restored, inverted = outputs
    assert redrawn == restored and masked != redrawn
    assert math.isclose(redrawn[0], source[0] / 65535, abs_tol=4e-8)
    assert all(math.isclose(value, (code + 100) / 65535, abs_tol=4e-8) for value, code in zip(unmasked, source))
    assert all(math.isclose(value, 1 - previous, abs_tol=4e-8) for value, previous in zip(inverted, restored))
    return {
        "fullSampleCount": COUNT, "pngCompared": COUNT, "r16Compared": COUNT, "duplicateSeamLocationsCompared": shared,
        "originMetersXZ": calibration["originMetersXZ"], "spacingMetersXZ": calibration["spacingMetersXZ"],
        "rangeMeters": calibration["elevation"]["rangeMeters"], "corners": [r16[i] for i in (0, 504, 254520, 255024)],
        "fullRasterSha256": manifest["fullRasterSha256"], "maskedRedoSamplesEqual": COUNT,
        "unmaskedAndInvertedSamplesCompared": COUNT,
    }


if __name__ == "__main__":
    evidence = check(Path(sys.argv[1]))
    print(json.dumps(evidence, indent=2))
