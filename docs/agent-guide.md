# Agent guide

How an agent should use the kit. The four skills carry the step-by-step instructions and are
the source of truth for the agent:
[`toolpath-cam-plan`](../skills/toolpath-cam-plan/SKILL.md),
[`toolpath-cam-apply`](../skills/toolpath-cam-apply/SKILL.md),
[`toolpath-cam-verify`](../skills/toolpath-cam-verify/SKILL.md) (motion against the part) and
[`toolpath-fusion-python`](../skills/toolpath-fusion-python/SKILL.md) (anything else in Fusion,
through its Python API). This page explains the model behind them. Setup substitutes the launcher
path into the skills' text. The Claude Code plugin ships its own copy of the skills, which run
plain `camkit` ([0014](decisions/0014-two-installs.md)).

## The launcher

Run every command exactly as the skill writes it. Skills installed by setup (Codex, or Claude Code
after the Fusion install) use the installed launcher by its absolute path; it is not on PATH.

- macOS: `~/Library/Application Support/Toolpath/CAMKit/bin/camkit`
- Windows: `%LOCALAPPDATA%\Toolpath\CAMKit\bin\camkit.cmd`

With the Claude Code plugin, `camkit` is the plugin's `bin/camkit`, on the agent's PATH while the
plugin is enabled. It runs the installed launcher, and on first use sets the kit up first (a minute
or two; progress on stderr).

It works from any folder and needs no files in the user's project.

| Command                                                                  | Does                                                                         | Cost                        |
| ------------------------------------------------------------------------ | ---------------------------------------------------------------------------- | --------------------------- |
| `camkit context [--instance UUID] [--json]`                              | Names the open document, selection, eligible targets and the document handle | Local, writes nothing       |
| `camkit doctor [--json]`                                                 | Checks runtime, install, add-in handshake and key                            | Local, no metered work      |
| `camkit workspace --document HANDLE [--json]`                            | Creates or resumes the design's workspace and returns its path               | Local, writes the workspace |
| `camkit run [--document HANDLE] [--save-as NAME.py] SCRIPT\|- [ARGS...]` | Runs a Python script with the kit's interpreter                              | Whatever the script does    |
| `camkit auth set \| clear \| status`                                     | Stores, removes or names the source of the Engine key. The user runs `set` (it needs a terminal) or uses Set API key in Fusion. | Local                       |
| `camkit api search TEXT... \| show NAME [--json]`                        | Searches this Fusion build's API (definition files) and the `kit` helpers    | Local, no Fusion needed     |
| `camkit fusion start [--wait S] [--json]`                                | Starts Fusion if needed and waits for the add-in                             | Local                       |
| `camkit install-skills [--claude-skills-dir D] [--codex-skills-dir D] [--yes]` | Installs or updates the kit's skills; lists targets and asks unless `--yes` (required without a terminal) | Local, writes skill folders |
| `camkit repair`, `camkit uninstall`, `camkit version`                    | Maintenance                                                                  | Local                       |

With `--json` a command prints one UTF-8 object to stdout: `{"ok": true, "data": ...}` or
`{"ok": false, "error": {"code", "message", "choices"}}`. Exit status is 0, 2 for invalid input and
1 for other failures. `doctor` exits 0 and reports `healthy` and a `status` per check. `run` has no
`--json`: it exits with the script's status, and its own errors (`stale_document`,
`script_not_found`) go to stderr.

## The model

1. **Questions are local.** "What's open?", "what is selected?", "does it have CAM?" are answered by
   `context --json`. Stop there. `run <skill>/recipes/inspect_open_part.py --faces` lists tools and
   counts faces, also locally.
2. **Pin the document.** Take the `document` handle from `context` and pass it to every
   `workspace` and `run`. The handle names one Fusion session and one document. If the user
   switches tabs, the next call fails with `stale_document` instead of acting on the wrong part.
   Run `context` again at the start of each request.
3. **Planning needs a saved design.** `workspace` returns `workspace_id`, `path` and `created`. The
   same design always gives the same workspace, from any folder or agent.
4. **Scripts do the work.** The agent runs the skills' recipes, or writes ordinary Python against
   `from camkit import Workspace`. `run --document H` sets the working directory to the workspace
   and passes the handle through `CAMKIT_DOCUMENT`, so `Workspace.active()` binds that document.
5. **Print decisions, not payloads.** Collections have `summary(limit=10)`, a total count, stable ids
   and lookup by id. Do not print raw reports, plans, exports or meshes.
