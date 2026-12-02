"""Web Admin Console routes: budgets/pricing, concurrency/locks/worktrees, platform introspection, memory."""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from typing import Any

from blacksheep import Application, Request, Response
from blacksheep import json as json_response
from jinja2 import Environment

from app.adapters.inbound.web.rendering import is_htmx, render_template
from app.adapters.inbound.web.routes_sessions import _as_bool, _parse_body, _query_param
from app.adapters.inbound.web.security import safe_resolve_under, validate_safe_id
from app.bootstrap.container import AppContainer
from app.domain.models import AgentRole, TaskStatus, utcnow_iso


async def _load_budget_context(container: AppContainer) -> dict[str, Any]:
    month_label = utcnow_iso()[:7]
    day_label = utcnow_iso()[:10]
    daily_usd = await container.storage.get_daily_usd_spent(day_label)
    monthly_usd = await container.storage.get_monthly_usd_spent(month_label)
    monthly_history = await container.storage.list_monthly_spend(limit=12)
    breakdowns = await container.storage.get_cost_breakdowns()
    recent_ledger = await container.storage.list_cost_ledger(limit=50)
    pricing_rows = await container.storage.list_cached_pricing()
    tasks = await container.storage.list_tasks(limit=30)
    stats = await container.storage.get_session_stats([t.id for t in tasks])
    policy = container.config.cost.policy
    session_budgets = []
    for t in tasks:
        _, _, spent = stats.get(t.id, (0, 0, 0.0))
        base = t.max_usd if t.max_usd is not None else policy.max_task_usd
        eff = base + t.extra_usd_granted
        session_budgets.append(
            {
                "id": t.id,
                "title": t.title,
                "status": t.status.value,
                "spent_usd": spent,
                "limit_usd": eff,
                "extra_usd_granted": t.extra_usd_granted,
                "remaining_usd": max(0.0, eff - spent),
            }
        )
    return {
        "month_label": month_label,
        "day_label": day_label,
        "configured_model_ids": sorted({p.model for p in container.config.models.values()}),
        "daily_usd_spent": daily_usd,
        "max_daily_usd": policy.max_daily_usd,
        "max_task_usd": policy.max_task_usd,
        "monthly_usd_spent": monthly_usd,
        "monthly_history": [
            {"month": m, "total_usd": usd, "total_tokens": u.total_tokens}
            for m, usd, u in monthly_history
        ],
        "breakdowns": breakdowns,
        "session_budgets": session_budgets,
        "recent_ledger": [
            {
                "id": e.id,
                "task_id": e.task_id,
                "role": e.role,
                "model_id": e.model_id,
                "total_tokens": e.usage.total_tokens,
                "usd_cost": e.usd_cost,
                "timestamp": e.timestamp,
            }
            for e in recent_ledger
        ],
        "pricing_cache": [
            {
                "model_id": p.model_id,
                "input_cost_per_1m": p.input_cost_per_1m,
                "cached_input_cost_per_1m": p.cached_input_cost_per_1m,
                "output_cost_per_1m": p.output_cost_per_1m,
                "thinking_cost_per_1m": p.thinking_cost_per_1m,
                "source": p.source,
                "fetched_at": p.fetched_at,
            }
            for p in pricing_rows
        ],
    }


_SESSION_ID_PATH_RE = re.compile(r"\b(session_[0-9a-f]+)\b")


