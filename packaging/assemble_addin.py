"""Assemble the Toolpath CAM Kit Fusion add-in.

Fetches (or reuses a cached copy of) the pinned Fusion-Essentials tarball,
verifies its SHA-256, extracts only the files listed in ``upstream.toml`` under
their original hierarchy, checks that list is exactly the import closure of the
kit's registered tools, applies ``fusion-addin/patches/*.patch``, overlays the
Toolpath-owned files, adds the licenses and notices, and writes a build
manifest. ``--dev`` adds the development marker and the
upstream modelling tools the fixture script uses (``[dev_files]``);
``--install`` copies the result into the per-user Fusion AddIns folder.

    uv run --locked python packaging/assemble_addin.py [--dev] [--install]
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType

PROJECT = Path(__file__).resolve().parent.parent
PACKAGING = PROJECT / "packaging"
ADDIN_SOURCE = PROJECT / "fusion-addin" / "ToolpathCAMKit"
PATCHES = PROJECT / "fusion-addin" / "patches"
ADDIN_NAME = "ToolpathCAMKit"
DEV_MARKER = ".camkit-dev"
MANIFEST_NAME = "build-manifest.json"
DOWNLOAD_TIMEOUT_S = 60.0


class AssemblyError(Exception):
    """The add-in could not be assembled; the message says what to fix."""


@dataclass(frozen=True, slots=True)
class Upstream:
    """The pinned upstream source, read from ``upstream.toml``."""

    url: str
    commit: str
    sha256: str
    archive_prefix: str
    roots: tuple[str, ...]
    replaced: tuple[str, ...]
    files: Mapping[str, str]
    """Path -> SHA-256 of every packaged Python file in the import closure."""
    data: Mapping[str, str]
    licenses: Mapping[str, str]
    dev_roots: tuple[str, ...] = ()
    """Roots registered in development builds only."""
    dev_files: Mapping[str, str] = MappingProxyType({})
    """What ``dev_roots`` add to the closure; packaged in development builds only."""

    def all_files(self) -> dict[str, str]:
        return {**self.files, **self.dev_files, **self.data, **self.licenses}


def _table(raw: object, name: str) -> dict[str, str]:
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    ):
        raise AssemblyError(f"upstream.toml: [{name}] must map paths to sha256 strings")
    return {str(k): str(v) for k, v in raw.items()}


def _strings(raw: object, name: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
        raise AssemblyError(f"upstream.toml: {name} must be a list of strings")
    return tuple(str(v) for v in raw)


def _text(raw: Mapping[str, object], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise AssemblyError(f"upstream.toml: [source].{key} must be a non-empty string")
    return value


def load_upstream(path: Path = PACKAGING / "upstream.toml") -> Upstream:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    source = data.get("source")
    closure = data.get("closure")
    if not isinstance(source, dict) or not isinstance(closure, dict):
        raise AssemblyError("upstream.toml needs [source] and [closure] tables")
    return Upstream(
        url=_text(source, "url"),
        commit=_text(source, "commit"),
        sha256=_text(source, "sha256"),
        archive_prefix=_text(source, "archive_prefix"),
        roots=_strings(closure.get("roots"), "closure.roots"),
        replaced=_strings(closure.get("replaced"), "closure.replaced"),
        files=_table(data.get("files"), "files"),
        data=_table(data.get("data"), "data"),
        licenses=_table(data.get("licenses"), "licenses"),
        dev_roots=_strings(closure.get("dev_roots", []), "closure.dev_roots"),
        dev_files=_table(data.get("dev_files", {}), "dev_files"),
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# -- import closure -------------------------------------------------------------


def _module_file(files: Mapping[str, bytes], parts: Sequence[str]) -> str | None:
    base = "/".join(parts)
    for candidate in (f"{base}/__init__.py", f"{base}.py"):
        if candidate in files:
            return candidate
    return None


def _package_inits(files: Mapping[str, bytes], path: str) -> list[str]:
    parts = PurePosixPath(path).parts[:-1]
    found = []
    for depth in range(1, len(parts) + 1):
        init = "/".join((*parts[:depth], "__init__.py"))
        if init in files:
            found.append(init)
    return found


def import_closure(
    files: Mapping[str, bytes], roots: Iterable[str], replaced: Iterable[str] = ()
) -> set[str]:
    """Every file reached from ``roots`` by relative imports (including imports
    inside functions) plus the package ``__init__`` files on each path.

    ``replaced`` files (Toolpath-owned replacements) are not walked or returned.
    A relative import that resolves to nothing raises ``AssemblyError``.
    """
    skip = set(replaced)
    seen: set[str] = set()
    todo = list(roots)
    while todo:
        path = todo.pop()
        if path in seen or path in skip:
            continue
        if path not in files:
            raise AssemblyError(f"closure root or import target missing: {path}")
        seen.add(path)
        todo.extend(_package_inits(files, path))
        package = list(PurePosixPath(path).parts[:-1])
        tree = ast.parse(files[path], filename=path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level == 0:
                continue
            if node.level - 1 > len(package):
                raise AssemblyError(
                    f"{path}: relative import climbs above the add-in root"
                )
            base = package[: len(package) - (node.level - 1)]
            parts = base + (node.module.split(".") if node.module else [])
            target = _module_file(files, parts)
            is_namespace = any(f.startswith("/".join(parts) + "/") for f in files)
            if target is not None:
                todo.append(target)
            elif node.module and not is_namespace:
                raise AssemblyError(
                    f"{path}: cannot resolve 'from {'.' * node.level}{node.module}'"
                )
            for alias in node.names:
                sub = _module_file(files, [*parts, alias.name])
                if sub is not None:
                    todo.append(sub)
    return seen


# -- tarball --------------------------------------------------------------------


def fetch_tarball(upstream: Upstream, cache_dir: Path) -> Path:
    """The cached tarball for the pinned commit, downloading it once."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"fusion-essentials-{upstream.commit}.tar.gz"
    if target.is_file():
        return target
    request = urllib.request.Request(
        upstream.url, headers={"User-Agent": "camkit-assemble"}
    )
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as response:
        body = response.read()
    partial = target.with_suffix(".part")
    partial.write_bytes(body)
    partial.replace(target)
    return target


