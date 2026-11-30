# vibe-quoting-kit

Tools for driving Toolpath from an LLM: plan a part with the Engine API, load the plan into
Fusion, and check the result.

## Status

Started 2026-11-30. Only the importer copy is here so far.

## Where the importer came from

`tp_import/`, `tests/`, `fusion_tests/` and `devtools/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`,
commit `666be90e3523b7da92be563e76a20e56f05c09e7` (2026-11-17), taken unchanged:

| Here | In f360-experiments |
| --- | --- |
| `tp_import/` | `addin/ToolpathAddIn/tp_import/` |
| `tests/` | `tests/` (the six files that test `tp_import` and `compare`) |
| `fusion_tests/` | `fusion_tests/` |
| `devtools/compare.py`, `devtools/fusion.py` | the same paths |

The importer may be changed here. A change that belongs upstream should go back as a pull
request to f360-experiments.

## Tests

```sh
python3 -m unittest discover tests
```

Needs Python 3.11 or later. `fusion_tests/` run inside Fusion.
