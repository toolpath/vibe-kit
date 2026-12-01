# 0005. Geometry-based binding with evidence, and its limits

Status: Accepted. Since [0011](0011-broad-native-apply.md) the binders are evidence for the maps
only; apply selects what the CAM export states. Limits are real; see [mapping](../mapping.md).

## Context

The Engine does not say which B-rep face a region or feature came from. Region indices are numbered
by the kernel and are valid within one `preparationId`. `splitOrigin` groups regions but is an
opaque label. Fusion face tokens are not comparable across sessions, and a face index is valid
only for one body revision. A wrong face selection silently machines the wrong geometry.

## Decision

Bind each feature to Fusion faces by re-deriving the faces from the feature's datasheet geometry
and the faces read from Fusion, then require exactly one match.

- Holes (`through_hole`, `blind_hole`): cylinders parallel to the machining direction (0.1 degrees),
  axis through the datasheet's mouth center, radius and depth within 0.01 mm, and end topology. A
  through hole needs a proven second opening.
- Pockets (`pocket`): a closed, planar, constant-depth pocket with one outer boundary and no
  islands. The floor plane, the full contour (analytic, or sampled with at most 0.002 mm chord
  error) and the adjacent walls must match.
- A second candidate within tolerance makes the binding `ambiguous` (`duplicate_candidates`),
  whichever is closer.
- Measured discrepancies are stored with the binding as evidence.
- A face is referenced as (occurrence path, body revision, face index). The host re-resolves it and
  refuses on a revision mismatch.
- These engineering tolerances are separate from machining tolerances.

## Consequences

- Only 3 of the 34 datasheet feature types bind (two hole types and the closed pocket).
  Counterbores, countersinks and other coaxial steps, threaded holes, and non-planar, open,
  filleted or island pockets return an unsupported result. The maps cover the rest by region
  matching ([0009](0009-forward-reverse-maps-and-engine-requests.md)).
- The binders never use region indices to find faces. Observed on the fixture plate: region `i` is
  Fusion face `20 - i`, so a join by index would be wrong.
- Fusion face order matched STEP face order on every recorded capture (one geometry). The kit does
  not rely on it.
- Binding evidence follows a mapping-rule version (`MAPPING_VERSION`). A change that could bind a
  different face set bumps it.
