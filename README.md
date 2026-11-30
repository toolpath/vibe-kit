# vibe-kit

Tools and skills for driving Toolpath from an LLM: plan a part with the Engine API, load the plan
into Fusion, and check the result.

## Status

Started 2026-11-30. A working draft, used so far on one Mac against a local Engine.

- The pipeline runs end to end: plan, load into Fusion, generate, post, verify.
- Ten test parts import into Fusion; 303 of 373 operations generate cleanly. The rest trace to
  importer gaps listed in `skills/toolpath-fusion/references/fusion-mcp.md`.
- The skills are drafts and have not been tried by an agent that did not write them.
- Not done: 3+2 tool orientations in the importer, loading into existing setups, real tool-library
  tools on import, quoting, Windows.

## Layout

| Path | What |
| --- | --- |
| `skills/` | Three skills: `toolpath-plan`, `toolpath-fusion`, `toolpath-verify` |
| `engine/toolpath.py` | Command-line runner for the Engine API (Python 3.9+, standard library only) |
| `loader.py` | The one module a script run inside Fusion imports |
| `tp_import/` | The importer: CAM export to Fusion setups, tools and operations |
| `verify/` | Gouge and uncut-surface check of tool motion against the part |
| `tests/`, `fusion_tests/` | Unit tests; tests that run inside Fusion |
| `docs/design-patterns.md` | The patterns this repo uses |

## Quick start

```sh
export TOOLPATH_API_KEY=tp_...                      # from the Toolpath Portal
python3 engine/toolpath.py analyze part.step
python3 engine/toolpath.py plan part
python3 engine/toolpath.py summary part
```

Then, with Fusion open and its MCP server enabled, follow `skills/toolpath-fusion/SKILL.md` to load
`out/part/run-1` into Fusion, and `skills/toolpath-verify/SKILL.md` to check it:

```sh
pip install -r requirements.txt                     # numpy, scipy, trimesh; Python 3.11+
python3 engine/toolpath.py mesh part
python3 -m verify.report out/part/run-1
```

## Where the importer came from

`tp_import/`, `fusion_tests/`, `devtools/` and six files in `tests/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`,
commit `666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), plus that repo's unmerged branch
`import-pass-failures`: what Fusion will not make of one operation costs that operation alone, a
note in the document says why, and the rest of the job is made.

| Here | In f360-experiments |
| --- | --- |
| `tp_import/` | `addin/ToolpathAddIn/tp_import/` |
| `tests/` (plan, operations, cld, turning, source, compare) | `tests/` |
| `fusion_tests/` | `fusion_tests/` |
| `devtools/compare.py`, `devtools/fusion.py` | the same paths |
| `engine/api.py` | started from `addin/ToolpathAddIn/toolpath_api.py` |

The importer may be changed here. A change that belongs upstream should go back as a pull request
to f360-experiments.

## Tests

```sh
python3 -m unittest discover tests
```

Needs Python 3.11 or later with the packages in `requirements.txt`. `fusion_tests/` run inside
Fusion.
