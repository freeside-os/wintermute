"""Scoped `fsdev` schema tool synthesizer with worktree materialization and build locks."""

from __future__ import annotations

import asyncio
import fnmatch
import inspect
import json
import os
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.adapters.outbound._subprocess import run_subprocess
from app.adapters.outbound.mcp_client import StdioMcpClient, list_tools_sync
from app.application.ports import EventCallback, WorkspaceToolProviderPort, WorktreePort
from app.bootstrap.config import AgentRoleConfig, WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    wintermute_metrics,
)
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
            default_val = str(raw_default[-1]) if isinstance(raw_default, list) and raw_default else (str(raw_default) if has_default else None)
            params.append(WorkspaceToolParamSpec(name=str(p["name"]), default=default_val, has_default=has_default, kind=str(p.get("kind", "singular"))))
        specs[full_name] = WorkspaceToolSpec(
            name=full_name,
            module=module,
            target=target,
            doc=str(rdata.get("doc") or f"Execute `fsdev {full_name}`"),
            parameters=tuple(params),
            affected_repos=_LEGACY_AFFECTED_REPOS.get(module, ()),
            read_only=target in _LEGACY_READ_ONLY,
            lock_scope=(
                "pkg" if full_name in {"pkg::build", "pkg::build-group"}
                else ("sandbox" if full_name == "sandbox::build" else ("live" if full_name in {"live::build", "live::run"} else None))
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
        module = cli_args[0] if cli_args else ""
        target = cli_args[-1] if cli_args else cmd_id

        params: list[WorkspaceToolParamSpec] = []
        for p in meta.get("parameters", []):
            if not isinstance(p, dict):
                continue
            raw_default = p.get("default")
            has_default = not bool(p.get("required", False)) or raw_default is not None
            params.append(
                WorkspaceToolParamSpec(
                    name=str(p["name"]),
                    default=str(raw_default) if raw_default is not None else None,
                    has_default=has_default,
                    kind=str(p.get("kind", "argument")),
                )
            )
        annotations = tool.get("annotations") or {}
        read_only = bool(annotations.get("readOnlyHint", False))
        specs[cmd_id] = WorkspaceToolSpec(
            name=cmd_id,
            module=module,
            target=target,
            doc=str(tool.get("description") or f"Execute `fsdev {cmd_id}`"),
            parameters=tuple(params),
            affected_repos=tuple(str(r) for r in meta.get("affected_repos", [])),
            read_only=read_only,
            lock_scope=meta.get("lock_scope"),
            agent_allowed=bool(meta.get("agent_allowed", True)),
            cli_args=cli_args,
        )
    return specs


def parse_fsdev_schema_json(payload: dict[str, Any]) -> dict[str, WorkspaceToolSpec]:
    """Parse `fsdev schema --json` output into WorkspaceToolSpec records."""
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
        module = cli_args[0] if cli_args else ""
        target = cli_args[-1] if cli_args else cmd_id

        params: list[WorkspaceToolParamSpec] = []
        for p in cmd.get("parameters", []):
            if not isinstance(p, dict):
                continue
            raw_default = p.get("default")
            has_default = not bool(p.get("required", False)) or raw_default is not None
            default_val: str | None = None
            if raw_default is not None:
                default_val = str(raw_default)
            params.append(
                WorkspaceToolParamSpec(
                    name=str(p["name"]),
                    default=default_val,
                    has_default=has_default,
                    kind=str(p.get("kind", "argument")),
                )
            )

        specs[cmd_id] = WorkspaceToolSpec(
            name=cmd_id,
            module=module,
            target=target,
            doc=str(cmd.get("description") or f"Execute `fsdev {cmd_id}`"),
            parameters=tuple(params),
            affected_repos=tuple(str(r) for r in cmd.get("affected_repos", [])),
            read_only=bool(cmd.get("read_only", False)),
            lock_scope=cmd.get("lock_scope"),
            agent_allowed=bool(cmd.get("agent_allowed", True)),
            cli_args=cli_args,
        )
    return specs


async def _default_command_runner(
    cmd: list[str], cwd: Path, env: dict[str, str]
) -> tuple[int, str, str]:
    return await run_subprocess(cmd, cwd=cwd, env=env)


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
        target = str(item.get("target") or "").strip()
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
class FsdevToolSynthesizer(WorkspaceToolProviderPort):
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

    def _fsdev_executable(self, root: Path) -> str:
        venv_bin = root / "fsdev" / ".venv" / "bin" / "fsdev"
        if venv_bin.is_file():
            return str(venv_bin)
        return shutil.which("fsdev") or "fsdev"

    def _load_schema_payload(self) -> dict[str, Any] | None:
        ws_root = self.config.workspace.workspace_root
        provider = self.schema_provider or self.dump_provider
        if provider is not None:
            return provider(ws_root)
        fsdev_bin = self._fsdev_executable(ws_root)
        try:
            proc = subprocess.run(
                [fsdev_bin, "--workspace", str(ws_root), "schema", "--json"],
                cwd=str(ws_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None

    def discover_recipes(self, reload: bool = False) -> dict[str, WorkspaceToolSpec]:
        if self._recipes and not reload:
            return dict(self._recipes)
        provider = self.schema_provider or self.dump_provider
        if provider is None:
            ws_root = self.config.workspace.workspace_root
            mcp_tools = list_tools_sync(self._fsdev_executable(ws_root), ws_root)
            if mcp_tools is not None:
                self._recipes = parse_mcp_tools_list(mcp_tools)
                return dict(self._recipes)
        payload = self._load_schema_payload()
        if payload is not None:
            self._recipes = parse_fsdev_schema_json(payload)
        else:
            self._recipes = {}
        return dict(self._recipes)

    def _tool_fn_name(self, cmd_id: str) -> str:
        sanitized = cmd_id.replace(" ", "_").replace("::", "_").replace("-", "_")
        return f"fsdev_{sanitized}"

    def _make_tool_callable(
        self, spec: WorkspaceToolSpec, task_id: str | None
    ) -> Callable[..., Awaitable[str]]:
        synth = self

        async def _invoke(*args: Any, **kwargs: Any) -> str:
            cli_tokens: list[str] = []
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

                if param.kind == "option":
                    flag = f"--{param.name.replace('_', '-')}"
                    if isinstance(val, bool):
                        if val:
                            cli_tokens.append(flag)
                    elif sval:
                        cli_tokens.extend([flag, sval])
                else:
                    if sval:
                        cli_tokens.append(sval)

            ok, output = await synth._execute_spec(
                spec, args=cli_tokens, task_id=task_id
            )
            prefix = "[OK]" if ok else "[FAILED]"
            compacted = compact_command_output(output, max_chars=12_000)
            return f"{prefix} fsdev {spec.name}\n{compacted}".strip()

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
        _invoke.__doc__ = f"{spec.doc}\n\nCommand: `fsdev {spec.name}`"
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
            fsdev_bin = self._fsdev_executable(ws_root)
            self.mcp_client = StdioMcpClient(
                command=[fsdev_bin, "--workspace", str(ws_root), "mcp", "--include-all"],
                cwd=ws_root,
            )
        return self.mcp_client

    def _build_mcp_arguments(
        self,
        spec: WorkspaceToolSpec,
        args: list[str],
        *,
        worktree_root: Path | None,
        build_root: str | None,
    ) -> dict[str, Any]:
        mcp_args: dict[str, Any] = {}
        pos_params = [p for p in spec.parameters if p.kind != "option"]
        pos_idx = 0
        i = 0
        while i < len(args):
            tok = args[i]
            if tok.startswith("--"):
                pname = tok[2:].replace("-", "_")
                if i + 1 < len(args) and not args[i + 1].startswith("--"):
                    mcp_args[pname] = args[i + 1]
                    i += 2
                else:
                    mcp_args[pname] = True
                    i += 1
            else:
                if pos_idx < len(pos_params):
                    mcp_args[pos_params[pos_idx].name] = tok
                    pos_idx += 1
                i += 1
        if worktree_root is not None:
            mcp_args["_workspace"] = str(worktree_root)
        if build_root:
            mcp_args["_build_root"] = build_root
        return mcp_args

    async def _execute_spec(
        self,
        spec: WorkspaceToolSpec,
        *,
        args: list[str],
        task_id: str | None,
        work_unit_id: str | None = None,
    ) -> tuple[bool, str]:
        cwd = self.config.workspace.workspace_root
        env = os.environ.copy()
        env["FSDEV_NON_INTERACTIVE"] = "1"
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

        use_mcp = self.command_runner is None
        fsdev_bin = self._fsdev_executable(cwd)
        cmd = [
            fsdev_bin,
            "--non-interactive",
            "--workspace",
            str(cwd),
            *spec.cli_args,
            *args,
        ]
        runner = self.command_runner or _default_command_runner
        tracer = get_tracer()

        lock_key = self._resolve_lock_key(spec)
        sem = self._semaphores.get(lock_key) if lock_key else None
        with tracer.start_as_current_span("wintermute.fsdev.exec") as span:
            span.set_attribute("fsdev.command", spec.name)
            span.set_attribute("fsdev.module", spec.module or "root")
            span.set_attribute("fsdev.read_only", spec.read_only)
            if task_id:
                span.set_attribute("wintermute.task_id", task_id)
            try:
                if sem is not None and lock_key is not None:
                    stats = self._lock_stats.get(lock_key)
                    holder_entry = {"task_id": task_id or "direct", "acquired_at": ""}
                    with tracer.start_as_current_span("wintermute.build_lock.wait") as lock_span:
                        lock_span.set_attribute("fsdev.command", spec.name)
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
                        if use_mcp:
                            mcp_args = self._build_mcp_arguments(
                                spec, args, worktree_root=wt_root, build_root=wt_build_root
                            )
                            ok_mcp, out = await self._get_mcp_client().call_tool(
                                self._tool_fn_name(spec.name), mcp_args
                            )
                            rc, err = (0 if ok_mcp else 1), ""
                        else:
                            rc, out, err = await runner(cmd, cwd, env)
                    finally:
                        if stats is not None:
                            stats["in_use"] = max(0, stats["in_use"] - 1)
                            if holder_entry in stats["holders"]:
                                stats["holders"].remove(holder_entry)
                        sem.release()
                else:
                    exec_t0 = time.perf_counter()
                    if use_mcp:
                        mcp_args = self._build_mcp_arguments(
                            spec, args, worktree_root=wt_root, build_root=wt_build_root
                        )
                        ok_mcp, out = await self._get_mcp_client().call_tool(
                            self._tool_fn_name(spec.name), mcp_args
                        )
                        rc, err = (0 if ok_mcp else 1), ""
                    else:
                        rc, out, err = await runner(cmd, cwd, env)

                exec_ms = (time.perf_counter() - exec_t0) * 1000.0
                success = rc == 0
                span.set_attribute("fsdev.exit_code", rc)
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

    def _matches_domain(self, spec: WorkspaceToolSpec, domain: str | None) -> bool:
        if spec.module in {"git", "status", "plan", "lint", "test", "ci"}:
            return True
        if not domain:
            return True
        if domain == "packages":
            return spec.module == "pkg"
        if domain == "installer":
            return spec.module in {"installer", "live", "build"}
        return spec.module in {domain, "build"}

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
            ("reload_fsdev_tools", self._build_reload_tool),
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

        def reload_fsdev_tools() -> str:
            """Re-read `fsdev schema --json` and reload synthesized `fsdev_*` tools."""
            specs = synth.discover_recipes(reload=True)
            return f"Reloaded {len(specs)} fsdev command(s)."

        return reload_fsdev_tools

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
            """Submit a full WorkUnit DAG upfront for topological validation and execution."""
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
            """Retry the escalated WorkUnit on the same DAG node."""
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
            """Replace the escalated WorkUnit on the same DAG node with a new WorkUnit."""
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
            """Confirm a WorkUnit is already satisfied and mark it COMPLETED."""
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
            """Run domain validation on existing uncommitted worktree edits, commit if green, and mark COMPLETED."""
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
            """Submit the final structured session completion report."""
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
            """Push the session branch and open a GitHub Pull Request for modified repositories."""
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
        specs = self.discover_recipes()
        spec_id, extra_args = _normalize_legacy_validator(validator)
        spec = specs.get(spec_id)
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
        if spec is None and validator in {"pkg::verify", "pkg verify"} and "pkg::verify-all" in specs:
            spec = specs["pkg::verify-all"]
            extra_args = []
        if spec is None and validator == "lint docs" and "git::status" in specs:
            spec = specs["git::status"]
            extra_args = []
        if spec is None:
            return False, f"Validator command '{validator}' not found in fsdev schema."
        if not spec.agent_allowed:
            return False, f"Validator command '{spec.name}' is blocked for agent execution."

        args: list[str] = list(extra_args)
        if spec_id == "pkg verify" and not target:
            args.append("--all")
        elif target and spec.parameters and not extra_args:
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


JustToolSynthesizer = FsdevToolSynthesizer
