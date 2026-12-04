"""Only the model sampler is substituted. Run via the real VideoAdapter subprocess."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import native_h3_video_worker as worker
from video_edit_ffmpeg import find_ffmpeg
from workbench_lifecycle import atomic_write_json


def generate(config, plan, run, progress):
    folder = Path.cwd()
    assert "torch" not in sys.modules
    assert config["loras"][0]["weight"] == 1 and plan["steps"] == 8
    assert os.environ["CUDA_VISIBLE_DEVICES"].startswith("GPU-")
    atomic_write_json(folder / "entered.json", {"pid": os.getpid(), "at": time.monotonic()})
    if plan["prompt"] == "hold until cancel":
        progress("CPU 试件等待取消", 40)
        deadline = time.monotonic() + 12
        while not (folder / "cancel.requested").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        (folder / "observed-cancel").touch()
        while not (folder / "allow-exit").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        raise RuntimeError("controlled cancellation")
    if plan["prompt"] == "ignore cancel":
        helper = subprocess.Popen([sys.executable, "-I", "-c", "import time;time.sleep(15)"])
        atomic_write_json(folder / "helper.json", {"pid": helper.pid})
        time.sleep(15)
        raise RuntimeError("worker missed its cancellation deadline")
    if plan["prompt"] == "pause before encoding":
        deadline = time.monotonic() + 10
        while not (folder / "encode").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        if not (folder / "encode").exists():
            raise RuntimeError("CPU fixture gate expired")
    if plan["prompt"] == "intentional failure":
        raise RuntimeError("controlled failure")
    path = folder / "synthetic.mp4"
    subprocess.run([find_ffmpeg(), "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "testsrc2=size=832x480:rate=24", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                    "-t", str(124 / 24), "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)], check=True)
    return path


if __name__ == "__main__":
    worker.generate_video = generate
    try:
        worker.main()
    except Exception as exc:
        atomic_write_json(Path("error.json"), {"message": str(exc)})
        raise
