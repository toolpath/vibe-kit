"""Fusion's own API definition files, parsed (never imported), and the kit
helper docs: the index behind ``camkit api``, ``camkit.fusion_api`` and the
``Fusion.python`` preflight.

Each Fusion build ships ``Api/Python/packages/adsk/defs/adsk/{core,fusion,cam,
...}.py``: generated stubs with every class, member, signature and docstring.
They are read with :mod:`ast` only. The build is the running one when known
(the add-in's hello names its folder, or the Fusion process path does), else
the newest installed one; ``CAMKIT_FUSION_API_DEFS`` overrides both.

The ``kit`` helpers are documented in the add-in's ``camkit_host/kit_helpers.py``
(the source of truth); that file is parsed the same way.
"""

from __future__ import annotations

import ast
import difflib
import functools
import os
import plistlib
import re
import subprocess
import sys
import warnings
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from camkit.errors import CamKitError, InvalidInput

ENV_DEFS = "CAMKIT_FUSION_API_DEFS"
DEFS_TAIL = ("Api", "Python", "packages", "adsk", "defs", "adsk")
KIT = "kit"
ADDIN = "ToolpathCAMKit"
HELPERS_TAIL = ("camkit_host", "kit_helpers.py")
MAX_LIMIT = 100
_PS_TIMEOUT_S = 2.0

type Kind = Literal[
    "class", "enum", "method", "static", "property", "constant", "function", "helper"
]


@dataclass(frozen=True, slots=True)
class DefsSource:
    """Where the definitions came from: ``how`` is ``env``, ``hello``,
    ``process`` or ``installed``."""

    path: Path
    build: str
    how: str


@dataclass(frozen=True, slots=True)
class ApiMember:
    """A class member, a module function (owner ``adsk``) or a kit helper
    (owner ``kit``)."""

    name: str
    owner: str
    kind: Kind
    signature: str
    doc: str
    returns: str | None = None
    """The adsk class it returns, when it returns exactly one."""
    element: str | None = None
    """The adsk class of the items of a returned list or iterator."""
    writable: bool = False

    @property
    def qualname(self) -> str:
        return f"{self.owner}.{self.name}"

    def line(self) -> str:
        return f"{self.qualname}{self.signature} [{self.kind}] {first_line(self.doc)}"


@dataclass(frozen=True, slots=True)
class ApiClass:
    qualname: str
    bases: tuple[str, ...]
    doc: str
    members: Mapping[str, ApiMember]
    is_enum: bool

    @property
    def name(self) -> str:
        return self.qualname.rsplit(".", 1)[1]

    @property
    def module(self) -> str:
        return self.qualname.rsplit(".", 1)[0]

    @property
    def kind(self) -> Kind:
        return "enum" if self.is_enum else "class"

    def line(self) -> str:
        return f"{self.qualname} [{self.kind}] {first_line(self.doc)}"


type ApiEntry = ApiClass | ApiMember


@dataclass(frozen=True, slots=True)
class ApiHit:
    entry: ApiEntry
    score: int

    @property
    def qualname(self) -> str:
        return self.entry.qualname


def first_line(text: str) -> str:
    for line in text.strip().splitlines():
        if line.strip():
            return line.strip()
    return ""


# -- locating the definition files ---------------------------------------------------


def defs_in_app(app: Path) -> Path:
    """The definitions folder inside a Fusion ``.app`` (macOS) or install
    folder (Windows)."""
    if app.suffix == ".app":
        return app.joinpath("Contents", *DEFS_TAIL)
    return app.joinpath(*DEFS_TAIL)


def _build_label(defs: Path) -> str:
    """``CFBundleShortVersionString`` of the owning ``.app``, else the build
    folder name, else (a path that is not a Fusion install) the path."""
    for parent in defs.parents:
        if parent.suffix == ".app":
            plist = parent / "Contents" / "Info.plist"
            try:
                with plist.open("rb") as stream:
                    info = plistlib.load(stream)
                version = info.get("CFBundleShortVersionString")
                if isinstance(version, str) and version:
                    return version
            except (OSError, plistlib.InvalidFileException, ValueError):
                pass
            return parent.parent.name
        if parent.name == "production":
            break
    if defs.parts[-len(DEFS_TAIL) :] == DEFS_TAIL:
        build = defs.parents[len(DEFS_TAIL) - 1].name
        if build:
            return build
    return str(defs)


