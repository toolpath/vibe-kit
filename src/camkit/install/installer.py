"""Setup, confirm, repair, uninstall and status for the per-user install.

Setup is one transaction over the launcher target (``active.json``), the
launcher, the Fusion add-in, the managed skills and ``installed.json``. Each
target is copied to a backup folder and recorded in a journal before anything
changes. A failure restores every target together; an interrupted setup is
rolled back (or, once ``active.json`` switched, finished) on the next run.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from camkit import _json as j
from camkit.errors import CamKitError, InvalidInput
from camkit.install import launchers
from camkit.install import skills as sk
from camkit.install._files import (
    atomic_write,
    copy_tree,
    install_tree,
    is_link,
    make_link,
    matches,
    remove,
    sha256_bytes,
    sha256_file,
    tree_digests,
)
from camkit.install.layout import (
    ADDIN_ID,
    ADDIN_NAME,
    CLIENT_NAMES,
    SKILL_CLIENTS,
    AddinsDir,
    Layout,
    check_version,
    find_addins_dir,
    fusion_addins_candidates,
    skill_base,
)
from camkit.install.state import (
    BACKED_UP,
    PREPARED,
    SWITCHED,
    Backup,
    Installed,
    Journal,
    OwnedSkill,
    OwnedTree,
    read_active,
    read_installed,
    read_journal,
    write_installed,
    write_journal,
)
from camkit.paths import default_kit_root

SELF_CHECK_TIMEOUT_S = 300.0
FINISH_LINE = "Open a part in Fusion and ask Claude Code or Codex what's open."
REPAIRED_PREFIX = "Repaired "
"""Each file repair restores is reported as ``Repaired <path>``."""
FIRST_ADDIN_LINE = (
    "If Fusion is open, quit and reopen it: Fusion loads new add-ins when it starts."
)


class InstallError(CamKitError):
    """Setup, repair or uninstall could not proceed; ``code`` says why."""


def _noop(_step: str) -> None:
    return None


@dataclass(frozen=True, slots=True)
class Env:
    """Everything the commands touch outside their arguments."""

    layout: Layout
    home: Path
    environ: Mapping[str, str]
    out: Callable[[str], None]
    self_check: Callable[[Path, str, str], None]
    """``(python, kit version, python version)``; raises InstallError."""
    ask: Callable[[str], str] | None = None
    """Prompt for a line of input, or None when nobody can answer."""
    checkpoint: Callable[[str], None] = _noop
    """Called after each setup step (tests use it to interrupt setup)."""


@dataclass(frozen=True, slots=True)
class SetupOptions:
    bundle: Path
    version: str
    addins_dir: Path | None = None
    skill_dirs: Mapping[str, Path] = field(default_factory=dict)
    """Per-client override of the personal skills folder."""


def run_self_check(python: Path, version: str, python_version: str) -> None:
    """Import the kit in the release's own interpreter and compare versions."""
    cmd = [str(python), "-I", "-m", "camkit.install", "self-check"]
    cmd += ["--expect-version", version, "--expect-python", python_version]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=SELF_CHECK_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise InstallError(
            "self_check_failed", f"could not run {python}: {type(e).__name__}"
        ) from e
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise InstallError(
            "self_check_failed",
            f"the new runtime failed its check: {' / '.join(detail)}",
        )


# -- add-in ---------------------------------------------------------------------


def _manifest(folder: Path) -> Mapping[str, object] | None:
    path = folder / f"{ADDIN_NAME}.manifest"
    if not path.is_file():
        return None
    try:
        return j.obj(j.loads(path.read_bytes().decode("utf-8-sig")), "manifest")
    except (CamKitError, UnicodeDecodeError):
        return None


def addin_is_ours(folder: Path) -> bool:
    manifest = _manifest(folder)
    return manifest is not None and manifest.get("id") == ADDIN_ID


def check_addin(folder: Path, version: str) -> None:
    manifest = _manifest(folder)
    if manifest is None or not (folder / f"{ADDIN_NAME}.py").is_file():
        raise InstallError("bundle_invalid", f"no Fusion add-in at {folder}")
    if manifest.get("id") != ADDIN_ID:
        raise InstallError("bundle_invalid", f"{folder} is not the kit's add-in")
    if manifest.get("version") != version:
        raise InstallError(
            "version_mismatch",
            f"add-in version {manifest.get('version')!r} is not kit version {version}",
        )


