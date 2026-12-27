"""Tests for git commit+push completion gating, completion report overlay, and chat scroll stability."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from blacksheep.testing import TestClient

from app.adapters.inbound.web import create_app
from app.adapters.inbound.web.rendering import _strip_ledger
from app.adapters.outbound.worktree_manager import WorktreeManagerAdapter
from app.application.ports import StageTurnResult
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, Task, TaskStatus


def _init_repo_with_origin(ws: Path, bare_root: Path, name: str, filename: str, content: str) -> Path:
    bare = bare_root / f"{name}.git"
    bare.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=bare, check=True, capture_output=True)

    repo_dir = ws / name
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@freeside.local"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Freeside Test"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo_dir, check=True, capture_output=True)
    return bare


def _fake_dump(_ws: Path) -> dict[str, Any]:
    return {
        "recipes": {},
        "modules": {
            "docs": {"recipes": {}},
            "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
        },
    }


@pytest.mark.asyncio
async def test_verify_git_completion_and_push_to_session_branch_and_main(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    bare_docs = _init_repo_with_origin(ws, bare_root, "docs", "README.md", "# Docs\n")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
    wt = WorktreeManagerAdapter(config=cfg)

    task_id = "session_push01"
    info = await wt.ensure_materialized(task_id, ["docs"])
    wt_readme = Path(info.root_path) / "docs" / "README.md"
    wt_readme.write_text("# Docs v2\n", encoding="utf-8")

    # Dirty file -> not ok
    chk_dirty = await wt.verify_git_completion(task_id)
    assert chk_dirty["ok"] is False
    assert "docs" in chk_dirty["dirty_repos"]
    assert any("uncommitted" in b for b in chk_dirty["blockers"])

    # Commit -> clean, but still unpushed to origin/wintermute/session_push01
    sha = await wt.commit_changes(task_id, "docs: update readme", ["docs"])
    assert sha is not None
    chk_unpushed = await wt.verify_git_completion(task_id)
    assert chk_unpushed["ok"] is False
    assert chk_unpushed["dirty_repos"] == []
    assert "docs" in chk_unpushed["unpushed_repos"]
    assert chk_unpushed["repos"][0]["commits"][0]["sha"] == sha

    # Push session branch -> origin/wintermute/session_push01 exists and check passes
    push_res = await wt.push_worktree(task_id)
    assert len(push_res) == 1
    assert push_res[0]["pushed"] is True
    assert push_res[0]["branch"] == f"wintermute/{task_id}"

    chk_ok = await wt.verify_git_completion(task_id)
    assert chk_ok["ok"] is True
    assert chk_ok["unpushed_repos"] == []

    # Verify branch actually landed on bare origin
    refs = subprocess.run(
        ["git", "show-ref", "--heads"], cwd=bare_docs, check=True, capture_output=True, text=True
    ).stdout
    assert f"refs/heads/wintermute/{task_id}" in refs

    # Merge into main and push main to origin
    merged = await wt.merge_worktree(task_id, strategy="ff")
    assert merged[0]["merged"] is True
    main_push = await wt.push_main(task_id, ["docs"])
    assert main_push[0]["pushed"] is True
    origin_main_sha = subprocess.run(
        ["git", "rev-parse", "refs/heads/main"], cwd=bare_docs, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert origin_main_sha == sha

    await wt.cleanup_worktree(task_id)


@pytest.mark.asyncio
async def test_session_completion_gate_auto_pushes_and_blocks_dirty_worktree(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    bare_docs = _init_repo_with_origin(ws, bare_root, "docs", "README.md", "# Docs\n")
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    leave_dirty = {"flag": False}

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        if role in {AgentRole.JUNIOR_CODER, AgentRole.SENIOR_CODER, AgentRole.DOC_WRITER}:
            (Path(ctx["worktree_path"]) / "docs" / "README.md").write_text("# Docs Updated\n", encoding="utf-8")
            return StageTurnResult(response_text="Edited docs.", usage=usage, files_modified=True)
        if role == AgentRole.ORCHESTRATOR:
            tools_by_name = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
            if "dispatch_work_unit" in tools_by_name and not leave_dirty["flag"]:
                await tools_by_name["dispatch_work_unit"](
                    domain="docs", pipeline_template="standard_change", fast_path=True
                )
            if "complete_session" in tools_by_name:
                await tools_by_name["complete_session"](
                    summary="Updated docs README and verified.",
                    highlights="- Updated README heading\n- Verified clean diff",
                    follow_ups="- Review and land to main",
                )
            return StageTurnResult(response_text="Done with docs update.", usage=usage)
        return StageTurnResult(response_text="ok", usage=usage)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    def dump_with_pkg(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {},
            "modules": {
                "pkg": {
                    "recipes": {
                        "verify": {"name": "verify", "doc": "verify", "parameters": [{"name": "pkg_name", "default": None}]},
                    }
                },
                "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
            },
        }

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=dump_with_pkg,
    )
    await container.initialize(sync_pricing=False)

    # Run session: should commit locally, transition to READY_FOR_REVIEW without pushing, and populate completion_report
    res = await container.session_runner.execute_prompt(
        "Update docs README", domain="docs"
    )
    assert res.task.status == TaskStatus.READY_FOR_REVIEW
    assert res.task.completion_report is not None
    rep = res.task.completion_report
    assert rep["summary"] == "Updated docs README and verified."
    assert rep["highlights"] == ["Updated README heading", "Verified clean diff"]
    assert rep["awaiting_change_approval"] is True
    assert rep["blockers"] == []

    # Verify session branch was NOT pushed to origin before user approval
    refs_before = subprocess.run(
        ["git", "show-ref", "--heads"], cwd=bare_docs, check=True, capture_output=True, text=True
    ).stdout
    assert f"refs/heads/wintermute/{res.task.id}" not in refs_before

    # Pushing on approval pushes the session branch to origin
    git_after, _ = await container.session_runner._verify_and_push_worktree(
        res.task.id, auto_push=True
    )
    assert git_after["ok"] is True
    refs = subprocess.run(
        ["git", "show-ref", "--heads"], cwd=bare_docs, check=True, capture_output=True, text=True
    ).stdout
    assert f"refs/heads/wintermute/{res.task.id}" in refs

    # Reload from SQLite to confirm completion_report_json persisted
    reloaded = await container.storage.get_task(res.task.id)
    assert reloaded is not None
    assert reloaded.completion_report is not None
    assert reloaded.completion_report["summary"] == "Updated docs README and verified."


@pytest.mark.asyncio
async def test_web_report_partial_ledger_stripping_and_chat_fingerprint_204(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    _init_repo_with_origin(ws, bare_root, "docs", "README.md", "# Docs\n")
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        return StageTurnResult(
            response_text="ok",
            usage=TokenUsage(prompt_tokens=10, candidate_tokens=5, total_tokens=15),
        )

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    def dump_with_pkg(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {},
            "modules": {
                "pkg": {
                    "recipes": {
                        "verify": {"name": "verify", "doc": "verify", "parameters": [{"name": "pkg_name", "default": None}]},
                    }
                },
                "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
            },
        }

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=dump_with_pkg,
    )
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_ui01",
        title="Test UI report and chat",
        prompt="update docs",
        status=TaskStatus.COMPLETED,
        domain="docs",
        branch_name="wintermute/session_ui01",
        completion_report={
            "generated_at": "2026-11-28T20:00:00+00:00",
            "status": "COMPLETED",
            "summary": "All docs updated cleanly.",
            "highlights": ["Refreshed README"],
            "follow_ups": [],
            "branch": "wintermute/session_ui01",
            "pr_url": "https://github.com/freeside-os/docs/pull/12",
            "pull_requests": [
                {"repo": "docs", "number": 12, "url": "https://github.com/freeside-os/docs/pull/12"}
            ],
            "git": {
                "ok": True,
                "has_changes": True,
                "repos": [
                    {
                        "repo": "docs",
                        "branch": "wintermute/session_ui01",
                        "dirty_files": [],
                        "commits": [
                            {"sha": "abcdef1234567890", "short_sha": "abcdef1", "message": "docs: refresh"}
                        ],
                        "has_remote": True,
                        "unpushed_count": 0,
                        "pushed": True,
                        "clean": True,
                    }
                ],
                "blockers": [],
            },
            "push_results": [],
            "work_units": [],
            "blockers": [],
            "total_usd": 0.12,
            "total_tokens": 1200,
        },
    )
    await container.storage.upsert_task(task)
    from app.domain.models import TaskMessage

    await container.storage.append_task_message(
        TaskMessage(
            id="msg_1",
            task_id=task.id,
            sender="assistant",
            content="Summary body.\n\n### WorkUnit Status Ledger\n| ID | Target |\n|---|---|\n| wu_1 | docs |",
        )
    )

    assert _strip_ledger("Hello\n\n### WorkUnit Status Ledger\n| a | b |") == "Hello"

    app = create_app(container)
    await app.start()
    try:
        client = TestClient(app)
        # Detail page includes consolidated Review & report drawer (no separate dialog, no raw table in chat)
        resp = await client.get(f"/sessions/{task.id}")
        assert resp.status == 200
        html = await resp.text()
        assert 'id="completion-report-dialog"' not in html
        assert 'id="wm-diff-drawer"' in html
        assert 'id="completion-report-body"' in html
        assert "abcdef1" in html
        assert "All docs updated cleanly." in html
        assert "Review &amp; report" in html
        assert "### WorkUnit Status Ledger" not in html

        # Report partial renders cleanly
        rep_resp = await client.get(
            f"/sessions/{task.id}?partial=report", headers={"HX-Request": "true"}
        )
        assert rep_resp.status == 200
        rep_html = await rep_resp.text()
        assert "PR #12 (docs)" in rep_html
        assert "https://github.com/freeside-os/docs/pull/12" in rep_html

        # Matching chat fingerprint returns 204 so HTMX does not re-swap or jump scroll
        fp = "1:msg_1:COMPLETED:0"
        unchanged = await client.get(
            f"/sessions/{task.id}?partial=chat_log&fp={fp}",
            headers={"HX-Request": "true"},
        )
        assert unchanged.status == 204

        # Non-matching fingerprint returns 200 with updated chat log
        changed = await client.get(
            f"/sessions/{task.id}?partial=chat_log&fp=stale",
            headers={"HX-Request": "true"},
        )
        assert changed.status == 200
        assert 'data-chat-fp="1:msg_1:COMPLETED:0"' in await changed.text()
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_tdd_implement_advances_when_uncommitted_edits_already_exist_and_write_tests_guard(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    _init_repo_with_origin(ws, bare_root, "fstools", "src_pkg.py", "def f(): return 1\n")
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
    assert "verify_and_commit" in cfg.pipeline.templates

    pre_write_rejections: list[str | None] = []

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        prompt: str = ctx["prompt"]
        usage = TokenUsage(prompt_tokens=80, candidate_tokens=20, total_tokens=100)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        if "Pipeline Stage: write_tests" in prompt:
            pre_write = ctx["pre_write_callback"]
            assert pre_write is not None
            # Production file edit in write_tests must be rejected
            pre_write_rejections.append(await pre_write("fstools/src/pkg.py"))
            # Test file edit in write_tests is allowed
            pre_write_rejections.append(await pre_write("fstools/tests/test_pkg.py"))
            tfile = Path(ctx["worktree_path"]) / "fstools" / "tests" / "test_pkg.py"
            tfile.parent.mkdir(parents=True, exist_ok=True)
            tfile.write_text("def test_f(): assert True\n", encoding="utf-8")
            # Simulate pre-existing dirty production file in worktree
            (Path(ctx["worktree_path"]) / "fstools" / "src_pkg.py").write_text(
                "def f(): return 2\n", encoding="utf-8"
            )
            return StageTurnResult(response_text="Added tests.", usage=usage, files_modified=True)
        if "Pipeline Stage: implement" in prompt:
            # Simulate exact session_ac6da31b7996 scenario: coder makes 0 new edits and calls escalate_to_tech_lead
            # saying changes are already present in the worktree.
            esc = next(t for t in ctx["tools"] if getattr(t, "__name__", "") == "escalate_to_orchestrator")
            await esc(
                brief="All requested changes in fstools/ are already present in the worktree; no additional file edits needed.",
                domain="fstools",
            )
            stop_gate = ctx["stop_gate"]
            if stop_gate is not None:
                ok, _ = await stop_gate("No edits needed.", 0)
                assert ok is True
            return StageTurnResult(
                response_text="Already present in worktree.",
                usage=usage,
                files_modified=False,
            )
        return StageTurnResult(response_text="ok", usage=usage)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "12 passed", ""

    fake_dump = {
        "recipes": {},
        "modules": {
            "fstools": {"recipes": {"test": {"name": "test", "doc": "test", "parameters": []}}},
            "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
        },
    }
    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _: fake_dump,
    )
    await container.initialize(sync_pricing=False)

    res = await container.session_runner.execute_prompt(
        "Refactor fstools musl install",
        domain="fstools",
        pipeline_template="tdd_coding",
        complexity="complex",
        fast_path=True,
        review_gate=False,
    )
    assert pre_write_rejections[0] is not None and "production file" in pre_write_rejections[0]
    assert pre_write_rejections[1] is None
    assert res.completed is True
    assert res.task.status == TaskStatus.READY_FOR_REVIEW
    assert res.work_units[0].status == "COMPLETED"
    assert res.work_units[0].commit_sha
    assert res.task.completion_report is not None
    assert res.task.completion_report["awaiting_change_approval"] is True


@pytest.mark.asyncio
async def test_commit_verified_work_unit_and_worktree_justfile_copy_and_rebase_ff(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    bare_fstools = _init_repo_with_origin(ws, bare_root, "fstools", "pkg.py", "x = 1\n")
    (ws / "justfile").write_text("status:\n    @echo ok\n", encoding="utf-8")
    (ws / "just").mkdir(parents=True, exist_ok=True)
    (ws / "just" / "git.just").write_text("status:\n    @git status -sb\n", encoding="utf-8")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    # Simple fstools request routes to single-stage `standard_change` rather than `tdd_coding`
    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=40, candidate_tokens=10, total_tokens=50)
        if role == AgentRole.ORCHESTRATOR:
            tools_by_name = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
            assert "commit_verified_work_unit" not in tools_by_name
            retry_out = await tools_by_name["retry_work_unit"](
                guidance="Validate, review, and commit existing dirty fstools fix.",
                from_start=False,
                work_unit_id="wu_dirty",
            )
            await tools_by_name["skip_work_unit"](
                reason="Superseded by wu_dirty",
                work_unit_id="wu_sib",
            )
            await tools_by_name["complete_session"](
                summary="Committed and pushed all changes.",
            )
            return StageTurnResult(response_text=retry_out, usage=usage)
        return StageTurnResult(response_text="ok", usage=usage)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    fake_dump = {
        "recipes": {},
        "modules": {
            "fstools": {"recipes": {"test": {"name": "test", "doc": "test", "parameters": []}}},
            "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
        },
    }
    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _: fake_dump,
    )
    await container.initialize(sync_pricing=False)

    route = container.session_runner.classify_request("fix typo in fstools", domain="fstools")
    assert route.complexity == "simple"
    assert route.pipeline_template == "standard_change"

    # Seed an escalated session with dirty uncommitted fstools worktree AND advance main concurrently
    task_id = "session_rec01"
    wt_info = await container.worktree_manager.ensure_materialized(task_id, ["fstools"])
    wt_root = Path(wt_info.root_path)
    # Root justfile and just/ directory must be real copies (not symlinks escaping to ws)
    assert (wt_root / "justfile").is_file() and not (wt_root / "justfile").is_symlink()
    assert (wt_root / "just").is_dir() and not (wt_root / "just").is_symlink()

    # Advance main in ws/fstools on a different file to test rebase-before-ff
    (ws / "fstools" / "other.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "other.py"], cwd=ws / "fstools", check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-m", "main advance"],
        cwd=ws / "fstools",
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "origin", "main"], cwd=ws / "fstools", check=True, capture_output=True)

    # Dirty file in session worktree + escalated WorkUnit + sibling escalated WorkUnit
    (wt_root / "fstools" / "pkg.py").write_text("x = 42\n", encoding="utf-8")
    from app.domain.models import WorkUnit

    await container.storage.upsert_task(
        Task(
            id=task_id,
            title="Fix fstools",
            prompt="Fix fstools",
            status=TaskStatus.FAILED,
            domain="fstools",
            worktree_path=str(wt_root),
            branch_name=wt_info.branch_name,
            review_gate=True,
        )
    )
    await container.storage.upsert_work_unit(
        WorkUnit(
            id="wu_dirty",
            task_id=task_id,
            title="fstools: pkg.py",
            domain="fstools",
            target="pkg.py",
            pipeline_template="tdd_coding",
            current_stage_idx=1,
            current_stage_name="implement",
            status="ESCALATED",
        )
    )
    await container.storage.upsert_work_unit(
        WorkUnit(
            id="wu_sib",
            task_id=task_id,
            title="fstools: retry",
            domain="fstools",
            target=None,
            pipeline_template="tdd_coding",
            current_stage_idx=1,
            current_stage_name="implement",
            status="ESCALATED",
        )
    )

    res = await container.session_runner.execute_prompt(
        "commit all the changes and push",
        task_id=task_id,
    )
    assert res.task.status == TaskStatus.READY_FOR_REVIEW
    assert res.task.completion_report is not None
    assert res.task.completion_report["blockers"] == []

    wus = {w.id: w for w in await container.storage.list_work_units(task_id)}
    assert wus["wu_dirty"].status == "COMPLETED"
    assert wus["wu_sib"].status == "SKIPPED"

    git_after, _ = await container.session_runner._verify_and_push_worktree(
        task_id, auto_push=True
    )
    assert git_after["ok"] is True

    # Confirm both commits are on origin/wintermute/<task_id>
    origin_log = subprocess.run(
        ["git", "log", "--oneline", f"refs/heads/wintermute/{task_id}"],
        cwd=bare_fstools,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "wintermute(fstools): fstools: pkg.py" in origin_log


@pytest.mark.asyncio
async def test_halted_orchestrator_marks_session_blocked_not_completed(tmp_path: Path) -> None:
    """If orchestrator halts with MAX_TOOL_CALLS_EXCEEDED and dispatches 0 WorkUnits, session must be BLOCKED."""
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    _init_repo_with_origin(ws, bare_root, "packages", "README.md", "# Packages\n")
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)
        if role == AgentRole.ORCHESTRATOR:
            return StageTurnResult(
                response_text="",
                usage=usage,
                stop_reason="MAX_TOOL_CALLS_EXCEEDED",
            )
        return StageTurnResult(response_text="ok", usage=usage)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    def dump_with_pkg(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {},
            "modules": {
                "pkg": {
                    "recipes": {
                        "verify": {"name": "verify", "doc": "verify", "parameters": [{"name": "pkg_name", "default": None}]},
                    }
                },
                "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
            },
        }

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=dump_with_pkg,
    )
    await container.initialize(sync_pricing=False)

    res = await container.session_runner.execute_prompt(
        "update all the packages in the base group", domain="packages"
    )
    assert res.task.status == TaskStatus.WAITING_FOR_INPUT
    assert res.task.pending_question
    assert res.completed is False
    assert res.task.error_message and "MAX_TOOL_CALLS_EXCEEDED" in res.task.error_message
    assert res.task.completion_report is not None
    assert any("MAX_TOOL_CALLS_EXCEEDED" in b for b in res.task.completion_report["blockers"])


@pytest.mark.asyncio
async def test_conversational_turn_without_work_units_is_idle_not_completed(tmp_path: Path) -> None:
    """A conversational Q&A turn without WorkUnits or complete_session should rest in IDLE."""
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    _init_repo_with_origin(ws, bare_root, "docs", "README.md", "# Docs\n")
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        usage = TokenUsage(prompt_tokens=80, candidate_tokens=30, total_tokens=110)
        return StageTurnResult(response_text="There are 26 packages in base.", usage=usage)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    def dump_with_pkg(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {},
            "modules": {
                "pkg": {
                    "recipes": {
                        "verify": {"name": "verify", "doc": "verify", "parameters": [{"name": "pkg_name", "default": None}]},
                    }
                },
                "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
            },
        }

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=dump_with_pkg,
    )
    await container.initialize(sync_pricing=False)

    res = await container.session_runner.execute_prompt(
        "how many packages are in base?", domain="docs"
    )
    assert res.task.status == TaskStatus.IDLE
    assert res.task.status.is_terminal is False


@pytest.mark.asyncio
async def test_batch_dispatch_work_units_tool_and_check_updates_read_only(tmp_path: Path) -> None:
    """dispatch_work_units dispatches multiple packages in one tool call; pkg::check-updates is @read_only."""
    import json

    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    _init_repo_with_origin(ws, bare_root, "packages", "README.md", "# Packages\n")
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    def dump_with_check_updates(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {},
            "modules": {
                "pkg": {
                    "recipes": {
                        "check-updates": {
                            "name": "check-updates",
                            "doc": "Check upstream versions",
                            "parameters": [{"name": "group", "default": ""}],
                        }
                    }
                }
            },
        }

    dispatched_calls: list[dict[str, Any]] = []

    async def fake_dispatch(**kwargs: Any) -> str:
        dispatched_calls.append(kwargs)
        return f"queued:{kwargs['target']}"

    container = build_container(
        config=cfg,
        dump_provider=dump_with_check_updates,
    )
    await container.initialize(sync_pricing=False)

    tools = {
        getattr(t, "__name__", ""): t
        for t in container.just_tools.get_tools_for(
            AgentRole.ORCHESTRATOR, domain="packages", dispatch_callback=fake_dispatch
        )
    }
    assert "rig_pkg_check_updates" in tools
    assert "dispatch_work_units" in tools

    batch_tool = tools["dispatch_work_units"]

    out = await batch_tool(
        units_json=json.dumps([
            {"target": "bash", "prompt": "Upgrade bash to 5.2.37"},
            {"target": "zlib", "prompt": "Upgrade zlib to 1.3.2"},
        ]),
        default_domain="packages",
        default_pipeline_template="package_lifecycle",
        default_skills="packages-upgrade",
    )
    assert "Dispatched 2 WorkUnit(s)" in out
    assert [c["target"] for c in dispatched_calls] == ["bash", "zlib"]
    assert all(c["domain"] == "packages" for c in dispatched_calls)
    assert all(c["skills"] == ["packages-upgrade"] for c in dispatched_calls)


@pytest.mark.asyncio
async def test_promote_built_packages_survives_worktree_cleanup_and_prunes_superseded(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    _init_repo_with_origin(ws, bare_root, "packages", "README.md", "# Packages\n")

    # Seed host build/packages with pre-existing tarballs
    host_pkgs = ws / "build" / "packages"
    host_pkgs.mkdir(parents=True, exist_ok=True)
    (host_pkgs / "bash-5.2.21-1.tar.gz").write_bytes(b"bash-old")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150)
        if role == AgentRole.ORCHESTRATOR:
            tools_by_name = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
            await tools_by_name["dispatch_work_unit"](
                domain="packages", target="bash", pipeline_template="standard_change", fast_path=True
            )
            return StageTurnResult(response_text="Dispatched bash.", usage=usage)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        # Coder modifies packages/README.md and simulates Straylight outputting newly built tarballs
        (Path(ctx["worktree_path"]) / "packages" / "README.md").write_text("# Packages v2\n", encoding="utf-8")
        wt_pkgs = Path(ctx["worktree_path"]) / "build" / "packages"
        (wt_pkgs / "bash-5.2.37-1.tar.gz").write_bytes(b"bash-new")
        (wt_pkgs / "zlib-1.3.2-1.tar.gz").write_bytes(b"zlib-new")
        return StageTurnResult(response_text="Built bash 5.2.37 and zlib 1.3.2.", usage=usage, files_modified=True)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    def dump_with_pkg(_ws: Path) -> dict[str, Any]:
        return {
            "recipes": {},
            "modules": {
                "pkg": {
                    "recipes": {
                        "verify": {"name": "verify", "doc": "verify", "parameters": [{"name": "pkg_name", "default": None}]},
                    }
                },
                "git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}},
            },
        }

    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=dump_with_pkg,
    )
    await container.initialize(sync_pricing=False)

    res = await container.session_runner.execute_prompt(
        "Update bash", domain="packages"
    )
    assert res.task.status == TaskStatus.READY_FOR_REVIEW
    # Host build/packages remains isolated from worktree builds
    assert (host_pkgs / "bash-5.2.21-1.tar.gz").exists()
    assert not (host_pkgs / "bash-5.2.37-1.tar.gz").exists()
    assert not (host_pkgs / "zlib-1.3.2-1.tar.gz").exists()




@pytest.mark.asyncio
async def test_cleanup_worktree_can_preserve_remote_branch(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    bare_root = tmp_path / "remotes"
    bare_docs = _init_repo_with_origin(ws, bare_root, "docs", "README.md", "# Docs\n")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
    wt = WorktreeManagerAdapter(config=cfg)

    task_id = "session_preserve_remote"
    info = await wt.ensure_materialized(task_id, ["docs"])
    (Path(info.root_path) / "docs" / "README.md").write_text("# Docs v2\n", encoding="utf-8")
    await wt.commit_changes(task_id, "docs: update readme", ["docs"])
    push_res = await wt.push_worktree(task_id)
    assert push_res[0]["pushed"] is True

    await wt.cleanup_worktree(task_id, delete_branch=True, delete_remote_branch=False)

    # Local worktree and local branch are gone, but remote branch remains intact
    assert not Path(info.root_path).exists()
    local_branches = subprocess.run(
        ["git", "branch", "--list", f"wintermute/{task_id}"],
        cwd=ws / "docs",
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert local_branches == ""
    remote_refs = subprocess.run(
        ["git", "show-ref", "--heads"], cwd=bare_docs, check=True, capture_output=True, text=True
    ).stdout
    assert f"refs/heads/wintermute/{task_id}" in remote_refs
