"""Deterministic state-machine, reconciler, migration, watchdog, and chaos tests."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.application.event_bus import EventBus
from app.application.ports import StageTurnResult
from app.application.session_reconciler import (
    clean_stale_git_locks,
    format_snapshot_ledger,
    reconcile_session,
)
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage
from app.domain.models import (
    AgentRole,
    QueuedFollowup,
    Task,
    TaskStatus,
    WorkUnit,
    WorkUnitAttempt,
    WorkUnitStatus,
    new_id,
    utcnow_iso,
)
from app.domain.session_state_machine import (
    StateTransitionError,
    normalize_session_status,
    validate_session_transition,
)
from app.domain.work_unit_state_machine import (
    WorkUnitReadiness,
    compute_work_unit_readiness,
    normalize_work_unit_status,
    validate_work_unit_transition,
)
from tests.helpers import init_git_repo


def test_session_and_work_unit_state_machines_are_strictly_separated() -> None:
    # Session machine rejects BLOCKED as a live target, normalizes legacy BLOCKED -> WAITING_FOR_INPUT.
    assert normalize_session_status("BLOCKED") == TaskStatus.WAITING_FOR_INPUT
    with pytest.raises(StateTransitionError):
        validate_session_transition("session_1", TaskStatus.RUNNING, TaskStatus.BLOCKED)

    # Legal session transitions succeed
    assert (
        validate_session_transition("session_1", TaskStatus.RUNNING, TaskStatus.WAITING_FOR_INPUT)
        == TaskStatus.WAITING_FOR_INPUT
    )
    assert (
        validate_session_transition("session_1", TaskStatus.PAUSED, TaskStatus.READY_FOR_REVIEW)
        == TaskStatus.READY_FOR_REVIEW
    )

    # WorkUnit machine has 8 pure states & normalizes legacy mirror statuses
    assert normalize_work_unit_status("COMMITTED") == WorkUnitStatus.COMPLETED
    assert normalize_work_unit_status("RESOLVED") == WorkUnitStatus.COMPLETED
    assert normalize_work_unit_status("PAUSED_BUDGET") == WorkUnitStatus.PAUSED
    assert normalize_work_unit_status("WAITING_FOR_INPUT") == WorkUnitStatus.PAUSED
    assert normalize_work_unit_status("BLOCKED") == WorkUnitStatus.PENDING
    assert normalize_work_unit_status("SUPERSEDED") == WorkUnitStatus.CANCELLED

    # Illegal WorkUnit transition raises StateTransitionError
    with pytest.raises(StateTransitionError):
        validate_work_unit_transition("wu_1", WorkUnitStatus.COMPLETED, WorkUnitStatus.RUNNING)
    with pytest.raises(StateTransitionError):
        validate_work_unit_transition("wu_1", WorkUnitStatus.CANCELLED, WorkUnitStatus.COMPLETED)


def test_derived_dependency_readiness_never_gets_stuck_blocked() -> None:
    wu_up = WorkUnit(
        id="wu_1",
        task_id="session_1",
        key="up",
        title="Upstream",
        domain="packages",
        target="mise",
        status=WorkUnitStatus.PENDING.value,
    )
    wu_down = WorkUnit(
        id="wu_2",
        task_id="session_1",
        key="down",
        title="Downstream",
        domain="docs",
        target=None,
        depends_on=["up"],
        status=WorkUnitStatus.PENDING.value,
    )

    # Upstream pending -> downstream waiting
    st = compute_work_unit_readiness(wu_down, [wu_up, wu_down])
    assert st.readiness == WorkUnitReadiness.WAITING_ON_DEPS
    assert st.unmet_deps == ("up",)

    # Upstream escalates -> downstream derived as blocked_by_upstream (still stored PENDING!)
    wu_up.status = WorkUnitStatus.ESCALATED.value
    st2 = compute_work_unit_readiness(wu_down, [wu_up, wu_down])
    assert st2.readiness == WorkUnitReadiness.BLOCKED_BY_UPSTREAM
    assert st2.blocking_deps == ("up",)

    # Upstream skipped -> downstream immediately runnable!
    wu_up.status = WorkUnitStatus.SKIPPED.value
    st3 = compute_work_unit_readiness(wu_down, [wu_up, wu_down])
    assert st3.readiness == WorkUnitReadiness.RUNNABLE

    # Upstream completed -> downstream immediately runnable!
    wu_up.status = WorkUnitStatus.COMPLETED.value
    st4 = compute_work_unit_readiness(wu_down, [wu_up, wu_down])
    assert st4.readiness == WorkUnitReadiness.RUNNABLE


@pytest.mark.asyncio
async def test_patch_task_prevents_concurrent_lost_updates_and_grant_budget_never_sets_running(
    tmp_path: Path,
) -> None:
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    container = build_container(
        config=cfg,
        turn_runner=lambda _ctx: asyncio.sleep(0),  # type: ignore[arg-type]
        command_runner=lambda _c, _w, _e: asyncio.sleep(0),  # type: ignore[arg-type]
        dump_provider=lambda _: {"recipes": {}, "modules": {}},
    )
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_race",
        title="Race Test",
        prompt="Test concurrent patches",
        status=TaskStatus.PAUSED_BUDGET,
        plan_mode=True,
        plan_approved=False,
        extra_usd_granted=0.0,
    )
    await container.storage.upsert_task(task)

    # Concurrent targeted patches must not clobber each other
    await asyncio.gather(
        container.storage.patch_task(task.id, plan_approved=True),
        container.storage.patch_task(task.id, worktree_path="/tmp/wt_race"),
        container.cost_controller.grant_budget(task.id, 5.0),
    )

    reloaded = await container.storage.get_task(task.id)
    assert reloaded is not None
    assert reloaded.plan_approved is True
    assert reloaded.worktree_path == "/tmp/wt_race"
    assert reloaded.extra_usd_granted == pytest.approx(5.0)
    # CostController must NEVER set TaskStatus.RUNNING directly
    assert reloaded.status == TaskStatus.PAUSED


@pytest.mark.asyncio
async def test_legacy_sqlite_migration_collapses_dag_nodes_and_superseded_work_units(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy.db"
    now = utcnow_iso()

    # Create a legacy-schema DB matching pre-refactor Wintermute (with dag_nodes + replaces_work_unit_id + BLOCKED task)
    async with aiosqlite.connect(db_path) as conn:
        await conn.executescript(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                mode TEXT NOT NULL,
                domain TEXT,
                target TEXT,
                pipeline_template TEXT,
                conversation_id TEXT,
                worktree_path TEXT,
                branch_name TEXT,
                touched_repos_json TEXT NOT NULL DEFAULT '[]',
                max_usd REAL,
                extra_usd_granted REAL NOT NULL DEFAULT 0.0,
                pending_question TEXT,
                review_summary TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE dag_nodes (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                node_key TEXT NOT NULL,
                title TEXT NOT NULL,
                domain TEXT NOT NULL,
                target TEXT,
                file_scopes_json TEXT NOT NULL DEFAULT '[]',
                depends_on_json TEXT NOT NULL DEFAULT '[]',
                pipeline_template TEXT NOT NULL DEFAULT '',
                complexity TEXT NOT NULL DEFAULT 'simple',
                skills_json TEXT NOT NULL DEFAULT '[]',
                prompt TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING',
                active_work_unit_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE work_units (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                title TEXT NOT NULL,
                domain TEXT NOT NULL,
                target TEXT,
                pipeline_template TEXT NOT NULL,
                complexity TEXT NOT NULL,
                skills_json TEXT NOT NULL DEFAULT '[]',
                prompt TEXT NOT NULL,
                current_stage_idx INTEGER NOT NULL DEFAULT 0,
                current_stage_name TEXT NOT NULL DEFAULT '',
                gate_attempts_json TEXT NOT NULL DEFAULT '{}',
                last_file_modified_at REAL NOT NULL DEFAULT 0.0,
                last_gate_passed_at REAL NOT NULL DEFAULT 0.0,
                commit_sha TEXT,
                status TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                dag_node_id TEXT,
                attempt INTEGER NOT NULL DEFAULT 1,
                kind TEXT NOT NULL DEFAULT 'execution',
                replaces_work_unit_id TEXT
            );
            CREATE TABLE subagent_runs (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                work_unit_id TEXT,
                role TEXT NOT NULL,
                model_alias TEXT NOT NULL,
                model_id TEXT NOT NULL,
                status TEXT NOT NULL,
                prompt TEXT NOT NULL,
                summary TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                candidate_tokens INTEGER NOT NULL DEFAULT 0,
                thoughts_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                usd_cost REAL NOT NULL DEFAULT 0.0,
                started_at TEXT NOT NULL,
                completed_at TEXT
            );
            """
        )
        await conn.execute(
            "INSERT INTO tasks (id, title, prompt, status, mode, created_at, updated_at) VALUES (?, ?, ?, 'BLOCKED', 'multi', ?, ?)",
            ("session_legacy", "Legacy Mise", "Add mise", now, now),
        )
        await conn.execute(
            """
            INSERT INTO dag_nodes (id, task_id, node_key, title, domain, target, file_scopes_json, depends_on_json, pipeline_template, status, active_work_unit_id, created_at, updated_at)
            VALUES ('node_mise', 'session_legacy', 'packages_mise', 'packages: mise', 'packages', 'mise', '["mise"]', '[]', 'package_lifecycle', 'COMPLETED', 'wu_2', ?, ?)
            """,
            (now, now),
        )
        await conn.execute(
            """
            INSERT INTO dag_nodes (id, task_id, node_key, title, domain, target, file_scopes_json, depends_on_json, pipeline_template, status, active_work_unit_id, created_at, updated_at)
            VALUES ('node_docs', 'session_legacy', 'docs_mise', 'docs: mise', 'docs', NULL, '[]', '["packages_mise"]', 'standard_change', 'BLOCKED', NULL, ?, ?)
            """,
            (now, now),
        )
        # Attempt 1 left PAUSED (exact session_d5961c2bb250 bug), Attempt 2 COMPLETED
        await conn.execute(
            """
            INSERT INTO work_units (id, task_id, title, domain, target, pipeline_template, complexity, prompt, status, summary, dag_node_id, attempt, kind)
            VALUES ('wu_1', 'session_legacy', 'packages: mise', 'packages', 'mise', 'package_lifecycle', 'simple', 'p1', 'PAUSED', 'OOM', 'node_mise', 1, 'execution')
            """
        )
        await conn.execute(
            """
            INSERT INTO work_units (id, task_id, title, domain, target, pipeline_template, complexity, prompt, commit_sha, status, summary, dag_node_id, attempt, kind, replaces_work_unit_id)
            VALUES ('wu_2', 'session_legacy', 'packages: mise', 'packages', 'mise', 'package_lifecycle', 'simple', 'p2', 'ca8a126f', 'COMPLETED', 'Built mise', 'node_mise', 2, 'retry', 'wu_1')
            """
        )
        await conn.execute(
            """
            INSERT INTO subagent_runs (id, task_id, work_unit_id, role, model_alias, model_id, status, prompt, summary, started_at)
            VALUES ('run_old', 'session_legacy', 'wu_1', 'troubleshooter', 'pro', 'gemini-pro', 'COMPLETED', 'diag', 'oom', ?)
            """,
            (now,),
        )
        await conn.commit()

    storage = SQLiteStorageAdapter(db_path=db_path)
    await storage.initialize()

    # 1. Legacy BLOCKED session migrated cleanly to WAITING_FOR_INPUT
    task = await storage.get_task("session_legacy")
    assert task is not None
    assert task.status == TaskStatus.WAITING_FOR_INPUT
    assert task.pending_question

    # 2. Only 2 unified WorkUnits remain (wu_2 for packages_mise, new PENDING unit for docs_mise)
    wus = await storage.list_work_units("session_legacy")
    assert len(wus) == 2
    by_key = {w.key: w for w in wus}
    assert by_key["packages_mise"].id == "wu_2"
    assert by_key["packages_mise"].status == WorkUnitStatus.COMPLETED.value
    assert by_key["packages_mise"].attempt == 2
    assert by_key["docs_mise"].status == WorkUnitStatus.PENDING.value
    assert by_key["docs_mise"].depends_on == ["packages_mise"]

    # 3. Superseded attempt #1 archived in read-only work_unit_attempts and subagent_run re-linked!
    attempts = await storage.list_work_unit_attempts("session_legacy", work_unit_id="wu_2")
    assert len(attempts) == 1
    assert attempts[0].attempt == 1
    assert attempts[0].status == WorkUnitStatus.PAUSED.value
    runs = await storage.list_subagent_runs("session_legacy")
    assert runs[0].work_unit_id == "wu_2"
    assert runs[0].attempt == 1