def _collect_runtime_ops_sync(db_path: Path, sessions_dir: Path) -> dict[str, Any]:
    """Collect DB/session disk usage and live child subprocesses via psutil."""
    from app.adapters.outbound.worktree_manager import _dir_size_bytes

    db_bytes = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        try:
            if p.is_file():
                db_bytes += p.stat().st_size
        except OSError:
            pass
    sessions_bytes = _dir_size_bytes(sessions_dir) if sessions_dir.is_dir() else 0

    subprocesses: list[dict[str, Any]] = []
    try:
        import psutil

        now = time.time()
        proc = psutil.Process()
        for child in proc.children(recursive=True):
            try:
                with child.oneshot():
                    cmdline = child.cmdline()
                    mem = child.memory_info()
                    ctime = child.create_time()
                    try:
                        child_env = child.environ()
                    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                        child_env = {}
                    task_id = str(child_env.get("WINTERMUTE_TASK_ID") or "").strip()
                    work_unit_id = str(child_env.get("WINTERMUTE_WORK_UNIT_ID") or "").strip()
                    if not task_id:
                        for candidate in (
                            child_env.get("STRAYLIGHT_BUILDER_ROOT", ""),
                            child_env.get("STRAYLIGHT_PACKAGES_ROOT", ""),
                            " ".join(cmdline) if cmdline else "",
                        ):
                            m = _SESSION_ID_PATH_RE.search(str(candidate))
                            if m:
                                task_id = m.group(1)
                                break
                    if not task_id:
                        try:
                            m = _SESSION_ID_PATH_RE.search(child.cwd())
                            if m:
                                task_id = m.group(1)
                        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                            pass
                    subprocesses.append(
                        {
                            "pid": child.pid,
                            "ppid": child.ppid(),
                            "name": child.name(),
                            "cmdline": " ".join(cmdline) if cmdline else child.name(),
                            "status": child.status(),
                            "rss_bytes": int(mem.rss),
                            "uptime_seconds": max(0, int(now - ctime)),
                            "task_id": task_id,
                            "work_unit_id": work_unit_id,
                        }
                    )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception:
        pass
    subprocesses.sort(key=lambda s: s["pid"])
    return {
        "db_bytes": db_bytes,
        "sessions_bytes": sessions_bytes,
        "subprocesses": subprocesses,
    }


async def _load_operations_context(container: AppContainer) -> dict[str, Any]:
    sched = container.scheduler.get_status()
    disk_wts, runtime_ops, tasks_list = await asyncio.gather(
        container.worktree_manager.list_disk_worktrees(),
        asyncio.to_thread(
            _collect_runtime_ops_sync,
            container.config.workspace.db_path,
            container.config.workspace.sessions_dir,
        ),
        container.storage.list_tasks(limit=500),
    )
    all_tasks = {t.id: t for t in tasks_list}
    running_set = set(sched["running_task_ids"])
    queued_set = set(sched["queued_task_ids"])

    worktrees: list[dict[str, Any]] = []
    total_wt_bytes = 0
    total_bld_bytes = 0
    for entry in disk_wts:
        tid = entry["task_id"]
        t = all_tasks.get(tid)
        active = tid in running_set or tid in queued_set or (
            t is not None and t.status in {TaskStatus.RUNNING, TaskStatus.QUEUED}
        )
        orphaned = t is None
        prunable = not active and (
            orphaned
            or (t is not None and t.status in {
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
                TaskStatus.PAUSED,
            })
        )
        total_wt_bytes += int(entry.get("worktree_bytes", 0))
        total_bld_bytes += int(entry.get("build_bytes", 0))
        worktrees.append(
            {
                **entry,
                "session_title": t.title if t else "(orphaned — no session row)",
                "session_status": t.status.value if t else "ORPHANED",
                "active": active,
                "orphaned": orphaned,
                "prunable": prunable,
            }
        )

    disk_usage = {
        "worktrees_bytes": total_wt_bytes,
        "builds_bytes": total_bld_bytes,
        "db_bytes": runtime_ops["db_bytes"],
        "sessions_bytes": runtime_ops["sessions_bytes"],
        "total_bytes": (
            total_wt_bytes
            + total_bld_bytes
            + runtime_ops["db_bytes"]
            + runtime_ops["sessions_bytes"]
        ),
    }

    subprocesses = list(runtime_ops["subprocesses"])
    wu_ids = sorted({p["work_unit_id"] for p in subprocesses if p.get("work_unit_id")})
    wu_map: dict[str, Any] = {}
    if wu_ids:
        fetched_wus = await asyncio.gather(
            *(container.storage.get_work_unit(wid) for wid in wu_ids),
            return_exceptions=True,
        )
        for wid, wu_obj in zip(wu_ids, fetched_wus, strict=True):
            if not isinstance(wu_obj, BaseException) and wu_obj is not None:
                wu_map[wid] = wu_obj

    for p in subprocesses:
        tid = p.get("task_id") or ""
        wid = p.get("work_unit_id") or ""
        wu_obj = wu_map.get(wid) if wid else None
        task_obj = all_tasks.get(tid) if tid else None
        if wid:
            p["work_unit_label"] = (
                (wu_obj.target or wu_obj.title or wu_obj.domain)
                if wu_obj is not None
                else wid
            )
            p["work_unit_href"] = f"/sessions/{tid}#wu={wid}" if tid else ""
        elif tid:
            p["work_unit_label"] = "orchestrator"
            p["work_unit_href"] = f"/sessions/{tid}#wu=orchestrator"
        else:
            p["work_unit_label"] = ""
            p["work_unit_href"] = ""
        p["session_title"] = task_obj.title if task_obj is not None else ""

    return {
        "scheduler": sched,
        "build_locks": sched["build_locks"],
        "worktrees": worktrees,
        "disk_usage": disk_usage,
        "subprocesses": subprocesses,
    }


