# Architecture

How the kit is built, what each part owns and where state lives. For what works today, see the
[overview](overview.md). For the reasons behind each choice, see the [decisions](decisions/README.md).

## Layers and ownership

```text
agent (Claude Code / Codex)
  |  shell, skills                         camkit.install     setup, repair, uninstall
  v                                        skills/            four skills and their recipes
camkit launcher  ->  external Python       packaging/         plugin tree, ZIP and add-in assembly
  |                                        camkit.cli         commands, JSON output, exit codes
  v
camkit.workspace   one job per saved design: capture, shop inputs, preview,
  |                apply, verify, reconcile, maps
  +--> camkit.engine      Toolpath Engine over HTTPS (released Python SDK)
  +--> camkit.cam_export  read the plan's CAM export, translate passes (pure)
  +--> camkit.maps        Toolpath <-> Fusion joins with evidence (pure)
  +--> camkit.verify      check motion against the part (pure)
  +--> camkit.fusion      typed client for the Fusion add-in (loopback HTTP),
  |                       kit_python with preflight, receipts and ledger
                          |
                          v
                       Fusion add-in (ToolpathCAMKit) in Fusion's own Python
```

| Part                | Runs in                         | Owns                                                                                                                                | Does not do                                           |
| ------------------- | ------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| `camkit.engine`     | external Python                 | Key resolution, SDK calls, receipts and replay, decoding into frozen records, plan comparison, shortfalls                           | Talk to Fusion. It runs with Fusion closed.           |
| `camkit.fusion`     | external Python                 | Discovery, authenticated transport, typed reads and writes, mm units, document handles, `python()` with preflight, API index        | Call the Engine. It needs no API key.                 |
| Fusion add-in       | Fusion's embedded Python (3.14) | Live `adsk` objects, main-thread dispatch, per-call document and revision guards, `kit_python` and the `kit` helpers                | Hold state or make network calls (first-use setup aside). |
| `camkit.cam_export` | external Python                 | Reading the CAM export archive, translating each pass into Fusion operation specs (strategy, parameters, selections)                | Call the Engine or Fusion.                            |
| `camkit.maps`       | external Python                 | Region, feature, action, operation, setup and tool joins in both directions, with evidence and confidence; staleness keys           | Call the Engine or Fusion. The workspace feeds it.    |
| `camkit.verify`     | external Python                 | Gouge, uncut and contact checks of CAM export and posted motion against the analysis mesh                                           | Call the Engine or Fusion.                            |
| `camkit.workspace`  | external Python                 | Workspace identity, captures, shop inputs, preview, apply, verify, reconcile, maps cache, `Workspace.active()`                      | Start a model. Delete customer content.               |
| `camkit.cli`        | external Python                 | `camkit` commands, `--json` envelope, exit codes, sandbox diagnosis                                                                 | Hold logic. It calls the layers above.                |
| `camkit.install`    | external Python                 | Setup, repair, uninstall, status, launchers, skill copying                                                                          | Touch workspaces.                                     |
| `skills/`           | the agent                       | What the agent should do and say, and the recipes it runs                                                                           | Matching math, retries, limits. Those stay in Python. |
| Shared              |                                 | `camkit.geometry` (`Vec3`, `Frame`, `RigidTransform`), `camkit.ids`, `camkit.errors`, `camkit._json`, `camkit.paths`, `camkit.auth` |                                                       |

Dependency direction: `workspace` imports `engine`, `fusion`, `cam_export`, `maps` and `verify`. `engine` and
`fusion` import only the shared modules and never each other. The Engine SDK's types stay inside `camkit.engine`.
Autodesk types stay inside the add-in. Lengths are mm everywhere outside Fusion. Any other number
names its unit (`_deg`, `_rpm`, `_mm_per_min`).

The public Python entry point is `from camkit import Workspace`. `Engine.open()` and
`Fusion.connect()` work alone.

## Process boundaries

```text
agent --shell--> camkit (launcher script)
                   reads <root>/active.json, runs <root>/releases/<v>/venv python -I -m camkit
                      |
                      |  1. read <root>/runtime/instances/<uuid>.json   (port, token)
                      |  2. HTTP 127.0.0.1:<port>   Authorization: Bearer <token>
                      v
                 add-in HTTP server (thread)  --task manager-->  Fusion main thread
                                                                  adsk API
camkit.engine --HTTPS--> Toolpath Engine (api.toolpath.com, or TOOLPATH_API_URL), key from env or OS keychain
```

- The add-in binds `127.0.0.1` with an OS-assigned port. It writes one discovery record per Fusion
  session and removes it on stop.
- Every route requires `Authorization: Bearer <token>`, checked in constant time before dispatch.
  The upstream origin check stays.
