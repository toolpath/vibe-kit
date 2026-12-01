# 0007. Skills as the agent interface

Status: Accepted

## Context

The customer asks Claude Code or Codex in plain language, from whatever folder they are in. Neither
client needs the kit installed in that project. The agent supplies the model, shell and editing
loop. The kit must keep matching math, retries and limits out of the model's hands.

## Decision

- Two personal skills, `toolpath-cam-plan` and `toolpath-cam-apply`, ship from one source tree
  (`skills/`). Setup installs them to `~/.claude/skills` (or `$CLAUDE_CONFIG_DIR/skills`) and
  `~/.agents/skills`.
- Setup substitutes the launcher's absolute path, quoted for the client's shell, and the kit
  version into each skill. The skills work in a desktop agent that does not share the installer's
  PATH.
- Each skill carries recipes: Python scripts the agent reads and runs through `camkit run`.
- Python owns geometry matching, identities, waiting, comparison, units, retries and read-back. The
  agent owns exploration and the user's shop choices.
- Skills never start a model. Descriptions are scoped to a live Fusion part or Toolpath CAM
  planning.
- Setup and repair update unedited copies, keep edited ones (and report them) and never touch
  unrelated skills.

## Consequences

- The client's own permission system gates the launcher. Non-interactive runs need an allow rule.
  Claude Code `-p` without one is denied.
- The skill text is product behavior. Skill discovery was checked in both clients on the
  development machine (with a permission grant for each).
- A saved recipe cannot import sibling files, so each recipe is self-contained and small helpers
  (`recorded_plan`, `report_error`) repeat across recipes.
- Recipes that can spend take `--go`. Without it they reuse recorded results and stop at the first
  metered step with its cost, so the agent never has to judge what spends.
- The skills duplicate the error table in short form. When a code changes, update the skill.

## Update 2026-12-01 ([0013](0013-merge-with-vibe-kit.md))

- Four skills now ship: `toolpath-cam-verify` and `toolpath-fusion-python` joined the two above.
