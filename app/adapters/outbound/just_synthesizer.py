"""Scoped `just` AST tool synthesizer with worktree materialization and build locks."""

from __future__ import annotations

import asyncio
import fnmatch
import inspect
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.adapters.outbound._subprocess import run_subprocess
from app.application.ports import EventCallback, JustToolProviderPort, WorktreePort
from app.bootstrap.config import AgentRoleConfig, WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    wintermute_metrics,
)
from app.domain.models import AgentRole, JustParamSpec, JustRecipeSpec, utcnow_iso
from app.domain.text_compaction import compact_command_output

DumpProvider = Callable[[Path], dict[str, Any]]
CommandRunner = Callable[
    [list[str], Path, dict[str, str]], Awaitable[tuple[int, str, str]]
]

_READ_ONLY_TARGETS = frozenset(
    {
        "info",
        "resolve",
        "list",
        "check-updates",
        "logs",
        "audit",
        "verify",
        "verify-all",
        "status",
        "diff",
        "checksum",
        "inspect",
    }
)

_MODULE_AFFECTED_REPOS: dict[str, tuple[str, ...]] = {
    "pkg": ("packages", "fstools"),
    "straylight": ("straylight",),
    "fstools": ("fstools",),
    "installer": ("installer",),
    "wintermute": ("wintermute",),
    "bootstrap": ("bootstrap",),
    "docs": ("docs",),
    "live": ("installer", "packages"),
    "sandbox": ("fstools", "packages"),
    "git": (),
    "sys": (),
    "": (),
}

_PARAM_ALIASES: dict[str, tuple[str, ...]] = {
    "pkg_name": ("target", "name"),
    "target": ("pkg_name", "name"),
    "name": ("pkg_name", "target"),
}

_BLOCKED_MODULES = frozenset({"bootstrap", "sandbox"})
_BLOCKED_RECIPES = frozenset(
    {
        "build-sandbox",
        "sandbox::build",
        "sandbox::shell",
        "sandbox::run",
        "sandbox::clean",
        "sandbox::purge",
    }
)


def is_blocked_bootstrap_or_sandbox_recipe(
    recipe_name: str, module: str = ""
) -> bool:
    """Return True if a recipe rebuilds or mutates bootstrap or the compiler sandbox."""
    clean_name = recipe_name.strip()
    clean_mod = module.strip()
    if clean_mod in _BLOCKED_MODULES or clean_name in _BLOCKED_RECIPES:
        return True
    if "::" in clean_name:
        prefix = clean_name.split("::", 1)[0]
        if prefix in _BLOCKED_MODULES:
            return True
    return False


def normalize_package_target(raw: str) -> str:
    """Normalize package target strings like `packages/zlib/package.manifest` -> `zlib`."""
    cleaned = raw.strip().strip("/")
    if not cleaned or "://" in cleaned or cleaned.startswith("-"):
        return raw.strip()
    if cleaned.startswith("packages/"):
        cleaned = cleaned[len("packages/") :].strip("/")
    for suffix in ("/package.manifest", "/package.justfile", "/README.md"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip("/")
    return cleaned or raw.strip()


def _infer_affected_repos(module: str, recipe_name: str) -> tuple[str, ...]:
    if module in _MODULE_AFFECTED_REPOS:
        return _MODULE_AFFECTED_REPOS[module]
    if "::" in recipe_name:
        prefix = recipe_name.split("::", 1)[0]
        if prefix in _MODULE_AFFECTED_REPOS:
            return _MODULE_AFFECTED_REPOS[prefix]
    return ()


def _is_read_only_recipe(target: str) -> bool:
    return target in _READ_ONLY_TARGETS


def _parse_recipe_dict(
    full_name: str,
    module: str,
    target: str,
    rdata: dict[str, Any],
) -> JustRecipeSpec:
    params: list[JustParamSpec] = []
    for p in rdata.get("parameters", []):
        if not isinstance(p, dict):
            continue
        raw_default = p.get("default")
        has_default = raw_default is not None
        default_val: str | None = None
        if isinstance(raw_default, str):
            default_val = raw_default
        elif isinstance(raw_default, list):
            # just --dump json represents string defaults as ["string", "val"] or similar
            default_val = str(raw_default[-1]) if raw_default else ""
        elif has_default:
            default_val = str(raw_default)
        params.append(
            JustParamSpec(
                name=str(p["name"]),
                default=default_val,
                has_default=has_default,
                kind=str(p.get("kind", "singular")),
            )
        )
    return JustRecipeSpec(
        name=full_name,
        module=module,
        target=target,
        doc=str(rdata.get("doc") or f"Execute `just {full_name}`"),
        parameters=tuple(params),
        affected_repos=_infer_affected_repos(module, full_name),
        read_only=_is_read_only_recipe(target),
    )


def parse_just_dump_json(payload: dict[str, Any]) -> dict[str, JustRecipeSpec]:
    """Parse `just --dump --dump-format json` output into JustRecipeSpec records."""
    specs: dict[str, JustRecipeSpec] = {}

    def _walk_module(mod_node: dict[str, Any], mod_prefix: str) -> None:
        for r_key, r_data in mod_node.get("recipes", {}).items():
            if not isinstance(r_data, dict):
                continue
            if r_data.get("private"):
                continue
            target = str(r_data.get("name") or r_key)
            if "::" in target and not mod_prefix:
                module, short_target = target.split("::", 1)
                full_name = target
            elif mod_prefix:
                module = mod_prefix
                short_target = target
                full_name = f"{mod_prefix}::{target}"
            else:
                module = ""
                short_target = target
                full_name = target
            specs[full_name] = _parse_recipe_dict(full_name, module, short_target, r_data)

        for sub_name, sub_node in mod_node.get("modules", {}).items():
            if isinstance(sub_node, dict):
                next_prefix = f"{mod_prefix}::{sub_name}" if mod_prefix else sub_name
                _walk_module(sub_node, next_prefix)

    _walk_module(payload, "")
    return specs


_MOD_DECL_RE = re.compile(r"^mod\??\s+([A-Za-z0-9_-]+)\s+['\"]([^'\"]+)['\"]")
_RECIPE_HEADER_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)(?:\s+(.*?))?:(?:\s|$)")


