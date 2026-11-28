"""Unit tests for M2/M3 SessionScheduler, parallel WorkUnits, HITL, review gates, and SQLite concurrency."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.application.ports import StageTurnResult
from app.bootstrap.config import WintermuteConfig, load_config
from app.bootstrap.container import AppContainer, build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, SubagentRun, Task, TaskStatus


def _init_git_repo(repo_dir: Path, filename: str, content: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@freeside.local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Freeside Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def _fake_dump(_ws: Path) -> dict[str, Any]:
    return {
        "recipes": {},
        "modules": {
            "pkg": {
                "recipes": {
                    "verify": {"name": "verify", "doc": "verify", "parameters": [{"name": "pkg_name"}]},
                    "resolve": {"name": "resolve", "doc": "resolve", "parameters": [{"name": "pkg_name"}]},
                    "build": {"name": "build", "doc": "build", "parameters": [{"name": "pkg_name"}]},
                    "logs": {"name": "logs", "doc": "logs", "parameters": [{"name": "pkg_name"}]},
                }
            },
            "straylight": {
                "recipes": {
                    "test": {"name": "test", "doc": "test", "parameters": []},
                }
            },
            "fstools": {
                "recipes": {
                    "test": {"name": "test", "doc": "test", "parameters": []},
                }
            },
            "git": {
                "recipes": {
                    "status": {"name": "status", "doc": "status", "parameters": []},
                }
            },
        },
    }


def _make_cfg(tmp_path: Path, *, max_concurrent_tasks: int = 2, max_subagents: int = 3) -> WintermuteConfig:
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    (tmp_path / ".wintermute").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".wintermute" / "config.toml").write_text(
        f"[concurrency]\nmax_concurrent_tasks = {max_concurrent_tasks}\n"
        f"max_concurrent_subagents_per_task = {max_subagents}\n",
        encoding="utf-8",
    )
    return load_config(workspace_root=tmp_path, default_toml_path=default_toml)


@pytest.mark.asyncio
async def test_scheduler_enforces_max_concurrent_tasks_and_clean_cancellation(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, max_concurrent_tasks=2)
    active = 0
    max_seen = 0
    release_gate = asyncio.Event()
    started_ids: list[str] = []

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal active, max_seen
        active += 1
        max_seen = max(max_seen, active)
        started_ids.append(ctx["task"].id)
        try:
            await release_gate.wait()
            return StageTurnResult(
                response_text="Done.",
                usage=TokenUsage(prompt_tokens=50, candidate_tokens=20, total_tokens=70),
            )
        finally:
            active -= 1

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        dump_provider=_fake_dump,
    )
    await container.initialize(sync_pricing=False)
    await container.scheduler.start()
    try:
        t1 = await container.scheduler.create_and_enqueue_session("one", fast_path=False, use_worktree=False)
        t2 = await container.scheduler.create_and_enqueue_session("two", fast_path=False, use_worktree=False)
        t3 = await container.scheduler.create_and_enqueue_session("three", fast_path=False, use_worktree=False)

        for _ in range(40):
            if len(started_ids) >= 2:
                break
            await asyncio.sleep(0.01)

        status = container.scheduler.get_status()
        assert status["running_count"] == 2
        assert status["queued_count"] == 1
        assert max_seen == 2
        assert t3.id in status["queued_task_ids"]

        # Cancel one running session promptly frees a slot for t3
        cancelled = await container.scheduler.cancel_session(t1.id)
        assert cancelled.status == TaskStatus.CANCELLED

        for _ in range(40):
            if t3.id in started_ids:
                break
            await asyncio.sleep(0.01)
        assert t3.id in started_ids

        release_gate.set()
        for _ in range(50):
            s = container.scheduler.get_status()
            if s["running_count"] == 0 and s["queued_count"] == 0:
                break
            await asyncio.sleep(0.01)

        row2 = await container.storage.get_task(t2.id)
        row3 = await container.storage.get_task(t3.id)
        assert row2 is not None and row2.status == TaskStatus.COMPLETED
        assert row3 is not None and row3.status == TaskStatus.COMPLETED
    finally:
        await container.scheduler.shutdown()


@pytest.mark.asyncio
async def test_parallel_work_unit_fanout_serialized_commits_and_atomic_costs(tmp_path: Path) -> None:
    _init_git_repo(tmp_path / "packages", "README.md", "packages\n")
    (tmp_path / "packages" / "zlib").mkdir(parents=True)
    (tmp_path / "packages" / "curl").mkdir(parents=True)
    (tmp_path / "packages" / "openssl").mkdir(parents=True)
    subprocess.run(["git", "-C", str(tmp_path / "packages"), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path / "packages"), "commit", "--no-gpg-sign", "-m", "pkgs", "--allow-empty"],
        check=True,
    )

    cfg = _make_cfg(tmp_path, max_concurrent_tasks=2, max_subagents=2)
    concurrent_stages = 0
    max_concurrent_stages = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal concurrent_stages, max_concurrent_stages
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=1000, candidate_tokens=500, total_tokens=1500)
        if role == AgentRole.COORDINATOR:
            for tool in ctx["tools"]:
                if getattr(tool, "__name__", "") == "escalate_to_tech_lead":
                    msg = await tool(brief="Update zlib, curl, and openssl")
                    return StageTurnResult(response_text=msg, usage=usage)
        if role == AgentRole.TECH_LEAD:
            for tool in ctx["tools"]:
                if getattr(tool, "__name__", "") == "dispatch_work_unit":
                    for pkg in ("zlib", "curl", "openssl"):
                        await tool(domain="packages", target=pkg, pipeline_template="standard_change")
                    break
            return StageTurnResult(response_text="Dispatched 3 packages.", usage=usage)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)

        concurrent_stages += 1
        max_concurrent_stages = max(max_concurrent_stages, concurrent_stages)
        try:
            await asyncio.sleep(0.03)
            wu = ctx["work_unit"]
            pkg = wu.target or "general"
            target_file = Path(ctx["worktree_path"]) / "packages" / pkg / "note.txt"
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(f"updated {pkg}\n", encoding="utf-8")
            return StageTurnResult(response_text=f"Edited {pkg}", usage=usage, files_modified=True)
        finally:
            concurrent_stages -= 1

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=_fake_dump,
    )
    await container.initialize(sync_pricing=False)

    res = await container.single_agent_service.execute_prompt(
        "Update zlib, curl, and openssl in packages",
        mode="multi",
        review_gate=True,
    )
    assert res.task.status == TaskStatus.READY_FOR_REVIEW
    assert len(res.work_units) == 3
    assert all(wu.status == "COMPLETED" and wu.commit_sha for wu in res.work_units)
    assert max_concurrent_stages == 2  # Honored max_concurrent_subagents_per_task = 2

    # Verify atomic SQLite cost aggregation across concurrent turns
    runs = await container.storage.list_subagent_runs(res.task.id)
    sum_runs_usd = sum(r.usd_cost for r in runs)
    db_task_usd = await container.storage.get_task_usd_spent(res.task.id)
    assert db_task_usd == pytest.approx(sum_runs_usd, rel=1e-6)
    assert db_task_usd > 0.0

    # Verify Request Changes + Approve & Land (ff)
    await container.single_agent_service.request_changes(res.task.id, "Looks good, finalize.")
    landed = await container.single_agent_service.approve_and_land(
        res.task.id, strategy="ff", cleanup_worktree=True
    )
    assert landed["task"].status == TaskStatus.COMPLETED
    assert (tmp_path / "packages" / "zlib" / "note.txt").is_file()
    assert (tmp_path / "packages" / "curl" / "note.txt").is_file()
    assert (tmp_path / "packages" / "openssl" / "note.txt").is_file()


@pytest.mark.asyncio
async def test_shared_build_locks_and_status_telemetry(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, max_concurrent_tasks=2)
    active = 0
    max_active = 0
    observed_in_use = 0

    async def slow_cmd(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        nonlocal active, max_active, observed_in_use
        active += 1
        max_active = max(max_active, active)
        locks = {r["recipe"]: r for r in container.just_tools.get_build_lock_status()}
        observed_in_use = max(observed_in_use, locks["pkg::build"]["in_use"])
        await asyncio.sleep(0.02)
        active -= 1
        return 0, "built", ""

    container = build_container(
        config=cfg,
        dump_provider=_fake_dump,
        command_runner=slow_cmd,
    )
    await container.initialize(sync_pricing=False)

    r1, r2 = await asyncio.gather(
        container.just_tools.run_validator("pkg::build", task_id="s1", domain="packages", target="zlib"),
        container.just_tools.run_validator("pkg::build", task_id="s2", domain="packages", target="curl"),
    )
    assert r1[0] and r2[0]
    assert max_active == 1
    assert observed_in_use == 1
    locks_after = {r["recipe"]: r for r in container.just_tools.get_build_lock_status()}
    assert locks_after["pkg::build"]["in_use"] == 0
    assert "sandbox::build" in locks_after


@pytest.mark.asyncio
async def test_hitl_waiting_for_input_pause_budget_and_startup_reconciliation(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, max_concurrent_tasks=2)
    object.__setattr__(cfg.cost.policy, "max_task_usd", 0.05)

    turn_mode = {"kind": "hitl"}
    expensive_usage = TokenUsage(prompt_tokens=100_000, candidate_tokens=50_000, total_tokens=150_000)
    cheap_usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=cheap_usage, files_modified=False)
        if turn_mode["kind"] == "expensive":
            return StageTurnResult(response_text="Expensive step", usage=expensive_usage, files_modified=True)
        return StageTurnResult(response_text="Cheap done.", usage=cheap_usage, files_modified=True)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    container: AppContainer = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=_fake_dump,
    )
    await container.initialize(sync_pricing=False)

    # 1. Startup reconciliation cleans orphaned RUNNING task and subagent run
    orphan = Task(id="session_orphan", title="Orphan", prompt="crash", status=TaskStatus.RUNNING)
    await container.storage.upsert_task(orphan)
    await container.storage.upsert_subagent_run(
        SubagentRun(
            id="run_orphan",
            task_id=orphan.id,
            work_unit_id=None,
            role=AgentRole.COORDINATOR,
            model_alias="hydrogen",
            model_id="gemini-4-hydrogen",
            status="RUNNING",
        )
    )
    stale, interrupted = await container.scheduler.reconcile_on_startup(enqueue_queued=False)
    assert len(stale) == 1
    assert interrupted == 1
    refreshed_orphan = await container.storage.get_task(orphan.id)
    assert refreshed_orphan is not None and refreshed_orphan.status == TaskStatus.PAUSED
    runs = await container.storage.list_subagent_runs(orphan.id)
    assert runs[0].status == "INTERRUPTED"

    # 2. Post-restart WAITING_FOR_INPUT answer recovery
    waiting_task = Task(
        id="session_wait",
        title="Needs input",
        prompt="Upgrade zlib",
        status=TaskStatus.WAITING_FOR_INPUT,
        pending_question="Which ABI version?",
    )
    await container.storage.upsert_task(waiting_task)
    await container.scheduler.start(enqueue_existing_queued=False)
    try:
        turn_mode["kind"] = "cheap"
        answered = await container.scheduler.answer_interaction(waiting_task.id, ["1.3.1"])
        assert answered.status == TaskStatus.QUEUED
        for _ in range(40):
            row = await container.storage.get_task(waiting_task.id)
            if row and row.status == TaskStatus.COMPLETED:
                break
            await asyncio.sleep(0.01)
        row = await container.storage.get_task(waiting_task.id)
        assert row is not None and row.status == TaskStatus.COMPLETED

        # 3. PAUSED_BUDGET + top-up auto-resume
        turn_mode["kind"] = "expensive"
        t_budget = await container.scheduler.create_and_enqueue_session(
            "Expensive ask",
            domain="docs",
            pipeline_template="standard_change",
            fast_path=True,
            use_worktree=False,
        )
        for _ in range(50):
            row_b = await container.storage.get_task(t_budget.id)
            if row_b and row_b.status == TaskStatus.PAUSED_BUDGET:
                break
            await asyncio.sleep(0.01)
        row_b = await container.storage.get_task(t_budget.id)
        assert row_b is not None and row_b.status == TaskStatus.PAUSED_BUDGET

        turn_mode["kind"] = "cheap"
        await container.scheduler.grant_budget_and_maybe_resume(t_budget.id, 5.00, auto_resume=True)
        for _ in range(50):
            row_b2 = await container.storage.get_task(t_budget.id)
            if row_b2 and row_b2.status == TaskStatus.COMPLETED:
                break
            await asyncio.sleep(0.01)
        row_b2 = await container.storage.get_task(t_budget.id)
        assert row_b2 is not None and row_b2.status == TaskStatus.COMPLETED
    finally:
        await container.scheduler.shutdown()
