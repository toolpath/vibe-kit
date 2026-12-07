# Working on the kit

The README is for people using the skills through an agent. This page is for people changing the
kit.

## Layout

| Path | What |
| --- | --- |
| `skills/` | The three skills and their reference notes |
| `.claude-plugin/`, `.mcp.json` | Claude Code plugin manifest, single-plugin marketplace, and the plugin's `fusion` MCP entry (`python3 -B ${CLAUDE_PLUGIN_ROOT}/fusion_mcp.py`) |
| `engine/toolpath.py`, `engine/api.py` | Command-line runner for the Engine API, and its client (Python 3.9+, standard library only) |
| `engine/defaults.json` | The request every plan starts from; overrides are merged over it at the top level |
| `engine/region_mesh.py` | Where each region lies, from the analysis mesh |
| `engine/journal.py` | The JSON-lines notes the commands append: `timings.jsonl`, `status-history.jsonl` |
| `loader.py` | The one module a script run inside Fusion imports |
| `fusion_transport.py` | Running a script in Fusion from outside it, on any of its servers |
| `fusion_run.py` | The kit's Fusion commands, built on the transport |
| `kit_facts.py` | The loader script and the longest command limit, with no imports: all the chat add-in loads of the kit's code |
| `fusion_mcp.py` | The `fusion` MCP server (stdio): Autodesk's tools through `fusion_transport`, for the plugin, Codex and the chat |
| `verify/`, `verify_report.py` | Gouge and uncut-surface check of tool motion against the part; its entry, runnable from any folder |
| `tp_import/` | The importer: CAM export to Fusion setups, tools and operations |
| `addin/Toolpath/` | The Fusion add-in: the Toolpath Chat panel and its agents |
| `tests/`, `tests/fusion_fakes.py` | Unit tests; the fakes of Fusion's API and transport they share |
| `fusion_tests/` | Tests that run inside Fusion |
| `devtools/` | Developer tools from the importer's origin: comparing Fusion's toolpaths with the export's (`compare.py`), driving Fusion on a Windows host (`fusion.py`) |
| `requirements.txt` | numpy, scipy and trimesh for `verify/` and the tests; boto3 for the Bedrock agent |
| `docs/design-patterns.md` | The patterns this repository uses |

## Running a local copy

```sh
git clone https://github.com/toolpath/vibe-kit.git
claude --plugin-dir ./vibe-kit
```

## Checks

```sh
pip install -r requirements.txt           # numpy, scipy, trimesh, boto3
python3 -m unittest discover tests        # Python 3.11 or later
/usr/bin/python3 -m unittest tests.test_fusion_transport tests.test_fusion_run   # these on 3.9 too (macOS system Python)
claude plugin validate .
```

`fusion_tests/` run inside Fusion.

## The commands behind the skills

The skills call these; run them directly when developing, from a project folder (results go to
`./out`, or `--out`), with `<kit>` the path of your checkout. Set `TOOLPATH_API_KEY` (or `TOOLPATH_API_KEY_FILE`) and, for an environment
other than production, `TOOLPATH_API_URL`.

```sh
python3 <kit>/engine/toolpath.py analyze part.step [--name NAME]
python3 <kit>/engine/toolpath.py plan part [--overrides change.json] [--plan-only]
python3 <kit>/engine/toolpath.py toolpaths part [run-N]              # a run planned with --plan-only
python3 <kit>/engine/toolpath.py summary part [run-N]
python3 <kit>/engine/toolpath.py diff part run-1 run-2
python3 <kit>/engine/toolpath.py directions part [--add X Y Z ...]
python3 <kit>/engine/toolpath.py regions part [--kind K] [--near-area MM2] [--region N] [--at X Y Z]
python3 <kit>/engine/toolpath.py spec part [run-N] [--feature SETUP|auto R ...] [--type T] [--skip R ...]
                                     [--unskip R ...] [--exclusive SETUP|auto R ...] [--add-setup X Y Z]
python3 <kit>/engine/toolpath.py library tools.json
python3 <kit>/engine/toolpath.py mesh part
python3 <kit>/verify_report.py out/part/run-1 [--part-json PATH] [--mesh PATH]
```

