"""Unit tests for WorkUnitPipelineEngine across all pluggable pipeline templates."""

from pathlib import Path

import pytest

from app.adapters.outbound.antigravity_harness import AntigravityHarnessAdapter
from app.adapters.outbound.pricing_catalog import PricingCatalogAdapter
from app.adapters.outbound.rig_synthesizer import JustToolSynthesizer
from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.adapters.outbound.worktree_manager import WorktreeManagerAdapter
from app.application.cost_service import CostController
from app.application.knowledge_service import KnowledgeService
from app.application.pipeline import WorkUnitPipelineEngine
from app.application.ports import StageTurnResult
from app.bootstrap.config import load_config
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, Task, TaskStatus, WorkUnit


async def _setup_engine(tmp_path: Path, turn_runner, command_runner):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    (tmp_path / "straylight").mkdir(parents=True, exist_ok=True)
    (tmp_path / "packages" / "zlib").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)

    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=cfg.workspace.db_path)
    await storage.initialize()

    pricing = PricingCatalogAdapter(config=cfg, storage=storage)
    cost = CostController(config=cfg, storage=storage, pricing_catalog=pricing)
    knowledge = KnowledgeService(config=cfg, storage=storage)
    worktree = WorktreeManagerAdapter(config=cfg)

    fake_dump = {
        "recipes": {},
        "modules": {
            "pkg": {
                "recipes": {
                    "verify": {"name": "verify", "parameters": [{"name": "pkg_name"}], "doc": "verify"},
                    "resolve": {"name": "resolve", "parameters": [{"name": "pkg_name"}], "doc": "resolve"},
                    "build": {"name": "build", "parameters": [{"name": "pkg_name"}], "doc": "build"},
                    "logs": {"name": "logs", "parameters": [{"name": "pkg_name"}], "doc": "logs"},
                }
            },
            "straylight": {
                "recipes": {
                    "test": {"name": "test", "parameters": [], "doc": "test"},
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
        worktree=worktree,
        dump_provider=lambda _: fake_dump,
        command_runner=command_runner,
    )
    harness = AntigravityHarnessAdapter(config=cfg, turn_runner=turn_runner)

    engine = WorkUnitPipelineEngine(
        config=cfg,
        storage=storage,
        harness=harness,
        worktree=worktree,
        just_tools=just_tools,
        cost_controller=cost,
        knowledge=knowledge,
    )
    return cfg, storage, worktree, knowledge, engine


@pytest.mark.asyncio
async def test_tdd_coding_pipeline_skips_revalidation_when_reviewer_lgtm(tmp_path: Path):
    executed_validators: list[str] = []
    roles_seen: list[AgentRole] = []

    async def turn_runner(ctx: dict) -> StageTurnResult:
        roles_seen.append(ctx["role"])
        prompt = ctx["prompt"]
        # Reviewer runs read-only and makes 0 edits -> approve and commit
        if ctx["role"] == AgentRole.REVIEWER:
            assert ctx["read_only"] is True
            return StageTurnResult(
                response_text="LGTM",
                usage=TokenUsage(prompt_tokens=100, candidate_tokens=20, total_tokens=120),
                files_modified=False,
            )
        # Coder modifies file in worktree
        wt_file = Path(ctx["worktree_path"]) / "straylight" / "lib.rs"
        wt_file.parent.mkdir(parents=True, exist_ok=True)
        wt_file.write_text(f"// {prompt[:20]}\n", encoding="utf-8")
        return StageTurnResult(
            response_text="Updated files",
            usage=TokenUsage(prompt_tokens=200, candidate_tokens=50, total_tokens=250),
            files_modified=True,
        )

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        executed_validators.append(" ".join(cmd))
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_tdd", title="Add flag", prompt="Implement flag", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_1",
        task_id=task.id,
        title="Add flag",
        domain="straylight",
        target="straylight",
        pipeline_template="tdd_coding",
        complexity="complex",
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is True
    assert result.escalated_to_tech_lead is False
    assert len(executed_validators) == 1
    assert "straylight" in executed_validators[0] and "test" in executed_validators[0]
    assert roles_seen == [
        AgentRole.SENIOR_CODER,
        AgentRole.SENIOR_CODER,
        AgentRole.REVIEWER,
    ]
    assert "review" in result.stage_history


@pytest.mark.asyncio
async def test_package_lifecycle_troubleshoot_loop_and_knowledge_capture(tmp_path: Path):
    build_calls = 0
    roles_seen: list[AgentRole] = []

    async def turn_runner(ctx: dict) -> StageTurnResult:
        roles_seen.append(ctx["role"])
        if ctx["role"] == AgentRole.REVIEWER:
            return StageTurnResult(
                response_text="LGTM",
                usage=TokenUsage(prompt_tokens=150, candidate_tokens=30, total_tokens=180),
                files_modified=False,
            )
        wt_pkg = Path(ctx["worktree_path"]) / "packages" / "zlib" / "package.manifest"
        wt_pkg.parent.mkdir(parents=True, exist_ok=True)
        wt_pkg.write_text("[package]\nname='zlib'\n", encoding="utf-8")
        if "troubleshoot_build" in ctx["prompt"]:
            assert ctx["role"] == AgentRole.TROUBLESHOOTER
            assert "undefined reference to foo" in ctx["prompt"]
            assert "Extracted Package Build Logs (zlib):" in ctx["prompt"]
            assert "error: musl missing header <sys/cdefs.h>" in ctx["prompt"]
            return StageTurnResult(
                response_text="Added -lfoo to LDFLAGS",
                usage=TokenUsage(prompt_tokens=300, candidate_tokens=80, total_tokens=380),
                files_modified=True,
            )
        return StageTurnResult(
            response_text="Updated manifest",
            usage=TokenUsage(prompt_tokens=150, candidate_tokens=30, total_tokens=180),
            files_modified=True,
        )

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        nonlocal build_calls
        if "pkg" in cmd and "build" in cmd:
            build_calls += 1
            if build_calls == 1:
                return 1, "", "ld: undefined reference to foo"
        if "pkg" in cmd and "logs" in cmd:
            return 0, "error: musl missing header <sys/cdefs.h>", ""
        return 0, "ok", ""

    _, storage, _, knowledge, engine = await _setup_engine(
        tmp_path, turn_runner, cmd_runner
    )
    task = Task(id="t_pkg", title="Fix zlib", prompt="Fix zlib build", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_pkg",
        task_id=task.id,
        title="Fix zlib",
        domain="packages",
        target="zlib",
        pipeline_template="package_lifecycle",
        complexity="simple",
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is True
    assert "troubleshoot_build" in result.stage_history
    assert AgentRole.TROUBLESHOOTER in roles_seen
    assert build_calls == 2

    notes = await knowledge.search("zlib", domain="packages")
    assert len(notes) >= 1


@pytest.mark.asyncio
async def test_investigation_audit_and_standard_change_and_escalation(tmp_path: Path):
    async def turn_runner(ctx: dict) -> StageTurnResult:
        if ctx["read_only"]:
            return StageTurnResult(
                response_text="Audit complete: 0 CVEs",
                usage=TokenUsage(prompt_tokens=100, candidate_tokens=40, total_tokens=140),
                files_modified=False,
            )
        return StageTurnResult(
            response_text="No edits made",
            usage=TokenUsage(prompt_tokens=50, candidate_tokens=10, total_tokens=60),
            files_modified=False,
        )

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)

    # 1. Read-only investigation_audit completes without file edits or commits
    audit_task = Task(id="t_audit", title="Audit", prompt="Audit packages", status=TaskStatus.RUNNING)
    await storage.upsert_task(audit_task)
    audit_wu = WorkUnit(
        id="wu_audit",
        task_id=audit_task.id,
        title="Audit",
        domain="packages",
        target="all",
        pipeline_template="investigation_audit",
    )
    audit_res = await engine.execute_work_unit(audit_task, audit_wu)
    assert audit_res.completed is True
    assert audit_res.stage_history == ["research", "synthesize"]

    # 2. standard_change on docs resolves coder stage to doc_writer and escalates if no edits made
    roles_seen: list[AgentRole] = []
    orig_runner = turn_runner

    async def tracking_runner(ctx: dict) -> StageTurnResult:
        roles_seen.append(ctx["role"])
        return await orig_runner(ctx)

    harness_orig = engine.harness
    engine.harness = AntigravityHarnessAdapter(
        config=engine.config, turn_runner=tracking_runner
    )
    std_task = Task(id="t_std", title="Docs", prompt="Update docs", status=TaskStatus.RUNNING)
    await storage.upsert_task(std_task)
    std_wu = WorkUnit(
        id="wu_std",
        task_id=std_task.id,
        title="Docs",
        domain="docs",
        target="guide",
        pipeline_template="standard_change",
    )
    std_res = await engine.execute_work_unit(std_task, std_wu)
    engine.harness = harness_orig
    assert AgentRole.DOC_WRITER in roles_seen
    assert std_res.completed is False
    assert std_res.escalated_to_tech_lead is True


@pytest.mark.asyncio
async def test_hybrid_skill_binding_and_stage_prompt_injection(tmp_path: Path):
    prompts_seen: list[str] = []

    async def turn_runner(ctx: dict) -> StageTurnResult:
        prompts_seen.append(ctx["prompt"])
        if ctx["role"] == AgentRole.REVIEWER:
            return StageTurnResult(
                response_text="LGTM",
                usage=TokenUsage(prompt_tokens=80, candidate_tokens=10, total_tokens=90),
                files_modified=False,
            )
        wt_pkg = Path(ctx["worktree_path"]) / "packages" / "zlib" / "package.manifest"
        wt_pkg.parent.mkdir(parents=True, exist_ok=True)
        wt_pkg.write_text("[package]\nname='zlib'\nversion='1.3.1'\n", encoding="utf-8")
        return StageTurnResult(
            response_text="Upgraded zlib to 1.3.1",
            usage=TokenUsage(prompt_tokens=120, candidate_tokens=20, total_tokens=140),
            files_modified=True,
        )

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_upg", title="Upgrade zlib", prompt="Bump zlib", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_upg",
        task_id=task.id,
        title="Upgrade zlib",
        domain="packages",
        target="zlib",
        skills=["packages-upgrade"],
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is True
    assert wu.domain == "packages"
    assert wu.pipeline_template == "package_lifecycle"
    assert prompts_seen
    assert "### Skill: packages-upgrade" in prompts_seen[0]
    assert "rig_utils_pkg_checksum" in prompts_seen[0]

    reloaded = await storage.get_work_unit("wu_upg")
    assert reloaded is not None
    assert reloaded.skills == ["packages-upgrade"]


@pytest.mark.asyncio
async def test_stop_gate_caps_continuations_when_no_files_modified(tmp_path: Path):
    gate_decisions: list[tuple[bool, str]] = []

    async def fake_turn_runner(ctx):
        stop_gate = ctx["stop_gate"]
        assert stop_gate is not None
        gate_decisions.append(await stop_gate("asking a question", 0))
        gate_decisions.append(await stop_gate("still no edits", 1))
        return StageTurnResult(
            response_text="still no edits",
            usage=TokenUsage(prompt_tokens=50, candidate_tokens=10, total_tokens=60),
            files_modified=False,
        )

    async def fake_cmd(cmd, cwd):
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, fake_turn_runner, fake_cmd)
    task = Task(
        id="task_stop_cap",
        title="Stop cap",
        prompt="Package zlib",
        status=TaskStatus.RUNNING,
    )
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_stop_cap",
        task_id="task_stop_cap",
        title="Package zlib",
        domain="packages",
        pipeline_template="package_lifecycle",
        target="zlib",
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is False
    assert result.escalated_to_tech_lead is True
    assert gate_decisions[0][0] is False
    assert "escalate_to_orchestrator" in gate_decisions[0][1]
    assert gate_decisions[1] == (True, "")


@pytest.mark.asyncio
async def test_stage_agent_escalate_to_orchestrator_tool_bypasses_stop_gate(tmp_path: Path):
    gate_decision: list[tuple[bool, str]] = []

    async def fake_turn_runner(ctx):
        escalate_tool = next(
            t for t in ctx["tools"] if getattr(t, "__name__", "") == "escalate_to_orchestrator"
        )
        await escalate_tool(
            brief="Missing upstream tarball URL: Which mirror should zlib 1.3.1 use?",
            domain="packages",
            target="zlib",
        )
        stop_gate = ctx["stop_gate"]
        assert stop_gate is not None
        gate_decision.append(await stop_gate("Escalated.", 0))
        return StageTurnResult(
            response_text="Escalated.",
            usage=TokenUsage(prompt_tokens=50, candidate_tokens=10, total_tokens=60),
            files_modified=False,
        )

    async def fake_cmd(cmd, cwd):
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, fake_turn_runner, fake_cmd)
    task = Task(
        id="task_esc",
        title="Escalate",
        prompt="Package zlib",
        status=TaskStatus.RUNNING,
    )
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_esc",
        task_id="task_esc",
        title="Package zlib",
        domain="packages",
        pipeline_template="package_lifecycle",
        target="zlib",
    )

    result = await engine.execute_work_unit(task, wu)
    assert gate_decision == [(True, "")]
    assert result.completed is False
    assert result.escalated_to_tech_lead is True
    assert "Missing upstream tarball URL" in result.escalation_reason
    assert "Which mirror should zlib 1.3.1 use?" in result.escalation_reason
    assert wu.status == "ESCALATED"


