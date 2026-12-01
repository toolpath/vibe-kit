# Job template

Reference material for a CAM Kit job. Setup installs this folder with the kit's
source (`releases/<version>/project/job-template/`); it is never copied into a
job on its own.

## Where jobs live

Each saved Fusion design gets one workspace under the kit root:

- macOS: `~/Library/Application Support/Toolpath/CAMKit/workspaces/fusion/<id>/`
- Windows: `%LOCALAPPDATA%\Toolpath\CAMKit\workspaces\fusion\<id>\`

`<id>` is the SHA-256 of the design's Fusion `DataFile.id`, so reopening,
renaming or saving a new version finds the same workspace, while a copy or
Save As gets its own. Setup, repair, upgrade and uninstall never touch
`workspaces/`.

## What a workspace holds

- `shop.toml`: your shop inputs (material, stock, workholding, WCS, tool
  library, machine limits).
- `recipes/<sha256>/<name>.py`: job scripts saved with `camkit run --save-as`.
- `.camkit/state.sqlite3`: the kit's private state (captures, Engine
  receipts, bindings and applied operations).
- Captured source files, stored by SHA-256.

## How shop inputs are resolved

Each input is taken from the first of these that provides it:

1. an explicit argument in the job script,
2. the workspace's `shop.toml`,
3. a measurement captured from the selected Fusion setup.

The preview lists every effective value and where it came from. A missing
input blocks only the step that needs it. Relative paths in `shop.toml` are
resolved against its own folder.

Stock and the WCS frame describe one placement of one body. `[source]` in
`shop.toml` names it (occurrence path, body revision, placement). Without
`[source]`, the kit records the part they were first used with in its private
state, and records it again whenever you change their values. After a move or
an edit of the part, they are reported as `remeasure` until you measure again
and update them.

`shop.example.toml` shows every field with its unit. It is an example only: the
kit never loads it. Copy it to `shop.toml` in a workspace and edit the values.