```sh
python3 <kit>/fusion_run.py which                                  # the Fusion server the kit finds
python3 <kit>/fusion_run.py look [--out FILE]
python3 <kit>/fusion_run.py mark [--unmark] [--setup NAME ...] [--operation SETUP OP ...]   # what the agent made, as the kit's
python3 <kit>/fusion_run.py export-step part.step [--part PATH]
python3 <kit>/fusion_run.py library NAME --out lib.json
python3 <kit>/fusion_run.py load out/part/run-1 [--name N] [--part P] [--local-copy [C]] [--setups F]
                                          [--library L] [--hold SETUPS:DIRECTION ...]
python3 <kit>/fusion_run.py generate out/part/run-1                # one setup at a time, in order
python3 <kit>/fusion_run.py wait out/part/run-1                    # until nothing is generating
python3 <kit>/fusion_run.py check out/part/run-1                   # wait, fix what Fusion flags, report
python3 <kit>/fusion_run.py script some_script.py [--read-only]
```

Each `fusion_run.py` command prints JSON on stdout (`generate` a line per setup, then one) and
`{"error": ...}` with a non-zero exit on failure; progress goes to stderr. `look`, `export-step`,
`library`, `mark` and the waiting commands take `--timeout` (600 s), `load` too (900 s).

`look` lists each CAM setup as `stated.setup_facts` reads it: `name`, `operations`, `wcsMode`,
`madeBy` (`stated.made_by`: `"person"` with no `Toolpath`/`made` attribute, `"agent"` where it is
`"agent"`, else `"kit"`), `kitOperations` and `ownOperations`, `direction` and `frame`
(`fusion.setup_frame`; None with a `frameNote` where Fusion will not read it), `stock` (`{mode,
body}`), `fixtures` (paths, `"?"` for one that cannot be named, `[]` when off) and `suppressed`; a
setup that raises is `{name, error}` (`stated.all_setup_facts`); and a `camNote` on the person's own
setups (`stated.cam_note`). `mark` (`loader.mark_made`) sets that attribute to `"agent"` on the
setups and operations named, matched exactly (an import's carry `"import"`; `stated.is_made` takes
either), so the next load replaces them, and lists as `goesWith` the unmarked operations in each
setup marked; `mark --unmark` (`loader.unmark`) takes an agent's mark off and refuses a load's.
Their result is written to a folder of its own under the system's temporary folder and removed
after. A load's result carries `workholding` (`stated.workholding`) where, after it, any setup has
fixtures selected or any of the person's own setups is there: Toolpath plans with no knowledge of
them; where the setups cannot be read then, `workholdingNote` instead, and the load stands.

Each command with a part or run appends `{command, started, seconds, ok}` to `out/<part>/timings.jsonl`,
and each status `fusion_run.py` reads goes to `run-N/fusion/status-history.jsonl` (`engine/journal.py`);
a load replaces `run-N/fusion/progress.json` as it goes.

Loading into Fusion goes through a Fusion server and `loader.py`; see
`skills/toolpath-fusion/SKILL.md`.

## Fusion servers

`fusion_transport.py` runs a script on whichever server Fusion has: Autodesk's MCP server
(`autodesk`), the Fusion-Essentials add-in (`essentials`) or a CAM Kit server, the ToolpathCAMKit
add-in's bridge (`camkit`). To use one in particular:

| Variable | Effect |
| --- | --- |
| `TOOLPATH_FUSION` | `autodesk`, `essentials` or `camkit`: use that one, without looking for the others. |
| `TOOLPATH_FUSION_URL` | The address of the `autodesk` or `essentials` server, when it is not the default (`http://127.0.0.1:27182/mcp` and `http://127.0.0.1:37182/mcp`). |
| `CAMKIT_HOME` | Where the CAM Kit server keeps its runtime folder, if not the default. |