def custom_root(env: Env) -> bool:
    """The kit root is not the platform's per-user default (``CAMKIT_HOME``
    moved it: tests, development, scratch installs).

    The installed launcher always exports ``CAMKIT_HOME``, so its presence
    alone says nothing.
    """
    root = env.layout.root
    default = default_kit_root(env.layout.platform, env.home, env.environ)
    if root == default:
        return False
    try:
        return not os.path.samefile(root, default)
    except OSError:  # either one does not exist
        return True


def _resolve_addins(
    env: Env, opts: SetupOptions, old: Installed | None
) -> tuple[AddinsDir, str]:
    """The AddIns folder and where that choice came from."""
    if opts.addins_dir is not None:
        if not opts.addins_dir.is_absolute() or not opts.addins_dir.is_dir():
            raise InvalidInput(
                "addins_dir_missing", f"{opts.addins_dir} is not an absolute folder"
            )
        scanned = fusion_addins_candidates(env.layout.platform, env.home, env.environ)
        return AddinsDir(opts.addins_dir, opts.addins_dir in scanned), "--addins-dir"
    if old is not None and old.addin.path.parent.is_dir():
        return AddinsDir(old.addin.path.parent, old.addin_discovered), "current install"
    found = find_addins_dir(env.layout.platform, env.home, env.environ)
    if found is not None:
        return found, "Fusion's folder"
    if env.ask is not None:
        env.out("Fusion's add-ins folder wasn't found.")
        answer = env.ask(
            "Paste the folder Fusion uses for add-ins, or press Return to stop: "
        ).strip()
        typed = Path(answer).expanduser()
        if answer and typed.is_absolute() and typed.is_dir():
            return AddinsDir(typed, discovered=False), "typed in"
    raise InstallError(
        "fusion_addins_not_found",
        "Fusion's add-ins folder wasn't found. Start Fusion once and run setup "
        "again, or pass --addins-dir <folder>.",
    )


def _addin_steps(folder: Path) -> list[str]:
    return [
        f"Fusion may not find the add-in by itself. It is installed at: {folder}",
        "In Fusion: Utilities > Scripts and Add-Ins > Add from device, choose that "
        "folder, then Run. Tick Run on Startup so it starts with Fusion.",
    ]


# -- transaction ----------------------------------------------------------------


def _take_backups(layout: Layout, targets: list[Path]) -> tuple[Backup, ...]:
    remove(layout.backup_dir)
    layout.backup_dir.mkdir(parents=True)
    backups: list[Backup] = []
    for i, target in enumerate(targets):
        if is_link(target):
            # Recorded, not copied: making a link needs a privilege on Windows,
            # and the kit never writes through one, so it is usually untouched.
            junction = target.is_junction()
            backups.append(Backup(target, None, os.readlink(target), junction))
            continue
        if not target.exists():
            backups.append(Backup(target, None))
            continue
        copy = layout.backup_dir / str(i)
        if target.is_dir():
            copy_tree(target, copy, symlinks=True)
        else:
            shutil.copy2(target, copy)
        backups.append(Backup(target, copy))
    return tuple(backups)


def _restore(backups: tuple[Backup, ...]) -> None:
    for b in reversed(backups):
        for sibling in (".incoming", ".previous"):
            remove(b.target.with_name(f".{b.target.name}{sibling}"))
        if b.link is not None:
            _restore_link(b)
            continue
        if b.copy is not None and not (b.copy.exists() or b.copy.is_symlink()):
            continue  # an interrupted earlier restore already moved it back
        remove(b.target)
        if b.copy is not None and (b.copy.exists() or b.copy.is_symlink()):
            b.target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(b.copy), str(b.target))


def _restore_link(b: Backup) -> None:
    """Put a recorded link back. One still in place was never written."""
    assert b.link is not None
    with contextlib.suppress(OSError):
        if is_link(b.target) and os.readlink(b.target) == b.link:
            return
    remove(b.target)
    b.target.parent.mkdir(parents=True, exist_ok=True)
    make_link(b.target, b.link, junction=b.junction)


