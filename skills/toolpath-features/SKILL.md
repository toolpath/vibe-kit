---
name: toolpath-features
description: Show, in Autodesk Fusion, how Toolpath reads a part - show its regions as a pickable overlay, colour the part's faces by the machining feature each belongs to, tell two pockets or holes apart, name the feature under a picked face or region, and find the feature a person is pointing at. Use this whenever someone asks to colour, highlight, show or see the features, regions, pockets, holes or setups Toolpath found on a part, asks "what is this face machined as" or "which feature is this", or wants to pick a feature before changing how it is machined. Use it before the toolpath-plan skill when a request names a feature by pointing at it.
---

# Seeing how Toolpath reads the part

Toolpath divides a part's surface into **regions** and groups regions into **features** (a pocket,
a hole, a face, a chamfer), each with the direction it is machined from. A plan machines features.
This skill puts that reading on the part in Fusion, so a person can see it and point at it.

The kit root is `${CLAUDE_PLUGIN_ROOT}` when the kit is installed as a plugin; in a plain clone it is
two folders above this file (the folder holding `loader.py`). The part folder is
`<out>/<part>/`, made by the `toolpath-plan` skill, and a run is `<out>/<part>/run-N/`. Scripts run
in Fusion through its MCP server, one call at a time; the `toolpath-fusion` skill has the rules
that keep Fusion alive, and they apply here.

## Show the regions (the overlay)

Every load (`loader.load` in the `toolpath-fusion` skill) also builds a **region overlay**: a
helper component named "Toolpath regions" holding one mesh body per region, coloured by the
feature that machines it in that run (grey where the run leaves it uncut), and hidden. To show
it, one line in a loader script:

```python
    loader.show_overlay(True)        # False hides it again
```

- Each body is named `region N <feature name>`, for example `region 212 pocket 3`. When the
  person picks one, the selection gives that name: N is the region index a plan spec uses.
- It shows what colours on faces cannot: a face Toolpath split appears as its several regions.
  Prefer it whenever the person wants to point at part of a face, or asks to see regions.
- It stands 0.05 mm off the surface so a click lands on it. It is display geometry: nothing
  machines it, and the part is untouched.
- The load's result says whether it was made (`overlay` in `import.json`). It needs the part's
  `mesh.stl`, which `analyze` saves; for a part analyzed before that, run
  `python3 engine/toolpath.py mesh <part>` and make it directly:
  `loader.region_overlay(PART, RUN + '/fusion/overlay.json', RUN, visible=True)`.
- `loader.clear_overlay()` removes it. The next load replaces it with the new run's.

## Colour the part by feature

Colouring the part's own faces is the lighter view: nothing is added to the document, but a split
face shows one colour (below).

One script call in Fusion. `KIT`, `PART` and `RUN` are absolute paths.

```python
import importlib.util

KIT = '/abs/path/to/vibe-kit'
PART = '/abs/path/to/out/<part>'            # holds part.json and mesh.stl
RUN = PART + '/run-N'

def run(_context: str):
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

- It needs the part's `mesh.stl`. If it is missing, run `python3 engine/toolpath.py mesh <part>` once.
- It colours the open document's one part, which must stand where the planned STEP has it (true
  when the STEP was exported from that document). Faces are matched to regions by position.
- It reads the run's plan: a face has the colour of the feature that machines it last, the finish
  where there is one. Faces the run leaves uncut keep their own appearance.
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

That is the `toolpath-plan` skill's job, with the feature's `regions`, `type` and `direction` from
the legend: see "This face requests" there and "Machine a face a particular way" in its
`references/request-recipes.md`. After the new plan is loaded, colour again: the colours belong
to the run they were made from.