def _parse_justfile_params(raw_params: str) -> tuple[JustParamSpec, ...]:
    if not raw_params.strip():
        return ()
    specs: list[JustParamSpec] = []
    # Split respecting quoted defaults
    tokens = re.findall(r'(?:[^\s"\']+|"[^"]*"|\'[^\']*\')+', raw_params)
    for tok in tokens:
        kind = "singular"
        if tok.startswith("*"):
            kind = "star"
            tok = tok[1:]
        elif tok.startswith("+"):
            kind = "plus"
            tok = tok[1:]
        if "=" in tok:
            pname, pdef = tok.split("=", 1)
            pdef = pdef.strip().strip('"').strip("'")
            specs.append(
                JustParamSpec(name=pname, default=pdef, has_default=True, kind=kind)
            )
        else:
            specs.append(JustParamSpec(name=tok, has_default=False, kind=kind))
    return tuple(specs)


def _fallback_parse_justfile(just_path: Path, module: str = "") -> dict[str, JustRecipeSpec]:
    """Parse a justfile statically when `just` CLI is not installed in PATH."""
    if not just_path.is_file():
        return {}
    specs: dict[str, JustRecipeSpec] = {}
    last_comment = ""
    for line in just_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            last_comment = ""
            continue
        if stripped.startswith("#"):
            last_comment = stripped.lstrip("#").strip()
            continue
        if line.startswith((" ", "\t")):
            continue
        if stripped.startswith(("set ", "export ", "import ", "alias ", "mod ", "mod? ")):
            mod_match = _MOD_DECL_RE.match(stripped)
            if mod_match and not module:
                sub_mod, rel_file = mod_match.group(1), mod_match.group(2)
                specs.update(
                    _fallback_parse_justfile(just_path.parent / rel_file, module=sub_mod)
                )
            last_comment = ""
            continue
        if ":=" in stripped:
            last_comment = ""
            continue
        m = _RECIPE_HEADER_RE.match(stripped)
        if m:
            target = m.group(1)
            raw_params = m.group(2) or ""
            if target.startswith("_"):
                last_comment = ""
                continue
            full_name = f"{module}::{target}" if module else target
            specs[full_name] = JustRecipeSpec(
                name=full_name,
                module=module,
                target=target,
                doc=last_comment or f"Execute `just {full_name}`",
                parameters=_parse_justfile_params(raw_params),
                affected_repos=_infer_affected_repos(module, full_name),
                read_only=_is_read_only_recipe(target),
            )
            last_comment = ""
    return specs


async def _default_command_runner(
    cmd: list[str], cwd: Path, env: dict[str, str]
) -> tuple[int, str, str]:
    return await run_subprocess(cmd, cwd=cwd, env=env)


def _parse_str_list(raw: Any, default: Any = "") -> list[str]:
    val = default if raw is None else raw
    if isinstance(val, list):
        return [str(s).strip() for s in val if str(s).strip()]
    if isinstance(val, str):
        return [s.strip() for s in val.split(",") if s.strip()]
    return []


def _blocked_validator_error(name: str) -> str:
    return (
        f"Validator '{name}' is blocked: rebuilding bootstrap or the compiler sandbox is prohibited."
    )