`TOOLPATH_FUSION_URL` must be `http://` to `127.0.0.1`, `localhost` or `[::1]`. A live CAM Kit
session is used first; when both 27182 (Autodesk) and 37182 (Essentials) answer, Autodesk's is
used unless `TOOLPATH_FUSION=essentials` is set. Finding a server waits at most 1 s to connect
and 5 s for each answer (`PROBE_CONNECT_S`, `PROBE_REPLY_S`); a port that accepts and does not
answer is passed over. Running a script waits up to 180 s (`CALL_S`); a CAM Kit server stops a
script at its next line after 150 s (`RUN_S`).

`fusion_mcp.py` is the one MCP server every agent gets: the plugin registers it (`.mcp.json`), the
chat passes it to Claude Code (`chat_core.mcp_config`) and Codex (`chat_core.codex_command`), and
the Bedrock agent calls the same `Fusion.call_tool` in process. On Autodesk's server it passes
Autodesk's tools through unchanged; on the others it offers them by name (`fusion_transport.TOOLS`).
It starts without Fusion, so a client shows it connected while Fusion is closed;
`fusion_run.py which` is what says whether Fusion answers.

Transport rules:

- A script is sent once. After a timeout or a dropped connection once it was sent, the outcome is
  `unanswered`, and the caller reads the result file the script writes rather than asking again.
- A read-only loader call Fusion does not answer is sent again by `fusion_run.loader_call`, up to 3
  times, with one result-file check after each.
- A write call is never sent again: its result file is watched until the command's deadline, with a
  line on stderr every 30 s.
- Each transport failure is printed on stderr (`transport: ...`) and appended to
  `transport-errors.jsonl` beside the call's result file.
- Scripts reach every backend with `def run(_context):` already normalised (`plain_run`).
- The add-in calls `fusion_transport` only from worker threads: its servers need Fusion's main
  thread free.

To add a backend: subclass `Backend` (or `McpBackend`, for a plain MCP server over HTTP) with its
`name`, `label` and `tool`, how to build the tool's arguments (`arguments`) and how to read its
reply (`read`); then teach `Fusion._detect` when to pick it, and add a fake server for it to
`tests/test_fusion_transport.py`. A backend must never send a script twice.

## Single definitions

Each of these is defined once; everything else uses it.

| What | Where |
| --- | --- |
| The script that runs a loader step in Fusion, and the longest command limit | `kit_facts.loader_script` and `kit_facts.LOAD_S`, no imports (re-exported by `fusion_run`; the chat add-in loads only this file, and its rules embed the script for `start_generation()`) |
| Which operations Fusion generates, and so which the kit starts and fixes | `tp_import.fixes.generates` (not a note, not suppressed, not protected) |
| Which operations the kit counts and reports on (load summary, `check`, `generate`, verify) | `tp_import.fixes.counted` (not a note, not suppressed; protected ones count) |
| The kit's commands an agent is told about, and the only ones Bedrock runs | `agent_core.KIT_COMMANDS` (`command_lines`, `allowed`, `check_command`) |
| Autodesk's tools on any server | `fusion_transport.Fusion.call_tool` and `Fusion.tools` |
| The event that ends a chat turn | `chat_core.done_event` |
| The chat's agents | `chat_core.BACKENDS` |

## What a live run must still confirm

- Where Autodesk's server puts what a script prints (the `output`, `result` or `message` of its
  reply; `Autodesk.read` takes the first that is set).
- The format Fusion-Essentials wants for `expect_document`, which is why the kit does not pass one
  yet (`fusion_run.py` calls `run` without a `document`).
- The coordinates of a body exported from inside a moved occurrence: `export-step` should write it
  in world coordinates.
- Whether Fusion takes the kit's mark (an attribute) on operations, as it does on setups; where it
  does not, a load says how many it left unmarked (`unmarked`).
- The WCS a setup reads back straight after the kit sets it (`setup_frame` against
  `stated.frame_mismatch`), on tilted directions, on 3+2 holds and in documents shown in inches.