@pytest.mark.asyncio
async def test_happy_path_commit_skips_junk_memory_and_preserves_coder_summary(tmp_path: Path):
    async def turn_runner(ctx: dict) -> StageTurnResult:
        if ctx["role"] == AgentRole.REVIEWER:
            return StageTurnResult(
                response_text="LGTM",
                usage=TokenUsage(prompt_tokens=20, candidate_tokens=5, total_tokens=25),
                files_modified=False,
            )
        wt_pkg = Path(ctx["worktree_path"]) / "packages" / "elfutils" / "package.manifest"
        wt_pkg.parent.mkdir(parents=True, exist_ok=True)
        wt_pkg.write_text("[package]\nname='elfutils'\n", encoding="utf-8")
        return StageTurnResult(
            response_text="Updated elfutils to 0.193.",
            usage=TokenUsage(prompt_tokens=50, candidate_tokens=15, total_tokens=65),
            files_modified=True,
        )

    async def cmd_runner(_cmd: list[str], _cwd: Path, _env: dict) -> tuple[int, str, str]:
        return 0, "ok", ""

    _, storage, _, knowledge, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_clean", title="Upgrade elfutils", prompt="Bump elfutils", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_clean_pkg",
        task_id=task.id,
        title="packages: elfutils",
        domain="packages",
        target="elfutils",
        pipeline_template="package_lifecycle",
        complexity="simple",
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is True
    assert wu.summary == "Updated elfutils to 0.193."
    assert await knowledge.search("elfutils", domain="packages") == []