def _finish(layout: Layout, journal: Journal) -> None:
    keep = set(journal.keep_releases)
    if layout.releases.is_dir():
        for release in layout.releases.iterdir():
            if release.name not in keep:
                remove(release)
    remove(layout.backup_dir)
    layout.journal_file.unlink(missing_ok=True)


def recover(env: Env) -> None:
    """Resolve an interrupted setup: roll it back, or finish it if it switched."""
    layout = env.layout
    journal = read_journal(layout.journal_file)
    if journal is None:
        remove(layout.backup_dir)
        return
    if journal.phase == SWITCHED:
        env.out(f"Finishing an interrupted setup of {journal.version}.")
        _finish(layout, journal)
        return
    if journal.phase == BACKED_UP:
        env.out(
            f"Found an interrupted setup of {journal.version}; "
            "restoring the previous install first."
        )
        _restore(journal.backups)
    remove(layout.backup_dir)
    layout.journal_file.unlink(missing_ok=True)


def _substitutions(layout: Layout, version: str, client: str) -> sk.Substitutions:
    return sk.Substitutions(
        launcher=launchers.client_invocation(layout.launcher, layout.platform, client),
        launcher_bash=launchers.bash_invocation(layout.launcher),
        launcher_path=str(layout.launcher),
        version=version,
    )


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _write_launcher(layout: Layout) -> OwnedTree:
    data = launchers.render(layout)
    atomic_write(layout.launcher, data, mode=launchers.launcher_mode(layout))
    return OwnedTree(layout.bin_dir, {layout.launcher.name: sha256_bytes(data)})