@pytest.mark.asyncio
async def test_session_d5961c2bb250_repro_inplace_retry_never_reruns_attempt1_and_auto_converges_ready_for_review(
    tmp_path: Path,
) -> None:
    """Repro of session_d5961c2bb250: retry after PAUSED + complete_session never re-runs attempt #1;
    stopping after clean commit auto-converges to READY_FOR_REVIEW on reconciliation."""
    ws = tmp_path / "ws"
    init_git_repo(ws / "packages", {"README.md": "# packages\n"})

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    wu_executions = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal wu_executions
        role: AgentRole = ctx["role"]
        wu: WorkUnit | None = ctx.get("work_unit")
        tools = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
        usage = TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15)

        if role == AgentRole.ORCHESTRATOR and wu is None:
            # Retry the paused WorkUnit in place, then call complete_session
            retry_res = await tools["retry_work_unit"](
                guidance="Use CARGO_BUILD_JOBS=2",
                from_start=True,
            )
            assert "COMPLETED" in retry_res
            await tools["complete_session"](summary="Built mise cleanly.")
            return StageTurnResult(response_text="All done.", usage=usage)

        if wu is not None:
            wu_executions += 1
            return StageTurnResult(response_text="Audited mise cleanly.", usage=usage)

        return StageTurnResult(response_text="ok", usage=usage)

    async def cmd_runner(_cmd: list[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _: {"recipes": {}, "modules": {}},
    )
    await container.initialize(sync_pricing=False)

    # Seed a paused session with attempt #1 in PAUSED state
    task = Task(
        id="session_mise_repro",
        title="packages: mise",
        prompt="Add mise",
        status=TaskStatus.PAUSED,
        mode="multi",
        domain="packages",
        target="mise",
    )
    await container.storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_mise_1",
        task_id=task.id,
        key="packages_mise",
        title="packages: mise",
        domain="packages",
        target="mise",
        pipeline_template="investigation_audit",
        status=WorkUnitStatus.PAUSED.value,
        pause_reason="operator",
        attempt=1,
    )
    await container.storage.upsert_work_unit(wu)

    # Follow-up turn retries in-place and completes session: must execute ONLY ONCE (never re-run attempt #1!)
    res = await container.session_runner.execute_prompt(
        "Retry mise with lower concurrency",
        task_id=task.id,
        use_worktree=False,
    )
    assert res.completed is True
    assert wu_executions == 2  # investigation_audit has 2 read-only stages (research + synthesize), ran ONCE
    wus = await container.storage.list_work_units(task.id)
    assert len(wus) == 1
    assert wus[0].id == "wu_mise_1"
    assert wus[0].attempt == 2
    assert wus[0].status == WorkUnitStatus.COMPLETED.value

    # Now simulate a stopped session that already has clean commits on a worktree branch
    class _FakeWorktreeWithCommit:
        async def verify_worktree_committed(self, _task_id: str) -> dict[str, Any]:
            return {
                "has_changes": True,
                "all_committed": True,
                "repos": [
                    {
                        "repo": "packages",
                        "branch": "wintermute/session_mise_repro",
                        "ahead_commits": 1,
                        "dirty": False,
                    }
                ],
                "blockers": [],
            }

    # Simulate a stopped session (fresh PAUSED fixture with completed WorkUnit + clean commit)
    stopped_task = Task(
        id="session_mise_stopped",
        title="packages: mise (stopped)",
        prompt="Add mise",
        status=TaskStatus.PAUSED,
        mode="multi",
        domain="packages",
        target="mise",
        worktree_path=str(tmp_path / "wt_mise"),
    )
    await container.storage.upsert_task(stopped_task)
    await container.storage.upsert_work_unit(
        WorkUnit(
            id="wu_mise_done",
            task_id=stopped_task.id,
            key="packages_mise",
            title="packages: mise",
            domain="packages",
            target="mise",
            pipeline_template="package_lifecycle",
            status=WorkUnitStatus.COMPLETED.value,
            commit_sha="ca8a126f",
            attempt=2,
        )
    )
    await container.storage.record_work_unit_attempt(
        WorkUnitAttempt(
            id="att_mise_1",
            task_id=stopped_task.id,
            work_unit_id="wu_mise_done",
            attempt=1,
            status=WorkUnitStatus.PAUSED.value,
            stage_name="sandbox_build",
            summary="OOM",
        )
    )
    snap = await reconcile_session(
        stopped_task.id,
        storage=container.storage,
        worktree=_FakeWorktreeWithCommit(),  # type: ignore[arg-type]
        config=cfg,
        active_task_ids=(),
        inspect_git=True,
        persist=True,
    )
    assert snap is not None
    assert snap.task.status == TaskStatus.READY_FOR_REVIEW
    assert "task:PAUSED->READY_FOR_REVIEW" in snap.reconciled_actions
    ledger = format_snapshot_ledger(snap)
    assert "packages_mise" in ledger
    assert "Prior attempts: #1:PAUSED" in ledger


