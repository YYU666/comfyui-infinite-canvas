"""CPU-only subprocess using the real Pixal3D worker protocol and real test lease."""
import argparse
import io
import json
import struct
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gpu_lease import process_identity
from native3d_pixal_glb import inspect_glb
from native3d_pixal_unified import ENTRY_SHA, MODEL_REVISION, TEXTURE
from native3d_pixal_worker import run


def fixture_glb(output, seed):
    from PIL import Image

    data, views = bytearray(), []
    def append(blob):
        index = len(views)
        views.append(dict(buffer=0, byteOffset=len(data), byteLength=len(blob)))
        data.extend(blob)
        data.extend(b"\0" * (-len(blob) % 4))
        return index

    positions = append(struct.pack("<12f", 0,0,0, 1,0,0, 0,1,0, 0,0,1))
    uv = append(struct.pack("<8f", 0,0, 1,0, 0,1, .3,.3))
    indices = append(struct.pack("<12H", 0,2,1, 0,1,3, 0,3,2, 1,2,3))
    images = []
    for color in ((20, seed % 255, 60), (0, 130, 70)):
        stream = io.BytesIO()
        Image.new("RGB", (4,4), color).save(stream, format="PNG")
        images.append(dict(bufferView=append(stream.getvalue()), mimeType="image/png"))
    doc = dict(asset={"version":"2.0"}, scene=0, scenes=[{"nodes":[0]}], nodes=[{"mesh":0}],
               meshes=[{"primitives":[dict(attributes={"POSITION":0,"TEXCOORD_0":1}, indices=2, material=0)]}],
               buffers=[dict(byteLength=len(data))], bufferViews=views,
               accessors=[dict(bufferView=positions,componentType=5126,count=4,type="VEC3",min=[0,0,0],max=[1,1,1]),
                          dict(bufferView=uv,componentType=5126,count=4,type="VEC2"),
                          dict(bufferView=indices,componentType=5123,count=12,type="SCALAR")],
               images=images,textures=[dict(source=0),dict(source=1)],
               materials=[dict(pbrMetallicRoughness=dict(baseColorTexture=dict(index=0),metallicRoughnessTexture=dict(index=1)))])
    encoded = json.dumps(doc).encode()
    encoded += b" " * (-len(encoded) % 4)
    output.write_bytes(struct.pack("<4sIIII", b"glTF",2,28+len(encoded)+len(data),len(encoded),0x4e4f534a)
                       + encoded + struct.pack("<I4s",len(data),b"BIN\0") + data)


def fixture(views, output, common, _config, params, progress):

    control = Path(common["control"])
    frames = json.loads((views / "transforms.json").read_bytes())["frames"]
    (control / "worker.json").write_text(json.dumps(process_identity()), encoding="utf-8")
    if (control / "hold").exists():
        marker = output.parent.parent / "cancel.requested"
        until = time.monotonic() + 20
        while not marker.exists() and time.monotonic() < until:
            time.sleep(.05)
        (control / "cancel-seen").touch()
        while not (control / "exit-now").exists() and time.monotonic() < until:
            time.sleep(.05)
        progress("CPU fixture cancellation boundary", 25)
    if (control / "fail").exists():
        raise ValueError("模拟 Pixal3D 工作者失败")
    fixture_glb(output, params["seed"])
    proof = inspect_glb(output)
    digests = [frame["sourceSha256"] for frame in frames]
    if (control / "wrong-result").exists():
        digests.reverse()
    return dict(proof, kind="textured-multiview", provider="pixal3d-multiview", numViews=len(digests),
                inputViewSha256=digests, inferenceSha256=ENTRY_SHA, modelRevision=MODEL_REVISION,
                textureCheckpointSha256=next(iter(TEXTURE.values()))[1], textureSampled=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--request",type=Path)
    parser.add_argument("--output",type=Path)
    args=parser.parse_args()
    try:
        run(args.request,args.output,generate=fixture)
    except Exception as error:
        print(json.dumps({"error": str(error)},ensure_ascii=True),file=sys.stderr)
        raise
