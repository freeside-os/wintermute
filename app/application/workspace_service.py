"""Workspace introspection (git status, package build state) and direct `rig` target runner."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import shutil
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.adapters.outbound._fstools import (
    resolve_packages_output_dir,
    resolve_packages_src_dir,
    resolve_rig_cmd,
    run_fstools_json,
)
from app.adapters.outbound._subprocess import run_subprocess
from app.adapters.outbound.rig_synthesizer import CommandRunner, RigToolSynthesizer
from app.bootstrap.config import WintermuteConfig
from app.domain.models import JustRecipeSpec, new_id, utcnow_iso

_MAX_JOBS = 30
_MAX_OUTPUT_LINES = 2000


async def _run_git(repo_dir: Path, *args: str) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(repo_dir),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


@dataclass(slots=True)
class WorkspaceJob:
    """Tracked direct `rig` execution job with live-buffered output."""

    id: str
    recipe: str
    args: list[str]
    command_display: str
    status: str = "running"
    exit_code: int | None = None
    started_at: str = field(default_factory=utcnow_iso)
    finished_at: str | None = None
    duration_ms: float | None = None
    output_lines: deque[str] = field(default_factory=lambda: deque(maxlen=_MAX_OUTPUT_LINES))
    truncated_lines: int = 0
    _process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    _task: asyncio.Task[None] | None = field(default=None, repr=False)

    def append_line(self, line: str) -> None:
        if len(self.output_lines) >= _MAX_OUTPUT_LINES:
            self.truncated_lines += 1
        self.output_lines.append(line.rstrip("\r\n"))

    def to_dict(self, *, include_output: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "recipe": self.recipe,
            "args": list(self.args),
            "command_display": self.command_display,
            "status": self.status,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "line_count": len(self.output_lines),
            "truncated_lines": self.truncated_lines,
        }
        if include_output:
            data["output"] = "\n".join(self.output_lines)
        return data


def resolve_recipe_args(
    spec: JustRecipeSpec,
    *,
    params: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> list[str]:
    """Validate and resolve CLI arguments for a `JustRecipeSpec`."""
    pos_params = [p for p in spec.parameters if p.kind not in ("option", "flag")]
    opt_params = [p for p in spec.parameters if p.kind in ("option", "flag")]

    if args is not None and not params:
        cleaned = [str(a) for a in args if str(a) != ""]
        required_count = sum(1 for p in pos_params if not p.has_default)
        if len(cleaned) < required_count:
            missing = [p.name for p in pos_params[len(cleaned) :] if not p.has_default]
            raise ValueError(f"Missing required parameter(s): {', '.join(missing)}")
        return cleaned

    provided = params or {}
    raw_values: list[str | None] = []
    for p in pos_params:
        val = provided.get(p.name)
        if val is not None:
            val = str(val).strip()
        if val:
            raw_values.append(val)
        elif p.has_default:
            raw_values.append(None)
        else:
            raise ValueError(f"Missing required parameter '{p.name}' for `rig {spec.name}`")

    # Trim trailing omitted defaulted parameters; fill earlier omitted defaults if a later param is set.
    last_set = -1
    for idx, val in enumerate(raw_values):
        if val is not None:
            last_set = idx

    positional_resolved: list[str] = []
    if last_set >= 0:
        for idx in range(last_set + 1):
            p = pos_params[idx]
            val = raw_values[idx]
            if val is None:
                positional_resolved.append(str(p.default) if p.default is not None else "")
            elif p.kind in ("plus", "star"):
                positional_resolved.extend(shlex.split(val))
            else:
                positional_resolved.append(val)

    option_resolved: list[str] = []
    for p in opt_params:
        flag = p.flag or f"--{p.name.replace('_', '-')}"
        val = provided.get(p.name)
        if p.param_type == "boolean":
            if val is True or (
                val is not None and str(val).strip().lower() in {"1", "true", "yes", "on"}
            ):
                option_resolved.append(flag)
            continue
        sval = str(val).strip() if val is not None else ""
        if sval:
            option_resolved.extend([flag, sval])
        elif not p.has_default:
            raise ValueError(f"Missing required parameter '{p.name}' for `rig {spec.name}`")

    return [*positional_resolved, *option_resolved]


class WorkspaceService:
    """Service for inspecting workspace git repos, packages, and running `rig` targets directly."""

    def __init__(
        self,
        *,
        config: WintermuteConfig,
        just_tools: RigToolSynthesizer,
        command_runner: CommandRunner | None = None,
    ) -> None:
        self.config = config
        self.workspace_root = config.workspace.workspace_root
        self.just_tools = just_tools
        self.command_runner = command_runner
        self._jobs: dict[str, WorkspaceJob] = {}
        self._job_order: list[str] = []

    def _iter_git_repos(self) -> list[tuple[str, str, Path, bool]]:
        """Return `(display_name, rel_path, repo_dir, is_root)` for all initialized git repos."""
        repos: list[tuple[str, str, Path, bool]] = []
        if (self.workspace_root / ".git").exists():
            repos.append(
                (self.workspace_root.name or "workspace", ".", self.workspace_root, True)
            )
        for repo in self.config.workspace.sub_repos:
            repo_dir = self.workspace_root / repo
            if repo_dir.is_dir() and (repo_dir / ".git").exists():
                repos.append((repo, repo, repo_dir, False))
        return repos

    async def get_repo_statuses(self) -> list[dict[str, Any]]:
        """Collect git status via `rig status --repos-only --json` across workspace and sub-repos."""
        cmd = [*resolve_rig_cmd(self.workspace_root), "status", "--repos-only", "--json"]
        rc, out, err = await run_subprocess(cmd, cwd=self.workspace_root, timeout=15.0)
        if rc != 0:
            raise RuntimeError(
                f"rig status --repos-only --json failed (exit {rc}): {err.strip() or out.strip()}"
            )
        payload = json.loads(out) if out.strip() else {}
        repos = payload.get("repos", []) if isinstance(payload, dict) else []
        return [r for r in repos if isinstance(r, dict)]

    async def get_open_pull_requests(
        self,
        *,
        token: str | None = None,
        transport: Any = None,
    ) -> dict[str, Any]:
        """Fetch open GitHub pull requests across the workspace root and sub-repositories."""
        from app.adapters.outbound.github_pr import (
            list_open_github_pull_requests,
            parse_github_remote,
            resolve_github_token,
        )

        resolved_token = token
        token_configured = bool(resolved_token and resolved_token.strip())
        if not token_configured:
            try:
                resolved_token = resolve_github_token()
                token_configured = True
            except RuntimeError:
                resolved_token = None
                token_configured = False

        candidates = [(name, repo_dir) for name, _, repo_dir, _ in self._iter_git_repos()]

        seen_slugs: set[tuple[str, str]] = set()
        targets: list[tuple[str, str, str]] = []
        for name, repo_dir in candidates:
            rc, out, _ = await _run_git(repo_dir, "remote", "get-url", "origin")
            if rc != 0 or not out.strip():
                continue
            parsed = parse_github_remote(out.strip())
            if parsed is None or parsed in seen_slugs:
                continue
            seen_slugs.add(parsed)
            targets.append((name, parsed[0], parsed[1]))

        async def _fetch_one(repo_name: str, owner: str, gh_repo: str) -> tuple[list[dict[str, Any]], str | None]:
            try:
                items = await list_open_github_pull_requests(
                    owner=owner,
                    repo=gh_repo,
                    token=resolved_token,
                    transport=transport,
                )
                for item in items:
                    item["repo"] = repo_name
                    item["github_repo"] = f"{owner}/{gh_repo}"
                return items, None
            except Exception as exc:
                return [], f"{repo_name} ({owner}/{gh_repo}): {exc}"

        all_prs: list[dict[str, Any]] = []
        errors: list[str] = []
        if targets:
            results = await asyncio.gather(
                *(_fetch_one(name, owner, gh_repo) for name, owner, gh_repo in targets)
            )
            for items, err in results:
                all_prs.extend(items)
                if err:
                    errors.append(err)

        all_prs.sort(key=lambda p: p.get("updated_at") or "", reverse=True)
        return {
            "pull_requests": all_prs,
            "errors": errors,
            "repos_checked": [name for name, _, _ in targets],
            "token_configured": token_configured,
        }

    async def get_packages(
        self,
        *,
        q: str = "",
        group: str = "",
        status: str = "",
    ) -> dict[str, Any]:
        """Return package manifest versions, built tarball state, and summary counts via `fstools`."""
        data = await run_fstools_json(self.workspace_root, ["pkg", "list", "--json"], timeout=30.0)
        all_pkgs: list[dict[str, Any]] = data.get("packages", [])
        q_norm = q.strip().lower()
        group_norm = group.strip()
        status_norm = status.strip()

        filtered: list[dict[str, Any]] = []
        for pkg in all_pkgs:
            if group_norm and pkg["group"] != group_norm:
                continue
            if status_norm and pkg["build_status"] != status_norm:
                continue
            if q_norm:
                haystack = f"{pkg['name']} {pkg['group']} {pkg['description']}".lower()
                if q_norm not in haystack:
                    continue
            filtered.append(pkg)

        return {
            "packages": filtered,
            "groups": data["groups"],
            "packages_dir": data["packages_dir"],
            "output_dir": data["output_dir"],
            "summary": data["summary"],
        }

    def list_recipes(
        self,
        *,
        reload: bool = False,
        module: str = "",
    ) -> dict[str, Any]:
        """Discover all `rig` targets in the workspace."""
        recipes_map = self.just_tools.discover_recipes(reload=reload)
        mod_filter = module.strip()
        modules_set: set[str] = set()
        items: list[dict[str, Any]] = []

        for spec in recipes_map.values():
            mod_label = spec.module or "root"
            modules_set.add(mod_label)
            if mod_filter and mod_label != mod_filter:
                continue
            items.append(
                {
                    "name": spec.name,
                    "module": mod_label,
                    "target": spec.target,
                    "doc": spec.doc,
                    "read_only": spec.read_only,
                    "parameters": [
                        {
                            "name": p.name,
                            "default": p.default,
                            "has_default": p.has_default,
                            "kind": p.kind,
                            "flag": p.flag,
                            "param_type": p.param_type,
                        }
                        for p in spec.parameters
                    ],
                }
            )

        items.sort(key=lambda r: ("" if r["module"] == "root" else r["module"], r["target"]))
        return {
            "recipes": items,
            "modules": sorted(modules_set, key=lambda m: ("" if m == "root" else m)),
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        """Return recent direct `rig` jobs, newest first."""
        return [
            self._jobs[jid].to_dict(include_output=False)
            for jid in reversed(self._job_order)
            if jid in self._jobs
        ]

    def get_job(self, job_id: str) -> WorkspaceJob | None:
        return self._jobs.get(job_id)

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.setdefault(
            "STRAYLIGHT_PACKAGES_ROOT",
            str(resolve_packages_src_dir(self.workspace_root)),
        )
        env.setdefault("STRAYLIGHT_BUILDER_ROOT", str(self.workspace_root / "build"))
        env.setdefault(
            "STRAYLIGHT_BUILDER_OUTPUT_ROOT",
            str(resolve_packages_output_dir(self.workspace_root)),
        )
        return env

    def start_just_job(
        self,
        recipe_name: str,
        *,
        params: dict[str, str] | None = None,
        args: list[str] | None = None,
    ) -> WorkspaceJob:
        """Start a `rig` target directly as a background job (no LLM involved)."""
        recipes = self.just_tools.discover_recipes(reload=False)
        spec = recipes.get(recipe_name.strip())
        if spec is None:
            raise KeyError(f"Unknown rig target: {recipe_name}")

        resolved_args = resolve_recipe_args(spec, params=params, args=args)
        cmd_display = " ".join(["rig", spec.name, *(shlex.quote(a) for a in resolved_args)])
        job_id = new_id("job")
        job = WorkspaceJob(
            id=job_id,
            recipe=spec.name,
            args=resolved_args,
            command_display=cmd_display,
        )

        self._jobs[job_id] = job
        self._job_order.append(job_id)
        while len(self._job_order) > _MAX_JOBS:
            oldest = self._job_order.pop(0)
            old_job = self._jobs.get(oldest)
            if old_job is not None and old_job.status != "running":
                self._jobs.pop(oldest, None)

        job._task = asyncio.create_task(
            self._run_job(job, spec),
            name=f"wintermute-just-{job_id}",
        )
        return job

    async def _run_job(self, job: WorkspaceJob, spec: JustRecipeSpec) -> None:
        t0 = time.perf_counter()
        env = self._build_env()
        venv_bin = self.workspace_root / "rig" / ".venv" / "bin" / "rig"
        rig_bin = str(venv_bin) if venv_bin.is_file() else (shutil.which("rig") or "rig")
        cli_args = list(spec.cli_args) if spec.cli_args else spec.name.split()
        cmd = [rig_bin, "--non-interactive", "--workspace", str(self.workspace_root), *cli_args, *job.args]

        try:
            if self.command_runner is not None:
                rc, out, err = await self.command_runner(cmd, self.workspace_root, env)
                for text in (out, err):
                    if text:
                        for line in text.splitlines():
                            job.append_line(line)
                job.exit_code = rc
                job.status = "completed" if rc == 0 else "failed"
                return

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.workspace_root),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            job._process = proc
            if proc.stdout is not None:
                while True:
                    line_b = await proc.stdout.readline()
                    if not line_b:
                        break
                    job.append_line(line_b.decode("utf-8", errors="replace"))
            rc = await proc.wait()
            job.exit_code = rc
            if job.status != "cancelled":
                job.status = "completed" if rc == 0 else "failed"
        except asyncio.CancelledError:
            if job._process is not None and job._process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    job._process.terminate()
                try:
                    await asyncio.wait_for(job._process.wait(), timeout=2.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        job._process.kill()
            job.status = "cancelled"
            job.append_line("[cancelled]")
            raise
        except Exception as exc:
            job.status = "failed"
            job.exit_code = -1
            job.append_line(f"[error] {exc}")
        finally:
            job._process = None
            job.finished_at = utcnow_iso()
            job.duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    async def cancel_job(self, job_id: str) -> WorkspaceJob | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if job.status == "running":
            job.status = "cancelled"
            if job._process is not None and job._process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    job._process.terminate()
            if job._task is not None and not job._task.done():
                job._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await job._task
        return job

    def shutdown(self) -> None:
        for job in self._jobs.values():
            if job._process is not None and job._process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    job._process.terminate()
            if job._task is not None and not job._task.done():
                job._task.cancel()