@pytest.mark.asyncio
async def test_scheduler_watchdog_drift_stall_and_persisted_followups(tmp_path: Path) -> None:
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    container = build_container(
        config=cfg,
        turn_runner=lambda _ctx: asyncio.sleep(0),  # type: ignore[arg-type]
        command_runner=lambda _c, _w, _e: asyncio.sleep(0),  # type: ignore[arg-type]
        dump_provider=lambda _: {"recipes": {}, "modules": {}},
    )
    await container.initialize(sync_pricing=False)

    # 1. Drift sweep reconciles a ghost RUNNING task absent from scheduler._running_tasks
    ghost = Task(
        id="session_ghost",
        title="Ghost",
        prompt="Ghost",
        status=TaskStatus.RUNNING,
    )
    await container.storage.upsert_task(ghost)
    await container.storage.upsert_work_unit(
        WorkUnit(
            id="wu_ghost",
            task_id=ghost.id,
            key="ghost_1",
            title="Ghost WU",
            domain="docs",
            target=None,
            status=WorkUnitStatus.RUNNING.value,
        )
    )

    sweep = await container.scheduler.watchdog_sweep(stall_threshold_s=60.0)
    assert "session_ghost" in sweep["reconciled"]
    reloaded = await container.storage.get_task("session_ghost")
    assert reloaded is not None and reloaded.status == TaskStatus.PAUSED
    wu_reloaded = await container.storage.get_work_unit("wu_ghost")
    assert wu_reloaded is not None
    assert wu_reloaded.status == WorkUnitStatus.PAUSED.value
    assert wu_reloaded.pause_reason == "shutdown"

    # 2. Stall sweep emits STAGE_STALLED for an active running task idle past threshold
    stalled_task = Task(
        id="session_stalled",
        title="Stalled",
        prompt="Stalled",
        status=TaskStatus.RUNNING,
    )
    await container.storage.upsert_task(stalled_task)
    sleeper = asyncio.create_task(asyncio.sleep(10))
    try:
        container.scheduler._running_tasks[stalled_task.id] = sleeper
        container.scheduler._last_activity_at[stalled_task.id] = time.monotonic() - 100.0
        sweep2 = await container.scheduler.watchdog_sweep(stall_threshold_s=10.0)
        assert "session_stalled" in sweep2["stalled"]
        events = await container.storage.list_events(stalled_task.id)
        assert any(e.event_type == "STAGE_STALLED" for e in events)
    finally:
        sleeper.cancel()
        container.scheduler._running_tasks.pop(stalled_task.id, None)

    # 3. Persisted follow-ups survive restart
    fup_task = Task(
        id="session_fup",
        title="Followup",
        prompt="Initial",
        status=TaskStatus.IDLE,
        task_options={"model_override": "pro", "use_worktree": False},
    )
    await container.storage.upsert_task(fup_task)
    await container.storage.enqueue_followup(
        QueuedFollowup(
            id=new_id("fup"),
            task_id=fup_task.id,
            payload={"prompt": "Fix CI lint error", "kind": "prompt", "message_persisted": True},
        )
    )
    await container.scheduler.reconcile_on_startup(enqueue_queued=False)
    assert container.scheduler.queued_followups_count(fup_task.id) == 1
    assert container.scheduler._get_task_options(fup_task)["model_override"] == "pro"