def setup(env: Env, opts: SetupOptions) -> Installed:
    """Install the staged release ``opts.version`` and switch to it."""
    layout, out = env.layout, env.out
    version = check_version(opts.version)
    _require_explicit_targets(env, opts)
    recover(env)
    old = read_installed(layout.installed_file)
    old_version = old.version if old else read_active(layout.active_file)

    # Preflight: nothing outside the new release changes until all of this passes.
    project = layout.project(version)
    python = layout.venv_python(version)
    if not project.is_dir() or not python.exists():
        raise InstallError(
            "release_missing",
            f"{layout.release(version)} has no runtime; run the setup launcher, "
            "which installs it first.",
        )
    bundle_addin = opts.bundle / "addin" / ADDIN_NAME
    check_addin(bundle_addin, version)
    python_version = (project / ".python-version").read_text("utf-8").strip()
    out(f"Checking the new runtime in {layout.release(version)}")
    env.self_check(python, version, python_version)
    addins, addins_from = _resolve_addins(env, opts, old)
    addin_target = addins.path / ADDIN_NAME
    if addin_target.exists() and not addin_is_ours(addin_target):
        raise InstallError(
            "addin_conflict",
            f"{addin_target} exists and is not the Toolpath CAM Kit add-in; "
            "move it away and run setup again.",
        )
    chosen = {c: _skill_dir(env, opts, old, c) for c in SKILL_CLIENTS}
    bases = {c: path for c, (path, _) in chosen.items()}
    names = sk.skill_names(layout.skills_source(version))
    old_skills = {s.tree.path: s for s in (old.skills if old else ())}
    skill_targets: list[tuple[str, str, Path]] = []
    for client in SKILL_CLIENTS:
        for name in names:
            target = bases[client] / name
            if target not in {t for _, _, t in skill_targets}:
                skill_targets.append((client, name, target))
    new_paths = {t for _, _, t in skill_targets}
    stale = [s for p, s in old_skills.items() if p not in new_paths]
    out("Setup writes only these places:")
    out(f"  kit and launcher: {layout.root}")
    out(f"  Fusion add-in: {addin_target} ({addins_from})")
    for client, (path, origin) in chosen.items():
        out(f"  {CLIENT_NAMES[client]} skills: {path} ({origin})")
    for s in stale:
        out(f"  removes the kit's earlier copy: {s.tree.path}")

    # The release keeps its own add-in copy, so repair works without the download.
    install_tree(bundle_addin, layout.release_addin(version))

    if old_version is None:
        keep: tuple[str, ...] = (version,)
    elif old_version != version:
        keep = (version, old_version)
    else:
        prev = old.previous_version if old else None
        keep = (version, prev) if prev else (version,)
    targets = [
        layout.active_file,
        layout.installed_file,
        layout.launcher,
        addin_target,
        *(t for _, _, t in skill_targets),
        *(s.tree.path for s in stale),
    ]
    journal = Journal(version, PREPARED, keep)
    write_journal(layout.journal_file, journal)
    notes: list[str] = []
    try:
        backups = _take_backups(layout, targets)
        journal = replace(journal, phase=BACKED_UP, backups=backups)
        write_journal(layout.journal_file, journal)
        env.checkpoint("backed_up")

        addins.path.mkdir(parents=True, exist_ok=True)
        install_tree(layout.release_addin(version), addin_target)
        addin_record = OwnedTree(addin_target, tree_digests(addin_target))
        env.checkpoint("addin")

        records: list[OwnedSkill] = []
        first_skills = False
        for client, name, target in skill_targets:
            prior = old_skills.get(target)
            subs = _substitutions(layout, version, client)
            rendered = sk.render(layout.skills_source(version) / name, subs)
            outcome, record = sk.install(
                target, rendered, prior.tree if prior else None
            )
            first_skills = first_skills or outcome is sk.Outcome.INSTALLED
            if record is not None:
                records.append(OwnedSkill(client, name, record))
            notes += _skill_note(outcome, target, layout.skills_source(version) / name)
        for s in stale:
            removed = sk.remove(s.tree)
            if removed is sk.Outcome.KEPT_EDITED:
                records.append(s)
                notes.append(
                    f"Kept your edited skill {s.tree.path} (no longer shipped)."
                )
            elif removed is sk.Outcome.KEPT_UNMANAGED:
                notes.append(_LINK_NOTE.format(path=s.tree.path))
        if not names:
            out("This release has no personal skills to install.")
        env.checkpoint("skills")

        launcher_record = _write_launcher(layout)
        env.checkpoint("launcher")

        installed = Installed(
            version=version,
            previous_version=keep[1] if len(keep) > 1 else None,
            pending_confirmation=True,
            installed_at=_now(),
            launcher=launcher_record,
            addin=addin_record,
            addin_discovered=addins.discovered,
            skills=tuple(records),
        )
        write_installed(layout.installed_file, installed)
        atomic_write(layout.active_file, launchers.active_json(version))
        env.checkpoint("active")
    except (Exception, KeyboardInterrupt):
        out("Setup did not finish; restoring the previous install.")
        if journal.phase == BACKED_UP:
            _restore(journal.backups)
        remove(layout.backup_dir)
        layout.journal_file.unlink(missing_ok=True)
        raise

    journal = replace(journal, phase=SWITCHED)
    write_journal(layout.journal_file, journal)
    env.checkpoint("switched")
    _finish(layout, journal)

    out(f"Toolpath CAM Kit {version} is installed.")
    out(f"Run it as: {launchers.invocation(layout.launcher, layout.platform)}")
    for note in notes:
        out(note)
    if old_version is not None and old_version != version:
        out(
            f"If Fusion is running, stop ToolpathCAMKit and run it again "
            f"(Utilities > Scripts and Add-Ins), or restart Fusion. Release "
            f"{old_version} is kept until 'camkit doctor' sees the new add-in "
            "answer."
        )
    first_addin = old is None or old.addin.path != addin_target
    if first_addin and not addins.discovered:
        for line in _addin_steps(addin_target):
            out(line)
    elif first_addin:
        out(FIRST_ADDIN_LINE)
    if first_skills:
        out(
            "Claude Code and Codex pick up new skills on their own. If they don't, "
            "run /reload-skills in Claude Code, or restart Codex."
        )
    out(FINISH_LINE)
    return installed


