# Shop inputs (`shop.toml`)

Each job workspace reads `<workspace>/shop.toml` (strict TOML, `schema_version = 1`); the kit never creates it, and the annotated sample `job-template/shop.example.toml` (installed under `<kit root>/releases/{{CAMKIT_VERSION}}/project/`) is never loaded as customer data. Units are mm for lengths, degrees for angles, rpm for spindle speeds and mm/min for feeds. Unknown keys, non-finite numbers, non-unit or non-orthogonal axes and reversed bounds are rejected with the field path. Ask the user for every value; never guess.

- Top-level `material` is `Aluminum`, `LowCarbonSteel` or `StainlessSteel`. `workholding` is the Engine's planning assumption `thinAir`, `syntheticVise` or `vacuumTable` (only then `spoilboard_height_mm`), never a statement about the real fixture.
- `[stock]` is a box: `origin_mm`, `x_axis`, `z_axis` in part space, with `lower_mm`/`upper_mm` corners in that stock frame (each upper greater than lower).
- `[frame]` is the setup WCS in Fusion world space (`origin_mm`, unit and perpendicular `x_axis`, `z_axis`); its `z_axis` picks the top setup for constrained plans.
- `[library]` is optional and sets the tool crib: `source = "document"`, `"fusion_library"` with `url`, or `"file"` with `path` (relative to `shop.toml`), plus optional `[library.presets]` per SDK purpose (`drill = ["..."]`, up to 8 names). Without `[library]` the crib is the active document's tool library.
- `[machine]` has optional `name`, `max_rpm` (positive integer; the machine-limit check) and `tool_change_seconds`.
- `[source]` is optional: what `[stock]` and `[frame]` were measured on (`occurrence_path`, `""` for the root body; `body_revision`; `placement`, 16 numbers row-major part to world, mm). Without it the kit pins them to the part at first use and whenever their values change. A later move or part edit reports them as `remeasure_required`.
- Apply takes every process value (heights, stocks, feeds, cycles) from the plan's CAM export; `[library.presets]` picks each pass's tool preset by purpose. There are no exemplar operations.

## Precedence

Each input is taken whole from the first origin that sets it:

1. an explicit argument in the script: `job.shop_inputs(source, explicit=ShopOverrides(...))`, with `from camkit.workspace import ShopOverrides`;
2. the job's `shop.toml`;
3. values measured from an existing Fusion setup: `job.shop_inputs(source, measured=job.measure_setup(source, op_id))`, where `op_id` is any operation in that setup. Its WCS becomes `frame` and its stock box becomes `stock`.

`shop.summary()` and the apply preview show each effective value's source (`argument`, `shop.toml` or `fusion_setup`). A measured value never replaces one set in `shop.toml`: to adopt it, update the file with the user's OK or pass it explicitly.
