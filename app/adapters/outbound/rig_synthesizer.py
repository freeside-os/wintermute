"""Scoped `rig` MCP/schema tool synthesizer with worktree hooks and build locks."""

from __future__ import annotations

import asyncio
import fnmatch
import inspect
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.adapters.outbound._subprocess import run_subprocess
from app.adapters.outbound.mcp_client import StdioMcpClient, list_tools_sync
from app.adapters.outbound.orchestration_tools import collect_orchestration_tools
from app.application.ports import EventCallback, WorkspaceToolProviderPort, WorktreePort
from app.bootstrap.config import AgentRoleConfig, WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    wintermute_metrics,
)
from app.domain.dag import normalize_package_target as _dag_normalize_package_target
from app.domain.models import (
    AgentRole,
    WorkspaceToolParamSpec,
    WorkspaceToolSpec,
    utcnow_iso,
)
from app.domain.text_compaction import compact_command_output

SchemaProvider = Callable[[Path], dict[str, Any]]
DumpProvider = SchemaProvider
CommandRunner = Callable[
    [list[str], Path, dict[str, str]], Awaitable[tuple[int, str, str]]
]

_PARAM_ALIASES: dict[str, tuple[str, ...]] = {
    "pkg_name": ("target", "name"),
    "target": ("pkg_name", "name"),
    "name": ("pkg_name", "target"),
}

_LEGACY_READ_ONLY = frozenset(
    {
        "info", "resolve", "list", "check-updates", "logs", "audit",
        "verify", "verify-all", "status", "diff", "checksum", "inspect",
    }
)
_LEGACY_AFFECTED_REPOS: dict[str, tuple[str, ...]] = {
    "pkg": ("packages", "fstools"),
    "straylight": ("straylight",),
    "fstools": ("fstools",),
    "installer": ("installer",),
    "wintermute": ("wintermute",),
    "docs": ("docs",),
    "live": ("installer", "packages"),
}


def normalize_package_target(raw: str) -> str:
    """Normalize package target strings like `packages/zlib/package.manifest` -> `zlib`."""
    cleaned = raw.strip()
    if not cleaned or "://" in cleaned or cleaned.startswith("-"):
        return cleaned
    return _dag_normalize_package_target(cleaned) or cleaned


def _normalize_legacy_validator(validator: str) -> tuple[str, list[str]]:
    """Map legacy `mod::target` or canonical `cmd arg` validator strings to (spec_id, extra_args)."""
    raw = validator.strip()
    if "::" in raw:
        mod, target = raw.split("::", 1)
        if mod in {"straylight", "fstools", "installer", "wintermute", "docs"} and target in {"test", "lint", "ci", "build"}:
            return target, [mod]
        return f"{mod} {target}", []
    parts = raw.split()
    if len(parts) >= 2 and parts[0] in {"test", "lint", "ci", "build"}:
        return parts[0], parts[1:]
    return raw, []


