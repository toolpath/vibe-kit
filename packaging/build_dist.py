"""Build the customer download for one platform.

The ZIP holds the double-click setup launcher, the official uv binary, the
locked project's lock inputs, skills and job template (git-tracked files only),
the kit wheel built once from the tracked source (its sha256 is in
``bundle.json``), the assembled Fusion add-in and the license files. Run from a clean checkout; a ``cam-kit-v<version>`` tag on
HEAD must match the project version.

    uv run --locked python packaging/build_dist.py --platform macos-arm64 \\
        --addin build/addin/ToolpathCAMKit --out dist

``--folder`` instead of ``--platform`` writes ``dist/ToolpathCAMKit``, the
add-in folder a user points Fusion at, with the wheel, the project and
``bundle.json`` in its ``kit/`` folder and no uv binary (the add-in downloads
the pinned one on first start), plus a ZIP of that folder.

``--tree`` writes ``dist/vibe-kit``, the Claude Code plugin (also usable as a
local marketplace), with that add-in folder inside as ``ToolpathCAMKit/``, and
``dist/vibe-kit-<version>.zip``, the release asset both installs start from.

Checks before anything is written: pyproject, ``camkit.__version__`` and the
add-in manifest agree; every locked artifact has a hash and the lock is current
(``uv lock --check``); the uv archive matches both its published ``.sha256`` and
the digest in ``uv-release.toml``.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
PACKAGING = PROJECT / "packaging"
ADDIN_NAME = "ToolpathCAMKit"
ADDIN_ID = "5349e248-1896-5602-9d12-d0b135d87be8"
DEV_MARKER = ".camkit-dev"
BUILD_MANIFEST = "build-manifest.json"
PROJECT_PATHS = (
    "pyproject.toml",
    "uv.lock",
    ".python-version",
    "README.md",
    "src",
    "skills",
    "job-template",
)
"""What the wheel is built from. Tests, dev fixtures, CI and docs never ship."""
SHIPPED_PATHS = tuple(p for p in PROJECT_PATHS if p != "src")
"""The project folder in the ZIP: what setup installs from (``uv sync`` reads only
the lock inputs) and the skills and job template. The source is in the wheel."""
REQUIRED_FILES = ("pyproject.toml", "uv.lock", ".python-version", "README.md")
ADDIN_NOTICES = ("LICENSE-MIT", "LICENSE-APACHE", "THIRD_PARTY_NOTICES.md")
LAUNCHERS = {
    "macos-arm64": "Set up Toolpath CAM Kit.command",
    "windows-x64": "Set up Toolpath CAM Kit.cmd",
}
DOWNLOAD_TIMEOUT_S = 120.0

type Fetch = Callable[[str], bytes]
type WheelBuilder = Callable[[Path, Path, int], Path]
"""``(project copy, output folder, SOURCE_DATE_EPOCH) -> built wheel``."""


class BuildError(Exception):
    """The download could not be built; the message says what to fix."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- uv pin ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UvPlatform:
    archive: str
    sha256: str
    binary: str
    """Path of the uv executable inside the archive."""


@dataclass(frozen=True, slots=True)
class UvLicense:
    url: str
    sha256: str


@dataclass(frozen=True, slots=True)
class UvPin:
    version: str
    base_url: str
    platforms: Mapping[str, UvPlatform]
    licenses: Mapping[str, UvLicense]


def _str(table: Mapping[str, object], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value:
        raise BuildError(f"{where}: {key} must be a non-empty string")
    return value


def _tables(
    table: Mapping[str, object], key: str, where: str
) -> dict[str, dict[str, object]]:
    raw = table.get(key)
    if not isinstance(raw, dict):
        raise BuildError(f"{where}: [{key}] is missing")
    out: dict[str, dict[str, object]] = {}
    for name, value in raw.items():
        if not isinstance(value, dict):
            raise BuildError(f"{where}: [{key}.{name}] must be a table")
        out[str(name)] = {str(k): v for k, v in value.items()}
    return out


def load_uv_pin(path: Path = PACKAGING / "uv-release.toml") -> UvPin:
    raw = tomllib.loads(path.read_text("utf-8"))
    where = path.name
    platforms = {
        name: UvPlatform(
            _str(t, "archive", where),
            _str(t, "sha256", where),
            _str(t, "binary", where),
        )
        for name, t in _tables(raw, "platforms", where).items()
    }
    licenses = {
        name: UvLicense(_str(t, "url", where), _str(t, "sha256", where))
        for name, t in _tables(raw, "licenses", where).items()
    }
    return UvPin(
        _str(raw, "version", where), _str(raw, "base_url", where), platforms, licenses
    )


def http_fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT_S) as response:
        data: bytes = response.read()
    return data