@pytest.mark.asyncio
async def test_failed_gate_recovery_captures_real_error_and_fix_summary(tmp_path: Path):
    build_calls = 0

    async def turn_runner(ctx: dict) -> StageTurnResult:
        if ctx["role"] == AgentRole.REVIEWER:
            return StageTurnResult(
                response_text="LGTM",
                usage=TokenUsage(prompt_tokens=20, candidate_tokens=5, total_tokens=25),
                files_modified=False,
            )
        wt_pkg = Path(ctx["worktree_path"]) / "packages" / "elfutils" / "package.manifest"
        wt_pkg.parent.mkdir(parents=True, exist_ok=True)
        wt_pkg.write_text("[package]\nname='elfutils'\n", encoding="utf-8")
        if ctx["role"] == AgentRole.TROUBLESHOOTER:
            return StageTurnResult(
                response_text="Added argp-standalone to build.dependencies for musl.",
                usage=TokenUsage(prompt_tokens=40, candidate_tokens=15, total_tokens=55),
                files_modified=True,
            )
        return StageTurnResult(
            response_text="Bumped elfutils.",
            usage=TokenUsage(prompt_tokens=30, candidate_tokens=10, total_tokens=40),
            files_modified=True,
        )

    async def cmd_runner(cmd: list[str], _cwd: Path, _env: dict) -> tuple[int, str, str]:
        nonlocal build_calls
        if "pkg" in cmd and "build" in cmd:
            build_calls += 1
            if build_calls == 1:
                return 1, "", "error: missing argp.h on musl"
        return 0, "ok", ""

    _, storage, _, knowledge, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_rec", title="Fix elfutils", prompt="Fix elfutils", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_rec_pkg",
        task_id=task.id,
        title="packages: elfutils",
        domain="packages",
        target="elfutils",
        pipeline_template="package_lifecycle",
        complexity="simple",
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is True
    notes = await knowledge.search("argp.h", domain="packages")
    assert len(notes) == 1
    assert "missing argp.h on musl" in notes[0].issue
    assert "argp-standalone" in notes[0].resolution
    assert notes[0].resolution != "LGTM"


