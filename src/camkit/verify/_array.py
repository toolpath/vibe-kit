"""numpy array aliases for the verify package."""

from __future__ import annotations

import numpy as np
import numpy.typing as npt

type F64 = npt.NDArray[np.float64]
type I64 = npt.NDArray[np.int64]
type Bool = npt.NDArray[np.bool_]

__all__ = ["F64", "I64", "Bool"]
