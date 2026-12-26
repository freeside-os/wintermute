"""HTTP, HTMX, and SSE routes for Mission Control sessions, WorkUnits, HITL, and diff review."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
from collections.abc import AsyncIterable, Sequence
from pathlib import Path
from typing import Any

from blacksheep import Application, Content, Cookie, CookieSameSiteMode, Request, Response, redirect
from blacksheep import json as json_response
from blacksheep.server.sse import ServerSentEvent, ServerSentEventsResponse
from jinja2 import Environment

from app.adapters.inbound.web.http import (
    as_bool as _as_bool,
)
from app.adapters.inbound.web.http import (
    htmx_trigger,
)
from app.adapters.inbound.web.http import (
    parse_body as _parse_body,
)
from app.adapters.inbound.web.http import (
    query_param as _query_param,
)
from app.adapters.inbound.web.rendering import _strip_ledger, is_htmx, render_template
from app.adapters.inbound.web.security import (
    AUTH_COOKIE_NAME,
    safe_resolve_under,
    sign_auth_cookie,
    validate_safe_id,
)
from app.application.attachments import (
    AttachmentValidationError,
    ValidatedUpload,
    validate_image_uploads,
)
from app.application.session_runner_service import ApprovalError, OpenPullRequestsError
from app.bootstrap.config import ModelProfile
from app.bootstrap.container import AppContainer
from app.domain.cost import TokenUsage
from app.domain.models import (
    DEFAULT_PLAN_APPROVE_CHOICE,
    AgentRole,
    StageKind,
    TaskStatus,
    default_branch_name,
    utcnow_iso,
)


async def _parse_body_and_uploads(
    request: Request,
) -> tuple[dict[str, Any], list[ValidatedUpload]]:
    ct = request.content_type() or b""
    if b"multipart/form-data" in ct.lower():
        parts = await request.multipart()
        body: dict[str, Any] = {}
        raw_uploads: list[tuple[str | None, str | None, bytes]] = []
        for part in parts or []:
            name = (
                part.name.decode("utf-8", errors="replace")
                if isinstance(part.name, bytes)
                else (part.name or "")
            )
            file_name = (
                part.file_name.decode("utf-8", errors="replace")
                if isinstance(part.file_name, bytes)
                else part.file_name
            )
            part_ct = (
                part.content_type.decode("utf-8", errors="replace")
                if isinstance(part.content_type, bytes)
                else part.content_type
            )
            data = part.data if isinstance(part.data, bytes) else bytes(part.data or b"")
            if file_name is not None:
                if not file_name and not data:
                    continue
                raw_uploads.append((file_name or None, part_ct, data))
            elif name:
                val = data.decode("utf-8", errors="replace")
                if name in body:
                    existing = body[name]
                    if isinstance(existing, list):
                        existing.append(val)
                    else:
                        body[name] = [existing, val]
                else:
                    body[name] = val
        uploads = validate_image_uploads(raw_uploads) if raw_uploads else []
        return body, uploads
    return await _parse_body(request), []


def _extract_last_event_id(request: Request) -> int:
    raw_hdr = request.get_first_header(b"last-event-id")
    raw = raw_hdr.decode("utf-8", errors="replace").strip() if raw_hdr else ""
    if not raw:
        raw = _query_param(request, "since", "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _extract_task_prs(
    task: Any,
    persisted_prs: Sequence[Any] = (),
) -> list[dict[str, Any]]:
    """Extract normalized pull-request link dicts from persisted PRs and completion report."""
    prs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in persisted_prs:
        d = p.to_dict() if hasattr(p, "to_dict") else (dict(p) if isinstance(p, dict) else {})
        url = str(d.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        prs.append(
            {
                "id": d.get("id", ""),
                "url": url,
                "repo": str(d.get("repo") or "").strip(),
                "owner": str(d.get("owner") or "").strip(),
                "gh_repo": str(d.get("gh_repo") or "").strip(),
                "number": d.get("number"),
                "title": str(d.get("title") or "").strip(),
                "branch": str(d.get("branch") or "").strip(),
                "base": str(d.get("base") or "main").strip(),
                "state": str(d.get("state") or "open").strip(),
                "checks_status": str(d.get("checks_status") or "unknown").strip(),
                "head_sha": str(d.get("head_sha") or "").strip(),
            }
        )
    report = getattr(task, "completion_report", None)
    if not isinstance(report, dict):
        return prs
    for item in report.get("pull_requests") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        prs.append(
            {
                "url": url,
                "repo": str(item.get("repo") or "").strip(),
                "number": item.get("number"),
                "title": str(item.get("title") or "").strip(),
                "state": str(item.get("state") or "open").strip(),
                "checks_status": str(item.get("checks_status") or "unknown").strip(),
            }
        )
    fallback_url = str(report.get("pr_url") or "").strip()
    if fallback_url and fallback_url not in seen:
        prs.append(
            {
                "url": fallback_url,
                "repo": "",
                "number": None,
                "title": "",
                "state": "open",
                "checks_status": "unknown",
            }
        )
    return prs


def _pr_state_counts(prs: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Count open, merged, and closed pull requests from normalized PR dicts."""
    open_count = 0
    merged_count = 0
    closed_count = 0
    for pr in prs:
        state = str(pr.get("state") or "open").strip().lower()
        if state == "merged":
            merged_count += 1
        elif state == "closed":
            closed_count += 1
        else:
            open_count += 1
    return {
        "open_pr_count": open_count,
        "merged_pr_count": merged_count,
        "closed_pr_count": closed_count,
    }


def _attachment_to_dict(att: Any) -> dict[str, Any]:
    return {
        "id": att.id,
        "task_id": att.task_id,
        "message_id": att.message_id,
        "filename": att.filename,
        "mime_type": att.mime_type,
        "size_bytes": att.size_bytes,
        "created_at": att.created_at,
        "url": f"/api/sessions/{att.task_id}/attachments/{att.id}",
    }


def _task_to_dict(
    task: Any,
    *,
    msg_count: int = 0,
    wu_count: int = 0,
    total_usd: float = 0.0,
    persisted_prs: Sequence[Any] = (),
) -> dict[str, Any]:
    pull_requests = _extract_task_prs(task, persisted_prs=persisted_prs)
    pr_counts = _pr_state_counts(pull_requests)
    return {
        "id": task.id,
        "title": task.title,
        "prompt": task.prompt,
        "status": task.status.value,
        "mode": task.mode,
        "domain": task.domain,
        "target": task.target,
        "pipeline_template": task.pipeline_template,
        "conversation_id": task.conversation_id,
        "worktree_path": task.worktree_path,
        "branch_name": task.branch_name,
        "touched_repos": list(task.touched_repos),
        "max_usd": task.max_usd,
        "extra_usd_granted": task.extra_usd_granted,
        "review_gate": task.review_gate,
        "plan_mode": task.plan_mode,
        "plan_markdown": task.plan_markdown,
        "plan_approved": bool(task.plan_approved),
        "pending_question": task.pending_question,
        "review_summary": task.review_summary,
        "completion_report": task.completion_report,
        "pull_requests": pull_requests,
        **pr_counts,
        "error_message": task.error_message,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "message_count": msg_count,
        "work_unit_count": wu_count,
        "total_usd": total_usd,
        "attachments": [
            _attachment_to_dict(a) for a in (getattr(task, "attachments", None) or ())
        ],
    }


def _resolve_stage_agent_role(
    raw_role: str | None,
    domain: str,
    complexity: str,
    config: Any,
) -> str:
    role = raw_role or "coder"
    if role == "coder":
        if domain == "docs" and AgentRole.DOC_WRITER.value in config.agents:
            return AgentRole.DOC_WRITER.value
        return (
            AgentRole.SENIOR_CODER.value
            if complexity == "complex"
            else AgentRole.JUNIOR_CODER.value
        )
    return str(role)


_NESTED_AGENT_ROLES = frozenset({AgentRole.TROUBLESHOOTER, AgentRole.REVIEWER})


def _resolve_wu_agent(wu: Any, tpl: Any, config: Any) -> str:
    """Resolve the primary (owner) agent role for a work unit."""
    stages = getattr(tpl, "stages", ()) or ()
    if not stages:
        return ""
    stage = next(
        (
            s
            for s in stages
            if s.kind == StageKind.AGENT
            and (s.role or "coder") not in {"troubleshooter", "reviewer"}
        ),
        next((s for s in stages if s.kind == StageKind.AGENT), None),
    )
    if stage is None:
        return ""
    return _resolve_stage_agent_role(stage.role, wu.domain, wu.complexity, config)


def _resolve_agent_model_and_thinking(
    role_name: str,
    config: Any,
    latest_run: Any = None,
) -> tuple[str, str]:
    """Resolve display model ID/alias and thinking level for an agent role."""
    role_cfg = config.agents.get(role_name) if role_name else None
    model = ""
    if latest_run is not None:
        model = str(
            getattr(latest_run, "model_id", "") or getattr(latest_run, "model_alias", "") or ""
        ).strip()
    if not model and role_cfg is not None:
        model_alias = str(getattr(role_cfg, "model", "") or "").strip()
        profile = config.models.get(model_alias) if model_alias else None
        model = str(getattr(profile, "model", "") or model_alias).strip()
    thinking_level = str(getattr(role_cfg, "thinking_level", "") or "").strip() if role_cfg else ""
    return model, thinking_level


