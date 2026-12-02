"""Point ``.claude-plugin/marketplace.json`` at one release's plugin ZIP.

The release workflow runs this after ``gh release create``, then opens a pull
request with the change, so the marketplace on ``main`` only names a build
that exists::

    python packaging/update_marketplace.py --version 0.2.0 --sha256 <digest>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path

MARKETPLACE = (
    Path(__file__).resolve().parent.parent / ".claude-plugin" / "marketplace.json"
)
PLUGIN = "vibe-kit"
RELEASES = "https://github.com/toolpath/vibe-kit/releases/download"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]*")


def release_url(version: str) -> str:
    """The plugin ZIP the release workflow attaches to ``cam-kit-v<version>``."""
    return f"{RELEASES}/cam-kit-v{version}/{PLUGIN}-{version}.zip"


def updated(marketplace: object, version: str, sha256: str) -> dict[str, object]:
    """``marketplace`` with the plugin's archive source set to this release.

    Raises ValueError for a malformed version, digest or marketplace.
    """
    if not _VERSION.fullmatch(version) or ".." in version:
        raise ValueError(f"not a kit version: {version!r}")
    if not _SHA256.fullmatch(sha256):
        raise ValueError(f"not a SHA-256: {sha256!r}")
    if not isinstance(marketplace, dict):
        raise ValueError("the marketplace is not a JSON object")
    plugins = marketplace.get("plugins")
    if not isinstance(plugins, list):
        raise ValueError("the marketplace has no plugins list")
    entries = [p for p in plugins if isinstance(p, dict) and p.get("name") == PLUGIN]
    if len(entries) != 1:
        raise ValueError(f"the marketplace lists {PLUGIN} {len(entries)} times")
    source = {"source": "archive", "url": release_url(version), "sha256": sha256}
    return {
        **marketplace,
        "plugins": [{**p, "source": source} if p is entries[0] else p for p in plugins],
    }


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0] if __doc__ else None
    )
    p.add_argument("--version", required=True)
    p.add_argument("--sha256", required=True)
    p.add_argument("--file", type=Path, default=MARKETPLACE)
    args = p.parse_args(argv)
    try:
        raw = json.loads(args.file.read_text("utf-8"))
        data = updated(raw, args.version, args.sha256)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    args.file.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
