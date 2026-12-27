"""Wintermute orchestration tool builders (separated from rig/MCP synthesis)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from app.application.ports import EventCallback
from app.bootstrap.config import AgentRoleConfig, WintermuteConfig
from app.bootstrap.telemetry import record_span_exception


def _parse_str_list(raw: Any, default_csv: str = "") -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [s.strip() for s in raw.split(",") if s.strip()]
    if default_csv:
        return [s.strip() for s in default_csv.split(",") if s.strip()]
    return []


async def _invoke_submit_dag(
    *,
    submit_dag_callback: Callable[..., Awaitable[str]],
    parsed_nodes: list[Any],
    default_domain: str,
    default_pipeline_template: str,
    default_complexity: str,
    default_skills: str,
) -> str:
    normalized_nodes: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed_nodes):
        if not isinstance(item, dict):
            return f"Error: DAG node[{idx}] must be an object."
        node_key = str(item.get("node_key") or item.get("id") or f"node_{idx + 1}").strip()
        title = str(item.get("title") or "").strip()
        domain = str(item.get("domain") or default_domain or "").strip()
        if not domain:
            return f"Error: DAG node '{node_key}' is missing required 'domain'."
        normalized_nodes.append(
            {
                "node_key": node_key,
                "title": title,
                "domain": domain,
                "target": str(item.get("target") or "").strip(),
                "file_scopes": _parse_str_list(item.get("file_scopes")),
                "depends_on": _parse_str_list(item.get("depends_on")),
                "pipeline_template": str(
                    item.get("pipeline_template") or default_pipeline_template or ""
                ).strip(),
                "complexity": str(
                    item.get("complexity") or default_complexity or "simple"
                ).strip(),
                "skills": _parse_str_list(item.get("skills"), default_skills),
                "prompt": str(item.get("prompt") or "").strip(),
            }
        )
    return await submit_dag_callback(nodes=normalized_nodes)


def _build_dispatch_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def dispatch_work_unit(
        domain: str,
        target: str = "",
        pipeline_template: str = "",
        complexity: str = "simple",
        skills: str = "",
        prompt: str = "",
        fast_path: bool = False,
    ) -> str:
        """Dispatch a typed WorkUnit into the stage-gate pipeline engine."""
        if cb is not None:
            return await cb(
                domain=domain,
                target=target,
                pipeline_template=pipeline_template,
                complexity=complexity,
                skills=[s.strip() for s in skills.split(",") if s.strip()],
                prompt=prompt,
                fast_path=bool(fast_path),
            )
        return (
            f"Queued work unit: domain={domain}, target={target}, "
            f"pipeline_template={pipeline_template or 'auto'}, complexity={complexity}, "
            f"skills={skills or 'auto'}, fast_path={bool(fast_path)}."
        )

    return dispatch_work_unit


def _build_batch_dispatch_tool(
    dispatch_cb: Callable[..., Awaitable[str]] | None,
    batch_dispatch_cb: Callable[..., Awaitable[str]] | None,
    submit_dag_cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def dispatch_work_units(
        units_json: str,
        default_domain: str = "",
        default_pipeline_template: str = "",
        default_complexity: str = "simple",
        default_skills: str = "",
    ) -> str:
        """Dispatch multiple WorkUnits in a single tool call."""
        try:
            parsed = json.loads(units_json)
        except Exception as exc:
            return f"Error: invalid units_json ({exc}). Pass a JSON array of work unit objects."
        if not isinstance(parsed, list) or not parsed:
            return "Error: units_json must be a non-empty JSON array of work unit objects."

        has_dag_fields = any(
            isinstance(item, dict)
            and any(k in item for k in ("depends_on", "file_scopes", "node_key", "id"))
            for item in parsed
        )
        if has_dag_fields and submit_dag_cb is not None:
            return await _invoke_submit_dag(
                submit_dag_callback=submit_dag_cb,
                parsed_nodes=parsed,
                default_domain=default_domain,
                default_pipeline_template=default_pipeline_template,
                default_complexity=default_complexity,
                default_skills=default_skills,
            )

        if batch_dispatch_cb is not None:
            normalized_items: list[dict[str, Any]] = []
            skipped: list[str] = []
            for idx, item in enumerate(parsed):
                if not isinstance(item, dict):
                    skipped.append(f"[{idx}] skipped (not an object)")
                    continue
                domain = str(item.get("domain") or default_domain or "").strip()
                if not domain:
                    skipped.append(f"[{idx}] skipped (missing domain)")
                    continue
                normalized_items.append(
                    {
                        "domain": domain,
                        "target": str(item.get("target") or "").strip(),
                        "pipeline_template": str(
                            item.get("pipeline_template") or default_pipeline_template or ""
                        ).strip(),
                        "complexity": str(
                            item.get("complexity") or default_complexity or "simple"
                        ).strip(),
                        "skills": _parse_str_list(item.get("skills"), default_skills),
                        "prompt": str(item.get("prompt") or "").strip(),
                        "fast_path": bool(item.get("fast_path", False)),
                    }
                )
            if not normalized_items:
                return "Dispatched 0 WorkUnit(s):\n" + "\n".join(f"- {s}" for s in skipped)
            batch_res = await batch_dispatch_cb(items=normalized_items)
            if skipped:
                return batch_res + "\n" + "\n".join(f"- {s}" for s in skipped)
            return batch_res

        results: list[str] = []
        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                results.append(f"[{idx}] skipped (not an object)")
                continue
            domain = str(item.get("domain") or default_domain or "").strip()
            target = str(item.get("target") or "").strip()
            pipeline_template = str(
                item.get("pipeline_template") or default_pipeline_template or ""
            ).strip()
            complexity = str(item.get("complexity") or default_complexity or "simple").strip()
            skills_list = _parse_str_list(item.get("skills"), default_skills)
            prompt = str(item.get("prompt") or "").strip()
            fast_path = bool(item.get("fast_path", False))
            if not domain:
                results.append(f"[{idx}] skipped (missing domain)")
                continue
            if dispatch_cb is not None:
                res = await dispatch_cb(
                    domain=domain,
                    target=target,
                    pipeline_template=pipeline_template,
                    complexity=complexity,
                    skills=skills_list,
                    prompt=prompt,
                    fast_path=fast_path,
                )
                results.append(res)
            else:
                results.append(
                    f"Queued work unit: domain={domain}, target={target}, "
                    f"pipeline_template={pipeline_template or 'auto'}."
                )
        return f"Dispatched {len(results)} WorkUnit(s):\n" + "\n".join(f"- {r}" for r in results)

    return dispatch_work_units


def _build_submit_dag_tool(
    submit_dag_cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def submit_work_unit_dag(
        dag_json: str,
        default_domain: str = "",
        default_pipeline_template: str = "",
        default_complexity: str = "simple",
        default_skills: str = "",
    ) -> str:
        """Submit a full WorkUnit DAG upfront for topological validation and execution."""
        try:
            parsed = json.loads(dag_json)
        except Exception as exc:
            return f"Error: invalid dag_json ({exc}). Pass a JSON array of DAG node objects."
        if isinstance(parsed, dict) and isinstance(parsed.get("nodes"), list):
            parsed = parsed["nodes"]
        if not isinstance(parsed, list) or not parsed:
            return "Error: dag_json must be a non-empty JSON array of DAG node objects."
        if submit_dag_cb is None:
            return f"Queued DAG with {len(parsed)} node(s)."
        return await _invoke_submit_dag(
            submit_dag_callback=submit_dag_cb,
            parsed_nodes=parsed,
            default_domain=default_domain,
            default_pipeline_template=default_pipeline_template,
            default_complexity=default_complexity,
            default_skills=default_skills,
        )

    return submit_work_unit_dag


def _build_troubleshoot_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def dispatch_troubleshooter(
        focus: str = "",
        include_git_diff: bool = True,
        work_unit_id: str = "",
    ) -> str:
        """Dispatch an out-of-DAG troubleshooter with curated failure evidence and git diff."""
        if cb is not None:
            kwargs: dict[str, Any] = {"focus": focus, "include_git_diff": bool(include_git_diff)}
            if work_unit_id.strip():
                kwargs["work_unit_id"] = work_unit_id.strip()
            return await cb(**kwargs)
        return "Out-of-DAG troubleshooter unavailable outside escalation recovery."

    return dispatch_troubleshooter


def _build_retry_work_unit_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def retry_work_unit(
        guidance: str = "",
        from_start: bool = False,
        work_unit_id: str = "",
    ) -> str:
        """Retry the escalated WorkUnit on the same DAG node."""
        if cb is not None:
            kwargs: dict[str, Any] = {"guidance": guidance, "from_start": bool(from_start)}
            if work_unit_id.strip():
                kwargs["work_unit_id"] = work_unit_id.strip()
            return await cb(**kwargs)
        return "retry_work_unit unavailable outside escalation recovery."

    return retry_work_unit


def _build_replace_work_unit_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def replace_work_unit(
        prompt: str,
        title: str = "",
        pipeline_template: str = "",
        complexity: str = "",
        skills: str = "",
        work_unit_id: str = "",
    ) -> str:
        """Replace the escalated WorkUnit on the same DAG node with a new WorkUnit."""
        if cb is not None:
            skills_list = [s.strip() for s in skills.split(",") if s.strip()] if skills else None
            kwargs: dict[str, Any] = {
                "prompt": prompt,
                "title": title,
                "pipeline_template": pipeline_template,
                "complexity": complexity,
                "skills": skills_list,
            }
            if work_unit_id.strip():
                kwargs["work_unit_id"] = work_unit_id.strip()
            return await cb(**kwargs)
        return "replace_work_unit unavailable outside escalation recovery."

    return replace_work_unit


def _build_escalate_tool(
    cb: Callable[..., Awaitable[str]] | None,
    *,
    tool_name: str = "escalate_to_orchestrator",
) -> Callable[..., Awaitable[str]]:
    async def escalate_to_orchestrator(
        brief: str,
        domain: str = "",
        target: str = "",
    ) -> str:
        """Escalate a blocked, no-op, or ambiguous WorkUnit back to the Orchestrator."""
        if cb is not None:
            return await cb(brief=brief, domain=domain, target=target)
        return f"Escalated to orchestrator: domain={domain or 'auto'}, target={target or 'none'}."

    escalate_to_orchestrator.__name__ = tool_name
    return escalate_to_orchestrator


def _build_resolve_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def resolve_work_unit(summary: str, work_unit_id: str = "") -> str:
        """Confirm a WorkUnit (by id or key) is already satisfied and mark it COMPLETED."""
        if cb is not None:
            return await cb(summary=summary, work_unit_id=work_unit_id)
        return (
            f"Resolved work unit {work_unit_id or 'active'} as COMPLETED (no changes required): "
            f"{summary}"
        )

    return resolve_work_unit


def _build_skip_work_unit_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def skip_work_unit(reason: str, work_unit_id: str = "") -> str:
        """Explicitly skip an obsolete or unneeded WorkUnit (by id or key) so downstream deps unblock."""
        if cb is not None:
            return await cb(reason=reason, work_unit_id=work_unit_id)
        return f"Skipped work unit {work_unit_id or 'active'}: {reason}"

    return skip_work_unit


def _build_cancel_work_unit_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def cancel_work_unit(reason: str, work_unit_id: str = "") -> str:
        """Cancel a WorkUnit (by id or key) that should no longer be executed."""
        if cb is not None:
            return await cb(reason=reason, work_unit_id=work_unit_id)
        return f"Cancelled work unit {work_unit_id or 'active'}: {reason}"

    return cancel_work_unit


def _build_commit_verified_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def commit_verified_work_unit(
        summary: str = "",
        work_unit_id: str = "",
        commit_message: str = "",
    ) -> str:
        """Run domain validation on existing uncommitted worktree edits, commit if green, and mark COMPLETED."""
        if cb is not None:
            return await cb(
                summary=summary,
                work_unit_id=work_unit_id,
                commit_message=commit_message,
            )
        return f"Validated and committed work unit {work_unit_id or 'active'}."

    return commit_verified_work_unit


def _build_discard_worktree_paths_tool(
    callback: Callable[..., Awaitable[str]],
) -> Callable[..., Awaitable[str]]:
    async def discard_worktree_paths(
        repo: str,
        paths: list[str],
        reason: str = "",
    ) -> str:
        """Discard specific uncommitted file paths in a session repository worktree.

        Use only to clean up out-of-scope build side effects or when explicitly
        instructed by the operator.
        """
        return await callback(repo=repo, paths=paths, reason=reason)

    return discard_worktree_paths


def _build_status_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def get_work_unit_status() -> str:
        """Return the structured execution ledger for all WorkUnits in the current session."""
        if cb is not None:
            return await cb()
        return "No WorkUnits recorded in the current session."

    return get_work_unit_status


def _build_update_focus_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def update_focus(focus: str) -> str:
        """Update the concise live status summary shown for the orchestrator in Mission Control."""
        cleaned = " ".join(str(focus or "").split()).strip()
        if not cleaned:
            return "Error: focus must be a non-empty string."
        if len(cleaned) > 120:
            cleaned = cleaned[:119].rstrip() + "…"
        if cb is not None:
            return await cb(focus=cleaned)
        return f"Focus updated: {cleaned}"

    return update_focus


def _build_update_steps_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    valid_statuses = frozenset({"pending", "in_progress", "done", "skipped", "failed"})

    async def update_steps(steps_json: str) -> str:
        """Update the live checklist of orchestrator steps shown in Mission Control."""
        try:
            parsed = json.loads(steps_json)
        except Exception as exc:
            return f"Error: invalid steps_json ({exc}). Pass a JSON array of step objects."
        if not isinstance(parsed, list) or not parsed:
            return "Error: steps_json must be a non-empty JSON array of step objects."
        if len(parsed) > 12:
            return "Error: steps_json supports at most 12 steps."

        normalized: list[dict[str, str]] = []
        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                return f"Error: step[{idx}] must be an object with 'title' and 'status'."
            title = " ".join(str(item.get("title") or "").split()).strip()
            if not title:
                return f"Error: step[{idx}] title must be non-empty."
            status = str(item.get("status") or "pending").strip().lower()
            if status not in valid_statuses:
                return (
                    f"Error: step[{idx}] has invalid status '{status}'. "
                    "Allowed: pending, in_progress, done, skipped, failed."
                )
            normalized.append({"title": title, "status": status})

        if cb is not None:
            return await cb(steps=normalized)
        return f"Updated {len(normalized)} step(s)."

    return update_steps


def _build_complete_session_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def complete_session(
        summary: str,
        highlights: str = "",
        follow_ups: str = "",
    ) -> str:
        """Submit the final structured session completion report."""
        if cb is not None:
            return await cb(summary=summary, highlights=highlights, follow_ups=follow_ups)
        return f"Completion report recorded: {summary}"

    return complete_session


def _build_create_pr_tool(
    cb: Callable[..., Awaitable[str]] | None,
) -> Callable[..., Awaitable[str]]:
    async def create_pull_request(
        title: str,
        body: str = "",
        base: str = "main",
        repo: str = "",
    ) -> str:
        """Push the session branch and open a GitHub Pull Request for modified repositories."""
        if cb is not None:
            from opentelemetry import trace

            try:
                return await cb(title=title, body=body, base=base, repo=repo)
            except Exception as exc:
                cur_span = trace.get_current_span()
                if cur_span.is_recording():
                    record_span_exception(cur_span, exc)
                raise
        return "Pull request tool unavailable outside an active session."

    return create_pull_request


def _build_http_fetch_tool(
    config: WintermuteConfig,
    network_client: Any,
    *,
    task_id: str | None = None,
    event_callback: EventCallback | None = None,
) -> Callable[..., Awaitable[str]]:
    async def http_fetch(url: str, max_chars: int = 8000) -> str:
        """Fetch an HTTP/HTTPS URL on the host with domain policy checks and egress logging."""
        from app.adapters.outbound.network_client import NetworkEgressClient

        client = network_client or NetworkEgressClient(config=config)
        return await client.fetch(
            url,
            task_id=task_id,
            max_chars=max_chars,
            event_callback=event_callback,
        )

    return http_fetch


def collect_orchestration_tools(
    *,
    role_cfg: AgentRoleConfig | None,
    config: WintermuteConfig,
    network_client: Any,
    reload_tools_fn: Callable[[], str],
    reload_config_fn: Callable[[], str],
    task_id: str | None = None,
    dispatch_callback: Callable[..., Awaitable[str]] | None = None,
    batch_dispatch_callback: Callable[..., Awaitable[str]] | None = None,
    submit_dag_callback: Callable[..., Awaitable[str]] | None = None,
    troubleshoot_callback: Callable[..., Awaitable[str]] | None = None,
    retry_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
    replace_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
    escalate_callback: Callable[..., Awaitable[str]] | None = None,
    resolve_callback: Callable[..., Awaitable[str]] | None = None,
    skip_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
    cancel_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
    commit_verified_callback: Callable[..., Awaitable[str]] | None = None,
    discard_worktree_paths_callback: Callable[..., Awaitable[str]] | None = None,
    status_callback: Callable[..., Awaitable[str]] | None = None,
    complete_session_callback: Callable[..., Awaitable[str]] | None = None,
    create_pr_callback: Callable[..., Awaitable[str]] | None = None,
    focus_callback: Callable[..., Awaitable[str]] | None = None,
    steps_callback: Callable[..., Awaitable[str]] | None = None,
    event_callback: EventCallback | None = None,
) -> list[Callable[..., Any]]:
    """Build role-filtered Wintermute orchestration tools."""
    if role_cfg is None or not role_cfg.allowed_tools:
        return []

    builders: list[tuple[str, Callable[[], Callable[..., Any]]]] = [
        ("reload_rig_tools", lambda: reload_tools_fn),
        ("reload_wintermute_config", lambda: reload_config_fn),
        ("dispatch_work_unit", lambda: _build_dispatch_tool(dispatch_callback)),
        (
            "dispatch_work_units",
            lambda: _build_batch_dispatch_tool(
                dispatch_callback, batch_dispatch_callback, submit_dag_callback
            ),
        ),
        ("submit_work_unit_dag", lambda: _build_submit_dag_tool(submit_dag_callback)),
        ("dispatch_troubleshooter", lambda: _build_troubleshoot_tool(troubleshoot_callback)),
        ("retry_work_unit", lambda: _build_retry_work_unit_tool(retry_work_unit_callback)),
        ("replace_work_unit", lambda: _build_replace_work_unit_tool(replace_work_unit_callback)),
        (
            "escalate_to_orchestrator",
            lambda: _build_escalate_tool(escalate_callback, tool_name="escalate_to_orchestrator"),
        ),
        (
            "escalate_to_tech_lead",
            lambda: _build_escalate_tool(escalate_callback, tool_name="escalate_to_tech_lead"),
        ),
        ("resolve_work_unit", lambda: _build_resolve_tool(resolve_callback)),
        ("skip_work_unit", lambda: _build_skip_work_unit_tool(skip_work_unit_callback)),
        ("cancel_work_unit", lambda: _build_cancel_work_unit_tool(cancel_work_unit_callback)),
        ("commit_verified_work_unit", lambda: _build_commit_verified_tool(commit_verified_callback)),
        ("get_work_unit_status", lambda: _build_status_tool(status_callback)),
        ("complete_session", lambda: _build_complete_session_tool(complete_session_callback)),
        ("create_pull_request", lambda: _build_create_pr_tool(create_pr_callback)),
        ("update_focus", lambda: _build_update_focus_tool(focus_callback)),
        ("update_steps", lambda: _build_update_steps_tool(steps_callback)),
        (
            "http_fetch",
            lambda: _build_http_fetch_tool(
                config, network_client, task_id=task_id, event_callback=event_callback
            ),
        ),
    ]
    if discard_worktree_paths_callback is not None:
        builders.append(
            (
                "discard_worktree_paths",
                lambda: _build_discard_worktree_paths_tool(discard_worktree_paths_callback),
            )
        )
    return [builder() for tool_name, builder in builders if role_cfg.is_tool_allowed(tool_name)]
