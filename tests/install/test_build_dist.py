"""build_dist against a throwaway git checkout, a fake add-in and stubbed uv."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import subprocess
import tarfile
import zipfile
from pathlib import Path

import build_dist as bd
import pytest

ADDIN_ID = "5349e248-1896-5602-9d12-d0b135d87be8"
UV_BINARY = b"\x7fELF fake uv"
ICON = b"\x89PNG\r\n\x1a\n\x00\xff fake icon"
CHAT_FILES = (
    "camkit_host/chat/palette/index.html",
    "camkit_host/chat/resources/16x16.png",
)
UPSTREAM = {"url": "https://example.invalid/fe.tar.gz", "commit": "c0", "sha256": "ab"}
GIT_CONFIG = (
    *("-c", "user.name=t", "-c", "user.email=t@t"),
    *("-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"),
    *("-c", "core.hooksPath=/dev/null"),
)
LOCK = """\
version = 1
requires-python = ">=3.13"

[[package]]
name = "httpx"
version = "0.28.1"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://x/httpx.tar.gz", hash = "sha256:aa", size = 1 }
wheels = [{ url = "https://x/httpx.whl", hash = "sha256:bb", size = 1 }]

[[package]]
name = "toolpath-cam-kit"
version = "0.1.0"
source = { editable = "." }
"""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *GIT_CONFIG, "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    proj = tmp_path / "vibe-kit"
    (proj / "src" / "camkit").mkdir(parents=True)
    (proj / "skills" / "toolpath-cam-plan").mkdir(parents=True)
    (proj / ".gitignore").write_text(".venv/\nbuild/\n")
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "toolpath-cam-kit"\nversion = "0.1.0"\n'
    )
    (proj / "uv.lock").write_text(LOCK)
    (proj / ".python-version").write_text("3.13.16\n")
    (proj / "README.md").write_text("# kit\n")
    (proj / "src" / "camkit" / "__init__.py").write_text('__version__ = "0.1.0"\n')
    (proj / "skills" / "toolpath-cam-plan" / "SKILL.md").write_text("skill\n")
    (proj / "job-template").mkdir()
    (proj / "job-template" / "shop.example.toml").write_text("schema_version = 1\n")
    (proj / "tests").mkdir()
    (proj / "tests" / "test_x.py").write_text("")  # tracked, but not shipped
    (proj / "examples" / "fixture").mkdir(parents=True)
    (proj / "examples" / "fixture" / "create_plate.py").write_text("")  # dev only
    (proj / ".github").mkdir()
    (proj / ".github" / "ci.yml").write_text("")
    (proj / "docs").mkdir()
    (proj / "docs" / "architecture.md").write_text("")
    (proj / ".venv").mkdir()
    (proj / ".venv" / "junk").write_text("")  # ignored
    _git(proj, "init", "-q")
    _git(proj, "add", "-A")
    _git(proj, "commit", "-q", "-m", "init")
    return proj


@pytest.fixture
def addin(tmp_path: Path) -> Path:
    folder = tmp_path / "build" / "addin" / "ToolpathCAMKit"
    (folder / "camkit_host").mkdir(parents=True)
    (folder / "ToolpathCAMKit.py").write_text("")
    (folder / "camkit_host" / "__init__.py").write_text("")
    (folder / "camkit_host" / "constants.py").write_text('ADDIN_VERSION = "0.1.0"\n')
    # A subpackage's non-Python files (the chat palette and icons) ship as they are.
    html, icon = (folder / name for name in CHAT_FILES)
    for path in (html, icon):
        path.parent.mkdir(parents=True)
    html.write_text("<!doctype html>\n")
    icon.write_bytes(ICON)
    (folder / "ToolpathCAMKit.manifest").write_text(
        json.dumps({"id": ADDIN_ID, "version": "0.1.0"})
    )
    for name in bd.ADDIN_NOTICES:
        (folder / name).write_text(f"{name}\n")
    (folder / bd.BUILD_MANIFEST).write_text(json.dumps({"upstream": UPSTREAM}))
    return folder


def _archives() -> dict[str, bytes]:
    # Fixed timestamps: gzip, tar and zip embed the clock, and tests compare
    # digests of archives built by separate calls.
    tar_buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=tar_buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as t,
    ):
        info = tarfile.TarInfo("uv-aarch64-apple-darwin/uv")
        info.size = len(UV_BINARY)
        info.mtime = 0
        t.addfile(info, io.BytesIO(UV_BINARY))
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as z:
        z.writestr(zipfile.ZipInfo("uv.exe", (1980, 1, 1, 0, 0, 0)), UV_BINARY)
    return {
        "uv-aarch64-apple-darwin.tar.gz": tar_buf.getvalue(),
        "uv-x86_64-pc-windows-msvc.zip": zip_buf.getvalue(),
    }


class FakeNet:
    """URL -> bytes, standing in for GitHub. Records every request."""

    def __init__(self) -> None:
        self.base = "https://example.invalid/uv/0.13.1"
        self.files: dict[str, bytes] = {}
        for name, data in _archives().items():
            self.files[f"{self.base}/{name}"] = data
            self.files[f"{self.base}/{name}.sha256"] = (
                f"{_sha(data)}  {name}\n".encode()
            )
        self.files["https://example.invalid/LICENSE-MIT"] = b"uv MIT\n"
        self.requests: list[str] = []

    def pin(self) -> bd.UvPin:
        archives = _archives()
        return bd.UvPin(
            version="0.13.1",
            base_url=self.base,
            platforms={
                "macos-arm64": bd.UvPlatform(
                    "uv-aarch64-apple-darwin.tar.gz",
                    _sha(archives["uv-aarch64-apple-darwin.tar.gz"]),
                    "uv-aarch64-apple-darwin/uv",
                ),
                "windows-x64": bd.UvPlatform(
                    "uv-x86_64-pc-windows-msvc.zip",
                    _sha(archives["uv-x86_64-pc-windows-msvc.zip"]),
                    "uv.exe",
                ),
            },
            licenses={
                "LICENSE-MIT": bd.UvLicense(
                    "https://example.invalid/LICENSE-MIT", _sha(b"uv MIT\n")
                )
            },
        )

    def __call__(self, url: str) -> bytes:
        self.requests.append(url)
        if url not in self.files:
            raise AssertionError(f"unexpected download {url}")
        return self.files[url]


def fake_wheel(staged: Path, out_dir: Path, epoch: int) -> Path:
    """Stands in for ``uv build --wheel``: packs the staged camkit sources."""
    assert (staged / "pyproject.toml").is_file()
    assert not (staged / "tests").exists()  # only shipped files are staged
    assert not (staged / "examples").exists()
    out_dir.mkdir(parents=True)
    wheel = out_dir / "toolpath_cam_kit-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as z:
        for path in sorted((staged / "src").rglob("*.py")):
            info = zipfile.ZipInfo(path.relative_to(staged / "src").as_posix())
            info.date_time = (1980, 1, 1, 0, 0, 0)
            z.writestr(info, path.read_bytes())
    return wheel


def _build(
    project: Path,
    addin: Path,
    tmp_path: Path,
    net: FakeNet,
    *,
    platform: str = "macos-arm64",
    allow_dirty: bool = False,
) -> bd.Built:
    return bd.build(
        platform,
        addin,
        tmp_path / "dist",
        allow_dirty=allow_dirty,
        project=project,
        pin=net.pin(),
        fetch=net,
        cache_dir=tmp_path / "cache",
        lock_check=lambda _p: None,
        wheel_builder=fake_wheel,
        log=lambda _s: None,
    )


def test_build_produces_zip_and_checksum(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    built = _build(project, addin, tmp_path, FakeNet())
    assert built.zip_path.name == "toolpath-cam-kit-0.1.0-macos-arm64.zip"
    sha_line = built.zip_path.with_name(built.zip_path.name + ".sha256").read_text()
    assert sha_line == f"{_sha(built.zip_path.read_bytes())}  {built.zip_path.name}\n"
    assert built.zip_path.stat().st_mode & 0o777 == 0o644

    top = "Toolpath CAM Kit 0.1.0/"
    with zipfile.ZipFile(built.zip_path) as z:
        names = set(z.namelist())
        modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in z.infolist()}
        bundle = json.loads(z.read(top + "bundle.json"))
        assert z.read(top + "uv/uv") == UV_BINARY
        assert z.read(top + "VERSION") == b"0.1.0\n"
        wheel = z.read(top + "wheel/toolpath_cam_kit-0.1.0-py3-none-any.whl")
    expected = {
        "Set up Toolpath CAM Kit.command",
        "VERSION",
        "bundle.json",
        "project/pyproject.toml",
        "project/uv.lock",
        "project/.python-version",
        "project/README.md",
        "project/skills/toolpath-cam-plan/SKILL.md",
        "project/job-template/shop.example.toml",
        "wheel/toolpath_cam_kit-0.1.0-py3-none-any.whl",
        "addin/ToolpathCAMKit/ToolpathCAMKit.py",
        "addin/ToolpathCAMKit/ToolpathCAMKit.manifest",
        "addin/ToolpathCAMKit/camkit_host/__init__.py",
        "addin/ToolpathCAMKit/camkit_host/constants.py",
        *(f"addin/ToolpathCAMKit/{name}" for name in CHAT_FILES),
        "addin/ToolpathCAMKit/LICENSE-MIT",
        "addin/ToolpathCAMKit/LICENSE-APACHE",
        "addin/ToolpathCAMKit/THIRD_PARTY_NOTICES.md",
        "addin/ToolpathCAMKit/build-manifest.json",
        "uv/uv",
        "LICENSES/uv-LICENSE-MIT",
        "LICENSES/fusion-essentials-LICENSE-MIT",
        "LICENSES/fusion-essentials-LICENSE-APACHE",
        "LICENSES/fusion-essentials-THIRD_PARTY_NOTICES.md",
    }
    # Review r1: only what setup and the runtime use. The kit's source is in the
    # wheel; tests, dev fixtures, CI and internal docs stay in the repository.
    assert names == {top + n for n in expected}
    with zipfile.ZipFile(io.BytesIO(wheel)) as w:
        assert "camkit/__init__.py" in w.namelist()
    assert modes[top + "uv/uv"] == 0o755
    assert modes[top + "Set up Toolpath CAM Kit.command"] == 0o755
    assert modes[top + "project/uv.lock"] == 0o644
    assert bundle["git_tag"] is None and bundle["dirty"] is False
    assert bundle["wheel"] == {
        "file": "wheel/toolpath_cam_kit-0.1.0-py3-none-any.whl",
        "sha256": _sha(wheel),
    }
    assert re.fullmatch("[0-9a-f]{40}", bundle["git_sha"])
    # The manifest records every verified input digest and the shipped licenses.
    uv_archive = _archives()["uv-aarch64-apple-darwin.tar.gz"]
    assert bundle["uv"] == {
        "version": "0.13.1",
        "archive": "https://example.invalid/uv/0.13.1/uv-aarch64-apple-darwin.tar.gz",
        "sha256": _sha(uv_archive),
    }
    assert bundle["addin_upstream"] == UPSTREAM
    assert bundle["licenses"] == sorted(
        n for n in expected if n.startswith("LICENSES/")
    )

    # Same inputs, same bytes.
    again = _build(project, addin, tmp_path, FakeNet())
    assert again.sha256 == built.sha256


def test_build_ships_no_bytecode_or_finder_files_from_the_addin(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    clean = set(_build(project, addin, tmp_path, FakeNet()).entries)
    (addin / ".DS_Store").write_bytes(b"finder")
    (addin / "camkit_host" / "__pycache__").mkdir()
    (addin / "camkit_host" / "__pycache__" / "constants.cpython-314.pyc").write_bytes(
        b""
    )
    assert set(_build(project, addin, tmp_path, FakeNet()).entries) == clean


def test_windows_build_uses_crlf_launcher_and_uv_exe(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    built = _build(project, addin, tmp_path, FakeNet(), platform="windows-x64")
    top = "Toolpath CAM Kit 0.1.0/"
    with zipfile.ZipFile(built.zip_path) as z:
        launcher = z.read(top + "Set up Toolpath CAM Kit.cmd")
        assert z.read(top + "uv/uv.exe") == UV_BINARY
    assert launcher.count(b"\r\n") == launcher.count(b"\n")


def test_dirty_tree_needs_allow_dirty(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    (project / "skills" / "toolpath-cam-plan" / "new.md").write_text("")
    with pytest.raises(bd.BuildError, match="--allow-dirty"):
        _build(project, addin, tmp_path, FakeNet())
    built = _build(project, addin, tmp_path, FakeNet(), allow_dirty=True)
    assert "Toolpath CAM Kit 0.1.0/project/skills/toolpath-cam-plan/new.md" in (
        built.entries
    )
    assert not any(".venv" in e for e in built.entries)


def test_versions_must_agree(project: Path, addin: Path, tmp_path: Path) -> None:
    (addin / "ToolpathCAMKit.manifest").write_text(
        json.dumps({"id": ADDIN_ID, "version": "0.2.0"})
    )
    with pytest.raises(bd.BuildError, match="versions disagree"):
        _build(project, addin, tmp_path, FakeNet())


def test_release_tag_must_match_version(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    _git(project, "tag", "cam-kit-v9.9.9")
    with pytest.raises(bd.BuildError, match=re.escape("tagged cam-kit-v9.9.9")):
        _build(project, addin, tmp_path, FakeNet())
    _git(project, "tag", "-d", "cam-kit-v9.9.9")
    _git(project, "tag", "cam-kit-v0.1.0")
    built = _build(project, addin, tmp_path, FakeNet())
    with zipfile.ZipFile(built.zip_path) as z:
        bundle = json.loads(z.read("Toolpath CAM Kit 0.1.0/bundle.json"))
    assert bundle["git_tag"] == "cam-kit-v0.1.0"


def test_development_addin_needs_allow_dirty(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    (addin / ".camkit-dev").write_text("dev\n")
    with pytest.raises(bd.BuildError, match="development build"):
        _build(project, addin, tmp_path, FakeNet())


def test_published_uv_digest_must_match_pin(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    net = FakeNet()
    url = f"{net.base}/uv-aarch64-apple-darwin.tar.gz.sha256"
    net.files[url] = b"0" * 64 + b"  uv-aarch64-apple-darwin.tar.gz\n"
    with pytest.raises(bd.BuildError, match="publishes"):
        _build(project, addin, tmp_path, net)


def test_uv_archive_must_match_its_digest(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    net = FakeNet()
    pin = net.pin()
    tampered = net.files[f"{net.base}/uv-aarch64-apple-darwin.tar.gz"] + b"x"
    net.files[f"{net.base}/uv-aarch64-apple-darwin.tar.gz"] = tampered
    with pytest.raises(bd.BuildError, match="is not the pinned"):
        bd.fetch_uv(pin, "macos-arm64", tmp_path / "cache", net)


def test_lock_without_hashes_is_refused(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(LOCK.replace('hash = "sha256:bb", ', ""))
    with pytest.raises(bd.BuildError, match="no sha256"):
        bd.check_lock_hashes(lock, "toolpath-cam-kit")
    lock.write_text(LOCK)
    assert bd.check_lock_hashes(lock, "toolpath-cam-kit") == 2


def test_real_lock_and_uv_pin() -> None:
    pin = bd.load_uv_pin()
    assert pin.version == "0.13.1"
    assert set(pin.platforms) == set(bd.LAUNCHERS)
    digests = [p.sha256 for p in pin.platforms.values()]
    digests += [lic.sha256 for lic in pin.licenses.values()]
    for digest in digests:
        assert re.fullmatch("[0-9a-f]{64}", digest)
    assert bd.check_lock_hashes(bd.PROJECT / "uv.lock", "toolpath-cam-kit") > 0


def test_addin_without_upstream_record_is_refused(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    (addin / bd.BUILD_MANIFEST).unlink()
    with pytest.raises(bd.BuildError, match="no upstream record"):
        _build(project, addin, tmp_path, FakeNet())


def test_addin_handshake_version_must_agree(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    # Bumping the manifest alone leaves the running add-in reporting the old
    # version, so doctor would never confirm the upgrade.
    (addin / "camkit_host" / "constants.py").write_text('ADDIN_VERSION = "0.0.9"\n')
    with pytest.raises(bd.BuildError, match="versions disagree"):
        _build(project, addin, tmp_path, FakeNet())


# -- the add-in folder (--folder) ----------------------------------------------------


def _build_folder(
    project: Path, addin: Path, tmp_path: Path, *, allow_dirty: bool = False
) -> bd.Built:
    return bd.build_folder(
        addin,
        tmp_path / "dist",
        allow_dirty=allow_dirty,
        project=project,
        pin=FakeNet().pin(),
        lock_check=lambda _p: None,
        wheel_builder=fake_wheel,
        log=lambda _s: None,
    )


def test_folder_build_writes_the_addin_with_its_kit_and_a_zip(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    built = _build_folder(project, addin, tmp_path)
    folder = tmp_path / "dist" / "ToolpathCAMKit"
    assert built.zip_path.name == "toolpath-cam-kit-0.1.0-addin-folder.zip"
    sha_line = built.zip_path.with_name(built.zip_path.name + ".sha256").read_text()
    assert sha_line == f"{_sha(built.zip_path.read_bytes())}  {built.zip_path.name}\n"
    expected = {
        "ToolpathCAMKit.py",
        "ToolpathCAMKit.manifest",
        "camkit_host/__init__.py",
        "camkit_host/constants.py",
        *CHAT_FILES,
        "LICENSE-MIT",
        "LICENSE-APACHE",
        "THIRD_PARTY_NOTICES.md",
        "build-manifest.json",
        "kit/bundle.json",
        "kit/wheel/toolpath_cam_kit-0.1.0-py3-none-any.whl",
        "kit/project/pyproject.toml",
        "kit/project/uv.lock",
        "kit/project/.python-version",
        "kit/project/README.md",
        "kit/project/skills/toolpath-cam-plan/SKILL.md",
        "kit/project/job-template/shop.example.toml",
        "kit/LICENSES/fusion-essentials-LICENSE-MIT",
        "kit/LICENSES/fusion-essentials-LICENSE-APACHE",
        "kit/LICENSES/fusion-essentials-THIRD_PARTY_NOTICES.md",
    }
    on_disk = {
        p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()
    }
    assert on_disk == expected  # no uv binary: the add-in fetches it on first start
    with zipfile.ZipFile(built.zip_path) as z:
        assert set(z.namelist()) == {f"ToolpathCAMKit/{n}" for n in expected}
        for name in expected:
            assert z.read(f"ToolpathCAMKit/{name}") == (folder / name).read_bytes()

    bundle = json.loads((folder / "kit" / "bundle.json").read_text())
    wheel = folder / "kit" / "wheel" / "toolpath_cam_kit-0.1.0-py3-none-any.whl"
    assert bundle["platform"] == "any" and bundle["python_version"] == "3.13.16"
    assert bundle["wheel"] == {
        "file": "wheel/toolpath_cam_kit-0.1.0-py3-none-any.whl",
        "sha256": _sha(wheel.read_bytes()),
    }
    pin = FakeNet().pin()
    assert bundle["uv"] == {
        "version": "0.13.1",
        "base_url": pin.base_url,
        "platforms": {
            name: {"archive": t.archive, "sha256": t.sha256, "binary": t.binary}
            for name, t in pin.platforms.items()
        },
    }
    with zipfile.ZipFile(_build(project, addin, tmp_path, FakeNet()).zip_path) as z:
        zip_bundle = json.loads(z.read("Toolpath CAM Kit 0.1.0/bundle.json"))
    assert set(bundle) == set(zip_bundle)  # the same keys as the ZIP's
    assert bundle["licenses"] == sorted(
        n.removeprefix("kit/") for n in expected if n.startswith("kit/LICENSES/")
    )

    # Same inputs, same ZIP; a rebuild replaces the folder.
    (folder / "stale.txt").write_text("")
    assert _build_folder(project, addin, tmp_path).sha256 == built.sha256
    assert not (folder / "stale.txt").exists()


def test_folder_build_refuses_a_development_addin(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    (addin / ".camkit-dev").write_text("dev\n")
    with pytest.raises(bd.BuildError, match="development build"):
        _build_folder(project, addin, tmp_path)


def test_the_add_in_reads_the_bundle_the_folder_build_writes(
    project: Path, addin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One shape on both sides: the real uv pin through build_dist's writer into
    # the add-in's reader.
    import importlib

    from fusion_fakes import ADDIN_SOURCE, addin_package

    source = bd.Source("0" * 40, None, False, 0, ())
    checked = bd.Checked(source, "0.1.0", "3.13.16", False, UPSTREAM)
    raw = bd.bundle_json(
        checked,
        "any",
        ("wheel/toolpath_cam_kit-0.1.0-py3-none-any.whl", "a" * 64),
        bd.folder_uv(bd.load_uv_pin()),
        [],
    )
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        core = importlib.import_module(f"{package}.camkit_host.bootstrap_core")
        bundle = core.parse_bundle(json.loads(json.dumps(raw)))
        assert set(bundle.uv_platforms) == set(bd.LAUNCHERS)
        plan = core.make_plan(tmp_path / "f", tmp_path / "r", "macos-arm64", bundle)
    pin = bd.load_uv_pin()
    mac = pin.platforms["macos-arm64"]
    assert plan.download.url == f"{pin.base_url}/{mac.archive}"
    assert (plan.download.sha256, plan.download.member) == (mac.sha256, mac.binary)
    built = _build_folder(project, addin, tmp_path)
    with zipfile.ZipFile(built.zip_path) as z:
        assert set(json.loads(z.read("ToolpathCAMKit/kit/bundle.json"))) == set(raw)


# -- the Claude Code plugin (--tree) -------------------------------------------------


def _build_tree(project: Path, addin: Path, tmp_path: Path) -> bd.Built:
    (addin / "camkit_host" / "bootstrap.py").write_text("")
    return bd.build_tree(
        addin,
        tmp_path / "dist",
        project=project,
        pin=FakeNet().pin(),
        lock_check=lambda _p: None,
        wheel_builder=fake_wheel,
        log=lambda _s: None,
    )


def test_tree_build_writes_the_plugin_with_the_addin_folder_inside(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    skill = project / "skills" / "toolpath-cam-plan"
    (skill / "SKILL.md").write_text(
        "---\nname: toolpath-cam-plan\n---\nKit {{CAMKIT_VERSION}}: `{{CAMKIT}}`, "
        "`{{CAMKIT_BASH}} run {{CAMKIT_SKILL_DIR}}/recipes/a.py` at {{CAMKIT_PATH}}\n"
    )
    (skill / "recipes").mkdir()
    (skill / "recipes" / "a.py").write_text("print('a')\n")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "skill")
    built = _build_tree(project, addin, tmp_path)
    tree = tmp_path / "dist" / "vibe-kit"
    assert built.zip_path.name == "vibe-kit-0.1.0.zip"
    sha_line = built.zip_path.with_name(built.zip_path.name + ".sha256").read_text()
    assert sha_line == f"{_sha(built.zip_path.read_bytes())}  {built.zip_path.name}\n"

    on_disk = {p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()}
    folder = {f"ToolpathCAMKit/{n}" for n in _folder_names()}
    pins = {
        "ToolpathCAMKit/kit/uv-pin.macos-arm64",
        "ToolpathCAMKit/kit/uv-pin.windows-x64",
    }
    assert on_disk == folder | pins | {
        ".claude-plugin/plugin.json",
        ".claude-plugin/marketplace.json",
        "hooks/hooks.json",
        "bin/camkit",
        "bin/camkit.cmd",
        "skills/toolpath-cam-plan/SKILL.md",
        "skills/toolpath-cam-plan/recipes/a.py",
    }
    assert (tree / "bin" / "camkit").stat().st_mode & 0o777 == 0o755
    with zipfile.ZipFile(built.zip_path) as z:
        assert {n.split("/")[0] for n in z.namelist()} == {"vibe-kit"}
        assert set(z.namelist()) == {f"vibe-kit/{n}" for n in on_disk}
        modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in z.infolist()}
        assert all(i.create_system == 3 for i in z.infolist())
    assert modes["vibe-kit/bin/camkit"] == 0o755
    assert modes["vibe-kit/bin/camkit.cmd"] == 0o755
    assert modes["vibe-kit/ToolpathCAMKit/ToolpathCAMKit.py"] == 0o644
    icon = tree / "ToolpathCAMKit" / "camkit_host/chat/resources/16x16.png"
    assert icon.read_bytes() == ICON

    # The add-in folder inside is the --folder build's, plus the uv pins.
    _build_folder(project, addin, tmp_path / "f")
    alone = tmp_path / "f" / "dist" / "ToolpathCAMKit"
    for name in _folder_names():
        assert (tree / "ToolpathCAMKit" / name).read_bytes() == (
            alone / name
        ).read_bytes()

    plugin = json.loads((tree / ".claude-plugin" / "plugin.json").read_text())
    assert plugin["name"] == "vibe-kit" and plugin["version"] == "0.1.0"
    assert plugin["author"] == {"name": "Toolpath"} and plugin["description"]
    market = json.loads((tree / ".claude-plugin" / "marketplace.json").read_text())
    assert market["name"] == "vibe-kit" and market["owner"]["name"] == "Toolpath"
    assert [(p["name"], p["source"]) for p in market["plugins"]] == [("vibe-kit", "./")]
    hooks = json.loads((tree / "hooks" / "hooks.json").read_text())["hooks"]
    [start] = hooks["SessionStart"]
    assert start["matcher"] == "startup"
    assert [h["command"] for h in start["hooks"]] == [
        'chmod +x "${CLAUDE_PLUGIN_ROOT}/bin/camkit"'
    ]

    camkit = (tree / "bin" / "camkit").read_text()
    assert "version='0.1.0'" in camkit and "@CAMKIT_VERSION@" not in camkit
    cmd = (tree / "bin" / "camkit.cmd").read_bytes()
    assert b"@CAMKIT_VERSION@" not in cmd and cmd.count(b"\r\n") == cmd.count(b"\n")
    rendered = (tree / "skills" / "toolpath-cam-plan" / "SKILL.md").read_text()
    assert "{{CAMKIT" not in rendered
    assert (
        "Kit 0.1.0: `camkit`, `camkit run ${CLAUDE_SKILL_DIR}/recipes/a.py` at "
        "$HOME/Library/Application Support/Toolpath/CAMKit/bin/camkit"
    ) in rendered
    # The add-in folder keeps the unrendered source, which setup renders for Codex.
    assert (
        "{{CAMKIT}}"
        in (
            tree / "ToolpathCAMKit/kit/project/skills/toolpath-cam-plan/SKILL.md"
        ).read_text()
    )


def _folder_names() -> set[str]:
    return {
        "ToolpathCAMKit.py",
        "ToolpathCAMKit.manifest",
        "camkit_host/__init__.py",
        "camkit_host/constants.py",
        "camkit_host/bootstrap.py",
        *CHAT_FILES,
        "LICENSE-MIT",
        "LICENSE-APACHE",
        "THIRD_PARTY_NOTICES.md",
        "build-manifest.json",
        "kit/bundle.json",
        "kit/wheel/toolpath_cam_kit-0.1.0-py3-none-any.whl",
        "kit/project/pyproject.toml",
        "kit/project/uv.lock",
        "kit/project/.python-version",
        "kit/project/README.md",
        "kit/project/skills/toolpath-cam-plan/SKILL.md",
        "kit/project/skills/toolpath-cam-plan/recipes/a.py",
        "kit/project/job-template/shop.example.toml",
        "kit/LICENSES/fusion-essentials-LICENSE-MIT",
        "kit/LICENSES/fusion-essentials-LICENSE-APACHE",
        "kit/LICENSES/fusion-essentials-THIRD_PARTY_NOTICES.md",
    }


def test_the_uv_pins_for_the_shell_agree_with_bundle_json(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    _build_tree(project, addin, tmp_path)
    kit = tmp_path / "dist" / "vibe-kit" / "ToolpathCAMKit" / "kit"
    uv = json.loads((kit / "bundle.json").read_text())["uv"]
    pins = sorted(p.name for p in kit.glob("uv-pin.*"))
    assert pins == [f"uv-pin.{name}" for name in sorted(uv["platforms"])]
    for name, target in uv["platforms"].items():
        lines = (kit / f"uv-pin.{name}").read_text().split("\n")
        assert lines == [
            f"{uv['base_url']}/{target['archive']}",
            target["sha256"],
            target["binary"],
            "",
        ]
    # The real pin, as the release build writes it.
    for name, data in bd.uv_pin_files(bd.load_uv_pin()).items():
        url, sha, _member = data.decode().splitlines()
        assert url.startswith("https://") and re.fullmatch("[0-9a-f]{64}", sha), name
        assert (
            url.rsplit("/", 2)[-2] == bd.load_uv_pin().version
        )  # bin/camkit's uv folder


def test_tree_build_refuses_an_addin_without_the_bootstrap(
    project: Path, addin: Path, tmp_path: Path
) -> None:
    with pytest.raises(bd.BuildError, match=r"bootstrap\.py"):
        bd.build_tree(
            addin,
            tmp_path / "dist",
            project=project,
            pin=FakeNet().pin(),
            lock_check=lambda _p: None,
            wheel_builder=fake_wheel,
            log=lambda _s: None,
        )


def test_tree_is_exclusive_with_the_other_builds() -> None:
    with pytest.raises(SystemExit):
        bd.main(["--tree", "--folder", "--addin", "a", "--out", "b"])
    with pytest.raises(SystemExit):
        bd.main(["--tree", "--platform", "macos-arm64", "--addin", "a", "--out", "b"])
