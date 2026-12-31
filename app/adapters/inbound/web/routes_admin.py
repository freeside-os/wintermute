"""Web Admin Console routes: budgets/pricing, concurrency/locks/worktrees, platform introspection, memory."""

from __future__ import annotations

import asyncio
import calendar
import math
import os
import re
import time
from pathlib import Path
from typing import Any

from blacksheep import Application, Request, Response
from blacksheep import json as json_response
from jinja2 import Environment

from app.adapters.inbound.web.http import (
    as_bool,
    htmx_refresh,
    parse_body,
    query_param,
)
from app.adapters.inbound.web.rendering import is_htmx, render_template
from app.adapters.inbound.web.security import safe_resolve_under, validate_safe_id
from app.adapters.outbound.antigravity_harness import inspect_rtk_status
from app.bootstrap.container import AppContainer
from app.domain.cost import (
    TokenUsage,
    billing_tz_short_label,
    current_billing_day,
    current_billing_month,
)
from app.domain.models import AgentRole, TaskStatus


def _pricing_to_dict(p: Any) -> dict[str, Any]:
    return {
        "model_id": p.model_id,
        "input_cost_per_1m": p.input_cost_per_1m,
        "cached_input_cost_per_1m": p.cached_input_cost_per_1m,
        "output_cost_per_1m": p.output_cost_per_1m,
        "thinking_cost_per_1m": p.thinking_cost_per_1m,
        "source": p.source,
        "fetched_at": p.fetched_at,
    }


def _knowledge_to_dict(e: Any) -> dict[str, Any]:
    return {
        "id": e.id,
        "domain": e.domain,
        "target": e.target,
        "issue": e.issue,
        "resolution": e.resolution,
        "outcome": e.outcome,
        "capture_type": e.capture_type,
        "created_at": e.created_at,
    }


async def _query_knowledge_entries(
    request: Request,
    container: AppContainer,
    *,
    default_limit: int,
    allow_limit_override: bool = False,
) -> tuple[list[Any], str, str | None, str | None, str | None]:
    q = query_param(request, "q", "").strip()
    domain = query_param(request, "domain", "").strip() or None
    target = query_param(request, "target", "").strip() or None
    outcome = query_param(request, "outcome", "").strip() or None
    limit = default_limit
    if allow_limit_override:
        try:
            limit = max(1, min(50, int(query_param(request, "limit", str(default_limit)))))
        except ValueError:
            limit = default_limit
    if q:
        entries = await container.knowledge_service.search(
            q, domain=domain, target=target, limit=limit
        )
        if outcome:
            entries = [e for e in entries if e.outcome == outcome]
    else:
        entries = await container.storage.list_knowledge(
            domain=domain, target=target, outcome=outcome, limit=limit if allow_limit_override else 100
        )
    return entries, q, domain, target, outcome


_MONTH_PARAM_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_NICE_CEILINGS: tuple[float, ...] = (
    1.0,
    2.0,
    5.0,
    10.0,
    20.0,
    25.0,
    50.0,
    100.0,
    150.0,
    200.0,
    250.0,
    500.0,
    1000.0,
)


def _nice_chart_ceiling(max_val: float, daily_limit: float) -> float:
    target = max_val * 1.08 if max_val > 0 else max(10.0, daily_limit)
    for step in _NICE_CEILINGS:
        if step >= target:
            return step
    return float(math.ceil(target / 500.0) * 500.0)


def _estimate_cache_savings_usd(
    month_usage: TokenUsage,
    pricing_rows: list[Any],
    configured_model_ids: list[str],
    by_model: list[dict[str, Any]],
) -> float:
    """Estimate USD saved via cached prompt tokens for the selected month."""
    if month_usage.cached_tokens <= 0:
        return 0.0
    pricing_by_id = {p.model_id: p for p in pricing_rows}
    weighted_discount_num = 0.0
    weighted_tokens = 0
    for row in by_model:
        mid = str(row.get("model_id") or "")
        toks = int(row.get("total_tokens") or 0)
        p = pricing_by_id.get(mid) or pricing_by_id.get(f"google/{mid}")
        if p is not None and toks > 0:
            disc = max(0.0, float(p.input_cost_per_1m) - float(p.cached_input_cost_per_1m))
            weighted_discount_num += disc * toks
            weighted_tokens += toks
    if weighted_tokens > 0:
        avg_discount_per_1m = weighted_discount_num / weighted_tokens
    else:
        discounts = [
            max(0.0, float(p.input_cost_per_1m) - float(p.cached_input_cost_per_1m))
            for mid in configured_model_ids
            if (p := (pricing_by_id.get(mid) or pricing_by_id.get(f"google/{mid}"))) is not None
        ]
        avg_discount_per_1m = (sum(discounts) / len(discounts)) if discounts else 0.0
    return round((month_usage.cached_tokens / 1_000_000.0) * avg_discount_per_1m, 4)


