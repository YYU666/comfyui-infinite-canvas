"""Windows entry point for the independently versioned Refmuse preview."""
from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

from workbench_lifecycle import APP_VERSION, OFFICIAL_FORBIDDEN_PORTS

HERE = Path(__file__).resolve().parent
PREVIEW_FLAG = "REFMUSE_STANDALONE_PREVIEW"


def allow_api(method, path, query):
    """Keep the public preview on local projects, the page bridge, and its queue."""
    exact = {
        "GET": {"/api/health", "/api/settings", "/api/projects", "/api/queue",
                "/api/native3d/capabilities", "/api/native3d/jobs", "/api/pcg/tasks", "/api/pcg/registry"},
        "POST": {"/api/ui-ready", "/api/shutdown", "/api/projects", "/api/queue",
                 *("/api/pcg/" + action for action in ("preflight", "run", "wait", "read", "verify",
                    "cancel", "cancel-obsolete", "export", "scene-save", "scene-open", "model-update",
                    "scene-checkpoint", "scene-recover", "scene-step-comparison"))},
    }
    if path in exact.get(method, ()):
        return True
    if method == "GET" and re.fullmatch(
            r"/api/native3d/jobs/job_[a-f0-9]{32}(?:/files/(?:model|proxy)\.glb)?", path):
        return True
    if method == "POST" and re.fullmatch(
            r"/api/native3d/processing/jobs(?:/n3d_[a-f0-9]{32}/cancel)?", path):
        return True
    if method == "GET" and re.fullmatch(
            r"/api/native3d/jobs/n3d_[a-f0-9]{32}(?:/files/[^/]+)?", path):
        return True
    if method == "GET" and path.startswith(("/api/pcg/tasks/", "/api/pcg/artifacts/", "/api/pcg/scene-model/", "/api/pcg/scene-recovery-model/")):
        return True
    if method == "GET" and re.fullmatch(
            r"/api/(?:video-edit/jobs/ved_[a-f0-9]{32}(?:/preview)?"
            r"|video-rhythm/jobs/vry_[a-f0-9]{32}(?:/preview)?"
            r"|video-chroma/jobs/vck_[a-f0-9]{32}|video-repair/jobs/vrp_[a-f0-9]{32})", path):
        return True
    if method == "POST" and re.fullmatch(
            r"/api/(?:video-edit/(?:probe|auto-cut|jobs(?:/ved_[a-f0-9]{32}/(?:cancel|commit))?)"
            r"|video-rhythm/jobs(?:/vry_[a-f0-9]{32}/(?:cancel|commit))?"
            r"|video-chroma/(?:preview|jobs(?:/vck_[a-f0-9]{32}/(?:cancel|commit))?)"
            r"|video-repair/(?:preview|jobs(?:/vrp_[a-f0-9]{32}/(?:cancel|commit))?))", path):
        return True
    if path == "/api/thumbnails":
        return method == "GET" and bool(query.get("project"))
    return path.startswith(("/api/projects/", "/api/agent/canvas/", "/api/queue/")) and path != "/api/queue/gpu"


def main():
    parser = argparse.ArgumentParser(description=f"Start the Refmuse {APP_VERSION} standalone preview.")
    parser.add_argument("--state-dir", type=Path, help="Separate state root for an isolated preview instance.")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--port", type=int, default=0, help="Loopback port; 0 lets Windows assign a port.")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535 or args.port in OFFICIAL_FORBIDDEN_PORTS | {8189, 8870}:
        parser.error("Select an available preview port outside the protected workbench and ComfyUI ports.")
    default = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    state = (args.state_dir or default / "Refmuse" / "StandalonePreview-0.1").resolve()
    dist = HERE / "dist"
    if not (dist / "standalone-preview.json").is_file():
        parser.error("The standalone frontend is missing. Build with npm run build:standalone or use the preview ZIP.")

    os.environ.update({
        PREVIEW_FLAG: "1",
        "H3_WORKBENCH_MODE": "unified-native",
        "H3_WORKBENCH_NATIVE3D_ONLY": "0",
        "H3_WORKBENCH_RUNTIME_DIR": str(state / "runtime"),
        "H3_WORKBENCH_DATA_DIR": str(state / "media"),
        "H3_PROJECTS_ROOT": str(state / "projects"),
        "H3_WORKBENCH_DIST_DIR": str(dist),
        "H3_WORKBENCH_PORT": str(args.port),
        "H3_COMFY_AUTOSTART": "0",
        "H3_COMFY_ROOT": str(state / "disabled-compatibility"),
        "H3_COMFY_URL": "http://127.0.0.1:0",
    })
    if args.no_browser:
        os.environ["H3_WORKBENCH_NO_BROWSER"] = "1"
    from video_workbench_launcher import main as launch
    return launch(["--debug"])


if __name__ == "__main__":
    raise SystemExit(main())
