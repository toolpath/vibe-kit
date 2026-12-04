"""Build the Toolpath Chat add-in for someone without a checkout: `<out>/Toolpath/`, the add-in with
the kit its agents run in `kit/` beside it (where `chat_core.discover` looks), and
`<out>/Toolpath-<version>.zip` holding that one folder.

    python3 packaging/build_addin.py [--out DIR] [--version X]

Python 3.9+, standard library only. The build deletes and remakes its own output folder only: an
`--out` that is not empty and has no `MARKER` from an earlier build is refused.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDIN = os.path.join("addin", "Toolpath")
# What the add-in's agents need of the kit at run time; tests, docs and developer tools stay out.
KIT_ITEMS = (".claude-plugin", "skills", "engine", "tp_import", "verify", "loader.py", "fusion_run.py",
             "fusion_transport.py", "fusion_mcp.py", "kit_facts.py", "verify_report.py", "requirements.txt",
             "CHANGELOG.md")
SKIPPED = {"__pycache__", ".DS_Store", "tests", "fusion_tests", "devtools", "docs", "addin", ".git"}
MARKER = ".toolpath-addin-build"


class Refused(Exception):
    pass


def skipped(name: str) -> bool:
    """Whether a file or folder called `name` stays out of the build."""
    return name in SKIPPED or name.endswith(".pyc")


def version_string(manifest_version: str, sha: str | None) -> str:
    """`0.1.0+abc1234`, or the manifest's version alone without git."""
    return f"{manifest_version}+{sha}" if sha else manifest_version


def copy_list(repo: str) -> list[tuple[str, str]]:
    """Every file of the build as (source path, path inside `Toolpath/`), sorted by the latter: the
    add-in's own files, then the kit's under `kit/`."""
    roots = [(os.path.join(repo, ADDIN), "")] + [(os.path.join(repo, item), f"kit/{item}") for item in KIT_ITEMS]
    found = []
    for source, dest in roots:
        if os.path.isfile(source):
            found.append((source, dest))
            continue
        for folder, dirs, files in os.walk(source):
            dirs[:] = [d for d in dirs if not skipped(d)]
            rel = os.path.relpath(folder, source).replace(os.sep, "/")
            for name in files:
                if not skipped(name):
                    found.append((os.path.join(folder, name), "/".join(p for p in (dest, rel, name) if p and p != ".")))
    return sorted(found, key=lambda pair: pair[1])


def check_out(out: str, repo: str) -> None:
    """Refuse an output folder the build may not delete: one with files and no `MARKER`, or one
    inside what it copies."""
    out = os.path.realpath(out)
    sources = [os.path.realpath(os.path.join(repo, p)) for p in (ADDIN, *KIT_ITEMS)]
    if any(out == s or out.startswith(s + os.sep) for s in sources):
        raise Refused(f"{out} is inside what the build copies; choose another --out.")
    if os.path.exists(out) and not os.path.isdir(out):
        raise Refused(f"{out} is a file, not a folder.")
    if os.path.isdir(out) and os.listdir(out) and not os.path.isfile(os.path.join(out, MARKER)):
        raise Refused(f"{out} is not empty and is not an earlier build; choose an empty or new folder.")


def git_sha(repo: str) -> str | None:
    try:
        result = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=repo, capture_output=True, text=True)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def manifest_version(repo: str) -> str:
    with open(os.path.join(repo, ADDIN, "Toolpath.manifest"), encoding="utf-8") as f:
        return json.load(f)["version"]


def is_kit(addin_dir: str) -> bool:
    """`chat_core.is_kit` of the built add-in's own `kit/`, from the built `chat_core`, leaving no
    `__pycache__` in the built folder."""
    sys.path.insert(0, addin_dir)
    bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec = importlib.util.spec_from_file_location("_built_chat_core", os.path.join(addin_dir, "chat_core.py"))
        module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)  # dataclasses look it up
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
        sys.path.remove(addin_dir)
        sys.dont_write_bytecode = bytecode
    return module.is_kit(os.path.join(addin_dir, "kit"))


def build(out: str, version: str, repo: str = REPO) -> str:
    """The build into `out`, and the zip's path."""
    if not version or any(c in version for c in "/\\:") or version.startswith("."):
        raise Refused(f"{version!r} cannot be part of a file name.")
    check_out(out, repo)
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    open(os.path.join(out, MARKER), "w").close()
    addin = os.path.join(out, "Toolpath")
    files = copy_list(repo)
    for source, dest in files:
        target = os.path.join(addin, *dest.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(source, target)
    with open(os.path.join(addin, "VERSION"), "w", encoding="utf-8") as f:
        f.write(version + "\n")
    names = sorted([dest for _, dest in files] + ["VERSION"])
    archive = os.path.join(out, f"Toolpath-{version}.zip")
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in names:
            zf.write(os.path.join(addin, *name.split("/")), f"Toolpath/{name}")
    if not is_kit(addin):
        raise Refused(f"The built {addin}/kit is not a kit the add-in can use.")
    return archive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Toolpath Chat add-in folder and its zip.")
    parser.add_argument("--out", default=os.path.join(REPO, "build"), help="output folder (default: build/)")
    parser.add_argument("--version", help="default: the manifest's version, +<git sha> where git is available")
    args = parser.parse_args(argv)
    version = args.version or version_string(manifest_version(REPO), git_sha(REPO))
    try:
        archive = build(args.out, version)
    except Refused as e:
        print(f"build_addin: {e}", file=sys.stderr)
        return 1
    with zipfile.ZipFile(archive) as zf:
        count = len(zf.namelist())
    print(f"{archive}\n{os.path.getsize(archive)} bytes, {count} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