@pytest.mark.asyncio
async def test_coordinator_and_tech_lead_receive_search_memory_tool(tmp_path: Path):
    from app.bootstrap.container import build_container

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    seen_tools: dict[AgentRole, set[str]] = {}

    async def _turn_runner(ctx: dict) -> StageTurnResult:
        role = ctx["role"]
        seen_tools[role] = {getattr(t, "__name__", str(t)) for t in ctx["tools"]}
        return StageTurnResult(
            response_text="Done",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
        )

    container = build_container(
        config=cfg,
        turn_runner=_turn_runner,
        dump_provider=lambda _w: {"recipes": {}},
        feed_fetcher=lambda _u: {},
    )
    await container.initialize(sync_pricing=False)
    await container.session_runner.execute_prompt("Check elfutils", use_worktree=False)

    assert "search_memory" in seen_tools[AgentRole.ORCHESTRATOR]


@pytest.mark.asyncio
async def test_reviewer_rejection_loops_back_to_original_agent_with_comments(tmp_path: Path):
    executed_validators: list[str] = []
    roles_seen: list[AgentRole] = []
    implement_prompts: list[str] = []
    events_seen: list[str] = []
    review_calls = 0

    async def turn_runner(ctx: dict) -> StageTurnResult:
        nonlocal review_calls
        roles_seen.append(ctx["role"])
        if ctx["role"] == AgentRole.REVIEWER:
            assert ctx["read_only"] is True
            review_calls += 1
            if review_calls == 1:
                return StageTurnResult(
                    response_text="Needs cleanup",
                    usage=TokenUsage(prompt_tokens=80, candidate_tokens=25, total_tokens=105),
                    files_modified=False,
                    structured_output={
                        "approved": False,
                        "summary": "Needs cleanup",
                        "issues": [
                            "Avoid unwrap() in lib.rs",
                            "Add doc comment",
                        ],
                    },
                )
            return StageTurnResult(
                response_text="LGTM",
                usage=TokenUsage(prompt_tokens=80, candidate_tokens=10, total_tokens=90),
                files_modified=False,
                structured_output={
                    "approved": True,
                    "summary": "LGTM",
                    "issues": [],
                },
            )

        if "Pipeline Stage: implement" in ctx["prompt"]:
            implement_prompts.append(ctx["prompt"])
        wt_file = Path(ctx["worktree_path"]) / "straylight" / "lib.rs"
        wt_file.parent.mkdir(parents=True, exist_ok=True)
        wt_file.write_text(f"// pass {len(roles_seen)}\n", encoding="utf-8")
        return StageTurnResult(
            response_text=f"Implemented pass {len(implement_prompts)}",
            usage=TokenUsage(prompt_tokens=150, candidate_tokens=40, total_tokens=190),
            files_modified=True,
        )

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        executed_validators.append(" ".join(cmd))
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_rev_loop", title="Add flag", prompt="Implement flag", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_rev_loop",
        task_id=task.id,
        title="Add flag",
        domain="straylight",
        target="straylight",
        pipeline_template="tdd_coding",
        complexity="complex",
    )

    result = await engine.execute_work_unit(
        task,
        wu,
        event_callback=lambda ev, _payload: events_seen.append(ev),
    )
    assert result.completed is True
    assert result.escalated_to_tech_lead is False
    assert roles_seen == [
        AgentRole.SENIOR_CODER,
        AgentRole.SENIOR_CODER,
        AgentRole.REVIEWER,
        AgentRole.SENIOR_CODER,
        AgentRole.REVIEWER,
    ]
    assert len(executed_validators) == 2
    assert len(implement_prompts) == 2
    assert "Reviewer Comments to Address:" not in implement_prompts[0]
    assert "Reviewer Comments to Address:" in implement_prompts[1]
    assert "Avoid unwrap() in lib.rs" in implement_prompts[1]
    assert "Add doc comment" in implement_prompts[1]
    assert "REVIEW_CHANGES_REQUESTED" in events_seen
    assert "REVIEW_APPROVED" in events_seen
    assert wu.summary == "Implemented pass 2"


