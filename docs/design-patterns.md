# Design patterns

The patterns this repo uses, each with where to find its example. Add a pattern here once it is
agreed and in the code.

## Functional core, thin Fusion shell

Everything that can run without Fusion does, and is unit-tested; only one module per concern
touches `adsk`. Example: `tp_import/plan.py` and `tp_import/operations.py` read and translate the
export with no Fusion, `tp_import/fusion.py` alone builds it in Fusion; `verify/` is pure Python
throughout.

## Facade

A script run inside Fusion calls one module that hides the `sys.path` set-up, the module reload
and the importer's call sequence. Example: `loader.py` (`load`, `import_new`, `start_generation`,
`status`, `post_motion`).

## Adapter

Each kind of Fusion server is a backend behind one interface: how to connect, the tool call for a
script, and its reply read into one `Outcome`. Callers run a script without knowing which server
answered. Example: `fusion_transport.py` (`Autodesk`, `Essentials`, `Camkit`, chosen by
`Fusion._detect`).

## Staged pipeline with on-disk artifacts

Each stage reads the files the stage before wrote and writes its own, so any stage reruns alone
and a timed-out call loses nothing. Example: `engine/toolpath.py` writes
`out/<part>/part.json`, `mesh.stl` and `run-N/` (plan, CAM export); `loader.py` writes
`run-N/fusion/*.json` and posted files; `verify/report.py` reads them all into
`run-N/report.json`.
