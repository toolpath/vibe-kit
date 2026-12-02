"""The repository's ``.claude-plugin/marketplace.json`` and the release
workflow's updater (``packaging/update_marketplace.py``)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import build_dist as bd
import pytest
import update_marketplace as um

DIGEST = "ab" * 32


def test_the_marketplace_names_this_version_s_release_zip() -> None:
    raw = json.loads(um.MARKETPLACE.read_text())
    assert raw["name"] == "vibe-kit" and raw["owner"]["name"] == "Toolpath"
    [plugin] = raw["plugins"]
    assert plugin["name"] == "vibe-kit" and plugin["description"]
    source = plugin["source"]
    assert source["source"] == "archive"
    version = bd.project_version(bd.PROJECT)
    assert source["url"] == um.release_url(version)
    assert source["url"].endswith(f"/cam-kit-v{version}/vibe-kit-{version}.zip")
    # All zeros until the first release exists.
    assert source["sha256"] == "0" * 64 or re.fullmatch(
        "[0-9a-f]{64}", source["sha256"]
    )


def test_updating_sets_the_release_url_and_digest_and_keeps_the_rest() -> None:
    raw = json.loads(um.MARKETPLACE.read_text())
    raw["plugins"].append({"name": "other", "source": "./other"})
    new = json.loads(json.dumps(um.updated(raw, "0.3.0", DIGEST)))
    assert new["plugins"][0]["source"] == {
        "source": "archive",
        "url": "https://github.com/toolpath/vibe-kit/releases/download/cam-kit-v0.3.0/vibe-kit-0.3.0.zip",
        "sha256": DIGEST,
    }
    assert new["plugins"][0]["description"] == raw["plugins"][0]["description"]
    assert new["plugins"][1] == {"name": "other", "source": "./other"}
    assert new["owner"] == raw["owner"]
    for version, digest in (("../0.3.0", DIGEST), ("0.3.0", "AB" * 32), ("0.3.0", "x")):
        with pytest.raises(ValueError):
            um.updated(raw, version, digest)
    with pytest.raises(ValueError):
        um.updated({"plugins": []}, "0.3.0", DIGEST)


def test_the_updater_rewrites_the_file(tmp_path: Path) -> None:
    path = tmp_path / "marketplace.json"
    path.write_text(um.MARKETPLACE.read_text())
    assert um.main(["--version", "0.3.0", "--sha256", DIGEST, "--file", str(path)]) == 0
    assert json.loads(path.read_text())["plugins"][0]["source"]["sha256"] == DIGEST
    assert um.main(["--version", "0.3.0", "--sha256", "x", "--file", str(path)]) == 1
