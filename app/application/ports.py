"""Outbound I/O protocol ports and shared application boundary types."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from app.domain.cost import CostLedgerEntry, ModelPricing, TokenUsage
from app.domain.models import (
    AgentRole,
    Attachment,
    JustRecipeSpec,
    KnowledgeEntry,
    QueuedFollowup,
    SessionPullRequest,
    SubagentRun,
    Task,
    TaskEvent,
    TaskMessage,
    TaskStatus,
    TurnDisposition,
    WorktreeInfo,
    WorkUnit,
    WorkUnitAttempt,
)

if TYPE_CHECKING:
    from app.bootstrap.config import ModelProfile


class BudgetScope(StrEnum):
    LIFETIME = "LIFETIME"
    FORWARD_LOOKING = "FORWARD_LOOKING"


@dataclass(slots=True)
class StageTurnResult:
    response_text: str
    usage: TokenUsage
    stop_reason: str = "UNSPECIFIED"
    files_modified: bool = False
    model_alias: str = ""
    model_id: str = ""
    conversation_id: str | None = None
    structured_output: Any = None
    disposition: TurnDisposition = TurnDisposition.COMPLETED
    service_tier: str | None = None


StopGateCallback = Callable[[str, int], Awaitable[tuple[bool, str]]]
EventCallback = Callable[[str, dict[str, Any]], None]
InteractionCallback = Callable[[list[dict[str, Any]]], Awaitable[list[str]]]
PreWriteCallback = Callable[[str], Awaitable[str | None]]


@runtime_checkable
class AgentHarnessPort(Protocol):
    async def run_stage_turn(
        self,
        *,
        task: Task,
        work_unit: WorkUnit | None,
        role: AgentRole,
        prompt: str,
        tools: Sequence[Callable[..., Any]],
        worktree_path: str,
        read_only: bool = False,
        stop_gate: StopGateCallback | None = None,
        budget_scope: BudgetScope = BudgetScope.LIFETIME,
        model_override: str | None = None,
        thinking_level_override: str | None = None,
        conversation_id: str | None = None,
        pre_write_callback: PreWriteCallback | None = None,
        interaction_callback: InteractionCallback | None = None,
        event_callback: EventCallback | None = None,
        subagent_tools: dict[str, Sequence[Callable[..., Any]]] | None = None,
        extra_skills: Sequence[str] | None = None,
        exclude_skills: Sequence[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        response_schema: type[Any] | dict[str, Any] | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> StageTurnResult: ...

    async def cancel_task(self, task_id: str) -> None: ...

    def uncancel_task(self, task_id: str) -> None: ...


@runtime_checkable
class StoragePort(Protocol):
    async def initialize(self) -> None: ...

    async def upsert_task(self, task: Task) -> None: ...

    async def patch_task(self, task_id: str, **fields: Any) -> Task | None: ...

    async def get_task(self, task_id: str) -> Task | None: ...

    async def list_tasks(
        self,
        status: TaskStatus | None = None,
        *,
        limit: int | None = None,
        search: str | None = None,
        domain: str | None = None,
        mode: str | None = None,
    ) -> list[Task]: ...

    async def delete_task(self, task_id: str) -> bool: ...

    async def append_task_message(self, message: TaskMessage) -> None: ...

    async def list_task_messages(
        self, task_id: str, limit: int = 200
    ) -> list[TaskMessage]: ...

    async def save_attachments(self, attachments: Sequence[Attachment]) -> None: ...

    async def list_attachments(
        self, task_id: str, *, message_id: str | None = None
    ) -> list[Attachment]: ...

    async def get_attachment(
        self, task_id: str, attachment_id: str
    ) -> Attachment | None: ...

    async def delete_attachments(self, task_id: str) -> int: ...

    async def get_session_stats(
        self, task_ids: Sequence[str]
    ) -> dict[str, tuple[int, int, float]]: ...

    async def upsert_work_unit(self, work_unit: WorkUnit) -> None: ...

    async def upsert_work_units(self, work_units: Sequence[WorkUnit]) -> None: ...

    async def patch_work_unit(self, work_unit_id: str, **fields: Any) -> WorkUnit | None: ...

    async def get_work_unit(self, work_unit_id: str) -> WorkUnit | None: ...

    async def list_work_units(self, task_id: str) -> list[WorkUnit]: ...

    async def record_work_unit_attempt(self, attempt: WorkUnitAttempt) -> None: ...

    async def list_work_unit_attempts(
        self, task_id: str, *, work_unit_id: str | None = None
    ) -> list[WorkUnitAttempt]: ...

    async def retry_work_unit_in_place(
        self,
        work_unit_id: str,
        *,
        prompt: str | None = None,
        title: str | None = None,
        pipeline_template: str | None = None,
        complexity: str | None = None,
        skills: Sequence[str] | None = None,
        from_start: bool = False,
        archive_summary: str = "",
    ) -> tuple[WorkUnit, WorkUnitAttempt]: ...

    async def enqueue_followup(self, followup: QueuedFollowup) -> None: ...

    async def list_followups(self, task_id: str) -> list[QueuedFollowup]: ...

    async def pop_next_followup(self, task_id: str) -> QueuedFollowup | None: ...

    async def clear_followups(self, task_id: str) -> int: ...

    async def upsert_subagent_run(self, run: SubagentRun) -> None: ...

    async def list_subagent_runs(self, task_id: str) -> list[SubagentRun]: ...

    async def append_event(self, event: TaskEvent) -> int: ...

    async def list_events(self, task_id: str, limit: int = 200) -> list[TaskEvent]: ...

    async def list_events_since(
        self,
        task_id: str | None = None,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> list[tuple[int, TaskEvent]]: ...

    async def record_cost_entry(self, entry: CostLedgerEntry) -> None: ...

    async def list_cost_ledger(
        self, *, task_id: str | None = None, limit: int = 100
    ) -> list[CostLedgerEntry]: ...

    async def get_cost_breakdowns(self) -> dict[str, Any]: ...

    async def get_task_usd_spent(self, task_id: str) -> float: ...

    async def get_daily_usd_spent(self, day_prefix: str | None = None) -> float: ...

    async def get_monthly_usd_spent(self, month_prefix: str | None = None) -> float: ...

    async def get_task_token_usage(self, task_id: str) -> TokenUsage: ...

    async def get_daily_token_usage(self, day_prefix: str | None = None) -> TokenUsage: ...

    async def get_monthly_token_usage(self, month_prefix: str | None = None) -> TokenUsage: ...

    async def list_monthly_spend(self, limit: int = 12) -> list[tuple[str, float, TokenUsage]]: ...

    async def list_daily_spend(
        self, month_prefix: str | None = None
    ) -> list[tuple[str, float, TokenUsage]]: ...

    async def reset_current_month_budget(
        self, month_prefix: str | None = None
    ) -> dict[str, Any]: ...

    async def get_cached_pricing(
        self, model_id: str, *, max_age_hours: int = 24
    ) -> ModelPricing | None: ...

    async def upsert_cached_pricing(self, pricing: ModelPricing) -> None: ...

    async def list_cached_pricing(self) -> list[ModelPricing]: ...

    async def upsert_knowledge(self, entry: KnowledgeEntry) -> None: ...

    async def search_knowledge(
        self,
        query: str,
        *,
        query_embedding: Sequence[float] | None = None,
        domain: str | None = None,
        target: str | None = None,
        target_boost: str | None = None,
        limit: int = 5,
    ) -> list[KnowledgeEntry]: ...

    async def list_knowledge(
        self,
        *,
        domain: str | None = None,
        target: str | None = None,
        outcome: str | None = None,
        limit: int = 50,
    ) -> list[KnowledgeEntry]: ...

    async def delete_knowledge(self, entry_id: str) -> bool: ...

    async def replace_target_knowledge(
        self, domain: str, target: str, consolidated: KnowledgeEntry
    ) -> None: ...

    async def get_setting(self, key: str) -> str | None: ...

    async def set_setting(self, key: str, value: str) -> None: ...

    async def checkpoint_wal(self) -> None: ...

    async def reconcile_orphaned_state(self) -> tuple[list[Task], int]: ...

    async def upsert_session_pull_request(
        self, pr: SessionPullRequest
    ) -> SessionPullRequest: ...

    async def list_session_pull_requests(
        self, task_id: str
    ) -> list[SessionPullRequest]: ...

    async def list_session_pull_requests_for_tasks(
        self, task_ids: Sequence[str]
    ) -> dict[str, list[SessionPullRequest]]: ...

    async def list_open_session_pull_requests(self) -> list[SessionPullRequest]: ...

    async def update_session_pull_request_state(
        self,
        pr_id: str,
        *,
        state: str | None = None,
        checks_status: str | None = None,
        head_sha: str | None = None,
        title: str | None = None,
        base: str | None = None,
        url: str | None = None,
    ) -> SessionPullRequest | None: ...

    async def mark_pr_events_dispatched(
        self, pr_id: str, event_keys: Sequence[str]
    ) -> SessionPullRequest | None: ...


@runtime_checkable
class PricingCatalogPort(Protocol):
    async def sync_catalog(self, force: bool = False) -> dict[str, ModelPricing]: ...

    async def resolve_pricing(self, profile: ModelProfile) -> ModelPricing: ...


@runtime_checkable
class WorktreePort(Protocol):
    async def ensure_worktree(
        self, task_id: str, *, use_worktree: bool = True
    ) -> WorktreeInfo: ...

    async def ensure_materialized(
        self, task_id: str, sub_repos: Sequence[str]
    ) -> WorktreeInfo: ...

    async def get_latest_mtime(
        self,
        task_id: str,
        domain: str | None = None,
        target: str | None = None,
    ) -> float: ...

    async def get_git_diff(
        self,
        task_id: str,
        sub_repos: Sequence[str] | None = None,
        *,
        target: str | None = None,
        pathspecs: Sequence[str] | None = None,
    ) -> str: ...

    async def get_scoped_fingerprint(
        self,
        task_id: str,
        domain: str,
        *,
        target: str | None = None,
        pathspecs: Sequence[str] | None = None,
    ) -> str: ...

    async def snapshot_dirty_paths(
        self, task_id: str, sub_repos: Sequence[str] | None = None
    ) -> dict[str, set[str]]: ...

    async def discard_paths(
        self, task_id: str, repo: str, paths: Sequence[str]
    ) -> list[str]: ...

    async def get_structured_diff(
        self, task_id: str, sub_repos: Sequence[str] | None = None
    ) -> list[dict[str, Any]]: ...

    async def commit_changes(
        self,
        task_id: str,
        message: str,
        sub_repos: Sequence[str] | None = None,
        *,
        target: str | None = None,
    ) -> str | None: ...

    async def merge_locally(self, task_id: str) -> list[str]: ...

    async def merge_worktree(
        self, task_id: str, *, strategy: str = "ff"
    ) -> list[dict[str, Any]]: ...

    async def verify_git_completion(
        self, task_id: str, sub_repos: Sequence[str] | None = None
    ) -> dict[str, Any]: ...

    async def push_worktree(
        self,
        task_id: str,
        *,
        remote: str = "origin",
        sub_repos: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]: ...

    async def push_main(
        self,
        task_id: str,
        repos: Sequence[str],
        *,
        remote: str = "origin",
    ) -> list[dict[str, Any]]: ...

    async def list_disk_worktrees(self) -> list[dict[str, Any]]: ...

    async def cleanup_worktree(
        self,
        task_id: str,
        *,
        delete_branch: bool = True,
        delete_remote_branch: bool = True,
    ) -> None: ...

    async def promote_built_packages(
        self, task_id: str, *, prune_superseded: bool = True
    ) -> dict[str, Any]: ...


@runtime_checkable
class JustToolProviderPort(Protocol):
    def discover_recipes(self, reload: bool = False) -> dict[str, JustRecipeSpec]: ...

    def get_build_lock_status(self) -> list[dict[str, Any]]: ...

    def get_tools_for(
        self,
        role: AgentRole,
        domain: str | None = None,
        task_id: str | None = None,
        dispatch_callback: Callable[..., Awaitable[str]] | None = None,
        submit_dag_callback: Callable[..., Awaitable[str]] | None = None,
        troubleshoot_callback: Callable[..., Awaitable[str]] | None = None,
        retry_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
        replace_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
        escalate_callback: Callable[..., Awaitable[str]] | None = None,
        resolve_callback: Callable[..., Awaitable[str]] | None = None,
        skip_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
        cancel_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
        commit_verified_callback: Callable[..., Awaitable[str]] | None = None,
        status_callback: Callable[..., Awaitable[str]] | None = None,
        complete_session_callback: Callable[..., Awaitable[str]] | None = None,
        create_pr_callback: Callable[..., Awaitable[str]] | None = None,
        event_callback: EventCallback | None = None,
    ) -> list[Callable[..., Any]]: ...

    async def run_validator(
        self,
        validator: str,
        *,
        task_id: str,
        domain: str,
        target: str | None = None,
        work_unit_id: str | None = None,
    ) -> tuple[bool, str]: ...


WorkspaceToolProviderPort = JustToolProviderPort


def is_transient_connection_error(exc: Exception) -> bool:
    """Return True for WebSocket or stream drop errors safe to suspend or retry."""
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        cls_name = type(cur).__name__.lower()
        msg = str(cur).lower()
        if "connectionclosed" in cls_name or isinstance(
            cur, (BrokenPipeError, ConnectionResetError)
        ):
            return True
        if (
            "no close frame received or sent" in msg
            or ("connection closed" in msg and ("websocket" in msg or "close frame" in msg))
            or "unexpected eof" in msg
        ):
            return True
        cur = cur.__cause__ or cur.__context__
    return False