def _load_platform_context(
    container: AppContainer, *, role_filter: str = "senior_coder", domain_filter: str = ""
) -> dict[str, Any]:
    cfg = container.config
    models = [
        {
            "alias": alias,
            "provider": p.provider,
            "model": p.model,
            "base_url": p.base_url,
            "vertex": p.vertex,
            "lightweight": p.lightweight,
            "is_local": p.is_local,
        }
        for alias, p in sorted(cfg.models.items())
    ]
    agents = [
        {
            "role": name,
            "model": a.model,
            "description": a.description,
            "read_only": a.read_only,
            "thinking_level": a.thinking_level,
            "compaction_token_threshold": a.compaction_token_threshold,
            "max_model_calls": a.max_model_calls,
            "max_tool_calls": a.max_tool_calls,
            "max_total_tokens": a.max_total_tokens,
            "skills": list(a.skills),
            "allowed_subagents": list(a.allowed_subagents),
            "allowed_tools": list(a.allowed_tools),
            "denied_tools": list(a.denied_tools),
        }
        for name, a in sorted(cfg.agents.items())
    ]
    pipelines = [
        {
            "name": name,
            "description": tpl.description,
            "max_retries_per_gate": tpl.max_retries_per_gate,
            "stages": [
                {
                    "name": s.name,
                    "kind": s.kind.value,
                    "role": s.role,
                    "validators": list(s.validators),
                    "require_file_edits": s.require_file_edits,
                    "read_only": s.read_only,
                    "on_fail_goto": s.on_fail_goto,
                    "on_complete_goto": s.on_complete_goto,
                }
                for s in tpl.stages
            ],
        }
        for name, tpl in sorted(cfg.pipeline.templates.items())
    ]
    skills = [
        {
            "name": s.name,
            "description": s.description,
            "path": str(s.path) if s.path else "",
        }
        for _, s in sorted(cfg.skills.items())
    ]

    tools: list[dict[str, str]] = []
    try:
        role_enum = AgentRole(role_filter)
    except ValueError:
        role_enum = AgentRole.SENIOR_CODER
    dom = domain_filter.strip() or None
    for fn in container.just_tools.get_tools_for(role_enum, domain=dom):
        doc = (getattr(fn, "__doc__", "") or "").strip().splitlines()
        tools.append(
            {
                "name": getattr(fn, "__name__", str(fn)),
                "doc": doc[0] if doc else "",
            }
        )

    pw = cfg.package_watch
    package_watch = {
        "enabled": pw.enabled,
        "interval_hours": pw.interval_hours,
        "ignored_packages": list(pw.ignored_packages),
        "is_running": bool(
            container.package_watch is not None and container.package_watch.is_running
        ),
        "is_cve_running": bool(
            container.package_watch is not None and container.package_watch.is_cve_running
        ),
        "upgrade": {
            "enabled": pw.upgrade.enabled,
            "max_concurrency": pw.upgrade.max_concurrency,
            "request_timeout_seconds": pw.upgrade.request_timeout_seconds,
            "include_prereleases": pw.upgrade.include_prereleases,
            "anitya_base_url": pw.upgrade.anitya_base_url,
            "github_token_env": pw.upgrade.github_token_env,
            "github_token_configured": bool(
                pw.upgrade.github_token_env
                and os.environ.get(pw.upgrade.github_token_env, "").strip()
            ),
            "auto_trigger": pw.upgrade.auto_trigger,
        },
        "cve": {
            "enabled": pw.cve.enabled,
            "min_severity": pw.cve.min_severity,
            "trivy_bin": pw.cve.trivy_bin,
            "auto_trigger_critical": pw.cve.auto_trigger_critical,
        },
        "anitya_base_url": pw.upgrade.anitya_base_url,
        "github_token_env": pw.upgrade.github_token_env,
        "github_token_configured": bool(
            pw.upgrade.github_token_env
            and os.environ.get(pw.upgrade.github_token_env, "").strip()
        ),
    }

    return {
        "models": models,
        "agents": agents,
        "pipelines": pipelines,
        "domain_defaults": dict(cfg.pipeline.domain_defaults),
        "domain_test_targets": {k: list(v) for k, v in cfg.pipeline.domain_test_targets.items()},
        "skills": skills,
        "tools": tools,
        "package_watch": package_watch,
        "selected_role": role_enum.value,
        "selected_domain": dom or "",
        "roles": [r.value for r in AgentRole],
        "domains": list(cfg.workspace.sub_repos),
    }