def fetch_verified(url: str, sha256: str, cache_dir: Path, fetch: Fetch) -> bytes:
    """``url``'s content, from the cache when its digest still matches."""
    cached = cache_dir / url.rsplit("/", 1)[-1]
    if cached.is_file():
        data = cached.read_bytes()
        if sha256_hex(data) == sha256:
            return data
    data = fetch(url)
    if sha256_hex(data) != sha256:
        raise BuildError(
            f"{url}: SHA-256 {sha256_hex(data)} is not the pinned {sha256}"
        )
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(data)
    return data


def fetch_uv(
    pin: UvPin, platform: str, cache_dir: Path, fetch: Fetch
) -> tuple[bytes, dict[str, bytes]]:
    """The verified uv executable for ``platform`` and uv's license files."""
    target = pin.platforms.get(platform)
    if target is None:
        raise BuildError(f"uv-release.toml has no [platforms.{platform}]")
    url = f"{pin.base_url}/{target.archive}"
    published = fetch(f"{url}.sha256").decode("ascii", "replace").split()
    if not published or published[0].lower() != target.sha256:
        raise BuildError(
            f"{url}.sha256 publishes {published[:1]}, not the pinned {target.sha256}"
        )
    archive = fetch_verified(url, target.sha256, cache_dir / f"uv-{pin.version}", fetch)
    binary = _extract(archive, target)
    licenses = {
        name: fetch_verified(
            lic.url, lic.sha256, cache_dir / f"uv-{pin.version}", fetch
        )
        for name, lic in pin.licenses.items()
    }
    return binary, licenses


def _extract(archive: bytes, target: UvPlatform) -> bytes:
    if target.archive.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            return z.read(target.binary)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as t:
        member = t.extractfile(target.binary)
        if member is None:
            raise BuildError(f"{target.archive} has no {target.binary}")
        return member.read()


# -- project checks ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Source:
    """The checkout the download is built from."""

    sha: str
    tag: str | None
    dirty: bool
    commit_time: int
    files: tuple[str, ...]
    """Project-relative POSIX paths to ship."""