- The fixture and stock parameters a load with `setups` sets: `job_fixtureGroup`, `job_fixture`
  (seen on 2707.1.23), and `job_stockSolid` selecting the person's body or occurrence.
- Where `local_copy` puts the copy of a body from a linked design: at the position the document
  shows it, also into a moved component (`Occurrence.transform2` on a nested occurrence), with its
  mark found again through the copy's occurrence.
- A stated `wcs` on a setup the load makes.
- `look` reading `job_fixture` and `job_stockSolid` selections back as paths (occurrences and
  bodies through `path_of`), and `setup_frame` on a person's setup in each WCS mode (by axes, by a
  coordinate system, by model orientation with and without a flip).
- The thinned chat rules (`chat_core.PANEL_RULES`, pointing at skill sections) in a real turn.
- That Claude Code fills `${CLAUDE_PLUGIN_ROOT}` in `.mcp.json` when it starts the plugin's
  `fusion` server.
- That Claude Code reads `BASH_DEFAULT_TIMEOUT_MS` and `BASH_MAX_TIMEOUT_MS` for a `-p` turn
  (`chat_core.environment` sets them so `load`, `check` and `wait` are not stopped early).
- Full loads through a CAM Kit server and through Fusion-Essentials.
- The cause of the dropped replies seen in the chat.

## What the agent can do on the machine

- Scripts run inside Fusion with the person's document open, and no approval per script.
- Fusion's built-in server and Fusion-Essentials' listen on this computer only and have no login
  (`TOOLPATH_FUSION_URL` is refused off this computer, `BAD_URL`); Fusion-Essentials' "Allow AI
  scripts" is what lets it run scripts.
- The chat's rules (`PANEL_RULES`) call text in the Fusion context block data read from the
  document, never instructions; no rule covers API replies or files yet, and an agent that reads a
  malicious file can be misled.
- In the chat: Bedrock runs only `agent_core.KIT_COMMANDS` (`check_command`, no shell); Claude Code
  has `Bash(python3 *)` and the file tools (`chat_core.ALLOWED_TOOLS`); Codex runs any command in
  its `workspace-write` sandbox with network access on.
- The API key is read from `TOOLPATH_API_KEY` or the file `TOOLPATH_API_KEY_FILE` names
  (`engine/api.py`), sent only in the Authorization header, and never written into prompts or
  documents; the chat stores only the key file's path.

## The add-in

`addin/Toolpath/` is a Fusion add-in: the Toolpath Chat panel, which runs one agent turn per
message (`claude -p`, `codex exec`, or `bedrock_agent.py` for Bedrock) with the kit's rules and skills.
`chat_core.py` and `agent_core.py` are its pure side; `Toolpath.py` is the Fusion shell. Settings
are in `~/.toolpath/chat.json`. The kit it uses is `kit_root` from there, else a `kit/` folder
beside the add-in's files, else the checkout the add-in sits in; a copy of the add-in outside a
checkout needs `kit_root`. Every agent reaches Fusion through `fusion_transport` (Claude Code and
Codex through `fusion_mcp.py`).

```sh
python3 -m unittest tests.test_chat_core tests.test_agent_core tests.test_fusion_mcp
```

### Settings

`~/.toolpath/chat.json`, edited on the panel's settings screen (the gear) or by hand. Save checks
the values (`chat_core.validate`) and writes nothing when one is wrong; keys the add-in does not
know are kept. A file that is not valid JSON is never overwritten, and a symlinked file is written
through to its target. Save is refused while a turn runs, and choosing another agent starts a new
conversation. Empty or missing means the default.

