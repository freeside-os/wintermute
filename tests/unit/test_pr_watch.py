"""Unit tests for PR watching storage, config, and PRWatchService polling."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app.application.pr_watch_service import PRWatchService
from app.bootstrap.config import PRWatchConfig, load_config
from app.bootstrap.container import build_container
from app.domain.models import SessionPullRequest, Task, TaskStatus
from tests.helpers import DEFAULT_TOML_PATH


@pytest.mark.asyncio
async def test_session_pull_requests_crud_and_cascade_delete(tmp_path: Path) -> None:
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(cfg)
    await container.storage.initialize()
    task = Task(
        id="task-pr-crud",
        title="PR watch CRUD",
        prompt="do work",
        domain="wintermute",
        target="wintermute",
    )
    await container.storage.upsert_task(task)
    pr = await container.storage.upsert_session_pull_request(
        SessionPullRequest(
            id="pr-crud-101",
            task_id=task.id,
            repo="wintermute",
            owner="freeside-os",
            gh_repo="wintermute",
            number=101,
            url="https://github.com/freeside-os/wintermute/pull/101",
            title="feat: add pr watch",
            state="open",
            branch="wintermute/session_1",
            base="main",
            head_sha="sha-1",
        )
    )
    assert pr.number == 101
    assert pr.state == "open"
    assert pr.dispatched_event_keys == []

    listed = await container.storage.list_session_pull_requests(task.id)
    assert len(listed) == 1
    assert listed[0].id == pr.id

    open_prs = await container.storage.list_open_session_pull_requests()
    assert len(open_prs) == 1

    await container.storage.mark_pr_events_dispatched(
        pr.id,
        ["check:1", "comment:2"],
    )
    listed_after = await container.storage.list_session_pull_requests(task.id)
    assert set(listed_after[0].dispatched_event_keys) == {"check:1", "comment:2"}

    await container.storage.update_session_pull_request_state(pr.id, state="merged")
    assert await container.storage.list_open_session_pull_requests() == []

    # Persistence survives scheduler.send_message() clearing completion_report
    task.status = TaskStatus.COMPLETED
    task.completion_report = {"summary": "done", "pull_requests": [{"number": 101}]}
    await container.storage.upsert_task(task)
    await container.scheduler.send_message(task.id, "follow up")
    reloaded_task = await container.storage.get_task(task.id)
    assert reloaded_task is not None
    assert reloaded_task.completion_report is None
    assert len(await container.storage.list_session_pull_requests(task.id)) == 1

    # Cascade/cleanup on delete_task
    await container.storage.delete_task(task.id)
    assert await container.storage.list_session_pull_requests(task.id) == []


def test_pr_watch_config_defaults_and_toml_parsing(tmp_path: Path) -> None:
    defaults = PRWatchConfig()
    assert defaults.enabled is True
    assert defaults.interval_seconds == 60.0
    assert defaults.request_timeout_seconds == 10.0

    toml_file = tmp_path / "custom.toml"
    toml_file.write_text(
        """