- The client talks only to the discovered loopback socket. It ignores environment proxies, follows
  no redirects and sets a timeout on every request (2 s to connect; 90 s to read, longer than the
  host's 30 s main-thread budget so the host reports its own timeout first).
- The Engine key is held only by `camkit.engine`. It is never sent to Fusion and never written to
  receipts, logs or workspaces.
- The wire format is MCP JSON-RPC `2025-03-26` (`initialize`, `tools/call`). Results come back as
  `content[0].text` JSON. The client checks the HTTP status, JSON-RPC errors and `isError`.
- `GET /camkit/hello` (authenticated) returns the protocol major and minor, add-in version, Fusion
  build, embedded Python version, instance UUID, tool names, the dev flag and the folder of the
  build's API definition files. The client requires the same protocol major (currently 1).
- Writes carry `expect_document=<session handle>`. The add-in re-checks it inside the main-thread
  callback, so a tab switch cannot slip in after a client-side check. Body-level writes also
  re-check the body revision and placement there.
- The public handle is `<instance uuid>/<session handle>`. It names one Fusion session and one
  document in it.

## Patterns

The patterns the code follows. Add one here once it is agreed and in the code.

- **Functional core, thin Fusion shell.** Everything that can run without Fusion does, and is
  unit-tested; only the add-in touches `adsk`. `camkit.cam_export` reads and translates the export,
  `camkit.maps` and `camkit.verify` join and check, all without Fusion;
  `camkit_host/kit_exec.py` alone builds operations in Fusion, and tests run it against fakes.
- **One facade per side.** Scripts call `Workspace` (`preview`, `apply`, `check_motion`,
  `fix_flagged`, `maps`) and `Fusion` (`prepare_setup`, `execute_operation`, `python`), which hide
  the call sequence, retries, waiting and read-back. A recipe never strings host tools together.
- **Recorded stages.** Each stage records what it made in the workspace (receipts, content-addressed
  artifacts, `state.sqlite3`) and the next reads it from there, so any stage reruns alone and a
  timed-out or interrupted call loses nothing and pays nothing twice.
- **Typed records at the boundary.** Every payload from the Engine, the CAM export or the add-in is
  decoded once into frozen dataclasses (`decode`), and refused with a code when it does not fit.
  Nothing past the boundary handles raw JSON.
- **Worker thread with a custom-event hand-off.** Long work in the add-in (first-use setup) runs on
  a worker thread that calls no `adsk` UI; it fires a custom event with a JSON payload, and every
  Fusion UI call happens in that event's handler on the main thread.
  `fusion-addin/ToolpathCAMKit/camkit_host/kit_ui.py`.
- **Adapter.** The chat panel reads one stream format, Claude Code's stream-json. The Bedrock
  agent speaks it too, so the panel runs either backend unchanged.
  `fusion-addin/ToolpathCAMKit/camkit_host/chat/bedrock_agent.py`.

## Data flows

### Ask a question (local, free)

```mermaid
sequenceDiagram
    participant A as Agent
    participant C as camkit context
    participant H as Add-in
    A->>C: camkit context --json
    C->>C: read discovery records, probe each with hello
    C->>H: kit_context
    H-->>C: document, selection, eligible targets
    C-->>A: {"ok": true, "data": {... "document": "<handle>"}}
```

No workspace is created. No Engine request is made. No file is written.

### Plan (metered)

```mermaid
sequenceDiagram
    participant A as Agent
    participant S as Recipe script (camkit run)
    participant W as Workspace (SQLite)
    participant H as Add-in
    participant E as Engine
    A->>S: camkit run --document H --save-as plan.py -
    S->>W: resolve DataFile id, create or resume workspace
    S->>H: kit_capture (STEP export), checks revision and placement
    S->>W: archive STEP by SHA-256, record capture
    S->>E: create part, upload STEP, analyze (receipt first)
    S->>H: document tool library JSON
    S->>E: upload library, plan (receipt first)
    E-->>S: report, plan
    S-->>A: shortfalls and comparison (stdout), recipe path (stderr)
```

Receipts commit the idempotency key before each metered request. Repeating the script reattaches
to recorded jobs and spends nothing.

### Apply (writes Fusion)

```mermaid
sequenceDiagram
    participant S as Script
    participant E as Engine
    participant W as Workspace (SQLite)
    participant H as Add-in
    S->>E: CAM export of the plan (unmetered read; calculated only by job.calculate_toolpaths)
    S->>H: read tools, owned operations (no writes)
    S->>S: translate every pass, bind tools, join actions, build preview
    Note over S: preview.ready, preview.blocked. Nothing written yet.
    S->>W: revalidate, record the setup mutation as pending
    S->>H: kit_exec_prepare (owned setup, hidden helper geometry, selections drawn)
    S->>W: per pass operation: record the mutation as pending
    S->>H: kit_exec_operation (tool verified, writes, select, stamp, read back, moved before the next kit pass if one is there)
    S->>W: record applied, native ids, verified values
    S->>H: cam_generate, follow cam_get_status, kit_exec_toolpath_stats
```

Every host write is guarded by `expect_document`. A partial failure reports which steps landed.
Nothing is deleted.

## Where state lives

```text
<kit root>/                           ~/Library/Application Support/Toolpath/CAMKit
                                      %LOCALAPPDATA%\Toolpath\CAMKit
  active.json  installed.json         active version; kit-owned files with digests
  bin/camkit[.cmd]                    stable launcher
  releases/<v>/{project,venv,addin}   one folder per installed version
  python/ python-bin/ uv-cache/       uv-managed CPython and cache
  uv/<uv version>/uv                  the pinned uv first use downloaded
  runtime/instances/<uuid>.json       discovery records (0700 dir, 0600 files)
  runtime/addin.log                   add-in start and stop failures
  runtime/bootstrap.log               first-use setup's command output
  workspaces/fusion/<sha256 of DataFile.id>/
    shop.toml                         your inputs; never created by the kit
    recipes/<sha256>/<name>.py        saved job scripts
    artifacts/<sha256>.<ext>          captured STEP, library snapshots
    .camkit/state.sqlite3             all kit state (WAL)
    .camkit/write.lock                OS file lock: one process writes to Fusion at a time
    .gitignore
```

`CAMKIT_HOME` overrides the kit root (tests and development). The add-in computes the same path
independently because it cannot import the kit.

`state.sqlite3` (schema version 7, migrated forward in one transaction; a newer file is refused with
`schema_too_new` before any write):

| Table                           | Holds                                                                                              |
| ------------------------------- | -------------------------------------------------------------------------------------------------- |
| `workspace`                     | One row: workspace id, host, `DataFile.id`, first document name                                    |
| `captures`                      | Document version, occurrence, body revision, placement, export settings, STEP SHA-256 and path     |
| `shop_provenance`               | What each measured shop input (stock, frame) was recorded against                                  |
| `bindings`                      | Plan, action, library digest, mapping version and the measured evidence                            |
| `mutations`, `mutation_history` | Logical identity (pass key), current action id, mutation UUID, state, native ids, verified values  |
| `claims`                        | Short local claims that arbitrate concurrent processes                                             |
| `library_snapshots`             | The exact tool-library bytes a plan was uploaded from                                              |
| `exemplar_profiles`             | Unused since schema 6 (kept, never dropped)                                                        |
| `maps`                          | Cached analysis mesh digest, region-to-face matches and built maps, keyed by their inputs          |
| `engine_receipts_v1`            | Engine receipts: fingerprint, idempotency key, request body, state, job and resource ids           |
| `python_calls`                  | `kit_python` ledger: code, SHA-256, mode, args, document, outcome, receipt; written before sending |

Every method opens a connection, runs one short transaction and closes it. No transaction is held
across a network or Fusion wait. Writes to Fusion from one workspace are serialized by
`.camkit/write.lock` (flock, or msvcrt on Windows): apply, `reconcile` and `release_missing` hold
it for their whole run. The OS drops it when a process dies, so a `pending` record found under the
lock was left by a run that is gone. A lock held past the timeout gives `workspace_locked` and
writes nothing.

## Identities and what keys them

| Identity                                      | Scope                                                                                   | Keys                                                                                                                                                                                          |
| --------------------------------------------- | --------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `DataFile.id`                                 | Fusion lineage of a saved design. Stable across rename, version, reopen.                | The workspace folder (SHA-256)                                                                                                                                                                |
| Document handle `<instance>/session:<hex>`    | One Fusion session and document                                                         | `expect_document` guards. Dies with the session.                                                                                                                                              |
| Capture                                       | Document version, occurrence path, body name, body revision, placement, export settings | STEP artifact (SHA-256). An unchanged revision reuses the oldest archived STEP, because exports differ in header time.                                                                        |
| Part, report, `preparationId`, kernel version | Engine                                                                                  | Region numbering. A plan joins a report only when preparation and kernel match.                                                                                                               |
| Receipt fingerprint                           | Origin, org, key id, source digest, operation, canonical request, `MAPPING_VERSION`     | One metered unit of work                                                                                                                                                                      |
| Feature id / feature tag                      | Report feature UUID (datasheets) / hex tag (plans)                                      | Tags are stable within one kernel version only                                                                                                                                                |
| `ActionId`, `ToolKey`                         | One plan                                                                                | Plan-scoped. New plans get new ids.                                                                                                                                                           |
| Logical id of a native edit                   | `<plan id>/setup/<idx>` or `<plan id>/setup/<idx>/<pass key>`                           | Ownership attribute and the unique mutation row (workspace, capture target, plan, setup index, pass key); the action id is a mutable attribute ([0011](decisions/0011-broad-native-apply.md)) |
| Mutation UUID                                 | One dispatch                                                                            | Ownership attribute `mutation_id`                                                                                                                                                             |
| Native operation id                           | Fusion `operationId`, per document                                                      | Read-back, reconcile                                                                                                                                                                          |
| Face reference                                | (occurrence path, body revision, face index)                                            | Re-resolved by the host. Valid for one body revision.                                                                                                                                         |

Fusion entity tokens are never compared across sessions.

## Security model

- Loopback only. The add-in binds `127.0.0.1`. The client connects nowhere else.
- A random 32-byte URL-safe token per add-in start, held in the discovery record and in memory.
  Missing or wrong tokens get 401 before any dispatch.
- The discovery directory is mode 0700 and each record 0600, written atomically. On Windows the
  add-in sets no explicit ACL: the files inherit the user profile's permissions, which has not been
  checked on Windows. The original plan called for a user ACL.
- The API key resolves from an explicit argument, then `TOOLPATH_API_KEY`, then the OS keychain
  (macOS Keychain, Windows Credential Manager). `camkit auth set` reads it with a hidden prompt.
  The key never goes through arguments, files, logs or Fusion. `doctor` prints the key's identity
  fields that the API returns, not the key.
- The Engine client is the only holder of the key. Presigned uploads use the SDK's helper, which
  opens its own client and sends no key. Opening an Engine sets the `httpx` and `httpcore` loggers
  to WARNING, because their INFO logs carry presigned URLs.
- Logs carry operation, duration and resource ids. CAD, tool-library contents, keys, presigned URLs
  and raw bodies are not logged.
- No MCP registration and no changes to shell profiles, PATH or agent permission settings.
- Agent sandboxes: `loopback_denied` and `filesystem_denied` name the denied resource so the agent
  can ask the user. The skills tell the agent to stop rather than work around a denial.
- `kit_python` (every build, [0012](decisions/0012-flexible-fusion-python.md)) runs agent Python
  with the full `adsk` API and Fusion's file access: anything the user can do in Fusion. It sits
  behind the token, runs in a fresh namespace per call, returns a receipt of what changed, is
  recorded in the workspace ledger before it is sent, and is checked by the client's preflight
  (API names and hazards) first. A write needs `expect_document`. Fusion runs unsandboxed, so an
  agent's own permission prompt for `camkit run` is the gate that matters.
- The typed tools keep their confinement: no upstream tool reads or writes arbitrary files
  (`design_export` and `doc_insert_import` are not packaged; `kit_python` can, so the token is the
  boundary), `kit_capture` creates only a new STEP
  file inside `<kit root>/workspaces`, and `kit_post` writes only into a workspace's `artifacts`.
- A development build adds the modelling and document tools the fixture script uses, only when a
  `.camkit-dev` marker exists. `doctor` warns if a release install answers with a development add-in.

## Upstream host dependency

The add-in reuses the main-thread task manager, the HTTP/JSON-RPC server, entity resolution and CAM
tools from Fusion-Essentials, pinned to one commit. `packaging/upstream.toml` holds the archive
digest, the import-closure roots and a SHA-256 for each of the 68 Python files a release uses
(`[files]`), the 10 more a development build adds (`[dev_files]`), the one data file and the license
files. Assembly refuses a mismatch and refuses a file list that differs from either closure. There
is no patch folder; the assembler applies `fusion-addin/patches/*.patch` if one appears. See
[0002](decisions/0002-pinned-fusion-essentials-host.md).

Registered tools, listed in `camkit_host/registration.py` (`camkit doctor --json` shows how many a
running add-in serves): a release build serves the upstream tools (`UPSTREAM_TOOLS`: `doc_get`,
`doc_save`, `view_switch_workspace`, `sys_get_selection` and the `cam_*` tools) and the `kit_*`
tools. A development build adds the tools of `DEV_UPSTREAM_TOOLS` (`doc_new`, `doc_save_as`,
`sketch_create`, `sketch_add_geometry`, `model_extrude`, `model_create_component`,
`assembly_move`). The `kit_*` tools are context, capture, faces, probe (nearest face to points), two tool library reads, operation read and list, setup read,
owned-object listing, ownership marking, tool library import, setup create, post (`kit_post`), and
the executor: `kit_exec_prepare` (which also completes an adopted setup by id),
`kit_exec_operation`, `kit_exec_notes` (the kit's Manual NC notes in a setup),
`kit_exec_toolpath_stats` and `kit_exec_cleanup`, and `kit_python` (agent Python
with the `kit` helpers of `camkit_host/kit_helpers.py`).

## Packaging and installation layout

- `packaging/assemble_addin.py` builds `build/addin/ToolpathCAMKit/`. `--dev` adds the marker
  and the fixture's modelling tools. `--install` copies it into the detected Fusion AddIns folder.
- `packaging/build_dist.py --platform {macos-arm64,windows-x64}` builds `dist/` with the ZIP and a
  `.sha256`. The ZIP holds `Set up Toolpath CAM Kit.{command,cmd}`, `uv/`, `project/` (tracked files
  only), `wheel/`, the add-in, licenses, `VERSION` and `bundle.json`. Package version, `camkit.__version__`
  and the add-in manifest must agree. The lock must be current. The uv archive is checked against
  its published digest and the pin.
- `packaging/build_dist.py --tree` builds `dist/vibe-kit/` and `vibe-kit-<version>.zip`: the
  Claude Code plugin (`bin/camkit`, the skills rendered for it, a session-start hook), with the
  add-in folder `ToolpathCAMKit/` inside. That folder carries `kit/` (`bundle.json`, the wheel, the
  locked project, the uv pins) and no uv binary. `--folder` builds the add-in folder alone. The
  release workflow attaches the ZIP to a GitHub release and opens a pull request that points
  `.claude-plugin/marketplace.json` at it. See [0014](decisions/0014-two-installs.md).
- First use: the add-in (after the user agrees) or the plugin's `bin/camkit` runs
  `camkit_host/bootstrap.py`, which downloads the pinned uv, checks its digest, installs the kit's
  Python, packages and wheel into `releases/<v>/`, and runs setup. The add-in's folder is used in
  place; the plugin copies the add-in into Fusion's add-ins folder and leaves Claude Code's skills
  to the plugin.
- Setup installs the kit, the add-in (`ToolpathCAMKit`, manifest id fixed) into the per-user Fusion
  `API/AddIns` folder (`Autodesk Fusion` first, then the legacy `Autodesk Fusion 360`) unless it is
  used in place, the launcher and the four skills (`camkit install-skills` updates them later). See
  [0003](decisions/0003-per-user-install.md).
- Add-in on load: `runOnStartup` is true. Start and stop outcomes go to `runtime/addin.log`,
  because Fusion shows failures only in its Text Commands panel.

## Error codes

Every kit failure has a stable `code`. With `--json` a command prints `{"ok": false, "error":
{"code", "message", "choices"}}` and exits 2 for invalid input, 1 for other failures (`run` exits
with the script's status). The tables list the codes an agent meets. Per-item outcomes (a blocked
pass, an ambiguous face) are returned as records, not raised. A code not listed here is a data or
programming error: report the code and message.

### Command line and install

| Code                                                                                                             | Meaning                                                                                | Agent does                                                          |
| ---------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- | ------------------------------------------------------------------- |
| `invalid_arguments`, `script_not_found`, `invalid_recipe_name`                                                   | Bad command line, no script at that path, or a `--save-as` name that is not `*.py`     | Fix the call.                                                       |
| `terminal_required`                                                                                              | `auth set` was run without a terminal                                                  | The user runs it in their own terminal, or sets `TOOLPATH_API_KEY`. |
| `confirmation_required`                                                                                          | `uninstall` or `install-skills` without `--yes` and nobody to ask                      | Ask the user, then pass `--yes`.                                    |
| `no_skills`                                                                                                      | `install-skills` found no skills in the active release                                 | Run setup again from a fresh download.                              |
| `api_not_found`, `api_defs_missing`                                                                              | `camkit api show` found no such name, or no Fusion API definition files                | Use the suggestions or `camkit api search`; install Fusion.         |
| `fusion_not_installed`, `fusion_start_timeout`                                                                   | `fusion start` found no Fusion, or the add-in did not answer in time                   | Install Fusion; ask the user to look for a dialog.                  |
| `not_installed`, `release_missing`, `self_check_failed`, `version_mismatch`, `bundle_invalid`, `invalid_version` | No install, or the release's runtime or download is missing, broken or another version | Run setup again from a fresh download.                              |
| `repair_incomplete`, `uninstall_incomplete`                                                                      | Some files could not be restored or removed (the message lists them)                   | Report the paths.                                                   |
| `addin_conflict`, `fusion_addins_not_found`, `addins_dir_missing`                                                | A foreign `ToolpathCAMKit` folder, or no Fusion add-ins folder                         | Report. The user moves the folder or passes `--addins-dir`.         |
| `addin_already_installed`, `addins_dir_in_place`, `dev_addin`                                                    | The other install kind's add-in is present, `--addins-dir` with `--addin-in-place`, or a development add-in folder | Report. The user removes the other add-in and runs `camkit uninstall` first. |
| `targets_required`, `invalid_skills_dir`                                                                         | A non-default `CAMKIT_HOME` without explicit folders, or a relative `CLAUDE_CONFIG_DIR`| Pass `--addins-dir`, `--claude-skills-dir`, `--codex-skills-dir`.   |
| `keyring_unavailable`, `auth_unavailable`, `empty_api_key`, `invalid_api_key`                                    | The keychain cannot store the key, or the typed key is empty or malformed              | Set `TOOLPATH_API_KEY` instead.                                     |
| `internal_error`, `os_error`                                                                                     | An unexpected exception or OS error (the message names it)                             | Report it.                                                          |

### Connection and document

| Code                                   | Meaning                                                                  | Agent does                                                                                       |
| -------------------------------------- | ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------ |
| `fusion_unavailable`                   | No add-in answers (Fusion closed, add-in not running)                    | Run `camkit fusion start`; then `doctor` if it still fails.                                      |
| `choose_instance`                      | Several Fusion sessions answer                                           | Show `choices`, ask which, rerun with `--instance`.                                              |
| `host_incompatible`                    | The add-in speaks another protocol major                                 | Tell the user to update the kit and restart Fusion.                                              |
| `host_unauthorized`                    | The add-in refused the token                                             | Restart the add-in (the record is stale).                                                        |
| `host_timeout`                         | The add-in did not answer in time. A write may or may not have happened. | Read state first. Do not retry a write blindly.                                                  |
| `host_busy`                            | Fusion was busy and the call never started. Nothing changed.             | Retry once Fusion is idle.                                                                       |
| `host_error`                           | The add-in returned an error without its own code                        | Report the message.                                                                              |
| `loopback_denied`, `filesystem_denied` | The agent's sandbox blocked localhost or a folder                        | Name the resource from the error. Ask via the client's permission prompt. Do not work around it. |
| `no_active_design`                     | No design is open                                                        | Ask the user to open one.                                                                        |
| `save_required`                        | The design was never saved, so it has no durable identity                | Ask once to save. Local reads still work.                                                        |
| `stale_document`                       | The pinned document is no longer active                                  | Rerun `context`. Confirm the design. Nothing was written.                                        |
| `choose_target`, `unknown_target`      | Several or no eligible single-solid targets                              | Show the targets. The user selects one in Fusion.                                                |
| `revision_changed`, `capture_changed`  | The body or its placement changed since the read or during export        | Capture again.                                                                                   |

### Fusion Python (`kit_python`)

| Code                                                                           | Meaning                                                                                                | Agent does                                                                                       |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------ |
| `preflight_blocked`                                                            | Static checks found an unknown API name or a blocking hazard; nothing was sent                         | Fix the code. Only with the user's acceptance of the named risk: `preflight='warn'` or `'off'`.  |
| `document_required`                                                            | `mode='write'` without a document handle                                                               | Pass the job's document (`job.fusion_python` does).                                              |
| `command_dialog_open`                                                          | A write while a Fusion command dialog is open; nothing ran                                             | Ask the user to finish or cancel it.                                                             |
| `python_error`, `python_syntax_error`, `python_timeout`, `result_not_jsonable` | The code raised, did not compile, ran past `timeout_s`, or `result` is not JSON (returned as a result) | Read the traceback and the receipt; fix and rerun.                                               |
| `read_mode_violation`                                                          | `mode='read'` code changed the document (returned as a result; nothing undone)                         | Tell the user what the receipt shows changed.                                                    |
| `fusion_crashed`                                                               | Fusion quit during the call; the ledger row is `indeterminate`                                         | Tell the user. `camkit fusion start`, reopen and check the document, read `job.python_ledger()`. |
| `fusion_unresponsive`, `fusion_blocked`, `python_reply_lost`                   | Alive but silent, two timeouts in a row (a dialog), or the reply was lost                              | Ask the user to look at Fusion; read state before any retry.                                     |

### Engine

| Code                                                                               | Meaning                                                                                            | Agent does                                                                        |
| ---------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| `missing_api_key`                                                                  | No key in the argument, environment or keychain                                                    | User runs `camkit auth set` or sets `TOOLPATH_API_KEY`. Never ask for it in chat. |
| `<state>_api_key` (for example `expired_api_key`)                                  | 401: the key is invalid, revoked or expired                                                        | Same.                                                                             |
| 403 (`AccessError`)                                                                | The key lacks access (analysis and planning need DFM access)                                       | Report the route.                                                                 |
| 402 (`PaymentError`)                                                               | Credits, quota or spend limit                                                                      | Tell the user. Do not retry.                                                      |
| `invalid_base_url`                                                                 | `TOOLPATH_API_URL` is not https (plain http only for localhost)                                    | Fix or unset it.                                                                  |
| `transport`, `timeout`, `job_wait_interrupted`, `upload_failed`, `download_failed` | Connection lost or wait interrupted                                                                | Rerun the same script. It reattaches and does not pay again.                      |
| `job_failed`                                                                       | The job definitely failed (`reason` such as `stale_regions`)                                       | Report ids. A new attempt needs `refresh=True` and the user's go.                 |
| `indeterminate`                                                                    | An unkeyed request's outcome cannot be established                                                 | Report. Start anew only if the user asks.                                         |
| `would_spend`                                                                      | `reuse_only` refused a call that would queue metered work or an upload                             | Say the spend. With the user's go, rerun with `--go` (or plan first).             |
| `direction_not_candidate`, `direction_ambiguous`, `plan_widened`                   | The report lacks that direction, several match, or the plan added setups outside `only_directions` | Offer a new analysis with `directions=[...]`. Never widen silently.               |
| `non_unit_direction`, `too_many_directions`                                        | A direction to add is not a unit vector, or the part would have more than 12 added                 | Normalize it. Add only what the request needs; an added direction stays.          |
| `choose_plan`, `no_recorded_plan`                                                  | Several plans of the part's current analysis are recorded (choices list them), or none is          | Ask which plan the user approved; pass its id with `--plan`. Plan first if none.  |
| `unknown_plan`, `plan_report_changed`                                              | No recorded plan has that id, or it was made before directions were added to the part              | Use an id the error lists. After an add, plan again.                              |
| `choose_library`                                                                   | No `[library]`, and the open document has no tools or no Manufacture data (choices list libraries) | Ask which library to plan with; set `[library]` `fusion_library` and its `url`.    |
| `kernel_mismatch`, `preparation_unavailable`                                       | Plan and report disagree on kernel or preparation                                                  | Replan (metered).                                                                 |
| `cam_export_unavailable`                                                           | The plan has no CAM export (calculated before API 1.37, or a path tilts the tool)                  | Report. Those passes can't be applied.                                            |
| `cam_export_unreadable`, `cam_export_unsupported`, `cam_export_inconsistent`       | The export archive is damaged or another format version                                            | Report the plan id.                                                               |
| `mesh_unavailable`, `mesh_unreadable`, `mesh_mismatch`                             | The analysis mesh for the maps is missing or does not match the report                             | Maps fall back or say so in `missing`. Report.                                    |
| `incompatible_payload`, `decode_failed`, `identity_unavailable`, `receipt_corrupt` | The SDK or the service returned something the kit cannot read                                      | Report the route. A newer contract may be needed.                                 |
| `invalid_crib`, `invalid_library`, `empty_tool_library`, `library_unreadable`      | The tool library is unusable                                                                       | Fix the library or its source.                                                    |
| `incomparable_plans`                                                               | Two plans of different reports were compared                                                       | Compare plans of one analysis.                                                    |
| `event_loop_running`, `engine_closed`                                              | Engine used inside a running event loop, or after close                                            | Run the recipe through `asyncio.to_thread`, or reopen.                            |

Service problem codes (for example `part_not_found`, `stale_regions`, `refused_plan_spec`) pass
through as the error `code` with the HTTP status and route.

### Workspace, shop inputs, maps and apply

| Code                                                                                                             | Meaning                                                                                                                               | Agent does                                                                                                                              |
| ---------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `missing_shop_input`, `missing_shop_inputs`, `invalid_shop_inputs`, `shop_inputs_unreadable`, `invalid_<field>`  | A required value is absent or the file is invalid (message lists field paths)                                                         | Ask for the named fields. Fix `shop.toml`.                                                                                              |
| `remeasure_required`                                                                                             | The part moved or changed since stock or frame were recorded                                                                          | Ask again for those fields only.                                                                                                        |
| `identity_mismatch`                                                                                              | The folder holds another document                                                                                                     | Report. Do not touch the folder.                                                                                                        |
| `schema_too_new`, `schema_unreadable`, `state_corrupt`                                                           | The state file is from a newer kit or damaged                                                                                         | Upgrade the kit. Report.                                                                                                                |
| `workspace_locked`                                                                                               | Another process is writing to Fusion from this workspace (`write.lock`), or held the database too long                                | Retry once it finishes.                                                                                                                 |
| `toolpaths_required`                                                                                             | The plan's CAM export is not calculated yet (metered)                                                                                 | Say the cost; with the user's go run `calculate_toolpaths.py --go`.                                                                     |
| `stale_map`, `report_mismatch`                                                                                   | The maps were built for another body revision, capture or report                                                                      | Capture or analyze again, then rebuild. Do not retry.                                                                                   |
| `nothing_to_apply`, `duplicate_operation`, `mixed_previews`, `unknown_pass`, `unknown_setup`, `invalid_override` | The call named nothing, a repeat, previews of different plans, or an unknown id                                                       | Fix the call.                                                                                                                           |
| `readback_mismatch`, `readback_missing`                                                                          | Read-back disagrees with what was written                                                                                             | Report. Nothing is deleted.                                                                                                             |
| `listing_changed`                                                                                                | The CAM tree changed while it was listed                                                                                              | Retry the read.                                                                                                                         |
| `not_unresolved`, `not_a_candidate`, `not_releasable`, `still_present`, `cannot_establish`, `host_required`      | A reconcile call does not apply to that record                                                                                        | Read the message. Use `recover_uncertain_write.py`.                                                                                     |
| `unknown_library`, `unknown_mutation`                                                                            | A recipe argument names no recorded library snapshot or unresolved edit                                                               | Use an id the recipe printed.                                                                                                           |
| `mutation_conflict`                                                                                              | Another process changed the same edit record first (compare-and-set lost)                                                             | Rerun the apply. It resolves the record from Fusion.                                                                                    |
| `hold_invalid`, `hold_pass_clash`                                                                                | A hold names no setup, an unknown one or one already held, setups that are not consecutive and ascending, or a direction not of unit length; or two of its setups have the same pass | Fix the holds. With a clash, apply those setups without the hold.                                                                       |
| `adopted_differs`                                                                                                | An adopted setup or operation does not read back as the preview; kept, unstamped                                                      | Show the delta. The user corrects it in Fusion and applies again, or renames or deletes it, then releases the record and applies again. |

### Fusion add-in refusals

These arrive as the error `code`, or as an executor outcome, after a refused write. Nothing of that
write is left in the document.

| Code                                                                                                                                 | Meaning                                                                                                                                                 |                                     |
| ------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------- |
| `invalid_input`, `not_found`, `ambiguous_name`, `name_clash`                                                                         | Bad argument, unknown object, or a name shared by several objects                                                                                       |                                     |
| `no_cam_product`, `library_not_found`                                                                                                | The design has no Manufacture data, or the library URL is unknown                                                                                       |                                     |
| `tool_changed`, `tool_conflict`, `ambiguous_tool`, `missing_tool`, `invalid_library`, `preset_missing`                               | The document's tool differs from the verified one, or imports conflict                                                                                  |                                     |
| `strategy_not_entitled`, `unknown_strategy`                                                                                          | This Fusion seat may not generate that strategy, or it does not exist                                                                                   |                                     |
| `parameter_refused`, `selection_failed`, `operation_failed`                                                                          | The operation refused a parameter or selection, or could not be added                                                                                   |                                     |
| `stock_does_not_contain_model`, `stock_not_wcs_aligned`, `wcs_axis_geometry_missing`, `wcs_origin_unsupported` | The face selection, stock or WCS could not be set as asked                                                                                              |                                     |
| `helper_in_use`, `helper_geometry_present`                                                                                           | The hidden helper geometry is still used, or blocks a root-body capture                                                                                 |                                     |
| `orientation_refused`, `previous_setup_not_last`                                                                                     | Fusion refused a held operation's tool orientation (the operation is not made), or the setup to continue the stock from is not the last in the CAM tree | Report. Apply setups in plan order. |
| `name_mismatch`, `ownership_mismatch`                                                                                                | An adopted setup has another name, or carries another edit's markers                                                                                    |                                     |
| `write_failed`, `write_unverified`, `export_failed`, `unreadable`                                                                    | A write or export failed, or did not read back as written                                                                                               |                                     |

### Per-item outcomes (records, not errors)

| Set                  | Values                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Pass status and code | `ready`, `untested` (`untested_strategy`), `blocked` (`source_changed`, `missing_tool`, `tool_changed`, `library_changed`, `machine_limit`, `missing_spindle_speed`, `dependency_blocked`, `independence_unproven`), `unsupported` (`unsupported_strategy`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| Apply outcome        | `applied` (`created`, `resumed`, `confirmed`, `adopted`, `updated`, `authorized_edit`), `already_applied`, `blocked` (`dependency_blocked`, `untested_strategy`, `tool_changed`, `source_changed`, `stale_document`, `previous_setup_missing`, `setup_<status>`), `failed` (a host refusal, `readback_mismatch`, `readback_missing`, `tools_not_added`), `indeterminate` (`host_timeout`, `candidates`, `adopted_differs`), `conflict` (`manual_edit`, `proposal_changed`, `hold_changed`, `setup_changed`, `stock_chain_broken`, `later_setup_exists`, `kept_after_mismatch`, `different_plan`, `legacy_setup`, `owned_operation_missing`, `owned_setup_missing`, `ownership_mismatch`, `adopted_differs`, `record_inconsistent`, `setup_record_inconsistent`, `setup_renamed`) |
| Last kit edit        | On an applied operation whose last parameter edit Fusion refused, or that could not be read or read back differently: `code`, `expected` and `observed` values. The operation stays applied, its record holds what Fusion reads, and `verify` shows it; the next apply tries the edit again. Never a reason to delete the operation.                                                                                                                                                                                                                                                                                                                                                                                                         |
| Mutation state       | `pending`, `applied`, `blocked`, `failed`, `indeterminate`, `released`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Path state           | `valid`, `empty`, `stale`, `invalid`, `no_toolpath`, `suppressed`, `generating`, `unreadable`, `missing`, `timeout`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| Reconcile resolution | `resume`, `not_executed`, `candidates`, `conflict`, `stale_document`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| Cache state          | `cached`, `in_flight`, `would_spend`, `would_reuse_part_only`, `failed_previously`, `indeterminate`, `identity_unknown`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Map confidence       | `exact`, `high`, `medium`, `low`, `ambiguous`, `none`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |

Only `valid` shows that Fusion generated a toolpath. An `empty` path is not a success. See
[agent guide](agent-guide.md) for what to do with each outcome.