def _parse_legacy_just_dump(payload: dict[str, Any]) -> dict[str, WorkspaceToolSpec]:
    specs: dict[str, WorkspaceToolSpec] = {}

    def _add_recipe(full_name: str, module: str, target: str, rdata: dict[str, Any]) -> None:
        if rdata.get("private"):
            return
        params: list[WorkspaceToolParamSpec] = []
        for p in rdata.get("parameters", []):
            if not isinstance(p, dict):
                continue
            raw_default = p.get("default")
            has_default = raw_default is not None
            default_val = (
                str(raw_default[-1])
                if isinstance(raw_default, list) and raw_default
                else (str(raw_default) if has_default else None)
            )
            params.append(
                WorkspaceToolParamSpec(
                    name=str(p["name"]),
                    default=default_val,
                    has_default=has_default,
                    kind=str(p.get("kind", "singular")),
                )
            )
        specs[full_name] = WorkspaceToolSpec(
            name=full_name,
            module=module,
            target=target,
            doc=str(rdata.get("doc") or f"Execute `rig {full_name}`"),
            parameters=tuple(params),
            affected_repos=_LEGACY_AFFECTED_REPOS.get(module, ()),
            read_only=target in _LEGACY_READ_ONLY,
            lock_scope=(
                "pkg"
                if full_name in {"pkg::build", "pkg::build-group"}
                else (
                    "sandbox"
                    if full_name == "sandbox::build"
                    else ("live" if full_name in {"live::build", "live::run"} else None)
                )
            ),
            agent_allowed=module not in {"bootstrap", "sandbox"},
            cli_args=(module, target) if module else (target,),
        )

    for r_key, r_data in payload.get("recipes", {}).items():
        if isinstance(r_data, dict):
            target = str(r_data.get("name") or r_key)
            mod, short = target.split("::", 1) if "::" in target else ("", target)
            _add_recipe(target, mod, short, r_data)
    for mod_name, mod_node in payload.get("modules", {}).items():
        if isinstance(mod_node, dict):
            for r_key, r_data in mod_node.get("recipes", {}).items():
                if isinstance(r_data, dict):
                    short = str(r_data.get("name") or r_key)
                    _add_recipe(f"{mod_name}::{short}", mod_name, short, r_data)
    return specs


def _resolve_param_flag(param_dict: dict[str, Any]) -> str:
    opts = param_dict.get("opts") or []
    for opt in opts:
        if isinstance(opt, str) and opt.startswith("--"):
            return opt
    if opts:
        return str(opts[0])
    return f"--{str(param_dict['name']).replace('_', '-')}"


def _parse_param_specs(raw_params: Any) -> tuple[WorkspaceToolParamSpec, ...]:
    params: list[WorkspaceToolParamSpec] = []
    for p in raw_params or []:
        if not isinstance(p, dict):
            continue
        raw_default = p.get("default")
        has_default = not bool(p.get("required", False)) or raw_default is not None
        kind = str(p.get("kind", "argument"))
        param_type = str(p.get("type", "string"))
        if isinstance(raw_default, (bool, int)):
            parsed_default: str | bool | int | None = raw_default
        elif raw_default is not None:
            parsed_default = str(raw_default)
        else:
            parsed_default = None
        params.append(
            WorkspaceToolParamSpec(
                name=str(p["name"]),
                default=parsed_default,
                has_default=has_default,
                kind=kind,
                flag=_resolve_param_flag(p) if kind in ("option", "flag") else "",
                param_type=param_type,
            )
        )
    return tuple(params)


def _build_tool_spec(
    *,
    cmd_id: str,
    cli_args: tuple[str, ...],
    doc: str,
    raw_params: Any,
    affected_repos: Any,
    read_only: bool,
    lock_scope: Any,
    agent_allowed: bool,
) -> WorkspaceToolSpec:
    module = cli_args[0] if cli_args else ""
    target = cli_args[-1] if cli_args else cmd_id
    return WorkspaceToolSpec(
        name=cmd_id,
        module=module,
        target=target,
        doc=doc or f"Execute `rig {cmd_id}`",
        parameters=_parse_param_specs(raw_params),
        affected_repos=tuple(str(r) for r in affected_repos or []),
        read_only=read_only,
        lock_scope=lock_scope,
        agent_allowed=agent_allowed,
        cli_args=cli_args,
    )


def parse_mcp_tools_list(tools: list[dict[str, Any]]) -> dict[str, WorkspaceToolSpec]:
    """Parse MCP `tools/list` entries into WorkspaceToolSpec records."""
    specs: dict[str, WorkspaceToolSpec] = {}
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        meta = tool.get("_meta") or {}
        cmd_id = str(meta.get("id") or tool.get("name") or "").strip()
        if not cmd_id:
            continue
        cli_args = tuple(str(a) for a in meta.get("cli_args", cmd_id.split()))
        annotations = tool.get("annotations") or {}
        specs[cmd_id] = _build_tool_spec(
            cmd_id=cmd_id,
            cli_args=cli_args,
            doc=str(tool.get("description") or ""),
            raw_params=meta.get("parameters"),
            affected_repos=meta.get("affected_repos"),
            read_only=bool(annotations.get("readOnlyHint", False)),
            lock_scope=meta.get("lock_scope"),
            agent_allowed=bool(meta.get("agent_allowed", True)),
        )
    return specs


