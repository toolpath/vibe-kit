---
name: toolpath-feature-planning
description: Feature planning - see in Autodesk Fusion how Toolpath reads a part, point at a region or feature, and say how it should be machined. Shows Toolpath's regions as a pickable overlay, colours the part by machining feature, tells two pockets or holes apart, names the feature under a picked face or region, and turns "machine this from here" into a new plan. Use this whenever someone says "feature planning" or "plan by feature", asks to colour, highlight, show or see the features, regions, pockets, holes or setups Toolpath found, asks "what is this face machined as" or "which feature is this", or points at geometry and wants it machined differently, ignored, or moved to another setup.
---

# Feature planning

**Feature planning** is the name for this interaction: the person looks at how Toolpath reads the
part, points at a piece of it, and says how that piece should be machined; the plan is made again
and they look at the result. Use the name with the person. It is the same thing the planner in
Toolpath's quoting app does.

Toolpath divides a part's surface into **regions** and groups regions into **features** (a pocket,
a hole, a face, a chamfer), each with the direction it is machined from. A plan machines features.

The kit root is `${CLAUDE_PLUGIN_ROOT}` when the kit is installed as a Claude Code plugin; if that
text shows here unexpanded (Codex, or a plain clone), it is two folders above this file (the folder
holding `loader.py`). The part folder is
`<out>/<part>/`, made by the `toolpath-plan` skill, and a run is `<out>/<part>/run-N/`. Scripts run
in Fusion through its MCP server, one call at a time; the `toolpath-fusion` skill has the rules
that keep Fusion alive, and they apply here.

## The loop

Feature planning works on the **plan alone**. Toolpaths are not calculated, and nothing is loaded
as operations, until the person says the plan is the one they want. A plan takes seconds; its
toolpaths can take minutes, and the person is deciding how to machine the part, not yet looking
at toolpaths.

1. **Plan, without toolpaths.** `python3 engine/toolpath.py plan <part> --plan-only [--overrides F]`.
   If the part has no analysis yet, `analyze` it first. `summary` then gives setups, directions,
   tools and what is left uncut; there are no times until toolpaths are calculated.
2. **Show.** Put the plan on the part: the region overlay (below), coloured by feature, or by
   direction when the question is which side things are cut from. Say in a line what the colours
   mean and that grey regions are left uncut by this plan.
3. **Point.** The person picks one or more regions on the overlay (or faces on the part) and says
   what they want: machine it from another direction, in another setup, as another kind of
   feature, first, or not at all.
4. **Restate and plan again.** Name what was picked ("region 212, part of pocket 3, cut from -Z in
   setup 1"), edit the plan's spec with the `spec` command ("Change how a feature is machined",
   below), and plan again with `--plan-only`. Show the new plan and report what changed for the picked regions and
   anything that became uncut. Repeat from 3.
5. **Commit.** When the person is satisfied ("calculate it", "load it", "go ahead"):
   `python3 engine/toolpath.py toolpaths <part> [run-N]` calculates that plan's toolpaths into the
   same run, and `loader.load` (the `toolpath-fusion` skill) loads it. Only now are there times.

One change per round, unless the person gives several: each plan answers one question. When the
person asks to see the plan or its features "without loading toolpaths", that is steps 1 and 2.

## Show the regions (the overlay)

The **region overlay** is a helper component named "Toolpath regions" holding one mesh body per
region, coloured by how a run machines it (grey where the run leaves it uncut). For a plan that
is not loaded, which is the usual case in feature planning, make it from the run folder; it needs
only the run's `plan.json` and the part's `mesh.stl`:

```python
    r = loader.region_overlay(PART, RUN + '/fusion/overlay.json', RUN)       # by='feature'
    print(r['regions'], r['uncut_regions'], r['legend'])
```

`by` is `'feature'` (every feature its own colour), `'type'` (one per feature type) or
`'direction'` (one per setup, so one per direction the part is cut from; the legend names each
setup and its direction). Making it again replaces it, so changing `by` is the same call.

`unit` is what one pickable body is, the same three the quoting planner offers:

