"""Application service for background GitHub PR watching and session dispatch."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.adapters.outbound.github_pr import (
    fetch_github_actions_job_log_excerpt,
    get_github_commit_status,
    get_github_pull_request,
    list_github_pr_check_runs,
    list_github_pr_issue_comments,
    list_github_pr_review_comments,
    list_github_pr_reviews,
    parse_github_actions_job_url,
    resolve_github_token,
)
from app.application.event_bus import EventBus
from app.application.ports import StoragePort
from app.application.scheduler import SessionScheduler
from app.bootstrap.config import WintermuteConfig
from app.domain.models import PullRequestState, SessionPullRequest, TaskStatus

logger = logging.getLogger(__name__)

_STARTUP_GRACE_SECONDS = 5.0
_MIN_POLL_INTERVAL_SECONDS = 5.0

_FAILING_CHECK_CONCLUSIONS = frozenset({"failure", "timed_out", "action_required"})
_PASSING_CHECK_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_PENDING_CHECK_STATUSES = frozenset({"queued", "in_progress"})
_FAILING_COMMIT_STATES = frozenset({"failure", "error"})
_SKIP_DISPATCH_TASK_STATUSES = frozenset(
    {TaskStatus.CANCELLED, TaskStatus.WAITING_FOR_INPUT}
)


@dataclass(slots=True)
class _PRUpdateBundle:
    pr: SessionPullRequest
    head_sha: str
    new_keys: list[str] = field(default_factory=list)
    failed_checks: list[dict[str, Any]] = field(default_factory=list)
    failed_statuses: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    review_comments: list[dict[str, Any]] = field(default_factory=list)
    issue_comments: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_events(self) -> bool:
        return bool(
            self.failed_checks
            or self.failed_statuses
            or self.reviews
            or self.review_comments
            or self.issue_comments
        )


def compute_checks_status(
    check_runs: list[dict[str, Any]],
    commit_status: dict[str, Any],
) -> str:
    """Compute aggregate PR checks status from check runs and commit statuses."""
    statuses = [
        st for st in (commit_status.get("statuses") or []) if isinstance(st, dict)
    ]

    has_failing = any(
        str(cr.get("conclusion") or "").lower() in _FAILING_CHECK_CONCLUSIONS
        for cr in check_runs
    ) or any(
        str(st.get("state") or "").lower() in _FAILING_COMMIT_STATES
        for st in statuses
    )
    if has_failing:
        return "failing"

    has_pending = any(
        str(cr.get("status") or "").lower() in _PENDING_CHECK_STATUSES
        for cr in check_runs
    ) or any(
        str(st.get("state") or "").lower() == "pending" for st in statuses
    )
    if has_pending:
        return "pending"

    if (check_runs or statuses) and all(
        str(cr.get("status") or "").lower() == "completed"
        and str(cr.get("conclusion") or "").lower() in _PASSING_CHECK_CONCLUSIONS
        for cr in check_runs
    ) and all(str(st.get("state") or "").lower() == "success" for st in statuses):
        return "passing"

    return "unknown"


def format_pr_watch_prompt(bundles: list[_PRUpdateBundle]) -> str:
    """Format new PR check failures, comments, and reviews into an actionable follow-up prompt."""
    lines: list[str] = [
        "GitHub Pull Request updates require your attention:",
        "",
    ]
    for bundle in bundles:
        pr = bundle.pr
        repo_prefix = f"{pr.repo} " if pr.repo else f"{pr.owner}/{pr.gh_repo} "
        title_part = f" — {pr.title}" if pr.title else ""
        lines.append(f"### {repo_prefix}PR #{pr.number}{title_part}")
        if pr.url:
            lines.append(f"- URL: {pr.url}")
        if pr.branch:
            lines.append(f"- Branch: `{pr.branch}` -> `{pr.base}`")
        if bundle.head_sha:
            lines.append(f"- Head SHA: `{bundle.head_sha[:12]}`")

        if bundle.failed_checks or bundle.failed_statuses:
            lines.append("")
            lines.append("**Failing Checks:**")
            for cr in bundle.failed_checks:
                conclusion = cr.get("conclusion") or "failure"
                name = cr.get("name") or "check"
                url = cr.get("html_url") or ""
                detail_parts = [p for p in (cr.get("title"), cr.get("summary")) if p]
                detail = " — ".join(detail_parts).strip()
                if len(detail) > 400:
                    detail = detail[:397] + "..."
                entry = f"- `{name}` ({conclusion})"
                if url:
                    entry += f" [{url}]"
                if detail:
                    entry += f": {detail}"
                lines.append(entry)
                excerpt = str(cr.get("log_excerpt") or "").strip()
                if excerpt:
                    lines.append("  ```text")
                    for log_ln in excerpt.splitlines():
                        lines.append(f"  {log_ln}")
                    lines.append("  ```")
            for st in bundle.failed_statuses:
                ctx = st.get("context") or "status"
                st_state = st.get("state") or "failure"
                desc = (st.get("description") or "").strip()
                url = st.get("target_url") or ""
                entry = f"- `{ctx}` ({st_state})"
                if url:
                    entry += f" [{url}]"
                if desc:
                    entry += f": {desc}"
                lines.append(entry)

        if bundle.reviews:
            lines.append("")
            lines.append("**PR Reviews:**")
            for rev in bundle.reviews:
                author = rev.get("author") or "reviewer"
                rev_state = rev.get("state") or "COMMENTED"
                body = (rev.get("body") or "").strip()
                url = rev.get("html_url") or ""
                entry = f"- **{author}** (`{rev_state}`)"
                if url:
                    entry += f" [{url}]"
                if body:
                    entry += f": {body}"
                lines.append(entry)

        if bundle.review_comments:
            lines.append("")
            lines.append("**Inline Review Comments:**")
            for rc in bundle.review_comments:
                author = rc.get("author") or "reviewer"
                path = rc.get("path") or ""
                line = rc.get("line")
                loc = f"`{path}:{line}`" if path and line else (f"`{path}`" if path else "")
                body = (rc.get("body") or "").strip()
                url = rc.get("html_url") or ""
                prefix = f"- **{author}**"
                if loc:
                    prefix += f" on {loc}"
                if url:
                    prefix += f" [{url}]"
                lines.append(f"{prefix}: {body}")

        if bundle.issue_comments:
            lines.append("")
            lines.append("**PR Comments:**")
            for ic in bundle.issue_comments:
                author = ic.get("author") or "commenter"
                body = (ic.get("body") or "").strip()
                url = ic.get("html_url") or ""
                entry = f"- **{author}**"
                if url:
                    entry += f" [{url}]"
                lines.append(f"{entry}: {body}")

        lines.append("")

    has_failing_checks = any(
        b.failed_checks or b.failed_statuses for b in bundles
    )
    lines.append(
        "Please investigate and address all failing checks and/or review feedback above, "
        "run the relevant tests/validations, commit your fixes, and push the updated branch."
    )
    if has_failing_checks:
        lines.append(
            "Note: If debugging a CI/workflow failure requires shell commands (`gh run view`, "
            "build tools, or linters), route the WorkUnit to a role with shell execution "
            "(e.g. `coder`/`troubleshooter`, or use `pipeline_template=\"standard\"` / `domain` "
            "appropriate for code changes — do not send shell-dependent CI debugging to `doc_writer`)."
        )
    return "\n".join(lines).strip()


def _collect_new_event(
    seen_keys: set[str],
    bundle: _PRUpdateBundle,
    key: str,
    target_list: list[dict[str, Any]],
    item: dict[str, Any],
) -> None:
    if key not in seen_keys:
        seen_keys.add(key)
        bundle.new_keys.append(key)
        target_list.append(item)


@dataclass(slots=True)
class PRWatchService:
    """Polls GitHub for open session PRs and dispatches failures/comments back to sessions."""

    config: WintermuteConfig
    storage: StoragePort
    scheduler: SessionScheduler
    event_bus: EventBus | None = None
    transport: httpx.AsyncBaseTransport | None = None
    _poll_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _periodic_task: asyncio.Task[Any] | None = field(
        default=None, init=False, repr=False
    )
    _missing_token_logged: bool = field(default=False, init=False, repr=False)

    def _resolve_token_or_skip(self) -> str | None:
        try:
            token = resolve_github_token()
        except RuntimeError:
            if not self._missing_token_logged:
                logger.info(
                    "PR watch skipped: GitHub token not configured "
                    "(set GITHUB_TOKEN or GITHUB_PAT)."
                )
                self._missing_token_logged = True
            return None
        self._missing_token_logged = False
        return token

    def _emit_pr_status_event(
        self,
        pr: SessionPullRequest,
        *,
        state: str,
        checks_status: str,
        head_sha: str,
    ) -> None:
        if self.event_bus is None:
            return
        self.event_bus.publish(
            pr.task_id,
            "PR_STATUS_UPDATED",
            {
                "pr_id": pr.id,
                "repo": pr.repo,
                "owner": pr.owner,
                "gh_repo": pr.gh_repo,
                "number": pr.number,
                "url": pr.url,
                "state": state,
                "checks_status": checks_status,
                "head_sha": head_sha,
            },
        )

    async def _persist_pr_update(
        self,
        pr: SessionPullRequest,
        *,
        new_state: str,
        checks_status: str | None,
        head_sha: str,
        new_title: str,
        new_base: str,
        new_url: str,
    ) -> tuple[SessionPullRequest, bool]:
        status_changed = (
            new_state != pr.state
            or (checks_status is not None and checks_status != pr.checks_status)
            or head_sha != pr.head_sha
        )
        if not (
            status_changed
            or new_title != pr.title
            or new_base != pr.base
            or new_url != pr.url
        ):
            return pr, False

        saved = await self.storage.update_session_pull_request_state(
            pr.id,
            state=new_state,
            checks_status=checks_status,
            head_sha=head_sha,
            title=new_title,
            base=new_base,
            url=new_url,
        )
        current_pr = saved if saved is not None else pr
        if status_changed:
            self._emit_pr_status_event(
                current_pr,
                state=current_pr.state,
                checks_status=current_pr.checks_status,
                head_sha=current_pr.head_sha,
            )
        return current_pr, True

    async def poll_once(
        self,
        *,
        task_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        """Poll open PRs once, persist state updates, and dispatch new failures/reviews."""
        async with self._poll_lock:
            token = self._resolve_token_or_skip()
            if token is None:
                return {
                    "skipped": True,
                    "reason": "missing_github_token",
                    "checked": 0,
                    "updated": 0,
                    "dispatched_sessions": 0,
                    "errors": 0,
                }

            if task_id is not None:
                prs = [
                    pr
                    for pr in await self.storage.list_session_pull_requests(task_id)
                    if pr.state == "open"
                ]
            else:
                prs = await self.storage.list_open_session_pull_requests()

            if not prs:
                return {
                    "skipped": False,
                    "checked": 0,
                    "updated": 0,
                    "dispatched_sessions": 0,
                    "errors": 0,
                }

            eff_transport = transport or self.transport
            api_base = self.config.pr_watch.api_base
            timeout = self.config.pr_watch.request_timeout_seconds

            checked = 0
            updated = 0
            errors = 0
            bundles_by_task: dict[str, list[_PRUpdateBundle]] = {}

            for pr in prs:
                if not pr.owner or not pr.gh_repo or pr.number <= 0:
                    continue
                checked += 1
                try:
                    pr_meta = await get_github_pull_request(
                        pr.owner,
                        pr.gh_repo,
                        pr.number,
                        token=token,
                        api_base=api_base,
                        timeout_seconds=timeout,
                        transport=eff_transport,
                    )
                    if pr_meta.get("merged"):
                        new_state = "merged"
                    elif (
                        str(pr_meta.get("state") or "").lower() == "closed"
                        or pr_meta.get("deleted")
                    ):
                        new_state = "closed"
                    else:
                        new_state = "open"

                    head_sha = str(pr_meta.get("head_sha") or "").strip() or pr.head_sha
                    new_title = str(pr_meta.get("title") or "").strip() or pr.title
                    new_base = str(pr_meta.get("base") or "").strip() or pr.base
                    new_url = str(pr_meta.get("url") or "").strip() or pr.url

                    if new_state != PullRequestState.OPEN:
                        _, did_update = await self._persist_pr_update(
                            pr,
                            new_state=new_state,
                            checks_status=None,
                            head_sha=head_sha,
                            new_title=new_title,
                            new_base=new_base,
                            new_url=new_url,
                        )
                        if did_update:
                            updated += 1
                        continue

                    if head_sha:
                        (
                            check_runs,
                            commit_status,
                            issue_comments,
                            review_comments,
                            reviews,
                        ) = await asyncio.gather(
                            list_github_pr_check_runs(
                                pr.owner,
                                pr.gh_repo,
                                head_sha,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            ),
                            get_github_commit_status(
                                pr.owner,
                                pr.gh_repo,
                                head_sha,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            ),
                            list_github_pr_issue_comments(
                                pr.owner,
                                pr.gh_repo,
                                pr.number,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            ),
                            list_github_pr_review_comments(
                                pr.owner,
                                pr.gh_repo,
                                pr.number,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            ),
                            list_github_pr_reviews(
                                pr.owner,
                                pr.gh_repo,
                                pr.number,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            ),
                        )
                    else:
                        check_runs = []
                        commit_status = {"state": "", "statuses": []}
                        issue_comments, review_comments, reviews = await asyncio.gather(
                            list_github_pr_issue_comments(
                                pr.owner,
                                pr.gh_repo,
                                pr.number,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            ),
                            list_github_pr_review_comments(
                                pr.owner,
                                pr.gh_repo,
                                pr.number,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            ),
                            list_github_pr_reviews(
                                pr.owner,
                                pr.gh_repo,
                                pr.number,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            ),
                        )

                    checks_status = compute_checks_status(check_runs, commit_status)
                    current_pr, did_update = await self._persist_pr_update(
                        pr,
                        new_state=new_state,
                        checks_status=checks_status,
                        head_sha=head_sha,
                        new_title=new_title,
                        new_base=new_base,
                        new_url=new_url,
                    )
                    if did_update:
                        updated += 1

                    seen_keys = set(current_pr.dispatched_event_keys)
                    bundle = _PRUpdateBundle(pr=current_pr, head_sha=head_sha)

                    if head_sha:
                        for cr in check_runs:
                            conclusion = str(cr.get("conclusion") or "").lower()
                            if conclusion not in _FAILING_CHECK_CONCLUSIONS:
                                continue
                            _collect_new_event(
                                seen_keys,
                                bundle,
                                f"check_run:{cr.get('id')}:{head_sha}",
                                bundle.failed_checks,
                                cr,
                            )

                        for st in commit_status.get("statuses") or []:
                            if not isinstance(st, dict):
                                continue
                            st_state = str(st.get("state") or "").lower()
                            if st_state not in _FAILING_COMMIT_STATES:
                                continue
                            _collect_new_event(
                                seen_keys,
                                bundle,
                                f"commit_status:{st.get('id')}:{head_sha}",
                                bundle.failed_statuses,
                                st,
                            )

                    for ic in issue_comments:
                        if not str(ic.get("body") or "").strip():
                            continue
                        _collect_new_event(
                            seen_keys,
                            bundle,
                            f"issue_comment:{ic.get('id')}",
                            bundle.issue_comments,
                            ic,
                        )

                    for rc in review_comments:
                        if not str(rc.get("body") or "").strip():
                            continue
                        _collect_new_event(
                            seen_keys,
                            bundle,
                            f"review_comment:{rc.get('id')}",
                            bundle.review_comments,
                            rc,
                        )

                    for rev in reviews:
                        rev_state = str(rev.get("state") or "").upper()
                        rev_body = str(rev.get("body") or "").strip()
                        if rev_state == "PENDING":
                            continue
                        if not rev_body and rev_state != "CHANGES_REQUESTED":
                            continue
                        _collect_new_event(
                            seen_keys,
                            bundle,
                            f"review:{rev.get('id')}",
                            bundle.reviews,
                            rev,
                        )

                    if bundle.has_events:
                        for cr in bundle.failed_checks[:3]:
                            parsed_job = parse_github_actions_job_url(
                                str(cr.get("html_url") or "")
                            )
                            if parsed_job is None:
                                continue
                            j_owner, j_repo, job_id = parsed_job
                            excerpt = await fetch_github_actions_job_log_excerpt(
                                j_owner,
                                j_repo,
                                job_id,
                                token=token,
                                api_base=api_base,
                                timeout_seconds=timeout,
                                transport=eff_transport,
                            )
                            if excerpt:
                                cr["log_excerpt"] = excerpt
                        bundles_by_task.setdefault(current_pr.task_id, []).append(
                            bundle
                        )
                except Exception as exc:
                    errors += 1
                    logger.warning(
                        "PR watch failed polling %s/%s#%s for session %s: %s",
                        pr.owner,
                        pr.gh_repo,
                        pr.number,
                        pr.task_id,
                        exc,
                    )

            dispatched_sessions = 0
            for owner_task_id, task_bundles in bundles_by_task.items():
                task = await self.storage.get_task(owner_task_id)
                if task is None or task.status in _SKIP_DISPATCH_TASK_STATUSES:
                    continue
                prompt = format_pr_watch_prompt(task_bundles)
                try:
                    await self.scheduler.send_message(owner_task_id, prompt)
                except Exception as exc:
                    errors += 1
                    logger.warning(
                        "PR watch failed dispatching updates to session %s: %s",
                        owner_task_id,
                        exc,
                    )
                    continue
                for b in task_bundles:
                    if b.new_keys:
                        await self.storage.mark_pr_events_dispatched(
                            b.pr.id, b.new_keys
                        )
                dispatched_sessions += 1
                if self.event_bus is not None:
                    self.event_bus.publish(
                        owner_task_id,
                        "PR_EVENTS_DISPATCHED",
                        {
                            "task_id": owner_task_id,
                            "pr_numbers": [b.pr.number for b in task_bundles],
                            "event_count": sum(len(b.new_keys) for b in task_bundles),
                        },
                    )

            return {
                "skipped": False,
                "checked": checked,
                "updated": updated,
                "dispatched_sessions": dispatched_sessions,
                "errors": errors,
            }

    async def refresh_session_prs(
        self,
        task_id: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        """On-demand poll of all open PRs belonging to a single session."""
        return await self.poll_once(task_id=task_id, transport=transport)

    async def start_periodic_loop(self) -> None:
        """Start the background periodic GitHub PR watch loop."""
        if not self.config.pr_watch.enabled:
            return
        if self._periodic_task is not None and not self._periodic_task.done():
            return

        async def _loop() -> None:
            await asyncio.sleep(_STARTUP_GRACE_SECONDS)
            while True:
                try:
                    await self.poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Periodic PR watch iteration failed: %s", exc)
                await asyncio.sleep(
                    max(_MIN_POLL_INTERVAL_SECONDS, float(self.config.pr_watch.interval_seconds))
                )

        self._periodic_task = asyncio.create_task(
            _loop(),
            name="wintermute-pr-watch-periodic",
        )

    async def stop_periodic_loop(self) -> None:
        """Cancel the periodic PR watch loop."""
        if self._periodic_task is not None and not self._periodic_task.done():
            self._periodic_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._periodic_task
        self._periodic_task = None
