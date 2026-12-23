"""Unit tests for token optimization primitives, stage isolation, and coordinator routing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.bootstrap.config import load_config
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, KnowledgeEntry, Task, WorkUnit
from app.domain.text_compaction import compact_command_output, compact_diff_output


def test_compact_command_output_preserves_head_errors_and_tail():
    short = "all good\n"
    assert compact_command_output(short, max_chars=100) == short

    head = "HEADER: build started\n" + ("noise line\n" * 300)
    mid = "error: undefined reference to `foo_bar`\n" + ("more noise\n" * 600)
    tail = "FINAL_SUMMARY: exit code 2\n"
    big = head + mid + tail

    compacted = compact_command_output(big, max_chars=4_000)
    assert len(compacted) <= 4_000
    assert "HEADER: build started" in compacted
    assert "undefined reference to `foo_bar`" in compacted
    assert "FINAL_SUMMARY: exit code 2" in compacted


def test_compact_diff_output_keeps_headers_and_respects_budget():
    diff = (
        "diff --git a/foo.py b/foo.py\n--- a/foo.py\n+++ b/foo.py\n"
        + ("+added line of code\n" * 1500)
    )
    compacted = compact_diff_output(diff, max_chars=3_000)
    assert len(compacted) <= 3_000
    assert "[Touched files summary]" in compacted
    assert "diff --git a/foo.py b/foo.py" in compacted


@pytest.mark.asyncio
async def test_just_synthesizer_compacts_output_and_scopes_escalate_tool(tmp_path: Path):
    import dataclasses

    from app.adapters.outbound.fsdev_synthesizer import JustToolSynthesizer

    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(
        workspace_root=tmp_path,
        default_toml_path=repo_root / "wintermute" / "wintermute.toml",
    )
    cfg = dataclasses.replace(
        cfg,
        pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
    )

    def _dump(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {
                "pkg::verify": {
                    "doc": "Verify package [read-only]",
                    "parameters": [],
                }
            }
        }

    async def _runner(_cmd: list[str], _cwd: Path, _env: dict[str, str]):
        noisy = ("info: checking\n" * 1500) + "error: bad checksum\n"
        return 1, noisy, ""

    synth = JustToolSynthesizer(config=cfg, dump_provider=_dump, command_runner=_runner)

    orch_tools = synth.get_tools_for(AgentRole.ORCHESTRATOR, domain="packages")
    orch_names = [fn.__name__ for fn in orch_tools]
    assert orch_names == sorted(orch_names)
    assert "dispatch_work_unit" in orch_names
    assert "dispatch_work_units" in orch_names

    verify_fn = next(fn for fn in orch_tools if fn.__name__ == "fsdev_pkg_verify")
    output = await verify_fn()
    assert output.startswith("[FAILED] fsdev pkg::verify")
    assert "error: bad checksum" in output
    assert len(output) <= 12_100


def test_harness_thinking_override_compaction_and_conversation_isolation(tmp_path: Path):
    import dataclasses

    from google.antigravity import types

    from app.adapters.outbound.antigravity_harness import AntigravityHarnessAdapter

    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(
        workspace_root=tmp_path,
        default_toml_path=repo_root / "wintermute" / "wintermute.toml",
    )
    cfg = dataclasses.replace(
        cfg,
        pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
    )
    harness = AntigravityHarnessAdapter(config=cfg)

    def just_b():
        return "b"

    def just_a():
        return "a"

    coord_cfg = harness.build_sdk_agent_config(
        role=AgentRole.ORCHESTRATOR,
        tools=[just_b, just_a],
        worktree_path=str(tmp_path),
        conversation_id="a" * 32,
    )
    assert [t.__name__ for t in coord_cfg.tools] == ["just_a", "just_b"]
    assert coord_cfg.compaction_config.token_threshold == 60_000
    assert coord_cfg.conversation_id == "a" * 32
    assert coord_cfg.models[0].endpoint.options.thinking_level == types.ThinkingLevel.MEDIUM

    # Stage turn with conversation_id=None must NOT inherit task.conversation_id
    coder_cfg = harness.build_sdk_agent_config(
        role=AgentRole.JUNIOR_CODER,
        tools=[],
        worktree_path=str(tmp_path),
        conversation_id=None,
    )
    assert getattr(coder_cfg, "conversation_id", None) is None
    assert coder_cfg.models[0].endpoint.options.thinking_level == types.ThinkingLevel.LOW

    researcher_cfg = harness.build_sdk_agent_config(
        role=AgentRole.RESEARCHER,
        tools=[],
        worktree_path=str(tmp_path),
        conversation_id=None,
    )
    assert researcher_cfg.models[0].endpoint.options.thinking_level == types.ThinkingLevel.LOW

    assert not hasattr(cfg.models["neon"], "thinking_level")
    # Explicit thinking_level_override overrides role config
    esc_cfg = harness.build_sdk_agent_config(
        role=AgentRole.ORCHESTRATOR,
        tools=[],
        worktree_path=str(tmp_path),
        thinking_level_override="high",
    )
    assert esc_cfg.models[0].endpoint.options.thinking_level == types.ThinkingLevel.HIGH


@pytest.mark.asyncio
async def test_pipeline_isolates_stage_conversation_and_scales_prime_limit(tmp_path: Path):
    import dataclasses

    from app.adapters.outbound.antigravity_harness import AntigravityHarnessAdapter
    from app.adapters.outbound.fsdev_synthesizer import JustToolSynthesizer
    from app.adapters.outbound.pricing_catalog import PricingCatalogAdapter
    from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
    from app.application.cost_service import CostController
    from app.application.knowledge_service import KnowledgeService
    from app.application.pipeline import WorkUnitPipelineEngine
    from app.application.ports import StageTurnResult

    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(
        workspace_root=tmp_path,
        default_toml_path=repo_root / "wintermute" / "wintermute.toml",
    )
    cfg = dataclasses.replace(
        cfg,
        pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
    )
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm.db")
    await storage.initialize()
    knowledge = KnowledgeService(config=cfg, storage=storage)
    for idx in range(4):
        await knowledge.storage.upsert_knowledge(
            KnowledgeEntry(
                id=f"know_{idx}",
                domain="docs",
                target="guide",
                issue=f"Issue {idx} " + ("x" * 400),
                resolution=f"Fix {idx} " + ("y" * 400),
                outcome="success",
                capture_type="explicit",
            )
        )

    seen_conv_ids: list[str | None] = []
    seen_prompts: list[str] = []

    class _FakeWorktree:
        async def ensure_worktree(self, task_id: str, *, use_worktree: bool = True):
            from app.domain.models import WorktreeInfo

            return WorktreeInfo(
                task_id=task_id,
                root_path=str(tmp_path),
                branch_name="main",
                build_root=str(tmp_path),
                materialized_sub_repos=(),
            )

        async def get_latest_mtime(self, task_id: str, domain: str | None = None) -> float:
            return 1.0

        async def get_git_diff(self, task_id: str, sub_repos=None) -> str:
            return ""

        async def commit_changes(self, task_id: str, message: str, sub_repos=None) -> str:
            return "abc123"

    async def _turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        seen_conv_ids.append(ctx["conversation_id"])
        seen_prompts.append(ctx["prompt"])
        role: AgentRole = ctx["role"]
        return StageTurnResult(
            response_text="LGTM" if role == AgentRole.REVIEWER else "Done",
            usage=TokenUsage(prompt_tokens=50, candidate_tokens=20, total_tokens=70),
            files_modified=role != AgentRole.REVIEWER,
        )

    harness = AntigravityHarnessAdapter(config=cfg, turn_runner=_turn_runner)
    pricing = PricingCatalogAdapter(config=cfg, storage=storage, feed_fetcher=lambda _u: {})
    cost = CostController(config=cfg, storage=storage, pricing_catalog=pricing)

    def _dump(_ws: Path) -> dict[str, Any]:
        return {"recipes": {"git::status": {"doc": "Status [read-only]", "parameters": []}}}

    just = JustToolSynthesizer(
        config=cfg,
        dump_provider=_dump,
        command_runner=lambda _c, _w, _e: _ok_cmd(),
    )

    async def _ok_cmd():
        return 0, "ok", ""

    engine = WorkUnitPipelineEngine(
        config=cfg,
        storage=storage,
        harness=harness,
        worktree=_FakeWorktree(),
        just_tools=just,
        cost_controller=cost,
        knowledge=knowledge,
    )

    task = Task(
        id="task_1",
        title="Docs update",
        prompt="Update guide",
        conversation_id="c" * 32,
        domain="docs",
    )
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_1",
        task_id=task.id,
        title="Update guide",
        domain="docs",
        target="guide",
        pipeline_template="standard_change",
        complexity="simple",
        prompt="Update guide",
    )
    await storage.upsert_work_unit(wu)

    result = await engine.execute_work_unit(task, wu, use_worktree=False)
    assert result.completed is True
    assert seen_conv_ids and all(cid is None for cid in seen_conv_ids)
    assert task.conversation_id == "c" * 32
    # Simple complexity caps primed lessons to 2 entries and clips long strings
    lesson_lines = [ln for ln in seen_prompts[0].splitlines() if ln.startswith("- [docs/guide]")]
    assert len(lesson_lines) == 2
    assert all("…" in ln for ln in lesson_lines)


@pytest.mark.asyncio
async def test_coordinator_escalate_and_pipeline_escalation_thinking_levels(tmp_path: Path):
    import dataclasses

    from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
    from app.application.ports import StageTurnResult
    from app.bootstrap.container import build_container

    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(
        workspace_root=tmp_path,
        default_toml_path=repo_root / "wintermute" / "wintermute.toml",
    )
    cfg = dataclasses.replace(
        cfg,
        pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
    )
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm.db")
    await storage.initialize()
    usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)

    recorded: list[dict[str, Any]] = []
    lead_calls = 0

    async def _turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal lead_calls
        role: AgentRole = ctx["role"]
        recorded.append(
            {
                "role": role,
                "thinking": ctx["thinking_level_override"],
                "conv_id": ctx["conversation_id"],
            }
        )
        if role == AgentRole.ORCHESTRATOR:
            lead_calls += 1
            if lead_calls == 1:
                for tool in ctx["tools"]:
                    if getattr(tool, "__name__", "") == "dispatch_work_unit":
                        await tool(domain="packages", target="zlib", prompt="Fix zlib")
                        break
                return StageTurnResult(response_text="Dispatched zlib.", usage=usage, files_modified=False)
            return StageTurnResult(response_text="Manual intervention needed.", usage=usage, files_modified=False)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        return StageTurnResult(response_text="Edited", usage=usage, files_modified=True)

    async def _fail_pkg_cmd(_cmd: list[str], _cwd: Path, _env: dict[str, str]):
        return 1, "", "error: build failed"

    def _dump(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {
                "pkg::verify": {"doc": "Verify [read-only]", "parameters": []},
                "pkg::resolve": {"doc": "Resolve [read-only]", "parameters": []},
                "pkg::build": {"doc": "Build", "parameters": []},
                "pkg::logs": {"doc": "Logs [read-only]", "parameters": []},
            }
        }

    container = build_container(
        config=cfg,
        turn_runner=_turn_runner,
        command_runner=_fail_pkg_cmd,
        dump_provider=_dump,
        feed_fetcher=lambda _u: {},
    )
    await container.initialize()

    res = await container.session_runner.execute_prompt(
        "Update zlib across packages", use_worktree=False
    )
    assert "orchestrator_turn" in res.stage_history
    assert any(s.endswith("orchestrator_escalation") for s in res.stage_history)

    lead_turns = [r for r in recorded if r["role"] == AgentRole.ORCHESTRATOR]
    assert len(lead_turns) == 2
    # Main session turn uses orchestrator's configured medium thinking + session conversation_id
    assert lead_turns[0]["thinking"] is None
    assert lead_turns[0]["conv_id"] == res.task.conversation_id
    # Pipeline failure escalation overrides thinking_level to high + isolated context
    assert lead_turns[1]["thinking"] == "high"
    assert lead_turns[1]["conv_id"] is None


@pytest.mark.asyncio
async def test_tech_lead_resolve_work_unit_confirms_noop_and_coordinator_ledger(
    tmp_path: Path,
):
    import dataclasses

    from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
    from app.application.ports import StageTurnResult
    from app.bootstrap.container import build_container
    from app.domain.models import TaskStatus

    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(
        workspace_root=tmp_path,
        default_toml_path=repo_root / "wintermute" / "wintermute.toml",
    )
    cfg = dataclasses.replace(
        cfg,
        pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
    )
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm.db")
    await storage.initialize()
    usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)

    lead_calls = 0

    async def _turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        nonlocal lead_calls
        role: AgentRole = ctx["role"]
        if role == AgentRole.ORCHESTRATOR:
            lead_calls += 1
            if lead_calls == 1:
                for tool in ctx["tools"]:
                    if getattr(tool, "__name__", "") == "dispatch_work_unit":
                        await tool(
                            domain="packages",
                            target="packages/argp-standalone",
                            prompt="Update argp-standalone if newer upstream exists",
                        )
                        break
                return StageTurnResult(
                    response_text="Dispatched argp-standalone.",
                    usage=usage,
                    files_modified=False,
                )
            # Second Orchestrator call: escalation from coder because no changes were needed
            for tool in ctx["tools"]:
                if getattr(tool, "__name__", "") == "resolve_work_unit":
                    await tool(
                        summary="argp-standalone is already at latest upstream version 1.3 and passes verification."
                    )
                    break
            return StageTurnResult(
                response_text="Confirmed no changes required for argp-standalone.",
                usage=usage,
                files_modified=False,
            )
        if role == AgentRole.JUNIOR_CODER:
            for tool in ctx["tools"]:
                if getattr(tool, "__name__", "") == "escalate_to_orchestrator":
                    await tool(
                        brief="Already at latest upstream release 1.3; no edits required.",
                        domain="packages",
                        target="argp-standalone",
                    )
                    break
            return StageTurnResult(
                response_text="No changes needed.",
                usage=usage,
                files_modified=False,
            )
        return StageTurnResult(response_text="Done", usage=usage, files_modified=False)

    async def _ok_cmd(_cmd: list[str], _cwd: Path, _env: dict[str, str]):
        return 0, "ok", ""

    def _dump(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {
                "pkg::verify": {"doc": "Verify [read-only]", "parameters": [{"name": "pkg_name"}]},
            }
        }

    container = build_container(
        config=cfg,
        turn_runner=_turn_runner,
        command_runner=_ok_cmd,
        dump_provider=_dump,
        feed_fetcher=lambda _u: {},
    )
    await container.initialize()

    res = await container.session_runner.execute_prompt(
        "Update linux group packages", use_worktree=False
    )
    assert res.completed is True
    assert res.task.status == TaskStatus.COMPLETED
    assert len(res.work_units) == 1
    # Target was normalized from `packages/argp-standalone` -> `argp-standalone`
    assert res.work_units[0].target == "argp-standalone"
    assert res.work_units[0].status == "COMPLETED"
    assert "### WorkUnit Status Ledger" in res.summary
    assert "**Rollup (1 total):** COMPLETED: 1" in res.summary
    assert "`packages/argp-standalone`" in res.summary


@pytest.mark.asyncio
async def test_resolve_work_unit_guardrails_and_dirty_worktree_ledger(
    tmp_path: Path,
) -> None:
    import dataclasses

    from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
    from app.application.session_runner_service import format_work_unit_ledger
    from app.bootstrap.container import build_container
    from app.domain.models import WorkUnit

    repo_root = Path(__file__).resolve().parents[3]
    cfg = load_config(
        workspace_root=tmp_path,
        default_toml_path=repo_root / "wintermute" / "wintermute.toml",
    )
    cfg = dataclasses.replace(
        cfg,
        pipeline=dataclasses.replace(cfg.pipeline, in_turn_orchestration=False),
    )
    container = build_container(config=cfg, feed_fetcher=lambda _u: {})
    await container.initialize()
    svc = container.session_runner
    storage: SQLiteStorageAdapter = container.storage

    task = Task(id="session_guard1", title="Guardrails", prompt="Update packages")
    await storage.upsert_task(task)
    wu_dirty = WorkUnit(
        id="wu_dirty",
        task_id=task.id,
        title="packages: elfutils",
        domain="packages",
        target="elfutils",
        pipeline_template="package_lifecycle",
        current_stage_name="scaffold_or_edit",
        status="ESCALATED",
    )
    wu_failed_build = WorkUnit(
        id="wu_buildfail",
        task_id=task.id,
        title="packages: argp-standalone",
        domain="packages",
        target="argp-standalone",
        pipeline_template="package_lifecycle",
        current_stage_name="sandbox_build",
        gate_attempts={"sandbox_build": 3},
        status="ESCALATED",
    )
    wu_clean = WorkUnit(
        id="wu_clean",
        task_id=task.id,
        title="packages: bc",
        domain="packages",
        target="bc",
        pipeline_template="package_lifecycle",
        current_stage_name="scaffold_or_edit",
        status="ESCALATED",
    )
    for w in (wu_dirty, wu_failed_build, wu_clean):
        await storage.upsert_work_unit(w)

    class _DirtyWorktreeStub:
        async def get_git_diff(self, task_id: str, sub_repos=None) -> str:
            return (
                "=== packages ===\n"
                " M elfutils/package.manifest\n"
                "diff --git a/elfutils/package.manifest b/elfutils/package.manifest\n"
            )

    svc._worktree = _DirtyWorktreeStub()  # type: ignore[assignment]

    # Ledger surfaces dirty worktree status prominently
    dirty_summary = await svc._get_worktree_dirty_summary(task.id)
    assert "1 uncommitted file(s) in packages/ (elfutils)" == dirty_summary
    ledger = format_work_unit_ledger([wu_dirty, wu_failed_build, wu_clean], worktree_status=dirty_summary)
    assert "**Worktree Git Status:** 1 uncommitted file(s) in packages/ (elfutils)" in ledger

    # Guard 1: During escalation of wu_clean, resolving a different unit is rejected
    esc_cb = svc._make_resolve_callback(
        task, default_work_unit=wu_clean, restrict_to_default=True
    )
    r1 = await esc_cb(summary="Cross unit", work_unit_id="wu_dirty")
    assert "Refusing to resolve 'wu_dirty' during escalation of 'wu_clean'" in r1

    # Guard 2: Unit escalated from failed sandbox_build cannot be resolved as no-op
    open_cb = svc._make_resolve_callback(task)
    r2 = await open_cb(summary="Ignore build error", work_unit_id="wu_buildfail")
    assert "escalated from build/validation stage 'sandbox_build'" in r2
    assert (await storage.get_work_unit("wu_buildfail")).status == "ESCALATED"  # type: ignore[union-attr]

    # Guard 3: Unit with uncommitted changes in worktree cannot be resolved as no-op
    r3 = await open_cb(summary="No changes", work_unit_id="wu_dirty")
    assert "uncommitted changes exist in the worktree (elfutils/package.manifest)" in r3
    assert (await storage.get_work_unit("wu_dirty")).status == "ESCALATED"  # type: ignore[union-attr]

    # Clean unit with no dirty files and non-build stage resolves normally
    r4 = await open_cb(summary="bc is already at latest 1.08.2", work_unit_id="wu_clean")
    assert "Resolved wu_clean" in r4
    assert (await storage.get_work_unit("wu_clean")).status == "COMPLETED"  # type: ignore[union-attr]