async def _invoke_submit_dag(
    *,
    submit_dag_callback: Callable[..., Awaitable[str]],
    parsed_nodes: list[Any],
    default_domain: str = "",
    default_pipeline_template: str = "",
    default_complexity: str = "simple",
    default_skills: str = "",
) -> str:
    normalized_nodes: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed_nodes):
        if not isinstance(item, dict):
            return f"Error: DAG node at index {idx} must be a JSON object."
        node_key = str(item.get("node_key") or item.get("id") or f"node_{idx + 1}").strip()
        domain = str(item.get("domain") or default_domain or "").strip()
        target = str(item.get("target") or "").strip()
        title = str(item.get("title") or "").strip()
        pipeline_template = str(
            item.get("pipeline_template") or default_pipeline_template or ""
        ).strip()
        complexity = str(
            item.get("complexity") or default_complexity or "simple"
        ).strip()
        skills_list = _parse_str_list(item.get("skills"), default_skills)
        file_scopes = _parse_str_list(item.get("file_scopes"))
        depends_on = _parse_str_list(item.get("depends_on"))
        prompt = str(item.get("prompt") or "").strip()
        normalized_nodes.append(
            {
                "node_key": node_key,
                "title": title,
                "domain": domain,
                "target": target,
                "file_scopes": file_scopes,
                "depends_on": depends_on,
                "pipeline_template": pipeline_template,
                "complexity": complexity,
                "skills": skills_list,
                "prompt": prompt,
            }
        )
    return await submit_dag_callback(nodes=normalized_nodes)


