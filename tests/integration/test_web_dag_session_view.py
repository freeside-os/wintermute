"""Integration tests for the DAG sub-task Session View UI and API."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from blacksheep.testing import TestClient

from app.adapters.inbound.web import create_app
from app.application.ports import StageTurnResult
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, DagNode, SubagentRun, Task, TaskStatus, WorkUnit


@pytest.mark.asyncio
async def test_web_session_view_groups_work_units_and_troubleshooter_under_dag_nodes(
    tmp_path: Path,
) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@f.local"], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=docs_dir, check=True, capture_output=True)
    (docs_dir / "README.md").write_text("# Init\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=docs_dir, check=True, capture_output=True)

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    async def turn_runner(_ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(
            response_text="ok",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
        )

    async def cmd_runner(_cmd: list[str], _cwd: Path, _env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _: {"recipes": {}, "modules": {}},
    )
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_dag_ui",
        title="DAG Session UI Test",
        prompt="Run DAG",
        status=TaskStatus.COMPLETED,
        mode="multi",
        domain="docs",
    )
    await container.storage.upsert_task(task)

    node1 = DagNode(
        id="node_step1",
        task_id=task.id,
        node_key="step_docs",
        title="Update Docs",
        domain="docs",
        target="README.md",
        file_scopes=["README.md"],
        depends_on=[],
        pipeline_template="standard_change",
        status="COMPLETED",
        active_work_unit_id="wu_attempt2",
    )
    node2 = DagNode(
        id="node_step2",
        task_id=task.id,
        node_key="step_verify",
        title="Verify Wintermute",
        domain="wintermute",
        target="session_view",
        file_scopes=["app/adapters/inbound/web"],
        depends_on=["step_docs"],
        pipeline_template="investigation_audit",
        status="COMPLETED",
        active_work_unit_id="wu_step2",
    )
    await container.storage.upsert_dag_nodes([node1, node2])

    wu1 = WorkUnit(
        id="wu_attempt1",
        task_id=task.id,
        title="Update Docs",
        domain="docs",
        target="README.md",
        pipeline_template="standard_change",
        status="ESCALATED",
        summary="Initial attempt failed lint check.",
        dag_node_id=node1.id,
        attempt=1,
        kind="execution",
    )
    wu2 = WorkUnit(
        id="wu_attempt2",
        task_id=task.id,
        title="Update Docs",
        domain="docs",
        target="README.md",
        pipeline_template="standard_change",
        current_stage_idx=2,
        current_stage_name="review",
        status="COMPLETED",
        commit_sha="abcdef123456",
        summary="Retry succeeded after troubleshooter diagnosis.",
        dag_node_id=node1.id,
        attempt=2,
        kind="retry",
        replaces_work_unit_id="wu_attempt1",
    )
    wu3 = WorkUnit(
        id="wu_step2",
        task_id=task.id,
        title="Verify Wintermute",
        domain="wintermute",
        target="session_view",
        pipeline_template="investigation_audit",
        status="COMPLETED",
        summary="Downstream verification passed.",
        dag_node_id=node2.id,
        attempt=1,
        kind="execution",
    )
    for wu in (wu1, wu2, wu3):
        await container.storage.upsert_work_unit(wu)

    await container.storage.upsert_subagent_run(
        SubagentRun(
            id="run_ts1",
            task_id=task.id,
            work_unit_id=wu1.id,
            role=AgentRole.TROUBLESHOOTER,
            model_alias="pro",
            model_id="gemini-pro",
            status="COMPLETED",
            prompt="Inspect diff",
            summary="Found trailing whitespace in README.md",
            total_tokens=200,
            usd_cost=0.01,
        )
    )
    await container.storage.upsert_subagent_run(
        SubagentRun(
            id="run_rev1",
            task_id=task.id,
            work_unit_id=wu2.id,
            role=AgentRole.REVIEWER,
            model_alias="neon",
            model_id="gemini-neon",
            status="COMPLETED",
            prompt="Review diff",
            summary="LGTM: formatting looks clean",
            total_tokens=150,
            usd_cost=0.005,
        )
    )

    app = create_app(
        container=container,
        sync_pricing=False,
        enable_telemetry_middleware=False,
        start_scheduler=False,
    )
    await app.start()
    try:
        client = TestClient(app)

        # 1. API returns dag_nodes and grouped subtasks
        api_r = await client.get(f"/api/sessions/{task.id}")
        assert api_r.status == 200
        api_j = await api_r.json()
        assert len(api_j["dag_nodes"]) == 2
        assert len(api_j["subtasks"]) == 2
        st1 = next(s for s in api_j["subtasks"] if s["node_key"] == "step_docs")
        assert st1["attempt_count"] == 2
        assert st1["retry_count"] == 1
        assert st1["agent"] == "doc_writer"
        assert st1["model"]
        assert st1["thinking_level"]
        assert len(st1["troubleshooter_runs"]) == 1
        assert [sr["role"] for sr in st1["sub_runs"]] == ["troubleshooter", "reviewer"]
        assert st1["reviewer_count"] == 1
        st2 = next(s for s in api_j["subtasks"] if s["node_key"] == "step_verify")
        assert st2["depends_on"] == ["step_docs"]

        # 2. Session detail HTML renders sub-task grouping, dependencies, attempts, model/thinking, and troubleshooter
        page_r = await client.get(f"/sessions/{task.id}")
        assert page_r.status == 200
        html = await page_r.text()
        assert "Sub-tasks" in html
        assert "step_docs" in html
        assert "step_verify" in html
        assert st1["model"] in html
        assert st1["thinking_level"] in html
        assert "Execution attempts (2)" in html
        assert "Out-of-DAG Troubleshooter runs (1)" in html
        assert "Found trailing whitespace in README.md" in html
        assert "LGTM: formatting looks clean" in html
        assert "x-show=\"sel === 'run_ts1'\"" in html
        assert "x-show=\"sel === 'run_rev1'\"" in html
        assert "Depends on:" in html

        # 3. HTMX work_units partial renders nested sub-agent tree & OOB details
        partial_r = await client.get(
            f"/sessions/{task.id}?partial=work_units",
            headers={"HX-Request": "true"},
        )
        assert partial_r.status == 200
        partial_html = await partial_r.text()
        assert "2x" in partial_html
        assert "TS:1" not in partial_html
        assert "wm-wu-children" in partial_html
        assert 'data-wu-id="run_ts1"' in partial_html
        assert 'data-wu-id="run_rev1"' in partial_html
        assert "deps:1" in partial_html
    finally:
        await app.stop()
