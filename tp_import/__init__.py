"""Materialize a tp-rs CAM export (`cam_export`) in Fusion 360: native operations, tp-rs's own
toolpaths imported as protected operations, or both; the editable ones optionally suppressed.

`plan` reads the export, `operations` translates its passes and `cld` writes their toolpaths,
all without Fusion; `fusion` is everything that talks to Fusion, imported only when
`materialize` runs.
"""


def materialize(export_path, generate=True, editable="on", cld="off", wait=False, holds=None):
    from . import fusion

    return fusion.materialize(export_path, generate=generate, editable=editable, cld=cld, wait=wait, holds=holds)