@dataclass(slots=True)
class JustToolSynthesizer(JustToolProviderPort):
    config: WintermuteConfig
    worktree: WorktreePort | None = None
    dump_provider: DumpProvider | None = None
    command_runner: CommandRunner | None = None
    dispatch_callback: Callable[..., Awaitable[str]] | None = None
    network_client: Any = None
    _recipes: dict[str, JustRecipeSpec] = field(default_factory=dict)
    _semaphores: dict[str, asyncio.Semaphore] = field(default_factory=dict)
    _lock_stats: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._init_build_locks()

    def _init_build_locks(self) -> None:
        self._semaphores = {}
        self._lock_stats = {}
        for lock_name, raw_limit in self.config.concurrency.build_locks.items():
            limit = max(1, int(raw_limit))
            self._semaphores[lock_name] = asyncio.Semaphore(limit)
            self._lock_stats[lock_name] = {
                "recipe": lock_name,
                "limit": limit,
                "in_use": 0,
                "waiters": 0,
                "holders": [],
            }

    def get_build_lock_status(self) -> list[dict[str, Any]]:
        """Return live semaphore occupancy and waiter telemetry for build locks."""
        rows: list[dict[str, Any]] = []
        for name in sorted(self._lock_stats):
            st = self._lock_stats[name]
            rows.append(
                {
                    "recipe": st["recipe"],
                    "limit": st["limit"],
                    "in_use": st["in_use"],
                    "available": max(0, st["limit"] - st["in_use"]),
                    "waiters": st["waiters"],
                    "holders": list(st["holders"]),
                }
            )
        return rows

    def _load_dump_payload(self) -> dict[str, Any] | None:
        ws_root = self.config.workspace.workspace_root
        if self.dump_provider is not None:
            return self.dump_provider(ws_root)
        just_bin = shutil.which("just")
        if not just_bin:
            return None
        try:
            proc = subprocess.run(
                [just_bin, "--dump", "--dump-format", "json"],
                cwd=str(ws_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None

    def discover_recipes(self, reload: bool = False) -> dict[str, JustRecipeSpec]:
        if self._recipes and not reload:
            return dict(self._recipes)

        payload = self._load_dump_payload()
        if payload is not None:
            self._recipes = parse_just_dump_json(payload)
        else:
            self._recipes = _fallback_parse_justfile(
                self.config.workspace.workspace_root / "justfile"
            )
        return dict(self._recipes)

    def _tool_fn_name(self, recipe_name: str) -> str:
        sanitized = recipe_name.replace("::", "_").replace("-", "_")
        return f"just_{sanitized}"

    def _make_tool_callable(
        self, spec: JustRecipeSpec, task_id: str | None
    ) -> Callable[..., Awaitable[str]]:
        synth = self

        async def _invoke(*args: Any, **kwargs: Any) -> str:
            values: list[str] = []
            last_non_default_idx = -1
            declared_param_names = {
                p.name.replace("-", "_") for p in spec.parameters
            } | {p.name for p in spec.parameters}
            for idx, param in enumerate(spec.parameters):
                py_name = param.name.replace("-", "_")
                if idx < len(args):
                    val = args[idx]
                elif py_name in kwargs:
                    val = kwargs[py_name]
                elif param.name in kwargs:
                    val = kwargs[param.name]
                else:
                    val = param.default
                    for alias in _PARAM_ALIASES.get(py_name, ()):
                        if alias in kwargs and alias not in declared_param_names:
                            val = kwargs[alias]
                            break

                sval = "" if val is None else str(val)
                if (
                    spec.module == "pkg"
                    and spec.target != "checksum"
                    and idx == 0
                    and py_name in {"pkg_name", "target", "name"}
                    and sval
                ):
                    sval = normalize_package_target(sval)
                values.append(sval)
                default_str = "" if param.default is None else str(param.default)
                if not param.has_default or (val is not None and (sval != "" or sval != default_str)):
                    last_non_default_idx = idx

            ordered_args = values[: last_non_default_idx + 1] if last_non_default_idx >= 0 else []
            ok, output = await synth._execute_spec(
                spec, args=ordered_args, task_id=task_id
            )
            prefix = "[OK]" if ok else "[FAILED]"
            compacted = compact_command_output(output, max_chars=12_000)
            return f"{prefix} just {spec.name}\n{compacted}".strip()

        sig_params = [
            inspect.Parameter(
                name=p.name.replace("-", "_"),
                kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=(p.default if p.has_default else inspect.Parameter.empty),
                annotation=str,
            )
            for p in spec.parameters
        ]
        _invoke.__name__ = self._tool_fn_name(spec.name)
        _invoke.__qualname__ = _invoke.__name__
        _invoke.__doc__ = f"{spec.doc}\n\nJust recipe: `{spec.name}`"
        _invoke.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
            parameters=sig_params, return_annotation=str
        )
        return _invoke

    async def _execute_spec(
        self,
        spec: JustRecipeSpec,
        *,
        args: list[str],
        task_id: str | None,
        work_unit_id: str | None = None,
    ) -> tuple[bool, str]:
        cwd = self.config.workspace.workspace_root
        env = os.environ.copy()
        if task_id:
            env["WINTERMUTE_TASK_ID"] = task_id
        if work_unit_id:
            env["WINTERMUTE_WORK_UNIT_ID"] = work_unit_id

        if task_id and self.worktree is not None:
            if spec.affected_repos:
                wt_info = await self.worktree.ensure_materialized(
                    task_id, spec.affected_repos
                )
            else:
                wt_info = await self.worktree.ensure_worktree(task_id)
            cwd = Path(wt_info.root_path)
            env["STRAYLIGHT_PACKAGES_ROOT"] = str(cwd / "packages")
            env["STRAYLIGHT_BUILDER_ROOT"] = wt_info.build_root
            env["STRAYLIGHT_BUILDER_OUTPUT_ROOT"] = str(
                Path(wt_info.build_root) / "packages"
            )

        just_bin = shutil.which("just") or "just"
        cmd = [just_bin, spec.name, *args]
        runner = self.command_runner or _default_command_runner
        tracer = get_tracer()

        sem = self._semaphores.get(spec.name)
        with tracer.start_as_current_span("wintermute.just.exec") as span:
            span.set_attribute("just.recipe", spec.name)
            span.set_attribute("just.module", spec.module or "root")
            span.set_attribute("just.read_only", spec.read_only)
            if task_id:
                span.set_attribute("wintermute.task_id", task_id)
            try:
                if sem is not None:
                    stats = self._lock_stats.get(spec.name)
                    holder_entry = {"task_id": task_id or "direct", "acquired_at": ""}
                    with tracer.start_as_current_span("wintermute.build_lock.wait") as lock_span:
                        lock_span.set_attribute("just.recipe", spec.name)
                        wait_t0 = time.perf_counter()
                        if stats is not None:
                            stats["waiters"] += 1
                        try:
                            await sem.acquire()
                        finally:
                            if stats is not None:
                                stats["waiters"] = max(0, stats["waiters"] - 1)
                        wait_ms = (time.perf_counter() - wait_t0) * 1000.0
                        lock_span.set_attribute(
                            "wintermute.build_lock.wait_ms", round(wait_ms, 2)
                        )
                        wintermute_metrics.record_build_lock_wait(
                            recipe=spec.name, wait_ms=wait_ms
                        )
                    if stats is not None:
                        holder_entry["acquired_at"] = utcnow_iso()
                        stats["in_use"] += 1
                        stats["holders"].append(holder_entry)
                    try:
                        exec_t0 = time.perf_counter()
                        rc, out, err = await runner(cmd, cwd, env)
                    finally:
                        if stats is not None:
                            stats["in_use"] = max(0, stats["in_use"] - 1)
                            if holder_entry in stats["holders"]:
                                stats["holders"].remove(holder_entry)
                        sem.release()
                else:
                    exec_t0 = time.perf_counter()
                    rc, out, err = await runner(cmd, cwd, env)

                exec_ms = (time.perf_counter() - exec_t0) * 1000.0
                success = rc == 0
                span.set_attribute("just.exit_code", rc)
                span.set_attribute("just.stdout_bytes", len(out.encode("utf-8", errors="replace")))
                span.set_attribute("just.stderr_bytes", len(err.encode("utf-8", errors="replace")))
                wintermute_metrics.record_just_exec(
                    recipe=spec.name,
                    module=spec.module or "root",
                    success=success,
                    duration_ms=exec_ms,
                )
            except Exception as exc:
                record_span_exception(span, exc)
                raise

        combined = "\n".join(part for part in (out.strip(), err.strip()) if part)
        return rc == 0, combined

    def _matches_domain(self, spec: JustRecipeSpec, domain: str | None) -> bool:
        if spec.module == "git":
            return True
        if not domain:
            return True
        if domain == "packages":
            return spec.module == "pkg"
        if domain == "installer":
            return spec.module in {"installer", "live"}
        return spec.module == domain

    def _allow_recipe_for_role(
        self,
        spec: JustRecipeSpec,
        role_cfg: AgentRoleConfig | None,
        domain: str | None,
    ) -> bool:
        if is_blocked_bootstrap_or_sandbox_recipe(spec.name, spec.module):
            return False
        tool_name = self._tool_fn_name(spec.name)
        if role_cfg is None:
            return self._matches_domain(spec, domain)
        if role_cfg.is_tool_denied(tool_name):
            return False
        if role_cfg.read_only and not spec.read_only:
            return False
        if not role_cfg.allowed_tools:
            return self._matches_domain(spec, domain)
        for pat in role_cfg.allowed_tools:
            if pat == "@domain":
                if self._matches_domain(spec, domain):
                    return True
            elif pat == "@read_only":
                if spec.read_only:
                    return True
            elif fnmatch.fnmatchcase(tool_name, pat):
                return True
        return False

    def get_tools_for(
        self,
        role: AgentRole,
        domain: str | None = None,
        task_id: str | None = None,
        dispatch_callback: Callable[..., Awaitable[str]] | None = None,
        batch_dispatch_callback: Callable[..., Awaitable[str]] | None = None,
        submit_dag_callback: Callable[..., Awaitable[str]] | None = None,
        troubleshoot_callback: Callable[..., Awaitable[str]] | None = None,
        retry_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
        replace_work_unit_callback: Callable[..., Awaitable[str]] | None = None,
        escalate_callback: Callable[..., Awaitable[str]] | None = None,
        resolve_callback: Callable[..., Awaitable[str]] | None = None,
        commit_verified_callback: Callable[..., Awaitable[str]] | None = None,
        status_callback: Callable[..., Awaitable[str]] | None = None,
        complete_session_callback: Callable[..., Awaitable[str]] | None = None,
        create_pr_callback: Callable[..., Awaitable[str]] | None = None,
        focus_callback: Callable[..., Awaitable[str]] | None = None,
        steps_callback: Callable[..., Awaitable[str]] | None = None,
        event_callback: EventCallback | None = None,
    ) -> list[Callable[..., Any]]:
        specs = self.discover_recipes()
        role_cfg = self.config.agents.get(role.value)
        tools: list[Callable[..., Any]] = [
            self._make_tool_callable(spec, task_id)
            for spec in specs.values()
            if self._allow_recipe_for_role(spec, role_cfg, domain)
        ]

        orchestration_tools = (
            ("reload_just_tools", self._build_reload_tool),
            ("reload_wintermute_config", self._build_reload_config_tool),
            (
                "dispatch_work_unit",
                lambda: self._build_dispatch_tool(dispatch_callback=dispatch_callback),
            ),
            (
                "dispatch_work_units",
                lambda: self._build_batch_dispatch_tool(
                    dispatch_callback=dispatch_callback,
                    batch_dispatch_callback=batch_dispatch_callback,
                    submit_dag_callback=submit_dag_callback,
                ),
            ),
            (
                "submit_work_unit_dag",
                lambda: self._build_submit_dag_tool(submit_dag_callback=submit_dag_callback),
            ),
            (
                "dispatch_troubleshooter",
                lambda: self._build_troubleshoot_tool(
                    troubleshoot_callback=troubleshoot_callback
                ),
            ),
            (
                "retry_work_unit",
                lambda: self._build_retry_work_unit_tool(
                    retry_work_unit_callback=retry_work_unit_callback
                ),
            ),
            (
                "replace_work_unit",
                lambda: self._build_replace_work_unit_tool(
                    replace_work_unit_callback=replace_work_unit_callback
                ),
            ),
            (
                "escalate_to_orchestrator",
                lambda: self._build_escalate_tool(
                    escalate_callback=escalate_callback,
                    tool_name="escalate_to_orchestrator",
                ),
            ),
            (
                "escalate_to_tech_lead",
                lambda: self._build_escalate_tool(
                    escalate_callback=escalate_callback,
                    tool_name="escalate_to_tech_lead",
                ),
            ),
            (
                "resolve_work_unit",
                lambda: self._build_resolve_tool(resolve_callback=resolve_callback),
            ),
            (
                "commit_verified_work_unit",
                lambda: self._build_commit_verified_tool(
                    commit_verified_callback=commit_verified_callback
                ),
            ),
            (
                "get_work_unit_status",
                lambda: self._build_status_tool(status_callback=status_callback),
            ),
            (
                "complete_session",
                lambda: self._build_complete_session_tool(
                    complete_session_callback=complete_session_callback
                ),
            ),
            (
                "create_pull_request",
                lambda: self._build_create_pr_tool(
                    create_pr_callback=create_pr_callback
                ),
            ),
            (
                "update_focus",
                lambda: self._build_update_focus_tool(focus_callback=focus_callback),
            ),
            (
                "update_steps",
                lambda: self._build_update_steps_tool(steps_callback=steps_callback),
            ),
            (
                "http_fetch",
                lambda: self._build_http_fetch_tool(
                    task_id=task_id, event_callback=event_callback
                ),
            ),
        )
        for tool_name, builder in orchestration_tools:
            if role_cfg is not None and role_cfg.allowed_tools and role_cfg.is_tool_allowed(tool_name):
                tools.append(builder())
        tools.sort(key=lambda fn: getattr(fn, "__name__", str(fn)))
        return tools

    def _build_reload_tool(self) -> Callable[..., str]:
        synth = self

        def reload_just_tools() -> str:
            """Re-parse justfile recipes and reload synthesized `just_*` tools."""
            specs = synth.discover_recipes(reload=True)
            return f"Reloaded {len(specs)} just recipes."

        return reload_just_tools

    def _build_reload_config_tool(self) -> Callable[..., str]:
        synth = self

        def reload_wintermute_config() -> str:
            """Reload wintermute.toml + .wintermute/config.toml and refresh runtime build locks."""
            cfg = synth.config.reload()
            synth._init_build_locks()
            return (
                f"Reloaded config: {len(cfg.pipeline.templates)} pipeline(s), "
                f"{len(cfg.agents)} agent role(s), {len(cfg.models)} model(s)."
            )

        return reload_wintermute_config

    def _build_dispatch_tool(
        self, dispatch_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        synth = self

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
            cb = dispatch_callback or synth.dispatch_callback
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
        self,
        dispatch_callback: Callable[..., Awaitable[str]] | None = None,
        batch_dispatch_callback: Callable[..., Awaitable[str]] | None = None,
        submit_dag_callback: Callable[..., Awaitable[str]] | None = None,
    ) -> Callable[..., Awaitable[str]]:
        synth = self

        async def dispatch_work_units(
            units_json: str,
            default_domain: str = "",
            default_pipeline_template: str = "",
            default_complexity: str = "simple",
            default_skills: str = "",
        ) -> str:
            """Dispatch multiple WorkUnits in a single tool call.

            `units_json` must be a JSON array of objects, each supporting:
            `domain`, `target`, `pipeline_template`, `complexity`, `skills`, `prompt`, `fast_path`,
            and optional DAG fields (`id`/`node_key`, `depends_on`, `file_scopes`, `title`).
            """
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
            if has_dag_fields and submit_dag_callback is not None:
                return await _invoke_submit_dag(
                    submit_dag_callback=submit_dag_callback,
                    parsed_nodes=parsed,
                    default_domain=default_domain,
                    default_pipeline_template=default_pipeline_template,
                    default_complexity=default_complexity,
                    default_skills=default_skills,
                )

            if batch_dispatch_callback is not None:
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
                batch_res = await batch_dispatch_callback(items=normalized_items)
                if skipped:
                    return batch_res + "\n" + "\n".join(f"- {s}" for s in skipped)
                return batch_res

            cb = dispatch_callback or synth.dispatch_callback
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
                complexity = str(
                    item.get("complexity") or default_complexity or "simple"
                ).strip()
                skills_list = _parse_str_list(item.get("skills"), default_skills)
                prompt = str(item.get("prompt") or "").strip()
                fast_path = bool(item.get("fast_path", False))
                if not domain:
                    results.append(f"[{idx}] skipped (missing domain)")
                    continue
                if cb is not None:
                    res = await cb(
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
            return f"Dispatched {len(results)} WorkUnit(s):\n" + "\n".join(
                f"- {r}" for r in results
            )

        return dispatch_work_units

    def _build_submit_dag_tool(
        self, submit_dag_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def submit_work_unit_dag(
            dag_json: str,
            default_domain: str = "",
            default_pipeline_template: str = "",
            default_complexity: str = "simple",
            default_skills: str = "",
        ) -> str:
            """Submit a full WorkUnit DAG upfront for topological validation and execution.

            `dag_json` must be a JSON array of DAG node objects (or `{"nodes": [...]}`), each supporting:
            `node_key` (or `id`), `title`, `domain`, `target`, `file_scopes` (list of relative paths),
            `depends_on` (list of upstream `node_key`s), `pipeline_template`, `complexity`, `skills`, `prompt`.
            """
            try:
                parsed = json.loads(dag_json)
            except Exception as exc:
                return f"Error: invalid dag_json ({exc}). Pass a JSON array of DAG node objects."
            if isinstance(parsed, dict) and isinstance(parsed.get("nodes"), list):
                parsed = parsed["nodes"]
            if not isinstance(parsed, list) or not parsed:
                return "Error: dag_json must be a non-empty JSON array of DAG node objects."
            if submit_dag_callback is None:
                return f"Queued DAG with {len(parsed)} node(s)."
            return await _invoke_submit_dag(
                submit_dag_callback=submit_dag_callback,
                parsed_nodes=parsed,
                default_domain=default_domain,
                default_pipeline_template=default_pipeline_template,
                default_complexity=default_complexity,
                default_skills=default_skills,
            )

        return submit_work_unit_dag

    def _build_troubleshoot_tool(
        self, troubleshoot_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def dispatch_troubleshooter(
            focus: str = "",
            include_git_diff: bool = True,
            work_unit_id: str = "",
        ) -> str:
            """Dispatch an out-of-DAG troubleshooter with curated failure evidence and git diff."""
            if troubleshoot_callback is not None:
                kwargs: dict[str, Any] = {
                    "focus": focus,
                    "include_git_diff": bool(include_git_diff),
                }
                if work_unit_id.strip():
                    kwargs["work_unit_id"] = work_unit_id.strip()
                return await troubleshoot_callback(**kwargs)
            return "Out-of-DAG troubleshooter unavailable outside escalation recovery."

        return dispatch_troubleshooter

    def _build_retry_work_unit_tool(
        self, retry_work_unit_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def retry_work_unit(
            guidance: str = "",
            from_start: bool = False,
            work_unit_id: str = "",
        ) -> str:
            """Retry the escalated WorkUnit on the same DAG node (for retriable/environmental errors)."""
            if retry_work_unit_callback is not None:
                kwargs: dict[str, Any] = {
                    "guidance": guidance,
                    "from_start": bool(from_start),
                }
                if work_unit_id.strip():
                    kwargs["work_unit_id"] = work_unit_id.strip()
                return await retry_work_unit_callback(**kwargs)
            return "retry_work_unit unavailable outside escalation recovery."

        return retry_work_unit

    def _build_replace_work_unit_tool(
        self, replace_work_unit_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def replace_work_unit(
            prompt: str,
            title: str = "",
            pipeline_template: str = "",
            complexity: str = "",
            skills: str = "",
            work_unit_id: str = "",
        ) -> str:
            """Replace the escalated WorkUnit on the same DAG node with a new WorkUnit and updated prompt."""
            if replace_work_unit_callback is not None:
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
                return await replace_work_unit_callback(**kwargs)
            return "replace_work_unit unavailable outside escalation recovery."

        return replace_work_unit

    def _build_escalate_tool(
        self,
        escalate_callback: Callable[..., Awaitable[str]] | None = None,
        *,
        tool_name: str = "escalate_to_orchestrator",
    ) -> Callable[..., Awaitable[str]]:
        async def escalate_to_orchestrator(
            brief: str,
            domain: str = "",
            target: str = "",
        ) -> str:
            """Escalate a blocked, no-op, or ambiguous WorkUnit back to the Orchestrator."""
            if escalate_callback is not None:
                return await escalate_callback(
                    brief=brief,
                    domain=domain,
                    target=target,
                )
            return (
                f"Escalated to orchestrator: domain={domain or 'auto'}, "
                f"target={target or 'none'}."
            )

        escalate_to_orchestrator.__name__ = tool_name
        return escalate_to_orchestrator

    def _build_resolve_tool(
        self, resolve_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def resolve_work_unit(
            summary: str,
            work_unit_id: str = "",
        ) -> str:
            """Confirm a WorkUnit is already satisfied (no file changes needed) and mark it COMPLETED."""
            if resolve_callback is not None:
                return await resolve_callback(
                    summary=summary,
                    work_unit_id=work_unit_id,
                )
            return (
                f"Resolved work unit {work_unit_id or 'active'} as COMPLETED (no changes required): "
                f"{summary}"
            )

        return resolve_work_unit

    def _build_commit_verified_tool(
        self, commit_verified_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def commit_verified_work_unit(
            summary: str = "",
            work_unit_id: str = "",
            commit_message: str = "",
        ) -> str:
            """Run domain validation on existing uncommitted worktree edits for a WorkUnit, commit them if green, and mark it COMPLETED."""
            if commit_verified_callback is not None:
                return await commit_verified_callback(
                    summary=summary,
                    work_unit_id=work_unit_id,
                    commit_message=commit_message,
                )
            return f"Validated and committed work unit {work_unit_id or 'active'}."

        return commit_verified_work_unit

    def _build_status_tool(
        self, status_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def get_work_unit_status() -> str:
            """Return the structured execution ledger for all WorkUnits in the current session."""
            if status_callback is not None:
                return await status_callback()
            return "No WorkUnits recorded in the current session."

        return get_work_unit_status

    def _build_update_focus_tool(
        self, focus_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def update_focus(focus: str) -> str:
            """Update the concise live status summary shown for the orchestrator in Mission Control."""
            cleaned = " ".join(str(focus or "").split()).strip()
            if not cleaned:
                return "Error: focus must be a non-empty string."
            if len(cleaned) > 120:
                cleaned = cleaned[:119].rstrip() + "…"
            if focus_callback is not None:
                return await focus_callback(focus=cleaned)
            return f"Focus updated: {cleaned}"

        return update_focus

    def _build_update_steps_tool(
        self, steps_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        _valid_statuses = frozenset({"pending", "in_progress", "done", "skipped", "failed"})

        async def update_steps(steps_json: str) -> str:
            """Update the live checklist of orchestrator steps shown in Mission Control.

            `steps_json` must be a JSON array (up to 12 items) of objects:
            `[{"title": "Short step title", "status": "pending|in_progress|done|skipped|failed"}]`.
            """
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
                if status not in _valid_statuses:
                    return (
                        f"Error: step[{idx}] has invalid status '{status}'. "
                        f"Allowed: pending, in_progress, done, skipped, failed."
                    )
                normalized.append({"title": title, "status": status})

            if steps_callback is not None:
                return await steps_callback(steps=normalized)
            return f"Updated {len(normalized)} step(s)."

        return update_steps

    def _build_complete_session_tool(
        self, complete_session_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def complete_session(
            summary: str,
            highlights: str = "",
            follow_ups: str = "",
        ) -> str:
            """Submit the final structured session completion report (shown in the UI completion overlay).

            Pass a concise executive `summary`, optional newline-separated `highlights`, and optional
            newline-separated `follow_ups`.
            """
            if complete_session_callback is not None:
                return await complete_session_callback(
                    summary=summary,
                    highlights=highlights,
                    follow_ups=follow_ups,
                )
            return f"Completion report recorded: {summary}"

        return complete_session

    def _build_create_pr_tool(
        self, create_pr_callback: Callable[..., Awaitable[str]] | None = None
    ) -> Callable[..., Awaitable[str]]:
        async def create_pull_request(
            title: str,
            body: str = "",
            base: str = "main",
            repo: str = "",
        ) -> str:
            """Push the session branch and open a GitHub Pull Request for modified repositories.

            Requires `GITHUB_TOKEN` (or `GITHUB_PAT`) in `.env` or environment. Optionally pass
            `repo` (e.g. `packages`, `wintermute`) to target a single sub-repository, otherwise opens
            a PR for every sub-repository with commits on the session branch.
            """
            if create_pr_callback is not None:
                from opentelemetry import trace

                try:
                    return await create_pr_callback(
                        title=title,
                        body=body,
                        base=base,
                        repo=repo,
                    )
                except Exception as exc:
                    cur_span = trace.get_current_span()
                    if cur_span.is_recording():
                        record_span_exception(cur_span, exc)
                    raise
            return "Pull request tool unavailable outside an active session."

        return create_pull_request

    def _build_http_fetch_tool(
        self,
        *,
        task_id: str | None = None,
        event_callback: EventCallback | None = None,
    ) -> Callable[..., Awaitable[str]]:
        synth = self

        async def http_fetch(url: str, max_chars: int = 8000) -> str:
            """Fetch an HTTP/HTTPS URL on the host with domain policy checks and egress logging."""
            from app.adapters.outbound.network_client import NetworkEgressClient

            client = synth.network_client or NetworkEgressClient(config=synth.config)
            return await client.fetch(
                url,
                task_id=task_id,
                max_chars=max_chars,
                event_callback=event_callback,
            )

        return http_fetch

    async def run_validator(
        self,
        validator: str,
        *,
        task_id: str,
        domain: str,
        target: str | None = None,
        work_unit_id: str | None = None,
    ) -> tuple[bool, str]:
        if is_blocked_bootstrap_or_sandbox_recipe(validator):
            return False, _blocked_validator_error(validator)
        specs = self.discover_recipes()
        effective_validator = validator
        if validator == "pkg::verify" and not target and "pkg::verify-all" in specs:
            effective_validator = "pkg::verify-all"
        spec = specs.get(effective_validator)
        if spec is None:
            return False, f"Validator recipe '{validator}' not found in justfiles."
        if is_blocked_bootstrap_or_sandbox_recipe(spec.name, spec.module):
            return False, _blocked_validator_error(spec.name)

        args: list[str] = []
        if target and spec.parameters:
            first_param = spec.parameters[0]
            if not first_param.has_default or first_param.name in {
                "pkg_name",
                "target",
                "group_name",
            }:
                normalized_target = (
                    normalize_package_target(target)
                    if (domain == "packages" or spec.module == "pkg")
                    else target
                )
                args.append(normalized_target)

        return await self._execute_spec(
            spec, args=args, task_id=task_id, work_unit_id=work_unit_id
        )

