"""Look up Fusion's API (this build's definition files) and the ``kit``
helpers from a script, the same index as ``camkit api``.

    from camkit import fusion_api

    for hit in fusion_api.search("generate toolpath future"):
        print(hit.entry.line())
    print(fusion_api.text("kit.wait"))
    print(fusion_api.text("Setup.operations"))
"""

from __future__ import annotations

from camkit.fusion.apidefs import (
    ApiClass,
    ApiEntry,
    ApiHit,
    ApiIndex,
    ApiMember,
    DefsSource,
    load,
    locate,
    render,
)


def index() -> ApiIndex:
    """The index of the running Fusion build's API (else the newest
    installed build), with the kit helpers; cached for the process."""
    return load()


def search(text: str, limit: int = 20) -> list[ApiHit]:
    """Classes, members, module functions and kit helpers matching every word
    of ``text``, best first (at most 100)."""
    return index().search(text, limit)


def show(name: str) -> ApiEntry | list[ApiEntry]:
    """``Setup``, ``adsk.cam.Setup``, ``Setup.operations``, ``adsk.doEvents``,
    ``kit`` or ``kit.wait``. Raises ``InvalidInput("api_not_found")`` with
    suggestions."""
    return index().show(name)


def text(name: str) -> str:
    """:func:`show` as plain text (signature, docstring, members)."""
    found = index()
    return render(found.show(name), found)


__all__ = [
    "ApiClass",
    "ApiEntry",
    "ApiHit",
    "ApiIndex",
    "ApiMember",
    "DefsSource",
    "index",
    "locate",
    "search",
    "show",
    "text",
]
