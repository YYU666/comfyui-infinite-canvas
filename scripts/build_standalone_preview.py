"""Build the Windows standalone distribution from a clean release commit and its UI."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE = "standalone-release.json"
WORKER_BRIDGE = frozenset({
    "attrs", "jsonschema", "jsonschema-specifications", "referencing", "rpds-py", "typing-extensions",
})
RUNTIME = {
    "standalone_preview.py", "video_workbench_launcher.py",
    "image_benchmark_capture.py", "native_h3_video_worker.py", "native_h3_worker.py",
    "native3d_pixal_worker.py", "native_seedvr2_queue_worker.py", "pcg_worker.py", "pureref_worker.py",
}
REQUIRED_CLOSURE = {
    "native_image_daemon.py", "native_int8_convrot.py", "video_process_lifetime.py",
    "native_h3_pika.py", "native_qwen_acceleration.py", "pcg_legacy_scene.py",
}
EXCLUDED_ENTRYPOINTS = {
    "install.bat", "install.py", "workbench_start.py", "stop.py",
    "workbench_update_helper.py", "agent_cli.py", "agent_mcp.py",
}
DOCS = {"README.md", "LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md", "RELEASE.md", "docs/PIXAL3D_PREVIEW.md"}
DATA = {"native_h3_video_recipe.json", "pcg/registry.json", "pcg/viewport-tools.json", "models/manifest.json", "requirements.lock", "start-preview.cmd"}
SENSITIVE = {
    "personalPaths": re.compile(rb"[A-Z]:[/\\]+Users[/\\]+(?!Public[/\\])|/(?:home|Users)/[^/\s]+/", re.I),
    "credentials": re.compile(rb"gh[pousr]_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{35,}|"
                              rb"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----|sk-[A-Za-z0-9_-]{32,}|"
                              rb"AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{20,}|"
                              rb"Bearer\s+eyJ[A-Za-z0-9_.-]{25,}"),
    "privateWorkspaceMarkers": re.compile(rb"[A-Z]:[/\\]+H3_Workbench|\.gemini[/\\]+antigravity|"
                                          rb"\.codex[/\\]+worktrees|[/\\]orca[/\\]+workspaces", re.I),
}


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def runtime_sources(head, tracked):
    pending = sorted(RUNTIME)
    selected = set()
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        selected.add(name)
        source = git("show", head + ":" + name)
        for node in ast.walk(ast.parse(source, filename=name)):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            else:
                continue
            for module in modules:
                for candidate in (module.replace(".", "/") + ".py", module.split(".")[0] + ".py"):
                    if candidate in tracked and candidate not in selected and candidate not in EXCLUDED_ENTRYPOINTS:
                        pending.append(candidate)
    return selected


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def worker_bridge_lock(host_lock):
    blocks = re.split(r"\n\n+", host_lock.decode("utf-8"))
    selected = {block.split("==", 1)[0]: block.strip() for block in blocks if "==" in block}
    if not WORKER_BRIDGE <= selected.keys():
        raise RuntimeError("The six Worker bridge packages must exist in requirements.lock.")
    return ("--require-hashes\n\n" + "\n\n".join(selected[name] for name in sorted(WORKER_BRIDGE)) + "\n").encode("utf-8")


def verify_members(members):
    # Imported legacy helpers may be needed as modules only; named entry points
    # outside this runtime graph and model/install trees are never distributed.
    counts = dict.fromkeys(SENSITIVE, 0)
    for name, content in members.items():
        parts = name.casefold().split("/")
        if name in EXCLUDED_ENTRYPOINTS or any(x in parts for x in ("comfy-nodes", "node_modules", "fixtures", "test-fixtures", "verification", "runtime")):
            raise RuntimeError("Excluded distribution member: " + name)
        if name.casefold().endswith((".exe", ".dll", ".pyd", ".so", ".lib", ".dylib", ".whl", ".safetensors", ".gguf", ".bin", ".pt", ".pth", ".ckpt", ".onnx", ".mp4", ".png", ".log", ".map")):
            raise RuntimeError("Excluded binary or private media member: " + name)
        for category, pattern in SENSITIVE.items():
            counts[category] += len(pattern.findall(name.encode("utf-8"))) + len(pattern.findall(content))
    if any(counts.values()):
        raise RuntimeError("Review sensitive content by category: " + json.dumps(counts))
    return counts


def build(output):
    if git("status", "--porcelain=v1"):
        raise RuntimeError("Package only a clean release commit.")
    head, *parents = git("rev-list", "--parents", "-n", "1", "HEAD").decode().split()
    release = json.loads(git("show", head + ":" + RELEASE))
    version, base = release["version"], release["base"]
    package_name = f"Refmuse-{version}-windows.zip"
    if parents != [base]:
        raise RuntimeError("The release commit must have the configured base as its sole parent.")
    entries = git("ls-tree", "-rz", "--full-tree", head).split(b"\0")
    tracked = {}
    for entry in filter(None, entries):
        meta, name = entry.split(b"\t", 1)
        tracked[name.decode()] = meta.split()[0]
    closure = runtime_sources(head, tracked)
    if not REQUIRED_CLOSURE <= closure:
        raise RuntimeError("Missing required runtime modules: " + ", ".join(sorted(REQUIRED_CLOSURE - closure)))
    files = closure | DOCS | DATA | {f"RELEASE_NOTES_v{version}.md"} | {name for name in tracked if name.startswith("schema/")}
    if any(tracked.get(name) not in {b"100644", b"100755"} for name in files):
        raise RuntimeError("Missing source, or source outside the tracked regular files.")
    members = {name: git("show", head + ":" + name) for name in sorted(files)}
    recipe = json.loads(members["native_h3_video_recipe.json"])
    weights = {value for node in recipe.values() for value in node["inputs"].values()
               if isinstance(value, str) and value.endswith(".safetensors")}
    weights.add("minimax_h3_ref2va_pruned_int8_convrot.safetensors")
    original = json.loads(members["models/manifest.json"])
    rows = [row for row in original["files"] if Path(row["path"]).name in weights]
    if {Path(row["path"]).name for row in rows} != weights:
        raise RuntimeError("The standalone H3 video weight manifest must be complete.")
    members["models/manifest.json"] = json_bytes({"files": rows})
    members["requirements-h3-worker-bridge.lock"] = worker_bridge_lock(members["requirements.lock"])
    app = ast.parse(members["workbench_lifecycle.py"])
    app_version = next(ast.literal_eval(node.value) for node in app.body if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == "APP_VERSION" for target in node.targets))
    if app_version != version:
        raise RuntimeError("Runtime version does not match the release configuration.")

    dist = ROOT / "dist"
    marker = json.loads((dist / "standalone-preview.json").read_bytes())
    if any(marker.get(key) != value for key, value in {**release, "commit": head}.items()) or not marker.get("inventory"):
        raise RuntimeError("Build the audited standalone UI from this commit.")
    dist_files = {path.relative_to(dist).as_posix(): path for path in dist.rglob("*") if path.is_file()}
    license_files = {name for row in marker["inventory"] for name in row["paths"]}
    if not license_files <= dist_files.keys() or "index.html" not in dist_files:
        raise RuntimeError("Missing browser bundle notices or entry point.")
    hashes = {}
    for name, path in sorted(dist_files.items()):
        if path.is_symlink() or not (name in {"index.html", "companion.html", "standalone-preview.json", "favicon.ico", "favicon.svg"}
                                     or name.startswith(("assets/", "licenses/"))):
            raise RuntimeError("Unexpected frontend file: " + name)
        members["dist/" + name] = path.read_bytes()
        if name != "standalone-preview.json":
            hashes[name] = sha(members["dist/" + name])
    if hashes != marker.get("files"):
        raise RuntimeError("Frontend files differ from the standalone build marker.")

    identity = {**release, "commit": head}
    members["standalone-package.json"] = json_bytes(identity)
    manifest = {**identity,
                "files": [{"path": name, "bytes": len(data), "sha256": sha(data)} for name, data in sorted(members.items())]}
    contents = {**members, "release-files.json": json_bytes(manifest)}
    sensitive_counts = verify_members(contents)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / package_name
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zip_output:
        for name, data in sorted(contents.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            zip_output.writestr(info, data)
    with zipfile.ZipFile(archive) as package:
        if package.testzip() is not None or set(package.namelist()) != set(contents) or any(
                package.read(name) != data for name, data in contents.items()):
            raise RuntimeError("Archive verification failed.")
    digest = sha(archive.read_bytes())
    (output / (package_name + ".sha256")).write_text(f"{digest}  {package_name}\n", encoding="ascii", newline="\n")
    print(json.dumps({"name": package_name, **identity, "members": len(contents),
                      "bytes": archive.stat().st_size, "sha256": digest, "frontendPackages": len(marker["inventory"]),
                      "runtimeModules": len(closure), "sensitiveCounts": sensitive_counts}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Dedicated output directory outside the source tree.")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.is_relative_to(ROOT):
        parser.error("Select an output directory outside the source tree.")
    build(output)
