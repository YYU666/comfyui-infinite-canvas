"""Audit tracked public files and optionally their local release artifacts."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from zipfile import ZipFile

from build_portable_package import assert_portable_dist_path
from build_update_package import ROOT, assert_public_path, tracked_files
from release_candidate import assert_versions

PRIVATE = re.compile(rb"(?i)(?:refmuse[-_]pro|refmuse-02[0-9]-|private-origin)[/\\.\s\"']")
WEIGHTS = {".safetensors", ".ckpt", ".gguf", ".pt", ".pth", ".bin", ".onnx", ".tflite", ".weights", ".npz"}
CREDENTIALS = re.compile(
    rb"(?<![a-zA-Z0-9_-])(?:sk-(?:proj-|ant-api[0-9]+-)?[A-Za-z0-9_-]{26,}|"
    rb"AIza[A-Za-z0-9_-]{35}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    rb"(?:gh[pousr]_|github_pat_|hf_)[A-Za-z0-9_]{30,}|xox[baprs]-[A-Za-z0-9-]{20,}|"
    rb"(?:pypi-AgEI|ya29\.)[A-Za-z0-9_-]{30,}|"
    rb"-----BEGIN (?:RSA |OPENSSH |EC |ENCRYPTED )?PRIVATE KEY-----)"
)


def machine_roots():
    paths = {str(ROOT), str(Path.home()), str(Path(temp)) if (temp := os.environ.get("TEMP")) else ""}
    spellings = (path.replace("\\", "/").lower() for path in paths if len(path) > 5)
    return tuple(re.compile(re.escape(path.encode()) + rb"(?=$|[/\s\"'\x00])") for path in sorted(set(spellings)))


def checked_entries(paths, opener, machine_paths, *, portable=False):
    counts = dict(files=0, private_paths=0, machine_paths=0, credentials=0, weights=0)
    for name in paths:
        counts["files"] += 1
        try:
            if portable and name.startswith("dist/"):
                assert_portable_dist_path(name)
            else:
                assert_public_path(name)
        except RuntimeError:
            counts["private_paths"] += 1
            continue
        if Path(name).suffix.lower() in WEIGHTS:
            counts["weights"] += 1
            continue
        payload = opener(name)
        if payload is None:
            counts["private_paths"] += 1
            continue
        counts["private_paths"] += bool(PRIVATE.search(name.encode()) or PRIVATE.search(payload))
        normalized = payload.replace(b"\\\\", b"\\").replace(b"\\", b"/").lower()
        counts["machine_paths"] += any(path.search(normalized) for path in machine_paths)
        counts["credentials"] += len(CREDENTIALS.findall(payload))
    return counts


def regular_bytes(root, name):
    path = root / name
    if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root.resolve()):
        return path.read_bytes()
    return None


def report(name, counts):
    print(f"{name} " + " ".join(f"{key}={value}" for key, value in counts.items()))
    return any(value for key, value in counts.items() if key != "files")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-ruff", action="store_true")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--dist", type=Path)
    parser.add_argument("--packages", type=Path)
    args = parser.parse_args()

    paths = tracked_files()
    machine_paths = machine_roots()
    failed = report("source", checked_entries(paths, lambda name: regular_bytes(ROOT, name), machine_paths))
    version = "v" + json.loads((ROOT / "package.json").read_bytes())["version"]
    assert_versions(version)
    if args.dist:
        root = args.dist.resolve()
        build = sorted(f"dist/{path.relative_to(root).as_posix()}" for path in root.rglob("*") if path.is_file() or path.is_symlink())
        if "dist/index.html" not in build:
            parser.error("dist/index.html is missing")
        failed |= report("dist", checked_entries(build, lambda name: regular_bytes(root, name.removeprefix("dist/")),
                                                 machine_paths, portable=True))
    if args.packages:
        for kind in ("update", "portable"):
            with ZipFile(args.packages / f"refmuse-{kind}-{version}.zip") as archive:
                failed |= report(kind, checked_entries(archive.namelist(), archive.read, machine_paths, portable=kind == "portable"))
    if args.with_ruff:
        if failed:
            return 1
        python = [path for path in paths if path.endswith(".py")]
        cmd = ["ruff", "check", "--isolated", "--output-format", "json", "--select", "E9,F63,F7,F82"]
        if args.no_cache:
            cmd.append("--no-cache")
        result = subprocess.run([*cmd, *python], cwd=ROOT, capture_output=True, check=False)
        findings = len(json.loads(result.stdout)) if result.returncode in (0, 1) else "unavailable"
        print(f"ruff files={len(python)} findings={findings} exit={result.returncode}")
        failed |= result.returncode != 0
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
