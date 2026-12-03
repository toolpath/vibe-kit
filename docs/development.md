# Working on the kit

The README is for people using the skills through an agent. This page is for people changing the
kit.

## Layout

| Path | What |
| --- | --- |
| `skills/` | The four skills and their reference notes |
| `.claude-plugin/`, `.mcp.json` | Claude Code plugin manifest, single-plugin marketplace, and the Fusion MCP entry |
| `engine/` | Command-line runner for the Engine API (Python 3.9+, standard library only) |
| `loader.py` | The one module a script run inside Fusion imports |
| `fusion_transport.py`, `fusion_run.py` | Running a script in Fusion from outside it, on any of its servers; the kit commands built on that |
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

## Where the importer came from

`tp_import/`, `fusion_tests/`, `devtools/` and six files in `tests/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`, commit
`666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), plus that repository's unmerged branch
`import-pass-failures`. `engine/api.py` started from its `addin/ToolpathAddIn/toolpath_api.py`.

The importer may be changed here. A change that belongs upstream should go back as a pull request
to f360-experiments.
