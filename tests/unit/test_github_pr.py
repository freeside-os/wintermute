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

    holder: dict[str, Any] = {}
    on_create_pr = container.session_runner._make_create_pr_callback(task, report_holder=holder)
    on_complete = container.session_runner._make_complete_session_callback(
        task, report_holder=holder, create_pr_callback=on_create_pr
    )
    out = await on_complete(summary="docs: update guide", highlights="Updated guide")
    assert len(pr_calls) == 1
    assert "https://github.com/freeside-os/docs/pull/201" in out
    assert len(holder["pull_requests"]) == 1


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
    holder: dict[str, Any] = {}
    on_create_pr = container.session_runner._make_create_pr_callback(task, report_holder=holder)
    on_complete = container.session_runner._make_complete_session_callback(
        task, report_holder=holder, create_pr_callback=on_create_pr
    )
    out = await on_complete(summary="docs: update guide")
    assert "did not complete" in out
    assert "GITHUB_TOKEN" in out
    assert not holder.get("pull_requests")