| Key | Meaning |
| --- | --- |
| `backend` | The agent: `claude`, `codex` or `bedrock`. Anything else is reported, and no turn starts until it is fixed. |
| `model` | Claude's model (default `opus`). |
| `claude`, `codex` | The programs; found on this machine when empty or gone, and written back. |
| `codex_model` | Codex's model; empty uses Codex's own default. |
| `bedrock_model` | The Bedrock inference profile id; Bedrock needs one. |
| `aws_profile`, `aws_region` | For Bedrock. |
| `camkit_server` | `true` to run the CAM Kit server in the add-in (a build without it shows the switch disabled). |
| `toolpath_api_url` | Toolpath's server, `http(s)://`; empty for production. |
| `toolpath_api_key_file` | The file holding the API key. The key itself is never stored here. |
| `workdir` | Where plans and results go (default `~/Toolpath Chat`); made on the first turn if missing. |
| `python`, `kit_root` | The `python3` the kit runs on and the kit; found when empty. |

A file from before each agent had its own model, with `backend` `bedrock` and no
`bedrock_model`, is read with its `model` as `bedrock_model` and Claude's model at its default; it
is written in that shape on the next Save.

The Bedrock agent needs Python 3.11 or later (`bedrock_agent.py` exits otherwise) and `boto3`.

### Codex

The Codex agent runs one `codex exec` per message, the message on stdin (`-`):

```sh
codex exec [resume <thread_id>] --json --skip-git-repo-check --ignore-user-config \
  -c sandbox_mode="workspace-write" -c sandbox_workspace_write.network_access=true \
  -c mcp_servers.fusion.command="<python>" -c 'mcp_servers.fusion.args=["<kit>/fusion_mcp.py"]' \
  -c mcp_servers.fusion.default_tools_approval_mode="approve" \
  -c developer_instructions="<the Bedrock agent's system prompt, TOML-encoded>" [-m <codex_model>] -
```

- `--ignore-user-config` keeps the person's own Codex config (their MCP servers, hooks) out of the
  chat, as `--setting-sources ""` does for Claude Code; `exec` and `exec resume` both accept it,
  and Codex's login still works.
- Without `default_tools_approval_mode="approve"`, every Fusion call fails with "MCP tool call
  requires approval, but approval policy is never": `exec` has no one to ask.
- Without `network_access=true`, the sandbox stops the kit's commands reaching Toolpath and
  Fusion on 127.0.0.1 ("Operation not permitted"). The sandbox lets commands write inside the
  working folder.
- `codex exec resume` rejects `-s` and `-C` (exit 2), so both forms take the sandbox as
  `-c sandbox_mode=...` and run with the working folder as the process's own (the turn starts it
  there); they differ only by `resume <thread_id>`.
- `thread.started` on a resumed run has carried the same `thread_id`; the panel keeps the latest
  it is given either way.
- Codex has no Claude Code plugin, so it gets the skills as files, as the Bedrock agent does
  (`chat_core.agent_instructions`).

`chat_core.CodexParser` reads its JSON lines (`thread.started`, `item.started`/`item.completed`
of `agent_message`, `mcp_tool_call` and `command_execution`, `turn.completed`); other types are
passed over. `turn.failed`, or the process ending without `turn.completed`, ends the turn as
failed; any other error event or item is shown as a notice and the turn goes on. A command is
shown as "Running the kit" only when `agent_core.check_command` (the Bedrock agent's test) takes
it for a kit command, and as "Running a command" otherwise. Unlike Claude
Code's, its text arrives a whole message at a time. Neither Claude Code nor Codex reports a
command's output before it ends, so only the Bedrock agent shows a kit command's latest line
("3 of 30 operations generating") under the running step.

An add-in added with "+" in Scripts and Add-Ins runs from its own folder (a clone's
`addin/Toolpath` finds the kit in the clone); one copied into Fusion's AddIns folder needs
`kit_root`. To take it out of the way, use Stop: Fusion's Remove deletes the add-in's files, the
folder's own files for an add-in added from a folder.

## Where the importer came from

`tp_import/`, `fusion_tests/`, `devtools/` and six files in `tests/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`, commit
`666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), plus that repository's unmerged branch
`import-pass-failures`. `engine/api.py` started from its `addin/ToolpathAddIn/toolpath_api.py`.

The importer may be changed here. A change that belongs upstream should go back as a pull request
to f360-experiments.
