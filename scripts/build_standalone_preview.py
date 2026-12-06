"""Build the standalone test distribution from the clean candidate tree and its UI."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.1.1"
BASE = "e67a9a96d07db4f2fea144568b1b70c2172d8d4a"
PACKAGE = "Refmuse-0.1.1-standalone-preview-windows.zip"
INTEGRATION_VERSION = "0.1.0"
INTEGRATION_BASE = "83140f65aea951d75faecde9204a1e592b5f32e7"
INTEGRATION_PACKAGE = "Refmuse-0.1.0-T04-review-only-windows.zip"
NODE_CANDIDATE_VERSION = "0.1.0"
NODE_CANDIDATE_BASE = "99667dcfb17fe453937c448bb17a993c658661f3"
NODE_CANDIDATE_PACKAGE = "Refmuse-0.1.0-T04B-review-only-windows.zip"
KREA_CANDIDATE_BASE = "5ff9c6dd1cf6b8ad3ec9b30a0a5801616169ae16"
KREA_CANDIDATE_PACKAGE = "Refmuse-0.1.1-T07-review-only-windows.zip"
SEEDVR2_CANDIDATE_BASE = "ed648afdb39330985fcc889bee1cf3eb67a211fe"
SEEDVR2_CANDIDATE_PACKAGE = "Refmuse-0.1.1-T08-review-only-windows.zip"
WORKER_BRIDGE = frozenset({
    "attrs", "jsonschema", "jsonschema-specifications", "referencing", "rpds-py", "typing-extensions",
})
RUNTIME = {
    "standalone_preview.py", "video_workbench_launcher.py",
    "image_benchmark_capture.py",
    "native_h3_video_worker.py", "native_h3_worker.py", "native3d_pixal_worker.py", "native_seedvr2_queue_worker.py",
}
EXCLUDED_ENTRYPOINTS = {
    "install.bat", "install.py", "workbench_start.py", "stop.py",
    "workbench_update_helper.py", "agent_cli.py", "agent_mcp.py",
}
DOCS = {"README.md", "LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md", "RELEASE.md", "docs/PIXAL3D_PREVIEW.md"}
DATA = {"native_h3_video_recipe.json", "pcg/registry.json", "pcg/viewport-tools.json", "models/manifest.json", "requirements.lock", "start-preview.cmd"}
SENSITIVE = re.compile(
    rb"(?:[A-Z]:[/\\]+Users[/\\]+(?!Public[/\\])|/home/[^/\s]+/|"
    rb"gh[pousr]_[A-Za-z0-9]{24,}|github_pat_[A-Za-z0-9_]{35,}|"
    rb"-----BEGIN (?:OPENSSH |RSA |EC )?PRIVATE KEY-----|sk-[A-Za-z0-9_-]{32,}|"
    rb"(?:[A-Z]:[/\\]+H3_Workbench|\.gemini[/\\]antigravity|\.codex[/\\]+worktrees))",
    re.I,
)


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def runtime_sources(tracked):
    pending = sorted(RUNTIME)
    selected = set()
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        selected.add(name)
        source = git("show", "HEAD:" + name)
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
    for name, content in members.items():
        parts = name.casefold().split("/")
        if name in EXCLUDED_ENTRYPOINTS or any(x in parts for x in ("comfy-nodes", "node_modules", "fixtures", "test-fixtures", "verification", "runtime")):
            raise RuntimeError("Excluded distribution member: " + name)
        if name.endswith((".exe", ".dll", ".pyd", ".so", ".lib", ".dylib", ".whl", ".safetensors", ".gguf", ".bin", ".pt", ".pth", ".ckpt", ".onnx", ".mp4", ".png", ".log", ".map")):
            raise RuntimeError("Excluded binary or private media member: " + name)
        if SENSITIVE.search(content) and not name.endswith(".ico"):
            raise RuntimeError("Review potential private content in " + name)


def build(output, *, integration_candidate=False, node_candidate=False, krea_candidate=False, seedvr2_candidate=False):
    expected = INTEGRATION_VERSION if integration_candidate else VERSION
    base = INTEGRATION_BASE if integration_candidate else BASE
    package_name = INTEGRATION_PACKAGE if integration_candidate else PACKAGE
    if node_candidate:
        expected, base, package_name = NODE_CANDIDATE_VERSION, NODE_CANDIDATE_BASE, NODE_CANDIDATE_PACKAGE
    if krea_candidate:
        base, package_name = KREA_CANDIDATE_BASE, KREA_CANDIDATE_PACKAGE
    if seedvr2_candidate:
        base, package_name = SEEDVR2_CANDIDATE_BASE, SEEDVR2_CANDIDATE_PACKAGE
    if git("status", "--porcelain=v1"):
        raise RuntimeError("Package only a clean committed candidate.")
    head = git("rev-parse", "HEAD").decode().strip()
    if git("rev-list", "--count", base + "..HEAD").strip() != b"1" or git("rev-parse", "HEAD^").decode().strip() != base:
        raise RuntimeError("Preview must contain exactly one commit atop the selected fixed base.")
    entries = git("ls-tree", "-rz", "--full-tree", "HEAD").split(b"\0")
    tracked = {}
    for entry in filter(None, entries):
        meta, name = entry.split(b"\t", 1)
        tracked[name.decode()] = meta.split()[0]
    files = runtime_sources(tracked) | DOCS | DATA | {name for name in tracked if name.startswith("schema/")}
    if any(tracked.get(name) not in {b"100644", b"100755"} for name in files):
        raise RuntimeError("Missing source, or source outside the tracked regular files.")
    members = {name: git("show", "HEAD:" + name) for name in sorted(files)}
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
    version = json.loads(git("show", "HEAD:package.json"))["version"]
    lock = json.loads(git("show", "HEAD:package-lock.json"))
    app = ast.parse(members["workbench_lifecycle.py"])
    app_version = next(ast.literal_eval(node.value) for node in app.body if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name) and target.id == "APP_VERSION" for target in node.targets))
    if {version, lock["version"], lock["packages"][""]["version"], app_version} != {expected}:
        raise RuntimeError("Mismatched preview versions.")

    dist = ROOT / "dist"
    marker = json.loads((dist / "standalone-preview.json").read_bytes())
    if marker.get("version") != expected or marker.get("commit") != head or not marker.get("inventory"):
        raise RuntimeError("Build the audited standalone UI from this commit.")
    dist_files = {path.relative_to(dist).as_posix(): path for path in dist.rglob("*") if path.is_file()}
    license_files = {name for row in marker["inventory"] for name in row["paths"]}
    if not license_files <= dist_files.keys() or "index.html" not in dist_files:
        raise RuntimeError("Missing browser bundle notices or entry point.")
    for name, path in sorted(dist_files.items()):
        if path.is_symlink() or not (name in {"index.html", "companion.html", "standalone-preview.json", "favicon.ico", "favicon.svg"}
                                     or name.startswith(("assets/", "licenses/"))):
            raise RuntimeError("Unexpected frontend file: " + name)
        members["dist/" + name] = path.read_bytes()

    members["standalone-package.json"] = json_bytes({"version": expected, "base": base, "commit": head})
    verify_members(members)
    manifest = {"version": expected, "base": base, "commit": head,
                "files": [{"path": name, "bytes": len(data), "sha256": sha(data)} for name, data in sorted(members.items())]}
    contents = {**members, "release-files.json": json_bytes(manifest)}
    output.mkdir(parents=True, exist_ok=True)
    archive = output / package_name
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zip_output:
        for name, data in sorted(contents.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            zip_output.writestr(info, data)
    with zipfile.ZipFile(archive) as package:
        if package.testzip() or any(sha(package.read(row["path"])) != row["sha256"] for row in manifest["files"]):
            raise RuntimeError("Archive verification failed.")
    digest = sha(archive.read_bytes())
    (output / (package_name + ".sha256")).write_text(f"{digest}  {package_name}\n", encoding="ascii", newline="\n")
    (output / "release-files.json").write_bytes(contents["release-files.json"])
    print(json.dumps({"name": package_name, "version": expected, "commit": head, "members": len(contents),
                      "bytes": archive.stat().st_size, "sha256": digest, "frontendPackages": len(marker["inventory"])}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / ".release" / "standalone")
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument("--integration-candidate", action="store_true", help="Build the local T04 review archive, not the public release.")
    profile.add_argument("--node-candidate", action="store_true", help="Build the local T04B review archive.")
    profile.add_argument("--krea-candidate", action="store_true", help="Build the local T07 review archive.")
    profile.add_argument("--seedvr2-candidate", action="store_true", help="Build the local T08 review archive.")
    args = parser.parse_args()
    build(args.output, integration_candidate=args.integration_candidate, node_candidate=args.node_candidate,
          krea_candidate=args.krea_candidate, seedvr2_candidate=args.seedvr2_candidate)
