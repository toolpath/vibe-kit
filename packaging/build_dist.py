"""Build the customer download for one platform.

The ZIP holds the double-click setup launcher, the official uv binary, the
locked project's lock inputs, skills and job template (git-tracked files only),
the kit wheel built once from the tracked source (its sha256 is in
``bundle.json``), the assembled Fusion add-in and the license files. Run from a clean checkout; a ``cam-kit-v<version>`` tag on
HEAD must match the project version.

    uv run --locked python packaging/build_dist.py --platform macos-arm64 \\
        --addin build/addin/ToolpathCAMKit --out dist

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
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)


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

    uv_binary, uv_licenses = fetch_uv(
        pin, platform, cache_dir or project / "build" / "cache", fetch
    )
    log(f"uv {pin.version} for {platform}: digest matches the release and the pin")
    wheel_name, wheel = build_wheel(project, source, version, wheel_builder)
    wheel_sha = sha256_hex(wheel)
    log(f"built {wheel_name} sha256 {wheel_sha}")

    windows = platform.startswith("windows")
    python_version = (project / ".python-version").read_text("utf-8").strip()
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
    for rel in source.files:
        if rel.split("/")[0] in SHIPPED_PATHS:
            add(f"project/{rel}", (project / rel).read_bytes())
    for path in _tree(addin):
        add(
            f"addin/{ADDIN_NAME}/{path.relative_to(addin).as_posix()}",
            path.read_bytes(),
        )
    add("uv/uv.exe" if windows else "uv/uv", uv_binary, 0o755)
    for name, data in uv_licenses.items():
        add(f"LICENSES/uv-{name}", data)
    for name in ADDIN_NOTICES:
        add(f"LICENSES/fusion-essentials-{name}", (addin / name).read_bytes())
    uv_target = pin.platforms[platform]
    bundle = {
        "name": "toolpath-cam-kit",
        "version": version,
        "platform": platform,
        "git_sha": source.sha,
        "git_tag": source.tag,
        "dirty": source.dirty,
        "development_addin": dev_addin,
        "python_version": python_version,
        "wheel": {"file": f"wheel/{wheel_name}", "sha256": wheel_sha},
        "uv": {
            "version": pin.version,
            "archive": f"{pin.base_url}/{uv_target.archive}",
            "sha256": uv_target.sha256,
        },
        "addin_upstream": upstream,
        "licenses": sorted(
            name.removeprefix(f"{top}/")
            for name in entries
            if name.startswith(f"{top}/LICENSES/")
        ),
    }
    add("bundle.json", (json.dumps(bundle, indent=2) + "\n").encode())

    out.mkdir(parents=True, exist_ok=True)
    zip_path = out / f"toolpath-cam-kit-{version}-{platform}.zip"
    with tempfile.NamedTemporaryFile(dir=out, suffix=".zip.tmp", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        _zip(tmp_path, entries, source.commit_time)
        digest = sha256_hex(tmp_path.read_bytes())
        tmp_path.chmod(0o644)
        tmp_path.replace(zip_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    zip_path.with_name(f"{zip_path.name}.sha256").write_text(
        f"{digest}  {zip_path.name}\n", "utf-8"
    )
    log(f"built {zip_path} ({len(entries)} files) sha256 {digest}")
    log(f"from {source.sha}{' (dirty)' if source.dirty else ''}, tag {source.tag}")
    return Built(zip_path, digest, tuple(sorted(entries)))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0] if __doc__ else None
    )
    parser.add_argument("--platform", required=True, choices=sorted(LAUNCHERS))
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
