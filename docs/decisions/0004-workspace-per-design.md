# 0004. One workspace per saved design, keyed by DataFile id

Status: Accepted

## Context

The agent may run from any folder, in any client, across sessions. Document names collide.
Fusion's session handles die with the session. A copy of a design carries the original's operation
attributes.

## Decision

- A workspace is a folder at `<kit root>/workspaces/fusion/<sha256 of the DataFile.id>/`. The
  `DataFile.id` is Fusion's lineage id for a saved design. It survives rename, new versions and
  reopen. A copy or Save As gets a new lineage and so a new workspace.
- An unsaved design supports local reads. Planning needs a workspace and returns `save_required`.
- Initialization is one SQLite transaction. Concurrent first requests converge on one identity row.
  Every resume checks the stored `DataFile.id` (`identity_mismatch`).
- The workspace holds `shop.toml`, `recipes/`, `artifacts/` (content addressed) and
  `.camkit/state.sqlite3`. A `.gitignore` keeps CAD and state out of version control.
- `camkit workspace --document <handle>` and `Workspace.active()` use the same resolver.

## Consequences

- Workspaces live outside the versioned install, so upgrade and uninstall leave them alone.
- A Save As copy has no owned operations. The attributes copied from the original are treated as
  pre-existing and unowned. Preview and verify warn when they overlap bound geometry.
- Within one workspace, document version, body revision and placement still decide whether a
  capture, binding or shop input is reused.
- A tab switch does not change a pinned handle. Writes stop with `stale_document`.