| `unit` | One body is | A pick gives | Use it when |
| --- | --- | --- | --- |
| `'region'` (default) | One region. A face Toolpath split shows as its pieces. | That region. | The person wants part of a face, or asks to see regions or how a face is split. |
| `'face'` | Every region split from one face of the part, together. It looks like the part's own faces. | All of that face's regions. | The person thinks in faces, or the regions look too broken up. |
| `'feature'` | Every region one feature machines. Regions nothing machines stay on their own. | All of that feature's regions. | The person wants to move or change whole features (the planner's default). |

```python
    r = loader.region_overlay(PART, RUN + '/fusion/overlay.json', RUN, by='direction', unit='feature')
```

A body that holds regions of different colours takes the colour most of its area has.

Every load (`loader.load`) also builds it for the loaded run, coloured by feature and hidden:

```python
    loader.show_overlay(True)        # False hides it again
```

- Showing the overlay (or colouring faces) brings up Fusion's **Design** workspace, because that
  is where a click picks one body or one face. In Manufacture a click takes the whole overlay as
  one component. A load of toolpaths leaves the person in Manufacture; showing the plan again
  brings Design back. Say so if they ask why the workspace changed.
- A body's name says what it is and which regions it holds: `region 212 pocket 3`,
  `face 17 regions 4, 6 pocket 3`, `pocket 3 regions 0, 3, 4`. Past six regions the name gives a
  count (`face 0 29 regions 5 features`), and `overlay.json` lists them under that body. When the
  person picks one, the selection gives the name: those regions are what a plan spec or
  `doneRegions` takes.
- It shows what colours on faces cannot: a face Toolpath split appears as its several regions.
  Prefer it whenever the person wants to point at part of a face, or asks to see regions.
- It stands 0.05 mm off the surface so a click lands on it. It is display geometry: nothing
  machines it, and the part is untouched.
- It needs the part's `mesh.stl`, which `analyze` saves; for a part analyzed before that, run
  `python3 engine/toolpath.py mesh <part>` once. A load's result says whether it made one
  (`overlay` in `import.json`).
- `loader.clear_overlay()` removes it. The next load, or the next `region_overlay`, replaces it.

## Colour the part by feature

Colouring the part's own faces is the lighter view: nothing is added to the document, but a split
face shows one colour (below).

One script call in Fusion. `KIT`, `PART` and `RUN` are absolute paths.

```python
import importlib.util

KIT = '/abs/path/to/vibe-kit'
PART = '/abs/path/to/out/<part>'            # holds part.json and mesh.stl
RUN = PART + '/run-N'

def run(_context):
    spec = importlib.util.spec_from_file_location('loader', KIT + '/loader.py')
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    r = loader.color_features(PART, RUN, RUN + '/fusion/colors.json')        # by='feature'
    print(r['colors'], r['features_by_type'], r['uncut_faces'], r['faces_off_the_mesh'])
```

| `by` | Result | Use it when |
| --- | --- | --- |
| `'feature'` (default) | Every machined feature has its own colour: two pockets differ. | The person wants to tell features apart or point at one. This is what "colour by feature" means. |
| `'type'` | Every feature of one type shares a colour: all pockets alike. | The person asks for feature types, or wants a legend short enough to read. |
| `'direction'` | Every setup has its own colour: all that is cut from one direction alike. | The person asks which side, direction or setup things are machined from. Give the legend: setup, direction, colour. |

The run needs only its plan (`--plan-only` is enough); toolpaths need not have been calculated.

- It needs the part's `mesh.stl`. If it is missing, run `python3 engine/toolpath.py mesh <part>` once.
- It colours the open document's one part, which must stand where the planned STEP has it (true
  when the STEP was exported from that document). Faces are matched to regions by position.
- A face has the colour of the feature that machines it last, the finish where there is one.
  Faces the run leaves uncut keep their own appearance.
- On a part with a hundred features it can take a minute or two in Fusion. If the call times out
  on your side, do not send it again: wait, then read `colors.json`, which is written when it ends.
- `loader.clear_colors()` takes the colours off and removes their appearances. Offer it: the
  document is not saved for the person, and the colours are saved with it if they save.

### What to tell the person

Print the counts, not the legend: by feature the legend has one entry per feature and is long.

