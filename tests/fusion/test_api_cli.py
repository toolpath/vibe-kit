"""``camkit api search|show`` over fake definitions (and the installed ones),
``camkit.fusion_api``, and ``camkit fusion start`` with a fake launcher."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from defs_fakes import write_defs

from camkit import cli, fusion_api
from camkit.errors import FusionError
from camkit.fusion import apidefs, launch
from camkit.fusion._discovery import HostHello, InstanceRecord
from camkit.fusion.apidefs import ENV_DEFS


@pytest.fixture
def defs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = write_defs(tmp_path)
    monkeypatch.setenv(ENV_DEFS, str(folder))
    return folder


def _json(
    capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, dict[str, object]]:
    status = cli.main([*argv, "--json"])
    body = json.loads(capsys.readouterr().out)
    assert isinstance(body, dict)
    return status, body


def test_search_ranks_names_first_and_includes_kit_helpers(
    defs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, body = _json(capsys, "api", "search", "generate")
    hits = body["data"]["hits"]  # type: ignore[index]
    names = [h["name"] for h in hits]
    assert status == 0 and names[0] == "kit.generate"
    assert "adsk.cam.CAM.generateToolpath" in names
    status, body = _json(capsys, "api", "search", "CAMManager", "--limit", "1")
    assert [h["name"] for h in body["data"]["hits"]] == ["adsk.cam.CAMManager"]  # type: ignore[index]
    assert body["data"]["build"] and body["data"]["from"] == "env"  # type: ignore[index]


def test_show_classes_members_and_helpers(
    defs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["api", "show", "Setup"]) == 0
    out = capsys.readouterr().out
    assert "adsk.cam.Setup(adsk.cam.OperationBase)" in out and "operations" in out
    assert "inherited: deleteMe" in out
    assert cli.main(["api", "show", "OperationBase.name"]) == 0
    assert "settable" in capsys.readouterr().out
    assert cli.main(["api", "show", "kit.wait"]) == 0
    assert "isGenerationCompleted" in capsys.readouterr().out
    status, body = _json(capsys, "api", "show", "Setup.operationz")
    assert status == 2 and body["error"]["code"] == "api_not_found"  # type: ignore[index]
    assert "adsk.cam.Setup.operations" in body["error"]["message"]  # type: ignore[index]
    assert (
        fusion_api.search("libraryManager")[0].qualname
        == "adsk.cam.CAMManager.libraryManager"
    )
    assert "Process any pending" in fusion_api.text("adsk.doEvents")


def test_output_is_bounded(defs: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _status, body = _json(capsys, "api", "search", "a", "--limit", "500")
    assert len(body["data"]["hits"]) <= apidefs.MAX_LIMIT  # type: ignore[index]


def test_no_fusion_installed_is_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(ENV_DEFS, raising=False)
    monkeypatch.setattr(apidefs, "locate", lambda **_kw: None)
    status, body = _json(capsys, "api", "search", "x")
    assert status == 2 and body["error"]["code"] == "api_defs_missing"  # type: ignore[index]


def test_installed_defs_are_found_newest_first(tmp_path: Path) -> None:
    production = tmp_path / "Library/Application Support/Autodesk/webdeploy/production"
    for build in ("old", "new"):
        app = production / build / "Autodesk Fusion.app"
        write_defs(app / "Contents" / "Api" / "Python" / "packages" / "adsk")
    found = apidefs.installed_defs("darwin", tmp_path, {})
    assert [p.parts[-9] for p in found] == ["new", "old"]


def test_a_build_label_is_never_empty(tmp_path: Path) -> None:
    shallow = Path("/tmp/pytest-of-ci/pytest-0/case/defs/adsk")
    assert apidefs._build_label(shallow) == str(shallow)
    assert apidefs._build_label(Path("/defs")) == "/defs"
    deployed = tmp_path.joinpath("2604.1", *apidefs.DEFS_TAIL)
    assert apidefs._build_label(deployed) == "2604.1"


# Found at import, before the tests hide the home folder: this one test reads
# the Fusion on the machine (never its kit) and is skipped where there is none.
installed = apidefs.installed_defs()


@pytest.mark.skipif(not installed, reason="Fusion is not installed here")
def test_the_installed_build_answers() -> None:
    index = apidefs.load(apidefs.DefsSource(installed[0], "b", "installed"))
    assert index.show("CAMManager.get") is not None
    assert index.search("CAMManager")[0].qualname == "adsk.cam.CAMManager"


# -- fusion start ---------------------------------------------------------------------


class _Runs:
    def __init__(self, codes: dict[str, int]) -> None:
        self.codes = codes
        self.argv: list[list[str]] = []

    def __call__(self, argv: object) -> int:
        args = [str(a) for a in argv]  # type: ignore[attr-defined]
        self.argv.append(args)
        return self.codes.get(args[0], 0)


def test_start_launches_and_waits_for_the_addin() -> None:
    answers: list[object] = [FusionError("fusion_unavailable", "x")] * 3 + [
        ("rec", "hello")
    ]
    clock = iter(float(i) for i in range(100))

    def find() -> tuple[object, object]:
        item = answers.pop(0)
        if isinstance(item, FusionError):
            raise item
        return item  # type: ignore[return-value]

    runs = _Runs({"pgrep": 1})
    started = launch.start(
        platform="darwin", run=runs, find=find,  # type: ignore[arg-type]
        clock=lambda: next(clock), sleep=lambda s: None,
    )  # fmt: skip
    assert started.launched and ["open", "-b", launch.BUNDLE_ID] in runs.argv


def test_start_reports_a_missing_fusion_and_a_silent_addin() -> None:
    def missing() -> tuple[InstanceRecord, HostHello]:
        raise FusionError("fusion_unavailable", "x")

    with pytest.raises(FusionError) as e:
        launch.start(
            platform="darwin", run=_Runs({"pgrep": 1, "open": 1}), find=missing
        )
    assert e.value.code == "fusion_not_installed"
    clock = iter(float(i * 100) for i in range(100))
    with pytest.raises(FusionError) as e:
        launch.start(
            wait_s=150, platform="darwin", run=_Runs({}), find=missing,
            clock=lambda: next(clock), sleep=lambda s: None,
        )  # fmt: skip
    assert e.value.code == "fusion_start_timeout" and "dialog" in e.value.message
    with pytest.raises(FusionError) as e:
        launch.start(platform="linux", run=_Runs({}), find=missing)
    assert e.value.code == "fusion_not_installed"
