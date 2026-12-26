"""Unit and integration tests for WorkUnit DAG validation, topological execution, recovery, and completion gating."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.application.ports import StageTurnResult
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage
from app.domain.dag import (
    DagValidationError,
    compute_blocked_downstream,
    compute_ready_nodes,
    validate_dag,
)
from app.domain.models import AgentRole, DagNode, TaskStatus, WorkUnit
from tests.helpers import fake_just_dump, init_git_repo


def _init_repo(ws: Path, name: str, filename: str = "README.md", content: str = "# Init\n") -> None:
    init_git_repo(ws / name, {filename: content})


def _node(
    key: str,
    *,
    domain: str = "wintermute",
    target: str | None = None,
    file_scopes: list[str] | None = None,
    depends_on: list[str] | None = None,
) -> DagNode:
    return DagNode(
        id=f"node_{key}",
        task_id="session_test",
        node_key=key,
        title=f"{domain}: {key}",
        domain=domain,
        target=target,
        file_scopes=list(file_scopes or ()),
        depends_on=list(depends_on or ()),
    )


def test_validate_dag_rejects_cycles_and_dangling_dependencies() -> None:
    # 2-node cycle
    with pytest.raises(DagValidationError, match="Cycle detected"):
        validate_dag([
            _node("a", domain="docs", depends_on=["b"]),
            _node("b", domain="wintermute", depends_on=["a"]),
        ])

    # 3-node cycle
    with pytest.raises(DagValidationError, match="Cycle detected"):
        validate_dag([
            _node("a", domain="docs", depends_on=["c"]),
            _node("b", domain="wintermute", depends_on=["a"]),
            _node("c", domain="fstools", depends_on=["b"]),
        ])

    # Self dependency
    with pytest.raises(DagValidationError, match="cannot depend on itself"):
        validate_dag([_node("a", depends_on=["a"])])

    # Missing / dangling depends_on
    with pytest.raises(DagValidationError, match="missing node 'ghost'"):
        validate_dag([_node("a", depends_on=["ghost"])])

    # Duplicate node_key
    with pytest.raises(DagValidationError, match="Duplicate node_key 'a'"):
        validate_dag([_node("a", domain="docs"), _node("a", domain="wintermute")])

    # Invalid file scope traversal
    with pytest.raises(DagValidationError, match="parent traversal"):
        validate_dag([_node("a", file_scopes=["../secret"])])


def test_validate_dag_enforces_scope_exclusivity_for_parallel_nodes() -> None:
    # Same domain, no file_scopes -> conflict when parallelizable
    with pytest.raises(DagValidationError, match="Scope conflict"):
        validate_dag([
            _node("a", domain="wintermute"),
            _node("b", domain="wintermute"),
        ])

    # Overlapping nested file_scopes -> conflict when parallelizable
    with pytest.raises(DagValidationError, match="Scope conflict"):
        validate_dag([
            _node("a", domain="wintermute", file_scopes=["app/domain"]),
            _node("b", domain="wintermute", file_scopes=["app/domain/dag.py"]),
        ])

    # Same package target -> conflict when parallelizable
    with pytest.raises(DagValidationError, match="Scope conflict"):
        validate_dag([
            _node("a", domain="packages", target="zlib"),
            _node("b", domain="packages", target="packages/zlib/package.manifest"),
        ])

    # Disjoint file_scopes in same domain -> valid
    ordered = validate_dag([
        _node("a", domain="wintermute", file_scopes=["app/domain/dag.py"]),
        _node("b", domain="wintermute", file_scopes=["app/adapters/web"]),
    ])
    assert [n.node_key for n in ordered] == ["a", "b"]

    # Distinct package targets -> valid
    ordered_pkgs = validate_dag([
        _node("p1", domain="packages", target="zlib"),
        _node("p2", domain="packages", target="curl"),
    ])
    assert [n.node_key for n in ordered_pkgs] == ["p1", "p2"]

    # Overlapping scopes WITH dependency path -> valid & topologically ordered
    ordered_seq = validate_dag([
        _node("step2", domain="wintermute", file_scopes=["app/domain/dag.py"], depends_on=["step1"]),
        _node("step1", domain="wintermute", file_scopes=["app/domain/dag.py"]),
    ])
    assert [n.node_key for n in ordered_seq] == ["step1", "step2"]


@pytest.mark.asyncio
async def test_dag_topological_parallel_execution_and_downstream_blocking(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _init_repo(ws, "docs", "README.md", "# Docs\n")
    _init_repo(ws, "wintermute", "app.py", "print('hi')\n")
    _init_repo(ws, "fstools", "tool.py", "print('tool')\n")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    execution_order: list[str] = []
    concurrent_active = 0
    max_concurrent = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal concurrent_active, max_concurrent
        role: AgentRole = ctx["role"]
        wu: WorkUnit | None = ctx.get("work_unit")
        usage = TokenUsage(prompt_tokens=20, candidate_tokens=10, total_tokens=30)
        if role == AgentRole.ORCHESTRATOR and wu is None:
            tools = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
            if "submit_work_unit_dag" in tools:
                dag_payload = [
                    {
                        "node_key": "n_docs",
                        "domain": "docs",
                        "pipeline_template": "investigation_audit",
                        "prompt": "Audit docs",
                    },
                    {
                        "node_key": "n_wm",
                        "domain": "wintermute",
                        "pipeline_template": "investigation_audit",
                        "prompt": "Audit wintermute",
                    },
                    {
                        "node_key": "n_integrate",
                        "domain": "fstools",
                        "pipeline_template": "investigation_audit",
                        "depends_on": ["n_docs", "n_wm"],
                        "prompt": "Integrate after docs and wintermute",
                    },
                ]
                res = await tools["submit_work_unit_dag"](dag_json=json.dumps(dag_payload))
                assert "Executed DAG (3 node(s)" in res
            return StageTurnResult(response_text="Submitted DAG.", usage=usage)
        if wu is not None:
            concurrent_active += 1
            max_concurrent = max(max_concurrent, concurrent_active)
            try:
                await asyncio.sleep(0.03)
                if wu.domain not in execution_order:
                    execution_order.append(wu.domain)
                return StageTurnResult(response_text=f"Audited {wu.domain} cleanly.", usage=usage)
            finally:
                concurrent_active -= 1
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

    res = await container.session_runner.execute_prompt(
        "Run diamond DAG",
        mode="multi",
        use_worktree=False,
    )
    assert res.completed is True
    assert res.task.status == TaskStatus.COMPLETED
    # n_docs and n_wm ran in parallel before n_integrate (fstools)
    assert set(execution_order[:2]) == {"docs", "wintermute"}
    assert execution_order[2] == "fstools"
    assert max_concurrent == 2

    nodes = await container.storage.list_dag_nodes(res.task.id)
    assert len(nodes) == 3
    assert all(n.status == "COMPLETED" for n in nodes)


@pytest.mark.asyncio
async def test_out_of_dag_troubleshooter_retry_and_replacement_recovery(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _init_repo(ws, "docs", "README.md", "# Docs\n")
    _init_repo(ws, "wintermute", "app.py", "print('hi')\n")

    import dataclasses

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
    cfg = dataclasses.replace(
        cfg,
        pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
    )

    # Test 1: Retry path with out-of-DAG troubleshooter
    attempt_counter = {"docs": 0}
    troubleshooter_prompts: list[str] = []

    async def turn_runner_retry(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        wu: WorkUnit | None = ctx.get("work_unit")
        tools = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
        usage = TokenUsage(prompt_tokens=20, candidate_tokens=10, total_tokens=30)

        if role == AgentRole.ORCHESTRATOR and wu is None:
            if "submit_work_unit_dag" in tools:
                await tools["submit_work_unit_dag"](
                    dag_json=json.dumps([
                        {
                            "node_key": "step_docs",
                            "domain": "docs",
                            "pipeline_template": "standard_change",
                            "prompt": "Update docs README",
                        },
                        {
                            "node_key": "step_wm",
                            "domain": "wintermute",
                            "pipeline_template": "investigation_audit",
                            "depends_on": ["step_docs"],
                            "prompt": "Verify wintermute",
                        },
                    ])
                )
            return StageTurnResult(response_text="DAG submitted.", usage=usage)

        if role == AgentRole.ORCHESTRATOR and wu is not None:
            # Escalation turn: dispatch out-of-DAG troubleshooter, then retry_work_unit
            ts_diag = await tools["dispatch_troubleshooter"](
                focus="Check partial git diff and transient failure",
                include_git_diff=True,
            )
            assert "Transient env error diagnosed" in ts_diag
            retry_msg = await tools["retry_work_unit"](
                guidance="Re-run with clean state",
                from_start=True,
            )
            assert "Scheduled retry WorkUnit" in retry_msg
            return StageTurnResult(response_text="Dispatched retry after troubleshooter.", usage=usage)

        if role == AgentRole.TROUBLESHOOTER:
            troubleshooter_prompts.append(ctx["prompt"])
            return StageTurnResult(response_text="Transient env error diagnosed.", usage=usage)

        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)

        if wu is not None and wu.domain == "docs":
            attempt_counter["docs"] += 1
            readme = Path(ctx["worktree_path"]) / "docs" / "README.md"
            readme.write_text(f"# Docs attempt {attempt_counter['docs']}\n", encoding="utf-8")
            if attempt_counter["docs"] == 1:
                # First attempt writes partial edit and escalates
                await tools["escalate_to_orchestrator"](brief="Transient build failure")
                return StageTurnResult(response_text="Escalated.", usage=usage, files_modified=True)
            return StageTurnResult(response_text="Fixed docs.", usage=usage, files_modified=True)

        return StageTurnResult(response_text="Verified wintermute.", usage=usage)

    async def cmd_runner(_cmd: list[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    container = build_container(
        config=cfg,
        turn_runner=turn_runner_retry,
        command_runner=cmd_runner,
        dump_provider=fake_just_dump,
    )
    await container.initialize(sync_pricing=False)

    res = await container.session_runner.execute_prompt("Run DAG with retry", mode="multi", use_worktree=True)
    assert res.completed is True
    assert res.task.status == TaskStatus.READY_FOR_REVIEW
    assert len(troubleshooter_prompts) == 1
    assert "Partial Work Git Diff:" in troubleshooter_prompts[0]
    assert "README.md" in troubleshooter_prompts[0]

    dag_nodes = await container.storage.list_dag_nodes(res.task.id)
    assert len(dag_nodes) == 2  # Troubleshooter did NOT add a DAG node
    assert all(n.status == "COMPLETED" for n in dag_nodes)

    wus = await container.storage.list_work_units(res.task.id)
    docs_wus = [w for w in wus if w.dag_node_id == dag_nodes[0].id]
    assert [(w.attempt, w.kind, w.status) for w in docs_wus] == [
        (1, "execution", "ESCALATED"),
        (2, "retry", "COMPLETED"),
    ]
    assert docs_wus[1].replaces_work_unit_id == docs_wus[0].id

    runs = await container.storage.list_subagent_runs(res.task.id)
    ts_runs = [r for r in runs if r.role == AgentRole.TROUBLESHOOTER]
    assert len(ts_runs) == 1
    assert ts_runs[0].work_unit_id == docs_wus[0].id

    # Test 2: Replacement path preserves downstream DAG dependency
    async def turn_runner_replace(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        wu: WorkUnit | None = ctx.get("work_unit")
        tools = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
        usage = TokenUsage(prompt_tokens=20, candidate_tokens=10, total_tokens=30)

        if role == AgentRole.ORCHESTRATOR and wu is None:
            if "submit_work_unit_dag" in tools:
                await tools["submit_work_unit_dag"](
                    dag_json=json.dumps([
                        {
                            "node_key": "n1",
                            "domain": "docs",
                            "pipeline_template": "investigation_audit",
                            "prompt": "Original prompt",
                        },
                        {
                            "node_key": "n2",
                            "domain": "wintermute",
                            "pipeline_template": "investigation_audit",
                            "depends_on": ["n1"],
                            "prompt": "Downstream node",
                        },
                    ])
                )
            return StageTurnResult(response_text="Submitted.", usage=usage)

        if role == AgentRole.ORCHESTRATOR and wu is not None:
            rep_msg = await tools["replace_work_unit"](
                prompt="Updated replacement prompt to finish remaining work"
            )
            assert "Replaced" in rep_msg
            return StageTurnResult(response_text="Replaced unit.", usage=usage)

        if wu is not None and wu.domain == "docs" and wu.attempt == 1:
            await tools["escalate_to_orchestrator"](brief="Prompt needs replacement")
            return StageTurnResult(response_text="Escalated.", usage=usage)

        if wu is not None and wu.domain == "docs" and wu.attempt == 2:
            assert "Updated replacement prompt" in wu.prompt
            return StageTurnResult(response_text="Replacement succeeded.", usage=usage)

        return StageTurnResult(response_text="Downstream done.", usage=usage)

    container2 = build_container(
        config=cfg,
        turn_runner=turn_runner_replace,
        command_runner=cmd_runner,
        dump_provider=lambda _: {"recipes": {}, "modules": {}},
    )
    await container2.initialize(sync_pricing=False)

    res2 = await container2.session_runner.execute_prompt(
        "Run DAG with replacement", mode="multi", use_worktree=False
    )
    assert res2.completed is True
    assert res2.task.status == TaskStatus.COMPLETED
    nodes2 = await container2.storage.list_dag_nodes(res2.task.id)
    assert [n.status for n in nodes2] == ["COMPLETED", "COMPLETED"]
    wus2 = await container2.storage.list_work_units(res2.task.id)
    n1_wus = [w for w in wus2 if w.dag_node_id == nodes2[0].id]
    assert [(w.attempt, w.kind, w.status) for w in n1_wus] == [
        (1, "execution", "ESCALATED"),
        (2, "replacement", "COMPLETED"),
    ]


@pytest.mark.asyncio
async def test_completion_gate_blocks_when_any_dag_node_incomplete(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _init_repo(ws, "docs", "README.md", "# Docs\n")
    _init_repo(ws, "wintermute", "app.py", "print('hi')\n")

    import dataclasses

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
    cfg = dataclasses.replace(
        cfg,
        pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
    )

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        wu: WorkUnit | None = ctx.get("work_unit")
        tools = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
        usage = TokenUsage(prompt_tokens=20, candidate_tokens=10, total_tokens=30)
        if role == AgentRole.ORCHESTRATOR and wu is None:
            await tools["submit_work_unit_dag"](
                dag_json=json.dumps([
                    {
                        "node_key": "n_fail",
                        "domain": "docs",
                        "pipeline_template": "investigation_audit",
                        "prompt": "Fails",
                    },
                    {
                        "node_key": "n_blocked",
                        "domain": "wintermute",
                        "pipeline_template": "investigation_audit",
                        "depends_on": ["n_fail"],
                        "prompt": "Blocked downstream",
                    },
                ])
            )
            return StageTurnResult(response_text="Submitted.", usage=usage)
        if role == AgentRole.ORCHESTRATOR and wu is not None:
            # Do not retry or replace -> leaves n_fail escalated and n_blocked unexecuted
            return StageTurnResult(response_text="Cannot recover.", usage=usage)
        if wu is not None and wu.domain == "docs":
            await tools["escalate_to_orchestrator"](brief="Hard failure")
            return StageTurnResult(response_text="Failed.", usage=usage)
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

    res = await container.session_runner.execute_prompt(
        "Run failing DAG", mode="multi", use_worktree=False
    )
    assert res.completed is False
    assert res.task.status == TaskStatus.FAILED
    nodes = await container.storage.list_dag_nodes(res.task.id)
    by_key = {n.node_key: n for n in nodes}
    assert by_key["n_fail"].status == "ESCALATED"
    assert by_key["n_blocked"].status == "BLOCKED"
    assert res.task.completion_report is not None
    assert any("n_fail" in b or "n_blocked" in b for b in res.task.completion_report["blockers"])


def test_validate_dag_edge_cases_and_helpers() -> None:
    # Empty node list
    with pytest.raises(DagValidationError, match="at least one node"):
        validate_dag([])

    # Blank node_key, blank domain, unknown domain, empty depends_on
    bad_nodes = [
        DagNode(id="1", task_id="t", node_key="", title="Blank key", domain="docs"),
        DagNode(id="2", task_id="t", node_key="a", title="Blank dom", domain=""),
        DagNode(
            id="3",
            task_id="t",
            node_key="b",
            title="Unknown dom",
            domain="bogus",
            depends_on=[""],
        ),
    ]
    with pytest.raises(DagValidationError) as exc_info:
        validate_dag(bad_nodes, known_domains=["docs", "packages"])
    msg = str(exc_info.value)
    assert "node_key" in msg
    assert "domain" in msg
    assert "unknown domain" in msg.lower()
    assert "empty depends_on" in msg.lower()

    # Packages domain mixing target with file_scopes overlapping that package
    pkg_overlap = [
        DagNode(id="p1", task_id="t", node_key="p1", title="P1", domain="packages", target="zlib"),
        DagNode(
            id="p2",
            task_id="t",
            node_key="p2",
            title="P2",
            domain="packages",
            file_scopes=["packages/zlib/package.manifest"],
        ),
    ]
    with pytest.raises(DagValidationError, match="Scope conflict"):
        validate_dag(pkg_overlap)

    # compute_ready_nodes and multi-hop transitive compute_blocked_downstream
    chain = validate_dag(
        [
            DagNode(id="n1", task_id="t", node_key="n1", title="N1", domain="docs", file_scopes=["a.md"]),
            DagNode(id="n2", task_id="t", node_key="n2", title="N2", domain="docs", file_scopes=["b.md"], depends_on=["n1"]),
            DagNode(id="n3", task_id="t", node_key="n3", title="N3", domain="docs", file_scopes=["c.md"], depends_on=["n2"]),
            DagNode(id="n4", task_id="t", node_key="n4", title="N4", domain="docs", file_scopes=["d.md"]),
        ]
    )
    ready = compute_ready_nodes(chain, completed_keys=set(), active_keys=set(), failed_keys=set())
    assert [n.node_key for n in ready] == ["n1", "n4"]

    blocked = compute_blocked_downstream(chain, failed_keys={"n1"})
    assert blocked == {"n2", "n3"}


@pytest.mark.asyncio
async def test_dag_resolves_superseded_escalated_wu_and_blocked_downstream_nodes(
    tmp_path: Path,
) -> None:
    """Session completes cleanly after replacing a failed/escalated unit and resolving superseded/blocked nodes."""
    ws = tmp_path / "ws"
    _init_repo(ws, "docs", "README.md", "# Docs\n")
    _init_repo(ws, "wintermute", "app.py", "print('hi')\n")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    turn_idx = 0

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal turn_idx
        role: AgentRole = ctx["role"]
        wu: WorkUnit | None = ctx.get("work_unit")
        tools = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
        usage = TokenUsage(prompt_tokens=20, candidate_tokens=10, total_tokens=30)

        if role == AgentRole.ORCHESTRATOR and wu is None:
            turn_idx += 1
            if turn_idx == 1:
                await tools["submit_work_unit_dag"](
                    dag_json=json.dumps(
                        [
                            {
                                "node_key": "n_up",
                                "domain": "docs",
                                "pipeline_template": "investigation_audit",
                                "prompt": "Fail upstream first",
                            },
                            {
                                "node_key": "n_down",
                                "domain": "wintermute",
                                "pipeline_template": "investigation_audit",
                                "depends_on": ["n_up"],
                                "prompt": "Blocked downstream",
                            },
                        ]
                    )
                )
                # Replace the escalated n_up WorkUnit so n_up completes and n_down unblocks
                rep_msg = await tools["replace_work_unit"](
                    work_unit_id="n_up" if False else "",
                    prompt="Pass upstream now",
                )
                assert "COMPLETED" in rep_msg
                # Resolve the remaining blocked/unblocked downstream node by node_key,
                # and also verify resolving the superseded escalated WorkUnit is allowed.
                wus_now = await container.storage.list_work_units(ctx["task"].id)
                esc_wu = next(w for w in wus_now if w.status == "ESCALATED")
                res_sup = await tools["resolve_work_unit"](
                    work_unit_id=esc_wu.id,
                    summary="Superseded by completed replacement.",
                )
                assert res_sup.startswith("Resolved ")
                res_down = await tools["resolve_work_unit"](
                    work_unit_id="n_down",
                    summary="Already covered.",
                )
                assert res_down.startswith("Resolved DAG node 'n_down'")
                await tools["complete_session"](summary="All work completed cleanly.")
                return StageTurnResult(response_text="Done.", usage=usage)
        if wu is not None and wu.domain == "docs" and wu.attempt == 1:
            await tools["escalate_to_orchestrator"](brief="Upstream transient blocker")
            return StageTurnResult(response_text="Escalated.", usage=usage)
        return StageTurnResult(response_text="ok", usage=usage, files_modified=False)

    async def cmd_runner(_cmd: list[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _: {"recipes": {}, "modules": {}},
    )
    await container.initialize(sync_pricing=False)

    res = await container.session_runner.execute_prompt(
        "Run DAG with escalation recovery and node resolution",
        mode="multi",
        use_worktree=False,
    )
    assert res.completed is True
    assert res.task.status == TaskStatus.COMPLETED
    nodes = await container.storage.list_dag_nodes(res.task.id)
    assert {n.node_key: n.status for n in nodes} == {
        "n_up": "COMPLETED",
        "n_down": "COMPLETED",
    }
