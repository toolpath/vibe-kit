# Working on the kit

The README is for people using the skills through an agent. This page is for people changing the
kit.

## Layout

| Path | What |
| --- | --- |
| `skills/` | The three skills and their reference notes |
| `.claude-plugin/`, `.mcp.json` | Claude Code plugin manifest, single-plugin marketplace, and the Fusion MCP entry |
| `engine/` | Command-line runner for the Engine API (Python 3.9+, standard library only) |
| `loader.py` | The one module a script run inside Fusion imports |
| `fusion_transport.py`, `fusion_run.py` | Running a script in Fusion from outside it, on any of its servers; the kit commands built on that |
| `fusion_mcp.py` | The `fusion` MCP server (stdio) the chat gives Claude Code: `fusion_mcp_execute` through `fusion_transport` |
| `addin/Toolpath/` | The Fusion add-in: the Toolpath Chat panel and its agents |
| `tp_import/` | The importer: CAM export to Fusion setups, tools and operations |
| `verify/` | Gouge and uncut-surface check of tool motion against the part |
| `tests/`, `fusion_tests/` | Unit tests; tests that run inside Fusion |
| `docs/design-patterns.md` | The patterns this repository uses |

## Running a local copy

```sh
git clone https://github.com/toolpath/vibe-kit.git
claude --plugin-dir ./vibe-kit
```

## Checks

```sh
pip install -r requirements.txt           # numpy, scipy, trimesh
python3 -m unittest discover tests        # Python 3.11 or later
/usr/bin/python3 -m unittest tests.test_fusion_transport tests.test_fusion_run   # these on 3.9 too (macOS system Python)
claude plugin validate .
```

`fusion_tests/` run inside Fusion.

## The commands behind the skills

The skills call these; run them directly when developing. Set `TOOLPATH_API_KEY` (or
`TOOLPATH_API_KEY_FILE`) and, for an environment other than production, `TOOLPATH_API_URL`.

```sh
python3 engine/toolpath.py analyze part.step
python3 engine/toolpath.py plan part [--overrides change.json]
python3 engine/toolpath.py summary part [run-N]
python3 engine/toolpath.py diff part run-1 run-2
python3 engine/toolpath.py regions part --kind Plane --near-area 264
python3 engine/toolpath.py library tools.json
python3 engine/toolpath.py mesh part
python3 -m verify.report out/part/run-1
```

```sh
python3 fusion_run.py which                                  # the Fusion server the kit finds
python3 fusion_run.py look | export-step part.step | library NAME --out lib.json
python3 fusion_run.py check out/part/run-1
python3 fusion_run.py generate out/part/run-1                # one setup at a time, in order
python3 fusion_run.py wait out/part/run-1                    # until nothing is generating
python3 fusion_run.py script some_script.py [--read-only]
```

Each command with a part or run appends `{command, started, seconds, ok}` to `out/<part>/timings.jsonl`,
and each status `fusion_run.py` reads goes to `run-N/fusion/status-history.jsonl` (`engine/journal.py`);
a load replaces `run-N/fusion/progress.json` as it goes.

Loading into Fusion goes through a Fusion server and `loader.py`; see
`skills/toolpath-fusion/SKILL.md`.

## Fusion servers

`fusion_transport.py` runs a script on whichever server Fusion has: Autodesk's MCP server
(`autodesk`), the Fusion-Essentials add-in (`essentials`) or the Toolpath add-in's CAM Kit bridge
(`camkit`). To use one in particular:

| Variable | Effect |
| --- | --- |
| `TOOLPATH_FUSION` | `autodesk`, `essentials` or `camkit`: use that one, without looking for the others. |
| `TOOLPATH_FUSION_URL` | The address of the `autodesk` or `essentials` server, when it is not the default (`http://127.0.0.1:27182/mcp` and `http://127.0.0.1:37182/mcp`). |
| `CAMKIT_HOME` | Where the Toolpath add-in keeps its runtime folder, if not the default. |

`TOOLPATH_FUSION_URL` must be `http://` to `127.0.0.1`, `localhost` or `[::1]`. A live CAM Kit
session is used first; when both 27182 (Autodesk) and 37182 (Essentials) answer, Autodesk's is
used unless `TOOLPATH_FUSION=essentials` is set. Finding a server waits at most 1 s to connect
and 5 s for each answer; a port that accepts and does not answer is passed over.

What only a live run settles:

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

To add a backend: subclass `Backend` (or `McpBackend`, for a plain MCP server over HTTP) with its
`name`, `label` and `tool`, how to build the tool's arguments (`arguments`) and how to read its
reply (`read`); then teach `Fusion._detect` when to pick it, and add a fake server for it to
`tests/test_fusion_transport.py`. Scripts reach every backend with `def run(_context):` already
normalised (`plain_run`); a backend must never send a script twice.

- A read-only loader call Fusion does not answer is sent again by `fusion_run.loader_call`, up to 3 times, with one result-file check after each.
- A write call is never sent again: its result file is watched until the command's deadline, with a line on stderr every 30 s.
- Each transport failure is printed on stderr (`transport: ...`) and appended to `transport-errors.jsonl` beside the call's result file.

## The add-in

`addin/Toolpath/` is a Fusion add-in: the Toolpath Chat panel, which runs one agent turn per
message (`claude -p`, `codex exec`, or `bedrock_agent.py` for Bedrock) with the kit's rules and skills.
`chat_core.py` and `agent_core.py` are its pure side; `Toolpath.py` is the Fusion shell. Settings
are in `~/.toolpath/chat.json`. The kit it uses is `kit_root` from there, else a `kit/` folder
beside the add-in's files, else the checkout the add-in sits in. Every agent reaches Fusion through
`fusion_transport` (Claude Code through `fusion_mcp.py`), and the add-in calls `fusion_transport`
only from worker threads.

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
| `workdir` | Where plans and results go; made on the first turn if missing. |
| `python`, `kit_root` | The `python3` the kit runs on and the kit; found when empty. |

A file from before each agent had its own model, with `backend` `bedrock` and no
`bedrock_model`, is read with its `model` as `bedrock_model` and Claude's model at its default; it
is written in that shape on the next Save.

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

Fusion installs an add-in by copying its folder into its own AddIns folder. To take it
out of the way, use Stop: Fusion's Remove deletes the add-in's files.

## Where the importer came from

`tp_import/`, `fusion_tests/`, `devtools/` and six files in `tests/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`, commit
`666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), plus that repository's unmerged branch
`import-pass-failures`. `engine/api.py` started from its `addin/ToolpathAddIn/toolpath_api.py`.

The importer may be changed here. A change that belongs upstream should go back as a pull request
to f360-experiments.
