# 0002. Reuse pinned Fusion-Essentials host handlers, assembled at build

Status: Accepted

## Context

The upstream project Fusion-Essentials (branch `MCP-Server`) already implements CAM edits, typed
entity resolution, main-thread dispatch, postconditions and toolpath diagnostics. Upstream records
live testing on Windows Insider builds and calls macOS and the ordinary release channel unverified.

## Decision

- Pin one upstream commit (`packaging/upstream.toml`: commit, archive SHA-256, and a SHA-256 for
  every file used).
- At build, `packaging/assemble_addin.py` downloads the archive, verifies it, and copies only the
  import closure of the registered tools under its original folder layout. Upstream files never
  live in git.
- Toolpath files in `fusion-addin/ToolpathCAMKit/` are overlaid: the entry point, the manifest, a
  package marker `commands/__init__.py` (it replaces upstream's command sweep), and `camkit_host/`.
- Registration is an explicit list: 25 upstream tools plus 17 `kit_*` handlers (14 when this was
  decided; the executor and the probe came later). Nothing is swept. Amended below.
- The kit subclasses upstream's HTTP handler to require the bearer token, and passes a job store
  that writes nothing.
- A reviewed patch series may live in `fusion-addin/patches/`. It is empty today.
- The MIT and Apache licenses and the third-party notices ship in the add-in.

## Consequences

- Upgrading upstream means re-pinning, recomputing the digests, re-checking the closure and
  repeating the live smoke on each supported OS.
- Upstream was unverified on macOS. The kit's live runs on macOS arm64 with Fusion 2706.1.17 are
  the evidence we have.
- Upstream behavior leaks through. Example: `doc_save` prefixes saved descriptions with
  "[AI agent]".
- Where upstream omits a typed fact, the kit adds a narrow `kit_*` handler instead of patching.

## Amendment (2026-11-30): least privilege

The host runs inside Fusion, unsandboxed, so every registered tool is reachable by any agent that
can reach loopback, whatever its own sandbox allows.

- `design_export` (writes and overwrites any path) and `doc_insert_import` (reads any local CAD file)
  are no longer registered or packaged; nothing used them. `find_geometry` is dropped too (unused).
- The modelling and document tools only `examples/fixture/create_plate.py` uses (`doc_new`,
  `doc_save_as`, `sketch_create`, `sketch_add_geometry`, `model_extrude`, `model_create_component`,
  `assembly_move`) are registered only in development builds, and their
  modules ship only there (`[closure].dev_roots`, `[dev_files]` in `upstream.toml`).
- A release serves 33 tools: 15 upstream (`doc_get`, `doc_save`, `view_switch_workspace`,
  `sys_get_selection`, 11 `cam_*`) and 18 `kit_*`. A development build serves 41.
- Superseded for code execution by [0012](0012-flexible-fusion-python.md) (2026-12-01):
  `kit_python` serves agent Python in every build (34 tools; a development build still 41, as
  `kit_dev_exec` is gone). Adding `kit_exec_notes` made it 35 and a development build 42; the
  count is in `tests/fusion/test_fusion_addin_artifact.py`.
- `kit_capture` creates only a new STEP file inside `<kit root>/workspaces`, in a folder reached
  without links or `..`, as `kit_post` writes only into a workspace's `artifacts` folder.
