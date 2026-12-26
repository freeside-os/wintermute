"""Async session coordinator & bounded concurrency scheduler for Wintermute M2/M3."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from app.application.attachments import ValidatedUpload, persist_uploads_to_disk
from app.application.cost_service import CostController
from app.application.event_bus import EventBus
from app.application.plan_mode import (
    PLAN_QA_INSTRUCTION_PREFIX,
    PLAN_QA_PREFIX,
    _is_explicit_plan_approval,
    _is_plan_approval_questions,
)
from app.application.ports import (
    AgentHarnessPort,
    EventCallback,
    InteractionCallback,
    JustToolProviderPort,
    StoragePort,
    WorktreePort,
)
from app.application.session_reconciler import reconcile_session
from app.application.session_runner_service import SessionRunnerService
from app.bootstrap.config import WintermuteConfig
from app.domain.models import (
    Attachment,
    QueuedFollowup,
    Task,
    TaskEvent,
    TaskMessage,
    TaskStatus,
    WorkUnitStatus,
    new_conversation_id,
    new_id,
    utcnow_iso,
)

_DEFAULT_SERVER_HOST = "127.0.0.1"
_DEFAULT_SERVER_PORT = 8420
_ACTIVE_SERVER_LEASE_KEY = "active_server_lease"
_DEFAULT_ATTACHMENT_PROMPT = "See attached screenshot."
_MESSAGE_PREVIEW_MAX_LEN = 120
_ABORT_WAIT_TIMEOUT_S = 3.0
_LEASE_HEARTBEAT_INTERVAL_S = 5.0
_WATCHDOG_SWEEP_EVERY_N_TICKS = 6
_STALL_WARNING_THRESHOLD_S = 900.0
_WORKER_SHUTDOWN_TIMEOUT_S = 2.0

# Events already persisted via storage.append_event (which triggers on_event_persisted -> EventBus).
_PERSISTED_EVENT_TYPES = frozenset(
    {
        "STAGE_STARTED",
        "STAGE_STOP_GATE_REJECTED",
        "STAGE_SKIPPED",
        "STAGE_HALTED",
        "STAGE_STALLED",
        "STAGE_ADVANCED_WITH_EXISTING_EDITS",
        "GATE_PASSED",
        "GATE_FAILED",
        "DAG_SUBMITTED",
        "TROUBLESHOOTER_DISPATCHED",
        "TROUBLESHOOTER_COMPLETED",
        "WORK_UNIT_DISPATCHED",
        "WORK_UNIT_UPDATED",
        "WORK_UNIT_RETRY_SCHEDULED",
        "WORK_UNIT_REPLACED",
        "WORK_UNIT_COMMITTED",
        "WORK_UNIT_ESCALATED",
        "WORK_UNIT_FAILED",
        "WORK_UNIT_RESOLVED",
        "WORK_UNIT_SKIPPED",
        "WORK_UNIT_CANCELLED",
        "WORK_UNIT_PAUSED",
        "TASK_WAITING_FOR_INPUT",
        "TASK_INPUT_RECEIVED",
        "TASK_MESSAGE_QUEUED",
        "TASK_FAILED",
        "TASK_COMPLETED",
        "TASK_READY_FOR_REVIEW",
        "TASK_PAUSED",
        "TASK_PAUSED_BUDGET",
        "TASK_CANCELLED",
        "TASK_APPROVED",
        "TASK_QUEUED",
        "BUDGET_GRANTED",
        "NETWORK_EGRESS",
        "STARTUP_RECONCILED",
        "REVIEW_CHANGES_REQUESTED",
    }
)


@dataclass(slots=True)
class ScheduledJob:
    """Queued execution unit for a session turn or WorkUnit resume/retry."""

    task_id: str
    prompt: str
    kind: str = "prompt"  # "prompt" | "work_unit"
    domain: str | None = None
    target: str | None = None
    pipeline_template: str | None = None
    complexity: str | None = None
    skills: tuple[str, ...] = ()
    fast_path: bool = False
    mode: str | None = None
    review_gate: bool | None = None
    plan_mode: bool = False
    model_override: str | None = None
    use_worktree: bool | None = None
    work_unit_id: str | None = None
    from_start: bool = False
    attachments: tuple[Attachment, ...] = ()
    message_persisted: bool = False


@dataclass(slots=True)
class PendingInteraction:
    """In-flight @hooks.on_interaction wait awaiting operator response."""

    task_id: str
    questions: list[dict[str, Any]]
    future: asyncio.Future[list[str]]
    created_at: str = field(default_factory=utcnow_iso)


@dataclass(slots=True)
class SessionScheduler:
    """Bounded async session queue, HITL coordinator, and lifecycle controller."""

    config: WintermuteConfig
    storage: StoragePort
    session_runner: SessionRunnerService
    cost_controller: CostController
    harness: AgentHarnessPort
    worktree: WorktreePort
    just_tools: JustToolProviderPort
    event_bus: EventBus

    _queue: asyncio.Queue[ScheduledJob] = field(
        default_factory=asyncio.Queue, init=False, repr=False
    )
    _queued_ids: list[str] = field(default_factory=list, init=False, repr=False)
    _queued_jobs: dict[str, ScheduledJob] = field(
        default_factory=dict, init=False, repr=False
    )
    _pending_followups: dict[str, deque[ScheduledJob]] = field(
        default_factory=lambda: defaultdict(deque), init=False, repr=False
    )
    _running_tasks: dict[str, asyncio.Task[Any]] = field(
        default_factory=dict, init=False, repr=False
    )
    _pending_interactions: dict[str, PendingInteraction] = field(
        default_factory=dict, init=False, repr=False
    )
    _task_options: dict[str, dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )
    _live_metrics: dict[str, dict[str, Any]] = field(
        default_factory=dict, init=False, repr=False
    )
    _pause_requested: set[str] = field(default_factory=set, init=False, repr=False)
    _cancel_requested: set[str] = field(default_factory=set, init=False, repr=False)
    _session_locks: dict[str, asyncio.Lock] = field(
        default_factory=dict, init=False, repr=False
    )
    _last_activity_at: dict[str, float] = field(
        default_factory=dict, init=False, repr=False
    )
    _stalled_notified: set[str] = field(default_factory=set, init=False, repr=False)
    _workers: list[asyncio.Task[Any]] = field(
        default_factory=list, init=False, repr=False
    )
    _heartbeat_task: asyncio.Task[Any] | None = field(
        default=None, init=False, repr=False
    )
    _started: bool = field(default=False, init=False, repr=False)
    _stopping: bool = field(default=False, init=False, repr=False)
    _started_at: str = field(default_factory=utcnow_iso, init=False, repr=False)
    _server_host: str = field(default=_DEFAULT_SERVER_HOST, init=False, repr=False)
    _server_port: int = field(default=_DEFAULT_SERVER_PORT, init=False, repr=False)

    def set_server_endpoint(self, host: str, port: int) -> None:
        self._server_host = host
        self._server_port = port

    @property
    def max_concurrent_tasks(self) -> int:
        return max(1, int(self.config.concurrency.max_concurrent_tasks))

    @property
    def is_running(self) -> bool:
        return self._started and not self._stopping

    async def start(self, *, enqueue_existing_queued: bool = True) -> None:
        if self._started:
            return
        self._stopping = False
        self._started = True
        self._started_at = utcnow_iso()

        await self.reconcile_on_startup(enqueue_queued=enqueue_existing_queued)

        for idx in range(self.max_concurrent_tasks):
            worker = asyncio.create_task(
                self._worker_loop(idx),
                name=f"wintermute-scheduler-worker-{idx}",
            )
            self._workers.append(worker)

        await self._write_server_lease()
        self._heartbeat_task = asyncio.create_task(
            self._lease_heartbeat_loop(),
            name="wintermute-lease-heartbeat",
        )

    def _task_lock(self, task_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[task_id] = lock
        return lock

    def _get_task_options(self, task: Task) -> dict[str, Any]:
        cached = self._task_options.get(task.id)
        if cached:
            return cached
        persisted = dict(task.task_options or {})
        if persisted:
            self._task_options[task.id] = persisted
        return persisted

    def _job_to_followup_payload(self, job: ScheduledJob) -> dict[str, Any]:
        return {
            "prompt": job.prompt,
            "kind": job.kind,
            "domain": job.domain,
            "target": job.target,
            "pipeline_template": job.pipeline_template,
            "complexity": job.complexity,
            "skills": list(job.skills),
            "fast_path": bool(job.fast_path),
            "mode": job.mode,
            "review_gate": job.review_gate,
            "plan_mode": bool(job.plan_mode),
            "model_override": job.model_override,
            "use_worktree": job.use_worktree,
            "work_unit_id": job.work_unit_id,
            "from_start": bool(job.from_start),
            "message_persisted": bool(job.message_persisted),
        }

    def _job_from_followup_payload(self, task_id: str, payload: dict[str, Any]) -> ScheduledJob:
        return ScheduledJob(
            task_id=task_id,
            prompt=str(payload.get("prompt") or ""),
            kind=str(payload.get("kind") or "prompt"),
            domain=payload.get("domain"),
            target=payload.get("target"),
            pipeline_template=payload.get("pipeline_template"),
            complexity=payload.get("complexity"),
            skills=tuple(payload.get("skills") or ()),
            fast_path=bool(payload.get("fast_path", False)),
            mode=payload.get("mode"),
            review_gate=payload.get("review_gate"),
            plan_mode=bool(payload.get("plan_mode", False)),
            model_override=payload.get("model_override"),
            use_worktree=payload.get("use_worktree"),
            work_unit_id=payload.get("work_unit_id"),
            from_start=bool(payload.get("from_start", False)),
            message_persisted=bool(payload.get("message_persisted", True)),
        )

    async def reconcile_on_startup(
        self, *, enqueue_queued: bool = True
    ) -> tuple[list[Task], int]:
        stale_tasks, interrupted_runs = await self.storage.reconcile_orphaned_state()
        all_tasks = await self.storage.list_tasks(limit=200)
        for t in all_tasks:
            if t.task_options:
                self._task_options[t.id] = dict(t.task_options)
            if t.status in {
                TaskStatus.PAUSED,
                TaskStatus.RUNNING,
                TaskStatus.BLOCKED,
                TaskStatus.WAITING_FOR_INPUT,
            }:
                with contextlib.suppress(Exception):
                    await reconcile_session(
                        t.id,
                        storage=self.storage,
                        worktree=self.worktree,
                        config=self.config,
                        active_task_ids=self._running_tasks.keys(),
                        inspect_git=True,
                        persist=True,
                    )
            if hasattr(self.storage, "list_followups"):
                with contextlib.suppress(Exception):
                    persisted_fups = await self.storage.list_followups(t.id)
                    if persisted_fups and not self._pending_followups.get(t.id):
                        for fup in persisted_fups:
                            self._pending_followups[t.id].append(
                                self._job_from_followup_payload(t.id, fup.payload)
                            )

        if enqueue_queued:
            queued_tasks = await self.storage.list_tasks(status=TaskStatus.QUEUED)
            for t in reversed(queued_tasks):
                if t.id not in self._queued_jobs and t.id not in self._running_tasks:
                    saved_opts = self._get_task_options(t)
                    await self._enqueue_job(
                        ScheduledJob(
                            task_id=t.id,
                            prompt=t.prompt,
                            domain=t.domain,
                            target=t.target,
                            pipeline_template=t.pipeline_template,
                            complexity=saved_opts.get("complexity"),
                            skills=tuple(saved_opts.get("skills") or ()),
                            fast_path=bool(saved_opts.get("fast_path", False)),
                            mode=t.mode,
                            review_gate=t.review_gate,
                            plan_mode=t.plan_mode,
                            model_override=saved_opts.get("model_override"),
                            use_worktree=saved_opts.get("use_worktree"),
                        )
                    )
        return stale_tasks, interrupted_runs

    async def shutdown(self, *, timeout: float = 10.0) -> None:
        if not self._started:
            return
        self._stopping = True

        # Reject pending interaction futures cleanly
        for task_id, pending in list(self._pending_interactions.items()):
            self._pause_requested.add(task_id)
            if not pending.future.done():
                pending.future.cancel()

        # Cancel active execution tasks
        active = list(self._running_tasks.values())
        for t in active:
            if not t.done():
                t.cancel()
        if active:
            await asyncio.wait(active, timeout=timeout)

        # Cancel workers and heartbeat
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._heartbeat_task
        self._heartbeat_task = None

        for w in self._workers:
            if not w.done():
                w.cancel()
        if self._workers:
            await asyncio.wait(self._workers, timeout=_WORKER_SHUTDOWN_TIMEOUT_S)
        self._workers.clear()

        with contextlib.suppress(Exception):
            await self.storage.set_setting(_ACTIVE_SERVER_LEASE_KEY, "")
        with contextlib.suppress(Exception):
            await self.storage.checkpoint_wal()
        self._started = False

    async def _write_server_lease(self) -> None:
        payload = {
            "pid": os.getpid(),
            "host": self._server_host,
            "port": self._server_port,
            "started_at": self._started_at,
            "heartbeat_at": utcnow_iso(),
            "running_task_ids": sorted(self._running_tasks),
            "queued_task_ids": list(self._queued_ids),
        }
        await self.storage.set_setting(_ACTIVE_SERVER_LEASE_KEY, json.dumps(payload))

    async def watchdog_sweep(
        self,
        *,
        stall_threshold_s: float = _STALL_WARNING_THRESHOLD_S,
    ) -> dict[str, list[str]]:
        """Detect SQLite/runtime status drift and stalled active sessions."""
        reconciled_ids: list[str] = []
        stalled_ids: list[str] = []

        running_rows = await self.storage.list_tasks(status=TaskStatus.RUNNING)
        for row in running_rows:
            if row.id in self._running_tasks or row.id in self._queued_jobs:
                continue
            async with self._task_lock(row.id):
                if row.id in self._running_tasks or row.id in self._queued_jobs:
                    continue
                snap = await reconcile_session(
                    row.id,
                    storage=self.storage,
                    worktree=self.worktree,
                    config=self.config,
                    active_task_ids=self._running_tasks.keys(),
                    inspect_git=True,
                    persist=True,
                )
                if snap is not None and snap.reconciled_actions:
                    reconciled_ids.append(row.id)
                    self._emit_scheduler_update(row.id)

        now_mono = time.monotonic()
        for task_id, running_task in list(self._running_tasks.items()):
            if running_task.done() or task_id in self._pending_interactions:
                continue
            last_act = self._last_activity_at.get(task_id)
            if last_act is None:
                self._last_activity_at[task_id] = now_mono
                continue
            idle_s = now_mono - last_act
            if idle_s >= stall_threshold_s and task_id not in self._stalled_notified:
                self._stalled_notified.add(task_id)
                stalled_ids.append(task_id)
                active_tool = str(
                    (self._live_metrics.get(task_id) or {}).get("active_tool") or ""
                )
                msg = (
                    f"Session has emitted no activity for {int(idle_s)}s"
                    + (f" (last tool: {active_tool})" if active_tool else "")
                    + "."
                )
                await self.storage.append_event(
                    TaskEvent(
                        id=new_id("evt"),
                        task_id=task_id,
                        source="watchdog",
                        event_type="STAGE_STALLED",
                        content=msg,
                        metadata={
                            "idle_seconds": int(idle_s),
                            "active_tool": active_tool,
                        },
                    )
                )

        return {"reconciled": reconciled_ids, "stalled": stalled_ids}

    async def _lease_heartbeat_loop(self) -> None:
        ticks = 0
        while not self._stopping:
            try:
                await asyncio.sleep(_LEASE_HEARTBEAT_INTERVAL_S)
                if not self._stopping:
                    await self._write_server_lease()
                    ticks += 1
                    if ticks % _WATCHDOG_SWEEP_EVERY_N_TICKS == 0:
                        with contextlib.suppress(Exception):
                            await self.watchdog_sweep()
            except asyncio.CancelledError:
                break
            except Exception:
                continue

    def _emit_scheduler_update(self, task_id: str = "*") -> None:
        self.event_bus.publish(
            task_id,
            "SCHEDULER_UPDATE",
            self.get_status(),
        )

    def get_live_metrics(self, task_id: str) -> dict[str, Any]:
        entry = self._live_metrics.get(task_id)
        if not entry:
            return {
                "inflight_usage": {},
                "orch_tool_calls": 0,
                "active_tool": "",
                "wu_tool_calls": {},
            }
        return {
            "inflight_usage": {k: dict(v) for k, v in entry["inflight_usage"].items()},
            "orch_tool_calls": int(entry["orch_tool_calls"]),
            "active_tool": str(entry["active_tool"]),
            "wu_tool_calls": dict(entry["wu_tool_calls"]),
        }

    def _ensure_live_metrics(self, task_id: str) -> dict[str, Any]:
        entry = self._live_metrics.get(task_id)
        if entry is None:
            entry = {
                "inflight_usage": {},
                "orch_tool_calls": 0,
                "active_tool": "",
                "wu_tool_calls": {},
            }
            self._live_metrics[task_id] = entry
        return entry

    def _make_event_callback(self, task_id: str) -> EventCallback:
        def _cb(event_type: str, payload: dict[str, Any]) -> None:
            self._last_activity_at[task_id] = time.monotonic()
            self._stalled_notified.discard(task_id)
            if event_type == "TOOL_CALL_STARTED":
                live = self._ensure_live_metrics(task_id)
                tool = str(payload.get("tool") or "unknown")
                args = str(payload.get("args") or "").strip()
                role = str(payload.get("role") or "agent")
                wu_id = payload.get("work_unit_id")
                summary = f"{tool}({args})" if args else tool
                if wu_id:
                    wu_key = str(wu_id)
                    live["wu_tool_calls"][wu_key] = live["wu_tool_calls"].get(wu_key, 0) + 1
                else:
                    live["orch_tool_calls"] = int(live["orch_tool_calls"]) + 1
                    live["active_tool"] = summary
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(
                        self.storage.append_event(
                            TaskEvent(
                                id=new_id("evt"),
                                task_id=task_id,
                                source=role,
                                event_type="TOOL_CALL_STARTED",
                                content=summary,
                                metadata={
                                    "tool": tool,
                                    "role": role,
                                    "work_unit_id": wu_id,
                                },
                            )
                        )
                    )
            elif event_type == "LIVE_USAGE_TICK":
                live = self._ensure_live_metrics(task_id)
                key = str(
                    payload.get("turn_id")
                    or f"{payload.get('work_unit_id') or 'orch'}:{payload.get('role') or 'agent'}"
                )
                live["inflight_usage"][key] = dict(payload)
            elif event_type == "COST_TICK":
                live = self._live_metrics.get(task_id)
                if live is not None:
                    wu_id = payload.get("work_unit_id")
                    role = str(payload.get("role") or "")
                    stale_keys = [
                        k
                        for k, v in live["inflight_usage"].items()
                        if v.get("work_unit_id") == wu_id and str(v.get("role") or "") == role
                    ]
                    for k in stale_keys:
                        live["inflight_usage"].pop(k, None)
                    if wu_id is None:
                        live["active_tool"] = ""

            if event_type not in _PERSISTED_EVENT_TYPES:
                self.event_bus.publish(task_id, event_type, payload)

        return _cb

    def _make_interaction_callback(self, task_id: str) -> InteractionCallback:
        async def _interact(questions: list[dict[str, Any]]) -> list[str]:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[list[str]] = loop.create_future()
            self._pending_interactions[task_id] = PendingInteraction(
                task_id=task_id,
                questions=questions,
                future=fut,
            )
            with contextlib.suppress(Exception):
                await self.storage.patch_task(
                    task_id,
                    pending_interaction={"questions": list(questions)},
                )
            self._emit_scheduler_update(task_id)
            try:
                return await fut
            finally:
                self._pending_interactions.pop(task_id, None)
                self._emit_scheduler_update(task_id)

        return _interact

    async def _enqueue_job(self, job: ScheduledJob) -> None:
        if job.task_id in self._queued_jobs:
            return
        self._queued_ids.append(job.task_id)
        self._queued_jobs[job.task_id] = job
        await self._queue.put(job)
        self._emit_scheduler_update(job.task_id)

    async def create_and_enqueue_session(
        self,
        prompt: str,
        *,
        title: str | None = None,
        domain: str | None = None,
        target: str | None = None,
        pipeline_template: str | None = None,
        complexity: str | None = None,
        skills: Sequence[str] = (),
        fast_path: bool = False,
        mode: str = "multi",
        use_worktree: bool = True,
        review_gate: bool | None = None,
        plan_mode: bool = False,
        model_override: str | None = None,
        max_usd: float | None = None,
        attachments: Sequence[ValidatedUpload] = (),
    ) -> Task:
        clean_prompt = prompt.strip()
        if not clean_prompt and not attachments:
            raise ValueError("Prompt cannot be empty.")
        effective_fast_path = False if plan_mode or mode == "ask" else fast_path
        route = self.session_runner.classify_request(
            clean_prompt,
            domain=domain,
            target=target,
            pipeline_template=pipeline_template,
            complexity=complexity,
            skills=skills,
            fast_path=effective_fast_path,
        )
        resolved_mode = (
            mode if mode in {"single", "multi", "ask"} else ("single" if route.is_fast_path else "multi")
        )
        effective_review_gate = (
            bool(review_gate)
            if review_gate is not None
            else (self.config.pipeline.review_gate if use_worktree else False)
        )
        first_line = clean_prompt.splitlines()[0] if clean_prompt else ""
        default_title = "Screenshot attachment" if attachments else "Wintermute Session"
        task = Task(
            id=new_id("session"),
            title=(title or first_line)[:120] or default_title,
            prompt=clean_prompt,
            status=TaskStatus.QUEUED,
            mode=resolved_mode,
            domain=route.domain,
            target=route.target,
            pipeline_template=route.pipeline_template,
            conversation_id=new_conversation_id(),
            max_usd=max_usd,
            review_gate=effective_review_gate,
            plan_mode=bool(plan_mode) and resolved_mode != "ask",
            touched_repos=(
                [route.domain] if route.domain in self.config.workspace.sub_repos else []
            ),
        )
        opts = {
            "complexity": complexity,
            "skills": list(skills),
            "fast_path": bool(effective_fast_path or route.is_fast_path) and not task.plan_mode,
            "use_worktree": use_worktree,
            "plan_mode": task.plan_mode,
            "model_override": model_override,
        }
        task.task_options = dict(opts)
        await self.storage.upsert_task(task)
        saved_attachments: list[Attachment] = []
        if attachments:
            saved_attachments = persist_uploads_to_disk(
                self.config.workspace.app_data_dir,
                task.id,
                attachments,
                message_id=None,
            )
            await self.storage.save_attachments(saved_attachments)
            task.attachments = list(saved_attachments)
        await self.storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="scheduler",
                event_type="TASK_QUEUED",
                content=f"Queued session ({resolved_mode}, domain={route.domain}, pipeline={route.pipeline_template}).",
                metadata={"mode": resolved_mode, "domain": route.domain},
            )
        )
        self._task_options[task.id] = opts
        await self._enqueue_job(
            ScheduledJob(
                task_id=task.id,
                prompt=clean_prompt,
                domain=route.domain,
                target=route.target,
                pipeline_template=route.pipeline_template,
                complexity=complexity,
                skills=tuple(skills),
                fast_path=bool(effective_fast_path or route.is_fast_path) and not task.plan_mode,
                mode=resolved_mode,
                review_gate=effective_review_gate,
                plan_mode=task.plan_mode,
                model_override=model_override,
                use_worktree=use_worktree,
                attachments=tuple(saved_attachments),
            )
        )
        return task

    def queued_followups_count(self, task_id: str) -> int:
        pending = self._pending_followups.get(task_id)
        return len(pending) if pending else 0

    def _resolve_use_worktree(self, task: Task) -> bool | None:
        saved_opts = self._get_task_options(task)
        use_wt = saved_opts.get("use_worktree")
        if use_wt is None and task.worktree_path:
            use_wt = (
                os.path.abspath(task.worktree_path)
                != os.path.abspath(self.config.workspace.workspace_root)
            )
        return use_wt

    def _clear_halt_flags(self, task_id: str) -> None:
        self._pause_requested.discard(task_id)
        self._cancel_requested.discard(task_id)
        if hasattr(self.harness, "uncancel_task"):
            self.harness.uncancel_task(task_id)

    async def _abort_active_execution(self, task_id: str) -> None:
        if task_id in self._queued_jobs:
            self._queued_jobs.pop(task_id, None)
            if task_id in self._queued_ids:
                self._queued_ids.remove(task_id)

        pending = self._pending_interactions.get(task_id)
        if pending is not None and not pending.future.done():
            pending.future.cancel()

        await self.harness.cancel_task(task_id)

        running = self._running_tasks.get(task_id)
        if running is not None and not running.done():
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(running), timeout=_ABORT_WAIT_TIMEOUT_S)

    def _is_awaiting_plan_review(self, task: Task) -> bool:
        if not task.plan_mode or task.plan_approved:
            return False
        if task.status != TaskStatus.WAITING_FOR_INPUT:
            return False
        if (task.plan_markdown or "").strip():
            return True
        pending = self._pending_interactions.get(task.id)
        if pending is not None and _is_plan_approval_questions(pending.questions):
            return True
        return False

    @staticmethod
    def _is_plan_approval_answer(
        answers: Sequence[str], questions: Sequence[dict[str, Any]] = ()
    ) -> bool:
        if not answers:
            return False
        joined = " ".join(str(a).strip() for a in answers if str(a).strip())
        if _is_explicit_plan_approval(joined):
            return True
        norm = " ".join(joined.lower().split())
        if not norm or "revise" in norm or norm.startswith(PLAN_QA_PREFIX.lower()):
            return False
        for q in questions:
            if not isinstance(q, dict):
                continue
            for opt in q.get("options") or ():
                if not isinstance(opt, dict):
                    continue
                opt_text = " ".join(str(opt.get("text") or "").strip().lower().split())
                opt_id = " ".join(str(opt.get("id") or "").strip().lower().split())
                if "approve" in opt_text and "revise" not in opt_text and norm == opt_text:
                    return True
                if opt_id == "approve" and norm == opt_id:
                    return True
        return False

    async def send_message(
        self,
        task_id: str,
        prompt: str,
        *,
        fast_path: bool | None = None,
        model_override: str | None = None,
        attachments: Sequence[ValidatedUpload] = (),
    ) -> Task:
        clean = prompt.strip()
        if not clean and not attachments:
            raise ValueError("Message cannot be empty.")
        task = await self.session_runner.resolve_session(task_id)
        if task.status == TaskStatus.WAITING_FOR_INPUT:
            if self._is_awaiting_plan_review(task):
                saved_opts = self._get_task_options(task)
                use_wt = self._resolve_use_worktree(task)
                msg_id = new_id("msg")
                saved_attachments: list[Attachment] = []
                if attachments:
                    saved_attachments = persist_uploads_to_disk(
                        self.config.workspace.app_data_dir,
                        task.id,
                        attachments,
                        message_id=msg_id,
                    )
                    await self.storage.save_attachments(saved_attachments)
                await self.storage.append_task_message(
                    TaskMessage(
                        id=msg_id,
                        task_id=task.id,
                        sender="user",
                        content=clean,
                        attachments=list(saved_attachments),
                    )
                )
                qa_prompt = f"{PLAN_QA_INSTRUCTION_PREFIX}{clean or _DEFAULT_ATTACHMENT_PROMPT}"
                pending = self._pending_interactions.get(task.id)
                if pending is not None and not pending.future.done():
                    self._pending_interactions.pop(task.id, None)
                    task.status = TaskStatus.RUNNING
                    task.pending_question = None
                    task.pending_interaction = None
                    task.plan_approved = False
                    task.updated_at = utcnow_iso()
                    await self.storage.patch_task(
                        task.id,
                        status=TaskStatus.RUNNING,
                        pending_question=None,
                        pending_interaction=None,
                        plan_approved=False,
                        updated_at=task.updated_at,
                    )
                    await self.storage.append_event(
                        TaskEvent(
                            id=new_id("evt"),
                            task_id=task.id,
                            source="scheduler",
                            event_type="TASK_INPUT_RECEIVED",
                            content=(clean or _DEFAULT_ATTACHMENT_PROMPT)[:400],
                            metadata={"plan_qa": True, "message_id": msg_id},
                        )
                    )
                    pending.future.set_result([qa_prompt])
                    self._emit_scheduler_update(task.id)
                    return task

                task.status = TaskStatus.QUEUED
                task.pending_question = None
                task.pending_interaction = None
                task.error_message = None
                task.completion_report = None
                task.plan_approved = False
                task.updated_at = utcnow_iso()
                await self.storage.patch_task(
                    task.id,
                    status=TaskStatus.QUEUED,
                    pending_question=None,
                    pending_interaction=None,
                    error_message=None,
                    completion_report=None,
                    plan_approved=False,
                    updated_at=task.updated_at,
                )
                preview = clean[:120] if clean else f"{len(saved_attachments)} attachment(s)"
                await self.storage.append_event(
                    TaskEvent(
                        id=new_id("evt"),
                        task_id=task.id,
                        source="scheduler",
                        event_type="TASK_QUEUED",
                        content=f"Queued plan Q&A turn: {preview}",
                        metadata={"follow_up": True, "plan_qa": True, "message_id": msg_id},
                    )
                )
                await self._enqueue_job(
                    ScheduledJob(
                        task_id=task.id,
                        prompt=qa_prompt,
                        domain=task.domain,
                        target=task.target,
                        pipeline_template=task.pipeline_template,
                        complexity=saved_opts.get("complexity"),
                        skills=tuple(saved_opts.get("skills", ())),
                        fast_path=(
                            bool(fast_path)
                            if fast_path is not None
                            else bool(saved_opts.get("fast_path", False))
                        ),
                        mode=task.mode,
                        review_gate=task.review_gate,
                        plan_mode=task.plan_mode,
                        model_override=model_override or saved_opts.get("model_override"),
                        use_worktree=use_wt,
                        attachments=tuple(saved_attachments),
                        message_persisted=True,
                    )
                )
                return task
            return await self.answer_interaction(task.id, [clean or _DEFAULT_ATTACHMENT_PROMPT])
        if task.status == TaskStatus.CANCELLED:
            raise RuntimeError(f"Session '{task.id}' is CANCELLED; resume it before sending messages.")

        saved_opts = self._get_task_options(task)
        use_wt = self._resolve_use_worktree(task)

        msg_id = new_id("msg")
        saved_attachments = []
        if attachments:
            saved_attachments = persist_uploads_to_disk(
                self.config.workspace.app_data_dir,
                task.id,
                attachments,
                message_id=msg_id,
            )
            await self.storage.save_attachments(saved_attachments)

        job = ScheduledJob(
            task_id=task.id,
            prompt=clean,
            domain=task.domain,
            target=task.target,
            pipeline_template=task.pipeline_template,
            complexity=saved_opts.get("complexity"),
            skills=tuple(saved_opts.get("skills", ())),
            fast_path=bool(fast_path) if fast_path is not None else bool(saved_opts.get("fast_path", False)),
            mode=task.mode,
            review_gate=task.review_gate,
            plan_mode=task.plan_mode,
            model_override=model_override or saved_opts.get("model_override"),
            use_worktree=use_wt,
            attachments=tuple(saved_attachments),
            message_persisted=True,
        )

        if task.id in self._running_tasks or task.id in self._queued_jobs:
            await self.storage.append_task_message(
                TaskMessage(
                    id=msg_id,
                    task_id=task.id,
                    sender="user",
                    content=clean,
                    attachments=list(saved_attachments),
                )
            )
            self._pending_followups[task.id].append(job)
            await self.storage.enqueue_followup(
                QueuedFollowup(
                    id=new_id("fup"),
                    task_id=task.id,
                    payload=self._job_to_followup_payload(job),
                )
            )
            queued_n = len(self._pending_followups[task.id])
            preview = clean[:_MESSAGE_PREVIEW_MAX_LEN] if clean else f"{len(saved_attachments)} attachment(s)"
            await self.storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="scheduler",
                    event_type="TASK_MESSAGE_QUEUED",
                    content=f"Queued follow-up message ({queued_n} pending): {preview}",
                    metadata={"queued_count": queued_n, "message_id": msg_id},
                )
            )
            self._emit_scheduler_update(task.id)
            return task

        self._clear_halt_flags(task.id)

        if task.status == TaskStatus.READY_FOR_REVIEW:
            await self.session_runner.request_changes(task.id, clean or _DEFAULT_ATTACHMENT_PROMPT)

        task.status = TaskStatus.QUEUED
        task.error_message = None
        task.completion_report = None
        task.updated_at = utcnow_iso()
        await self.storage.patch_task(
            task.id,
            status=TaskStatus.QUEUED,
            error_message=None,
            completion_report=None,
            updated_at=task.updated_at,
        )
        await self.storage.append_task_message(
            TaskMessage(
                id=msg_id,
                task_id=task.id,
                sender="user",
                content=clean,
                attachments=list(saved_attachments),
            )
        )
        preview = clean[:_MESSAGE_PREVIEW_MAX_LEN] if clean else f"{len(saved_attachments)} attachment(s)"
        await self.storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="scheduler",
                event_type="TASK_QUEUED",
                content=f"Queued follow-up turn: {preview}",
                metadata={"follow_up": True},
            )
        )
        await self._enqueue_job(job)
        return task

    def _apply_plan_review_answer(
        self,
        task: Task,
        cleaned_answers: Sequence[str],
        questions: Sequence[dict[str, Any]] = (),
    ) -> None:
        if not task.plan_mode:
            return
        if self._is_plan_approval_answer(cleaned_answers, questions):
            task.plan_approved = True
        elif any("revise" in a.lower() for a in cleaned_answers):
            task.plan_approved = False

    async def answer_interaction(self, task_id: str, answers: list[str]) -> Task:
        task = await self.session_runner.resolve_session(task_id)
        cleaned_answers = [str(a).strip() for a in answers if str(a).strip()]
        if not cleaned_answers:
            raise ValueError("Answer cannot be empty.")
        answer_text = "; ".join(cleaned_answers)

        pending = self._pending_interactions.get(task.id)
        if pending is not None and not pending.future.done():
            self._pending_interactions.pop(task.id, None)
            self._apply_plan_review_answer(task, cleaned_answers, pending.questions)
            task.status = TaskStatus.RUNNING
            task.pending_question = None
            task.pending_interaction = None
            task.updated_at = utcnow_iso()
            await self.storage.patch_task(
                task.id,
                status=TaskStatus.RUNNING,
                plan_approved=task.plan_approved,
                pending_question=None,
                pending_interaction=None,
                updated_at=task.updated_at,
            )
            await self.storage.append_task_message(
                TaskMessage(
                    id=new_id("msg"),
                    task_id=task.id,
                    sender="user",
                    content=f"[Answer] {answer_text}",
                )
            )
            await self.storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="scheduler",
                    event_type="TASK_INPUT_RECEIVED",
                    content=answer_text[:400],
                    metadata={"answers": cleaned_answers},
                )
            )
            pending.future.set_result(cleaned_answers)
            self._emit_scheduler_update(task.id)
            return task

        if task.status != TaskStatus.WAITING_FOR_INPUT:
            raise RuntimeError(f"Session '{task.id}' is not waiting for input (status={task.status.value}).")

        # Plan-approval / post-restart recovery path: persist answer message and enqueue continuation turn
        question_ctx = task.pending_question or "Pending question"
        await self.storage.append_task_message(
            TaskMessage(
                id=new_id("msg"),
                task_id=task.id,
                sender="user",
                content=f"[Answer] {answer_text}",
            )
        )
        persisted_questions = list(
            (task.pending_interaction or {}).get("questions") or ()
        )
        self._apply_plan_review_answer(task, cleaned_answers, persisted_questions)
        task.pending_question = None
        task.pending_interaction = None
        task.status = TaskStatus.QUEUED
        task.error_message = None
        task.completion_report = None
        task.updated_at = utcnow_iso()
        await self.storage.patch_task(
            task.id,
            status=TaskStatus.QUEUED,
            plan_approved=task.plan_approved,
            pending_question=None,
            pending_interaction=None,
            error_message=None,
            completion_report=None,
            updated_at=task.updated_at,
        )
        await self.storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="scheduler",
                event_type="TASK_INPUT_RECEIVED",
                content=answer_text[:400],
                metadata={"answers": cleaned_answers, "resumed_after_restart": True},
            )
        )
        followup_prompt = f"User answered your question ('{question_ctx}'): {answer_text}"
        saved_opts = self._get_task_options(task)
        await self._enqueue_job(
            ScheduledJob(
                task_id=task.id,
                prompt=followup_prompt,
                domain=task.domain,
                target=task.target,
                pipeline_template=task.pipeline_template,
                fast_path=bool(saved_opts.get("fast_path", False)),
                mode=task.mode,
                review_gate=task.review_gate,
                plan_mode=task.plan_mode,
                model_override=saved_opts.get("model_override"),
                use_worktree=saved_opts.get("use_worktree"),
                message_persisted=True,
            )
        )
        return task

    async def approve_session(self, task_id: str) -> Task:
        if task_id in self._running_tasks or task_id in self._queued_jobs:
            raise RuntimeError(
                "Session has an active or queued run; wait for it to finish before approving."
            )
        task = await self.session_runner.approve_session(task_id)
        self.event_bus.publish(
            task.id,
            "TASK_COMPLETED",
            {
                "status": task.status.value,
                "approved": True,
            },
        )
        self._emit_scheduler_update(task.id)
        return task

    async def pause_session(self, task_id: str) -> Task:
        async with self._task_lock(task_id):
            task = await self.session_runner.resolve_session(task_id)
            if task.status.is_terminal:
                raise RuntimeError(f"Cannot pause terminal session '{task.id}' ({task.status.value}).")

            self._pause_requested.add(task.id)
            await self._abort_active_execution(task.id)

            task = await self.storage.get_task(task.id) or task
            task.status = TaskStatus.PAUSED
            task.pending_question = None
            task.pending_interaction = None
            task.updated_at = utcnow_iso()
            patched = await self.storage.patch_task(
                task.id,
                status=TaskStatus.PAUSED,
                pending_question=None,
                pending_interaction=None,
                updated_at=task.updated_at,
            )
            if patched is not None:
                task = patched
            await self.storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="scheduler",
                    event_type="TASK_PAUSED",
                    content="Session paused by operator.",
                    metadata={},
                )
            )
            self._emit_scheduler_update(task.id)
            return task

    async def resume_session(
        self, task_id: str, *, prompt: str | None = None
    ) -> Task:
        async with self._task_lock(task_id):
            task = await self.session_runner.resolve_session(task_id)
            if task.id in self._running_tasks or task.id in self._queued_jobs:
                return task
            self._clear_halt_flags(task.id)

            if task.status == TaskStatus.PAUSED_BUDGET:
                verdict = await self.cost_controller.check_budget(task)
                if not verdict.allowed:
                    raise RuntimeError(verdict.reason)

            task.status = TaskStatus.QUEUED
            task.error_message = None
            task.completion_report = None
            task.updated_at = utcnow_iso()
            patched = await self.storage.patch_task(
                task.id,
                status=TaskStatus.QUEUED,
                error_message=None,
                completion_report=None,
                updated_at=task.updated_at,
            )
            if patched is not None:
                task = patched
            await self.storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="scheduler",
                    event_type="TASK_QUEUED",
                    content="Session resumed and queued for execution.",
                    metadata={},
                )
            )
            saved_opts = self._get_task_options(task)
            use_wt = self._resolve_use_worktree(task)
            if prompt and prompt.strip():
                resume_prompt = prompt.strip()
            else:
                prior_msgs = await self.storage.list_task_messages(task.id)
                if prior_msgs:
                    resume_prompt = (
                        "Continue and resume answering from where you left off."
                        if task.mode == "ask"
                        else "Continue and resume from where you left off. Check the current WorkUnit Status Ledger and worktree git status, complete any remaining work, and wrap up."
                    )
                else:
                    resume_prompt = task.prompt
            await self._enqueue_job(
                ScheduledJob(
                    task_id=task.id,
                    prompt=resume_prompt,
                    domain=task.domain,
                    target=task.target,
                    pipeline_template=task.pipeline_template,
                    fast_path=bool(saved_opts.get("fast_path", False)),
                    mode=task.mode,
                    review_gate=task.review_gate,
                    plan_mode=task.plan_mode,
                    model_override=saved_opts.get("model_override"),
                    use_worktree=use_wt,
                )
            )
            return task

    async def cancel_session(self, task_id: str) -> Task:
        async with self._task_lock(task_id):
            task = await self.session_runner.resolve_session(task_id)
            self._cancel_requested.add(task.id)
            self._pause_requested.discard(task.id)
            self._pending_followups.pop(task.id, None)
            await self.storage.clear_followups(task.id)
            await self._abort_active_execution(task.id)

            task = await self.storage.get_task(task.id) or task
            task.status = TaskStatus.CANCELLED
            task.pending_question = None
            task.pending_interaction = None
            task.updated_at = utcnow_iso()
            patched = await self.storage.patch_task(
                task.id,
                status=TaskStatus.CANCELLED,
                pending_question=None,
                pending_interaction=None,
                updated_at=task.updated_at,
            )
            if patched is not None:
                task = patched
            for wu in await self.storage.list_work_units(task.id):
                if wu.status in {WorkUnitStatus.RUNNING.value, WorkUnitStatus.PENDING.value, WorkUnitStatus.PAUSED.value}:
                    await self.storage.patch_work_unit(
                        wu.id,
                        status=WorkUnitStatus.CANCELLED,
                        pause_reason="",
                    )
            await self.storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="scheduler",
                    event_type="TASK_CANCELLED",
                    content="Session cancelled by operator.",
                    metadata={},
                )
            )
            self._emit_scheduler_update(task.id)
            return task

    async def enqueue_work_unit_resume(
        self,
        work_unit_id: str,
        *,
        from_start: bool = False,
        hint: str | None = None,
    ) -> Task:
        wu = await self.storage.get_work_unit(work_unit_id)
        if wu is None:
            raise KeyError(f"WorkUnit '{work_unit_id}' not found")
        task = await self.storage.get_task(wu.task_id)
        if task is None:
            raise KeyError(f"Session '{wu.task_id}' not found")
        if task.id in self._running_tasks or task.id in self._queued_jobs:
            raise RuntimeError(f"Session '{task.id}' is already running or queued.")

        self._clear_halt_flags(task.id)

        task.status = TaskStatus.QUEUED
        task.error_message = None
        task.completion_report = None
        task.updated_at = utcnow_iso()
        await self.storage.patch_task(
            task.id,
            status=TaskStatus.QUEUED,
            error_message=None,
            completion_report=None,
            updated_at=task.updated_at,
        )
        await self.storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="scheduler",
                event_type="TASK_QUEUED",
                content=f"Queued WorkUnit {wu.id} ({'retry' if from_start else 'resume'}).",
                metadata={"work_unit_id": wu.id, "from_start": from_start},
            )
        )
        saved_opts = self._get_task_options(task)
        await self._enqueue_job(
            ScheduledJob(
                task_id=task.id,
                prompt=(hint or "").strip(),
                kind="work_unit",
                work_unit_id=wu.id,
                from_start=from_start,
                use_worktree=saved_opts.get("use_worktree"),
                model_override=saved_opts.get("model_override"),
            )
        )
        return task

    async def grant_budget_and_maybe_resume(
        self, task_id: str, extra_usd: float, *, auto_resume: bool = True
    ) -> Task:
        before = await self.session_runner.resolve_session(task_id)
        was_paused_budget = before.status == TaskStatus.PAUSED_BUDGET
        task = await self.session_runner.grant_task_budget(before.id, extra_usd)
        if auto_resume and was_paused_budget:
            verdict = await self.cost_controller.check_budget(task)
            if verdict.allowed:
                task = await self.resume_session(task.id)
        return task

    async def update_daily_budget_and_maybe_resume(
        self, amount: float, *, additive: bool = False, auto_resume: bool = True
    ) -> tuple[float, list[str]]:
        new_limit, _ = await self.session_runner.update_daily_budget(
            amount, additive=additive
        )
        resumed_ids: list[str] = []
        if auto_resume:
            paused = await self.storage.list_tasks(status=TaskStatus.PAUSED_BUDGET)
            for t in paused:
                verdict = await self.cost_controller.check_budget(t)
                if verdict.allowed:
                    await self.resume_session(t.id)
                    resumed_ids.append(t.id)
        return new_limit, resumed_ids

    async def _worker_loop(self, worker_idx: int) -> None:
        while not self._stopping:
            try:
                job = await self._queue.get()
            except asyncio.CancelledError:
                break
            try:
                queued_job = self._queued_jobs.pop(job.task_id, None)
                if job.task_id in self._queued_ids:
                    self._queued_ids.remove(job.task_id)
                if queued_job is None:
                    # Job was removed while queued (paused or cancelled)
                    continue
                if job.task_id in self._cancel_requested or job.task_id in self._pause_requested:
                    continue
                task_row = await self.storage.get_task(job.task_id)
                if task_row is None or task_row.status in {
                    TaskStatus.CANCELLED,
                    TaskStatus.PAUSED,
                }:
                    continue

                runner_task = asyncio.create_task(
                    self._execute_job(queued_job),
                    name=f"wintermute-session-{job.task_id}",
                )
                self._running_tasks[job.task_id] = runner_task
                self._last_activity_at[job.task_id] = time.monotonic()
                self._stalled_notified.discard(job.task_id)
                self._emit_scheduler_update(job.task_id)
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await runner_task
            finally:
                self._running_tasks.pop(job.task_id, None)
                self._last_activity_at.pop(job.task_id, None)
                self._stalled_notified.discard(job.task_id)
                if job.task_id in self._live_metrics:
                    self._live_metrics[job.task_id]["inflight_usage"].clear()
                    self._live_metrics[job.task_id]["active_tool"] = ""
                with contextlib.suppress(Exception):
                    await self._maybe_drain_pending_followup(job.task_id)
                self._emit_scheduler_update(job.task_id)
                self._queue.task_done()

    async def _maybe_drain_pending_followup(self, task_id: str) -> None:
        if (
            self._stopping
            or task_id in self._cancel_requested
            or task_id in self._pause_requested
            or task_id in self._queued_jobs
            or task_id in self._running_tasks
        ):
            return
        pending_q = self._pending_followups.get(task_id)
        if not pending_q:
            persisted = await self.storage.pop_next_followup(task_id)
            if persisted is None:
                return
            next_job = self._job_from_followup_payload(task_id, persisted.payload)
        else:
            next_job = pending_q.popleft()
            if not pending_q:
                self._pending_followups.pop(task_id, None)
            with contextlib.suppress(Exception):
                await self.storage.pop_next_followup(task_id)
        task_row = await self.storage.get_task(task_id)
        if task_row is None or task_row.status in {
            TaskStatus.CANCELLED,
            TaskStatus.PAUSED,
            TaskStatus.PAUSED_BUDGET,
            TaskStatus.WAITING_FOR_INPUT,
        }:
            return
        if task_row.status == TaskStatus.READY_FOR_REVIEW:
            with contextlib.suppress(Exception):
                await self.session_runner.request_changes(
                    task_row.id, next_job.prompt or _DEFAULT_ATTACHMENT_PROMPT
                )
        task_row.status = TaskStatus.QUEUED
        task_row.error_message = None
        task_row.completion_report = None
        task_row.updated_at = utcnow_iso()
        await self.storage.patch_task(
            task_row.id,
            status=TaskStatus.QUEUED,
            error_message=None,
            completion_report=None,
            updated_at=task_row.updated_at,
        )
        await self._enqueue_job(next_job)

    async def _execute_job(self, job: ScheduledJob) -> None:
        event_cb = self._make_event_callback(job.task_id)
        interaction_cb = self._make_interaction_callback(job.task_id)
        try:
            if job.kind == "work_unit" and job.work_unit_id:
                await self.session_runner.resume_work_unit(
                    job.work_unit_id,
                    from_start=job.from_start,
                    prompt=job.prompt or None,
                    model_override=job.model_override,
                    use_worktree=job.use_worktree,
                    event_callback=event_cb,
                    interaction_callback=interaction_cb,
                )
            else:
                await self.session_runner.execute_prompt(
                    job.prompt,
                    task_id=job.task_id,
                    domain=job.domain,
                    target=job.target,
                    pipeline_template=job.pipeline_template,
                    complexity=job.complexity,
                    skills=job.skills,
                    fast_path=job.fast_path,
                    mode=job.mode,
                    review_gate=job.review_gate,
                    plan_mode=job.plan_mode,
                    model_override=job.model_override,
                    use_worktree=job.use_worktree,
                    event_callback=event_cb,
                    interaction_callback=interaction_cb,
                    attachments=job.attachments,
                    record_user_message=not job.message_persisted,
                )
        except asyncio.CancelledError:
            task = await self.storage.get_task(job.task_id)
            if task is not None:
                new_status = task.status
                if job.task_id in self._cancel_requested:
                    new_status = TaskStatus.CANCELLED
                elif job.task_id in self._pause_requested or self._stopping:
                    new_status = TaskStatus.PAUSED
                await self.storage.patch_task(
                    task.id,
                    status=new_status,
                    pending_question=None,
                    pending_interaction=None,
                    updated_at=utcnow_iso(),
                )
            raise

    def get_pending_interaction(self, task_id: str) -> PendingInteraction | None:
        return self._pending_interactions.get(task_id)

    def get_status(self) -> dict[str, Any]:
        return {
            "started": self._started,
            "stopping": self._stopping,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "max_concurrent_subagents_per_task": int(
                self.config.concurrency.max_concurrent_subagents_per_task
            ),
            "running_count": len(self._running_tasks),
            "running_task_ids": sorted(self._running_tasks),
            "queued_count": len(self._queued_ids),
            "queued_task_ids": list(self._queued_ids),
            "waiting_for_input_ids": sorted(self._pending_interactions),
            "build_locks": self.just_tools.get_build_lock_status(),
            "sse_subscribers": self.event_bus.subscriber_count(),
        }
