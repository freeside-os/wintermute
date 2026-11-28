"""Wintermute Application Layer: Ports, Pipeline Engine, Cost & Knowledge Services."""

from typing import Any

from app.application.ports import (
    AgentHarnessPort,
    BudgetScope,
    JustToolProviderPort,
    PricingCatalogPort,
    StageTurnResult,
    StoragePort,
    WorktreePort,
)
from app.domain.cost import compute_deterministic_embedding

__all__ = [
    "AgentHarnessPort",
    "BudgetScope",
    "CostController",
    "JustToolProviderPort",
    "KnowledgeService",
    "PipelineRunResult",
    "PricingCatalogPort",
    "RequestRoute",
    "SingleAgentRunResult",
    "SingleAgentService",
    "StageTurnResult",
    "StoragePort",
    "WorkUnitPipelineEngine",
    "WorktreePort",
    "compute_deterministic_embedding",
]


def __getattr__(name: str) -> Any:
    if name == "CostController":
        from app.application.cost_service import CostController

        return CostController
    if name == "KnowledgeService":
        from app.application.knowledge_service import KnowledgeService

        return KnowledgeService
    if name in {"PipelineRunResult", "WorkUnitPipelineEngine"}:
        from app.application import pipeline

        return getattr(pipeline, name)
    if name in {"RequestRoute", "SingleAgentRunResult", "SingleAgentService"}:
        from app.application import single_agent_service

        return getattr(single_agent_service, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