6. **Ask the maps, don't derive joins.** `job.maps(report, plan, source=source)` answers what a
   face, region, feature, action, operation or tool maps to, with a confidence.
7. **Python owns the math.** Translation, face matching, units, retries, waiting and read-back are in
   the kit. The agent chooses what to explore and asks the user for shop values.
8. **Nothing is out of reach.** What no typed tool covers runs as Fusion Python:
   `job.fusion_python(code, mode="read"|"write")` with the full `adsk` API, preflight checks, a
   receipt of what changed and a ledger row ([0012](decisions/0012-flexible-fusion-python.md)).
   Search the API (`camkit api search`) and try before saying something can't be done.

## Scripts and recipes

```bash
camkit run --document 'H' --save-as plan_top.py - <<'PY'
from camkit import Workspace
with Workspace.active() as job:
    source = job.capture_selected_component()
    print(source.summary())
PY
```

- `--save-as` accepts only a plain `*.py` name and stores the stdin script as
  `<workspace>/recipes/<sha256 of body>/<name>`. The saved path goes to stderr, script output to
  stdout. An edited body saves beside the old one, so every version stays rerunnable.
- Give the user the saved path. Rerun with `camkit run --document H <path>`.
- Relative script paths resolve against the caller's folder. Scripts run isolated from the
  caller's `PYTHONPATH` and, when read from stdin, from the caller's folder. A recipe imports only
  the kit and the standard library.
- Scripts that need no document (`analyze_step.py part.step`) run without `--document` and work with
  Fusion closed.
- Plan skill recipes: `inspect_open_part.py`, `part_box.py`, `tool_libraries.py`, `analyze_step.py`,
  `plan_top_first.py`, `list_features.py`, `directions.py`, `calculate_toolpaths.py`,
  `query_maps.py`, `colour_features.py`. Verify skill recipe: `check_motion.py`. Apply skill recipes:
  `apply_setup.py`, `verify_job.py`, `recover_moved_occurrence.py`, `recover_changed_library.py`,
  `recover_uncertain_write.py`. Read a recipe before running it.

## Shop inputs

`<workspace>/shop.toml` holds material, stock, workholding, the setup frame, the tool library
source, tool presets and machine limits. The kit never creates it, so a fresh workspace has none.
Never invent these values. Ask, then write the user's values and show the file. `part_box.py`
prints the part's size and placement (facts for the stock and frame questions); `tool_libraries.py`
lists Fusion's tool libraries and reads one. If the user points at an existing Fusion setup,
`job.measure_setup(source, operation_id)` reads its WCS and stock. Each input is taken from the
first of: script argument, `shop.toml`, measured setup. Fields and units:
[`shop-inputs.md`](../skills/toolpath-cam-plan/references/shop-inputs.md) and the annotated
[`shop.example.toml`](../job-template/shop.example.toml) (an example, never loaded).

| Step                    | Needs                                                                            |
| ----------------------- | -------------------------------------------------------------------------------- |
| Document question       | nothing                                                                          |
| Analysis                | the captured source                                                              |
| Plan                    | material, stock, workholding and a tool library. `[library]` can be left out only when the document has tools; a part opened from STEP has none (`choose_library`). |
| Top-only or seeded plan | the above and the frame (its `z_axis` picks the setup direction)                 |
| Apply                   | a recorded plan with calculated toolpaths. Every process value is in the export. |

`job.shop_inputs(source).missing_for("constrained_plan")` lists what is missing.
`remeasure_required` means the part moved or changed since stock or frame were recorded.

## Spending

Every new `engine.analyze`, `job.plan` and `job.calculate_toolpaths` is a metered job. Datasheets,
uploads, the analysis mesh, maps and reads of earlier results are not. The cost is a count of
Engine jobs; the kit knows no price, so none is quoted.

- The recipes that can spend (`plan_top_first.py`, `list_features.py`, `directions.py`,
  `analyze_step.py`, `calculate_toolpaths.py`) spend only with `--go`, and `--go` means nothing
  else. Without it they reuse recorded results, print the status and stop at the first metered
  step with what it costs. Run without `--go` first, tell the user the cost, and add `--go` only
  after they agree. Writes to Fusion use `--write` (`apply_setup.py`, `colour_features.py`).
