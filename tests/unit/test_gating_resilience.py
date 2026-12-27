"""Unit tests for the 4 gating resilience pillars (session_42958606673c regressions)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.adapters.outbound.antigravity_harness import (
    AntigravityHarnessAdapter,
    should_block_raw_command,
)
from app.adapters.outbound.pricing_catalog import PricingCatalogAdapter
from app.adapters.outbound.rig_synthesizer import JustToolSynthesizer
from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.adapters.outbound.worktree_manager import WorktreeManagerAdapter
from app.application.cost_service import CostController
from app.application.knowledge_service import KnowledgeService
from app.application.pipeline import WorkUnitPipelineEngine
from app.application.ports import StageTurnResult
from app.application.session_reconciler import (
    BlockerKind,
    SessionBlocker,
    build_guidance_question,
)
from app.application.session_runner_service import SessionRunnerService
from app.bootstrap.config import PipelineConfig, load_config
from app.domain.cost import TokenUsage
from app.domain.models import (
    AgentRole,
    Task,
    TaskStatus,
    TurnDisposition,
    WorkUnit,
    WorkUnitStatus,
    classify_stop_reason,
)

DEFAULT_TOML = Path(__file__).resolve().parents[2] / "wintermute.toml"


async def _setup_test_env(
    tmp_path: Path,
    turn_runner: Any,
    command_runner: Any,
    *,
    worktree: Any = None,
) -> tuple[Any, SQLiteStorageAdapter, Any, KnowledgeService, JustToolSynthesizer, WorkUnitPipelineEngine]:
    """Create an isolated config, SQLite storage, pipeline engine, and dependencies."""
    (tmp_path / "straylight").mkdir(parents=True, exist_ok=True)
    (tmp_path / "packages" / "curl").mkdir(parents=True, exist_ok=True)
    (tmp_path / "packages" / "sqlite").mkdir(parents=True, exist_ok=True)
    (tmp_path / "packages" / "ca-certificates").mkdir(parents=True, exist_ok=True)
    (tmp_path / "packages" / "straylight").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)

    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML)
    storage = SQLiteStorageAdapter(db_path=cfg.workspace.db_path)
    await storage.initialize()

    pricing = PricingCatalogAdapter(config=cfg, storage=storage)
    cost = CostController(config=cfg, storage=storage, pricing_catalog=pricing)
    knowledge = KnowledgeService(config=cfg, storage=storage)
    wt = worktree if worktree is not None else WorktreeManagerAdapter(config=cfg)

    fake_dump = {
        "recipes": {
            "build": {
                "name": "build",
                "parameters": [{"name": "pkg_name"}],
                "doc": "build package",
            }
        },
        "modules": {
            "pkg": {
                "recipes": {
                    "verify": {"name": "verify", "parameters": [{"name": "pkg_name"}], "doc": "verify"},
                    "resolve": {"name": "resolve", "parameters": [{"name": "pkg_name"}], "doc": "resolve"},
                    "build": {"name": "build", "parameters": [{"name": "pkg_name"}], "doc": "build"},
                    "logs": {"name": "logs", "parameters": [{"name": "pkg_name"}], "doc": "logs"},
                }
            },
            "utils": {
                "recipes": {
                    "pkg": {"name": "pkg", "parameters": [], "doc": "pkg utils"},
                }
            },
            "git": {
                "recipes": {
                    "status": {"name": "status", "parameters": [], "doc": "status"},
                }
            },
        },
    }
    just_tools = JustToolSynthesizer(
        config=cfg,
        worktree=wt,
        dump_provider=lambda _: fake_dump,
        command_runner=command_runner,
    )
    harness = AntigravityHarnessAdapter(config=cfg, turn_runner=turn_runner)

    engine = WorkUnitPipelineEngine(
        config=cfg,
        storage=storage,
        harness=harness,
        worktree=wt,
        just_tools=just_tools,
        cost_controller=cost,
        knowledge=knowledge,
    )
    return cfg, storage, wt, knowledge, just_tools, engine


def _make_task(task_id: str = "task_gating") -> Task:
    return Task(
        id=task_id,
        title="Gating resilience test",
        prompt="Upgrade packages safely",
        domain="packages",
        status=TaskStatus.RUNNING,
    )


def _make_work_unit(
    wu_id: str,
    *,
    task_id: str = "task_gating",
    domain: str = "packages",
    target: str = "curl",
    template: str = "package_lifecycle",
    status: str = WorkUnitStatus.PENDING.value,
    current_stage_idx: int = 0,
    current_stage_name: str = "implement",
) -> WorkUnit:
    return WorkUnit(
        id=wu_id,
        task_id=task_id,
        key=target,
        title=f"Upgrade {target}",
        prompt=f"Upgrade {target} package",
        domain=domain,
        target=target,
        pipeline_template=template,
        status=status,
        current_stage_idx=current_stage_idx,
        current_stage_name=current_stage_name,
    )


# ---------------------------------------------------------------------------
# Pillar 1: Attested Gate Ledger & Domain Verification Contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_from_failure_stage_rewinds_to_preceding_gate(tmp_path: Path) -> None:
    """Retrying a WorkUnit stopped on troubleshoot_build rewinds to sandbox_build, not compliance_review."""

    async def turn_runner(_ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(response_text="ok", usage=TokenUsage())

    async def command_runner(_cmd: Any, _cwd: Path, _env: Any = None) -> tuple[int, str, str]:
        return 0, "ok", ""

    cfg, storage, _wt, _knowledge, _just_tools, engine = await _setup_test_env(
        tmp_path, turn_runner, command_runner
    )
    task = _make_task()
    await storage.upsert_task(task)
    template = cfg.pipeline.templates["package_lifecycle"]
    stage_names = [s.name for s in template.stages]
    assert "troubleshoot_build" in stage_names
    assert "sandbox_build" in stage_names

    wu = _make_work_unit(
        "wu_curl",
        target="curl",
        template="package_lifecycle",
        status=WorkUnitStatus.ESCALATED.value,
        current_stage_idx=stage_names.index("troubleshoot_build"),
        current_stage_name="troubleshoot_build",
    )
    await storage.upsert_work_unit(wu)

    retried, _archived = await storage.retry_work_unit_in_place(wu.id, from_start=False)
    assert retried.status == WorkUnitStatus.PENDING.value

    start_idx = engine._compute_resume_stage_idx(template, retried, "")
    assert stage_names[start_idx] == "sandbox_build"
    assert stage_names[start_idx] not in {"compliance_review", "commit"}


@pytest.mark.asyncio
async def test_commit_stage_refuses_unattested_or_stale_gate(tmp_path: Path) -> None:
    """COMMIT stage refuses to commit when sandbox_build lacks attestation or fingerprint drifted."""
    validator_calls: list[str] = []

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(response_text="LGTM", usage=TokenUsage())

    async def command_runner(cmd: Any, _cwd: Path, _env: Any = None) -> tuple[int, str, str]:
        validator_calls.append(" ".join(cmd) if isinstance(cmd, list) else str(cmd))
        return 0, "passed", ""

    cfg, storage, wt, _knowledge, _just_tools, engine = await _setup_test_env(
        tmp_path, turn_runner, command_runner
    )
    wt.commit_changes = AsyncMock(return_value="deadbeef123456")
    wt.get_git_diff = AsyncMock(return_value="=== packages ===\n M curl/package.manifest\n")
    wt.get_scoped_fingerprint = AsyncMock(side_effect=["fp_new", "fp_new", "fp_new", "fp_new"])

    task = _make_task()
    await storage.upsert_task(task)
    commit_idx = cfg.pipeline.templates["package_lifecycle"].stage_index("commit")
    # Only static_verify is attested; sandbox_build is missing.
    wu = _make_work_unit(
        "wu_curl_unattested",
        target="curl",
        template="package_lifecycle",
        status=WorkUnitStatus.PENDING.value,
        current_stage_idx=commit_idx,
        current_stage_name="commit",
    )
    wu.gate_attestations = {"static_verify": "fp_old"}
    await storage.upsert_work_unit(wu)

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is True
    # Because static_verify had stale fingerprint and sandbox_build had no attestation,
    # the engine rewound and executed both gates before committing.
    assert any("verify" in c for c in validator_calls)
    assert any("build" in c for c in validator_calls)
    assert wt.commit_changes.await_count == 1


def test_verification_validators_contract_and_template_resolution(tmp_path: Path) -> None:
    """PipelineConfig.verification_validators_for('packages') and @domain_verify resolve all 3 validators."""
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML)
    assert cfg.pipeline.verification_validators_for("packages") == [
        "utils pkg verify",
        "utils pkg resolve",
        "build",
    ]
    assert isinstance(cfg.pipeline, PipelineConfig)

    verify_tmpl = cfg.pipeline.templates["verify_and_commit"]
    gate_stage = next(s for s in verify_tmpl.stages if s.kind.value == "gate")
    assert "@domain_verify" in gate_stage.validators

    dummy_engine = WorkUnitPipelineEngine(
        config=cfg,
        storage=AsyncMock(),
        harness=AsyncMock(),
        worktree=AsyncMock(),
        just_tools=AsyncMock(),
        cost_controller=AsyncMock(),
        knowledge=None,
    )
    wu = _make_work_unit("wu_pkg", target="sqlite", template="verify_and_commit")
    resolved = dummy_engine.resolve_validators(gate_stage, wu)
    assert resolved == ["utils pkg verify", "utils pkg resolve", "build"]


# ---------------------------------------------------------------------------
# Pillar 2: Unified WorkUnitScope & Gate Side-Effect Hygiene
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reviewer_pass_git_diff_is_scoped_to_package_target(tmp_path: Path) -> None:
    """Reviewer stage passes git diff scoped strictly to packages/<target>/."""
    diff_calls: list[dict[str, Any]] = []
    reviewer_prompts: list[str] = []

    async def fake_get_git_diff(
        task_id: str,
        *,
        sub_repos: Any = None,
        target: Any = None,
        pathspecs: Any = None,
    ) -> str:
        diff_calls.append({"task_id": task_id, "sub_repos": sub_repos, "target": target, "pathspecs": pathspecs})
        if pathspecs and "curl" in pathspecs:
            return "=== packages ===\n M curl/package.manifest\n+version = \"8.12.0\"\n"
        return (
            "=== packages ===\n"
            " M curl/package.manifest\n"
            " M straylight/package.manifest\n"
        )

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        if ctx["role"] == AgentRole.REVIEWER:
            reviewer_prompts.append(ctx["prompt"])
        return StageTurnResult(response_text="LGTM", usage=TokenUsage())

    async def command_runner(_cmd: Any, _cwd: Path, _env: Any = None) -> tuple[int, str, str]:
        return 0, "ok", ""

    _cfg, storage, wt, _knowledge, _just_tools, engine = await _setup_test_env(
        tmp_path, turn_runner, command_runner
    )
    wt.get_git_diff = fake_get_git_diff
    wt.commit_changes = AsyncMock(return_value="abc123456")

    task = _make_task()
    await storage.upsert_task(task)
    wu = _make_work_unit(
        "wu_curl_diff",
        target="curl",
        template="verify_and_commit",
        status=WorkUnitStatus.PENDING.value,
    )
    await storage.upsert_work_unit(wu)

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is True
    scoped_calls = [c for c in diff_calls if tuple(c.get("pathspecs") or ()) == ("curl",)]
    assert scoped_calls, f"Expected scoped get_git_diff(pathspecs=('curl',)), got: {diff_calls}"
    assert reviewer_prompts
    assert "curl/package.manifest" in reviewer_prompts[0]
    assert "straylight/package.manifest" not in reviewer_prompts[0]


@pytest.mark.asyncio
async def test_gate_cleans_out_of_scope_side_effects_and_keeps_in_scope(tmp_path: Path) -> None:
    """GATE stage auto-cleans newly dirtied out-of-scope files and emits WORKTREE_SIDE_EFFECT_CLEANED."""
    discarded: list[tuple[str, str, list[str]]] = []
    emitted_events: list[tuple[str, dict[str, Any]]] = []
    snapshots = [
        {"packages": {"curl/package.manifest"}},
        {
            "packages": {
                "curl/package.manifest",
                "straylight/package.manifest",
                "straylight/straylight-1.1.0.tar.gz",
            }
        },
    ]

    class FakeWorktree:
        async def ensure_worktree(self, task_id: str, **kwargs: Any) -> Any:
            return type("WT", (), {"root_path": str(tmp_path), "branch_name": "wm/test", "build_root": str(tmp_path / "build")})()

        async def ensure_materialized(self, task_id: str, sub_repos: Any) -> Any:
            return await self.ensure_worktree(task_id)

        async def get_latest_mtime(self, task_id: str, **kwargs: Any) -> float:
            return 0.0

        async def snapshot_dirty_paths(self, task_id: str) -> dict[str, set[str]]:
            return snapshots.pop(0) if snapshots else {"packages": {"curl/package.manifest"}}

        async def discard_paths(
            self, task_id: str, repo: str, paths: list[str]
        ) -> list[str]:
            discarded.append((task_id, repo, list(paths)))
            return list(paths)

        async def get_git_diff(self, task_id: str, **kwargs: Any) -> str:
            return "=== packages ===\n M curl/package.manifest\n"

        async def get_scoped_fingerprint(self, task_id: str, domain: str = "", **kwargs: Any) -> str:
            return "fp_curl"

        async def commit_changes(self, task_id: str, message: str, **kwargs: Any) -> str:
            return "cafe1234"

    async def turn_runner(_ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(response_text="LGTM", usage=TokenUsage())

    async def command_runner(_cmd: Any, _cwd: Path, _env: Any = None) -> tuple[int, str, str]:
        return 0, "ok", ""

    fake_wt = FakeWorktree()
    _cfg, storage, _wt, _knowledge, _just_tools, engine = await _setup_test_env(
        tmp_path, turn_runner, command_runner, worktree=fake_wt
    )
    task = _make_task()
    await storage.upsert_task(task)
    wu = _make_work_unit(
        "wu_curl_side_effect",
        target="curl",
        template="verify_and_commit",
        status=WorkUnitStatus.PENDING.value,
    )
    await storage.upsert_work_unit(wu)

    result = await engine.execute_work_unit(
        task,
        wu,
        event_callback=lambda evt, payload: emitted_events.append((evt, payload)),
    )
    assert result.completed is True
    assert discarded == [
        (
            task.id,
            "packages",
            ["straylight/package.manifest", "straylight/straylight-1.1.0.tar.gz"],
        )
    ]
    cleaned_events = [p for e, p in emitted_events if e == "WORKTREE_SIDE_EFFECT_CLEANED"]
    assert len(cleaned_events) == 1
    assert cleaned_events[0]["paths"] == [
        "straylight/package.manifest",
        "straylight/straylight-1.1.0.tar.gz",
    ]


@pytest.mark.asyncio
async def test_commit_verified_does_not_complete_unrelated_escalated_sibling(tmp_path: Path) -> None:
    """Committing sqlite must never mark unrelated escalated ca-certificates as COMPLETED."""

    async def turn_runner(_ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(response_text="ok", usage=TokenUsage())

    async def command_runner(_cmd: Any, _cwd: Path, _env: Any = None) -> tuple[int, str, str]:
        return 0, "ok", ""

    cfg, storage, wt, _knowledge, just_tools, engine = await _setup_test_env(
        tmp_path, turn_runner, command_runner
    )
    diff_responses = [
        "=== packages ===\n M sqlite/package.manifest\n",
        "",
    ]
    wt.get_git_diff = AsyncMock(side_effect=lambda *a, **kw: diff_responses.pop(0) if diff_responses else "")
    wt.commit_changes = AsyncMock(return_value="beef9999")

    service = SessionRunnerService(
        config=cfg,
        storage=storage,
        harness=engine.harness,
        worktree=wt,
        just_tools=just_tools,
        cost_controller=engine.cost_controller,
        pipeline_engine=engine,
    )
    task = _make_task()
    await storage.upsert_task(task)
    wu_sqlite = _make_work_unit(
        "wu_sqlite",
        target="sqlite",
        status=WorkUnitStatus.ESCALATED.value,
    )
    wu_ca = _make_work_unit(
        "wu_ca",
        target="ca-certificates",
        status=WorkUnitStatus.ESCALATED.value,
    )
    await storage.upsert_work_unit(wu_sqlite)
    await storage.upsert_work_unit(wu_ca)

    on_commit = service._make_commit_verified_callback(task)
    msg = await on_commit(work_unit_id="wu_sqlite", commit_message="chore(sqlite): bump")
    assert "beef999" in msg

    sqlite_after = await storage.get_work_unit("wu_sqlite")
    ca_after = await storage.get_work_unit("wu_ca")
    assert sqlite_after is not None and sqlite_after.status == WorkUnitStatus.COMPLETED.value
    assert ca_after is not None and ca_after.status == WorkUnitStatus.ESCALATED.value


# ---------------------------------------------------------------------------
# Pillar 3: TurnDisposition at Harness Boundary
# ---------------------------------------------------------------------------


def test_classify_stop_reason_maps_interrupted_and_quota() -> None:
    """classify_stop_reason maps CANCELLED -> INTERRUPTED and QUOTA_EXHAUSTED -> RESOURCE_PAUSED."""
    assert classify_stop_reason("CANCELLED") == TurnDisposition.INTERRUPTED
    assert classify_stop_reason("StopReason.CANCELLED") == TurnDisposition.INTERRUPTED
    assert classify_stop_reason("QUOTA_EXHAUSTED") == TurnDisposition.RESOURCE_PAUSED
    assert classify_stop_reason("StopReason.QUOTA_EXHAUSTED") == TurnDisposition.RESOURCE_PAUSED
    assert classify_stop_reason("MAX_MODEL_CALLS_EXCEEDED") == TurnDisposition.LIMIT_EXCEEDED
    assert classify_stop_reason("END_TURN") == TurnDisposition.COMPLETED


@pytest.mark.asyncio
async def test_pipeline_pauses_on_cancelled_turn_never_escalates(tmp_path: Path) -> None:
    """CANCELLED / TurnDisposition.INTERRUPTED transitions WorkUnit to PAUSED (operator)."""

    async def turn_runner(_ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(
            response_text="interrupted",
            usage=TokenUsage(),
            stop_reason="CANCELLED",
        )

    async def command_runner(_cmd: Any, _cwd: Path, _env: Any = None) -> tuple[int, str, str]:
        return 0, "ok", ""

    _cfg, storage, _wt, _knowledge, _just_tools, engine = await _setup_test_env(
        tmp_path, turn_runner, command_runner
    )
    task = _make_task()
    await storage.upsert_task(task)
    wu = _make_work_unit("wu_cancel", target="curl", template="tdd_coding")
    await storage.upsert_work_unit(wu)

    result = await engine.execute_work_unit(task, wu)
    stored = await storage.get_work_unit(wu.id)
    assert stored is not None
    assert stored.status == WorkUnitStatus.PAUSED.value
    assert stored.pause_reason == "operator"
    assert stored.status != WorkUnitStatus.ESCALATED.value
    assert result.completed is False


@pytest.mark.asyncio
async def test_pipeline_pauses_on_quota_exhausted_turn(tmp_path: Path) -> None:
    """QUOTA_EXHAUSTED / TurnDisposition.RESOURCE_PAUSED transitions WorkUnit to PAUSED (quota)."""

    async def turn_runner(_ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(
            response_text="quota hit",
            usage=TokenUsage(),
            stop_reason="QUOTA_EXHAUSTED",
        )

    async def command_runner(_cmd: Any, _cwd: Path, _env: Any = None) -> tuple[int, str, str]:
        return 0, "ok", ""

    _cfg, storage, _wt, _knowledge, _just_tools, engine = await _setup_test_env(
        tmp_path, turn_runner, command_runner
    )
    task = _make_task()
    await storage.upsert_task(task)
    wu = _make_work_unit("wu_quota", target="curl", template="tdd_coding")
    await storage.upsert_work_unit(wu)

    result = await engine.execute_work_unit(task, wu)
    stored = await storage.get_work_unit(wu.id)
    assert stored is not None
    assert stored.status == WorkUnitStatus.PAUSED.value
    assert stored.pause_reason == "quota"
    assert result.completed is False


# ---------------------------------------------------------------------------
# Pillar 4: Typed Blockers & Tokenized Command Policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git checkout -- straylight/package.manifest",
        "git status packages/straylight",
        "ls packages/fstools",
        "cat tests/test_pytest_helper.py",
    ],
)
def test_command_policy_allows_safe_path_mentions(command: str) -> None:
    """Tokenized policy allows safe commands whose arguments merely mention blocked tokens."""
    assert should_block_raw_command({"CommandLine": command}) is False


@pytest.mark.parametrize(
    "command",
    [
        "straylight build",
        "cargo test",
        "pytest tests/",
        "docker build .",
        "echo ok && pytest",
    ],
)
def test_command_policy_blocks_raw_build_and_test_binaries(command: str) -> None:
    """Tokenized policy blocks raw build/test/container binaries even in chained commands."""
    assert should_block_raw_command({"CommandLine": command}) is True


def test_build_guidance_question_dirty_worktree_only_options() -> None:
    """DIRTY_WORKTREE-only typed blockers offer discard/commit options instead of skipping WorkUnits."""
    q_text, questions = build_guidance_question(
        ["Repository 'packages' has uncommitted changes: straylight/package.manifest"],
        typed_blockers=[
            SessionBlocker(
                kind=BlockerKind.DIRTY_WORKTREE,
                message="Repository 'packages' has uncommitted changes: straylight/package.manifest",
                repo="packages",
                paths=("straylight/package.manifest",),
            )
        ],
    )
    assert "uncommitted" in q_text
    option_texts = [opt["text"] for opt in questions[0]["options"]]
    assert "Discard unrelated uncommitted files and finalize" in option_texts
    assert "Skip blocked WorkUnit(s) and finalize" not in option_texts


@pytest.mark.asyncio
async def test_discard_worktree_paths_callback_guards_active_work_units(tmp_path: Path) -> None:
    """_make_discard_worktree_paths_callback cleans out-of-scope files and refuses active overlaps."""

    async def turn_runner(_ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(response_text="ok", usage=TokenUsage())

    async def command_runner(_cmd: Any, _cwd: Path, _env: Any = None) -> tuple[int, str, str]:
        return 0, "ok", ""

    cfg, storage, wt, _knowledge, just_tools, engine = await _setup_test_env(
        tmp_path, turn_runner, command_runner
    )
    wt.discard_paths = AsyncMock(return_value=["straylight/package.manifest"])
    events: list[tuple[str, dict[str, Any]]] = []

    service = SessionRunnerService(
        config=cfg,
        storage=storage,
        harness=engine.harness,
        worktree=wt,
        just_tools=just_tools,
        cost_controller=engine.cost_controller,
        pipeline_engine=engine,
    )
    task = _make_task()
    await storage.upsert_task(task)
    await storage.upsert_work_unit(
        _make_work_unit(
            "wu_active_curl",
            target="curl",
            status=WorkUnitStatus.ESCALATED.value,
        )
    )

    on_discard = service._make_discard_worktree_paths_callback(
        task,
        event_callback=lambda evt, payload: events.append((evt, payload)),
    )

    # Overlapping path with active/escalated curl WorkUnit must be refused.
    refused = await on_discard(
        repo="packages",
        paths=["curl/package.manifest"],
        reason="accidental",
    )
    assert "Refused" in refused
    assert "wu_active_curl" in refused
    wt.discard_paths.assert_not_awaited()

    # Out-of-scope path must be cleaned and emit WORKTREE_PATHS_DISCARDED.
    cleaned_msg = await on_discard(
        repo="packages",
        paths=["straylight/package.manifest"],
        reason="side effect from build",
    )
    assert "Discarded 1 path(s)" in cleaned_msg
    wt.discard_paths.assert_awaited_once_with(
        task.id, "packages", ["straylight/package.manifest"]
    )
    assert any(evt == "WORKTREE_PATHS_DISCARDED" for evt, _ in events)
