"""Dependency injection container wiring domain, application, and outbound adapters."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.adapters.outbound.antigravity_harness import (
    AntigravityHarnessAdapter,
    TurnRunner,
    inspect_rtk_status,
)
from app.adapters.outbound.fstools_cve_scanner import (
    CveAuditRunner,
    FstoolsCveScannerAdapter,
)
from app.adapters.outbound.fstools_update_checker import (
    FstoolsUpdateCheckerAdapter,
    UpdateCheckRunner,
)
from app.adapters.outbound.network_client import NetworkEgressClient
from app.adapters.outbound.pricing_catalog import FeedFetcher, PricingCatalogAdapter
from app.adapters.outbound.rig_synthesizer import (
    CommandRunner,
    RigToolSynthesizer,
    SchemaProvider,
)
from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.adapters.outbound.worktree_manager import WorktreeManagerAdapter
from app.application.cost_service import CostController
from app.application.event_bus import EventBus
from app.application.knowledge_service import KnowledgeService
from app.application.package_watch_service import BuildStatusProvider, PackageWatchService
from app.application.pipeline import WorkUnitPipelineEngine
from app.application.pr_watch_service import PRWatchService
from app.application.scheduler import SessionScheduler
from app.application.session_runner_service import SessionRunnerService
from app.application.workspace_service import WorkspaceService
from app.bootstrap.config import WintermuteConfig, load_config
from app.bootstrap.telemetry import (
    TelemetryRuntime,
    initialize_telemetry,
    wintermute_metrics,
)


@dataclass(slots=True)
class AppContainer:
    """Initialized runtime container for Wintermute services and adapters."""

    config: WintermuteConfig
    workspace_root: Path
    storage: SQLiteStorageAdapter
    pricing_catalog: PricingCatalogAdapter
    cost_controller: CostController
    knowledge_service: KnowledgeService
    worktree_manager: WorktreeManagerAdapter
    just_tools: RigToolSynthesizer
    harness: AntigravityHarnessAdapter
    pipeline_engine: WorkUnitPipelineEngine
    session_runner: SessionRunnerService
    event_bus: EventBus
    scheduler: SessionScheduler
    workspace_service: WorkspaceService
    update_checker: FstoolsUpdateCheckerAdapter | None = None
    cve_scanner: FstoolsCveScannerAdapter | None = None
    package_watch: PackageWatchService | None = None
    pr_watch: PRWatchService | None = None
    network_client: NetworkEgressClient | None = None
    telemetry: TelemetryRuntime | None = None
    _initialized: bool = False

    async def initialize(self, *, sync_pricing: bool = True) -> None:
        if self._initialized:
            return
        if self.telemetry is None:
            self.telemetry = initialize_telemetry(self.config.telemetry)
        rtk_status = inspect_rtk_status(use_rtk=self.config.workspace.use_rtk)
        wintermute_metrics.record_rtk_status(
            enabled=rtk_status["enabled"],
            found=rtk_status["found"],
            sandbox_accessible=rtk_status["sandbox_accessible"],
        )
        await self.storage.initialize()
        await self.cost_controller.sync_daily_limit_from_storage()
        if sync_pricing:
            await self.pricing_catalog.sync_catalog(force=False)
        self._initialized = True

    def shutdown(self) -> None:
        """Flush and shut down OpenTelemetry exporters, MCP client, and runtime hooks."""
        try:
            self.workspace_service.shutdown()
        finally:
            try:
                self.just_tools.shutdown()
            finally:
                if self.telemetry is not None:
                    self.telemetry.shutdown()


def build_container(
    config: WintermuteConfig | None = None,
    *,
    workspace_root: Path | None = None,
    config_path: Path | None = None,
    turn_runner: TurnRunner | None = None,
    command_runner: CommandRunner | None = None,
    dump_provider: SchemaProvider | None = None,
    feed_fetcher: FeedFetcher | None = None,
    update_check_runner: UpdateCheckRunner | None = None,
    cve_audit_runner: CveAuditRunner | None = None,
    build_status_provider: BuildStatusProvider | None = None,
) -> AppContainer:
    """Build and wire an AppContainer from config and optional test doubles."""
    resolved_config = config or load_config(
        workspace_root=workspace_root,
        default_toml_path=config_path,
    )
    event_bus = EventBus()
    storage = SQLiteStorageAdapter(
        db_path=resolved_config.workspace.db_path,
        embedding_dimensions=resolved_config.memory.embedding_dimensions,
        billing_timezone=resolved_config.cost.billing_timezone,
        on_event_persisted=lambda seq, evt: event_bus.publish(
            evt.task_id,
            evt.event_type,
            {"content": evt.content, **evt.metadata},
            seq=seq,
            timestamp=evt.timestamp,
        ),
    )
    pricing_catalog = PricingCatalogAdapter(
        config=resolved_config,
        storage=storage,
        feed_fetcher=feed_fetcher,
    )
    cost_controller = CostController(
        config=resolved_config,
        storage=storage,
        pricing_catalog=pricing_catalog,
    )
    knowledge_service = KnowledgeService(
        config=resolved_config,
        storage=storage,
    )
    worktree_manager = WorktreeManagerAdapter(config=resolved_config)
    network_client = NetworkEgressClient(
        config=resolved_config,
        storage=storage,
    )
    just_tools = RigToolSynthesizer(
        config=resolved_config,
        worktree=worktree_manager,
        schema_provider=dump_provider,
        command_runner=command_runner,
        network_client=network_client,
    )
    harness = AntigravityHarnessAdapter(
        config=resolved_config,
        turn_runner=turn_runner,
        cost_controller=cost_controller,
        storage=storage,
    )
    pipeline_engine = WorkUnitPipelineEngine(
        config=resolved_config,
        storage=storage,
        harness=harness,
        worktree=worktree_manager,
        just_tools=just_tools,
        cost_controller=cost_controller,
        knowledge=knowledge_service,
    )
    session_runner = SessionRunnerService(
        config=resolved_config,
        storage=storage,
        cost_controller=cost_controller,
        harness=harness,
        just_tools=just_tools,
        pipeline_engine=pipeline_engine,
        worktree=worktree_manager,
    )
    scheduler = SessionScheduler(
        config=resolved_config,
        storage=storage,
        session_runner=session_runner,
        cost_controller=cost_controller,
        harness=harness,
        worktree=worktree_manager,
        just_tools=just_tools,
        event_bus=event_bus,
    )
    workspace_service = WorkspaceService(
        config=resolved_config,
        just_tools=just_tools,
        command_runner=command_runner,
    )
    update_checker = FstoolsUpdateCheckerAdapter(
        config=resolved_config,
        runner=update_check_runner,
    )
    cve_scanner = FstoolsCveScannerAdapter(
        config=resolved_config,
        runner=cve_audit_runner,
    )
    package_watch = PackageWatchService(
        config=resolved_config,
        storage=storage,
        update_checker=update_checker,
        scheduler=scheduler,
        event_bus=event_bus,
        cve_scanner=cve_scanner,
        build_status_provider=build_status_provider,
    )
    pr_watch = PRWatchService(
        config=resolved_config,
        storage=storage,
        scheduler=scheduler,
        event_bus=event_bus,
    )
    return AppContainer(
        config=resolved_config,
        workspace_root=resolved_config.workspace.workspace_root,
        storage=storage,
        pricing_catalog=pricing_catalog,
        cost_controller=cost_controller,
        knowledge_service=knowledge_service,
        worktree_manager=worktree_manager,
        just_tools=just_tools,
        harness=harness,
        pipeline_engine=pipeline_engine,
        session_runner=session_runner,
        event_bus=event_bus,
        scheduler=scheduler,
        workspace_service=workspace_service,
        update_checker=update_checker,
        cve_scanner=cve_scanner,
        package_watch=package_watch,
        pr_watch=pr_watch,
        network_client=network_client,
    )