def read_members(
    tarball: Path, prefix: str, wanted: Iterable[str] | None
) -> dict[str, bytes]:
    """Regular files under ``prefix/`` keyed by their path inside the tree."""
    want = None if wanted is None else set(wanted)
    out: dict[str, bytes] = {}
    with tarfile.open(tarball, "r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            name = PurePosixPath(member.name)
            if not name.parts or name.parts[0] != prefix:
                continue
            relative = PurePosixPath(*name.parts[1:])
            if relative.is_absolute() or ".." in relative.parts:
                raise AssemblyError(f"unsafe path in archive: {member.name}")
            key = relative.as_posix()
            if want is not None and key not in want:
                continue
            stream = archive.extractfile(member)
            if stream is None:
                raise AssemblyError(f"cannot read {member.name} from the archive")
            out[key] = stream.read()
    return out


def verify_tarball(upstream: Upstream, tarball: Path) -> dict[str, bytes]:
    """Check the archive digest and every listed file; return the listed files."""
    listed = upstream.all_files()
    digest = sha256_file(tarball)
    try:
        members = read_members(tarball, upstream.archive_prefix, listed)
    except (tarfile.TarError, OSError) as e:
        raise AssemblyError(f"{tarball} is not a readable tar.gz archive ({e})") from e
    missing = sorted(set(listed) - set(members))
    changed = sorted(
        p for p, h in listed.items() if p in members and sha256_bytes(members[p]) != h
    )
    if digest != upstream.sha256:
        if not missing and not changed:
            raise AssemblyError(
                f"Archive digest {digest} does not match the pinned {upstream.sha256}, "
                f"but all {len(listed)} packaged files match the pinned tree at "
                f"{upstream.commit}. The host likely regenerated the archive: review it, "
                "then update [source].sha256 in packaging/upstream.toml."
            )
        raise AssemblyError(
            f"Archive digest {digest} does not match the pinned {upstream.sha256}, and its "
            f"content differs from the pinned tree: missing {missing}, changed {changed}. "
            f"Delete {tarball} and refetch, or investigate the source."
        )
    if missing or changed:
        raise AssemblyError(
            f"Pinned archive content mismatch: missing {missing}, changed {changed}"
        )
    return members


def verify_closure(upstream: Upstream, members: Mapping[str, bytes]) -> None:
    closure = import_closure(members, upstream.roots, upstream.replaced)
    listed = set(upstream.files)
    if closure != listed:
        raise AssemblyError(
            "upstream.toml [files] is not the import closure of the registered tools: "
            f"unlisted {sorted(closure - listed)}, not imported {sorted(listed - closure)}"
        )
    dev = (
        import_closure(
            members, (*upstream.roots, *upstream.dev_roots), upstream.replaced
        )
        - closure
    )
    dev_listed = set(upstream.dev_files)
    if dev != dev_listed:
        raise AssemblyError(
            "upstream.toml [dev_files] is not what [closure].dev_roots add to the "
            f"release closure: unlisted {sorted(dev - dev_listed)}, not imported "
            f"{sorted(dev_listed - dev)}"
        )


# -- assembly -------------------------------------------------------------------


def _write(root: Path, relative: str, data: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def toolpath_files(source: Path = ADDIN_SOURCE) -> dict[str, bytes]:
    """Toolpath-owned add-in files (no caches, no dev marker in the source)."""
    out: dict[str, bytes] = {}
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source).as_posix()
        if path.is_dir() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if path.name == DEV_MARKER:
            raise AssemblyError(f"{path} must not exist in the source tree; use --dev")
        out[relative] = path.read_bytes()
    return out


def apply_patches(root: Path, patches: Sequence[Path]) -> None:
    for patch in patches:
        result = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-p1", str(patch)],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise AssemblyError(
                f"patch {patch.name} did not apply: {result.stderr.strip()}"
            )