def _work_unit_to_dict(
    wu: Any,
    *,
    usd_cost: float = 0.0,
    total_tokens: int = 0,
    stages: list[str] | None = None,
    agent: str = "",
    model: str = "",
    thinking_level: str = "",
) -> dict[str, Any]:
    return {
        "id": wu.id,
        "task_id": wu.task_id,
        "title": wu.title,
        "domain": wu.domain,
        "target": wu.target,
        "pipeline_template": wu.pipeline_template,
        "complexity": wu.complexity,
        "skills": list(wu.skills),
        "current_stage_idx": wu.current_stage_idx,
        "current_stage_name": wu.current_stage_name,
        "gate_attempts": dict(wu.gate_attempts),
        "commit_sha": wu.commit_sha,
        "status": wu.status,
        "summary": wu.summary,
        "usd_cost": usd_cost,
        "total_tokens": total_tokens,
        "stages": stages or [],
        "agent": agent,
        "model": model,
        "thinking_level": thinking_level,
        "dag_node_id": getattr(wu, "dag_node_id", None),
        "attempt": getattr(wu, "attempt", 1),
        "kind": getattr(wu, "kind", "execution"),
        "replaces_work_unit_id": getattr(wu, "replaces_work_unit_id", None),
    }


def _dag_node_to_dict(node: Any) -> dict[str, Any]:
    return {
        "id": node.id,
        "task_id": node.task_id,
        "node_key": node.node_key,
        "title": node.title,
        "domain": node.domain,
        "target": node.target,
        "file_scopes": list(getattr(node, "file_scopes", ()) or ()),
        "depends_on": list(getattr(node, "depends_on", ()) or ()),
        "pipeline_template": node.pipeline_template,
        "complexity": node.complexity,
        "skills": list(getattr(node, "skills", ()) or ()),
        "prompt": node.prompt,
        "status": node.status,
        "active_work_unit_id": node.active_work_unit_id,
        "created_at": node.created_at,
        "updated_at": node.updated_at,
    }