def _valid(path: Path) -> bool:
    return (path / "core.py").is_file()


def installed_defs(
    platform: str = sys.platform,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[Path]:
    """Definition folders of the installed Fusion builds, newest first."""
    env = os.environ if environ is None else environ
    base = home or Path.home()
    if platform == "darwin":
        production = base / "Library/Application Support/Autodesk/webdeploy/production"
        found = [defs_in_app(p) for p in production.glob("*/Autodesk Fusion.app")]
    elif platform == "win32":
        local = env.get("LOCALAPPDATA") or str(base / "AppData" / "Local")
        production = Path(local) / "Autodesk" / "webdeploy" / "production"
        found = [defs_in_app(p) for p in production.glob("*") if p.is_dir()]
    else:
        found = []
    valid = [p for p in found if _valid(p)]
    return sorted(valid, key=lambda p: (p / "core.py").stat().st_mtime, reverse=True)


def process_defs(pid: int, platform: str = sys.platform) -> Path | None:
    """The definitions of the Fusion running as ``pid`` (macOS: from its
    executable path)."""
    if platform != "darwin" or pid <= 0:
        return None
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=_PS_TIMEOUT_S,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    marker = ".app/"
    if marker not in out:
        return None
    app = Path(out[: out.index(marker) + len(".app")])
    defs = defs_in_app(app)
    return defs if _valid(defs) else None


def _running_pids() -> list[int]:
    from camkit.fusion._discovery import read_records

    try:
        return [r.pid for r in reversed(read_records())]
    except CamKitError:
        return []


def locate(
    *, hello_defs: str | None = None, pid: int | None = None, discover: bool = True
) -> DefsSource | None:
    """The definitions to use: ``CAMKIT_FUSION_API_DEFS``, the running add-in's
    (``hello_defs``), the Fusion process ``pid``'s (or, with ``discover``, any
    running instance's), else the newest installed build. None when none is
    found (Fusion not installed)."""
    override = os.environ.get(ENV_DEFS)
    if override:
        path = Path(override)
        if not _valid(path):
            raise InvalidInput(
                "api_defs_missing", f"{ENV_DEFS}={override} has no core.py"
            )
        return DefsSource(path, _build_label(path), "env")
    if hello_defs and _valid(Path(hello_defs)):
        path = Path(hello_defs)
        return DefsSource(path, _build_label(path), "hello")
    pids = [pid] if pid else (_running_pids() if discover else [])
    for candidate in pids:
        found = process_defs(candidate)
        if found is not None:
            return DefsSource(found, _build_label(found), "process")
    builds = installed_defs()
    if builds:
        return DefsSource(builds[0], _build_label(builds[0]), "installed")
    return None


def helper_file() -> Path | None:
    """``kit_helpers.py`` of this kit: the source checkout's add-in, else the
    active release's add-in copy."""
    here = Path(__file__).resolve()
    candidates = [
        here.parents[3].joinpath("fusion-addin", ADDIN, *HELPERS_TAIL),
        Path(sys.prefix).parent.joinpath("addin", ADDIN, *HELPERS_TAIL),
    ]
    try:
        from camkit import paths
        from camkit.install.layout import Layout
        from camkit.install.state import read_active

        layout = Layout(paths.kit_root(), sys.platform)
        version = read_active(layout.active_file)
        if version:
            candidates.append(layout.release_addin(version).joinpath(*HELPERS_TAIL))
    except (CamKitError, OSError, ImportError):
        pass
    return next((c for c in candidates if c.is_file()), None)


# -- parsing ----------------------------------------------------------------------


@dataclass(slots=True)
class _RawClass:
    module: str
    name: str
    bases: list[ast.expr]
    doc: str
    members: list[tuple[str, Kind, str, str, ast.expr | None, bool]] = field(
        default_factory=list
    )
    is_enum: bool = False


def _signature(fn: ast.FunctionDef, *, drop_self: bool) -> str:
    args = fn.args
    if drop_self and args.args and args.args[0].arg in ("self", "cls"):
        args = ast.arguments(
            posonlyargs=args.posonlyargs,
            args=args.args[1:],
            vararg=args.vararg,
            kwonlyargs=args.kwonlyargs,
            kw_defaults=args.kw_defaults,
            kwarg=args.kwarg,
            defaults=args.defaults,
        )
    returns = f" -> {ast.unparse(fn.returns)}" if fn.returns is not None else ""
    return f"({ast.unparse(args)}){returns}"


def _decorators(fn: ast.FunctionDef) -> list[str]:
    return [ast.unparse(d) for d in fn.decorator_list]


def _parse_class(module: str, node: ast.ClassDef) -> _RawClass:
    raw = _RawClass(module, node.name, list(node.bases), ast.get_docstring(node) or "")
    setters: set[str] = set()
    constants = 0
    for item in node.body:
        if isinstance(item, ast.FunctionDef):
            if item.name == "__init__":
                continue
            decorators = _decorators(item)
            if any(d.endswith(".setter") for d in decorators):
                setters.add(item.name)
                continue
            doc = ast.get_docstring(item) or ""
            if "property" in decorators:
                kind: Kind = "property"
            elif "staticmethod" in decorators:
                kind = "static"
            else:
                kind = "method"
            signature = (
                f": {ast.unparse(item.returns)}"
                if kind == "property" and item.returns is not None
                else _signature(item, drop_self=kind != "static")
            )
            raw.members.append((item.name, kind, signature, doc, item.returns, False))
        elif isinstance(item, ast.Assign) and len(item.targets) == 1:
            target = item.targets[0]
            if isinstance(target, ast.Name):
                constants += 1
                value = ast.unparse(item.value)
                raw.members.append(
                    (target.id, "constant", f" = {value}", "", None, False)
                )
    raw.members = [(n, k, s, d, r, n in setters) for (n, k, s, d, r, _w) in raw.members]
    callables = [m for m in raw.members if m[1] != "constant" and m[0] != "cast"]
    raw.is_enum = constants > 0 and not callables
    return raw


def _parse_module(path: Path, module: str) -> tuple[list[_RawClass], list[ApiMember]]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    classes: list[_RawClass] = []
    functions: list[ApiMember] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            classes.append(_parse_class(module, node))
        elif isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            functions.append(
                ApiMember(
                    name=node.name,
                    owner=module,
                    kind="function",
                    signature=_signature(node, drop_self=False),
                    doc=ast.get_docstring(node) or "",
                )
            )
    return classes, functions


class _Resolver:
    """Turns annotation expressions into qualified adsk class names."""

    def __init__(self, names: Mapping[str, frozenset[str]]) -> None:
        self._names = names

    def cls(self, expr: ast.expr | None, module: str) -> str | None:
        if expr is None:
            return None
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            try:
                expr = ast.parse(expr.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(expr, ast.Name):
            return (
                f"{module}.{expr.id}"
                if expr.id in self._names.get(module, ())
                else None
            )
        if isinstance(expr, ast.Attribute):
            parts: list[str] = []
            current: ast.expr = expr
            while isinstance(current, ast.Attribute):
                parts.append(current.attr)
                current = current.value
            if not isinstance(current, ast.Name):
                return None
            parts.append(current.id)
            dotted = ".".join(reversed(parts))
            qualified = dotted if dotted.startswith("adsk.") else f"adsk.{dotted}"
            owner, _, name = qualified.rpartition(".")
            return qualified if name in self._names.get(owner, ()) else None
        return None

    def element(self, expr: ast.expr | None, module: str) -> str | None:
        if (
            isinstance(expr, ast.Subscript)
            and isinstance(expr.value, ast.Name)
            and expr.value.id in ("list", "Iterator", "Sequence")
            and not isinstance(expr.slice, ast.Tuple)
        ):
            return self.cls(expr.slice, module)
        return None


def _base_names(raw: _RawClass, resolver: _Resolver) -> tuple[str, ...]:
    out: list[str] = []
    for b in raw.bases:
        found = resolver.cls(b, raw.module)
        if found is not None:
            out.append(found)
    return tuple(out)


def _helpers(path: Path, resolver: _Resolver) -> dict[str, ApiMember]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out: dict[str, ApiMember] = {}
    for node in tree.body:
        if not (isinstance(node, ast.ClassDef) and node.name == "Kit"):
            continue
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and not item.name.startswith("_"):
                out[item.name] = ApiMember(
                    name=item.name,
                    owner=KIT,
                    kind="helper",
                    signature=_signature(item, drop_self=True),
                    doc=ast.get_docstring(item) or "",
                    returns=resolver.cls(item.returns, "adsk"),
                    element=resolver.element(item.returns, "adsk"),
                )
    return out


# -- the index --------------------------------------------------------------------


_WORD = re.compile(r"[A-Za-z0-9_]+")


class ApiIndex:
    """Every class, member and module function of one build's definitions,
    plus the kit helpers."""

    def __init__(
        self,
        classes: Mapping[str, ApiClass],
        functions: Mapping[str, ApiMember],
        helpers: Mapping[str, ApiMember],
        source: DefsSource | None,
    ) -> None:
        self.classes = dict(classes)
        self.functions = dict(functions)
        self.helpers = dict(helpers)
        self.source = source
        self.modules = frozenset(c.module for c in self.classes.values())
        children: dict[str, set[str]] = {}
        short: dict[str, list[str]] = {}
        names: set[str] = set()
        for c in self.classes.values():
            short.setdefault(c.name, []).append(c.qualname)
            names.update(c.members)
            for base in c.bases:
                children.setdefault(base, set()).add(c.qualname)
        self._children = children
        self._short = {k: tuple(sorted(v)) for k, v in short.items()}
        self.member_names = frozenset(names)

    def __repr__(self) -> str:
        build = self.source.build if self.source else "none"
        return f"ApiIndex({len(self.classes)} classes, build {build})"

    # lookups -----------------------------------------------------------

    def ancestors(self, qualname: str) -> list[str]:
        """``qualname`` and its bases, nearest first."""
        seen: list[str] = []
        queue = [qualname]
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.append(current)
            found = self.classes.get(current)
            if found is not None:
                queue.extend(found.bases)
        return seen

    def descendants(self, qualname: str) -> set[str]:
        out: set[str] = set()
        queue = [qualname]
        while queue:
            for child in self._children.get(queue.pop(), ()):
                if child not in out:
                    out.add(child)
                    queue.append(child)
        return out

    def member(self, qualname: str, name: str) -> ApiMember | None:
        """``name`` on the class or one of its bases."""
        for owner in self.ancestors(qualname):
            found = self.classes.get(owner)
            if found is not None and name in found.members:
                return found.members[name]
        return None

    def member_anywhere_below(self, qualname: str, name: str) -> ApiMember | None:
        """``name`` on the class, its bases, or any subclass (the API hands back
        the most derived type at run time, so a member of a subclass can be
        there)."""
        found = self.member(qualname, name)
        if found is not None:
            return found
        for child in sorted(self.descendants(qualname)):
            found = self.member(child, name)
            if found is not None:
                return found
        return None

    def names_below(self, qualname: str) -> set[str]:
        out: set[str] = set()
        for cls in (qualname, *self.descendants(qualname)):
            for owner in self.ancestors(cls):
                found = self.classes.get(owner)
                if found is not None:
                    out.update(found.members)
        return out

    def classes_in(self, module: str) -> list[str]:
        return sorted(c.name for c in self.classes.values() if c.module == module)

    def module_functions(self, module: str) -> list[str]:
        return sorted(f.name for f in self.functions.values() if f.owner == module)

    # show and search -----------------------------------------------------

    def _class_named(self, name: str) -> list[str]:
        if name in self.classes:
            return [name]
        if f"adsk.{name}" in self.classes:
            return [f"adsk.{name}"]
        return list(self._short.get(name, ()))

    def show(self, name: str) -> ApiEntry | list[ApiEntry]:
        """The entry ``name`` names, or the candidates when it is ambiguous.

        ``name``: ``Setup``, ``cam.Setup``, ``adsk.cam.Setup``,
        ``Setup.operations``, ``adsk.doEvents``, ``kit``, ``kit.wait``.
        Raises ``InvalidInput("api_not_found")`` with suggestions."""
        text = name.strip()
        if text.startswith(f"{KIT}."):
            helper = self.helpers.get(text[len(KIT) + 1 :])
            if helper is not None:
                return helper
            raise self._missing(text, [f"{KIT}.{h}" for h in self.helpers])
        if text == KIT:
            return list(self.helpers.values())
        for key in (text, f"adsk.{text}"):
            if key in self.functions:
                return self.functions[key]
        classes = self._class_named(text)
        if len(classes) == 1:
            return self.classes[classes[0]]
        if len(classes) > 1:
            return [self.classes[c] for c in classes]
        owner, _, member = text.rpartition(".")
        if owner:
            owners = self._class_named(owner)
            hits = [m for o in owners if (m := self.member(o, member)) is not None]
            if len(hits) == 1:
                return hits[0]
            if hits:
                return list(hits)
            if owners:
                choices = sorted(self.names_below(owners[0]))
                raise self._missing(text, [f"{owners[0]}.{c}" for c in choices], member)
        raise self._missing(text, [*self.classes, *self.functions])

    @staticmethod
    def _missing(
        text: str, choices: Iterable[str], key: str | None = None
    ) -> InvalidInput:
        pool = list(choices)
        if key is not None:
            near_keys = difflib.get_close_matches(
                key, [c.rsplit(".", 1)[-1] for c in pool], n=5
            )
            near = [c for c in pool if c.rsplit(".", 1)[-1] in near_keys][:5]
        else:
            short = {c.rsplit(".", 1)[-1]: c for c in pool}
            near = [
                short[n]
                for n in difflib.get_close_matches(text.rsplit(".", 1)[-1], short, n=5)
            ]
        hint = f" Did you mean {', '.join(near)}?" if near else ""
        return InvalidInput(
            "api_not_found",
            f"{text} is not in this Fusion build's API.{hint} Try `camkit api "
            "search <words>`.",
        )

    def entries(self) -> Iterable[ApiEntry]:
        yield from self.helpers.values()
        yield from self.functions.values()
        for c in self.classes.values():
            yield c
            yield from c.members.values()

    def search(self, text: str, limit: int = 20) -> list[ApiHit]:
        """Entries matching every word of ``text`` in their name, owner or
        docstring, best first: exact names, then name matches, then docs.
        Kit helpers rank ahead of raw API at equal scores."""
        words = [w.lower() for w in _WORD.findall(text)]
        if not words:
            raise InvalidInput("invalid_input", "Pass words to search for")
        whole = text.strip().lower()
        hits: list[ApiHit] = []
        for entry in self.entries():
            name = entry.name.lower()
            qualname = entry.qualname.lower()
            doc = entry.doc.lower()
            score = 0
            for w in words:
                if w == name:
                    score += 60
                elif name.startswith(w):
                    score += 30
                elif w in name:
                    score += 20
                elif w in qualname:
                    score += 8
                elif w in doc:
                    score += 2 + min(doc.count(w), 3)
                else:
                    score = -1
                    break
            if score < 0:
                continue
            if whole in (name, qualname):
                score += 100
            if isinstance(entry, ApiClass):
                score += 5
            elif entry.owner == KIT:
                score += 10
            hits.append(ApiHit(entry, score))
        hits.sort(key=lambda h: (-h.score, len(h.qualname), h.qualname))
        return hits[: max(1, min(limit, MAX_LIMIT))]


@functools.cache
def _load(path: Path, build: str, how: str, helpers: Path | None) -> ApiIndex:
    raws: list[_RawClass] = []
    functions: dict[str, ApiMember] = {}
    init = path / "__init__.py"
    if init.is_file():
        for f in _parse_module(init, "adsk")[1]:
            functions[f.qualname] = f
    for file in sorted(path.glob("*.py")):
        if file.name.startswith("_"):
            continue
        module = f"adsk.{file.stem}"
        found, funcs = _parse_module(file, module)
        raws.extend(found)
        for f in funcs:
            functions[f.qualname] = f
    names: dict[str, set[str]] = {}
    for r in raws:
        names.setdefault(r.module, set()).add(r.name)
    resolver = _Resolver({k: frozenset(v) for k, v in names.items()})
    classes: dict[str, ApiClass] = {}
    for r in raws:
        qualname = f"{r.module}.{r.name}"
        members = {
            n: ApiMember(
                name=n,
                owner=qualname,
                kind=k,
                signature=s,
                doc=d,
                returns=resolver.cls(ret, r.module),
                element=resolver.element(ret, r.module),
                writable=w,
            )
            for (n, k, s, d, ret, w) in r.members
        }
        classes[qualname] = ApiClass(
            qualname, _base_names(r, resolver), r.doc, members, r.is_enum
        )
    kit = _helpers(helpers, resolver) if helpers is not None else {}
    return ApiIndex(classes, functions, kit, DefsSource(path, build, how))


def load(source: DefsSource | None = None, *, helpers: Path | None = None) -> ApiIndex:
    """The index of ``source`` (default: :func:`locate`), cached per process.

    Raises ``InvalidInput("api_defs_missing")`` when no Fusion build is found.
    """
    chosen = source or locate()
    if chosen is None:
        raise InvalidInput(
            "api_defs_missing",
            "No Fusion API definition files were found: Fusion is not installed "
            f"here. Set {ENV_DEFS} to a defs/adsk folder.",
        )
    return _load(chosen.path, chosen.build, chosen.how, helpers or helper_file())


def kit_helper_names(helpers: Path | None = None) -> frozenset[str] | None:
    """The kit helper names, or None when the helper source is not found."""
    path = helpers or helper_file()
    if path is None:
        return None
    return frozenset(_helpers(path, _Resolver({})))


__all__ = [
    "ENV_DEFS",
    "ApiClass",
    "ApiEntry",
    "ApiHit",
    "ApiIndex",
    "ApiMember",
    "DefsSource",
    "installed_defs",
    "kit_helper_names",
    "load",
    "locate",
    "process_defs",
]


def render(
    entry: ApiEntry | Sequence[ApiEntry], index: ApiIndex, limit: int = 200
) -> str:
    """Plain text for ``camkit api show``."""
    if isinstance(entry, ApiMember):
        where = "" if entry.owner in (KIT, "adsk") else f" (on {entry.owner})"
        lines = [f"{entry.qualname}{entry.signature}  [{entry.kind}]{where}"]
        if entry.writable:
            lines.append("settable")
        if entry.doc:
            lines += ["", entry.doc.strip()]
        return "\n".join(lines)
    if isinstance(entry, ApiClass):
        bases = f"({', '.join(entry.bases)})" if entry.bases else ""
        lines = [f"{entry.qualname}{bases}  [{entry.kind}]"]
        if entry.doc:
            lines += ["", entry.doc.strip(), ""]
        members = sorted(entry.members.values(), key=lambda m: (m.kind, m.name))
        inherited = [
            m
            for owner in index.ancestors(entry.qualname)[1:]
            if (c := index.classes.get(owner)) is not None
            for m in c.members.values()
            if m.name not in entry.members and m.name != "cast"
        ]
        for m in members[:limit]:
            settable = " (settable)" if m.writable else ""
            lines.append(f"  {m.name}{m.signature}{settable}  {first_line(m.doc)}")
        if len(members) > limit:
            lines.append(f"  ... {len(members) - limit} more")
        if inherited:
            shown = ", ".join(sorted({m.name for m in inherited}))
            lines.append(f"  inherited: {shown}")
        return "\n".join(lines)
    rows = list(entry)
    head = f"{len(rows)} entries:" if rows else "nothing"
    return "\n".join([head, *[f"  {r.line()}" for r in rows[:limit]]])