def _skill_dir(
    env: Env, opts: SetupOptions, old: Installed | None, client: str
) -> tuple[Path, str]:
    """A flag, else the folder the current install used, else the default."""
    flag = opts.skill_dirs.get(client)
    if flag is None:
        for owned in old.skills if old else ():
            if owned.client == client:
                return owned.tree.path.parent, "current install"
        return skill_base(client, env.home, env.environ)
    if not flag.is_absolute():
        raise InvalidInput(
            "invalid_skills_dir", f"--{client}-skills-dir {flag} is not absolute"
        )
    return flag, f"--{client}-skills-dir"


def _require_explicit_targets(env: Env, opts: SetupOptions) -> None:
    """With a moved kit root, never fall back to the real per-user folders.

    A scratch kit root with the default add-in and skills folders would
    overwrite the user's real Fusion add-in and agent skills.
    """
    if not custom_root(env):
        return
    missing = [] if opts.addins_dir is not None else ["--addins-dir"]
    missing += [f"--{c}-skills-dir" for c in SKILL_CLIENTS if c not in opts.skill_dirs]
    if missing:
        raise InvalidInput(
            "targets_required",
            f"The kit root {env.layout.root} is not the default one (CAMKIT_HOME), "
            "so setup won't write to the default Fusion add-ins or skills folders. "
            f"Pass {', '.join(missing)}.",
        )


_LINK_NOTE = (
    "Left {path} unchanged: it is a symlink, and the kit never writes through one."
)


def _skill_note(outcome: sk.Outcome, target: Path, source: Path) -> list[str]:
    if outcome is sk.Outcome.KEPT_EDITED:
        return [f"Kept your edited skill {target}. The kit's copy is in {source}."]
    if outcome is sk.Outcome.KEPT_UNMANAGED and is_link(target):
        return [f"{_LINK_NOTE.format(path=target)} The kit's copy is in {source}."]
    if outcome is sk.Outcome.KEPT_UNMANAGED:
        return [
            f"Left {target} unchanged: the kit didn't install it. "
            f"The kit's copy is in {source}."
        ]
    return []


# -- install-skills ----------------------------------------------------------------


def skill_targets(
    env: Env, skill_dirs: Mapping[str, Path]
) -> tuple[Installed, str, list[tuple[str, str, Path]]]:
    """The active release's skills and where each would go: a flag, else the
    folder the install used, else the client's default."""
    installed = _require_installed(env)
    layout = env.layout
    version = read_active(layout.active_file) or installed.version
    if custom_root(env):
        missing = [f"--{c}-skills-dir" for c in SKILL_CLIENTS if c not in skill_dirs]
        if missing:
            raise InvalidInput(
                "targets_required",
                f"The kit root {layout.root} is not the default one (CAMKIT_HOME), "
                "so install-skills won't write to the default skills folders. "
                f"Pass {', '.join(missing)}.",
            )
    names = sk.skill_names(layout.skills_source(version))
    if not names:
        raise InstallError(
            "no_skills",
            f"Release {version} has no skills in {layout.skills_source(version)}.",
        )
    opts = SetupOptions(
        bundle=layout.release(version), version=version, skill_dirs=dict(skill_dirs)
    )
    out: list[tuple[str, str, Path]] = []
    for client in SKILL_CLIENTS:
        base, _origin = _skill_dir(env, opts, installed, client)
        out += [(client, name, base / name) for name in names]
    return installed, version, out


def install_skills(
    env: Env,
    skill_dirs: Mapping[str, Path],
    *,
    approve: Callable[[list[str]], bool],
) -> list[str]:
    """Install or update the active release's skills for Claude Code and Codex.

    Every target is listed to ``approve`` first; nothing is written unless it
    returns True. A copy the kit wrote and the user did not edit is updated; an
    edited copy or a same-named folder the kit never wrote is kept. Ownership
    is recorded in ``installed.json`` as setup does. Returns what happened.
    """
    installed, version, targets = skill_targets(env, skill_dirs)
    plan = [f"{CLIENT_NAMES[c]}: {t}" for c, _n, t in targets]
    if not approve(plan):
        return ["Nothing was installed."]
    layout = env.layout
    owned = {s.tree.path: s for s in installed.skills}
    records: list[OwnedSkill] = []
    lines: list[str] = []
    for client, name, target in targets:
        prior = owned.pop(target, None)
        rendered = sk.render(
            layout.skills_source(version) / name,
            _substitutions(layout, version, client),
        )
        outcome, record = sk.install(target, rendered, prior.tree if prior else None)
        if record is not None:
            records.append(OwnedSkill(client, name, record))
        lines.append(f"{outcome.value}: {target}")
        lines += _skill_note(outcome, target, layout.skills_source(version) / name)
    records += owned.values()
    write_installed(layout.installed_file, replace(installed, skills=tuple(records)))
    return lines