[pr_watch]
enabled = false
interval_seconds = 30.0
request_timeout_seconds = 5.0
""",
        encoding="utf-8",
    )
    cfg = load_config(workspace_root=tmp_path, default_toml_path=toml_file)
    assert cfg.pr_watch.enabled is False
    assert cfg.pr_watch.interval_seconds == 30.0
    assert cfg.pr_watch.request_timeout_seconds == 5.0


@pytest.mark.asyncio
async def test_pr_watch_poll_once_dispatches_and_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-test")
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(cfg)
    await container.storage.initialize()
    task = Task(
        id="task-pr-poll",
        title="PR watch poll",
        prompt="do work",
        domain="wintermute",
        target="wintermute",
    )
    await container.storage.upsert_task(task)
    task.status = TaskStatus.COMPLETED
    await container.storage.upsert_task(task)
    await container.storage.upsert_session_pull_request(
        SessionPullRequest(
            id="pr-poll-42",
            task_id=task.id,
            repo="wintermute",
            owner="freeside-os",
            gh_repo="wintermute",
            number=42,
            url="https://github.com/freeside-os/wintermute/pull/42",
            title="feat: pr watch",
            state="open",
            branch="wintermute/session_1",
            base="main",
            head_sha="sha-abc",
        )
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls/42"):
            return httpx.Response(
                200,
                json={
                    "number": 42,
                    "html_url": "https://github.com/freeside-os/wintermute/pull/42",
                    "title": "feat: pr watch",
                    "state": "open",
                    "merged": False,
                    "head": {"sha": "sha-abc"},
                },
            )
        if path.endswith("/commits/sha-abc/check-runs"):
            return httpx.Response(
                200,
                json={
                    "check_runs": [
                        {
                            "id": 11,
                            "name": "pytest",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": "https://github.com/freeside-os/wintermute/runs/11",
                            "output": {"title": "1 failed", "summary": "boom"},
                        }
                    ]
                },
            )
        if path.endswith("/commits/sha-abc/status"):
            return httpx.Response(
                200,
                json={
                    "state": "failure",
                    "statuses": [
                        {
                            "id": 22,
                            "context": "ci/lint",
                            "state": "failure",
                            "description": "ruff failed",
                            "target_url": "https://ci.example.com/22",
                        }
                    ],
                },
            )
        if path.endswith("/issues/42/comments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 33,
                        "user": {"login": "alice"},
                        "body": "Please add a test",
                        "html_url": "https://github.com/freeside-os/wintermute/pull/42#issuecomment-33",
                        "created_at": "2026-12-01T10:00:00Z",
                    }
                ],
            )
        if path.endswith("/pulls/42/comments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 44,
                        "user": {"login": "bob"},
                        "body": "Rename variable",
                        "path": "app/main.py",
                        "line": 10,
                        "html_url": "https://github.com/freeside-os/wintermute/pull/42#discussion_r44",
                        "created_at": "2026-12-01T10:01:00Z",
                    }
                ],
            )
        if path.endswith("/pulls/42/reviews"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 55,
                        "user": {"login": "carol"},
                        "state": "CHANGES_REQUESTED",
                        "body": "Fix CI and comments",
                        "html_url": "https://github.com/freeside-os/wintermute/pull/42#pullrequestreview-55",
                        "submitted_at": "2026-12-01T10:02:00Z",
                    }
                ],
            )
        return httpx.Response(404)

    mock_send = AsyncMock()
    mock_scheduler = AsyncMock()
    mock_scheduler.send_message = mock_send

    service = PRWatchService(
        storage=container.storage,
        scheduler=mock_scheduler,
        config=cfg,
        transport=httpx.MockTransport(_handler),
    )
    await service.poll_once()
    assert mock_send.await_count == 1
    sent_task_id, sent_msg = mock_send.await_args.args[:2]
    assert sent_task_id == task.id
    assert "pytest" in sent_msg
    assert "ci/lint" in sent_msg
    assert "Please add a test" in sent_msg
    assert "Rename variable" in sent_msg
    assert "Fix CI and comments" in sent_msg

    # Second poll with identical responses must NOT re-dispatch
    await service.poll_once()
    assert mock_send.await_count == 1


@pytest.mark.asyncio
async def test_pr_watch_updates_merged_closed_404_and_skips_inactive_or_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(cfg)
    await container.storage.initialize()
    try:
        task_active = Task(
            id="task-pr-active",
            title="Active task",
            prompt="work",
            domain="wintermute",
            target="wintermute",
        )
        await container.storage.upsert_task(task_active)
        task_active.status = TaskStatus.COMPLETED
        await container.storage.upsert_task(task_active)

        task_cancelled = Task(
            id="task-pr-cancelled",
            title="Cancelled task",
            prompt="work",
            domain="wintermute",
            target="wintermute",
        )
        task_cancelled.status = TaskStatus.CANCELLED
        await container.storage.upsert_task(task_cancelled)

        pr_merged = await container.storage.upsert_session_pull_request(
            SessionPullRequest(
                id="pr-1",
                task_id=task_active.id,
                repo="r1",
                owner="freeside-os",
                gh_repo="r1",
                number=1,
                url="https://github.com/freeside-os/r1/pull/1",
                title="PR 1",
                state="open",
                branch="b1",
                base="main",
                head_sha="sha1",
            )
        )
        pr_404 = await container.storage.upsert_session_pull_request(
            SessionPullRequest(
                id="pr-2",
                task_id=task_active.id,
                repo="r2",
                owner="freeside-os",
                gh_repo="r2",
                number=2,
                url="https://github.com/freeside-os/r2/pull/2",
                title="PR 2",
                state="open",
                branch="b2",
                base="main",
                head_sha="sha2",
            )
        )
        pr_cancelled = await container.storage.upsert_session_pull_request(
            SessionPullRequest(
                id="pr-3",
                task_id=task_cancelled.id,
                repo="r3",
                owner="freeside-os",
                gh_repo="r3",
                number=3,
                url="https://github.com/freeside-os/r3/pull/3",
                title="PR 3",
                state="open",
                branch="b3",
                base="main",
                head_sha="sha3",
            )
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/pulls/1"):
                return httpx.Response(
                    200,
                    json={
                        "number": 1,
                        "html_url": "https://github.com/freeside-os/r1/pull/1",
                        "title": "PR 1",
                        "state": "closed",
                        "merged": True,
                        "head": {"sha": "sha1"},
                    },
                )
            if path.endswith("/pulls/2"):
                return httpx.Response(404, json={"message": "Not Found"})
            if path.endswith("/pulls/3"):
                return httpx.Response(
                    200,
                    json={
                        "number": 3,
                        "html_url": "https://github.com/freeside-os/r3/pull/3",
                        "title": "PR 3",
                        "state": "open",
                        "merged": False,
                        "head": {"sha": "sha3"},
                    },
                )
            if path.endswith("/issues/3/comments"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 99,
                            "user": {"login": "alice"},
                            "body": "Should not dispatch to cancelled task",
                            "html_url": "https://github.com/freeside-os/r3/pull/3#issuecomment-99",
                            "created_at": "2026-12-01T10:00:00Z",
                        }
                    ],
                )
            if path.endswith("/check-runs"):
                return httpx.Response(200, json={"check_runs": []})
            if path.endswith("/status"):
                return httpx.Response(200, json={"state": "success", "statuses": []})
            return httpx.Response(200, json=[])

        mock_send = AsyncMock()
        mock_scheduler = AsyncMock()
        mock_scheduler.send_message = mock_send

        service = PRWatchService(
            storage=container.storage,
            scheduler=mock_scheduler,
            config=cfg,
            transport=httpx.MockTransport(_handler),
        )

        # 1. Without GITHUB_TOKEN: skips cleanly
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_PAT", raising=False)
        await service.poll_once()
        assert mock_send.await_count == 0
        assert len(await container.storage.list_open_session_pull_requests()) == 3

        # 2. With GITHUB_TOKEN: updates merged/404, skips dispatching for CANCELLED task
        monkeypatch.setenv("GITHUB_TOKEN", "ghp-test")
        await service.poll_once()
        assert mock_send.await_count == 0

        active_prs = {p.id: p for p in await container.storage.list_session_pull_requests(task_active.id)}
        assert active_prs[pr_merged.id].state == "merged"
        assert active_prs[pr_404.id].state == "closed"

        cancelled_prs = await container.storage.list_session_pull_requests(task_cancelled.id)
        assert cancelled_prs[0].id == pr_cancelled.id
        assert cancelled_prs[0].dispatched_event_keys == []
    finally:
        container.shutdown()


@pytest.mark.asyncio
async def test_delete_session_blocked_while_pr_open_and_succeeds_after_merged_or_closed(
    tmp_path: Path,
) -> None:
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(cfg)
    await container.storage.initialize()

    task = Task(
        id="task-pr-del-guard",
        title="PR delete guard",
        prompt="work",
        domain="wintermute",
        target="wintermute",
        conversation_id="conv-del-guard",
    )
    await container.storage.upsert_task(task)
    cfg.workspace.sessions_dir.mkdir(parents=True, exist_ok=True)
    sdk_db = cfg.workspace.sessions_dir / f"{task.conversation_id}.db"
    sdk_db.write_text("dummy", encoding="utf-8")

    open_pr = await container.storage.upsert_session_pull_request(
        SessionPullRequest(
            id="pr-del-open",
            task_id=task.id,
            repo="wintermute",
            owner="freeside-os",
            gh_repo="wintermute",
            number=77,
            url="https://github.com/freeside-os/wintermute/pull/77",
            title="feat: pending pr",
            state="open",
            branch="wintermute/del-guard",
            base="main",
            head_sha="sha-open",
        )
    )
    await container.storage.upsert_session_pull_request(
        SessionPullRequest(
            id="pr-del-merged",
            task_id=task.id,
            repo="docs",
            owner="freeside-os",
            gh_repo="docs",
            number=8,
            url="https://github.com/freeside-os/docs/pull/8",
            title="docs: already merged",
            state="merged",
            branch="docs/del-guard",
            base="main",
            head_sha="sha-merged",
        )
    )

    with pytest.raises(ValueError, match="wintermute#77"):
        await container.session_runner.delete_session(task.id, cleanup_worktree=False)

    # SDK file and task record must remain intact when deletion is blocked
    assert sdk_db.exists()
    assert await container.storage.get_task(task.id) is not None

    # Once all linked PRs are closed or merged, deletion succeeds
    await container.storage.update_session_pull_request_state(open_pr.id, state="closed")
    deleted = await container.session_runner.delete_session(task.id, cleanup_worktree=False)
    assert deleted.id == task.id
    assert not sdk_db.exists()
    assert await container.storage.get_task(task.id) is None


@pytest.mark.asyncio
async def test_pr_watch_embeds_actions_job_log_excerpt_and_routing_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-test")
    cfg = load_config(workspace_root=tmp_path, default_toml_path=DEFAULT_TOML_PATH)
    container = build_container(cfg)
    await container.storage.initialize()

    task = Task(
        id="task-pr-logs",
        title="PR watch logs",
        prompt="docs work",
        domain="docs",
        target="docs",
    )
    await container.storage.upsert_task(task)
    task.status = TaskStatus.COMPLETED
    await container.storage.upsert_task(task)
    await container.storage.upsert_session_pull_request(
        SessionPullRequest(
            id="pr-logs-3",
            task_id=task.id,
            repo="docs",
            owner="freeside-os",
            gh_repo="docs",
            number=3,
            url="https://github.com/freeside-os/docs/pull/3",
            title="docs: extra group",
            state="open",
            branch="wintermute/session_1",
            base="main",
            head_sha="sha-docs",
        )
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls/3"):
            return httpx.Response(
                200,
                json={
                    "number": 3,
                    "html_url": "https://github.com/freeside-os/docs/pull/3",
                    "title": "docs: extra group",
                    "state": "open",
                    "merged": False,
                    "head": {"sha": "sha-docs"},
                },
            )
        if path.endswith("/commits/sha-docs/check-runs"):
            return httpx.Response(
                200,
                json={
                    "check_runs": [
                        {
                            "id": 99,
                            "name": "validate",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": "https://github.com/freeside-os/docs/actions/runs/51985/job/160732",
                            "output": {"title": "", "summary": ""},
                        }
                    ]
                },
            )
        if path.endswith("/actions/jobs/160732/logs"):
            return httpx.Response(
                200,
                text=(
                    "2026-12-26T17:56:00Z Running lychee\n"
                    "2026-12-26T17:56:01Z ##[error]Cannot resolve /docs/guide in _site\n"
                    "2026-12-26T17:56:02Z Process completed with exit code 2.\n"
                ),
            )
        if path.endswith("/commits/sha-docs/status"):
            return httpx.Response(200, json={"state": "success", "statuses": []})
        if path.endswith("/issues/3/comments") or path.endswith("/pulls/3/comments") or path.endswith("/pulls/3/reviews"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    mock_send = AsyncMock()
    mock_scheduler = AsyncMock()
    mock_scheduler.send_message = mock_send

    service = PRWatchService(
        storage=container.storage,
        scheduler=mock_scheduler,
        config=cfg,
        transport=httpx.MockTransport(_handler),
    )
    await service.poll_once()
    assert mock_send.await_count == 1
    sent_msg = mock_send.await_args.args[1]
    assert "Cannot resolve /docs/guide in _site" in sent_msg
    assert "do not send shell-dependent CI debugging to `doc_writer`" in sent_msg