@pytest.mark.asyncio
async def test_reviewer_rejection_escalates_after_max_retries(tmp_path: Path):
    async def turn_runner(ctx: dict) -> StageTurnResult:
        if ctx["role"] == AgentRole.REVIEWER:
            assert ctx["read_only"] is True
            return StageTurnResult(
                response_text="Still broken",
                usage=TokenUsage(prompt_tokens=60, candidate_tokens=20, total_tokens=80),
                files_modified=False,
                structured_output={
                    "approved": False,
                    "summary": "Still broken",
                    "issues": ["Missing error handling in parser"],
                },
            )
        wt_file = Path(ctx["worktree_path"]) / "straylight" / "lib.rs"
        wt_file.parent.mkdir(parents=True, exist_ok=True)
        wt_file.write_text("// updated\n", encoding="utf-8")
        return StageTurnResult(
            response_text="Updated files",
            usage=TokenUsage(prompt_tokens=100, candidate_tokens=25, total_tokens=125),
            files_modified=True,
        )

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_rev_esc", title="Parser fix", prompt="Fix parser", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_rev_esc",
        task_id=task.id,
        title="Parser fix",
        domain="straylight",
        target="straylight",
        pipeline_template="tdd_coding",
        complexity="complex",
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is False
    assert result.escalated_to_tech_lead is True
    assert "Missing error handling in parser" in result.escalation_reason


