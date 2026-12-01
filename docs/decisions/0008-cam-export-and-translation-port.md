# 0008. Use the CAM export artifact and port an existing translation

Status: Accepted. Implemented as `camkit.cam_export` and the add-in's executor; apply builds from it
([0011](0011-broad-native-apply.md)). The format is still experimental (Engine request open).

## Context

The public plan describes each action by intent, tool and feeds (spindle, cutting feed, stepdown,
stepover). It has no depths, allowances, pass counts, curves or strategy. That is why the kit first
mapped only drilling and a pocket rough pass, and left pocket finishing unsupported.

The Toolpath CAM export artifact is a different Engine output. It is served by the public API as
`camExportUrl` (experimental, undocumented format, "may change in any release") after toolpaths are
calculated for a plan. It states, per pass, the strategy family, drive and boundary curves, levels,
heights with references, stock to leave, leads, links, collision clearances and the faces the
pass machines (as anonymous sheet bodies). It is null when a path tilts the tool. It carries no
`actionId`.

An earlier internal prototype already translates that artifact: 12 Engine tactic families into 11
Fusion strategies (plus turning) with about 2000 lines of pure Python and behavioral tests. The
prototype also records Fusion facts the kit lacked, among them: wait on the generation future instead
of polling each operation, set parameters before adding the operation, set all five heights
explicitly, orient chains so the tool is on the intended side, and the shaft and holder collision
modes.

## Decision

- Keep the public plan for exploration, comparison and shortfalls.
- For apply, calculate toolpaths for the chosen plan, read the export, and translate each pass with
  a typed port of the prototype's translation tables. Keep the kit's receipts and
  ownership. Join export passes to plan actions by setup index, order, feature tags and tool key.
- The prototype draws curves into helper sketches. That conflicts with the kit's rule of no helper
  geometry in the customer's design. The port must decide this explicitly.

## Consequences

- The translation and the executor are a typed port (no `Any`); the prototype's private strings
  were left out. The reader refuses another format version (`cam_export_unsupported`).
- Helper geometry: curves, points and sheets are drawn in one hidden, kit-owned "Toolpath helper
  geometry" component per workspace. It is never a capture target, and a root-body capture is
  refused while it exists (`helper_geometry_present`).
- Each plan costs a toolpath calculation before apply. Whether recalculating an unchanged plan
  bills a full calculation is not documented.
- Export tools are resolved through the plan's tool `source`, not a field of the export.
- Not ported (superseded: see the update below): holds and 3+2, turning, height restating from
  references, polyline-to-arc refit, and tools built from export geometry.
- If the format changes, apply stops with a decode error until the reader is updated.

## Update 2026-12-01 ([0013](0013-merge-with-vibe-kit.md))

- Holds and 3+2, the polyline refit and turning (typed, not wired) were ported from vibe-kit's
  importer. Height restating and tools built from export geometry were deleted, unused.
