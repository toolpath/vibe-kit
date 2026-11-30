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

Loading into Fusion goes through Fusion's MCP server and `loader.py`; see
`skills/toolpath-fusion/SKILL.md`.

## Where the importer came from

`tp_import/`, `fusion_tests/`, `devtools/` and six files in `tests/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`, commit
`666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), plus that repository's unmerged branch
`import-pass-failures`. `engine/api.py` started from its `addin/ToolpathAddIn/toolpath_api.py`.

The importer may be changed here. A change that belongs upstream should go back as a pull request
to f360-experiments.
