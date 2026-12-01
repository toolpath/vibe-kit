"""Which plan tool (library entry) each export tool is.

An operation takes its tool from the shop's library entry the plan names
(``plan.tools[key].source``: library id + entry index): export tool keys equal
the plan's tool keys. The kit builds no tool from the export's geometry.
"""

from __future__ import annotations

from dataclasses import dataclass

from camkit.cam_export.reader import CamExport
from camkit.cam_export.records import MillingTool
from camkit.engine.records import FusionToolSource, Plan, PlanTool


@dataclass(frozen=True, slots=True)
class ToolOrigin:
    """An export tool joined to the plan's tool of the same key."""

    tool: MillingTool
    plan_tool: PlanTool | None
    """None where the plan has no such key (it should; report it)."""

    @property
    def library_source(self) -> FusionToolSource | None:
        """The library entry the tool came from; None for a synthesized tool."""
        if self.plan_tool is None or not isinstance(
            self.plan_tool.source, FusionToolSource
        ):
            return None
        return self.plan_tool.source


def tool_origins(export: CamExport, plan: Plan) -> dict[str, ToolOrigin]:
    """Each milling tool of the export with its plan tool, by key."""
    return {
        key: ToolOrigin(tool, plan.tools.get(key))
        for key, tool in export.tools.items()
        if isinstance(tool, MillingTool)
    }
