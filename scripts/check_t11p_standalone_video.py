"""T11P acceptance through the standalone HTTP server and real CPU FFmpeg."""
import base64
import hashlib
from fractions import Fraction
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from PIL import Image, ImageStat
import av
import psutil
from video_edit_ffmpeg import Runner, probe
from video_edit_testmedia import audio_marks, make_video, read_indices

BOOT = """
import os, sys
assert os.environ.get('CUDA_VISIBLE_DEVICES') == '-1'
sys.path.insert(0, os.getcwd())
from video_frame_export import FrameExporter
from standalone_preview import main
seal = FrameExporter._seal
def interrupted(self):
    seal(self)
    if self.workdir.parent.name == 'video-edit-jobs' and os.environ.get('T11P_CRASH') == '1':
        os._exit(73)
FrameExporter._seal = interrupted
main()
"""


def until(action, seconds=75):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = action()
        if value:
            return value
        time.sleep(.15)
    raise TimeoutError("fixture did not settle")


def sha(path):
    with path.open("rb") as reader:
        return hashlib.file_digest(reader, "sha256").hexdigest()


class Host:
    def __init__(self, state):
        self.state, self.process = state, None

    def start(self, crash):
        self.env = dict(os.environ, CUDA_VISIBLE_DEVICES="-1", H3_WORKBENCH_TEST_MODE="1",
                        T11P_CRASH=str(int(crash)), H3_GPU_LEASE_DIR=str(self.state / "unused-leases"))
        self.log = (self.state / ("initial.log" if crash else "reopened.log")).open("wb")
        self.process = subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", "-c", BOOT,
                                          "--state-dir", str(self.state), "--no-browser"], cwd=ROOT,
                                         env=self.env, stdout=self.log, stderr=subprocess.STDOUT)

        def instance():
            if self.process.poll() is not None:
                raise RuntimeError(self.log.name)
            try:
                row = json.loads((self.state / "runtime" / "instance.json").read_text(encoding="utf-8"))
                return row if row["pid"] == self.process.pid else None
            except (OSError, ValueError):
                return None

        row = until(instance)
        assert row["port"] not in {8790, 8188, 8189, 8870}
        self.url, self.token = "http://127.0.0.1:" + str(row["port"]), row["token"]

    def req(self, path, payload=None, *, method=None, headers=None, status=200, raw=False, authenticated=True):
        base_headers = {"X-H3-Token": self.token} if authenticated else {}
        if isinstance(payload, dict):
            payload = json.dumps(payload).encode()
            base_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url + path, data=payload, method=method,
                                         headers={**base_headers, **(headers or {})})
        try:
            result = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as error:
            result = error
        with result:
            data = result.read()
            assert result.status == status, (path, result.status, data[:400])
            return (data, dict(result.headers)) if raw else json.loads(data)

    def close(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                self.process.wait(10)
            self.log.close()
            self.process = None


def check_owned_process_crash(work):
    if os.name != "nt":
        raise RuntimeError("This tripwire requires the Windows process ownership contract")
    marker = work / "child.pid"
    program = """
import os, subprocess, sys, time
from pathlib import Path
assert os.environ.get('CUDA_VISIBLE_DEVICES') == '-1'
sys.path.insert(0, os.getcwd())
from video_edit_ffmpeg import Runner
runner = Runner()
child = runner.popen(["-re", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=24", "-f", "null", "-"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(30)
"""
    with subprocess.Popen([sys.executable, "-I", "-B", "-c", program, str(marker)], cwd=ROOT) as host:
        try:
            pid = until(lambda: int(marker.read_text()) if marker.exists() and marker.stat().st_size else None, 8)
            ffmpeg = psutil.Process(pid)
            assert ffmpeg.is_running()
            host.kill()
            host.wait(5)
            ffmpeg.wait(5)
            assert not ffmpeg.is_running()
        finally:
            if host.poll() is None:
                host.kill()


def main(receipt_path):
    os.environ["CUDA_VISIBLE_DEVICES"] = "-1"
    with tempfile.TemporaryDirectory(prefix="t11p-") as work_dir:
        work = Path(work_dir)
        check_owned_process_crash(work)
        state = work / "state"
        state.mkdir()
        clean = make_video(work / "numbered.mp4", frames=48, text=False)
        source = work / "watermarked.mp4"
        Runner().run(["-i", str(clean), "-vf", "drawbox=x=54:y=32:w=19:h=8:color=white:t=fill",
                      "-c:v", "libx264", "-crf", "10", "-c:a", "copy", str(source)])
        bg = work / "bg.png"
        Image.new("RGB", (128, 72), (60, 10, 30)).save(bg)
        host = Host(state)
        try:
            host.start(True)
            project = host.req("/api/projects", {"name": "T11P-CPU"}, status=201)
            pid = project["id"]
            endpoint = "/api/projects/" + pid
            def upload(path, mime):
                return host.req(endpoint + "/assets/" + path.name, path.read_bytes(), method="PUT",
                                headers={"Content-Type": mime}, status=201)["asset"]["path"]

            imported = upload(source, "video/mp4")
            background = upload(bg, "image/png")
            native = "outputs/H3_Video_" + "a" * 32 + ".mp4"
            simulated_output = state / "projects" / "T11P-CPU" / native
            simulated_output.parent.mkdir(exist_ok=True)
            simulated_output.write_bytes(source.read_bytes())
            native_sha = sha(simulated_output)
            for media in (imported, native):
                payload, fields = host.req(endpoint + "/" + media, headers={"Range": "bytes=12-31"},
                                           status=206, raw=True)
                assert payload == source.read_bytes()[12:32] and fields["Content-Range"].startswith("bytes 12-31/")
            thumbs = "/api/thumbnails?project=" + pid + "&asset=" + native
            blob, _ = host.req(thumbs, raw=True)
            assert blob.startswith(b"RIFF") and blob == host.req(thumbs, raw=True)[0]

            host.req("/api/video-edit/probe", {"projectId": pid, "assetPath": native},
                     status=401, authenticated=False)
            host.req("/api/video-plate/jobs", {}, status=409)
            host.req("/api/video-edit/auto-cut", {"mode":"transcript"}, status=409)
            host.req("/api/video-edit/openmotion/create", {}, status=409)
            host.req("/api/video-edit/probe", {"projectId": pid, "assetPath": native})
            host.req("/api/comfy/system_stats", status=409)
            settings = {"schemaVersion": 1, "rect":{"x":0.4,"y":0.4,"width":0.2,"height":0.2}, "start":0, "end":1}
            preview = host.req("/api/video-repair/preview", {"projectId":pid, "nodeId":"repair",
                               "source":imported, "settings":settings})
            assert preview["pngBase64"].startswith("iVBOR")
            def watermark_luma(mode):
                preview = host.req("/api/video-repair/preview", {"projectId": pid, "nodeId": "repair",
                                   "source": native, "settings": settings, "mode": mode})
                with Image.open(BytesIO(base64.b64decode(preview["pngBase64"], validate=True))) as image:
                    assert image.format == "PNG" and image.size == (128, 72)
                    return ImageStat.Stat(image.convert("L").crop((58, 34, 68, 38))).mean[0]

            original_luma, repaired_luma = watermark_luma("original"), watermark_luma("repaired")
            assert original_luma > 220 and repaired_luma < 190, (original_luma, repaired_luma)

            def complete(family, payload):
                prefix = "/api/video-" + family + "/jobs"
                job = host.req(prefix, {"projectId": pid, **payload}, status=201)
                path = prefix + "/" + job["id"] + "?projectId=" + pid
                def done():
                    state = host.req(path)
                    if state["status"] in {"failed", "cancelled"}:
                        raise AssertionError(state)
                    return state if state["status"] == "completed" else None
                until(done)
                rev = host.req(endpoint)["revision"]
                return host.req(prefix + "/" + job["id"] + "/commit", {"projectId":pid, "revision":rev},
                                status=201)["asset"]["path"]

            keyed = complete("chroma", {"nodeId":"chroma", "foreground":native, "background":background,
                                      "settings":{"schemaVersion":1}})
            assert keyed.startswith("assets/")
            native_background = "outputs/H3_Image_" + "b" * 32 + ".png"
            simulated_output.with_name(Path(native_background).name).write_bytes(bg.read_bytes())
            native_keyed = host.req("/api/video-chroma/preview", {"projectId": pid, "nodeId": "chroma",
                                    "foreground": native, "background": native_background,
                                    "settings": {"schemaVersion": 1}})
            assert native_keyed["pngBase64"].startswith("iVBOR")
            rhythm = complete("rhythm", {"nodeId":"rhythm", "input":native, "operation":"speed",
                                        "settings":{"schemaVersion":1,"speed":1,"audio":"preserve"}})
            document = {"schemaVersion":1, "outputProfile":{"fps":{"num":24,"den":1},"audio":"clips","crf":14},
                        "clips":[{"id":"a","inputSlot":"v1","sourceInPts":0,"sourceOutPts":48,
                                  "timebase":{"num":1,"den":24}}]}
            saved = host.req(endpoint)
            saved["canvas"]["nodes"] = [{"id":"edit","type":"videoEdit","position":{"x":0,"y":0},
                                          "data":{"title":"T11P edit","editDocument":document}}]
            host.req(endpoint, saved, method="PUT")
            job = host.req("/api/video-edit/jobs", {"projectId":pid, "nodeId":"edit", "inputs":{"v1":native},
                                                    "document":document}, status=201)
            job_path = "/api/video-edit/jobs/" + job["id"]
            assert host.process.wait(80) == 73
            host.close()
            host.start(False)
            def resumed():
                status = host.req(job_path + "?projectId=" + pid)
                if status["status"] == "failed":
                    raise AssertionError(status)
                return status if status["status"] == "completed" else None
            done = until(resumed)
            assert done["result"]["resumedFrames"] == 24, done
            staging = state / "runtime" / "video-edit-jobs" / job["id"]
            until(lambda: {entry.name for entry in staging.iterdir()} == {"job.json","output.mp4"}, 10)
            reopened = host.req(endpoint)
            assert reopened["canvas"]["nodes"][0]["data"]["editDocument"] == document
            committed = host.req(job_path + "/commit", {"projectId":pid, "revision":reopened["revision"]},
                                 status=201)["asset"]["path"]
            final_path = state / "projects" / "T11P-CPU" / committed
            stamps = probe(Runner(), final_path)
            assert stamps["frameCount"] == 48 and stamps["audioOffset"] == 0
            with av.open(str(final_path)) as media:
                codecs = [stream.codec_context.name for stream in media.streams]
            assert read_indices(final_path) == list(range(48))
            assert audio_marks(final_path, Fraction(24), 48)[0] == audio_marks(source, Fraction(24), 48)[0]
            assert codecs == ["h264", "aac"], codecs
            assert sha(simulated_output) == native_sha
            report = {"realStandaloneHttp": True, "generatedSourceSimulated": True, "gpuUsed": False,
                      "projectRange206": True, "videoThumbnail": True, "keyedAsset": keyed, "rhythmAsset": rhythm,
                      "resumedFrames": 24, "frames": 48, "audioOffset": 0, "codecs": codecs,
                      "timelineReopened": True, "sourcePreserved": True,
                      "frameOrderVerified": True, "audioMarkersAligned": True,
                      "onlyFinalAndReceiptRetained": True, "orphanFfmpegExited": True, "cpuRepairPreview": True,
                      "nativeRepairPreview": {"originalLuma": original_luma, "repairedLuma": repaired_luma},
                      "nativeChromaBackgroundPreview": True, "openMotion409": True, "transcript409": True}
            Path(receipt_path).write_text(json.dumps(report, indent=2) + "\n")
            print(json.dumps(report))
        except BaseException:
            if host.log and Path(host.log.name).is_file():
                print(Path(host.log.name).read_text(encoding="utf-8", errors="replace")[-2400:], file=sys.stderr)
            raise
        finally:
            host.close()


if __name__ == "__main__":
    main(sys.argv[1])