- A request that states a limit ("you may spend 1 analysis, 2 plans and 1 toolpath calculation") is
  the go for steps inside it. Run without `--go` first anyway, report the cost, then spend.
- Identical inputs in a workspace reuse the recorded result. Changing one shop input replans without
  analyzing again. `refresh=True` pays again.
- In a script, `job.analysis_status(source)`, `job.plan_status(...)` and
  `job.engine.toolpaths_status(plan)` report `cached`, `in_flight`, `would_spend` and so on without
  queuing a job. `Workspace.active(reuse_only=True)` refuses any call that would spend
  (`would_spend`) before a request is sent. The apply recipes always run that way.
- Do not loop or retry metered calls. Rerunning the same script reattaches to the recorded job.
- Give long runs a long timeout. A plan can take minutes.
- A standalone `Engine.open()` keeps receipts in memory, so each run pays.
- `job.engine.analyze(source.step)` returns the part's current analysis: the newest recorded one
  that has every direction added to the part (`directions.py --add`), else the plain one. After an
  add, plans made earlier are not used again (`plan_report_changed`): plan again.

## Which plan

`plan_top_first.py` records a top-only plan and, when it leaves anything, a top-first one, and prints
`next steps use: --plan <id>`. Ask the user which they approve and pass that id as `--plan` to
`calculate_toolpaths.py`, `apply_setup.py`, `check_motion.py`, `query_maps.py`, `colour_features.py`
and the recover recipes. Without `--plan` the one recorded plan of the current analysis is used;
with several the recipe stops with `choose_plan` and lists them. `top-only`, `top-first` and `free`
state that request again from the current shop inputs. In a script:
`job.select_plan(report, choice, source=source)`.

## Preview, apply, verify

```text
context, workspace  ->  shop inputs (part_box, tool_libraries)  ->  plan (--go)  ->  user picks a plan
  ->  calculate_toolpaths --plan (--go)  ->  preview (no writes)  ->  user approves
  ->  apply --write, generate, fix what Fusion flags (one round)  ->  verify_job
  ->  check_motion --plan  ->  user saves
```

The same order is in the plan skill, since this page is not installed with the kit.

- `apply_setup.py --plan <id>` prints one preview per plan setup (`--setup N` for one) and writes
  nothing; `--write` builds it. One row per pass: status `ready`, `untested`, `blocked` or
  `unsupported`, with a code and a next step; its operations, tool, selection, every parameter with
  its origin (`export` or `override`, with `--values`) and the maps evidence. The preview lists the
  tools to add: tools the plan takes from a Fusion library are copied into the document by GUID
  first (a design with no Manufacture data gets it, as with a STEP import).
- Show the user every pass, including blocked, untested and unsupported ones. Get their go. Apply a
  subset with `--passes`. Build an untested kind only when they accept it (`--allow-untested KIND`).
- Never invent values. An override (`--edit PASS:name=value`) uses only what the user gave and is
  shown as a divergence from the export.
- Apply, rerun, hand edits and conflicts behave as in
  [0006](decisions/0006-receipts-idempotency-ownership.md) and
  [0011](decisions/0011-broad-native-apply.md): `applied`, `already_applied`, `blocked`, `failed`,
  `indeterminate`, `conflict`. Nothing in Fusion is deleted.
- `apply_setup.py --hold` puts several plan setups into one Fusion setup (3+2), each tilted one's
  operations in a tool orientation of its own WCS. Every later setup continues the stock of the
  one before. Passes with no operation get a kit note in the setup.
- `verify_job.py` is read-only. It lists owned operations, edits since apply, path states,
  unfinished edits, copied markers and kit notes. It checks records, not motion:
  `check_motion.py` (verify skill) checks the plan's and Fusion's motion against the part.
- Apply does not save the Fusion document. Tell the user to save it.
- A long apply can outlast a shell timeout. Rerun the same command: it resolves from the markers and
  creates nothing twice.

## Reading the result

- A plan is not a Fusion operation. A valid generated path is not a simulation, a collision check
  or a programmer's review. An `empty` path is not a success. State which of the three you have.
- A setup with no machine selected is not ready to post. The kit's summaries say so.
- Report every shortfall, unmachined feature, machine-limit finding and generation warning. Never
  present unknown attribution as a cut surface. Plan issues carry no region ids.