def notices(upstream: Upstream, original: bytes) -> bytes:
    header = (
        "# Third-party notices\n\n"
        "The Toolpath CAM Kit add-in redistributes unmodified files from "
        "Fusion-Essentials, used under the MIT license (LICENSE-MIT; Apache-2.0 is "
        "offered as an alternative, see LICENSE-APACHE).\n\n"
        f"- Source: {upstream.url}\n"
        f"- Commit: {upstream.commit}\n"
        f"- Archive SHA-256: {upstream.sha256}\n\n"
        "The chat panel's fonts, Open Sans and Nunito, are used under the SIL Open "
        "Font License 1.1; their licenses are camkit_host/chat/palette/fonts/"
        "OpenSans-OFL.txt and Nunito-OFL.txt.\n\n"
        "The upstream project's own third-party notices follow.\n\n---\n\n"
    )
    return header.encode("utf-8") + original


def assemble(
    upstream: Upstream,
    tarball: Path,
    out_dir: Path,
    *,
    dev: bool,
    source: Path = ADDIN_SOURCE,
    patches: Sequence[Path] = (),
) -> Path:
    """Build ``out_dir/ToolpathCAMKit`` and return its path."""
    members = verify_tarball(upstream, tarball)
    verify_closure(upstream, members)
    out_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{ADDIN_NAME}.", dir=out_dir))
    try:
        root = staging / ADDIN_NAME
        origins: dict[str, str] = {}
        packaged = (*upstream.files, *(upstream.dev_files if dev else ()))
        for relative in (*packaged, *upstream.data):
            _write(root, relative, members[relative])
            origins[relative] = "upstream"
        apply_patches(root, patches)
        for relative, data in toolpath_files(source).items():
            _write(root, relative, data)
            origins[relative] = "toolpath"
        for name in ("LICENSE-MIT", "LICENSE-APACHE"):
            _write(root, name, members[name])
            origins[name] = "upstream"
        _write(
            root,
            "THIRD_PARTY_NOTICES.md",
            notices(upstream, members["THIRD_PARTY_NOTICES.md"]),
        )
        origins["THIRD_PARTY_NOTICES.md"] = "generated"
        if dev:
            _write(
                root,
                DEV_MARKER,
                b"development build: registers the fixture modelling tools\n",
            )
            origins[DEV_MARKER] = "generated"
        manifest = {
            "addin": ADDIN_NAME,
            "dev": dev,
            "upstream": {
                "url": upstream.url,
                "commit": upstream.commit,
                "sha256": upstream.sha256,
            },
            "patches": [p.name for p in patches],
            "files": [
                {"path": rel, "origin": origins[rel], "sha256": sha256_file(root / rel)}
                for rel in sorted(origins)
            ],
        }
        _write(
            root, MANIFEST_NAME, json.dumps(manifest, indent=2).encode("utf-8") + b"\n"
        )
        final = out_dir / ADDIN_NAME
        if final.exists():
            shutil.rmtree(final)
        root.replace(final)
        return final
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# -- install --------------------------------------------------------------------


