"""Unit tests for GitHub PAT resolution, PR creation client, and orchestrator PR wrap-up."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.inbound.web.rendering import build_jinja_env
from app.adapters.outbound.github_pr import (
    create_github_pull_request,
    get_github_commit_status,
    get_github_pull_request,
    list_github_pr_check_runs,
    list_github_pr_issue_comments,
    list_github_pr_review_comments,
    list_github_pr_reviews,
    parse_github_remote,
    resolve_github_token,
)
from app.application.ports import StageTurnResult
from app.bootstrap.config import load_config
from app.bootstrap.container import build_container
from app.domain.cost import TokenUsage
from app.domain.models import AgentRole, TaskStatus


def test_resolve_github_token_and_parse_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_PAT", raising=False)
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        resolve_github_token()

    monkeypatch.setenv("GITHUB_PAT", "pat-fallback")
    assert resolve_github_token() == "pat-fallback"

    monkeypatch.setenv("GITHUB_TOKEN", "ghp-primary")
    assert resolve_github_token() == "ghp-primary"

    assert parse_github_remote("git@github.com:freeside-os/wintermute.git") == (
        "freeside-os",
        "wintermute",
    )
    assert parse_github_remote("https://github.com/freeside-os/packages.git") == (
        "freeside-os",
        "packages",
    )
    assert parse_github_remote("ssh://git@github.com/freeside-os/docs") == (
        "freeside-os",
        "docs",
    )
    assert parse_github_remote("/tmp/bare/docs.git") is None


@pytest.mark.asyncio
async def test_create_github_pull_request_created_existing_and_auth_error() -> None:
    def _created_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer ghp-test"
        body = json.loads(request.content.decode("utf-8"))
        assert body["head"] == "wintermute/session_1"
        assert body["base"] == "main"
        return httpx.Response(
            201,
            json={
                "html_url": "https://github.com/freeside-os/docs/pull/42",
                "number": 42,
                "title": body["title"],
                "state": "open",
            },
        )

    pr = await create_github_pull_request(
        owner="freeside-os",
        repo="docs",
        title="docs: update readme",
        body="Summary",
        head="wintermute/session_1",
        token="ghp-test",
        transport=httpx.MockTransport(_created_handler),
    )
    assert pr == {
        "url": "https://github.com/freeside-os/docs/pull/42",
        "number": 42,
        "title": "docs: update readme",
        "state": "open",
        "existing": False,
    }

    def _existing_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                422,
                json={"message": "Validation Failed", "errors": [{"message": "A pull request already exists"}]},
            )
        return httpx.Response(
            200,
            json=[
                {
                    "html_url": "https://github.com/freeside-os/docs/pull/42",
                    "number": 42,
                    "title": "docs: update readme",
                    "state": "open",
                }
            ],
        )

    existing = await create_github_pull_request(
        owner="freeside-os",
        repo="docs",
        title="docs: update readme",
        body="Summary",
        head="wintermute/session_1",
        token="ghp-test",
        transport=httpx.MockTransport(_existing_handler),
    )
    assert existing["existing"] is True
    assert existing["url"] == "https://github.com/freeside-os/docs/pull/42"

    def _auth_err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        await create_github_pull_request(
            owner="freeside-os",
            repo="docs",
            title="docs: update readme",
            body="Summary",
            head="wintermute/session_1",
            token="bad-token",
            transport=httpx.MockTransport(_auth_err_handler),
        )


@pytest.mark.asyncio
async def test_orchestrator_wrap_up_creates_pr_and_renders_link_in_completion_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    bare = tmp_path / "remotes" / "docs.git"
    bare.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=bare, check=True, capture_output=True)

    docs_dir = ws / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@freeside.local"], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Freeside Test"], cwd=docs_dir, check=True, capture_output=True)
    (docs_dir / "README.md").write_text("# Docs\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=docs_dir, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=docs_dir, check=True, capture_output=True)

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)

    monkeypatch.setenv("GITHUB_TOKEN", "ghp-session-test")
    monkeypatch.setattr(
        "app.adapters.outbound.github_pr.parse_github_remote",
        lambda _url: ("freeside-os", "docs"),
    )

    async def _fake_create_pr(**kwargs: Any) -> dict[str, Any]:
        return {
            "url": f"https://github.com/{kwargs['owner']}/{kwargs['repo']}/pull/99",
            "number": 99,
            "title": kwargs["title"],
            "state": "open",
            "existing": False,
        }

    monkeypatch.setattr(
        "app.adapters.outbound.github_pr.create_github_pull_request",
        _fake_create_pr,
    )

    orchestrator_calls = {"count": 0}

    async def turn_runner(ctx: dict[str, Any]) -> StageTurnResult:
        role: AgentRole = ctx["role"]
        usage = TokenUsage(prompt_tokens=50, candidate_tokens=20, total_tokens=70)
        if role == AgentRole.ORCHESTRATOR:
            orchestrator_calls["count"] += 1
            tools_by_name = {getattr(t, "__name__", ""): t for t in ctx["tools"]}
            if orchestrator_calls["count"] == 1:
                await tools_by_name["dispatch_work_unit"](
                    domain="docs", pipeline_template="standard_change", fast_path=True
                )
                return StageTurnResult(response_text="Dispatched docs update.", usage=usage)
            # Wrap-up turn after WorkUnit finishes
            pr_msg = await tools_by_name["create_pull_request"](
                title="docs: update README",
                body="Automated update from Wintermute.",
            )
            assert "https://github.com/freeside-os/docs/pull/99" in pr_msg
            await tools_by_name["complete_session"](
                summary="Updated docs README and opened PR #99.",
                highlights="Opened PR #99",
            )
            return StageTurnResult(response_text="Done.", usage=usage)
        if role == AgentRole.REVIEWER:
            return StageTurnResult(response_text="LGTM", usage=usage, files_modified=False)
        (Path(ctx["worktree_path"]) / "docs" / "README.md").write_text("# Docs v2\n", encoding="utf-8")
        return StageTurnResult(response_text="Updated README.", usage=usage, files_modified=True)

    async def cmd_runner(cmd: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str, str]:
        return 0, "ok", ""

    fake_dump = {
        "recipes": {},
        "modules": {"git": {"recipes": {"status": {"name": "status", "doc": "status", "parameters": []}}}},
    }
    container = build_container(
        config=cfg,
        turn_runner=turn_runner,
        command_runner=cmd_runner,
        dump_provider=lambda _: fake_dump,
    )
    await container.initialize(sync_pricing=False)

    res = await container.session_runner.execute_prompt("Update docs README", domain="docs")
    assert res.task.status == TaskStatus.COMPLETED
    assert orchestrator_calls["count"] == 2
    rep = res.task.completion_report
    assert rep is not None
    assert rep["pr_url"] == "https://github.com/freeside-os/docs/pull/99"
    assert len(rep["pull_requests"]) == 1
    assert rep["pull_requests"][0]["number"] == 99

    env = build_jinja_env()
    rendered = env.get_template("partials/completion_report.html").render(completion_report=rep)
    assert 'href="https://github.com/freeside-os/docs/pull/99"' in rendered
    assert "PR #99 (docs)" in rendered


@pytest.mark.asyncio
async def test_list_open_github_pull_requests_parses_response() -> None:
    from app.adapters.outbound.github_pr import list_open_github_pull_requests

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/repos/freeside-os/packages/pulls"
        assert request.url.params["state"] == "open"
        return httpx.Response(
            200,
            json=[
                {
                    "number": 17,
                    "title": "zlib: bump to 1.3.1",
                    "html_url": "https://github.com/freeside-os/packages/pull/17",
                    "head": {"ref": "wintermute/session_abc"},
                    "base": {"ref": "main"},
                    "user": {"login": "wintermute-bot"},
                    "draft": False,
                    "created_at": "2026-11-30T01:00:00Z",
                    "updated_at": "2026-11-30T01:10:00Z",
                }
            ],
        )

    prs = await list_open_github_pull_requests(
        owner="freeside-os",
        repo="packages",
        token="ghp-test",
        transport=httpx.MockTransport(_handler),
    )
    assert len(prs) == 1
    assert prs[0]["number"] == 17
    assert prs[0]["head"] == "wintermute/session_abc"
    assert prs[0]["base"] == "main"
    assert prs[0]["author"] == "wintermute-bot"


@pytest.mark.asyncio
async def test_create_pull_request_promotes_built_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task, TaskStatus

    for repo_dir in (tmp_path, tmp_path / "docs"):
        repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    docs_repo = tmp_path / "docs"
    subprocess.run(
        ["git", "-C", str(docs_repo), "remote", "add", "origin", "git@github.com:freeside-os/docs.git"],
        check=True,
        capture_output=True,
    )
    cfg = load_config(workspace_root=tmp_path)
    container = build_container(config=cfg)
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_pr_promo",
        title="Test PR promotion",
        prompt="Test PR promotion",
        status=TaskStatus.RUNNING,
        mode="multi",
        domain="docs",
        branch_name="wintermute/session_pr_promo",
        worktree_path=str(tmp_path),
    )

    async def _fake_verify(_task_id: str, *, auto_push: bool = True):
        return (
            {
                "ok": True,
                "blockers": [],
                "repos": [{"repo": "docs", "branch": "wintermute/session_pr_promo", "commits": ["abc123"]}],
            },
            [],
        )

    async def _fake_create_pr(**_kwargs: Any) -> dict[str, Any]:
        return {
            "url": "https://github.com/freeside-os/docs/pull/101",
            "number": 101,
            "title": "Test PR",
            "existing": False,
        }

    promoted_calls: list[str] = []

    async def _fake_promote(task_id: str, *, prune_superseded: bool = True) -> dict[str, Any]:
        promoted_calls.append(task_id)
        return {"promoted": ["curl-8.24.0-1.tar.gz"], "pruned": [], "errors": []}

    monkeypatch.setenv("GITHUB_TOKEN", "ghp-test-token")
    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _fake_verify)
    monkeypatch.setattr(container.worktree_manager, "promote_built_packages", _fake_promote)
    monkeypatch.setattr(
        "app.adapters.outbound.github_pr.create_github_pull_request",
        _fake_create_pr,
    )

    holder: dict[str, Any] = {}
    cb = container.session_runner._make_create_pr_callback(task, report_holder=holder)
    out = await cb(title="Test PR", body="Body")
    assert "Created PR for docs (#101)" in out
    assert "Promoted built package(s) to host build/packages/: curl-8.24.0-1.tar.gz" in out
    assert promoted_calls == ["session_pr_promo"]


@pytest.mark.asyncio
async def test_complete_session_auto_creates_pr_when_committed_without_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task

    ws = tmp_path / "ws"
    (ws / "wintermute").mkdir(parents=True)
    docs_dir = ws / "docs"
    docs_dir.mkdir(parents=True)
    subprocess.run(["git", "-C", str(docs_dir), "init", "-b", "main"], check=True)
    subprocess.run(
        ["git", "-C", str(docs_dir), "remote", "add", "origin", "https://github.com/freeside-os/docs.git"],
        check=True,
    )

    cfg = load_config(workspace_root=ws)
    container = build_container(config=cfg)
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_auto_pr",
        title="Update docs",
        prompt="Update docs",
        branch_name="wintermute/session_auto_pr",
        worktree_path=str(ws),
    )

    async def _fake_verify(_task_id: str, *, auto_push: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            {
                "ok": True,
                "has_changes": True,
                "dirty_repos": [],
                "unpushed_repos": [],
                "repos": [{"repo": "docs", "branch": "wintermute/session_auto_pr", "commits": 1}],
                "blockers": [],
            },
            [],
        )

    pr_calls: list[dict[str, Any]] = []

    async def _fake_create_pr(**kwargs: Any) -> dict[str, Any]:
        pr_calls.append(kwargs)
        return {
            "url": "https://github.com/freeside-os/docs/pull/201",
            "number": 201,
            "title": kwargs["title"],
            "existing": False,
        }

    monkeypatch.setenv("GITHUB_TOKEN", "ghp-test-token")
    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _fake_verify)
    monkeypatch.setattr("app.adapters.outbound.github_pr.create_github_pull_request", _fake_create_pr)

    from app.domain.models import TaskStatus

    await container.storage.upsert_task(task)
    holder: dict[str, Any] = {}
    on_create_pr = container.session_runner._make_create_pr_callback(task, report_holder=holder)
    on_complete = container.session_runner._make_complete_session_callback(
        task, report_holder=holder, create_pr_callback=on_create_pr
    )
    out = await on_complete(summary="docs: update guide", highlights="Updated guide")
    # complete_session must NOT push or create PRs before user approval
    assert len(pr_calls) == 0
    assert holder["awaiting_change_approval"] is True
    assert "Review drawer" in out

    # Explicit approval pushes and creates the PR, then marks COMPLETED
    task.status = TaskStatus.READY_FOR_REVIEW
    task.completion_report = {
        "summary": "docs: update guide",
        "highlights": ["Updated guide"],
        "awaiting_change_approval": True,
    }
    await container.storage.upsert_task(task)
    approved = await container.session_runner.approve_session(task.id)
    assert len(pr_calls) == 1
    assert approved.status == TaskStatus.COMPLETED
    assert approved.completion_report is not None
    assert approved.completion_report["awaiting_change_approval"] is False
    assert approved.completion_report["pr_url"] == "https://github.com/freeside-os/docs/pull/201"
    assert len(approved.completion_report["pull_requests"]) == 1


@pytest.mark.asyncio
async def test_complete_session_does_not_duplicate_existing_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task

    ws = tmp_path / "ws"
    (ws / "wintermute").mkdir(parents=True)
    cfg = load_config(workspace_root=ws)
    container = build_container(config=cfg)
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_no_dup_pr",
        title="Update docs",
        prompt="Update docs",
        branch_name="wintermute/session_no_dup_pr",
        worktree_path=str(ws),
    )

    async def _fake_verify(_task_id: str, *, auto_push: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            {
                "ok": True,
                "has_changes": True,
                "dirty_repos": [],
                "unpushed_repos": [],
                "repos": [{"repo": "docs", "branch": "wintermute/session_no_dup_pr", "commits": 1}],
                "blockers": [],
            },
            [],
        )

    pr_calls: list[dict[str, Any]] = []

    async def _fake_create_pr(**kwargs: Any) -> dict[str, Any]:
        pr_calls.append(kwargs)
        return {"url": "https://github.com/freeside-os/docs/pull/202", "number": 202, "title": "T", "existing": False}

    monkeypatch.setenv("GITHUB_TOKEN", "ghp-test-token")
    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _fake_verify)
    monkeypatch.setattr("app.adapters.outbound.github_pr.create_github_pull_request", _fake_create_pr)

    holder: dict[str, Any] = {
        "pull_requests": [
            {
                "repo": "docs",
                "url": "https://github.com/freeside-os/docs/pull/202",
                "number": 202,
                "title": "Existing",
            }
        ]
    }
    on_create_pr = container.session_runner._make_create_pr_callback(task, report_holder=holder)
    on_complete = container.session_runner._make_complete_session_callback(
        task, report_holder=holder, create_pr_callback=on_create_pr
    )
    out = await on_complete(summary="docs: already opened PR")
    assert len(pr_calls) == 0
    assert "https://github.com/freeside-os/docs/pull/202" in out
    assert len(holder["pull_requests"]) == 1


@pytest.mark.asyncio
async def test_complete_session_blocks_on_uncommitted_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task

    ws = tmp_path / "ws"
    (ws / "wintermute").mkdir(parents=True)
    cfg = load_config(workspace_root=ws)
    container = build_container(config=cfg)
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_dirty",
        title="Update docs",
        prompt="Update docs",
        branch_name="wintermute/session_dirty",
        worktree_path=str(ws),
    )

    async def _fake_verify(_task_id: str, *, auto_push: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            {
                "ok": False,
                "has_changes": True,
                "dirty_repos": ["docs"],
                "unpushed_repos": [],
                "repos": [{"repo": "docs", "branch": "wintermute/session_dirty", "commits": 0}],
                "blockers": ["docs: uncommitted changes"],
            },
            [],
        )

    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _fake_verify)
    holder: dict[str, Any] = {}
    on_complete = container.session_runner._make_complete_session_callback(task, report_holder=holder)
    out = await on_complete(summary="Attempted completion")
    assert "blockers:" in out
    assert "commit_verified_work_unit" in out


@pytest.mark.asyncio
async def test_complete_session_succeeds_without_pr_when_unmodified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task

    ws = tmp_path / "ws"
    (ws / "wintermute").mkdir(parents=True)
    cfg = load_config(workspace_root=ws)
    container = build_container(config=cfg)
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_noop",
        title="Check status",
        prompt="Check status",
        branch_name="wintermute/session_noop",
        worktree_path=str(ws),
    )

    async def _fake_verify(_task_id: str, *, auto_push: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            {
                "ok": True,
                "has_changes": False,
                "dirty_repos": [],
                "unpushed_repos": [],
                "repos": [],
                "blockers": [],
            },
            [],
        )

    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _fake_verify)
    holder: dict[str, Any] = {}
    on_create_pr = container.session_runner._make_create_pr_callback(task, report_holder=holder)
    on_complete = container.session_runner._make_complete_session_callback(
        task, report_holder=holder, create_pr_callback=on_create_pr
    )
    out = await on_complete(summary="Status checked, no changes needed.")
    assert "Completion report recorded." in out
    assert "Pull Request" not in out
    assert not holder.get("pull_requests")


@pytest.mark.asyncio
async def test_complete_session_handles_missing_token_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task

    ws = tmp_path / "ws"
    (ws / "wintermute").mkdir(parents=True)
    cfg = load_config(workspace_root=ws)
    container = build_container(config=cfg)
    await container.initialize(sync_pricing=False)

    task = Task(
        id="session_no_token",
        title="Update docs",
        prompt="Update docs",
        branch_name="wintermute/session_no_token",
        worktree_path=str(ws),
    )

    async def _fake_verify(_task_id: str, *, auto_push: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            {
                "ok": True,
                "has_changes": True,
                "dirty_repos": [],
                "unpushed_repos": [],
                "repos": [{"repo": "docs", "branch": "wintermute/session_no_token", "commits": 1}],
                "blockers": [],
            },
            [],
        )

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_PAT", raising=False)
    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _fake_verify)
    from app.application.session_runner_service import ApprovalError
    from app.domain.models import TaskStatus

    await container.storage.upsert_task(task)
    holder: dict[str, Any] = {}
    on_create_pr = container.session_runner._make_create_pr_callback(task, report_holder=holder)
    on_complete = container.session_runner._make_complete_session_callback(
        task, report_holder=holder, create_pr_callback=on_create_pr
    )
    out = await on_complete(summary="docs: update guide")
    assert "Review drawer" in out
    assert not holder.get("pull_requests")

    task.status = TaskStatus.READY_FOR_REVIEW
    task.completion_report = {"summary": "docs: update guide", "awaiting_change_approval": True}
    await container.storage.upsert_task(task)
    with pytest.raises(ApprovalError, match="GITHUB_TOKEN"):
        await container.session_runner.approve_session(task.id)

    persisted = await container.storage.get_task(task.id)
    assert persisted is not None
    assert persisted.status == TaskStatus.READY_FOR_REVIEW
    assert persisted.completion_report is not None
    assert "GITHUB_TOKEN" in persisted.completion_report.get("approval_error", "")


@pytest.mark.asyncio
async def test_get_github_pull_request_states_and_404() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls/1"):
            return httpx.Response(
                200,
                json={
                    "number": 1,
                    "html_url": "https://github.com/freeside-os/docs/pull/1",
                    "title": "Open PR",
                    "state": "open",
                    "merged": False,
                    "head": {"sha": "abc111"},
                },
            )
        if path.endswith("/pulls/2"):
            return httpx.Response(
                200,
                json={
                    "number": 2,
                    "html_url": "https://github.com/freeside-os/docs/pull/2",
                    "title": "Merged PR",
                    "state": "closed",
                    "merged": True,
                    "head": {"sha": "abc222"},
                },
            )
        if path.endswith("/pulls/3"):
            return httpx.Response(
                200,
                json={
                    "number": 3,
                    "html_url": "https://github.com/freeside-os/docs/pull/3",
                    "title": "Closed PR",
                    "state": "closed",
                    "merged": False,
                    "head": {"sha": "abc333"},
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})

    transport = httpx.MockTransport(_handler)

    pr_open = await get_github_pull_request(
        owner="freeside-os", repo="docs", number=1, token="ghp-test", transport=transport
    )
    assert pr_open is not None
    assert pr_open["state"] == "open"
    assert pr_open["merged"] is False
    assert pr_open["head_sha"] == "abc111"

    pr_merged = await get_github_pull_request(
        owner="freeside-os", repo="docs", number=2, token="ghp-test", transport=transport
    )
    assert pr_merged is not None
    assert pr_merged["state"] == "closed"
    assert pr_merged["merged"] is True

    pr_closed = await get_github_pull_request(
        owner="freeside-os", repo="docs", number=3, token="ghp-test", transport=transport
    )
    assert pr_closed is not None
    assert pr_closed["state"] == "closed"
    assert pr_closed["merged"] is False

    pr_missing = await get_github_pull_request(
        owner="freeside-os", repo="docs", number=404, token="ghp-test", transport=transport
    )
    assert pr_missing is not None
    assert pr_missing["state"] == "closed"
    assert pr_missing["url"] == ""


@pytest.mark.asyncio
async def test_list_github_pr_check_runs_and_commit_status() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/commits/sha123/check-runs"):
            return httpx.Response(
                200,
                json={
                    "check_runs": [
                        {
                            "id": 101,
                            "name": "pytest",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": "https://github.com/freeside-os/docs/runs/101",
                            "output": {"title": "1 failed", "summary": "AssertionError"},
                        }
                    ]
                },
            )
        if path.endswith("/commits/sha123/status"):
            return httpx.Response(
                200,
                json={
                    "state": "failure",
                    "statuses": [
                        {
                            "id": 202,
                            "context": "ci/build",
                            "state": "failure",
                            "description": "Build failed",
                            "target_url": "https://ci.example.com/202",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)

    checks = await list_github_pr_check_runs(
        owner="freeside-os", repo="docs", ref="sha123", token="ghp-test", transport=transport
    )
    assert len(checks) == 1
    assert checks[0]["id"] == 101
    assert checks[0]["name"] == "pytest"
    assert checks[0]["conclusion"] == "failure"

    status = await get_github_commit_status(
        owner="freeside-os", repo="docs", ref="sha123", token="ghp-test", transport=transport
    )
    assert status["state"] == "failure"
    assert len(status["statuses"]) == 1
    assert status["statuses"][0]["context"] == "ci/build"


@pytest.mark.asyncio
async def test_list_github_pr_comments_and_reviews() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/issues/42/comments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 301,
                        "user": {"login": "reviewer1"},
                        "body": "Please fix typo",
                        "html_url": "https://github.com/freeside-os/docs/pull/42#issuecomment-301",
                        "created_at": "2026-12-01T10:00:00Z",
                    }
                ],
            )
        if path.endswith("/pulls/42/comments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 401,
                        "user": {"login": "reviewer2"},
                        "body": "Use pathlib here",
                        "path": "app/main.py",
                        "line": 12,
                        "html_url": "https://github.com/freeside-os/docs/pull/42#discussion_r401",
                        "created_at": "2026-12-01T10:05:00Z",
                    }
                ],
            )
        if path.endswith("/pulls/42/reviews"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 501,
                        "user": {"login": "reviewer3"},
                        "state": "CHANGES_REQUESTED",
                        "body": "Needs tests",
                        "html_url": "https://github.com/freeside-os/docs/pull/42#pullrequestreview-501",
                        "submitted_at": "2026-12-01T10:10:00Z",
                    }
                ],
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)

    issue_comments = await list_github_pr_issue_comments(
        owner="freeside-os", repo="docs", number=42, token="ghp-test", transport=transport
    )
    assert len(issue_comments) == 1
    assert issue_comments[0]["id"] == 301
    assert issue_comments[0]["author"] == "reviewer1"

    review_comments = await list_github_pr_review_comments(
        owner="freeside-os", repo="docs", number=42, token="ghp-test", transport=transport
    )
    assert len(review_comments) == 1
    assert review_comments[0]["id"] == 401
    assert review_comments[0]["path"] == "app/main.py"

    reviews = await list_github_pr_reviews(
        owner="freeside-os", repo="docs", number=42, token="ghp-test", transport=transport
    )
    assert len(reviews) == 1
    assert reviews[0]["id"] == 501
    assert reviews[0]["state"] == "CHANGES_REQUESTED"


@pytest.mark.asyncio
async def test_finalize_task_status_transitions_ready_for_review_completed_and_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.models import Task, TaskStatus

    ws = tmp_path / "ws"
    wt = tmp_path / "wt"
    (ws / "docs").mkdir(parents=True)
    (wt / "docs").mkdir(parents=True)
    cfg = load_config(workspace_root=ws)
    container = build_container(config=cfg)
    await container.initialize(sync_pricing=False)

    # 1. Local commits exist without PR -> READY_FOR_REVIEW (never auto-pushed)
    push_flags: list[bool] = []

    async def _verify_commits(_task_id: str, *, auto_push: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        push_flags.append(auto_push)
        return (
            {
                "ok": False,
                "has_changes": True,
                "dirty_repos": [],
                "unpushed_repos": ["docs"],
                "repos": [{"repo": "docs", "branch": "wintermute/t_rev", "commits": 1}],
                "blockers": ["docs: 1 unpushed commit(s) on wintermute/t_rev"],
            },
            [],
        )

    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _verify_commits)
    t_rev = Task(
        id="t_rev",
        title="Needs review",
        prompt="Edit docs",
        branch_name="wintermute/t_rev",
        worktree_path=str(wt),
    )
    await container.storage.upsert_task(t_rev)
    await container.session_runner._finalize_task_status(
        t_rev, [], "Summary of changes", coordinator_report={"summary": "Summary of changes"}
    )
    assert push_flags == [False]
    assert t_rev.status == TaskStatus.READY_FOR_REVIEW
    assert t_rev.completion_report is not None
    assert t_rev.completion_report["awaiting_change_approval"] is True

    # 2. No repo changes -> COMPLETED
    async def _verify_clean(_task_id: str, *, auto_push: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            {"ok": True, "has_changes": False, "dirty_repos": [], "unpushed_repos": [], "repos": [], "blockers": []},
            [],
        )

    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _verify_clean)
    t_clean = Task(
        id="t_clean",
        title="No changes",
        prompt="Check docs",
        branch_name="wintermute/t_clean",
        worktree_path=str(wt),
    )
    await container.storage.upsert_task(t_clean)
    await container.session_runner._finalize_task_status(
        t_clean, [], "No changes needed", coordinator_report={"summary": "No changes needed"}
    )
    assert t_clean.status == TaskStatus.COMPLETED
    assert t_clean.completion_report is not None
    assert t_clean.completion_report["awaiting_change_approval"] is False

    # 3. Dirty uncommitted files -> BLOCKED
    async def _verify_dirty(_task_id: str, *, auto_push: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            {
                "ok": False,
                "has_changes": True,
                "dirty_repos": ["docs"],
                "unpushed_repos": [],
                "repos": [{"repo": "docs", "branch": "wintermute/t_dirty", "commits": 0}],
                "blockers": ["docs: uncommitted changes present"],
            },
            [],
        )

    monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _verify_dirty)
    t_dirty = Task(
        id="t_dirty",
        title="Dirty changes",
        prompt="Edit docs",
        branch_name="wintermute/t_dirty",
        worktree_path=str(wt),
    )
    await container.storage.upsert_task(t_dirty)
    await container.session_runner._finalize_task_status(
        t_dirty, [], "Partial edits", coordinator_report={"summary": "Partial edits"}
    )
    assert t_dirty.status == TaskStatus.WAITING_FOR_INPUT
    assert t_dirty.pending_question
    assert "uncommitted changes present" in (t_dirty.error_message or "")


@pytest.mark.asyncio
async def test_approve_session_edge_and_failure_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.application.session_runner_service import ApprovalError
    from app.domain.models import SessionPullRequest, Task, TaskStatus

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    container = build_container(cfg)
    await container.initialize(sync_pricing=False)
    try:
        wt = tmp_path / "wt"
        wt.mkdir()
        task = Task(
            id="t_approve_edges",
            title="Approve edges",
            prompt="edit",
            status=TaskStatus.READY_FOR_REVIEW,
            branch_name="wintermute/t_approve_edges",
            worktree_path=str(wt),
        )
        await container.storage.upsert_task(task)

        # 1. Dirty worktree -> ApprovalError
        async def _verify_dirty(_tid: str, *, auto_push: bool = True):
            return (
                {
                    "ok": False,
                    "has_changes": True,
                    "dirty_repos": ["docs"],
                    "unpushed_repos": [],
                    "repos": [{"repo": "docs", "branch": task.branch_name, "commits": ["abc"]}],
                    "blockers": ["docs: uncommitted changes present"],
                },
                [],
            )

        monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _verify_dirty)
        with pytest.raises(ApprovalError, match="uncommitted changes"):
            await container.session_runner.approve_session(task.id)

        # 2. Push failure -> ApprovalError
        async def _verify_push_fail(_tid: str, *, auto_push: bool = True):
            return (
                {
                    "ok": False,
                    "has_changes": True,
                    "dirty_repos": [],
                    "unpushed_repos": ["docs"],
                    "repos": [{"repo": "docs", "branch": task.branch_name, "commits": ["abc"]}],
                    "blockers": ["docs: git push failed"],
                },
                [],
            )

        monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _verify_push_fail)
        with pytest.raises(ApprovalError, match="git push failed"):
            await container.session_runner.approve_session(task.id)

        # 3. Partial multi-repo PR failure -> ApprovalError
        async def _verify_two_repos(_tid: str, *, auto_push: bool = True):
            return (
                {
                    "ok": True,
                    "has_changes": True,
                    "dirty_repos": [],
                    "unpushed_repos": [],
                    "repos": [
                        {"repo": "docs", "branch": task.branch_name, "commits": ["abc"]},
                        {"repo": "packages", "branch": task.branch_name, "commits": ["def"]},
                    ],
                    "blockers": [],
                },
                [],
            )

        async def _partial_pr(repos=None, **_kwargs):
            # Only create PR for docs, leaving packages still pending
            await container.storage.upsert_session_pull_request(
                SessionPullRequest(
                    id="pr_docs",
                    task_id=task.id,
                    repo="docs",
                    owner="freeside-os",
                    gh_repo="docs",
                    number=10,
                    title="docs PR",
                    url="https://github.com/freeside-os/docs/pull/10",
                    branch=task.branch_name or "",
                )
            )
            return "Created PR for docs; failed for packages"

        monkeypatch.setattr(container.session_runner, "_verify_and_push_worktree", _verify_two_repos)
        monkeypatch.setattr(
            container.session_runner,
            "_make_create_pr_callback",
            lambda *_a, **_kw: _partial_pr,
        )
        with pytest.raises(ApprovalError, match="packages"):
            await container.session_runner.approve_session(task.id)

        # 4. Idempotent approval when PRs already exist for all modified repos
        await container.storage.upsert_session_pull_request(
            SessionPullRequest(
                id="pr_pkgs",
                task_id=task.id,
                repo="packages",
                owner="freeside-os",
                gh_repo="packages",
                number=11,
                title="packages PR",
                url="https://github.com/freeside-os/packages/pull/11",
                branch=task.branch_name or "",
            )
        )
        completed = await container.session_runner.approve_session(task.id)
        assert completed.status == TaskStatus.COMPLETED
    finally:
        container.shutdown()


@pytest.mark.asyncio
async def test_actions_job_url_parsing_and_log_excerpt() -> None:
    from app.adapters.outbound.github_pr import (
        fetch_github_actions_job_log_excerpt,
        parse_github_actions_job_url,
    )

    assert parse_github_actions_job_url(
        "https://github.com/freeside-os/docs/actions/runs/51985900732/job/160732779326"
    ) == ("freeside-os", "docs", 160732779326)
    assert parse_github_actions_job_url("https://github.com/freeside-os/docs/pull/3") is None

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/actions/jobs/160732779326/logs"):
            return httpx.Response(
                200,
                text=(
                    "2026-12-26T17:56:00.123Z Step 1 ok\n"
                    "2026-12-26T17:56:01.456Z ##[error]Link check failed\n"
                ),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    excerpt = await fetch_github_actions_job_log_excerpt(
        "freeside-os", "docs", 160732779326, token="ghp-test", transport=transport
    )
    assert "##[error]Link check failed" in excerpt
    assert "2026-12-26T" not in excerpt

    missing = await fetch_github_actions_job_log_excerpt(
        "freeside-os", "docs", 9999, token="ghp-test", transport=transport
    )
    assert missing == ""
