"""Route browser fixture requests through the real local project and PCG APIs."""
import base64
import io
import json
from pathlib import Path
import struct
import sys
import zlib
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pcg_api import PCGAPI
from project_api import ProjectAPI
from project_store import ProjectStore
from test_pcg_heightmap import PNG_SIGNATURE, chunk, png16


class Response:
    def __init__(self, request):
        self.path = request["path"]
        self.command = request["method"]
        raw = base64.b64decode(request["body"])
        self.headers = {"Content-Length": str(len(raw)), **request["headers"]}
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.reply = {"headers": {}}

    def send_json(self, status, payload):
        self.send_response(status)
        self.reply["json"] = payload

    def send_response(self, status):
        self.reply["status"] = status

    def send_header(self, name, value):
        self.reply["headers"][name] = str(value)

    def end_headers(self):
        pass


def main(root):
    store = ProjectStore(root / "projects")
    projects = ProjectAPI(store)
    pcg = PCGAPI(store)
    try:
        for line in sys.stdin:
            try:
                request = json.loads(line)
                if request.get("seed"):
                    result = store.create("T09 合成地形")
                    for offset, name in [(0, "ramp-a"), (200, "ramp-b")]:
                        (root / (name + ".png")).write_bytes(
                            png16(505, 505, [30000 + x + 3*z + offset for z in range(505) for x in range(505)])
                        )
                    (root / "8-bit-sketch.png").write_bytes(
                        PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0))
                        + chunk(b"IDAT", zlib.compress(bytes([0, 24, 192, 0, 64, 255]))) + chunk(b"IEND", b"")
                    )
                    reply = {"projectId": result["id"]}
                else:
                    handler = Response(request)
                    path = urlsplit(handler.path).path
                    if path.startswith("/api/pcg/"):
                        assert pcg.handle(handler, handler.command, path)
                    else:
                        assert getattr(projects, "handle_" + handler.command.lower())(handler, path)
                    reply = handler.reply
                    if "json" not in reply:
                        reply["bytes"] = base64.b64encode(handler.wfile.getvalue()).decode("ascii")
                print(json.dumps({"result": reply}, ensure_ascii=True), flush=True)
            except Exception as error:
                print(json.dumps({"error": repr(error)}, ensure_ascii=True), flush=True)
    finally:
        pcg.close()
        store.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