def parse_rig_schema_json(payload: dict[str, Any]) -> dict[str, WorkspaceToolSpec]:
    """Parse `rig schema --json` output into WorkspaceToolSpec records."""
    if "commands" not in payload and ("modules" in payload or "recipes" in payload):
        return _parse_legacy_just_dump(payload)
    specs: dict[str, WorkspaceToolSpec] = {}
    for cmd in payload.get("commands", []):
        if not isinstance(cmd, dict):
            continue
        cmd_id = str(cmd.get("id") or "").strip()
        if not cmd_id:
            continue
        cli_args = tuple(str(a) for a in cmd.get("cli_args", cmd_id.split()))
        specs[cmd_id] = _build_tool_spec(
            cmd_id=cmd_id,
            cli_args=cli_args,
            doc=str(cmd.get("description") or ""),
            raw_params=cmd.get("parameters"),
            affected_repos=cmd.get("affected_repos"),
            read_only=bool(cmd.get("read_only", False)),
            lock_scope=cmd.get("lock_scope"),
            agent_allowed=bool(cmd.get("agent_allowed", True)),
        )
    return specs


_READ_ONLY_TOOL_TIMEOUT_S = 120.0
_DEFAULT_TOOL_TIMEOUT_S = 300.0
_HEAVY_TOOL_TIMEOUT_S = 3600.0


async def _default_command_runner(
    cmd: list[str], cwd: Path, env: dict[str, str]
) -> tuple[int, str, str]:
    return await run_subprocess(cmd, cwd=cwd, env=env, timeout=_DEFAULT_TOOL_TIMEOUT_S)