def register_admin_routes(
    app: Application,
    container: AppContainer,
    jinja_env: Environment,
) -> None:
    @app.router.get("/admin/budget")
    async def admin_budget_page(request: Request) -> Response:
        ctx = await _load_budget_context(container)
        return render_template(jinja_env, request, "admin/budget.html", ctx)

    @app.router.get("/api/admin/budget")
    async def api_admin_budget(_request: Request) -> Response:
        return json_response(await _load_budget_context(container))

    @app.router.post("/api/sessions/{task_id}/budget")
    async def api_grant_session_budget(request: Request, task_id: str) -> Response:
        body = await _parse_body(request)
        try:
            validate_safe_id(task_id, label="session_id")
            amount = float(body.get("amount") or body.get("additional_usd") or 0.0)
            auto_resume = _as_bool(body.get("auto_resume"), default=True)
            task = await container.scheduler.grant_budget_and_maybe_resume(
                task_id, amount, auto_resume=auto_resume
            )
        except (ValueError, TypeError) as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)

        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Refresh", b"true")
            return resp
        return json_response(
            {
                "task_id": task.id,
                "status": task.status.value,
                "extra_usd_granted": task.extra_usd_granted,
            }
        )

    @app.router.post("/api/admin/budget/daily")
    async def api_update_daily_budget(request: Request) -> Response:
        body = await _parse_body(request)
        try:
            amount = float(body.get("amount") or 0.0)
            additive = _as_bool(body.get("additive"), default=False)
            auto_resume = _as_bool(body.get("auto_resume"), default=True)
            new_limit, resumed_ids = (
                await container.scheduler.update_daily_budget_and_maybe_resume(
                    amount, additive=additive, auto_resume=auto_resume
                )
            )
        except (ValueError, TypeError) as exc:
            return json_response({"error": str(exc)}, status=400)

        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Refresh", b"true")
            return resp
        return json_response({"max_daily_usd": new_limit, "resumed_task_ids": resumed_ids})

    @app.router.post("/api/admin/budget/reset")
    async def api_reset_monthly_budget(request: Request) -> Response:
        body = await _parse_body(request)
        month_prefix = str(body.get("month") or "").strip() or None
        summary, _ = await container.session_runner.reset_current_month_budget(
            month_prefix=month_prefix
        )
        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Refresh", b"true")
            return resp
        return json_response(summary)

    @app.router.get("/api/admin/pricing")
    async def api_list_pricing(_request: Request) -> Response:
        rows = await container.storage.list_cached_pricing()
        return json_response(
            {
                "pricing": [
                    {
                        "model_id": p.model_id,
                        "input_cost_per_1m": p.input_cost_per_1m,
                        "cached_input_cost_per_1m": p.cached_input_cost_per_1m,
                        "output_cost_per_1m": p.output_cost_per_1m,
                        "thinking_cost_per_1m": p.thinking_cost_per_1m,
                        "source": p.source,
                        "fetched_at": p.fetched_at,
                    }
                    for p in rows
                ]
            }
        )

    @app.router.post("/api/admin/pricing/refresh")
    async def api_refresh_pricing(request: Request) -> Response:
        discovered = await container.pricing_catalog.sync_catalog(force=True)
        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Refresh", b"true")
            return resp
        return json_response({"refreshed_count": len(discovered)})

    @app.router.get("/admin/operations")
    async def admin_operations_page(request: Request) -> Response:
        ctx = await _load_operations_context(container)
        partial = _query_param(request, "partial", "").strip()
        tpl = "partials/operations_body.html" if partial == "body" else "admin/operations.html"
        return render_template(jinja_env, request, tpl, ctx)

    @app.router.get("/api/admin/operations")
    async def api_admin_operations(_request: Request) -> Response:
        return json_response(await _load_operations_context(container))

    @app.router.post("/api/admin/worktrees/{task_id}/prune")
    async def api_prune_worktree(request: Request, task_id: str) -> Response:
        try:
            safe_id = validate_safe_id(task_id, label="task_id")
            safe_resolve_under(container.config.workspace.worktrees_dir, safe_id)
        except (ValueError, PermissionError) as exc:
            return json_response({"error": str(exc)}, status=400)

        sched = container.scheduler.get_status()
        task = await container.storage.get_task(safe_id)
        if (
            safe_id in sched["running_task_ids"]
            or safe_id in sched["queued_task_ids"]
            or (task is not None and task.status in {TaskStatus.RUNNING, TaskStatus.QUEUED})
        ):
            return json_response(
                {"error": f"Refusing to prune worktree for active session '{safe_id}'."},
                status=409,
            )

        await container.worktree_manager.cleanup_worktree(safe_id, delete_branch=True)
        remaining: list[str] = []
        for entry in await container.worktree_manager.list_disk_worktrees():
            if entry.get("task_id") == safe_id:
                for key in ("worktree_path", "build_path"):
                    if entry.get(key):
                        remaining.append(str(entry[key]))
        if remaining:
            paths_str = " ".join(remaining)
            return json_response(
                {
                    "error": (
                        f"Permission denied removing {paths_str} "
                        f"(likely owned by nobody/root from a sandbox build). "
                        f"Run: sudo rm -rf {paths_str}"
                    ),
                    "remaining_paths": remaining,
                },
                status=403,
            )
        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Refresh", b"true")
            return resp
        return json_response({"pruned": safe_id})

    @app.router.get("/admin/platform")
    async def admin_platform_page(request: Request) -> Response:
        role = _query_param(request, "role", "senior_coder")
        domain = _query_param(request, "domain", "")
        ctx = _load_platform_context(container, role_filter=role, domain_filter=domain)
        return render_template(jinja_env, request, "admin/platform.html", ctx)

    @app.router.get("/api/admin/platform")
    async def api_admin_platform(request: Request) -> Response:
        role = _query_param(request, "role", "senior_coder")
        domain = _query_param(request, "domain", "")
        return json_response(
            _load_platform_context(container, role_filter=role, domain_filter=domain)
        )

    @app.router.get("/admin/memory")
    async def admin_memory_page(request: Request) -> Response:
        q = _query_param(request, "q", "").strip()
        domain = _query_param(request, "domain", "").strip() or None
        target = _query_param(request, "target", "").strip() or None
        outcome = _query_param(request, "outcome", "").strip() or None
        if q:
            entries = await container.knowledge_service.search(
                q, domain=domain, target=target, limit=25
            )
            if outcome:
                entries = [e for e in entries if e.outcome == outcome]
        else:
            entries = await container.storage.list_knowledge(
                domain=domain, target=target, outcome=outcome, limit=100
            )
        ctx = {
            "entries": entries,
            "q": q,
            "domain": domain or "",
            "target": target or "",
            "outcome": outcome or "",
            "domains": list(container.config.workspace.sub_repos),
        }
        return render_template(jinja_env, request, "admin/memory.html", ctx)

    @app.router.get("/api/admin/memory")
    async def api_list_memory(request: Request) -> Response:
        domain = _query_param(request, "domain", "").strip() or None
        target = _query_param(request, "target", "").strip() or None
        outcome = _query_param(request, "outcome", "").strip() or None
        entries = await container.storage.list_knowledge(
            domain=domain, target=target, outcome=outcome, limit=100
        )
        return json_response(
            {
                "entries": [
                    {
                        "id": e.id,
                        "domain": e.domain,
                        "target": e.target,
                        "issue": e.issue,
                        "resolution": e.resolution,
                        "outcome": e.outcome,
                        "capture_type": e.capture_type,
                        "created_at": e.created_at,
                    }
                    for e in entries
                ]
            }
        )

    @app.router.get("/api/admin/memory/search")
    async def api_search_memory(request: Request) -> Response:
        q = _query_param(request, "q", "").strip()
        domain = _query_param(request, "domain", "").strip() or None
        target = _query_param(request, "target", "").strip() or None
        outcome = _query_param(request, "outcome", "").strip() or None
        try:
            limit = max(1, min(50, int(_query_param(request, "limit", "10"))))
        except ValueError:
            limit = 10
        if not q:
            entries = await container.storage.list_knowledge(
                domain=domain, target=target, outcome=outcome, limit=limit
            )
        else:
            entries = await container.knowledge_service.search(
                q, domain=domain, target=target, limit=limit
            )
            if outcome:
                entries = [e for e in entries if e.outcome == outcome]
        return json_response(
            {
                "entries": [
                    {
                        "id": e.id,
                        "domain": e.domain,
                        "target": e.target,
                        "issue": e.issue,
                        "resolution": e.resolution,
                        "outcome": e.outcome,
                        "capture_type": e.capture_type,
                        "created_at": e.created_at,
                    }
                    for e in entries
                ]
            }
        )

    @app.router.post("/api/admin/memory")
    async def api_add_memory(request: Request) -> Response:
        body = await _parse_body(request)
        domain = str(body.get("domain") or "packages").strip()
        target = str(body.get("target") or "general").strip()
        issue = str(body.get("issue") or "").strip()
        resolution = str(body.get("resolution") or "").strip()
        outcome = str(body.get("outcome") or "success").strip()
        if not issue:
            return json_response({"error": "Issue text is required."}, status=400)
        entry = await container.knowledge_service.record_note(
            domain=domain,
            target=target,
            issue=issue,
            resolution=resolution or issue,
            outcome=outcome,
            capture_type="explicit",
        )
        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Refresh", b"true")
            return resp
        return json_response({"entry": {"id": entry.id, "domain": entry.domain, "target": entry.target}}, status=201)

    @app.router.delete("/api/admin/memory/{entry_id}")
    @app.router.post("/api/admin/memory/{entry_id}/delete")
    async def api_delete_memory(request: Request, entry_id: str) -> Response:
        try:
            validate_safe_id(entry_id, label="entry_id")
        except ValueError as exc:
            return json_response({"error": str(exc)}, status=400)
        deleted = await container.storage.delete_knowledge(entry_id)
        if not deleted:
            return json_response({"error": f"Knowledge entry '{entry_id}' not found."}, status=404)
        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Refresh", b"true")
            return resp
        return json_response({"deleted": entry_id})

    @app.router.post("/api/admin/memory/consolidate")
    async def api_consolidate_memory(request: Request) -> Response:
        body = await _parse_body(request)
        domain = str(body.get("domain") or "packages").strip()
        target = str(body.get("target") or "general").strip()
        consolidated = await container.knowledge_service.consolidate_target(domain, target)
        if is_htmx(request):
            resp = Response(204)
            resp.add_header(b"HX-Refresh", b"true")
            return resp
        return json_response(
            {
                "consolidated": (
                    {"id": consolidated.id, "domain": consolidated.domain, "target": consolidated.target}
                    if consolidated
                    else None
                )
            }
        )