def _git(project: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(project), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise BuildError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


def git_source(project: Path, *, allow_dirty: bool) -> Source:
    sha = _git(project, "rev-parse", "HEAD").strip()
    commit_time = int(_git(project, "log", "-1", "--format=%ct").strip())
    changes = _git(project, "status", "--porcelain", "--untracked-files=all", "--", ".")
    dirty = bool(changes.strip())
    if dirty and not allow_dirty:
        raise BuildError(
            "the checkout has uncommitted or untracked files; commit them, or pass "
            "--allow-dirty for a development build"
        )
    listing = ["ls-files", "-z", "--cached"]
    if allow_dirty:
        listing += ["--others", "--exclude-standard"]
    names = _git(project, *listing, "--", *PROJECT_PATHS).split("\0")
    files = tuple(sorted({n for n in names if n and (project / n).is_file()}))
    tags = _git(project, "tag", "--points-at", "HEAD", "--list", "cam-kit-v*").split()
    return Source(sha, tags[0] if tags else None, dirty, commit_time, files)


def project_version(project: Path) -> str:
    raw = tomllib.loads((project / "pyproject.toml").read_text("utf-8"))
    table = raw.get("project")
    version = table.get("version") if isinstance(table, dict) else None
    if not isinstance(version, str):
        raise BuildError("pyproject.toml has no [project] version")
    return version


def _string_constant(path: Path, name: str) -> str:
    for node in ast.parse(path.read_text("utf-8")).body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            return node.value.value
    raise BuildError(f"{path} has no {name} string")


def package_version(project: Path) -> str:
    return _string_constant(project / "src" / "camkit" / "__init__.py", "__version__")


def addin_host_version(addin: Path) -> str:
    """The version the running add-in reports in its handshake."""
    path = addin / "camkit_host" / "constants.py"
    if not path.is_file():
        raise BuildError(f"{addin} has no camkit_host/constants.py")
    return _string_constant(path, "ADDIN_VERSION")


def addin_version(addin: Path) -> str:
    path = addin / f"{ADDIN_NAME}.manifest"
    if addin.name != ADDIN_NAME or not path.is_file():
        raise BuildError(f"{addin} is not an assembled {ADDIN_NAME} add-in")
    if not (addin / f"{ADDIN_NAME}.py").is_file():
        raise BuildError(f"{addin} has no {ADDIN_NAME}.py")
    manifest = json.loads(path.read_bytes().decode("utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("id") != ADDIN_ID:
        raise BuildError(f"{path} does not carry the kit's add-in id {ADDIN_ID}")
    version = manifest.get("version")
    if not isinstance(version, str):
        raise BuildError(f"{path} has no version")
    return version


def addin_upstream(addin: Path) -> dict[str, str]:
    """The upstream source the add-in was assembled from (its build manifest)."""
    path = addin / BUILD_MANIFEST
    try:
        upstream = json.loads(path.read_bytes())["upstream"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise BuildError(f"{path} has no upstream record: {e}") from e
    keys = ("url", "commit", "sha256")
    if not isinstance(upstream, dict) or not all(
        isinstance(upstream.get(k), str) and upstream[k] for k in keys
    ):
        raise BuildError(f"{path}: upstream needs {', '.join(keys)}")
    return {k: str(upstream[k]) for k in keys}


def check_lock_hashes(lock: Path, project_name: str) -> int:
    """Every locked wheel and sdist carries a SHA-256. Returns how many."""
    raw = tomllib.loads(lock.read_text("utf-8"))
    packages = raw.get("package")
    if not isinstance(packages, list):
        raise BuildError(f"{lock} has no packages")
    count = 0
    for pkg in packages:
        if not isinstance(pkg, dict):
            raise BuildError(f"{lock}: malformed package entry")
        name = pkg.get("name")
        source = pkg.get("source")
        if not isinstance(source, dict):
            raise BuildError(f"{lock}: {name} has no source")
        if "registry" not in source and "url" not in source:
            if name == project_name:
                continue
            raise BuildError(f"{lock}: {name} comes from {source}, which has no hash")
        artifacts = list(pkg.get("wheels", []))
        if "sdist" in pkg:
            artifacts.append(pkg["sdist"])
        if not artifacts:
            raise BuildError(f"{lock}: {name} has no wheels or sdist")
        for artifact in artifacts:
            digest = artifact.get("hash") if isinstance(artifact, dict) else None
            if not isinstance(digest, str) or not digest.startswith("sha256:"):
                raise BuildError(f"{lock}: an artifact of {name} has no sha256 hash")
            count += 1
    return count


def uv_lock_check(project: Path) -> None:
    proc = subprocess.run(
        ["uv", "lock", "--check", "--project", str(project)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise BuildError(f"uv.lock is not current: {proc.stderr.strip()}")


# -- kit wheel --------------------------------------------------------------------


def uv_build_wheel(staged: Path, out_dir: Path, epoch: int) -> Path:
    """Build the kit wheel with the declared backend (hatchling)."""
    proc = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir), str(staged)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "SOURCE_DATE_EPOCH": str(epoch)},
    )
    if proc.returncode != 0:
        raise BuildError(f"uv build failed: {proc.stderr.strip()[-2000:]}")
    wheels = sorted(out_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise BuildError(f"uv build made {len(wheels)} wheels, expected one")
    return wheels[0]


def build_wheel(
    project: Path, source: Source, version: str, builder: WheelBuilder
) -> tuple[str, bytes]:
    """Build the kit wheel once, from a copy of exactly the shipped files.

    Setup installs this wheel, so no build backend is fetched at install time.
    """
    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp) / "project"
        for rel in source.files:
            (staged / rel).parent.mkdir(parents=True, exist_ok=True)
            (staged / rel).write_bytes((project / rel).read_bytes())
        wheel = builder(staged, Path(tmp) / "wheel", source.commit_time)
        if not wheel.name.startswith(f"toolpath_cam_kit-{version}-"):
            raise BuildError(f"built {wheel.name}, expected version {version}")
        with zipfile.ZipFile(wheel) as z:
            if "camkit/__init__.py" not in z.namelist():
                raise BuildError(f"{wheel.name} does not contain the camkit package")
        return wheel.name, wheel.read_bytes()


# -- assembly ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Built:
    zip_path: Path
    sha256: str
    entries: tuple[str, ...]


def _tree(root: Path) -> list[Path]:
    """Files to ship from ``root``: no bytecode or Finder metadata."""
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file()
        and "__pycache__" not in p.parts
        and p.suffix != ".pyc"
        and p.name != ".DS_Store"
    )


def _zip(
    path: Path, entries: Mapping[str, tuple[bytes, int]], commit_time: int
) -> None:
    stamp = max(commit_time, 315532800)  # ZIP dates start in 1980
    g = time.gmtime(stamp)
    date_time = (g.tm_year, g.tm_mon, g.tm_mday, g.tm_hour, g.tm_min, g.tm_sec)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name in sorted(entries):
            data, mode = entries[name]
            info = zipfile.ZipInfo(name, date_time=date_time)
            info.create_system = 3  # Unix, so unzip keeps the modes
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)


@dataclass(frozen=True, slots=True)
class Checked:
    """What every build checks before anything is written."""

    source: Source
    version: str
    python_version: str
    dev_addin: bool
    upstream: dict[str, str]


def check_inputs(
    addin: Path,
    project: Path,
    *,
    allow_dirty: bool,
    lock_check: Callable[[Path], None],
    log: Callable[[str], None],
) -> Checked:
    source = git_source(project, allow_dirty=allow_dirty)
    version = project_version(project)
    versions = {
        "pyproject.toml": version,
        "camkit.__version__": package_version(project),
        f"{ADDIN_NAME}.manifest": addin_version(addin),
        "camkit_host.constants.ADDIN_VERSION": addin_host_version(addin),
    }
    if len(set(versions.values())) != 1:
        raise BuildError(f"versions disagree: {versions}")
    if source.tag is not None and source.tag != f"cam-kit-v{version}":
        raise BuildError(f"HEAD is tagged {source.tag}, but the version is {version}")
    dev_addin = (addin / DEV_MARKER).exists()
    if dev_addin and not allow_dirty:
        raise BuildError(f"{addin} is a development build; assemble it without --dev")
    missing = [n for n in REQUIRED_FILES if n not in source.files]
    missing += [n for n in ADDIN_NOTICES if not (addin / n).is_file()]
    if missing:
        raise BuildError(f"missing from the build: {', '.join(missing)}")
    upstream = addin_upstream(addin)

    hashed = check_lock_hashes(project / "uv.lock", "toolpath-cam-kit")
    lock_check(project)
    log(f"uv.lock: {hashed} locked artifacts, each with a sha256")
    python_version = (project / ".python-version").read_text("utf-8").strip()
    return Checked(source, version, python_version, dev_addin, upstream)


def bundle_json(
    checked: Checked,
    platform: str,
    wheel: tuple[str, str],
    uv: Mapping[str, object],
    licenses: Sequence[str],
) -> dict[str, object]:
    """``bundle.json``: what was built, from what, with every input's digest.
    ``wheel`` is ``(path in the bundle, sha256)``."""
    return {
        "name": "toolpath-cam-kit",
        "version": checked.version,
        "platform": platform,
        "git_sha": checked.source.sha,
        "git_tag": checked.source.tag,
        "dirty": checked.source.dirty,
        "development_addin": checked.dev_addin,
        "python_version": checked.python_version,
        "wheel": {"file": wheel[0], "sha256": wheel[1]},
        "uv": dict(uv),
        "addin_upstream": checked.upstream,
        "licenses": sorted(licenses),
    }


def folder_uv(pin: UvPin) -> dict[str, object]:
    """The uv pin of every platform, for the add-in folder's first start."""
    return {
        "version": pin.version,
        "base_url": pin.base_url,
        "platforms": {
            name: {"archive": t.archive, "sha256": t.sha256, "binary": t.binary}
            for name, t in sorted(pin.platforms.items())
        },
    }


def _json_bytes(value: Mapping[str, object]) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()


def _write_zip(
    zip_path: Path,
    entries: Mapping[str, tuple[bytes, int]],
    commit_time: int,
    log: Callable[[str], None],
) -> str:
    """Write the ZIP and its ``.sha256`` beside it. Returns the digest."""
    out = zip_path.parent
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out, suffix=".zip.tmp", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        _zip(tmp_path, entries, commit_time)
        digest = sha256_hex(tmp_path.read_bytes())
        tmp_path.chmod(0o644)
        tmp_path.replace(zip_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    zip_path.with_name(f"{zip_path.name}.sha256").write_text(
        f"{digest}  {zip_path.name}\n", "utf-8"
    )
    log(f"built {zip_path} ({len(entries)} files) sha256 {digest}")
    return digest


def build(
    platform: str,
    addin: Path,
    out: Path,
    *,
    allow_dirty: bool = False,
    project: Path = PROJECT,
    pin: UvPin | None = None,
    fetch: Fetch = http_fetch,
    cache_dir: Path | None = None,
    lock_check: Callable[[Path], None] = uv_lock_check,
    wheel_builder: WheelBuilder = uv_build_wheel,
    log: Callable[[str], None] = print,
) -> Built:
    if platform not in LAUNCHERS:
        raise BuildError(f"unknown platform {platform!r}; use {', '.join(LAUNCHERS)}")
    pin = pin or load_uv_pin()
    checked = check_inputs(
        addin, project, allow_dirty=allow_dirty, lock_check=lock_check, log=log
    )
    source, version = checked.source, checked.version

    uv_binary, uv_licenses = fetch_uv(
        pin, platform, cache_dir or project / "build" / "cache", fetch
    )
    log(f"uv {pin.version} for {platform}: digest matches the release and the pin")
    wheel_name, wheel = build_wheel(project, source, version, wheel_builder)
    wheel_sha = sha256_hex(wheel)
    log(f"built {wheel_name} sha256 {wheel_sha}")

    windows = platform.startswith("windows")
    top = f"Toolpath CAM Kit {version}"
    entries: dict[str, tuple[bytes, int]] = {}

    def add(rel: str, data: bytes, mode: int = 0o644) -> None:
        entries[f"{top}/{rel}"] = (data, mode)

    launcher = (PACKAGING / "launchers" / LAUNCHERS[platform]).read_bytes()
    if windows:
        launcher = launcher.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    add(LAUNCHERS[platform], launcher, 0o755)
    add("VERSION", f"{version}\n".encode())
    add(f"wheel/{wheel_name}", wheel)
    for rel, data in _project_files(project, source).items():
        add(f"project/{rel}", data)
    for rel, data in _addin_files(addin).items():
        add(f"addin/{ADDIN_NAME}/{rel}", data)
    add("uv/uv.exe" if windows else "uv/uv", uv_binary, 0o755)
    for name, data in uv_licenses.items():
        add(f"LICENSES/uv-{name}", data)
    for name in ADDIN_NOTICES:
        add(f"LICENSES/fusion-essentials-{name}", (addin / name).read_bytes())
    uv_target = pin.platforms[platform]
    uv = {
        "version": pin.version,
        "archive": f"{pin.base_url}/{uv_target.archive}",
        "sha256": uv_target.sha256,
    }
    licenses = [
        name.removeprefix(f"{top}/")
        for name in entries
        if name.startswith(f"{top}/LICENSES/")
    ]
    bundle = bundle_json(
        checked, platform, (f"wheel/{wheel_name}", wheel_sha), uv, licenses
    )
    add("bundle.json", _json_bytes(bundle))

    zip_path = out / f"toolpath-cam-kit-{version}-{platform}.zip"
    digest = _write_zip(zip_path, entries, source.commit_time, log)
    log(f"from {source.sha}{' (dirty)' if source.dirty else ''}, tag {source.tag}")
    return Built(zip_path, digest, tuple(sorted(entries)))


def _project_files(project: Path, source: Source) -> dict[str, bytes]:
    """The shipped project files (lock inputs, skills, job template) by path."""
    return {
        rel: (project / rel).read_bytes()
        for rel in source.files
        if rel.split("/")[0] in SHIPPED_PATHS
    }


def _addin_files(addin: Path) -> dict[str, bytes]:
    return {
        path.relative_to(addin).as_posix(): path.read_bytes() for path in _tree(addin)
    }


FOLDER_KIT = "kit"
"""The add-in folder's kit: bundle.json, the wheel and the locked project."""


def _folder_files(
    addin: Path,
    project: Path,
    checked: Checked,
    pin: UvPin,
    wheel_builder: WheelBuilder,
    log: Callable[[str], None],
) -> dict[str, bytes]:
    """The add-in folder's files by relative path: the add-in plus ``kit/``."""
    source, version = checked.source, checked.version
    wheel_name, wheel = build_wheel(project, source, version, wheel_builder)
    wheel_sha = sha256_hex(wheel)
    log(f"built {wheel_name} sha256 {wheel_sha}")

    files: dict[str, bytes] = dict(_addin_files(addin))
    kit = FOLDER_KIT
    files[f"{kit}/wheel/{wheel_name}"] = wheel
    for rel, data in _project_files(project, source).items():
        files[f"{kit}/project/{rel}"] = data
    licenses = [f"LICENSES/fusion-essentials-{name}" for name in ADDIN_NOTICES]
    for name in ADDIN_NOTICES:
        files[f"{kit}/LICENSES/fusion-essentials-{name}"] = (addin / name).read_bytes()
    bundle = bundle_json(
        checked, "any", (f"wheel/{wheel_name}", wheel_sha), folder_uv(pin), licenses
    )
    files[f"{kit}/bundle.json"] = _json_bytes(bundle)
    return files


def _write_folder(
    folder: Path, files: Mapping[str, tuple[bytes, int]], log: Callable[[str], None]
) -> None:
    """Write ``files`` (relative path to content and mode) as a fresh ``folder``."""
    staged = folder.with_name(f".{folder.name}.incoming")
    shutil.rmtree(staged, ignore_errors=True)
    for rel, (data, mode) in files.items():
        (staged / rel).parent.mkdir(parents=True, exist_ok=True)
        (staged / rel).write_bytes(data)
        (staged / rel).chmod(mode)
    shutil.rmtree(folder, ignore_errors=True)
    staged.rename(folder)
    log(f"wrote {folder} ({len(files)} files)")


def _finish(
    out: Path,
    top: str,
    zip_name: str,
    files: Mapping[str, tuple[bytes, int]],
    source: Source,
    log: Callable[[str], None],
) -> Built:
    """Write ``<out>/<top>`` and a ZIP of it with ``top`` as its one folder."""
    _write_folder(out / top, files, log)
    entries = {f"{top}/{rel}": value for rel, value in files.items()}
    zip_path = out / zip_name
    digest = _write_zip(zip_path, entries, source.commit_time, log)
    log(f"from {source.sha}{' (dirty)' if source.dirty else ''}, tag {source.tag}")
    return Built(zip_path, digest, tuple(sorted(entries)))


def build_folder(
    addin: Path,
    out: Path,
    *,
    allow_dirty: bool = False,
    project: Path = PROJECT,
    pin: UvPin | None = None,
    lock_check: Callable[[Path], None] = uv_lock_check,
    wheel_builder: WheelBuilder = uv_build_wheel,
    log: Callable[[str], None] = print,
) -> Built:
    """Write ``<out>/ToolpathCAMKit`` (the add-in plus ``kit/``) and a ZIP of it.

    No uv inside: the add-in downloads the pinned uv on its first start and
    checks it against ``kit/bundle.json``. ``Built.entries`` are ZIP names.
    """
    pin = pin or load_uv_pin()
    checked = check_inputs(
        addin, project, allow_dirty=allow_dirty, lock_check=lock_check, log=log
    )
    files = _folder_files(addin, project, checked, pin, wheel_builder, log)
    return _finish(
        out,
        ADDIN_NAME,
        f"toolpath-cam-kit-{checked.version}-addin-folder.zip",
        {rel: (data, 0o644) for rel, data in files.items()},
        checked.source,
        log,
    )


# -- the Claude Code plugin (--tree) -------------------------------------------------

PLUGIN = PACKAGING / "plugin"
PLUGIN_NAME = "vibe-kit"
VERSION_MARK = b"@CAMKIT_VERSION@"
_PLUGIN_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]*")
"""The plugin's ``bin/camkit`` holds the version in single quotes."""


def uv_pin_files(pin: UvPin) -> dict[str, bytes]:
    """``kit/uv-pin.<platform>``: url, sha256 and archive member, one per line,
    for the plugin's ``bin/camkit`` (sh can't parse ``bundle.json``)."""
    return {
        f"uv-pin.{name}": f"{pin.base_url}/{t.archive}\n{t.sha256}\n{t.binary}\n".encode()
        for name, t in sorted(pin.platforms.items())
    }


def plugin_files(
    version: str, project: Path, source: Source
) -> dict[str, tuple[bytes, int]]:
    """The plugin's own files: manifests, hook, ``bin/`` and the skills
    rendered for the plugin (``camkit`` on PATH, ``${CLAUDE_SKILL_DIR}``)."""
    from camkit.install.skills import plugin_substitutions

    if not _PLUGIN_VERSION.fullmatch(version) or ".." in version:
        raise BuildError(f"{version!r} can't be a plugin version")

    def template(rel: str) -> bytes:
        return (PLUGIN / rel).read_bytes().replace(VERSION_MARK, version.encode())

    files: dict[str, tuple[bytes, int]] = {}
    for rel, dest in (
        ("plugin.json", ".claude-plugin/plugin.json"),
        ("marketplace.json", ".claude-plugin/marketplace.json"),
        ("hooks/hooks.json", "hooks/hooks.json"),
    ):
        data = template(rel)
        try:
            json.loads(data)
        except ValueError as e:
            raise BuildError(f"{PLUGIN / rel} is not JSON: {e}") from e
        files[dest] = (data, 0o644)
    files["bin/camkit"] = (template("bin/camkit"), 0o755)
    cmd = template("bin/camkit.cmd").replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    files["bin/camkit.cmd"] = (cmd, 0o755)
    subs = plugin_substitutions(version)
    for rel, data in _project_files(project, source).items():
        if rel.startswith("skills/"):
            files[rel] = (subs.apply(data), 0o644)
    return files


def build_tree(
    addin: Path,
    out: Path,
    *,
    allow_dirty: bool = False,
    project: Path = PROJECT,
    pin: UvPin | None = None,
    lock_check: Callable[[Path], None] = uv_lock_check,
    wheel_builder: WheelBuilder = uv_build_wheel,
    log: Callable[[str], None] = print,
) -> Built:
    """Write ``<out>/vibe-kit``, the Claude Code plugin (and a marketplace of
    itself), and ``vibe-kit-<version>.zip`` of it.

    Its ``ToolpathCAMKit/`` is what ``build_folder`` writes plus
    ``kit/uv-pin.*``: the folder to point Fusion at, and what the plugin's
    first ``camkit`` call sets the kit up from.
    """
    pin = pin or load_uv_pin()
    checked = check_inputs(
        addin, project, allow_dirty=allow_dirty, lock_check=lock_check, log=log
    )
    if not (addin / "camkit_host" / "bootstrap.py").is_file():
        raise BuildError(
            f"{addin} has no camkit_host/bootstrap.py, which the plugin's first "
            "camkit call runs; assemble the add-in again"
        )
    folder = _folder_files(addin, project, checked, pin, wheel_builder, log)
    folder |= {f"{FOLDER_KIT}/{n}": data for n, data in uv_pin_files(pin).items()}
    files = plugin_files(checked.version, project, checked.source)
    files |= {f"{ADDIN_NAME}/{rel}": (data, 0o644) for rel, data in folder.items()}
    return _finish(
        out,
        PLUGIN_NAME,
        f"{PLUGIN_NAME}-{checked.version}.zip",
        files,
        checked.source,
        log,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0] if __doc__ else None
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--platform", choices=sorted(LAUNCHERS))
    target.add_argument(
        "--folder",
        action="store_true",
        help="the add-in folder (both platforms; uv is fetched on first start)",
    )
    target.add_argument(
        "--tree",
        action="store_true",
        help="the Claude Code plugin, with the add-in folder inside",
    )
    parser.add_argument("--addin", type=Path, required=True, help="assembled add-in")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="development build: allow uncommitted files and a --dev add-in",
    )
    parser.add_argument("--cache-dir", type=Path, default=PROJECT / "build" / "cache")
    args = parser.parse_args(argv)
    try:
        if args.folder or args.tree:
            (build_tree if args.tree else build_folder)(
                args.addin.resolve(), args.out.resolve(), allow_dirty=args.allow_dirty
            )
        else:
            build(
                args.platform,
                args.addin.resolve(),
                args.out.resolve(),
                allow_dirty=args.allow_dirty,
                cache_dir=args.cache_dir,
            )
    except (BuildError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