# -- confirm, repair, uninstall, status -------------------------------------------


def _require_installed(env: Env) -> Installed:
    installed = read_installed(env.layout.installed_file)
    if installed is None:
        raise InstallError(
            "not_installed", "The kit isn't installed; run 'Set up Toolpath CAM Kit'."
        )
    return installed


def confirm(env: Env, *, addin_version: str | None = None) -> Installed:
    """Record a successful host handshake and prune older releases."""
    recover(env)
    installed = _require_installed(env)
    if addin_version is not None and addin_version != installed.version:
        raise InstallError(
            "version_mismatch",
            f"Fusion runs add-in {addin_version}, but {installed.version} is "
            "installed. Restart the ToolpathCAMKit add-in.",
        )
    if not installed.pending_confirmation:
        return installed
    layout = env.layout
    if layout.releases.is_dir():
        for release in layout.releases.iterdir():
            if release.name != installed.version:
                remove(release)
    confirmed = replace(installed, pending_confirmation=False, previous_version=None)
    write_installed(layout.installed_file, confirmed)
    env.out(f"Confirmed {installed.version} with Fusion; removed older releases.")
    return confirmed


def repair(env: Env) -> list[str]:
    """Restore kit-owned files from the installed release. Returns unfixed issues."""
    recover(env)
    layout, out = env.layout, env.out
    installed = _require_installed(env)
    version = installed.version
    unfixed: list[str] = []
    try:
        python_version = (
            (layout.project(version) / ".python-version").read_text("utf-8").strip()
        )
        env.self_check(layout.venv_python(version), version, python_version)
    except (InstallError, OSError) as e:
        unfixed.append(
            f"The {version} runtime is damaged ({e}). Run 'Set up Toolpath CAM Kit' "
            "again from the download."
        )

    try:
        active = read_active(layout.active_file)
    except CamKitError:
        active = None
    if active != version:
        atomic_write(layout.active_file, launchers.active_json(version))
        out(f"{REPAIRED_PREFIX}{layout.active_file}")

    want = launchers.render(layout)
    if not layout.launcher.is_file() or layout.launcher.read_bytes() != want:
        _write_launcher(layout)
        out(f"{REPAIRED_PREFIX}{layout.launcher}")

    unfixed += _repair_addin(layout, installed, out)

    for s in installed.skills:
        target = s.tree.path
        if not target.exists():
            source = layout.skills_source(version) / s.name
            if (source / "SKILL.md").is_file():
                subs = _substitutions(layout, version, s.client)
                outcome, _record = sk.install(target, sk.render(source, subs), None)
                if outcome is sk.Outcome.KEPT_UNMANAGED:
                    unfixed.append(_LINK_NOTE.format(path=target))
                else:
                    out(f"{REPAIRED_PREFIX}{target}")
            else:
                unfixed.append(f"No skill source in {source} to repair {target} from.")
        elif not sk.is_owned_unmodified(s.tree):
            out(f"Kept your edited skill {target}.")
    for issue in unfixed:
        out(issue)
    if not unfixed:
        out("The installed kit files are intact.")
    return unfixed


def _repair_addin(
    layout: Layout, installed: Installed, out: Callable[[str], None]
) -> list[str]:
    """Rewrite the add-in files the kit recorded; leave any other file alone."""
    addin = installed.addin
    files = dict(addin.files)
    if matches(addin.path, files):
        return []
    source = layout.release_addin(installed.version)
    if not source.is_dir():
        return [f"No add-in copy in {source} to repair {addin.path} from."]
    manifest = _manifest(addin.path)
    if manifest is not None and manifest.get("id") != ADDIN_ID:
        return [f"{addin.path} is not the kit's add-in; left unchanged."]
    if not matches(source, files):
        return [
            f"The add-in copy in {source} is damaged. Run 'Set up Toolpath CAM Kit' "
            "again from the download."
        ]
    for rel, digest in sorted(files.items()):
        target = addin.path / rel
        if not target.is_file() or sha256_file(target) != digest:
            atomic_write(target, (source / rel).read_bytes())
            out(f"{REPAIRED_PREFIX}{target}")
    return []