@dataclass(slots=True)
class RigToolSynthesizer(WorkspaceToolProviderPort):
    config: WintermuteConfig
    worktree: WorktreePort | None = None
    schema_provider: SchemaProvider | None = None
    dump_provider: SchemaProvider | None = None
    command_runner: CommandRunner | None = None
    mcp_client: Any = None
    dispatch_callback: Callable[..., Awaitable[str]] | None = None
    network_client: Any = None
    _recipes: dict[str, WorkspaceToolSpec] = field(default_factory=dict)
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

    def shutdown(self) -> None:
        """Synchronously terminate the persistent MCP stdio server if running."""
        if self.mcp_client is not None and hasattr(self.mcp_client, "terminate_sync"):
            self.mcp_client.terminate_sync()

    async def aclose(self) -> None:
        """Gracefully close the persistent MCP stdio server if running."""
        if self.mcp_client is not None and hasattr(self.mcp_client, "close"):
            await self.mcp_client.close()

    def _rig_executable(self, root: Path) -> str:
        venv_bin = root / "rig" / ".venv" / "bin" / "rig"
        if venv_bin.is_file():
            return str(venv_bin)
        return shutil.which("rig") or "rig"

    def _load_schema_payload(self) -> dict[str, Any] | None:
        ws_root = self.config.workspace.workspace_root
        provider = self.schema_provider or self.dump_provider
        if provider is not None:
            return provider(ws_root)
        return None

    def discover_recipes(self, reload: bool = False) -> dict[str, WorkspaceToolSpec]:
        if self._recipes and not reload:
            return dict(self._recipes)
        provider = self.schema_provider or self.dump_provider
        if provider is None:
            ws_root = self.config.workspace.workspace_root
            mcp_tools = list_tools_sync(self._rig_executable(ws_root), ws_root)
            if mcp_tools is not None:
                self._recipes = parse_mcp_tools_list(mcp_tools)
                return dict(self._recipes)
        payload = self._load_schema_payload()
        if payload is not None:
            self._recipes = parse_rig_schema_json(payload)
        else:
            self._recipes = {}
        return dict(self._recipes)

    def _tool_fn_name(self, cmd_id: str) -> str:
        sanitized = cmd_id.replace(" ", "_").replace("::", "_").replace("-", "_")
        return f"rig_{sanitized}"

    def _make_tool_callable(
        self, spec: WorkspaceToolSpec, task_id: str | None
    ) -> Callable[..., Awaitable[str]]:
        synth = self

        async def _invoke(*args: Any, **kwargs: Any) -> str:
            cli_tokens: list[str] = []
            mcp_args: dict[str, Any] = {}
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
                    and py_name in {"pkg_name", "target", "name"}
                    and sval
                ):
                    sval = normalize_package_target(sval)

                if param.kind in ("option", "flag"):
                    flag = param.flag or f"--{param.name.replace('_', '-')}"
                    if param.param_type == "boolean" or isinstance(val, bool):
                        truthy = (
                            val
                            if isinstance(val, bool)
                            else str(val).strip().lower() in {"1", "true", "yes"}
                        )
                        if truthy:
                            cli_tokens.append(flag)
                            mcp_args[param.name] = True
                    elif sval:
                        cli_tokens.extend([flag, sval])
                        mcp_args[param.name] = sval
                elif sval:
                    cli_tokens.append(sval)
                    mcp_args[param.name] = sval

            ok, output = await synth._execute_spec(
                spec, args=cli_tokens, mcp_args=mcp_args, task_id=task_id
            )
            prefix = "[OK]" if ok else "[FAILED]"
            max_out_chars = 4_000 if (ok and not spec.read_only) else 12_000
            compacted = compact_command_output(output, max_chars=max_out_chars)
            return f"{prefix} rig {spec.name}\n{compacted}".strip()

        sig_params = [
            inspect.Parameter(
                name=p.name.replace("-", "_"),
                kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=(p.default if p.has_default else inspect.Parameter.empty),
                annotation=(bool if p.param_type == "boolean" else str),
            )
            for p in spec.parameters
        ]
        _invoke.__name__ = self._tool_fn_name(spec.name)
        _invoke.__qualname__ = _invoke.__name__
        _invoke.__doc__ = f"{spec.doc}\n\nCommand: `rig {spec.name}`"
        _invoke.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
            parameters=sig_params, return_annotation=str
        )
        return _invoke

    def _resolve_lock_key(self, spec: WorkspaceToolSpec) -> str | None:
        if spec.name in self._semaphores:
            return spec.name
        if spec.lock_scope and spec.lock_scope in self._semaphores:
            return spec.lock_scope
        return None

    def _get_mcp_client(self) -> Any:
        if self.mcp_client is None:
            ws_root = self.config.workspace.workspace_root
            rig_bin = self._rig_executable(ws_root)
            cmd = [
                rig_bin,
                "--workspace",
                str(ws_root),
                "mcp",
                "--allow-root",
                str(self.config.workspace.worktrees_dir),
            ]
            self.mcp_client = StdioMcpClient(command=cmd, cwd=ws_root)
        return self.mcp_client

    def _resolve_timeout(self, spec: WorkspaceToolSpec) -> float:
        if spec.lock_scope or spec.name == "build" or spec.name.startswith("build ") or spec.target == "build":
            return _HEAVY_TOOL_TIMEOUT_S
        if spec.read_only:
            return _READ_ONLY_TOOL_TIMEOUT_S
        return _DEFAULT_TOOL_TIMEOUT_S

    async def _invoke_backend(
        self,
        spec: WorkspaceToolSpec,
        *,
        use_mcp: bool,
        cmd: list[str],
        mcp_args: dict[str, Any],
        cwd: Path,
        env: dict[str, str],
        wt_root: Path | None,
        wt_build_root: str | None,
        runner: CommandRunner,
    ) -> tuple[int, str, str]:
        if use_mcp:
            payload = dict(mcp_args)
            if wt_root is not None:
                payload["_workspace"] = str(wt_root)
            if wt_build_root:
                payload["_build_root"] = wt_build_root
            timeout_s = self._resolve_timeout(spec)
            try:
                ok_mcp, out = await self._get_mcp_client().call_tool(
                    self._tool_fn_name(spec.name), payload, timeout=timeout_s
                )
            except TimeoutError as exc:
                return 124, "", str(exc)
            return (0 if ok_mcp else 1), out, ""
        return await runner(cmd, cwd, env)

    async def _execute_spec(
        self,
        spec: WorkspaceToolSpec,
        *,
        args: list[str],
        mcp_args: dict[str, Any] | None = None,
        task_id: str | None,
        work_unit_id: str | None = None,
    ) -> tuple[bool, str]:
        cwd = self.config.workspace.workspace_root
        env = os.environ.copy()
        env["RIG_NON_INTERACTIVE"] = "1"
        if task_id:
            env["WINTERMUTE_TASK_ID"] = task_id
        if work_unit_id:
            env["WINTERMUTE_WORK_UNIT_ID"] = work_unit_id

        wt_root: Path | None = None
        wt_build_root: str | None = None
        if task_id and self.worktree is not None:
            if spec.affected_repos:
                wt_info = await self.worktree.ensure_materialized(
                    task_id, spec.affected_repos
                )
            else:
                wt_info = await self.worktree.ensure_worktree(task_id)
            wt_root = Path(wt_info.root_path)
            wt_build_root = wt_info.build_root
            cwd = wt_root
            env["STRAYLIGHT_PACKAGES_ROOT"] = str(cwd / "packages")
            env["STRAYLIGHT_BUILDER_ROOT"] = wt_build_root
            env["STRAYLIGHT_BUILDER_OUTPUT_ROOT"] = str(
                Path(wt_build_root) / "packages"
            )

        resolved_mcp_args = dict(mcp_args or {})
        effective_args = list(args)
        if spec.name == "build" and task_id:
            is_pkg_build = (
                any(a in {"--pkg", "--group", "--dependents", "--outdated"} for a in effective_args)
                or bool(
                    resolved_mcp_args.get("pkg_name")
                    or resolved_mcp_args.get("pkg_group")
                    or resolved_mcp_args.get("dependents")
                    or resolved_mcp_args.get("outdated")
                )
            )
            if is_pkg_build:
                if "--no-sandbox-rebuild" not in effective_args:
                    effective_args.append("--no-sandbox-rebuild")
                resolved_mcp_args["no_sandbox_rebuild"] = True

        use_mcp = self.command_runner is None
        rig_bin = self._rig_executable(cwd)
        cmd = [
            rig_bin,
            "--non-interactive",
            "--workspace",
            str(cwd),
            *spec.cli_args,
            *effective_args,
        ]
        runner = self.command_runner or _default_command_runner
        tracer = get_tracer()

        lock_key = self._resolve_lock_key(spec)
        sem = self._semaphores.get(lock_key) if lock_key else None
        with tracer.start_as_current_span("wintermute.rig.exec") as span:
            span.set_attribute("rig.command", spec.name)
            span.set_attribute("rig.module", spec.module or "root")
            span.set_attribute("rig.read_only", spec.read_only)
            if task_id:
                span.set_attribute("wintermute.task_id", task_id)
            try:
                if sem is not None and lock_key is not None:
                    stats = self._lock_stats.get(lock_key)
                    holder_entry = {"task_id": task_id or "direct", "acquired_at": ""}
                    with tracer.start_as_current_span("wintermute.build_lock.wait") as lock_span:
                        lock_span.set_attribute("rig.command", spec.name)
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
                        rc, out, err = await self._invoke_backend(
                            spec,
                            use_mcp=use_mcp,
                            cmd=cmd,
                            mcp_args=resolved_mcp_args,
                            cwd=cwd,
                            env=env,
                            wt_root=wt_root,
                            wt_build_root=wt_build_root,
                            runner=runner,
                        )
                    finally:
                        if stats is not None:
                            stats["in_use"] = max(0, stats["in_use"] - 1)
                            if holder_entry in stats["holders"]:
                                stats["holders"].remove(holder_entry)
                        sem.release()
                else:
                    exec_t0 = time.perf_counter()
                    rc, out, err = await self._invoke_backend(
                        spec,
                        use_mcp=use_mcp,
                        cmd=cmd,
                        mcp_args=resolved_mcp_args,
                        cwd=cwd,
                        env=env,
                        wt_root=wt_root,
                        wt_build_root=wt_build_root,
                        runner=runner,
                    )

                exec_ms = (time.perf_counter() - exec_t0) * 1000.0
                span.set_attribute("rig.exit_code", rc)
                wintermute_metrics.record_just_exec(
                    recipe=spec.name,
                    module=spec.module or "root",
                    success=(rc == 0),
                    duration_ms=exec_ms,
                )
            except Exception as exc:
                record_span_exception(span, exc)
                raise

        combined = "\n".join(part for part in (out.strip(), err.strip()) if part)
        return rc == 0, combined

    def _matches_domain(self, spec: WorkspaceToolSpec, domain: str | None) -> bool:
        if spec.module in {"diff", "pull", "tag", "status", "plan", "lint", "test", "ci"}:
            return True
        if not domain:
            return True
        sub_mod = spec.cli_args[1] if (spec.module == "utils" and len(spec.cli_args) >= 2) else spec.module
        if domain == "packages":
            return sub_mod in {"pkg", "build"}
        if domain == "installer":
            return sub_mod in {"installer", "disk", "live", "build"}
        return sub_mod in {domain, "build"}

    def _allow_recipe_for_role(
        self,
        spec: WorkspaceToolSpec,
        role_cfg: AgentRoleConfig | None,
        domain: str | None,
    ) -> bool:
        if not spec.agent_allowed:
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

    def _reload_rig_tools(self) -> str:
        """Re-read `rig mcp` / `rig schema --json` and reload synthesized `rig_*` tools."""
        specs = self.discover_recipes(reload=True)
        return f"Reloaded {len(specs)} rig command(s)."

    def _reload_wintermute_config(self) -> str:
        """Reload wintermute.toml + .wintermute/config.toml and refresh runtime build locks."""
        cfg = self.config.reload()
        self._init_build_locks()
        return (
            f"Reloaded config: {len(cfg.pipeline.templates)} pipeline(s), "
            f"{len(cfg.agents)} agent role(s), {len(cfg.models)} model(s)."
        )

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
        specs = self.discover_recipes()
        role_cfg = self.config.agents.get(role.value)
        tools: list[Callable[..., Any]] = [
            self._make_tool_callable(spec, task_id)
            for spec in specs.values()
            if self._allow_recipe_for_role(spec, role_cfg, domain)
        ]

        def reload_rig_tools() -> str:
            """Re-read `rig mcp` / `rig schema --json` and reload synthesized `rig_*` tools."""
            return self._reload_rig_tools()

        def reload_wintermute_config() -> str:
            """Reload wintermute.toml + .wintermute/config.toml and refresh runtime build locks."""
            return self._reload_wintermute_config()

        tools.extend(
            collect_orchestration_tools(
                role_cfg=role_cfg,
                config=self.config,
                network_client=self.network_client,
                reload_tools_fn=reload_rig_tools,
                reload_config_fn=reload_wintermute_config,
                task_id=task_id,
                dispatch_callback=dispatch_callback or self.dispatch_callback,
                batch_dispatch_callback=batch_dispatch_callback,
                submit_dag_callback=submit_dag_callback,
                troubleshoot_callback=troubleshoot_callback,
                retry_work_unit_callback=retry_work_unit_callback,
                replace_work_unit_callback=replace_work_unit_callback,
                escalate_callback=escalate_callback,
                resolve_callback=resolve_callback,
                skip_work_unit_callback=skip_work_unit_callback,
                cancel_work_unit_callback=cancel_work_unit_callback,
                commit_verified_callback=commit_verified_callback,
                discard_worktree_paths_callback=discard_worktree_paths_callback,
                status_callback=status_callback,
                complete_session_callback=complete_session_callback,
                create_pr_callback=create_pr_callback,
                focus_callback=focus_callback,
                steps_callback=steps_callback,
                event_callback=event_callback,
            )
        )
        tools.sort(key=lambda fn: getattr(fn, "__name__", str(fn)))
        return tools

    async def run_validator(
        self,
        validator: str,
        *,
        task_id: str,
        domain: str,
        target: str | None = None,
        work_unit_id: str | None = None,
    ) -> tuple[bool, str]:
        specs = self.discover_recipes()
        spec_id, extra_args = _normalize_legacy_validator(validator)
        if spec_id == "pkg build" and "build" in specs:
            spec_id = "build"
        elif spec_id.startswith("pkg ") and f"utils {spec_id}" in specs:
            spec_id = f"utils {spec_id}"
        spec = specs.get(spec_id)
        if spec is None and spec_id.startswith("utils "):
            stripped = spec_id[len("utils ") :]
            spec = specs.get(stripped) or specs.get(stripped.replace(" ", "::"))
            if spec is not None:
                extra_args = []
        if spec is None and spec_id == "build" and "pkg::build" in specs and domain == "packages":
            spec = specs["pkg::build"]
            extra_args = []
        if spec is None and " " in spec_id:
            spec = specs.get(spec_id.replace(" ", "::"))
            if spec is not None:
                extra_args = []
        if spec is None and len(extra_args) == 1:
            spec = specs.get(f"{extra_args[0]}::{spec_id}")
            if spec is not None:
                extra_args = []
        if spec is None:
            spec = specs.get(validator)
            if spec is not None:
                extra_args = []
        if spec is None and validator in {"pkg::verify", "pkg verify", "utils pkg verify"} and "pkg::verify-all" in specs:
            spec = specs["pkg::verify-all"]
            extra_args = []
        if spec is None and validator == "lint docs" and "git::status" in specs:
            spec = specs["git::status"]
            extra_args = []
        if spec is None:
            return False, f"Validator command '{validator}' not found in rig schema."
        if not spec.agent_allowed:
            return False, f"Validator command '{spec.name}' is blocked for agent execution."

        args: list[str] = list(extra_args)
        mcp_args: dict[str, Any] = {}
        pos_params = [p for p in spec.parameters if p.kind != "option"]
        for idx, extra_val in enumerate(extra_args):
            if idx < len(pos_params):
                mcp_args[pos_params[idx].name] = extra_val

        if spec_id in {"pkg verify", "utils pkg verify"} and not target:
            args.append("--all")
            mcp_args["verify_all"] = True
        elif spec.name == "build" and domain == "packages" and target and not extra_args:
            normalized_target = normalize_package_target(target)
            args.extend(["--pkg", normalized_target, "--no-sandbox-rebuild"])
            mcp_args["pkg_name"] = normalized_target
            mcp_args["no_sandbox_rebuild"] = True
        elif target and spec.parameters and not extra_args:
            first_param = spec.parameters[0]
            if not first_param.has_default or first_param.name in {
                "pkg_name",
                "target",
                "group_name",
            }:
                is_pkg_cmd = domain == "packages" or spec.module == "pkg" or (spec.module == "utils" and "pkg" in spec.cli_args)
                normalized_target = normalize_package_target(target) if is_pkg_cmd else target
                args.append(normalized_target)
                mcp_args[first_param.name] = normalized_target

        return await self._execute_spec(
            spec, args=args, mcp_args=mcp_args, task_id=task_id, work_unit_id=work_unit_id
        )


JustToolSynthesizer = RigToolSynthesizer