@pytest.mark.asyncio
async def test_event_bus_emits_state_resync_on_overflow() -> None:
    bus = EventBus(default_maxsize=2)
    async with bus.subscribe("session_overflow", maxsize=2) as q:
        bus.publish("session_overflow", "EVT_1", {"n": 1})
        bus.publish("session_overflow", "EVT_2", {"n": 2})
        # Third event overflows maxsize=2 -> must emit STATE_RESYNC so UI refreshes snapshot
        bus.publish("session_overflow", "EVT_3", {"n": 3})
        received = [q.get_nowait(), q.get_nowait()]
        types = [e.event_type for e in received if e is not None]
        assert "STATE_RESYNC" in types
        assert "EVT_3" in types


def test_clean_stale_git_locks_removes_old_and_keeps_fresh(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    repo_git = wt / "packages" / ".git"
    repo_git.mkdir(parents=True)
    stale_lock = repo_git / "index.lock"
    stale_lock.write_text("", encoding="utf-8")
    old_ts = time.time() - 600.0
    os.utime(stale_lock, (old_ts, old_ts))

    fresh_git = wt / "docs" / ".git"
    fresh_git.mkdir(parents=True)
    fresh_lock = fresh_git / "index.lock"
    fresh_lock.write_text("", encoding="utf-8")

    removed = clean_stale_git_locks(wt, max_age_seconds=300.0)
    assert str(stale_lock) in removed
    assert not stale_lock.exists()
    assert fresh_lock.exists()


@pytest.mark.asyncio
async def test_skip_work_unit_unblocks_downstream_and_completes_session(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_git_repo(ws / "docs", {"README.md": "# Docs\n"})
    init_git_repo(ws / "wintermute", {"app.py": "print('hi')\n"})

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        wu: WorkUnit | None = ctx.get("work_unit")
        tools = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
        usage = TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15)

        if role == AgentRole.ORCHESTRATOR and wu is None:
            await tools["submit_work_unit_dag"](
                dag_json=json.dumps(
                    [
                        {
                            "node_key": "step_a",
                            "domain": "docs",
                            "pipeline_template": "investigation_audit",
                            "prompt": "Escalate step A",
                        },
                        {
                            "node_key": "step_b",
                            "domain": "wintermute",
                            "pipeline_template": "investigation_audit",
                            "depends_on": ["step_a"],
                            "prompt": "Run after A",
                        },
                    ]
                )
            )
            skip_msg = await tools["skip_work_unit"](
                work_unit_id="step_a",
                reason="No longer needed",
            )
            assert "Skipped WorkUnit" in skip_msg
            await tools["resolve_work_unit"](
                work_unit_id="step_b",
                summary="Covered after skipping step_a",
            )
            await tools["complete_session"](summary="Done after skipping obsolete step.")
            return StageTurnResult(response_text="Done.", usage=usage)

        if wu is not None and wu.key == "step_a":
            await tools["escalate_to_orchestrator"](brief="Obsolete step")
            return StageTurnResult(response_text="Escalated.", usage=usage)
        return StageTurnResult(response_text="ok", usage=usage)

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=lambda _c, _w, _e: asyncio.sleep(0),  # type: ignore[arg-type]
        dump_provider=lambda _: {"recipes": {}, "modules": {}},
    )
    await container.initialize(sync_pricing=False)

    res = await container.session_runner.execute_prompt(
        "Test skip_work_unit", mode="multi", use_worktree=False
    )
    assert res.completed is True
    assert res.task.status == TaskStatus.COMPLETED
    wus = await container.storage.list_work_units(res.task.id)
    assert {w.key: w.status for w in wus} == {
        "step_a": WorkUnitStatus.SKIPPED.value,
        "step_b": WorkUnitStatus.COMPLETED.value,
    }