def addins_dir(
    platform: str = sys.platform, environ: Mapping[str, str] = os.environ
) -> Path:
    """The per-user Fusion AddIns folder (current name preferred, legacy otherwise)."""
    if platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Autodesk"
    elif platform == "win32":
        appdata = environ.get("APPDATA")
        if not appdata:
            raise AssemblyError("APPDATA is not set; pass --addins-dir")
        base = Path(appdata) / "Autodesk"
    else:
        raise AssemblyError(f"Fusion does not run on {platform}; pass --addins-dir")
    candidates = [
        base / name / "API" / "AddIns"
        for name in ("Autodesk Fusion", "Autodesk Fusion 360")
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise AssemblyError(
        "No Fusion AddIns folder found (looked for "
        + ", ".join(str(c) for c in candidates)
        + "). Start Fusion once, or pass --addins-dir."
    )


def install(built: Path, target_dir: Path) -> Path:
    """Replace only ``target_dir/ToolpathCAMKit`` with the built add-in."""
    if not target_dir.is_dir():
        raise AssemblyError(f"{target_dir} is not a folder")
    final = target_dir / ADDIN_NAME
    incoming = target_dir / f".{ADDIN_NAME}.incoming"
    previous = target_dir / f".{ADDIN_NAME}.previous"
    for leftover in (incoming, previous):
        if leftover.exists():
            shutil.rmtree(leftover)
    shutil.copytree(built, incoming)
    if final.exists():
        final.replace(previous)
    incoming.replace(final)
    if previous.exists():
        shutil.rmtree(previous)
    return final


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0] if __doc__ else None
    )
    parser.add_argument(
        "--dev",
        action="store_true",
        help="add the development marker and the fixture modelling tools",
    )
    parser.add_argument(
        "--install", action="store_true", help="install into the Fusion AddIns folder"
    )
    parser.add_argument(
        "--tarball", type=Path, help="use this upstream tarball instead of fetching"
    )
    parser.add_argument("--cache-dir", type=Path, default=PROJECT / "build" / "cache")
    parser.add_argument("--out", type=Path, default=PROJECT / "build" / "addin")
    parser.add_argument(
        "--addins-dir", type=Path, help="install here instead of the detected folder"
    )
    args = parser.parse_args(argv)
    try:
        upstream = load_upstream()
        tarball = args.tarball or fetch_tarball(upstream, args.cache_dir)
        built = assemble(
            upstream,
            tarball,
            args.out,
            dev=args.dev,
            patches=sorted(PATCHES.glob("*.patch")),
        )
        print(f"built {built}")
        if args.install:
            installed = install(built, args.addins_dir or addins_dir())
            print(f"installed {installed}")
    except (AssemblyError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
