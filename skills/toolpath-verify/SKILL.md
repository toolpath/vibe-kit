---
name: toolpath-verify
description: Check a Toolpath plan, and the Fusion document made from it, for gouges, unmachined surface and Fusion errors, and say whether each problem comes from Toolpath or from the import. Use this after planning or loading a part whenever someone asks whether a plan is safe, complete, correct or ready, mentions gouging, collisions, leftover or uncut material, or wants to compare Fusion's toolpaths with Toolpath's. Use it before telling anyone a plan is good.
---

# Verifying a plan and its Fusion document

A plan that reports no issues, and a Fusion operation that generates without a warning, have each
been seen to leave material or cut into the part. This skill checks the motion itself against the
part's geometry.

It is one command, run from the person's project (where `out/` is), with the kit's scripts by
their absolute paths: `<kit>` below stands for the kit root's. The kit root is `${CLAUDE_PLUGIN_ROOT}` when the kit is installed as a
Claude Code plugin, or, if that text shows here unexpanded (Codex, or a plain clone), the folder
two levels above this file (the one holding `loader.py`). An installed kit's folder is a cache,
not a place for results.

```sh
python3 <kit>/engine/toolpath.py mesh <part> --out out    # once per part: the mesh the check runs against
python3 <kit>/verify_report.py out/<part>/run-N
```

It reads `part.json` and `mesh.stl` from the run's parent folder (`--part-json` and `--mesh` give
others). It needs numpy, scipy and trimesh; without them it stops at once and prints the `pip
install -r <kit>/requirements.txt` to run. It writes `out/<part>/run-N/report.json` and prints a
table.

## What it checks

It sweeps each operation's tool along its path and measures, for points sampled over the part's
surface, how close the tool came.

- **Gouge:** a tool went into the part deeper than that operation's own stock allowance and
  tolerance. Measured two ways (the surface inside the tool, and the tool's tip and lowest edge
  inside the part); the report says which found it, with depth, operation and region.
- **Unmachined:** no tool came within tolerance of the surface over the whole job. Reported with
  the region and how much of its area.
- **Left at roughing stock:** a pass that leaves stock came close, but no finishing pass did. The
  face still carries that stock (typically 0.127 mm). Reported with the stock and the pass.
- **No toolpath:** an operation in the plan that has no motion at all. Where an uncut face belongs
  to such an operation, the report names it.
- **Not checked:** regions too small to sample, tools it cannot model, and Fusion operations it
  could not match to the plan.
- **Fusion status:** operations Fusion left empty, or warned about, if the loader's status file is
  present.

It runs on Toolpath's own motion (from the CAM export) and, when the Fusion document's operations
have been posted (see the `toolpath-fusion` skill), on Fusion's motion too. Each operation's tool
is swept along its own axis: the tool frame the export states for its action, which on a 3+2 plan
can be tilted off its setup's direction.

## Reading the result

Each finding is classified by where it shows up:

| In Toolpath's motion | In Fusion's motion | It is |
| --- | --- | --- |
| clean | clean | good |
| clean | gouge or uncut | an import problem: the Fusion operation differs from the plan |
| gouge or uncut | either | a Toolpath problem: the plan itself does it |

For each unmachined region the report also says what the plan said about it. That gives three
cases worth telling apart when you report:

1. The plan reports it (an issue such as out of play, with a cause). Expected; pass it on.
2. The plan lists it as unmachined in one setup but a later setup cuts it. Not a problem.
3. **The plan says nothing and the surface is uncut.** This is the important one: the plan looks
   complete and is not. Report the region, its area, and where it is on the part.

## Judging a finding before you report it

The check runs on a faceted mesh, so use judgement at the margins:

- **Do not wave a small reading away as mesh error.** An earlier version of this skill said round
  faces reading just over tolerance were probably faceting. That was wrong: on the part where it
  was first seen, the faces were fillets a finishing pass never reached. Mesh error on these parts
  is a few thousandths of a millimetre, far below any finding the report lists. A steady reading
  near 0.127 mm is roughing stock.
- **A gouge barely over the threshold on a cone or other curved face** (0.05 mm over a fraction of
  a square millimetre) may be the mesh. Report it as marginal and say so; do not drop it.
- **A reading of 2.00 mm means "2 mm or more".** Measurement stops there.
- **Tiny areas on large faces** (a square millimetre on a 300 mm² face) are usually edges and
  corners a round tool cannot reach. Mention them once, grouped.
- **Fusion coverage is only judged when every operation posted and matched.** If any Fusion
  operation was empty, failed to post or could not be matched to the plan, the report says
  "coverage not judged" and lists them. Report those operations as the finding.
- **"No gouges" means none deeper than about 0.08 mm beyond the stock allowance.**

## What it does not check

Say these when you give a clean result, because "clean" is narrower than it sounds:

- Tool holders are not checked. Shanks are, as a separate line.
- Rapid moves are checked only for passing through the part.
- A face lying on the stock's boundary counts as needing no machining.
- In-process stock is not simulated, so a tool hitting material an earlier pass left is not caught.
- Taps, thread mills and unknown tool types are listed as not checked.
- Fixtures and clamps are not checked. A toolpath run saves each vise setup's fixture
  (`fixture-setup-<idx>.glb`), but this check does not read it.

## Reporting

Give the count and the worst case first: "0 gouges; 2 regions unmachined that the plan does not
mention, the walls of a 1.6 mm slot". Then the table. Then what was not checked. Do not call a
plan safe or ready to run on the strength of this check: it is evidence about gouging and coverage,
not a simulation, and nothing here has been posted for a real machine.

## When a check looks wrong

A checker that is wrong is worse than none. If a result contradicts what you can see, test it
against a case with a known answer before believing or dismissing it. The kit's own tests do this
with a box (`tests/test_verify_surface_check.py`), and a real case is in the notes: a finishing
pass known to run 10 mm outside three walls reads clean, and the same pass moved inside the part
reads as gouges of about 10 mm.
