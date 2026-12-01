# Checked stubs for the adsk members the kit's own host code uses, so mypy can
# check fusion-addin/ToolpathCAMKit without Fusion. They follow the Fusion
# 2706.1.17 API definitions (Api/Python/packages/adsk/defs) except that cast()
# and nullable reads return `X | None` and enumeration reads are `int`. Add a
# member only when host code uses it, and cover it in the live acceptance run.
from . import cam as cam
from . import core as core
from . import fusion as fusion

def doEvents() -> None: ...
