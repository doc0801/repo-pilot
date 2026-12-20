"""节点输入输出的 Pydantic 模型。"""

from repopilot.schemas.architecture import (
    ArchitectOutput,
    EndpointSpec,
    EntitySpec,
    FieldSpec,
    PageSpec,
    QueryParamSpec,
    SchemaSpec,
)
from repopilot.schemas.plan import DevPlan, ModuleSpec, RequirementSpec
from repopilot.schemas.protocol import (
    AgentPayload,
    ApprovalDecision,
    ArtifactManifest,
    ArtifactRef,
    GateFeedback,
)
from repopilot.schemas.revision import RevisionPlan, RevisionRecord

__all__ = [
    "AgentPayload",
    "ApprovalDecision",
    "ArchitectOutput",
    "ArtifactManifest",
    "ArtifactRef",
    "DevPlan",
    "EndpointSpec",
    "EntitySpec",
    "FieldSpec",
    "GateFeedback",
    "ModuleSpec",
    "PageSpec",
    "QueryParamSpec",
    "RequirementSpec",
    "RevisionPlan",
    "RevisionRecord",
    "SchemaSpec",
]