def _build_daily_cost_chart(
    *,
    selected_month: str,
    current_month: str,
    current_day: str,
    tz_short: str,
    daily_rows: list[tuple[str, float, TokenUsage]],
    max_daily_usd: float,
) -> dict[str, Any]:
    """Expand sparse daily_spend rows into a full calendar-month chart model."""
    year_s, month_s = selected_month.split("-", 1)
    year, month = int(year_s), int(month_s)
    _, days_in_month = calendar.monthrange(year, month)
    month_name = calendar.month_name[month]
    month_abbr = calendar.month_abbr[month]

    by_day = {d: (usd, usage) for d, usd, usage in daily_rows}
    max_day_usd = max((usd for _, usd, _ in daily_rows), default=0.0)
    y_max = _nice_chart_ceiling(max_day_usd, max_daily_usd)
    y_mid = round(y_max / 2.0, 2)

    if selected_month == current_month and current_day.startswith(selected_month):
        end_day = min(days_in_month, max(1, int(current_day[8:10])))
    elif selected_month > current_month:
        end_day = 1
    else:
        end_day = days_in_month
    range_label = f"{month_name} 1 - {end_day}, {year}"

    tick_day_nums = {1, 10, 17, 24}
    days: list[dict[str, Any]] = []
    active_days = 0
    peak_day_label = ""
    for d in range(1, days_in_month + 1):
        day_iso = f"{year:04d}-{month:02d}-{d:02d}"
        usd, usage = by_day.get(day_iso, (0.0, TokenUsage()))
        if usd > 0:
            active_days += 1
            if usd == max_day_usd and not peak_day_label:
                peak_day_label = f"{month_abbr} {d}"
        height_pct = (
            round(min(100.0, max(1.5, (usd / y_max) * 100.0)), 2)
            if y_max > 0 and usd > 0
            else 0.0
        )
        cached_pct = (
            round((usage.cached_tokens / usage.prompt_tokens) * 100)
            if usage.prompt_tokens > 0
            else 0
        )
        axis_label = ""
        if d == 1:
            axis_label = tz_short
        elif d in tick_day_nums:
            axis_label = f"{month_abbr} {d}, {year}"
        days.append(
            {
                "day": day_iso,
                "day_num": d,
                "label": f"{month_abbr} {d}, {year}",
                "short_label": f"{month_abbr} {d}",
                "axis_label": axis_label,
                "usd": round(usd, 4),
                "height_pct": height_pct,
                "prompt_tokens": usage.prompt_tokens,
                "cached_tokens": usage.cached_tokens,
                "output_tokens": usage.candidate_tokens + usage.thoughts_tokens,
                "total_tokens": usage.total_tokens,
                "cached_pct": cached_pct,
                "is_today": day_iso == current_day,
                "is_future": day_iso > current_day,
                "over_limit": max_daily_usd > 0 and usd >= max_daily_usd,
            }
        )

    limit_line_pct = (
        round((max_daily_usd / y_max) * 100.0, 2)
        if y_max > 0 and 0 < max_daily_usd <= y_max
        else None
    )
    return {
        "month": selected_month,
        "month_name": f"{month_name} {year}",
        "range_label": range_label,
        "days_in_month": days_in_month,
        "y_max": y_max,
        "y_mid": y_mid,
        "limit_line_pct": limit_line_pct,
        "active_days": active_days,
        "max_day_usd": round(max_day_usd, 4),
        "peak_day_label": peak_day_label,
        "days": days,
    }