- Workholding modes are Engine planning assumptions. They say nothing about the real fixture.
- Say which values were overrides and which pass kinds were untested.
- Maps confidence: `exact` (ids the Engine or the kit stated), `high` (geometry agrees with every
  check), `medium` (approximate), `low` (a hint), `ambiguous` (several candidates: ask), `none`.
  Never assume a region index equals a face index.

## Errors

Codes, meanings and what to do are in the [architecture error catalog](architecture.md#error-codes).
Short rules:

- `choose_instance`, `choose_target`, `stale_document`: show the `choices` and ask. Do not guess.
- `missing_api_key` and 401: the user runs `camkit auth set` in their own terminal or sets
  `TOOLPATH_API_KEY`. Never ask for the key in chat. `auth set` refuses to run without a terminal
  (`terminal_required`).
- 402, 403: report to the user. Do not retry.
- `would_spend`, `toolpaths_required`: say what it costs and ask before rerunning with `--go`.
- `choose_plan`, `no_recorded_plan`, `unknown_plan`: ask which plan; pass `--plan <id>`.
  `plan_report_changed`: a direction was added after that plan: plan again.
- `choose_library`, `empty_tool_library`, `library_unreadable`, `library_not_found`: nothing was
  spent. Ask which tool library; list them with `tool_libraries.py`; set `[library]`.
- `job_wait_interrupted`, `timeout`, `transport`: rerun the same script. It does not pay again.
- `indeterminate` on a write: run `recover_uncertain_write.py`. Never retry blindly. Adopt or release
  only after the user confirms.
- `fusion_crashed`: tell the user, run `camkit fusion start`, reopen and check the document, and
  read `job.python_ledger()` before rerunning. `fusion_blocked`: a dialog is open; ask the user.
- `preflight_blocked`: fix the code; override only with the user's acceptance of the named risk.
- `loopback_denied`, `filesystem_denied`: name the resource and use the client's permission prompt.
  Never edit permission settings, sandbox configuration or agent config files. Do not work around a
  denial by other means (screenshots, window titles, other tools). Stop and report.

## Permissions

The first call needs the client's approval to run the launcher. Codex's default sandbox blocks
localhost, so allow network access for the session (for example
`-s workspace-write -c sandbox_workspace_write.network_access=true`).

An unattended run (for example Claude Code `-p`) cannot answer a prompt or a question:

- Put the approvals in the prompt: shop values, the library, which plan, "you may spend up to 1
  analysis, 2 plans and 1 toolpath calculation", "apply every ready pass; allow untested kinds X".
  A stated limit is the go for the steps inside it; the agent still runs without `--go` or `--write`
  first, reports what it saw, and reports what it spent and wrote.
- Pass `TOOLPATH_API_KEY` in the environment (`auth set` fails with `terminal_required` without a
  terminal) and install the skills with `camkit install-skills --yes`.
- Claude Code needs one allow rule per launcher command the skills use, for example
  `--allowedTools "Bash('<launcher>' context *)" "Bash('<launcher>' workspace *)"
  "Bash('<launcher>' run *)" "Bash('<launcher>' doctor *)" "Bash('<launcher>' api *)"`, read
  access to the kit's skills (recipes and references) by the rule `Read(~/.claude/skills/toolpath-*/**)`
  (skills from setup; the plugin's skills and plain `camkit` rules are untested headless), not `--add-dir`, and
  write access to `<kit root>/workspaces` (where `shop.toml` goes), for example
  `--add-dir '<kit root>/workspaces' --permission-mode acceptEdits`. `run` executes any Python it is
  given, from a file or typed inline, as the user: allowing it allows arbitrary local code. These per-command rules are not yet tested
  headless.
  The quoted launcher path with spaces works in the rule; a launcher command piped into another
  tool or with a `VAR=...;` prefix is still denied.

## Chat panel

The add-in's **Chat** button opens a panel in Fusion where an agent runs the kit for you, with the
kit's skills from the active release folder. Two backends: `claude` needs Claude Code installed;
`bedrock` needs a Python 3.11 or later with boto3 and an AWS profile allowed to call Bedrock. The
settings are `<kit root>/chat.json`: `backend`, `model`, `python`, `claude`, `aws_profile`,
`aws_region`, `api_url` and `workdir` (the agent's working folder, `~/Toolpath Chat` by default).
The panel's checks keep a well-behaved model on the kit's launcher and folders and refuse obvious
mistakes; they are not a sandbox. A script the model writes in its working folder and runs with
`camkit run` executes as you, with your files and credentials: use the chat on your own parts and
prompts.
