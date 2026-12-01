"""Every test runs with the machine's own state hidden: no installed kit, no
Fusion definitions override, no home folder, and the kit helpers from a fake
``kit_helpers.py`` rather than whichever add-in copy discovery would find. A
test that needs more builds it in ``tmp_path`` and says so."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

FUSION_TESTS = Path(__file__).resolve().parent / "fusion"
if str(FUSION_TESTS) not in sys.path:
    sys.path.insert(0, str(FUSION_TESTS))

from defs_fakes import write_helpers  # noqa: E402

from camkit.fusion import apidefs  # noqa: E402


@pytest.fixture(autouse=True)
def _hide_the_machine(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    empty = tmp_path_factory.mktemp("empty-home")
    monkeypatch.delenv(apidefs.ENV_DEFS, raising=False)
    monkeypatch.setenv("CAMKIT_HOME", str(empty / "camkit"))
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(empty))
    helpers = write_helpers(tmp_path_factory.mktemp("kit-helpers"))
    monkeypatch.setattr(apidefs, "helper_file", lambda: helpers)
    yield