@pytest.mark.asyncio
async def test_review_fix_pass_requires_fresh_edits(tmp_path: Path):
    implement_stop_gate_decisions: list[tuple[bool, str]] = []
    review_calls = 0

    async def turn_runner(ctx: dict) -> StageTurnResult:
        nonlocal review_calls
        if ctx["role"] == AgentRole.REVIEWER:
            review_calls += 1
            if review_calls == 1:
                return StageTurnResult(
                    response_text="Fix style",
                    usage=TokenUsage(prompt_tokens=40, candidate_tokens=10, total_tokens=50),
                    files_modified=False,
                    structured_output={
                        "approved": False,
                        "summary": "Fix style",
                        "issues": ["Rename variable x"],
                    },
                )
            return StageTurnResult(
                response_text="LGTM",
                usage=TokenUsage(prompt_tokens=40, candidate_tokens=10, total_tokens=50),
                files_modified=False,
                structured_output={"approved": True, "summary": "LGTM", "issues": []},
            )

        if "Reviewer Comments to Address:" in ctx["prompt"]:
            # Even with pre-existing dirty files in worktree, stop_gate must reject a no-op turn
            stop_gate = ctx["stop_gate"]
            assert stop_gate is not None
            implement_stop_gate_decisions.append(await stop_gate("No changes made", 0))
            return StageTurnResult(
                response_text="No changes made",
                usage=TokenUsage(prompt_tokens=40, candidate_tokens=10, total_tokens=50),
                files_modified=False,
            )

        wt_file = Path(ctx["worktree_path"]) / "straylight" / "lib.rs"
        wt_file.parent.mkdir(parents=True, exist_ok=True)
        wt_file.write_text("pub fn ok() {}\n", encoding="utf-8")
        return StageTurnResult(
            response_text="Initial implementation",
            usage=TokenUsage(prompt_tokens=80, candidate_tokens=20, total_tokens=100),
            files_modified=True,
        )

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_fresh", title="Style fix", prompt="Implement", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_fresh",
        task_id=task.id,
        title="Style fix",
        domain="straylight",
        target="straylight",
        pipeline_template="standard_change",
    )

    result = await engine.execute_work_unit(task, wu)
    assert implement_stop_gate_decisions
    assert implement_stop_gate_decisions[0][0] is False
    assert "requires creating or editing files" in implement_stop_gate_decisions[0][1]
    assert result.completed is False
    assert result.escalated_to_tech_lead is True


