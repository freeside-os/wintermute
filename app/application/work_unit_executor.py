"""Unified DAG-aware WorkUnit scheduler and parallel batch executor.

Extracted from SessionRunnerService so execution orchestration stays modular,
uses the single unified WorkUnit entity (with `key`, `depends_on`, `file_scopes`),
and derives dependency readiness dynamically without stored BLOCKED states.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from app.application.pipeline import PipelineRunResult
from app.application.ports import EventCallback, StoragePort, WorktreePort
from app.bootstrap.config import WintermuteConfig
from app.domain.dag import DagValidationError, compute_ready_nodes, validate_dag, work_unit_key
from app.domain.models import Task, TaskStatus, WorkUnit, WorkUnitStatus
from app.domain.work_unit_state_machine import (
    SATISFIED_DEPENDENCY_STATUSES,
    WorkUnitOutcomeKind,
    normalize_work_unit_status,
)


def scope_lock_key(domain: str, target: str | None) -> tuple[str, str]:
    """Return a concurrency serialization key for overlapping WorkUnit scopes."""
    clean_domain = (domain or "").strip()
    clean_target = (target or "").strip()
    if clean_domain == "packages" and clean_target:
        return (clean_domain, clean_target)
    return (clean_domain or "workspace", "")


WorkUnitRunnerFn = Callable[
    [WorkUnit],
    Awaitable[tuple[list[WorkUnit], list[str], bool, str]],
]


async def execute_work_unit_dag(
    task: Task,
    units: Sequence[WorkUnit],
    *,
    storage: StoragePort,
    worktree: WorktreePort,
    config: WintermuteConfig,
    run_unit: WorkUnitRunnerFn,
    stage_history: list[str],
    fast_path_ids: set[str] | None = None,
    use_worktree: bool | None = None,
    event_callback: EventCallback | None = None,
) -> tuple[list[PipelineRunResult], str]:
    """Execute WorkUnits in topological order, parallelizing independent runnable units.

    Dependency readiness is derived purely from `depends_on` and live statuses:
    - Any unit already COMPLETED or SKIPPED satisfies downstream dependencies.
    - If an upstream unit escalates/fails, downstream units simply remain PENDING
      (derived as `blocked_by_upstream` in SessionSnapshot) — never written as stale BLOCKED.
    """
    if not units:
        return [], ""

    try:
        ordered_units = validate_dag(units)
    except DagValidationError:
        ordered_units = list(units)

    # Seed satisfied keys from all WorkUnits in the session (including previously completed ones).
    all_session_wus = await storage.list_work_units(task.id)
    satisfied_keys: set[str] = {
        work_unit_key(w)
        for w in all_session_wus
        if normalize_work_unit_status(w.status) in SATISFIED_DEPENDENCY_STATUSES
    }
    active_keys: set[str] = set()
    failed_keys: set[str] = {
        work_unit_key(w)
        for w in ordered_units
        if normalize_work_unit_status(w.status)
        in {WorkUnitStatus.ESCALATED, WorkUnitStatus.FAILED, WorkUnitStatus.CANCELLED}
    }

    parallel = task.mode == "multi"
    if parallel:
        wt_kwargs: dict[str, Any] = {}
        if use_worktree is False:
            wt_kwargs["use_worktree"] = False
        await worktree.ensure_worktree(task.id, **wt_kwargs)

    max_sub = max(1, config.concurrency.max_concurrent_subagents_per_task)
    sem = asyncio.Semaphore(max_sub) if parallel else None

    outcomes: list[PipelineRunResult] = []
    summaries: list[str] = []

    async def _run_one(wu: WorkUnit) -> tuple[WorkUnit, list[WorkUnit], list[str], bool, str]:
        if fast_path_ids and wu.id in fast_path_ids and event_callback is not None:
            event_callback(
                "route",
                {
                    "mode": "fast_path",
                    "domain": wu.domain,
                    "pipeline_template": wu.pipeline_template,
                    "skills": wu.skills,
                },
            )
        if sem is not None:
            async with sem:
                wus, hist, ok, summary = await run_unit(wu)
        else:
            wus, hist, ok, summary = await run_unit(wu)
        return wu, wus, hist, ok, summary

    running_tasks: dict[asyncio.Task[Any], WorkUnit] = {}
    try:
        while True:
            if task.status in {
                TaskStatus.PAUSED_BUDGET,
                TaskStatus.PAUSED,
                TaskStatus.CANCELLED,
            }:
                break

            ready_units = compute_ready_nodes(
                ordered_units,
                completed_keys=satisfied_keys,
                active_keys=active_keys,
                failed_keys=failed_keys,
            )

            def _record_result(
                res_tuple: tuple[WorkUnit, list[WorkUnit], list[str], bool, str],
            ) -> None:
                unit_obj, wus, hist, ok, unit_summary = res_tuple
                key = work_unit_key(unit_obj)
                active_keys.discard(key)
                stage_history.extend(f"{unit_obj.domain}:{s}" for s in hist)
                final_wu = wus[-1]
                norm_st = normalize_work_unit_status(final_wu.status)
                outcome_kind = (
                    WorkUnitOutcomeKind.COMPLETED
                    if ok or norm_st in SATISFIED_DEPENDENCY_STATUSES
                    else (
                        WorkUnitOutcomeKind.ESCALATED
                        if norm_st == WorkUnitStatus.ESCALATED
                        else (
                            WorkUnitOutcomeKind.PAUSED
                            if norm_st == WorkUnitStatus.PAUSED
                            else WorkUnitOutcomeKind.FAILED
                        )
                    )
                )
                outcomes.append(
                    PipelineRunResult(
                        completed=ok or norm_st in SATISFIED_DEPENDENCY_STATUSES,
                        work_unit=final_wu,
                        escalated_to_tech_lead=(norm_st == WorkUnitStatus.ESCALATED),
                        escalation_reason=final_wu.summary if not ok else "",
                        stage_history=hist,
                        outcome=outcome_kind,
                    )
                )
                if unit_summary:
                    label = (
                        f"{unit_obj.domain}/{unit_obj.target}"
                        if unit_obj.target
                        else unit_obj.domain
                    )
                    summaries.append(f"[{label}] {unit_summary}")
                if ok or norm_st in SATISFIED_DEPENDENCY_STATUSES:
                    satisfied_keys.add(key)
                else:
                    failed_keys.add(key)

            if parallel:
                for unit in ready_units:
                    active_keys.add(work_unit_key(unit))
                    t = asyncio.create_task(_run_one(unit))
                    running_tasks[t] = unit
                if not running_tasks:
                    break
                done, _ = await asyncio.wait(
                    running_tasks.keys(), return_when=asyncio.FIRST_COMPLETED
                )
                done_list = list(done)
            else:
                if not ready_units:
                    break
                unit = ready_units[0]
                active_keys.add(work_unit_key(unit))
                _record_result(await _run_one(unit))
                continue

            for finished in done_list:
                running_tasks.pop(finished, None)
                _record_result(await finished)
    finally:
        for pending_task in running_tasks:
            if not pending_task.done():
                pending_task.cancel()

    return outcomes, "\n".join(s for s in summaries if s)


async def execute_work_unit_batch(
    task: Task,
    units: Sequence[WorkUnit],
    *,
    worktree: WorktreePort,
    config: WintermuteConfig,
    run_unit: WorkUnitRunnerFn,
    stage_history: list[str],
    fast_path_ids: set[str] | None = None,
    use_worktree: bool | None = None,
    event_callback: EventCallback | None = None,
    scope_locks: dict[tuple[str, str], asyncio.Lock] | None = None,
) -> tuple[list[PipelineRunResult], str]:
    """Execute a flat batch of independent WorkUnits with scope locking and bounded concurrency."""
    if not units:
        return [], ""

    parallel = task.mode == "multi" and len(units) > 1
    if parallel:
        wt_kwargs: dict[str, Any] = {}
        if use_worktree is False:
            wt_kwargs["use_worktree"] = False
        await worktree.ensure_worktree(task.id, **wt_kwargs)

    locks = scope_locks if scope_locks is not None else {}
    max_sub = max(1, config.concurrency.max_concurrent_subagents_per_task)
    sem = asyncio.Semaphore(max_sub) if parallel else None

    async def _run_one(wu: WorkUnit) -> tuple[WorkUnit, list[WorkUnit], list[str], bool, str]:
        if fast_path_ids and wu.id in fast_path_ids and event_callback is not None:
            event_callback(
                "route",
                {
                    "mode": "fast_path",
                    "domain": wu.domain,
                    "pipeline_template": wu.pipeline_template,
                    "skills": wu.skills,
                },
            )
        lock = locks.setdefault(scope_lock_key(wu.domain, wu.target), asyncio.Lock())
        if sem is not None:
            async with sem:
                async with lock:
                    wus, hist, ok, summary = await run_unit(wu)
        else:
            async with lock:
                wus, hist, ok, summary = await run_unit(wu)
        return wu, wus, hist, ok, summary

    if parallel:
        results = await asyncio.gather(*(_run_one(wu) for wu in units))
    else:
        results = []
        for wu in units:
            if task.status in {
                TaskStatus.PAUSED_BUDGET,
                TaskStatus.PAUSED,
                TaskStatus.CANCELLED,
            }:
                break
            results.append(await _run_one(wu))

    outcomes: list[PipelineRunResult] = []
    summaries: list[str] = []
    for wu, wus, hist, ok, unit_summary in results:
        stage_history.extend(f"{wu.domain}:{s}" for s in hist)
        final_wu = wus[-1]
        norm_st = normalize_work_unit_status(final_wu.status)
        outcomes.append(
            PipelineRunResult(
                completed=ok or norm_st in SATISFIED_DEPENDENCY_STATUSES,
                work_unit=final_wu,
                escalated_to_tech_lead=(norm_st == WorkUnitStatus.ESCALATED),
                escalation_reason=final_wu.summary if not ok else "",
                stage_history=hist,
                outcome=(
                    WorkUnitOutcomeKind.COMPLETED
                    if ok or norm_st in SATISFIED_DEPENDENCY_STATUSES
                    else (
                        WorkUnitOutcomeKind.ESCALATED
                        if norm_st == WorkUnitStatus.ESCALATED
                        else WorkUnitOutcomeKind.FAILED
                    )
                ),
            )
        )
        if unit_summary:
            label = f"{wu.domain}/{wu.target}" if wu.target else wu.domain
            summaries.append(f"[{label}] {unit_summary}")

    return outcomes, "\n".join(s for s in summaries if s)