def uninstall(env: Env, *, remove_credentials: bool) -> list[str]:
    """Remove the kit's files. Workspaces and edited skills stay. Returns leftovers."""
    recover(env)
    layout, out = env.layout, env.out
    installed = read_installed(layout.installed_file)

    # The credential code lives in the runtime about to be removed: run it first.
    if remove_credentials:
        from camkit import auth

        try:
            removed = auth.clear_key()
            out("Removed the stored API key." if removed else "No stored API key.")
        except CamKitError as e:
            out(f"Couldn't remove the stored API key: {e.message}")
    else:
        out(
            "Any stored Toolpath API key stays in the system keychain. "
            "Uninstall with --remove-credentials to remove it too."
        )

    leftovers: list[str] = []
    for s in installed.skills if installed else ():
        outcome = sk.remove(s.tree)
        if outcome is sk.Outcome.KEPT_EDITED:
            out(f"Kept your edited skill {s.tree.path}.")
        elif outcome is sk.Outcome.KEPT_UNMANAGED:
            out(_LINK_NOTE.format(path=s.tree.path))
        else:
            out(f"Removed {s.tree.path}")

    if installed is not None:
        addin: Path | None = installed.addin.path
    elif custom_root(env):
        addin = None  # a scratch root never owned the user's real add-in
    else:
        found = find_addins_dir(layout.platform, env.home, env.environ)
        addin = found.path / ADDIN_NAME if found else None
    if addin is not None and addin.exists():
        if addin_is_ours(addin):
            remove(addin)
            out(f"Removed {addin}")
            out("If Fusion is open, quit it: the add-in stays loaded until then.")
        else:
            leftovers.append(f"{addin} is not the kit's add-in; left unchanged.")

    for path in (
        layout.launcher,
        layout.active_file,
        layout.installed_file,
        layout.journal_file,
        layout.backup_dir,
        layout.releases,
        *layout.runtime_dirs,
    ):
        try:
            remove(path)
        except OSError:
            leftovers.append(f"Couldn't remove {path} (in use?); delete it by hand.")
    for folder in (layout.bin_dir, layout.root):
        with contextlib.suppress(OSError):
            folder.rmdir()  # only when empty: workspaces keep the root
    if layout.workspaces.exists():
        out(f"Kept your CAM jobs in {layout.workspaces}")
    for line in leftovers:
        out(line)
    out("Toolpath CAM Kit is uninstalled.")
    return leftovers


def status(env: Env) -> dict[str, object]:
    """Install state as plain JSON data (no secrets)."""
    layout = env.layout
    installed = read_installed(layout.installed_file)
    try:
        active: str | None = read_active(layout.active_file)
    except CamKitError:
        active = None
    data: dict[str, object] = {
        "root": str(layout.root),
        "installed": installed is not None,
        "active_version": active,
        "interrupted_setup": layout.journal_file.exists(),
        "releases": sorted(p.name for p in layout.releases.iterdir())
        if layout.releases.is_dir()
        else [],
        "launcher": str(layout.launcher),
        "invocation": launchers.invocation(layout.launcher, layout.platform),
    }
    if installed is None:
        return data
    data |= {
        "version": installed.version,
        "previous_version": installed.previous_version,
        "pending_confirmation": installed.pending_confirmation,
        "installed_at": installed.installed_at,
        "launcher_ok": matches(installed.launcher.path, dict(installed.launcher.files)),
        "addin": {
            "path": str(installed.addin.path),
            "ok": matches(installed.addin.path, dict(installed.addin.files)),
        },
        "skills": [
            {
                "client": s.client,
                "name": s.name,
                "path": str(s.tree.path),
                "state": "missing"
                if not s.tree.path.exists()
                else "ok"
                if sk.is_owned_unmodified(s.tree)
                else "edited",
            }
            for s in installed.skills
        ],
    }
    return data
