"""Bootstrap and configuration loading for Wintermute."""

from typing import Any

from app.bootstrap.config import (
    AgentRoleConfig,
    ConcurrencyConfig,
    CostConfig,
    MemoryConfig,
    ModelProfile,
    PipelineConfig,
    ServerConfig,
    WintermuteConfig,
    WorkspaceConfig,
    load_config,
)

__all__ = [
    "AgentRoleConfig",
    "AppContainer",
    "ConcurrencyConfig",
    "CostConfig",
    "MemoryConfig",
    "ModelProfile",
    "PipelineConfig",
    "ServerConfig",
    "WintermuteConfig",
    "WorkspaceConfig",
    "build_container",
    "load_config",
]


def __getattr__(name: str) -> Any:
    if name in {"AppContainer", "build_container"}:
        from app.bootstrap import container

        return getattr(container, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


