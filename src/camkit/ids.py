"""Distinct reference types, so identities of different kinds cannot be mixed up."""

from typing import NewType

# Engine identities.
PartId = NewType("PartId", str)
JobId = NewType("JobId", str)
ReportId = NewType("ReportId", str)
PlanId = NewType("PlanId", str)
ToolLibraryId = NewType("ToolLibraryId", str)
FeatureId = NewType("FeatureId", str)
"""Report feature UUID (datasheet lookups)."""
FeatureTag = NewType("FeatureTag", str)
"""Hex feature tag used by plans (``featureTags``, ``unmachined``)."""
RegionIndex = NewType("RegionIndex", int)
ActionId = NewType("ActionId", str)
"""Plan-scoped action id. Unique only within one plan."""
ToolKey = NewType("ToolKey", str)
"""Plan-scoped tool key into ``plan.tools``."""

# Fusion identities.
InstanceId = NewType("InstanceId", str)
"""UUID of one running kit add-in (one Fusion session)."""
DocumentHandle = NewType("DocumentHandle", str)
"""Opaque handle binding a host instance and its session document handle."""
DataFileId = NewType("DataFileId", str)
"""Fusion ``DataFile.id`` lineage URN: stable across versions, renames and reopen."""
NativeOperationId = NewType("NativeOperationId", int)
"""Fusion ``Operation.operationId``."""

# Workspace identities.
WorkspaceId = NewType("WorkspaceId", str)