@pytest.mark.asyncio
async def test_troubleshoot_build_halt_retries_in_place_and_never_skips_to_review(
    tmp_path: Path,
):
    """A run_only_on_failure stage halting with MAX_MODEL_CALLS_EXCEEDED must retry in place, never skip to review."""
    troubleshoot_calls = 0

    async def turn_runner(ctx: dict) -> StageTurnResult:
        nonlocal troubleshoot_calls
        role = ctx["role"]
        usage = TokenUsage(prompt_tokens=40, candidate_tokens=10, total_tokens=50)
        if role == AgentRole.TROUBLESHOOTER:
            troubleshoot_calls += 1
            return StageTurnResult(
                response_text="Still debugging OOM",
                usage=usage,
                files_modified=True,
                stop_reason="MAX_MODEL_CALLS_EXCEEDED",
            )
        if role == AgentRole.REVIEWER:
            raise AssertionError("compliance_review must not run after a halted troubleshoot_build")
        wt_file = Path(ctx["worktree_path"]) / "packages" / "mise" / "package.manifest"
        wt_file.parent.mkdir(parents=True, exist_ok=True)
        wt_file.write_text('[package]\nname = "mise"\n', encoding="utf-8")
        return StageTurnResult(response_text="Scaffolded", usage=usage, files_modified=True)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        if "build" in cmd:
            return 1, "", "SIGKILL OOM"
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_ts_halt", title="Create mise", prompt="Create mise", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_ts_halt",
        task_id=task.id,
        title="packages: mise",
        domain="packages",
        target="mise",
        pipeline_template="package_lifecycle",
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is False
    assert result.escalated_to_tech_lead is True
    assert "compliance_review" not in result.stage_history
    assert troubleshoot_calls == 3
    assert "MAX_MODEL_CALLS_EXCEEDED" in result.escalation_reason


@pytest.mark.asyncio
async def test_troubleshoot_build_explicit_escalation_before_halt_escalates_immediately(
    tmp_path: Path,
):
    """If troubleshoot_build calls escalate_to_orchestrator and also hits MAX_MODEL_CALLS_EXCEEDED, escalate immediately."""
    troubleshoot_calls = 0

    async def turn_runner(ctx: dict) -> StageTurnResult:
        nonlocal troubleshoot_calls
        role = ctx["role"]
        usage = TokenUsage(prompt_tokens=40, candidate_tokens=10, total_tokens=50)
        if role == AgentRole.TROUBLESHOOTER:
            troubleshoot_calls += 1
            tools = {getattr(t, "__name__", ""): t for t in ctx.get("tools", ())}
            await tools["escalate_to_orchestrator"](brief="OOM SIGKILL compiling mise lib")
            return StageTurnResult(
                response_text="Escalated",
                usage=usage,
                files_modified=True,
                stop_reason="MAX_MODEL_CALLS_EXCEEDED",
            )
        wt_file = Path(ctx["worktree_path"]) / "packages" / "mise" / "package.manifest"
        wt_file.parent.mkdir(parents=True, exist_ok=True)
        wt_file.write_text('[package]\nname = "mise"\n', encoding="utf-8")
        return StageTurnResult(response_text="Scaffolded", usage=usage, files_modified=True)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict) -> tuple[int, str, str]:
        if "build" in cmd:
            return 1, "", "SIGKILL OOM"
        return 0, "ok", ""

    _, storage, _, _, engine = await _setup_engine(tmp_path, turn_runner, cmd_runner)
    task = Task(id="t_ts_esc", title="Create mise", prompt="Create mise", status=TaskStatus.RUNNING)
    await storage.upsert_task(task)
    wu = WorkUnit(
        id="wu_ts_esc",
        task_id=task.id,
        title="packages: mise",
        domain="packages",
        target="mise",
        pipeline_template="package_lifecycle",
    )

    result = await engine.execute_work_unit(task, wu)
    assert result.completed is False
    assert result.escalated_to_tech_lead is True
    assert troubleshoot_calls == 1
    assert "compliance_review" not in result.stage_history
    assert "OOM SIGKILL compiling mise lib" in result.escalation_reason