- How many features were coloured, by type (`features_by_type`), and how many faces are uncut.
- By type, give the short legend (type, colour, faces).
- `faces_off_the_mesh` above zero means the part in Fusion is not the one that was planned. Say
  so and do not trust the colours.
- The limit below, whenever the part has faces Toolpath split.

### A face Toolpath split shows one colour

Colours are applied to Fusion's faces. Toolpath sometimes splits one face into several regions
that belong to different features (a top face around many holes, a wall shared by two pockets),
and such a face can only take the colour of one of them. `part.json` says where this happens: a
region's `splitOrigin` is the face it came from, so two regions with the same `splitOrigin` share a
Fusion face. Say how many faces are split when it is more than a few.

## Name the feature under a face

`colors.json` (`legend`) lists, for each coloured feature: `name` ("pocket 3"), `type`, `color`,
`faces`, and what a plan spec needs to name it: `tag`, `direction`, `setup` (plan setup index) and
`regions`.

- From a face the person picked: its centroid, which Fusion gives in the selection, finds its
  region with `python3 engine/toolpath.py regions <part> --at X Y Z` (mm). Find that region in the
  legend to name the feature, or list every reading of the region with `regions <part> --region N`.
- From a region picked on the overlay: the body's name gives the region index and the feature.
  `RUN/fusion/overlay.json` lists every body with its region and feature tag.
- From a colour or a name the person says ("the orange pocket", "pocket 3"): read the legend.

Read `colors.json` with a search for what you need; do not print it whole.

## Change how a feature is machined

Edit the plan the way Toolpath's quoting planner does: every plan serves its own **spec** (its
setups in order, the features each must machine, by region), and a change is that spec edited and
planned again. Do not hunt for a part feature that happens to match what the person picked: state
the regions they picked as a feature. The `spec` command makes the edit and writes the overrides
file; nothing is hand-written.

```sh
python3 engine/toolpath.py spec <part>                          # the plan as it stands: setups, directions, features
python3 engine/toolpath.py spec <part> --feature auto 0 1 4 6   # one feature of exactly these regions
python3 engine/toolpath.py plan <part> --plan-only --overrides out/<part>/restate-run-N.json
```

| The person says | Edit |
| --- | --- |
| "Group these into one feature", "make this one pocket" | `--feature auto R ...`: one feature of those regions, in the setup that already machines most of them. Name the setup when they say which side: `--feature 2 R ...`. |
| "Machine this from that side", "do this in setup 1" | `--feature N R ...` with that setup's number. For a side the plan has no setup for: `--add-setup X Y Z`, then `--feature` with the new setup's number (add the direction to the part first if it is not listed: `directions <part> --add X Y Z`). |
| "Cut this as a wall / floor / face" | `--feature N R ... --type wall`. Without `--type` the regions are read as the narrowest feature they make, which is usually what is wanted. |
| "Leave this alone", "this is already finished" | `--skip R ...`. `--unskip` takes it back. |
| "Only cut this from here" | `--exclusive N R ...`, after a plan has shown that setup machines them: it only keeps other setups off. |

- Setups are numbered from 1, as the legend and `spec` show them. Several edits can go in one
  command, and they apply to the latest run unless a run is named.
- The regions come from the pick: an overlay body's name, or `overlay.json` where the name gives
  only a count. In Face or Feature units a pick is all of that body's regions.
- A feature that loses regions to the new one is no longer stated: the planner reads what is left
  of it (often as walls or a smaller pocket) and the new plan lists those under `trimmedFeatures`.
  `spec` prints this under `changes`; pass it on in a line.
- The API refuses a statement it cannot honour, and the job fails with `refused_plan_spec: setup
  N: feature M ...`. "reads as no feature" means those regions do not make a feature from that
  setup's direction: say so, and offer another side or a different set of regions. Do not retry
  the same edit.
- After the new plan: show it (the overlay belongs to the run it was made from), then say what
  the picked regions are now, what became of the features they came from, and anything newly
  uncut (`summary`, `diff`).
- A plan spec replaces `setupPlan` and `doneRegions`, which the API refuses beside it. `spec`
  writes a request that states only the spec, with the run's machine, stock, workholding and
  tools kept.