async def _load_budget_context(
    container: AppContainer, *, requested_month: str | None = None
) -> dict[str, Any]:
    billing_tz = container.config.cost.billing_timezone
    month_label = current_billing_month(billing_tz)
    day_label = current_billing_day(billing_tz)
    tz_short = billing_tz_short_label(billing_tz)
    selected_month = (
        requested_month
        if requested_month and _MONTH_PARAM_RE.match(requested_month)
        else month_label
    )

    daily_usd = await container.storage.get_daily_usd_spent(day_label)
    monthly_usd = await container.storage.get_monthly_usd_spent(month_label)
    selected_month_usd = (
        monthly_usd
        if selected_month == month_label
        else await container.storage.get_monthly_usd_spent(selected_month)
    )
    selected_month_usage = await container.storage.get_monthly_token_usage(selected_month)
    daily_rows = await container.storage.list_daily_spend(selected_month)
    monthly_history = await container.storage.list_monthly_spend(limit=12)
    breakdowns = await container.storage.get_cost_breakdowns()
    recent_ledger = await container.storage.list_cost_ledger(limit=50)
    pricing_rows = await container.storage.list_cached_pricing()
    tasks = await container.storage.list_tasks(limit=30)
    stats = await container.storage.get_session_stats([t.id for t in tasks])
    policy = container.config.cost.policy
    configured_model_ids = sorted({p.model for p in container.config.models.values()})

    cache_savings_usd = _estimate_cache_savings_usd(
        selected_month_usage,
        pricing_rows,
        configured_model_ids,
        breakdowns.get("by_model", []),
    )
    gross_usd = round(selected_month_usd + cache_savings_usd, 4)
    daily_chart = _build_daily_cost_chart(
        selected_month=selected_month,
        current_month=month_label,
        current_day=day_label,
        tz_short=tz_short,
        daily_rows=daily_rows,
        max_daily_usd=policy.max_daily_usd,
    )
    available_months = sorted(
        {month_label, selected_month, *(m for m, _, _ in monthly_history)},
        reverse=True,
    )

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
        "billing_timezone": billing_tz,
        "billing_tz_short": tz_short,
        "selected_month": selected_month,
        "available_months": available_months,
        "selected_month_usd": selected_month_usd,
        "selected_month_cache_savings_usd": cache_savings_usd,
        "selected_month_gross_usd": gross_usd,
        "selected_month_tokens": selected_month_usage.total_tokens,
        "daily_chart": daily_chart,
        "configured_model_ids": configured_model_ids,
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
        "pricing_cache": [_pricing_to_dict(p) for p in pricing_rows],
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
            "auto_trigger_critical": pw.cve.auto_trigger_critical,
        },
        "github_token_env": pw.upgrade.github_token_env,
        "github_token_configured": bool(
            pw.upgrade.github_token_env
            and os.environ.get(pw.upgrade.github_token_env, "").strip()
        ),
    }

    rtk = inspect_rtk_status(
        use_rtk=cfg.workspace.use_rtk,
        stats=container.harness.get_rtk_stats() if container.harness is not None else None,
    )

    return {
        "models": models,
        "agents": agents,
        "pipelines": pipelines,
        "domain_defaults": dict(cfg.pipeline.domain_defaults),
        "domain_test_targets": {k: list(v) for k, v in cfg.pipeline.domain_test_targets.items()},
        "skills": skills,
        "tools": tools,
        "package_watch": package_watch,
        "rtk": rtk,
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
        req_month = query_param(request, "month", "").strip() or None
        ctx = await _load_budget_context(container, requested_month=req_month)
        return render_template(jinja_env, request, "admin/budget.html", ctx)

    @app.router.get("/api/admin/budget")
    async def api_admin_budget(request: Request) -> Response:
        req_month = query_param(request, "month", "").strip() or None
        return json_response(await _load_budget_context(container, requested_month=req_month))

    @app.router.post("/api/sessions/{task_id}/budget")
    async def api_grant_session_budget(request: Request, task_id: str) -> Response:
        body = await parse_body(request)
        try:
            validate_safe_id(task_id, label="session_id")
            amount = float(body.get("amount") or body.get("additional_usd") or 0.0)
            auto_resume = as_bool(body.get("auto_resume"), default=True)
            task = await container.scheduler.grant_budget_and_maybe_resume(
                task_id, amount, auto_resume=auto_resume
            )
        except (ValueError, TypeError) as exc:
            return json_response({"error": str(exc)}, status=400)
        except KeyError as exc:
            return json_response({"error": str(exc)}, status=404)

        if is_htmx(request):
            return htmx_refresh()
        return json_response(
            {
                "task_id": task.id,
                "status": task.status.value,
                "extra_usd_granted": task.extra_usd_granted,
            }
        )

    @app.router.post("/api/admin/budget/daily")
    async def api_update_daily_budget(request: Request) -> Response:
        body = await parse_body(request)
        try:
            amount = float(body.get("amount") or 0.0)
            additive = as_bool(body.get("additive"), default=False)
            auto_resume = as_bool(body.get("auto_resume"), default=True)
            new_limit, resumed_ids = (
                await container.scheduler.update_daily_budget_and_maybe_resume(
                    amount, additive=additive, auto_resume=auto_resume
                )
            )
        except (ValueError, TypeError) as exc:
            return json_response({"error": str(exc)}, status=400)

        if is_htmx(request):
            return htmx_refresh()
        return json_response({"max_daily_usd": new_limit, "resumed_task_ids": resumed_ids})

    @app.router.post("/api/admin/budget/reset")
    async def api_reset_monthly_budget(request: Request) -> Response:
        body = await parse_body(request)
        month_prefix = str(body.get("month") or "").strip() or None
        summary, _ = await container.session_runner.reset_current_month_budget(
            month_prefix=month_prefix
        )
        if is_htmx(request):
            return htmx_refresh()
        return json_response(summary)

    @app.router.get("/api/admin/pricing")
    async def api_list_pricing(_request: Request) -> Response:
        rows = await container.storage.list_cached_pricing()
        return json_response({"pricing": [_pricing_to_dict(p) for p in rows]})

    @app.router.post("/api/admin/pricing/refresh")
    async def api_refresh_pricing(request: Request) -> Response:
        discovered = await container.pricing_catalog.sync_catalog(force=True)
        if is_htmx(request):
            return htmx_refresh()
        return json_response({"refreshed_count": len(discovered)})

    @app.router.get("/admin/operations")
    async def admin_operations_page(request: Request) -> Response:
        ctx = await _load_operations_context(container)
        partial = query_param(request, "partial", "").strip()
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
            return htmx_refresh()
        return json_response({"pruned": safe_id})

    @app.router.get("/admin/platform")
    async def admin_platform_page(request: Request) -> Response:
        role = query_param(request, "role", "senior_coder")
        domain = query_param(request, "domain", "")
        ctx = _load_platform_context(container, role_filter=role, domain_filter=domain)
        return render_template(jinja_env, request, "admin/platform.html", ctx)

    @app.router.get("/api/admin/platform")
    async def api_admin_platform(request: Request) -> Response:
        role = query_param(request, "role", "senior_coder")
        domain = query_param(request, "domain", "")
        return json_response(
            _load_platform_context(container, role_filter=role, domain_filter=domain)
        )

    @app.router.get("/admin/memory")
    async def admin_memory_page(request: Request) -> Response:
        entries, q, domain, target, outcome = await _query_knowledge_entries(
            request, container, default_limit=25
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
        domain = query_param(request, "domain", "").strip() or None
        target = query_param(request, "target", "").strip() or None
        outcome = query_param(request, "outcome", "").strip() or None
        entries = await container.storage.list_knowledge(
            domain=domain, target=target, outcome=outcome, limit=100
        )
        return json_response({"entries": [_knowledge_to_dict(e) for e in entries]})

    @app.router.get("/api/admin/memory/search")
    async def api_search_memory(request: Request) -> Response:
        entries, _, _, _, _ = await _query_knowledge_entries(
            request, container, default_limit=10, allow_limit_override=True
        )
        return json_response({"entries": [_knowledge_to_dict(e) for e in entries]})

    @app.router.post("/api/admin/memory")
    async def api_add_memory(request: Request) -> Response:
        body = await parse_body(request)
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
            return htmx_refresh()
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
            return htmx_refresh()
        return json_response({"deleted": entry_id})

    @app.router.post("/api/admin/memory/consolidate")
    async def api_consolidate_memory(request: Request) -> Response:
        body = await parse_body(request)
        domain = str(body.get("domain") or "packages").strip()
        target = str(body.get("target") or "general").strip()
        consolidated = await container.knowledge_service.consolidate_target(domain, target)
        if is_htmx(request):
            return htmx_refresh()
        return json_response(
            {
                "consolidated": (
                    {"id": consolidated.id, "domain": consolidated.domain, "target": consolidated.target}
                    if consolidated
                    else None
                )
            }
        )
