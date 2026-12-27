"""Pure, idempotent Session Reconciler, canonical SessionSnapshot, and pre-turn hygiene.

Single source of truth projection shared by:
- SessionScheduler (startup + periodic drift sweep)
- SessionRunnerService (turn entry, post-tool, turn exit, orchestrator ledger)
- Web Mission Control (routes_sessions.py)
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from app.application.ports import StoragePort, WorktreePort
from app.bootstrap.config import WintermuteConfig
from app.domain.models import (
    WORK_UNIT_LEDGER_MARKER,
    SessionPullRequest,
    Task,
    TaskStatus,
    WorkUnit,
    WorkUnitAttempt,
    WorkUnitStatus,
    utcnow_iso,
)
from app.domain.session_state_machine import normalize_session_status
from app.domain.work_unit_state_machine import (
    SATISFIED_DEPENDENCY_STATUSES,
    TERMINAL_WORK_UNIT_STATUSES,
    WorkUnitReadiness,
    compute_work_unit_readiness,
    normalize_work_unit_status,
    work_unit_lookup_key,
)


class BlockerKind(StrEnum):
    """Structured classification for session blockers."""

    WORK_UNIT_ESCALATED = "work_unit_escalated"
    WORK_UNIT_FAILED = "work_unit_failed"
    WORK_UNIT_BLOCKED_BY_UPSTREAM = "work_unit_blocked_by_upstream"
    WORK_UNIT_INCOMPLETE = "work_unit_incomplete"
    DIRTY_WORKTREE = "dirty_worktree"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class SessionBlocker:
    """Typed session blocker record with optional WorkUnit/repository context."""

    kind: BlockerKind
    message: str
    work_unit_id: str | None = None
    repo: str | None = None
    paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkUnitView:
    """Canonical reconciled projection of a single WorkUnit and its read-only attempt history."""

    work_unit: WorkUnit
    status: WorkUnitStatus
    readiness: WorkUnitReadiness
    unmet_deps: tuple[str, ...] = ()
    blocking_deps: tuple[str, ...] = ()
    attempts: tuple[WorkUnitAttempt, ...] = ()

    @property
    def key(self) -> str:
        return work_unit_lookup_key(self.work_unit)

    @property
    def display_status(self) -> str:
        """Canonical UI / ledger display label including derived dependency states."""
        if self.status == WorkUnitStatus.PENDING:
            if self.readiness == WorkUnitReadiness.BLOCKED_BY_UPSTREAM:
                return "BLOCKED"
            if self.readiness == WorkUnitReadiness.WAITING_ON_DEPS:
                return "WAITING"
        return self.status.value


@dataclass(slots=True)
class SessionSnapshot:
    """Single canonical reconciled view of a Session across SQLite + Git."""

    task: Task
    work_units: list[WorkUnitView] = field(default_factory=list)
    persisted_prs: list[SessionPullRequest] = field(default_factory=list)
    git_check: dict[str, Any] = field(default_factory=dict)
    pending_approval_repos: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    typed_blockers: list[SessionBlocker] = field(default_factory=list)
    reconciled_actions: list[str] = field(default_factory=list)

    @property
    def runnable_work_units(self) -> list[WorkUnit]:
        return [
            v.work_unit
            for v in self.work_units
            if v.readiness == WorkUnitReadiness.RUNNABLE
        ]

    @property
    def active_work_units(self) -> list[WorkUnit]:
        return [
            v.work_unit
            for v in self.work_units
            if v.readiness == WorkUnitReadiness.ACTIVE
        ]

    @property
    def escalated_work_units(self) -> list[WorkUnit]:
        return [
            v.work_unit
            for v in self.work_units
            if v.readiness == WorkUnitReadiness.ESCALATED
        ]

    @property
    def completed_work_units(self) -> list[WorkUnit]:
        return [
            v.work_unit
            for v in self.work_units
            if v.status in SATISFIED_DEPENDENCY_STATUSES
        ]

    @property
    def incomplete_work_units(self) -> list[WorkUnitView]:
        return [
            v
            for v in self.work_units
            if v.status not in TERMINAL_WORK_UNIT_STATUSES
        ]

    @property
    def all_work_units_terminal(self) -> bool:
        return bool(self.work_units) and len(self.incomplete_work_units) == 0

    @property
    def has_clean_commits_awaiting_review(self) -> bool:
        return bool(self.pending_approval_repos) and not self.dirty_repos

    @property
    def dirty_repos(self) -> list[str]:
        repos = self.git_check.get("repos") or []
        return [
            str(r.get("repo") or "")
            for r in repos
            if isinstance(r, dict) and r.get("dirty")
        ]


def _empty_git_check() -> dict[str, Any]:
    return {
        "has_changes": False,
        "all_committed": True,
        "repos": [],
        "blockers": [],
    }


def _extract_dirty_paths(repo_info: dict[str, Any]) -> tuple[str, ...]:
    """Extract dirty file paths reported in a git_check repo entry."""
    for key in ("uncommitted_files", "dirty_files"):
        raw = repo_info.get(key)
        if isinstance(raw, (list, tuple)):
            paths = [str(item).strip() for item in raw if str(item).strip()]
            if paths:
                return tuple(paths)
    raw_status = repo_info.get("status_lines")
    if isinstance(raw_status, (list, tuple)):
        paths = []
        for item in raw_status:
            line = str(item).rstrip()
            if not line.strip():
                continue
            if len(line) > 3 and line[2] == " ":
                paths.append(line[3:].strip())
            else:
                paths.append(line.strip())
        if paths:
            return tuple(paths)
    return ()


def _find_pending_approval_repos(
    git_check: dict[str, Any],
    prs: Sequence[SessionPullRequest],
) -> tuple[set[str], list[dict[str, Any]]]:
    pr_repos = {
        (p.repo or p.gh_repo or "").strip()
        for p in prs
        if (p.repo or p.gh_repo or "").strip()
    }
    pending: list[dict[str, Any]] = []
    for r in git_check.get("repos") or []:
        if not isinstance(r, dict):
            continue
        repo_name = str(r.get("repo") or "").strip()
        if not repo_name:
            continue
        if int(r.get("ahead_commits", 0) or 0) > 0 and not r.get("dirty"):
            if repo_name not in pr_repos:
                pending.append(r)
    return pr_repos, pending


def clean_stale_git_locks(
    worktree_path: str | Path | None,
    *,
    max_age_seconds: float = 300.0,
) -> list[str]:
    """Remove stale `.git/index.lock` files in a session worktree left by killed processes.

    Only removes lock files older than `max_age_seconds` (or any lock file when
    `max_age_seconds <= 0`) to avoid interfering with an active git subprocess.
    """
    if not worktree_path:
        return []
    root = Path(worktree_path)
    if not root.exists():
        return []

    removed: list[str] = []
    now = time.time()
    candidates: list[Path] = []
    root_git = root / ".git"
    if root_git.is_dir():
        candidates.append(root_git / "index.lock")

    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []

    for child in entries:
        if not child.is_dir():
            continue
        git_marker = child / ".git"
        if git_marker.is_dir():
            candidates.append(git_marker / "index.lock")
        elif git_marker.is_file():
            try:
                text = git_marker.read_text(encoding="utf-8", errors="ignore").strip()
                if text.startswith("gitdir:"):
                    git_dir = Path(text.split(":", 1)[1].strip())
                    if not git_dir.is_absolute():
                        git_dir = (child / git_dir).resolve()
                    candidates.append(git_dir / "index.lock")
            except OSError:
                continue

    for lock_path in candidates:
        try:
            if not lock_path.is_file():
                continue
            age = now - lock_path.stat().st_mtime
            if max_age_seconds <= 0 or age >= max_age_seconds:
                os.unlink(lock_path)
                removed.append(str(lock_path))
        except OSError:
            continue
    return removed


def format_snapshot_ledger(
    snapshot: SessionSnapshot,
    *,
    worktree_status: str = "",
) -> str:
    """Render the canonical WorkUnit Status Ledger for the orchestrator prompt."""
    lines = [WORK_UNIT_LEDGER_MARKER]
    if not snapshot.work_units:
        lines.append("- No WorkUnits created yet.")
    else:
        counts: dict[str, int] = {}
        for view in snapshot.work_units:
            st = view.display_status
            counts[st] = counts.get(st, 0) + 1
        rollup_parts = [f"{k}: {v}" for k, v in sorted(counts.items())]
        lines.append(
            f"**Rollup ({len(snapshot.work_units)} total):** " + ", ".join(rollup_parts)
        )
        for view in snapshot.work_units:
            wu = view.work_unit
            key_tag = f" key={wu.key}" if wu.key else ""
            target_tag = f"/{wu.target}" if wu.target else ""
            attempt_tag = f" attempt={wu.attempt}" if wu.attempt > 1 else ""
            commit_tag = f" commit={wu.commit_sha[:7]}" if wu.commit_sha else ""
            stage_tag = f" stage={wu.current_stage_name}" if wu.current_stage_name else ""
            dep_note = ""
            if view.blocking_deps:
                dep_note = f" [blocked_by={','.join(view.blocking_deps)}]"
            elif view.unmet_deps:
                dep_note = f" [waiting_on={','.join(view.unmet_deps)}]"
            pause_note = f" [pause_reason={wu.pause_reason}]" if wu.pause_reason and view.status == WorkUnitStatus.PAUSED else ""
            summary_snip = (wu.summary or "").replace("\n", " ").strip()
            if len(summary_snip) > 180:
                summary_snip = summary_snip[:177] + "..."
            summary_tag = f" — {summary_snip}" if summary_snip else ""
            lines.append(
                f"- `{wu.id}`{key_tag} [{view.display_status}]{attempt_tag}{stage_tag}{commit_tag}{dep_note}{pause_note} "
                f"(`{wu.domain}{target_tag}`): {wu.title}{summary_tag}"
            )
            if view.attempts:
                prev_bits = [
                    f"#{a.attempt}:{a.status}" + (f"@{a.stage_name}" if a.stage_name else "")
                    for a in view.attempts[-3:]
                ]
                lines.append(f"  - Prior attempts: {', '.join(prev_bits)}")

    if snapshot.pending_approval_repos:
        repo_list = ", ".join(
            f"{r.get('repo')} (+{r.get('ahead_commits', 0)} commit(s))"
            for r in snapshot.pending_approval_repos
        )
        lines.append(f"\nCommits awaiting user review/PR approval: {repo_list}")

    if snapshot.persisted_prs:
        pr_bits = [
            f"{p.repo or p.gh_repo}#{p.number} ({p.state}, checks={p.checks_status})"
            for p in snapshot.persisted_prs
        ]
        lines.append("Tracked PRs: " + ", ".join(pr_bits))

    if worktree_status.strip():
        lines.append(f"\n### Worktree Git Status\n{worktree_status.strip()}")
    return "\n".join(lines)


def build_guidance_question(
    blockers: Sequence[str],
    *,
    escalated_units: Sequence[WorkUnit] = (),
    typed_blockers: Sequence[SessionBlocker] = (),
) -> tuple[str, list[dict[str, Any]]]:
    """Synthesize a structured WAITING_FOR_INPUT prompt when a session needs operator guidance."""
    if escalated_units:
        wu_labels = ", ".join(
            f"`{wu.key or wu.id}` ({wu.domain}/{wu.target or 'general'})"
            for wu in escalated_units[:3]
        )
        q_text = (
            f"WorkUnit(s) {wu_labels} escalated and need your guidance to proceed: "
            + "; ".join(blockers[:3])
        )
    elif blockers:
        q_text = (
            "Session requires operator guidance before completing: "
            + "; ".join(blockers[:3])
        )
    else:
        q_text = "Session paused and requires operator guidance to continue."

    only_dirty_worktree = (
        not escalated_units
        and bool(typed_blockers)
        and all(b.kind == BlockerKind.DIRTY_WORKTREE for b in typed_blockers)
    )
    if only_dirty_worktree:
        options = [
            {"id": "discard_dirty", "text": "Discard unrelated uncommitted files and finalize"},
            {"id": "commit_dirty", "text": "Commit remaining changes and finalize"},
            {"id": "custom", "text": "Provide custom instructions (reply below)"},
        ]
    else:
        options = [
            {"id": "retry", "text": "Retry with guidance (reply below)"},
            {"id": "skip", "text": "Skip blocked WorkUnit(s) and finalize"},
            {"id": "abort", "text": "Cancel remaining work"},
        ]

    questions = [
        {
            "question": q_text,
            "options": options,
            "is_multi_select": False,
        }
    ]
    return q_text, questions


async def reconcile_session(
    task_id: str,
    *,
    storage: StoragePort,
    worktree: WorktreePort | None = None,
    config: WintermuteConfig | None = None,
    active_task_ids: Iterable[str] = (),
    inspect_git: bool = True,
    persist: bool = True,
) -> SessionSnapshot | None:
    """Pure, idempotent convergence of SQLite + Git state for a single session.

    Enforces:
    1. Orphan cleanup: RUNNING WorkUnits/SubagentRuns whose task_id is not in
       `active_task_ids` settle to PAUSED (pause_reason='shutdown') / INTERRUPTED.
    2. Legacy status normalization: BLOCKED sessions -> WAITING_FOR_INPUT.
    3. Live DAG readiness derivation from `depends_on` (never stored BLOCKED).
    4. Git-derived commit/dirty detection: paused/interrupted sessions whose WorkUnits
       are all terminal and have clean local commits ahead of base auto-converge to
       READY_FOR_REVIEW.
    """
    task = await storage.get_task(task_id)
    if task is None:
        return None

    active_set = set(active_task_ids)
    is_active_in_runtime = task.id in active_set
    actions: list[str] = []

    work_units = await storage.list_work_units(task.id)
    attempts = await storage.list_work_unit_attempts(task.id)
    attempts_by_wu: dict[str, list[WorkUnitAttempt]] = {}
    for att in attempts:
        attempts_by_wu.setdefault(att.work_unit_id, []).append(att)

    # 1. Orphan cleanup when no live asyncio execution owns this session.
    if persist and not is_active_in_runtime:
        for wu in work_units:
            norm = normalize_work_unit_status(wu.status)
            if norm == WorkUnitStatus.RUNNING:
                updated = await storage.patch_work_unit(
                    wu.id,
                    status=WorkUnitStatus.PAUSED,
                    pause_reason="shutdown",
                )
                if updated is not None:
                    wu.status = updated.status
                    wu.pause_reason = updated.pause_reason
                else:
                    wu.status = WorkUnitStatus.PAUSED.value
                    wu.pause_reason = "shutdown"
                actions.append(f"work_unit:{wu.id}:RUNNING->PAUSED")

        runs = await storage.list_subagent_runs(task.id)
        now_iso = utcnow_iso()
        for run in runs:
            if run.status == "RUNNING":
                run.status = "INTERRUPTED"
                run.completed_at = run.completed_at or now_iso
                await storage.upsert_subagent_run(run)
                actions.append(f"subagent_run:{run.id}:RUNNING->INTERRUPTED")

    # 2. Build canonical WorkUnitViews with live derived dependency readiness.
    views: list[WorkUnitView] = []
    for wu in work_units:
        norm = normalize_work_unit_status(wu.status)
        dep_state = compute_work_unit_readiness(wu, work_units)
        views.append(
            WorkUnitView(
                work_unit=wu,
                status=norm,
                readiness=dep_state.readiness,
                unmet_deps=dep_state.unmet_deps,
                blocking_deps=dep_state.blocking_deps,
                attempts=tuple(attempts_by_wu.get(wu.id, ())),
            )
        )

    # 3. Inspect git worktree & persisted PRs when requested.
    git_check = _empty_git_check()
    is_worktree_session = bool(task.worktree_path)
    if is_worktree_session and config is not None:
        try:
            is_worktree_session = (
                Path(task.worktree_path).resolve()  # type: ignore[arg-type]
                != config.workspace.workspace_root.resolve()
            )
        except OSError:
            is_worktree_session = bool(task.worktree_path)

    if inspect_git and worktree is not None and is_worktree_session:
        try:
            git_check = await worktree.verify_worktree_committed(task.id)
        except Exception:
            git_check = _empty_git_check()

    persisted_prs: list[SessionPullRequest] = []
    if hasattr(storage, "list_session_prs"):
        try:
            persisted_prs = await storage.list_session_prs(task.id)
        except Exception:
            persisted_prs = []

    _, pending_approval = _find_pending_approval_repos(git_check, persisted_prs)

    # 4. Compute canonical blockers (string + typed).
    blockers: list[str] = []
    typed_blockers: list[SessionBlocker] = []
    dirty_repo_names: set[str] = set()
    for r in git_check.get("repos") or []:
        if not isinstance(r, dict) or not r.get("dirty"):
            continue
        repo_name = str(r.get("repo") or "").strip()
        if repo_name in dirty_repo_names:
            continue
        dirty_paths = _extract_dirty_paths(r)
        msg = (
            f"Repository '{repo_name}' has uncommitted changes"
            if repo_name
            else "Worktree has uncommitted changes"
        )
        if dirty_paths:
            msg = f"{msg}: {', '.join(dirty_paths[:5])}"
        if repo_name:
            dirty_repo_names.add(repo_name)
        typed_blockers.append(
            SessionBlocker(
                kind=BlockerKind.DIRTY_WORKTREE,
                message=msg,
                repo=repo_name or None,
                paths=dirty_paths,
            )
        )

    for b in git_check.get("blockers") or []:
        b_str = str(b).strip()
        if not b_str or "not pushed" in b_str.lower():
            continue
        blockers.append(b_str)
        if "uncommitted" in b_str.lower():
            already_covered = any(
                repo_name and repo_name in b_str for repo_name in dirty_repo_names
            )
            if not already_covered:
                typed_blockers.append(
                    SessionBlocker(kind=BlockerKind.DIRTY_WORKTREE, message=b_str)
                )
        else:
            typed_blockers.append(SessionBlocker(kind=BlockerKind.OTHER, message=b_str))

    for v in views:
        if v.status in TERMINAL_WORK_UNIT_STATUSES:
            continue
        label = f"`{v.key}` ({v.work_unit.domain}/{v.work_unit.target or 'general'})"
        if v.status == WorkUnitStatus.ESCALATED:
            reason = (v.work_unit.summary or "escalated").strip()[:160]
            msg = f"WorkUnit {label} escalated: {reason}"
            blockers.append(msg)
            typed_blockers.append(
                SessionBlocker(
                    kind=BlockerKind.WORK_UNIT_ESCALATED,
                    message=msg,
                    work_unit_id=v.work_unit.id,
                )
            )
        elif v.status == WorkUnitStatus.FAILED:
            reason = (v.work_unit.summary or "failed").strip()[:160]
            msg = f"WorkUnit {label} failed: {reason}"
            blockers.append(msg)
            typed_blockers.append(
                SessionBlocker(
                    kind=BlockerKind.WORK_UNIT_FAILED,
                    message=msg,
                    work_unit_id=v.work_unit.id,
                )
            )
        elif v.readiness == WorkUnitReadiness.BLOCKED_BY_UPSTREAM:
            msg = f"WorkUnit {label} blocked by upstream: {', '.join(v.blocking_deps)}"
            blockers.append(msg)
            typed_blockers.append(
                SessionBlocker(
                    kind=BlockerKind.WORK_UNIT_BLOCKED_BY_UPSTREAM,
                    message=msg,
                    work_unit_id=v.work_unit.id,
                )
            )
        elif v.status in {WorkUnitStatus.PENDING, WorkUnitStatus.PAUSED}:
            msg = f"WorkUnit {label} is still {v.status.value}"
            blockers.append(msg)
            typed_blockers.append(
                SessionBlocker(
                    kind=BlockerKind.WORK_UNIT_INCOMPLETE,
                    message=msg,
                    work_unit_id=v.work_unit.id,
                )
            )

    # 5. Converge session status when not actively running in memory.
    if persist and not is_active_in_runtime:
        norm_task_status = normalize_session_status(task.status)
        all_terminal = bool(views) and all(
            v.status in TERMINAL_WORK_UNIT_STATUSES for v in views
        )
        dirty_repos = [
            str(r.get("repo") or "")
            for r in (git_check.get("repos") or [])
            if isinstance(r, dict) and r.get("dirty")
        ]

        if task.status == TaskStatus.RUNNING:
            # Orphaned RUNNING task with no active asyncio worker.
            if all_terminal and pending_approval and not dirty_repos:
                patched = await storage.patch_task(
                    task.id,
                    status=TaskStatus.READY_FOR_REVIEW,
                    error_message=None,
                )
                if patched is not None:
                    task = patched
                actions.append("task:RUNNING->READY_FOR_REVIEW")
            else:
                patched = await storage.patch_task(
                    task.id,
                    status=TaskStatus.PAUSED,
                )
                if patched is not None:
                    task = patched
                actions.append("task:RUNNING->PAUSED")
        elif task.status == TaskStatus.PAUSED and all_terminal and pending_approval and not dirty_repos:
            # Stopped/paused session that already finished all WorkUnits and committed cleanly!
            patched = await storage.patch_task(
                task.id,
                status=TaskStatus.READY_FOR_REVIEW,
                error_message=None,
            )
            if patched is not None:
                task = patched
            actions.append("task:PAUSED->READY_FOR_REVIEW")
        elif task.status == TaskStatus.BLOCKED or norm_task_status != task.status:
            q_text, q_payload = build_guidance_question(
                blockers,
                escalated_units=[
                    v.work_unit for v in views if v.readiness == WorkUnitReadiness.ESCALATED
                ],
                typed_blockers=typed_blockers,
            )
            patched = await storage.patch_task(
                task.id,
                status=TaskStatus.WAITING_FOR_INPUT,
                pending_question=task.pending_question or q_text,
                pending_interaction=task.pending_interaction or {"questions": q_payload},
            )
            if patched is not None:
                task = patched
            actions.append("task:BLOCKED->WAITING_FOR_INPUT")

    return SessionSnapshot(
        task=task,
        work_units=views,
        persisted_prs=persisted_prs,
        git_check=git_check,
        pending_approval_repos=pending_approval,
        blockers=blockers,
        typed_blockers=typed_blockers,
        reconciled_actions=actions,
    )