def _build_subtask_views(
    dag_nodes: Sequence[Any],
    wu_items: Sequence[dict[str, Any]],
    subagent_runs: Sequence[Any],
    config: Any,
) -> list[dict[str, Any]]:
    """Group WorkUnit execution attempts and troubleshooter runs under parent DagNodes."""
    attempts_by_node: dict[str, list[dict[str, Any]]] = {}
    orphan_wus: list[dict[str, Any]] = []
    for w in wu_items:
        nid = w.get("dag_node_id")
        if nid:
            attempts_by_node.setdefault(nid, []).append(w)
        else:
            orphan_wus.append(w)

    ts_runs_by_wu: dict[str, list[dict[str, Any]]] = {}
    sub_runs_by_wu: dict[str, list[dict[str, Any]]] = {}
    for r in subagent_runs:
        if not r.work_unit_id:
            continue
        if r.role == AgentRole.TROUBLESHOOTER:
            ts_runs_by_wu.setdefault(r.work_unit_id, []).append(
                {
                    "id": r.id,
                    "work_unit_id": r.work_unit_id,
                    "role": r.role.value,
                    "model": r.model_id or r.model_alias,
                    "status": r.status,
                    "summary": r.summary,
                    "usd_cost": r.usd_cost,
                    "total_tokens": r.total_tokens,
                    "started_at": r.started_at,
                    "completed_at": r.completed_at,
                }
            )
        if r.role in _NESTED_AGENT_ROLES:
            sub_id_str = str(r.id)
            run_dom_id = sub_id_str if sub_id_str.startswith("run_") else f"run_{sub_id_str}"
            _, run_thinking = _resolve_agent_model_and_thinking(
                r.role.value, config, latest_run=r
            )
            sub_runs_by_wu.setdefault(r.work_unit_id, []).append(
                {
                    "id": run_dom_id,
                    "run_id": r.id,
                    "work_unit_id": r.work_unit_id,
                    "role": r.role.value,
                    "model": r.model_id or r.model_alias,
                    "thinking_level": run_thinking,
                    "status": r.status,
                    "prompt": r.prompt,
                    "summary": r.summary,
                    "usd_cost": r.usd_cost,
                    "total_tokens": r.total_tokens,
                    "started_at": r.started_at,
                    "completed_at": r.completed_at,
                }
            )

    node_by_key = {n.node_key: n for n in dag_nodes}
    subtasks: list[dict[str, Any]] = []

    def _assemble_subtask(
        *,
        sub_id: str,
        node_key: str,
        title: str,
        domain: str,
        target: str | None,
        file_scopes: list[str],
        depends_on: list[str],
        pipeline_template: str,
        node_status: str,
        active_wu_id: str | None,
        attempts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        ordered_attempts = sorted(attempts, key=lambda a: (int(a.get("attempt") or 1), a["id"]))
        active_wu = next(
            (a for a in ordered_attempts if active_wu_id and a["id"] == active_wu_id),
            ordered_attempts[-1] if ordered_attempts else None,
        )
        tpl = config.resolve_template_for_domain(domain, override=pipeline_template or None)
        stages = (
            list(active_wu["stages"])
            if active_wu and active_wu.get("stages")
            else [s.name for s in tpl.stages]
        )
        total_stages = len(stages)
        if active_wu:
            eff_status = active_wu["status"]
            progress_done = (
                total_stages
                if str(eff_status).upper() == "COMPLETED"
                else min(int(active_wu.get("current_stage_idx") or 0), total_stages)
            )
            current_stage_name = active_wu.get("current_stage_name") or ""
            gate_attempts = dict(active_wu.get("gate_attempts") or {})
            commit_sha = active_wu.get("commit_sha")
            summary = active_wu.get("summary") or ""
            agent = active_wu.get("agent") or ""
            model = active_wu.get("model") or ""
            thinking_level = active_wu.get("thinking_level") or ""
        else:
            eff_status = node_status or "PENDING"
            progress_done = total_stages if str(eff_status).upper() == "COMPLETED" else 0
            current_stage_name = ""
            gate_attempts = {}
            commit_sha = None
            summary = ""
            agent = ""
            first_agent_stage = next(
                (s for s in getattr(tpl, "stages", ()) or () if s.kind == StageKind.AGENT),
                None,
            )
            if first_agent_stage is not None:
                agent = _resolve_stage_agent_role(
                    first_agent_stage.role,
                    domain,
                    node.complexity,
                    config,
                )
            model, thinking_level = _resolve_agent_model_and_thinking(agent, config)

        # If any attempt completed, ensure the sub-task status reflects COMPLETED
        if any(str(a.get("status") or "").upper() == "COMPLETED" for a in ordered_attempts):
            eff_status = "COMPLETED"
            progress_done = total_stages
            comp_wu = next(
                a for a in reversed(ordered_attempts)
                if str(a.get("status") or "").upper() == "COMPLETED"
            )
            commit_sha = comp_wu.get("commit_sha") or commit_sha
            summary = comp_wu.get("summary") or summary

        ts_runs: list[dict[str, Any]] = []
        sub_runs: list[dict[str, Any]] = []
        parent_label = target or title or node_key
        for a in ordered_attempts:
            ts_runs.extend(ts_runs_by_wu.get(a["id"], ()))
            for sr in sub_runs_by_wu.get(a["id"], ()):
                sub_runs.append(
                    {
                        **sr,
                        "parent_id": sub_id,
                        "parent_label": parent_label,
                    }
                )
        sub_runs.sort(key=lambda r: (r.get("started_at") or "", str(r["run_id"])))

        dep_nodes = []
        for dep_key in depends_on:
            dep = node_by_key.get(dep_key)
            dep_nodes.append(
                {
                    "id": dep.id if dep else dep_key,
                    "node_key": dep_key,
                    "status": dep.status if dep else "UNKNOWN",
                    "title": dep.title if dep else dep_key,
                }
            )

        retry_count = sum(1 for a in ordered_attempts if a.get("kind") == "retry")
        replacement_count = sum(1 for a in ordered_attempts if a.get("kind") == "replacement")
        total_usd = sum(float(a.get("usd_cost") or 0.0) for a in ordered_attempts) + sum(
            float(t.get("usd_cost") or 0.0) for t in ts_runs
        )
        total_tokens = sum(int(a.get("total_tokens") or 0) for a in ordered_attempts) + sum(
            int(t.get("total_tokens") or 0) for t in ts_runs
        )

        return {
            "id": sub_id,
            "node_key": node_key,
            "title": title,
            "domain": domain,
            "target": target,
            "file_scopes": file_scopes,
            "depends_on": depends_on,
            "depends_on_nodes": dep_nodes,
            "status": eff_status,
            "node_status": node_status,
            "stages": stages,
            "progress_total": total_stages,
            "progress_done": progress_done,
            "current_stage_name": current_stage_name,
            "gate_attempts": gate_attempts,
            "commit_sha": commit_sha,
            "summary": summary,
            "agent": agent,
            "model": model,
            "thinking_level": thinking_level,
            "usd_cost": total_usd,
            "total_tokens": total_tokens,
            "active_work_unit": active_wu,
            "active_work_unit_id": active_wu["id"] if active_wu else None,
            "attempts": ordered_attempts,
            "attempt_count": len(ordered_attempts),
            "retry_count": retry_count,
            "replacement_count": replacement_count,
            "troubleshooter_runs": ts_runs,
            "troubleshooter_count": len(ts_runs),
            "sub_runs": sub_runs,
            "reviewer_count": sum(1 for sr in sub_runs if sr["role"] == AgentRole.REVIEWER.value),
        }

    for node in dag_nodes:
        subtasks.append(
            _assemble_subtask(
                sub_id=node.id,
                node_key=node.node_key,
                title=node.title,
                domain=node.domain,
                target=node.target,
                file_scopes=list(getattr(node, "file_scopes", ()) or ()),
                depends_on=list(getattr(node, "depends_on", ()) or ()),
                pipeline_template=node.pipeline_template,
                node_status=node.status,
                active_wu_id=node.active_work_unit_id,
                attempts=attempts_by_node.get(node.id, []),
            )
        )

    for wu in orphan_wus:
        subtasks.append(
            _assemble_subtask(
                sub_id=wu["id"],
                node_key=wu["id"],
                title=wu["title"],
                domain=wu["domain"],
                target=wu["target"],
                file_scopes=[],
                depends_on=[],
                pipeline_template=wu["pipeline_template"],
                node_status=wu["status"],
                active_wu_id=wu["id"],
                attempts=[wu],
            )
        )

    return subtasks


# Live-refreshable fragments of the session detail page (GET /sessions/{id}?partial=...).
_DETAIL_PARTIALS = {
    "header": "partials/session_header.html",
    "work_units": "partials/work_units_panel.html",
    "chat_log": "partials/chat_log.html",
    "report": "partials/completion_report.html",
}

_WU_ATTENTION_RANK = {
    "ESCALATED": 0,
    "FAILED": 1,
    "RUNNING": 2,
    "PENDING": 3,
    "COMPLETED": 4,
}

# Session list quick-filter groups (the "tabs" on the Sessions page).
SESSION_GROUPS: dict[str, set[TaskStatus]] = {
    "active": {TaskStatus.RUNNING, TaskStatus.QUEUED, TaskStatus.IDLE},
    "attention": {
        TaskStatus.WAITING_FOR_INPUT,
        TaskStatus.READY_FOR_REVIEW,
        TaskStatus.BLOCKED,
        TaskStatus.PAUSED,
        TaskStatus.PAUSED_BUDGET,
        TaskStatus.FAILED,
    },
    "done": {TaskStatus.COMPLETED, TaskStatus.CANCELLED},
}

# Session statuses surfaced in the global "Needs you" inbox, with tone + reason.
_ATTENTION_STATUSES: dict[TaskStatus, tuple[str, str]] = {
    TaskStatus.WAITING_FOR_INPUT: ("warn", "needs your input"),
    TaskStatus.READY_FOR_REVIEW: ("warn", "ready for review"),
    TaskStatus.BLOCKED: ("err", "blocked"),
    TaskStatus.PAUSED_BUDGET: ("err", "budget exhausted"),
    TaskStatus.FAILED: ("err", "failed"),
}


async def _load_shell_context(container: AppContainer) -> dict[str, Any]:
    """Global sidebar context: attention inbox, running sessions, spend + slot meters."""
    sched = container.scheduler.get_status()
    policy = container.config.cost.policy
    day_label = utcnow_iso()[:10]
    daily_usd = await container.storage.get_daily_usd_spent(day_label)
    tasks = await container.storage.list_tasks(limit=100)
    running_set = set(sched["running_task_ids"])

    attention: list[dict[str, Any]] = []
    for t in tasks:
        hit = _ATTENTION_STATUSES.get(t.status)
        # Failed sessions only nag for 24h; older failures live in the Sessions list.
        if hit and not (t.status == TaskStatus.FAILED and (t.updated_at or "")[:10] < day_label):
            attention.append(
                {"href": f"/sessions/{t.id}", "title": t.title, "tone": hit[0], "reason": hit[1]}
            )
            continue
        if t.status.is_terminal:
            continue
        with contextlib.suppress(Exception):
            escalated = [
                wu for wu in await container.storage.list_work_units(t.id)
                if wu.status == "ESCALATED"
            ]
            if escalated:
                n = len(escalated)
                attention.append(
                    {
                        "href": f"/sessions/{t.id}#wu={escalated[0].id}",
                        "title": t.title,
                        "tone": "warn",
                        "reason": f"{n} escalated work unit{'s' if n != 1 else ''}",
                    }
                )

    known_ids = {t.id for t in tasks}
    with contextlib.suppress(Exception):
        orphans = [
            e for e in await container.worktree_manager.list_disk_worktrees()
            if e.get("task_id") not in known_ids
        ]
        if orphans:
            attention.append(
                {
                    "href": "/admin/operations",
                    "title": f"{len(orphans)} orphaned worktree{'s' if len(orphans) != 1 else ''}",
                    "tone": "muted",
                    "reason": "safe to prune",
                }
            )

    if policy.max_daily_usd > 0 and daily_usd >= 0.8 * policy.max_daily_usd:
        attention.insert(
            0,
            {
                "href": "/admin/budget",
                "title": "Daily budget",
                "tone": "err" if daily_usd >= policy.max_daily_usd else "warn",
                "reason": f"${daily_usd:.2f} of ${policy.max_daily_usd:.2f} used",
            },
        )

    just_jobs = [
        {
            "id": j["id"],
            "command": j["command_display"],
            "recipe": j["recipe"],
            "href": f"/workspace?job_id={j['id']}#rig",
        }
        for j in container.workspace_service.list_jobs()
        if j.get("status") == "running"
    ]

    return {
        "attention": attention,
        "running": [{"id": t.id, "title": t.title} for t in tasks if t.id in running_set],
        "just_jobs": just_jobs,
        "scheduler": sched,
        "daily_usd": daily_usd,
        "max_daily_usd": policy.max_daily_usd,
    }


async def _load_session_detail_context(
    container: AppContainer,
    task_id: str,
    *,
    diffs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    task = await container.session_runner.resolve_session(task_id)
    work_units = await container.storage.list_work_units(task.id)
    dag_nodes = await container.storage.list_dag_nodes(task.id)
    messages = await container.storage.list_task_messages(task.id, limit=300)
    all_attachments = await container.storage.list_attachments(task.id)
    task.attachments = [a for a in all_attachments if a.message_id is None]
    attachments_by_msg: dict[str, list[Any]] = {}
    for att in all_attachments:
        if att.message_id:
            attachments_by_msg.setdefault(att.message_id, []).append(att)
    for msg in messages:
        msg.attachments = attachments_by_msg.get(msg.id, [])
    events_with_seq = await container.storage.list_events_since(
        task.id, after_seq=0, limit=200
    )
    subagent_runs = await container.storage.list_subagent_runs(task.id)
    (
        total_usd,
        usage,
        per_role_usd,
        per_wu_costs,
        orch_cost,
    ) = await container.session_runner.get_task_detailed_cost_breakdown(task.id)

    live_metrics = (
        container.scheduler.get_live_metrics(task.id)
        if hasattr(container.scheduler, "get_live_metrics")
        else {"inflight_usage": {}, "orch_tool_calls": 0, "active_tool": "", "wu_tool_calls": {}}
    )
    inflight_items = list((live_metrics.get("inflight_usage") or {}).values())
    if inflight_items:
        live_prompt = 0
        live_cached = 0
        live_cand = 0
        live_thoughts = 0
        live_total = 0
        live_usd_sum = 0.0
        orch_live_usd, orch_live_tok = orch_cost
        for item in inflight_items:
            lu = TokenUsage(
                prompt_tokens=int(item.get("prompt_tokens", 0) or 0),
                cached_tokens=int(item.get("cached_tokens", 0) or 0),
                candidate_tokens=int(item.get("candidate_tokens", 0) or 0),
                thoughts_tokens=int(item.get("thoughts_tokens", 0) or 0),
                total_tokens=int(item.get("total_tokens", 0) or 0),
            )
            m_alias = str(item.get("model_alias") or "")
            m_id = str(item.get("model_id") or "")
            profile = container.config.models.get(m_alias) or ModelProfile(
                alias=m_alias or m_id or "default",
                provider="gemini",
                model=m_id,
            )
            pricing = await container.cost_controller.pricing_catalog.resolve_pricing(profile)
            item_usd = pricing.calculate_usd(lu)
            live_usd_sum += item_usd
            live_prompt += lu.prompt_tokens
            live_cached += lu.cached_tokens
            live_cand += lu.candidate_tokens
            live_thoughts += lu.thoughts_tokens
            live_total += lu.total_tokens
            wu_id = item.get("work_unit_id")
            if wu_id is None:
                orch_live_usd += item_usd
                orch_live_tok += lu.total_tokens
            else:
                prev_u, prev_t = per_wu_costs.get(str(wu_id), (0.0, 0))
                per_wu_costs[str(wu_id)] = (prev_u + item_usd, prev_t + lu.total_tokens)
        total_usd += live_usd_sum
        orch_cost = (orch_live_usd, orch_live_tok)
        usage = TokenUsage(
            prompt_tokens=usage.prompt_tokens + live_prompt,
            cached_tokens=usage.cached_tokens + live_cached,
            candidate_tokens=usage.candidate_tokens + live_cand,
            thoughts_tokens=usage.thoughts_tokens + live_thoughts,
            total_tokens=usage.total_tokens + live_total,
        )

    policy = container.config.cost.policy
    base_limit = task.max_usd if task.max_usd is not None else policy.max_task_usd
    effective_limit = base_limit + task.extra_usd_granted
    remaining_usd = max(0.0, effective_limit - total_usd)

    latest_run_by_wu: dict[str, Any] = {}
    for r in subagent_runs:
        if r.work_unit_id:
            prev = latest_run_by_wu.get(r.work_unit_id)
            if prev is None or (prev.role in _NESTED_AGENT_ROLES and r.role not in _NESTED_AGENT_ROLES):
                latest_run_by_wu[r.work_unit_id] = r
            elif r.role not in _NESTED_AGENT_ROLES:
                latest_run_by_wu[r.work_unit_id] = r

    wu_items: list[dict[str, Any]] = []
    for wu in work_units:
        tpl = container.config.resolve_template_for_domain(
            wu.domain, override=wu.pipeline_template or None
        )
        wu_usd, wu_tokens = per_wu_costs.get(wu.id, (0.0, 0))
        agent_name = _resolve_wu_agent(wu, tpl, container.config)
        latest_run = latest_run_by_wu.get(wu.id)
        model_name, thinking_level = _resolve_agent_model_and_thinking(
            agent_name, container.config, latest_run=latest_run
        )
        wu_items.append(
            _work_unit_to_dict(
                wu,
                usd_cost=wu_usd,
                total_tokens=wu_tokens,
                stages=[s.name for s in tpl.stages],
                agent=agent_name,
                model=model_name,
                thinking_level=thinking_level,
            )
        )

    pending_interaction = container.scheduler.get_pending_interaction(task.id)
    questions: list[dict[str, Any]] = (
        list(pending_interaction.questions) if pending_interaction else []
    )
    if not questions and task.status == TaskStatus.WAITING_FOR_INPUT:
        for _, ev in reversed(events_with_seq):
            if ev.event_type == "TASK_WAITING_FOR_INPUT" and ev.metadata.get("questions"):
                questions = list(ev.metadata["questions"])
                break
        if not questions and task.pending_question:
            questions = [{"question": task.pending_question, "options": [], "is_multi_select": False}]

    is_plan_approval_prompt = False
    plan_approve_choice = DEFAULT_PLAN_APPROVE_CHOICE
    if task.plan_mode and len(questions) == 1:
        opts = questions[0].get("options") or []
        opt_texts = [
            str(o.get("text") or o.get("id") or "").strip()
            for o in opts
            if isinstance(o, dict)
        ]
        approve_opt = next((t for t in opt_texts if "approve" in t.lower()), None)
        revise_opt = next((t for t in opt_texts if "revise" in t.lower()), None)
        if approve_opt and revise_opt:
            is_plan_approval_prompt = True
            plan_approve_choice = approve_opt

    if diffs is None:
        diffs = []
        if task.worktree_path or task.status in {
            TaskStatus.READY_FOR_REVIEW,
            TaskStatus.BLOCKED,
            TaskStatus.COMPLETED,
            TaskStatus.PAUSED,
        }:
            with contextlib.suppress(Exception):
                diffs = await container.worktree_manager.get_structured_diff(task.id)

    sched = container.scheduler.get_status()
    for w in wu_items:
        total = len(w["stages"])
        w["progress_total"] = total
        w["progress_done"] = (
            total if str(w["status"]).upper() == "COMPLETED"
            else min(w["current_stage_idx"], total)
        )
    wu_sorted = sorted(
        wu_items, key=lambda w: _WU_ATTENTION_RANK.get(str(w["status"]).upper(), 5)
    )
    subtasks = _build_subtask_views(dag_nodes, wu_items, subagent_runs, container.config)
    subtasks_sorted = sorted(
        subtasks, key=lambda s: _WU_ATTENTION_RANK.get(str(s["status"]).upper(), 5)
    )
    diff_changes = sum(
        1 for d in diffs if d.get("has_changes") or d.get("commits") or d.get("status_lines")
    )
    last_msg_id = messages[-1].id if messages else ""
    queued_followups_count = container.scheduler.queued_followups_count(task.id)
    chat_fingerprint = (
        f"{len(messages)}:{last_msg_id}:{task.status.value}:{len(questions)}:{len(all_attachments)}"
        if all_attachments
        else f"{len(messages)}:{last_msg_id}:{task.status.value}:{len(questions)}"
    )
    if queued_followups_count:
        chat_fingerprint = f"{chat_fingerprint}:q{queued_followups_count}"

    is_running = task.id in sched["running_task_ids"]
    is_queued = task.id in sched["queued_task_ids"]
    has_completed_wu = any(str(w["status"]).upper() == "COMPLETED" for w in wu_items)
    latest_assistant = next(
        (m.content for m in reversed(messages) if m.sender != "user" and m.content.strip()),
        "",
    )
    question_text = "\n\n".join(
        str(q.get("question", "")).strip()
        for q in questions
        if str(q.get("question", "")).strip()
    )
    if task.plan_mode:
        plan_q_body = (
            _strip_ledger(question_text)
            if is_plan_approval_prompt
            and question_text
            and not question_text.lower().startswith("review the proposed plan above")
            else ""
        )
        plan_markdown = (
            (task.plan_markdown or "").strip()
            or plan_q_body
            or _strip_ledger(task.review_summary)
            or _strip_ledger(latest_assistant)
            or question_text
            or (task.pending_question or "").strip()
        )
    else:
        plan_markdown = (task.plan_markdown or "").strip()

    is_plan_review = bool(
        task.plan_mode
        and not task.plan_approved
        and task.status == TaskStatus.WAITING_FOR_INPUT
        and (is_plan_approval_prompt or bool(task.plan_markdown))
    )
    awaiting_plan_hitl = (
        task.status == TaskStatus.WAITING_FOR_INPUT
        and bool(task.plan_mode)
        and not bool(task.plan_approved)
    )
    completion_report = (
        None
        if (
            is_queued
            or (is_running and not awaiting_plan_hitl)
            or task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING}
            or (task.status == TaskStatus.WAITING_FOR_INPUT and not awaiting_plan_hitl)
        )
        else task.completion_report
    )
    if (
        completion_report is None
        and not is_queued
        and awaiting_plan_hitl
    ):
        plan_summary = plan_markdown or "Plan is ready for your review."
        completion_report = {
            "generated_at": task.updated_at,
            "status": task.status.value,
            "plan_mode": True,
            "awaiting_plan_approval": True,
            "summary": plan_summary,
            "highlights": [],
            "follow_ups": [],
            "branch": task.branch_name or f"wintermute/{task.id}",
            "pull_requests": [],
            "pr_url": "",
            "git": {"ok": True, "has_changes": False, "repos": [], "blockers": []},
            "push_results": [],
            "work_units": [],
            "blockers": [
                "Waiting for your plan approval or requested changes before dispatching work."
            ],
            "total_usd": total_usd,
            "total_tokens": usage.total_tokens,
        }
    if (
        completion_report is None
        and not is_running
        and not is_queued
        and task.status in {TaskStatus.COMPLETED, TaskStatus.READY_FOR_REVIEW, TaskStatus.BLOCKED, TaskStatus.FAILED}
    ):
        # Synthesize a read-only completion report for historical sessions created before completion_report existed.
        synth_repos = []
        for d in diffs:
            parsed_commits = []
            for c in d.get("commits") or []:
                sha, _, msg_txt = str(c).partition(" ")
                parsed_commits.append(
                    {"sha": sha, "short_sha": sha[:7], "message": msg_txt}
                )
            dirty_files = list(d.get("status_lines") or [])
            synth_repos.append(
                {
                    "repo": d.get("repo", ""),
                    "branch": d.get("branch", task.branch_name or ""),
                    "dirty_files": dirty_files,
                    "commits": parsed_commits,
                    "has_remote": True,
                    "unpushed_count": 0,
                    "pushed": task.status == TaskStatus.COMPLETED,
                    "clean": len(dirty_files) == 0,
                }
            )
        completion_report = {
            "generated_at": task.updated_at,
            "status": task.status.value,
            "plan_mode": bool(task.plan_mode),
            "awaiting_plan_approval": bool(
                task.plan_mode
                and not task.plan_approved
                and task.status == TaskStatus.BLOCKED
                and not has_completed_wu
            ),
            "summary": _strip_ledger(task.review_summary)
            or task.error_message
            or f"Session status: {task.status.value}.",
            "highlights": [],
            "follow_ups": [],
            "branch": task.branch_name or default_branch_name(task.id),
            "pull_requests": [],
            "pr_url": "",
            "git": {
                "ok": all(r["clean"] for r in synth_repos),
                "has_changes": diff_changes > 0,
                "repos": synth_repos,
                "blockers": [],
            },
            "push_results": [],
            "work_units": [
                {
                    "id": w["id"],
                    "title": w["title"],
                    "domain": w["domain"],
                    "target": w["target"] or "",
                    "status": w["status"],
                    "stage": w["current_stage_name"] or "-",
                    "commit_sha": w["commit_sha"] or "",
                    "short_sha": (w["commit_sha"] or "")[:7],
                    "summary": (w["summary"] or "").splitlines()[0][:160] if w["summary"] else "",
                    "usd_cost": w["usd_cost"],
                    "total_tokens": w["total_tokens"],
                }
                for w in wu_items
            ],
            "blockers": [],
            "total_usd": total_usd,
            "total_tokens": usage.total_tokens,
        }
    elif isinstance(completion_report, dict):
        completion_report = {
            **completion_report,
            "summary": (
                plan_markdown or str(completion_report.get("summary") or "")
                if is_plan_review
                else completion_report.get("summary", "")
            ),
            "plan_mode": bool(completion_report.get("plan_mode", task.plan_mode)),
            "awaiting_plan_approval": bool(
                completion_report.get(
                    "awaiting_plan_approval",
                    task.plan_mode
                    and not task.plan_approved
                    and task.status in {TaskStatus.WAITING_FOR_INPUT, TaskStatus.BLOCKED}
                    and not has_completed_wu,
                )
            ),
        }

    is_change_review = task.status == TaskStatus.READY_FOR_REVIEW
    awaiting_change_approval = (
        task.status == TaskStatus.READY_FOR_REVIEW
        or bool((completion_report or {}).get("awaiting_change_approval"))
    )

    any_wu_running = any(str(w["status"]).upper() == "RUNNING" for w in wu_items)
    if is_running and not any_wu_running:
        orch_status = "RUNNING"
    elif is_queued:
        orch_status = "QUEUED"
    elif is_running and any_wu_running:
        orch_status = "COMPLETED"
    else:
        orch_status = task.status.value

    orch_intents: list[dict[str, Any]] = []
    orch_focus_latest = ""
    orch_steps: list[dict[str, str]] = []
    orch_recent: list[dict[str, Any]] = []
    orch_tool_calls = 0
    latest_tool = ""
    _orch_event_types = {
        "AGENT_INTENT",
        "ORCHESTRATOR_FOCUS",
        "ORCHESTRATOR_STEPS",
        "TOOL_CALL_STARTED",
        "STAGE_STARTED",
        "STAGE_HALTED",
        "NETWORK_EGRESS",
        "TASK_QUEUED",
        "TASK_BLOCKED",
        "TASK_FAILED",
    }
    for _, ev in events_with_seq:
        et = ev.event_type
        if et == "AGENT_INTENT":
            txt = (ev.content or "").strip()
            if txt and (not orch_intents or orch_intents[-1]["text"] != txt):
                orch_intents.append({"text": txt, "timestamp": ev.timestamp})
        elif et == "ORCHESTRATOR_FOCUS":
            txt = (ev.content or "").strip()
            if txt:
                orch_focus_latest = txt
        elif et == "ORCHESTRATOR_STEPS":
            raw_steps = (ev.metadata or {}).get("steps")
            if isinstance(raw_steps, list):
                orch_steps = [
                    {
                        "title": str(s.get("title") or "").strip(),
                        "status": str(s.get("status") or "pending").strip().lower(),
                    }
                    for s in raw_steps
                    if isinstance(s, dict) and str(s.get("title") or "").strip()
                ]
        elif et == "TOOL_CALL_STARTED":
            if (ev.metadata or {}).get("work_unit_id") is None:
                orch_tool_calls += 1
                latest_tool = (ev.content or "").strip()
        if et in _orch_event_types:
            orch_recent.append(
                {
                    "event_type": et,
                    "content": (ev.content or "").strip(),
                    "timestamp": ev.timestamp,
                }
            )
    orch_runs = [
        {
            "id": r.id,
            "role": r.role.value,
            "model": r.model_id or r.model_alias,
            "status": r.status,
            "usd_cost": r.usd_cost,
            "total_tokens": r.total_tokens,
        }
        for r in subagent_runs
        if r.work_unit_id is None
    ]
    orch_phase = (
        orch_focus_latest
        or (orch_intents[-1]["text"] if orch_intents else "")
        or (
            "Planning & inspecting workspace"
            if orch_status == "RUNNING"
            else ("Waiting for execution slot" if orch_status == "QUEUED" else orch_status.lower().replace("_", " "))
        )
    )
    latest_orch_run = next(
        (r for r in reversed(subagent_runs) if r.work_unit_id is None),
        None,
    )
    orch_model, orch_thinking = _resolve_agent_model_and_thinking(
        AgentRole.ORCHESTRATOR.value, container.config, latest_run=latest_orch_run
    )
    live_orch_tools = int(live_metrics.get("orch_tool_calls", 0) or 0)
    effective_orch_tools = max(orch_tool_calls, live_orch_tools)
    effective_active_tool = str(live_metrics.get("active_tool") or latest_tool or "")
    orchestrator_view = {
        "id": "orchestrator",
        "status": orch_status,
        "phase": orch_phase,
        "steps": orch_steps,
        "model": orch_model,
        "thinking_level": orch_thinking,
        "active_tool": effective_active_tool if orch_status == "RUNNING" else "",
        "tool_calls": effective_orch_tools,
        "intents": orch_intents[-12:],
        "recent": list(reversed(orch_recent[-20:])),
        "runs": orch_runs,
        "usd_cost": orch_cost[0],
        "total_tokens": orch_cost[1],
        "dispatched_count": len(wu_items),
    }

    persisted_prs = await container.storage.list_session_pull_requests(task.id)
    pull_requests = _extract_task_prs(task, persisted_prs=persisted_prs)
    pr_counts = _pr_state_counts(pull_requests)

    wu_labels = {
        w["id"]: (w["target"] or w["title"] or w["id"]) for w in wu_items
    }
    for st in subtasks:
        wu_labels.setdefault(st["id"], st["target"] or st["title"] or st["node_key"])

    return {
        "task": task,
        "orchestrator": orchestrator_view,
        "dag_nodes": [_dag_node_to_dict(n) for n in dag_nodes],
        "subtasks": subtasks,
        "subtasks_sorted": subtasks_sorted,
        "work_units": wu_items,
        "work_units_sorted": wu_sorted,
        "wu_labels": wu_labels,
        "default_wu": subtasks_sorted[0]["id"] if subtasks_sorted else "orchestrator",
        "diff_changes": diff_changes,
        "messages": messages,
        "chat_fingerprint": chat_fingerprint,
        "completion_report": completion_report,
        "has_completion_report": bool(completion_report),
        "persisted_prs": persisted_prs,
        "pull_requests": pull_requests,
        **pr_counts,
        "events": events_with_seq,
        "last_seq": events_with_seq[-1][0] if events_with_seq else 0,
        "total_usd": total_usd,
        "effective_limit": effective_limit,
        "remaining_usd": remaining_usd,
        "usage": usage,
        "per_role_usd": per_role_usd,
        "orch_usd": orch_cost[0],
        "orch_tokens": orch_cost[1],
        "questions": questions,
        "is_plan_approval_prompt": is_plan_approval_prompt,
        "plan_approve_choice": plan_approve_choice,
        "is_plan_review": is_plan_review,
        "plan_markdown": plan_markdown,
        "is_change_review": is_change_review,
        "awaiting_change_approval": awaiting_change_approval,
        "diffs": diffs,
        "is_running": is_running,
        "is_queued": is_queued,
        "queued_followups_count": queued_followups_count,
    }


def register_session_routes(
    app: Application,
    container: AppContainer,
    jinja_env: Environment,
    *,
    web_token: str | None,
    cookie_secret: str,
) -> None:
    @app.router.get("/health")
    async def health(_request: Request) -> Response:
        return json_response(
            {
                "status": "ok",
                "timestamp": utcnow_iso(),
                "scheduler": container.scheduler.get_status(),
                "auth_required": bool(web_token),
            }
        )

    @app.router.get("/login")
    async def login_page(request: Request) -> Response:
        return render_template(
            jinja_env,
            request,
            "login.html",
            {
                "next_url": _query_param(request, "next", "/"),
                "error": _query_param(request, "error", ""),
            },
        )

    @app.router.post("/login")
    async def login_submit(request: Request) -> Response:
        body = await _parse_body(request)
        submitted = str(body.get("token") or "").strip()
        next_url = str(body.get("next") or "/").strip() or "/"
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = "/"
        if not web_token or hmac.compare_digest(submitted, web_token):
            resp = redirect(next_url)
            if web_token:
                resp.set_cookie(
                    Cookie(
                        name=AUTH_COOKIE_NAME,
                        value=sign_auth_cookie(web_token, cookie_secret),
                        path="/",
                        http_only=True,
                        same_site=CookieSameSiteMode.LAX,
                    )
                )
            return resp
        return render_template(
            jinja_env,
            request,
            "login.html",
            {"next_url": next_url, "error": "Invalid access token."},
            status=401,
        )

    @app.router.post("/logout")
    async def logout(_request: Request) -> Response:
        resp = redirect("/login")
        resp.unset_cookie(AUTH_COOKIE_NAME)
        return resp

    async def _list_sessions_data(request: Request) -> dict[str, Any]:
        search = _query_param(request, "q", "").strip() or None
        raw_status = _query_param(request, "status", "").strip().upper()
        domain = _query_param(request, "domain", "").strip() or None
        mode = _query_param(request, "mode", "").strip() or None
        try:
            limit = max(1, min(200, int(_query_param(request, "limit", "50"))))
        except ValueError:
            limit = 50

        status_enum: TaskStatus | None = None
        if raw_status:
            with contextlib.suppress(ValueError):
                status_enum = TaskStatus(raw_status)
        group = _query_param(request, "group", "").strip().lower()
        group_statuses = SESSION_GROUPS.get(group) if not status_enum else None

        tasks = await container.storage.list_tasks(
            status=status_enum,
            limit=200 if group_statuses else limit,
            search=search,
            domain=domain,
            mode=mode,
        )
        if group_statuses:
            tasks = [t for t in tasks if t.status in group_statuses][:limit]
        stats = await container.storage.get_session_stats([t.id for t in tasks])
        sched = container.scheduler.get_status()
        running_set = set(sched["running_task_ids"])
        queued_set = set(sched["queued_task_ids"])

        items = []
        for t in tasks:
            msg_cnt, wu_cnt, total_usd = stats.get(t.id, (0, 0, 0.0))
            persisted_prs = await container.storage.list_session_pull_requests(t.id)
            d = _task_to_dict(
                t,
                msg_count=msg_cnt,
                wu_count=wu_cnt,
                total_usd=total_usd,
                persisted_prs=persisted_prs,
            )
            d["active_owner"] = (
                "running"
                if t.id in running_set
                else ("queued" if t.id in queued_set else "")
            )
            items.append(d)

        return {
            "sessions": items,
            "scheduler": sched,
            "filters": {
                "q": search or "",
                "status": raw_status,
                "domain": domain or "",
                "mode": mode or "",
                "group": group if group in SESSION_GROUPS else "",
            },
            "statuses": [s.value for s in TaskStatus],
            "domains": list(container.config.workspace.sub_repos),
            "templates": sorted(container.config.pipeline.templates),
            "session_templates": [
                t.to_dict() for t in container.config.session_templates.values()
            ],
            "models": sorted(container.config.models),
        }

    @app.router.get("/")
    async def home_page(request: Request) -> Response:
        shell = await _load_shell_context(container)
        repos = await container.workspace_service.get_repo_statuses()
        pkg_data = await container.workspace_service.get_packages()
        recipes = container.workspace_service.list_recipes()
        recent_tasks = await container.storage.list_tasks(limit=5)
        return render_template(
            jinja_env,
            request,
            "home.html",
            {
                "shell": shell,
                "dirty_repos": sum(1 for r in repos if r.get("dirty")),
                "total_repos": len(repos),
                "pkg_summary": pkg_data["summary"],
                "recipe_count": len(recipes["recipes"]),
                "recent_sessions": [
                    {"id": t.id, "title": t.title, "status": t.status.value, "updated_at": t.updated_at}
                    for t in recent_tasks
                ],
                "workspace_root": str(container.workspace_root),
            },
        )

    @app.router.get("/sessions")
    async def sessions_index(request: Request) -> Response:
        data = await _list_sessions_data(request)
        if is_htmx(request) and _query_param(request, "partial") == "rows":
            return render_template(jinja_env, request, "partials/session_rows.html", data)
        return render_template(jinja_env, request, "sessions/index.html", data)

    @app.router.get("/api/sessions")
    async def api_list_sessions(request: Request) -> Response:
        data = await _list_sessions_data(request)
        return json_response({"sessions": data["sessions"], "scheduler": data["scheduler"]})

    @app.router.get("/api/session-templates")
    async def api_list_session_templates(_request: Request) -> Response:
        return json_response(
            {
                "templates": [
                    t.to_dict() for t in container.config.session_templates.values()
                ]
            }
        )

    @app.router.post("/api/sessions")
    async def api_create_session(request: Request) -> Response:
        try:
            body, uploads = await _parse_body_and_uploads(request)
        except AttachmentValidationError as exc:
            return json_response({"error": str(exc)}, status=400)
        session_template_name = str(body.get("session_template") or "").strip()
        sess_tpl = None
        tpl_args: dict[str, Any] = {}
        if session_template_name:
            sess_tpl = container.config.session_templates.get(session_template_name)
            if sess_tpl is None:
                return json_response(
                    {"error": f"Unknown session template '{session_template_name}'."},
                    status=400,
                )
            raw_tpl_args = body.get("template_args")
            if isinstance(raw_tpl_args, dict):
                tpl_args.update(raw_tpl_args)
            elif isinstance(raw_tpl_args, str) and raw_tpl_args.strip():
                try:
                    parsed = json.loads(raw_tpl_args)
                    if isinstance(parsed, dict):
                        tpl_args.update(parsed)
                except json.JSONDecodeError:
                    return json_response({"error": "Invalid template_args JSON."}, status=400)
            for k, v in body.items():
                if isinstance(k, str) and k.startswith("arg_") and v is not None:
                    tpl_args[k[len("arg_") :]] = v
            try:
                prompt = sess_tpl.render_prompt(tpl_args)
            except ValueError as exc:
                return json_response({"error": str(exc)}, status=400)
        else:
            prompt = str(body.get("prompt") or "").strip()

        if not prompt and not uploads:
            return json_response({"error": "Prompt is required."}, status=400)
        title = str(body.get("title") or "").strip() or (
            sess_tpl.render_optional(sess_tpl.title, tpl_args) if sess_tpl else None
        )
        domain = str(body.get("domain") or "").strip() or (sess_tpl.domain if sess_tpl else None)
        target = str(body.get("target") or "").strip() or (
            sess_tpl.render_optional(sess_tpl.target, tpl_args) if sess_tpl else None
        )
        pipeline_template = str(body.get("pipeline_template") or "").strip() or (
            sess_tpl.pipeline_template if sess_tpl else None
        )
        model_override = str(body.get("model_override") or "").strip() or None
        mode = str(body.get("mode") or (sess_tpl.mode if sess_tpl else "multi")).strip().lower()
        plan_mode = _as_bool(
            body.get("plan_mode"),
            default=(sess_tpl.plan_mode if sess_tpl else False),
        )
        fast_path = _as_bool(
            body.get("fast_path"),
            default=(sess_tpl.fast_path if sess_tpl else False),
        )
        if plan_mode or mode == "ask":
            fast_path = False
        use_worktree = _as_bool(
            body.get("use_worktree"),
            default=(False if mode == "ask" else (sess_tpl.use_worktree if sess_tpl else True)),
        )
        review_gate_raw = body.get("review_gate")
        review_gate = (
            _as_bool(review_gate_raw)
            if review_gate_raw is not None and str(review_gate_raw).strip() != ""
            else None
        )
        max_usd: float | None = None
        if body.get("max_usd") not in (None, ""):
            try:
                max_usd = float(body["max_usd"])
            except (TypeError, ValueError):
                return json_response({"error": "Invalid max_usd value."}, status=400)
        raw_skills = body.get("skills")
        if isinstance(raw_skills, list):
            skills = [str(s).strip() for s in raw_skills if str(s).strip()]
        elif isinstance(raw_skills, str):
            skills = [s.strip() for s in raw_skills.split(",") if s.strip()]
        elif sess_tpl is not None:
            skills = list(sess_tpl.skills)
        else:
            skills = []

        try:
            task = await container.scheduler.create_and_enqueue_session(
                prompt,
                title=title,
                domain=domain,
                target=target,
                pipeline_template=pipeline_template,
                skills=skills,
                fast_path=fast_path,
                mode="single" if fast_path else mode,
                use_worktree=use_worktree,
                review_gate=review_gate,
                plan_mode=plan_mode,
                model_override=model_override,
                max_usd=max_usd,
                attachments=uploads,
            )
        except (ValueError, KeyError) as exc:
            return json_response({"error": str(exc)}, status=400)

        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Redirect", f"/sessions/{task.id}".encode())
            return resp
        return json_response({"session": _task_to_dict(task)}, status=201)

    @app.router.get("/ui/shell")
    async def ui_shell_status(request: Request) -> Response:
        ctx = await _load_shell_context(container)
        return render_template(jinja_env, request, "partials/shell_status.html", ctx)

    @app.router.get("/sessions/{task_id}")
    async def session_detail_page(request: Request, task_id: str) -> Response:
        try:
            validate_safe_id(task_id, label="session_id")
            ctx = await _load_session_detail_context(container, task_id)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        partial = _query_param(request, "partial", "")
        if is_htmx(request) and partial in _DETAIL_PARTIALS:
            if partial == "chat_log":
                client_fp = _query_param(request, "fp", "")
                if client_fp and client_fp == ctx.get("chat_fingerprint"):
                    resp = Response(204)
                    resp.add_header(b"Cache-Control", b"no-store")
                    return resp
                ctx["chat_log_partial"] = True
            resp = render_template(jinja_env, request, _DETAIL_PARTIALS[partial], ctx)
            resp.add_header(b"Cache-Control", b"no-store")
            return resp
        return render_template(jinja_env, request, "sessions/detail.html", ctx)

    @app.router.get("/api/sessions/{task_id}")
    async def api_get_session(request: Request, task_id: str) -> Response:
        try:
            validate_safe_id(task_id, label="session_id")
            ctx = await _load_session_detail_context(container, task_id)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)

        task = ctx["task"]
        return json_response(
            {
                "session": _task_to_dict(
                    task,
                    msg_count=len(ctx["messages"]),
                    wu_count=len(ctx["work_units"]),
                    total_usd=ctx["total_usd"],
                    persisted_prs=ctx["persisted_prs"],
                ),
                "dag_nodes": ctx["dag_nodes"],
                "subtasks": ctx["subtasks"],
                "work_units": ctx["work_units"],
                "messages": [
                    {
                        "id": m.id,
                        "sender": m.sender,
                        "content": m.content,
                        "created_at": m.created_at,
                        "attachments": [
                            _attachment_to_dict(a)
                            for a in (getattr(m, "attachments", None) or ())
                        ],
                    }
                    for m in ctx["messages"]
                ],
                "events": [
                    {
                        "seq": seq,
                        "id": ev.id,
                        "source": ev.source,
                        "event_type": ev.event_type,
                        "content": ev.content,
                        "metadata": ev.metadata,
                        "timestamp": ev.timestamp,
                    }
                    for seq, ev in ctx["events"]
                ],
                "cost": {
                    "total_usd": ctx["total_usd"],
                    "effective_limit_usd": ctx["effective_limit"],
                    "remaining_usd": ctx["remaining_usd"],
                    "per_role_usd": ctx["per_role_usd"],
                    "orchestration_usd": ctx["orch_usd"],
                    "orchestration_tokens": ctx["orch_tokens"],
                    "total_tokens": ctx["usage"].total_tokens,
                },
                "pending_questions": ctx["questions"],
                "plan_markdown": ctx["plan_markdown"],
                "is_plan_review": ctx["is_plan_review"],
                "is_change_review": ctx["is_change_review"],
                "awaiting_change_approval": ctx["awaiting_change_approval"],
                "queued_followups_count": ctx["queued_followups_count"],
                "scheduler": container.scheduler.get_status(),
            }
        )

    @app.router.patch("/api/sessions/{task_id}")
    @app.router.post("/api/sessions/{task_id}/rename")
    async def api_rename_session(request: Request, task_id: str) -> Response:
        body = await _parse_body(request)
        title = str(body.get("title") or "").strip()
        try:
            validate_safe_id(task_id, label="session_id")
            task = await container.session_runner.rename_session(task_id, title)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)

        if is_htmx(request):
            if _query_param(request, "from") == "list":
                return htmx_trigger("wm:sessions-refresh")
            ctx = await _load_session_detail_context(container, task.id)
            return render_template(jinja_env, request, "partials/session_header.html", ctx)
        return json_response({"session": _task_to_dict(task)})

    @app.router.post("/api/sessions/{task_id}/messages")
    async def api_send_message(request: Request, task_id: str) -> Response:
        try:
            body, uploads = await _parse_body_and_uploads(request)
        except AttachmentValidationError as exc:
            return json_response({"error": str(exc)}, status=400)
        content = str(
            body.get("content") or body.get("prompt") or body.get("message") or ""
        ).strip()
        fast_path_raw = body.get("fast_path")
        fast_path = (
            _as_bool(fast_path_raw)
            if fast_path_raw is not None and str(fast_path_raw).strip() != ""
            else None
        )
        model_override = str(body.get("model_override") or "").strip() or None
        try:
            validate_safe_id(task_id, label="session_id")
            task = await container.scheduler.send_message(
                task_id,
                content,
                fast_path=fast_path,
                model_override=model_override,
                attachments=uploads,
            )
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return json_response({"error": str(exc)}, status=409)

        if is_htmx(request):
            ctx = await _load_session_detail_context(container, task.id)
            resp = render_template(jinja_env, request, "partials/session_chat.html", ctx)
            resp.add_header(b"HX-Trigger", b"wm:refresh-panels")
            return resp
        return json_response(
            {
                "session": _task_to_dict(task),
                "queued_followups_count": container.scheduler.queued_followups_count(task.id),
            },
            status=202,
        )

    @app.router.get("/api/sessions/{task_id}/attachments/{attachment_id}")
    async def api_get_attachment(
        _request: Request, task_id: str, attachment_id: str
    ) -> Response:
        try:
            validate_safe_id(task_id, label="session_id")
            validate_safe_id(attachment_id, label="attachment_id")
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)

        attachment = await container.storage.get_attachment(task_id, attachment_id)
        if attachment is None:
            return json_response({"error": "Attachment not found."}, status=404)

        rel_parts = [
            p for p in Path(attachment.storage_relpath).parts if p and p != "."
        ]
        if not rel_parts:
            return json_response({"error": "Attachment not found."}, status=404)
        try:
            file_path = safe_resolve_under(
                container.config.workspace.app_data_dir, *rel_parts
            )
        except (ValueError, PermissionError):
            return json_response({"error": "Attachment not found."}, status=404)

        if not file_path.is_file():
            return json_response({"error": "Attachment not found."}, status=404)

        data = file_path.read_bytes()
        safe_filename = attachment.filename.replace('"', "")
        return Response(
            200,
            headers=[
                (b"X-Content-Type-Options", b"nosniff"),
                (
                    b"Content-Disposition",
                    f'inline; filename="{safe_filename}"'.encode(),
                ),
                (b"Cache-Control", b"private, max-age=3600"),
            ],
            content=Content(attachment.mime_type.encode("utf-8"), data),
        )

    async def _submit_interaction_answers(
        request: Request, task_id: str, answers: list[str]
    ) -> Response:
        try:
            validate_safe_id(task_id, label="session_id")
            task = await container.scheduler.answer_interaction(task_id, answers)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return json_response({"error": str(exc)}, status=409)

        if is_htmx(request):
            ctx = await _load_session_detail_context(container, task.id)
            resp = render_template(jinja_env, request, "partials/session_chat.html", ctx)
            resp.add_header(b"HX-Trigger", b"wm:refresh-panels")
            return resp
        return json_response({"session": _task_to_dict(task), "answered": True})

    def _format_plan_approve_answers(body: dict[str, Any]) -> list[str]:
        approve_choice = (
            str(body.get("approve_choice") or "").strip()
            or DEFAULT_PLAN_APPROVE_CHOICE
        )
        extra = str(body.get("comments") or body.get("answer") or "").strip()
        return [f"{approve_choice}: {extra}" if extra else approve_choice]

    def _format_plan_revise_answers(body: dict[str, Any]) -> list[str] | None:
        feedback = str(
            body.get("feedback") or body.get("answer") or body.get("comments") or ""
        ).strip()
        if not feedback:
            return None
        formatted = (
            feedback if feedback.lower().startswith("revise") else f"Revise plan: {feedback}"
        )
        return [formatted]

    @app.router.post("/api/sessions/{task_id}/answer")
    async def api_answer_interaction(request: Request, task_id: str) -> Response:
        body = await _parse_body(request)
        action = str(body.get("action") or "").strip().lower()
        raw_answers = body.get("answers")
        answers: list[str]
        if action == "approve":
            answers = _format_plan_approve_answers(body)
        elif action == "revise":
            rev_answers = _format_plan_revise_answers(body)
            if rev_answers is None:
                return json_response(
                    {"error": "Revision feedback is required."}, status=400
                )
            answers = rev_answers
        elif isinstance(raw_answers, list):
            answers = [str(x).strip() for x in raw_answers if str(x).strip()]
        elif isinstance(raw_answers, str) and raw_answers.strip():
            answers = [raw_answers.strip()]
        else:
            choices = body.get("choice")
            if isinstance(choices, list):
                choice_str = ", ".join(str(c).strip() for c in choices if str(c).strip())
            elif isinstance(choices, str):
                choice_str = choices.strip()
            else:
                choice_str = ""
            ans = str(body.get("answer") or "").strip()
            if choice_str and ans:
                answers = [f"{choice_str}: {ans}"]
            elif choice_str:
                answers = [choice_str]
            elif ans:
                answers = [ans]
            else:
                answers = []

        return await _submit_interaction_answers(request, task_id, answers)

    @app.router.post("/api/sessions/{task_id}/plan/approve")
    async def api_plan_approve(request: Request, task_id: str) -> Response:
        body = await _parse_body(request)
        return await _submit_interaction_answers(
            request, task_id, _format_plan_approve_answers(body)
        )

    @app.router.post("/api/sessions/{task_id}/plan/request-changes")
    async def api_plan_request_changes(request: Request, task_id: str) -> Response:
        body = await _parse_body(request)
        rev_answers = _format_plan_revise_answers(body)
        if rev_answers is None:
            return json_response(
                {"error": "Revision feedback is required."}, status=400
            )
        return await _submit_interaction_answers(request, task_id, rev_answers)

    @app.router.post("/api/sessions/{task_id}/pause")
    async def api_pause_session(request: Request, task_id: str) -> Response:
        try:
            validate_safe_id(task_id, label="session_id")
            task = await container.scheduler.pause_session(task_id)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return json_response({"error": str(exc)}, status=409)
        if is_htmx(request):
            if _query_param(request, "from") == "list":
                return Response(204, headers=[(b"HX-Trigger", b"wm:sessions-refresh")])
            ctx = await _load_session_detail_context(container, task.id)
            return render_template(jinja_env, request, "partials/session_header.html", ctx)
        return json_response({"session": _task_to_dict(task)})

    @app.router.post("/api/sessions/{task_id}/resume")
    async def api_resume_session(request: Request, task_id: str) -> Response:
        body = await _parse_body(request)
        prompt = str(body.get("prompt") or "").strip() or None
        try:
            validate_safe_id(task_id, label="session_id")
            task = await container.scheduler.resume_session(task_id, prompt=prompt)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return json_response({"error": str(exc)}, status=409)
        if is_htmx(request):
            if _query_param(request, "from") == "list":
                return Response(204, headers=[(b"HX-Trigger", b"wm:sessions-refresh")])
            ctx = await _load_session_detail_context(container, task.id)
            return render_template(jinja_env, request, "partials/session_header.html", ctx)
        return json_response({"session": _task_to_dict(task)}, status=202)

    @app.router.post("/api/sessions/{task_id}/cancel")
    async def api_cancel_session(request: Request, task_id: str) -> Response:
        try:
            validate_safe_id(task_id, label="session_id")
            task = await container.scheduler.cancel_session(task_id)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        if is_htmx(request):
            if _query_param(request, "from") == "list":
                return htmx_trigger("wm:sessions-refresh")
            ctx = await _load_session_detail_context(container, task.id)
            return render_template(jinja_env, request, "partials/session_header.html", ctx)
        return json_response({"session": _task_to_dict(task)})

    @app.router.delete("/api/sessions/{task_id}")
    @app.router.post("/api/sessions/{task_id}/delete")
    async def api_delete_session(request: Request, task_id: str) -> Response:
        body = await _parse_body(request)
        q_cleanup = _query_param(request, "cleanup_worktree", "")
        cleanup_wt = (
            _as_bool(q_cleanup, default=True)
            if q_cleanup != ""
            else _as_bool(body.get("cleanup_worktree"), default=True)
        )
        try:
            validate_safe_id(task_id, label="session_id")
            existing = await container.session_runner.resolve_session(task_id)
            await container.session_runner.check_no_open_pull_requests(existing.id)
            sched = container.scheduler.get_status()
            if (
                existing.id in sched["running_task_ids"]
                or existing.id in sched["queued_task_ids"]
            ):
                await container.scheduler.cancel_session(existing.id)
            deleted = await container.session_runner.delete_session(
                existing.id, cleanup_worktree=cleanup_wt
            )
        except OpenPullRequestsError as exc:
            return json_response({"error": str(exc)}, status=409)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)

        if is_htmx(request):
            if _query_param(request, "from") == "list":
                return Response(204, headers=[(b"HX-Trigger", b"wm:sessions-refresh")])
            resp = Response(204)
            resp.add_header(b"HX-Redirect", b"/sessions")
            return resp
        return json_response({"deleted": deleted.id, "cleanup_worktree": cleanup_wt})

    async def _handle_work_unit_resume(
        request: Request, wu_id: str, *, from_start: bool
    ) -> Response:
        body = await _parse_body(request)
        hint = str(body.get("hint") or "").strip() or None
        try:
            validate_safe_id(wu_id, label="work_unit_id")
            task = await container.scheduler.enqueue_work_unit_resume(
                wu_id, from_start=from_start, hint=hint
            )
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return json_response({"error": str(exc)}, status=409)
        if is_htmx(request):
            ctx = await _load_session_detail_context(container, task.id)
            return render_template(jinja_env, request, "partials/work_units_panel.html", ctx)
        return json_response(
            {"task_id": task.id, "work_unit_id": wu_id, "status": task.status.value},
            status=202,
        )

    @app.router.post("/api/work-units/{wu_id}/resume")
    async def api_resume_work_unit(request: Request, wu_id: str) -> Response:
        return await _handle_work_unit_resume(request, wu_id, from_start=False)

    @app.router.post("/api/work-units/{wu_id}/retry")
    async def api_retry_work_unit(request: Request, wu_id: str) -> Response:
        return await _handle_work_unit_resume(request, wu_id, from_start=True)

    @app.router.get("/api/work-units/{wu_id}/logs")
    async def api_work_unit_logs(_request: Request, wu_id: str) -> Response:
        try:
            validate_safe_id(wu_id, label="work_unit_id")
            logs = await container.session_runner.get_work_unit_logs(wu_id)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        return json_response({"work_unit_id": wu_id, "logs": logs})

    @app.router.get("/api/sessions/{task_id}/diff")
    async def api_session_diff(request: Request, task_id: str) -> Response:
        repo = _query_param(request, "repo", "").strip()
        try:
            validate_safe_id(task_id, label="session_id")
            sub_repos: list[str] | None = None
            if repo:
                validate_safe_id(repo, label="repo")
                if repo not in container.config.workspace.sub_repos:
                    return json_response({"error": f"Unknown sub-repo '{repo}'."}, status=400)
                sub_repos = [repo]
            task = await container.session_runner.resolve_session(task_id)
            diffs = await container.worktree_manager.get_structured_diff(
                task.id, sub_repos=sub_repos
            )
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)

        if is_htmx(request):
            ctx = await _load_session_detail_context(container, task.id, diffs=diffs)
            return render_template(
                jinja_env,
                request,
                "partials/diff_panel.html",
                ctx,
            )
        return json_response({"task_id": task.id, "diffs": diffs})

    @app.router.post("/api/sessions/{task_id}/approve")
    async def api_approve_session(request: Request, task_id: str) -> Response:
        try:
            validate_safe_id(task_id, label="session_id")
            task = await container.scheduler.approve_session(task_id)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        except ApprovalError as exc:
            if is_htmx(request):
                ctx = await _load_session_detail_context(container, task_id)
                return render_template(jinja_env, request, "partials/session_header.html", ctx)
            return json_response({"error": str(exc)}, status=502)
        except RuntimeError as exc:
            return json_response({"error": str(exc)}, status=409)
        if is_htmx(request):
            if _query_param(request, "from") == "list":
                return htmx_trigger("wm:sessions-refresh")
            ctx = await _load_session_detail_context(container, task.id)
            return render_template(jinja_env, request, "partials/session_header.html", ctx)
        return json_response({"session": _task_to_dict(task)}, status=200)

    @app.router.post("/api/sessions/{task_id}/request-changes")
    async def api_request_changes(request: Request, task_id: str) -> Response:
        body = await _parse_body(request)
        feedback = str(body.get("feedback") or "").strip()
        try:
            validate_safe_id(task_id, label="session_id")
            task = await container.scheduler.send_message(task_id, feedback)
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)
        except RuntimeError as exc:
            return json_response({"error": str(exc)}, status=409)
        if is_htmx(request):
            if _query_param(request, "from") == "list":
                return htmx_trigger("wm:sessions-refresh")
            ctx = await _load_session_detail_context(container, task.id)
            return render_template(jinja_env, request, "partials/session_header.html", ctx)
        return json_response({"session": _task_to_dict(task)}, status=202)

    def _sse_stream(request: Request, task_id: str | None) -> ServerSentEventsResponse:
        after_seq = _extract_last_event_id(request)
        replay_only = _as_bool(_query_param(request, "replay_only", "0"))

        async def _provider() -> AsyncIterable[ServerSentEvent]:
            last_sent_seq = after_seq
            async with container.event_bus.subscribe(task_id) as queue:
                historical = await container.storage.list_events_since(
                    task_id, after_seq=after_seq, limit=200
                )
                for seq, ev in historical:
                    last_sent_seq = max(last_sent_seq, seq)
                    payload = {
                        "seq": seq,
                        "id": ev.id,
                        "task_id": ev.task_id,
                        "source": ev.source,
                        "event_type": ev.event_type,
                        "content": ev.content,
                        "metadata": ev.metadata,
                        "timestamp": ev.timestamp,
                    }
                    yield ServerSentEvent(
                        data=payload,
                        event="wintermute",
                        id=str(seq),
                    )
                if replay_only:
                    return

                while not container.event_bus.closed:
                    try:
                        live = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except TimeoutError:
                        if container.event_bus.closed:
                            return
                        yield ServerSentEvent(data="", comment="keepalive")
                        continue
                    except asyncio.CancelledError:
                        return
                    if live is None:
                        return
                    if live.seq is not None and live.seq <= last_sent_seq:
                        continue
                    if live.seq is not None:
                        last_sent_seq = live.seq
                    payload = {
                        "seq": live.seq,
                        "task_id": live.task_id,
                        "event_type": live.event_type,
                        "payload": live.payload,
                        "content": live.payload.get("content", ""),
                        "timestamp": live.timestamp,
                    }
                    yield ServerSentEvent(
                        data=payload,
                        event="wintermute",
                        id=str(live.seq) if live.seq is not None else None,
                    )

        return ServerSentEventsResponse(_provider)

    @app.router.get("/api/events")
    async def api_global_events(request: Request) -> Response:
        return _sse_stream(request, None)

    @app.router.get("/api/sessions/{task_id}/events")
    async def api_session_events(request: Request, task_id: str) -> Response:
        try:
            validate_safe_id(task_id, label="session_id")
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        return _sse_stream(request, task_id)
