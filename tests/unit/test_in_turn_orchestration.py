"""Unit tests for live in-turn WorkUnit & DAG orchestration."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from app.application.ports import StageTurnResult
from app.application.session_runner_service import PLAN_QA_PREFIX
from app.bootstrap.config import load_config
from app.bootstrap.container import AppContainer, build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, TaskStatus
from tests.helpers import DEFAULT_TOML_PATH, fake_just_dump, init_git_repo


async def _make_container(
    tmp_path: Path,
    turn_runner: Any,
    *,
    max_task_usd: float = 20.0,
) -> AppContainer:
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    cfg = dataclasses.replace(
        cfg,
        cost=dataclasses.replace(
            cfg.cost,
            policy=dataclasses.replace(
                cfg.cost.policy,
                max_task_usd=max_task_usd,
                max_daily_usd=100.0,
                pause_on_budget_exceeded=True,
            ),
        ),
    )

    async def _ok_cmd(_cmd: list[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    def _dump(_ws: Path | None = None) -> dict[str, Any]:
        payload = fake_just_dump(_ws)
        payload["modules"]["fstools"] = {
            "recipes": {"test": {"name": "test", "doc": "test", "parameters": []}}
        }
        return payload

    container = build_container(
        cfg,
        turn_runner=turn_runner,
        command_runner=_ok_cmd,
        dump_provider=_dump,
    )
    await container.initialize(sync_pricing=False)
    return container


def _tool_map(ctx: dict[str, Any]) -> dict[str, Any]:
    return {fn.__name__: fn for fn in ctx["tools"]}


@pytest.mark.asyncio
async def test_in_turn_single_dispatch_and_complete_session_skips_wrap_up(tmp_path: Path) -> None:
    init_git_repo(tmp_path / "docs", {"README.md": "hello\n"})
    turns: list[tuple[AgentRole, str]] = []

    async def _runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        turns.append((role, ctx["prompt"][:60]))
        tools = _tool_map(ctx)
        if role == AgentRole.ORCHESTRATOR:
            res = await tools["dispatch_work_unit"](
                domain="docs",
                target="README.md",
                prompt="Update docs",
            )
            assert "status=COMPLETED, completed=True" in res
            await tools["complete_session"](summary="Updated docs in-turn.")
            return StageTurnResult(
                response_text="All done.",
                usage=TokenUsage(prompt_tokens=100, candidate_tokens=20, total_tokens=120),
                stop_reason="STOP",
            )
        if ctx.get("read_only") or role == AgentRole.REVIEWER:
            return StageTurnResult(
                response_text="LGTM",
                usage=TokenUsage(prompt_tokens=20, candidate_tokens=5, total_tokens=25),
                stop_reason="STOP",
                files_modified=False,
            )
        # Worker modifies docs/README.md in worktree
        (Path(ctx["worktree_path"]) / "docs" / "README.md").write_text("updated\n", encoding="utf-8")
        return StageTurnResult(
            response_text="Updated README.md",
            usage=TokenUsage(prompt_tokens=50, candidate_tokens=10, total_tokens=60),
            stop_reason="STOP",
        )

    container = await _make_container(tmp_path, _runner)
    try:
        res = await container.session_runner.execute_prompt("Update docs README", mode="multi", use_worktree=True)
        assert res.completed is True
        assert res.task.status == TaskStatus.READY_FOR_REVIEW
        assert "orchestrator_wrap_up" not in res.stage_history
        assert len(res.work_units) == 1
        assert res.work_units[0].status == "COMPLETED"
        assert res.work_units[0].commit_sha
    finally:
        container.shutdown()


@pytest.mark.asyncio
async def test_in_turn_parallel_dispatch_serializes_same_repo_and_runs_disjoint_concurrently(
    tmp_path: Path,
) -> None:
    init_git_repo(tmp_path / "docs", {"a.md": "a\n"})
    init_git_repo(tmp_path / "fstools", {"b.py": "b = 1\n"})
    active_by_domain: dict[str, int] = {}
    max_concurrent_docs = 0
    max_concurrent_total = 0
    total_active = 0

    async def _runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal max_concurrent_docs, max_concurrent_total, total_active
        role: AgentRole = ctx["role"]
        tools = _tool_map(ctx)
        if role == AgentRole.ORCHESTRATOR:
            r1, r2, r3 = await asyncio.gather(
                tools["dispatch_work_unit"](domain="docs", target="a.md", prompt="Edit a"),
                tools["dispatch_work_unit"](domain="docs", target="b.md", prompt="Edit b"),
                tools["dispatch_work_unit"](
                    domain="fstools",
                    target="b.py",
                    pipeline_template="standard_change",
                    prompt="Edit fstools",
                ),
            )
            assert "completed=True" in r1 and "completed=True" in r2 and "completed=True" in r3
            await tools["complete_session"](summary="Done parallel test.")
            return StageTurnResult(response_text="Done.", usage=TokenUsage(total_tokens=10))

        if ctx.get("read_only") or role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=TokenUsage(total_tokens=5), files_modified=False)
        wu = ctx["work_unit"]
        dom = wu.domain
        active_by_domain[dom] = active_by_domain.get(dom, 0) + 1
        total_active += 1
        max_concurrent_docs = max(max_concurrent_docs, active_by_domain.get("docs", 0))
        max_concurrent_total = max(max_concurrent_total, total_active)
        await asyncio.sleep(0.03)
        if dom == "docs":
            (Path(ctx["worktree_path"]) / "docs" / (wu.target or "x.md")).write_text("x\n", encoding="utf-8")
        else:
            (Path(ctx["worktree_path"]) / "fstools" / "b.py").write_text("b = 2\n", encoding="utf-8")
        total_active -= 1
        active_by_domain[dom] -= 1
        return StageTurnResult(response_text="Edited.", usage=TokenUsage(total_tokens=10))

    container = await _make_container(tmp_path, _runner)
    try:
        res = await container.session_runner.execute_prompt("Edit docs and fstools", mode="multi", use_worktree=True)
        assert res.completed is True
        assert max_concurrent_docs == 1
        assert max_concurrent_total >= 2
    finally:
        container.shutdown()


@pytest.mark.asyncio
async def test_in_turn_batch_and_dag_and_overlap_rejection(tmp_path: Path) -> None:
    init_git_repo(tmp_path / "docs", {"a.md": "a\n", "b.md": "b\n"})
    init_git_repo(tmp_path / "fstools", {"x.py": "x = 1\n"})

    async def _runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        tools = _tool_map(ctx)
        if role == AgentRole.ORCHESTRATOR:
            bad_dag = json.dumps(
                [
                    {"node_key": "n1", "domain": "docs", "file_scopes": ["a.md"], "prompt": "1"},
                    {"node_key": "n2", "domain": "docs", "file_scopes": ["a.md"], "prompt": "2"},
                ]
            )
            err = await tools["submit_work_unit_dag"](dag_json=bad_dag)
            assert "DAG validation failed" in err

            good_dag = json.dumps(
                [
                    {"node_key": "n1", "domain": "docs", "file_scopes": ["a.md"], "prompt": "1"},
                    {
                        "node_key": "n2",
                        "domain": "docs",
                        "file_scopes": ["b.md"],
                        "depends_on": ["n1"],
                        "prompt": "2",
                    },
                ]
            )
            dag_res = await tools["submit_work_unit_dag"](dag_json=good_dag)
            assert "Executed DAG (2 WorkUnit(s)" in dag_res

            batch_res = await tools["dispatch_work_units"](
                units_json=json.dumps(
                    [
                        {
                            "domain": "fstools",
                            "target": "x.py",
                            "pipeline_template": "standard_change",
                            "prompt": "3",
                        }
                    ]
                )
            )
            assert "fstools/x.py" in batch_res
            await tools["complete_session"](summary="DAG and batch done.")
            return StageTurnResult(response_text="All done.", usage=TokenUsage(total_tokens=10))

        if ctx.get("read_only") or role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=TokenUsage(total_tokens=5), files_modified=False)
        wu = ctx["work_unit"]
        if wu.domain == "docs":
            fname = "a.md" if wu.prompt == "1" else "b.md"
            (Path(ctx["worktree_path"]) / "docs" / fname).write_text("changed\n", encoding="utf-8")
        else:
            (Path(ctx["worktree_path"]) / "fstools" / "x.py").write_text("x = 2\n", encoding="utf-8")
        return StageTurnResult(response_text="Done", usage=TokenUsage(total_tokens=10))

    container = await _make_container(tmp_path, _runner)
    try:
        res = await container.session_runner.execute_prompt("Run DAG and batch", mode="multi", use_worktree=True)
        assert res.completed is True
        assert len(res.work_units) == 3
        assert all(w.status == "COMPLETED" for w in res.work_units)
    finally:
        container.shutdown()


@pytest.mark.asyncio
async def test_in_turn_escalation_recovery_and_plan_mode_gate(tmp_path: Path) -> None:
    init_git_repo(tmp_path / "docs", {"a.md": "a\n"})
    attempt_counter = 0

    async def _runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal attempt_counter
        role: AgentRole = ctx["role"]
        tools = _tool_map(ctx)
        if role == AgentRole.ORCHESTRATOR:
            if not ctx["prompt"].startswith("User follow-up") or PLAN_QA_PREFIX in ctx["prompt"]:
                blocked = await tools["dispatch_work_unit"](domain="docs", target="a.md", prompt="x")
                assert "PLAN MODE:" in blocked
                return StageTurnResult(response_text="Proposed plan", usage=TokenUsage(total_tokens=10))

            r1 = await tools["dispatch_work_unit"](domain="docs", target="a.md", prompt="first")
            assert "status=ESCALATED, completed=False" in r1
            ts_res = await tools["dispatch_troubleshooter"](focus="check why no edit")
            assert "Diagnosed" in ts_res
            r2 = await tools["replace_work_unit"](prompt="second try with edit")
            assert "status=COMPLETED, completed=True" in r2
            await tools["complete_session"](summary="Recovered in-turn.")
            return StageTurnResult(response_text="Recovered.", usage=TokenUsage(total_tokens=10))

        if role == AgentRole.TROUBLESHOOTER:
            return StageTurnResult(response_text="Diagnosed missing edit.", usage=TokenUsage(total_tokens=5))

        if ctx.get("read_only") or role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=TokenUsage(total_tokens=5), files_modified=False)

        if ctx["work_unit"].attempt == 1:
            # No edits -> triggers stop gate exhaustion -> ESCALATED
            return StageTurnResult(response_text="Did nothing.", usage=TokenUsage(total_tokens=5))
        (Path(ctx["worktree_path"]) / "docs" / "a.md").write_text("fixed\n", encoding="utf-8")
        return StageTurnResult(response_text="Fixed.", usage=TokenUsage(total_tokens=5))

    container = await _make_container(tmp_path, _runner)
    try:
        # 1. Plan mode blocks dispatch until approved
        plan_res = await container.session_runner.execute_prompt(
            "Update docs", mode="multi", use_worktree=True, plan_mode=True
        )
        assert plan_res.task.status == TaskStatus.WAITING_FOR_INPUT
        assert len(plan_res.work_units) == 0

        # 2. PLAN_QA_PREFIX follow-up also does not dispatch
        qa_res = await container.session_runner.execute_prompt(
            f"{PLAN_QA_PREFIX}] Which file?",
            task_id=plan_res.task.id,
            mode="multi",
            use_worktree=True,
        )
        assert qa_res.task.status == TaskStatus.WAITING_FOR_INPUT
        assert len(qa_res.work_units) == 0

        # 3. Approve plan -> runs in-turn escalation + troubleshooter + replace_work_unit
        exec_res = await container.session_runner.execute_prompt(
            "Approve plan and start implementation",
            task_id=plan_res.task.id,
            mode="multi",
            use_worktree=True,
        )
        assert exec_res.completed is True
        assert exec_res.task.status == TaskStatus.READY_FOR_REVIEW
        assert len(exec_res.work_units) == 1
        assert exec_res.work_units[0].attempt == 2
        assert exec_res.work_units[0].status == "COMPLETED"
        attempts = await container.storage.list_work_unit_attempts(
            exec_res.task.id, work_unit_id=exec_res.work_units[0].id
        )
        assert [(a.attempt, a.status) for a in attempts] == [(1, "ESCALATED")]
    finally:
        container.shutdown()
