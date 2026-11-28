"""Leak-proof multi-repo git worktree workspace manager."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.application.ports import WorktreePort
from app.bootstrap.config import WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    wintermute_metrics,
)
from app.domain.models import WorktreeInfo
from app.domain.text_compaction import compact_diff_output

_IGNORED_MTIME_DIRS = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".venv", "target", "build", ".wintermute"}
)


async def _run_cmd(
    args: Sequence[str], *, cwd: Path | None = None
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def _dir_size_bytes(path: Path) -> int:
    """Recursively sum regular file sizes under *path* without following symlinks."""
    total = 0
    stack: list[Path] = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _list_disk_worktrees_sync(
    wt_base: Path,
    ws_build: Path,
    fallback_build: Path,
    discover_fn: Any,
) -> list[dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    if wt_base.is_dir():
        for child in sorted(wt_base.iterdir()):
            if not child.is_dir():
                continue
            mat, _ = discover_fn(child)
            wt_bytes = _dir_size_bytes(child)
            entries[child.name] = {
                "task_id": child.name,
                "worktree_path": str(child),
                "build_path": None,
                "materialized_repos": sorted(mat),
                "has_worktree": True,
                "has_build_dir": False,
                "worktree_bytes": wt_bytes,
                "build_bytes": 0,
                "total_bytes": wt_bytes,
            }
    for bbase in (ws_build, fallback_build):
        if not bbase.is_dir():
            continue
        for child in sorted(bbase.iterdir()):
            if not child.is_dir():
                continue
            bld_bytes = _dir_size_bytes(child)
            rec = entries.setdefault(
                child.name,
                {
                    "task_id": child.name,
                    "worktree_path": None,
                    "build_path": str(child),
                    "materialized_repos": [],
                    "has_worktree": False,
                    "has_build_dir": True,
                    "worktree_bytes": 0,
                    "build_bytes": 0,
                    "total_bytes": 0,
                },
            )
            rec["build_path"] = str(child)
            rec["has_build_dir"] = True
            rec["build_bytes"] += bld_bytes
            rec["total_bytes"] = rec["worktree_bytes"] + rec["build_bytes"]
    return [entries[k] for k in sorted(entries)]


@dataclass(slots=True)
class WorktreeManagerAdapter(WorktreePort):
    config: WintermuteConfig
    _worktrees: dict[str, WorktreeInfo] = field(default_factory=dict)
    _direct_tasks: set[str] = field(default_factory=set)
    _task_locks: dict[str, asyncio.Lock] = field(default_factory=dict, init=False, repr=False)
    _repo_locks: dict[tuple[str, str], asyncio.Lock] = field(
        default_factory=dict, init=False, repr=False
    )

    def _get_task_lock(self, task_id: str) -> asyncio.Lock:
        lock = self._task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._task_locks[task_id] = lock
        return lock

    def _get_repo_lock(self, task_id: str, repo: str) -> asyncio.Lock:
        key = (task_id, repo)
        lock = self._repo_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._repo_locks[key] = lock
        return lock

    def _discover_materialized_repos(self, wt_root: Path) -> tuple[set[str], set[str]]:
        materialized: set[str] = set()
        symlinked: set[str] = set()
        if not wt_root.is_dir():
            return materialized, symlinked
        for repo in self.config.workspace.sub_repos:
            candidate = wt_root / repo
            if candidate.is_symlink():
                symlinked.add(repo)
            elif candidate.exists():
                materialized.add(repo)
        return materialized, symlinked

    def _task_root(self, task_id: str) -> Path:
        return self.config.workspace.worktrees_dir / task_id

    def _task_build_root(self, task_id: str) -> Path:
        return self.config.workspace.workspace_root / "build" / "workspace" / task_id

    def _fallback_build_root(self, task_id: str) -> Path:
        return self.config.workspace.worktrees_dir.parent / "builds" / task_id

    def _ensure_build_dir(self, preferred: Path, fallback: Path) -> Path:
        try:
            preferred.mkdir(parents=True, exist_ok=True)
            (preferred / "packages").mkdir(parents=True, exist_ok=True)
            return preferred
        except PermissionError:
            fallback.mkdir(parents=True, exist_ok=True)
            (fallback / "packages").mkdir(parents=True, exist_ok=True)
            return fallback

    def _provision_build_artifacts(
        self, ws_root: Path, wt_root: Path, build_root: Path
    ) -> None:
        """Link shared read-only host build artifacts and sandbox into the task build_root and worktree."""
        host_build = ws_root / "build"
        if host_build.is_dir() and build_root.resolve() != host_build.resolve():
            for shared_name in (
                "sandbox-root.tgz",
                "sandbox",
                "straylight",
                "fstools",
                "freeside-install",
            ):
                src = host_build / shared_name
                dst = build_root / shared_name
                if (src.exists() or src.is_symlink()) and not (
                    dst.exists() or dst.is_symlink()
                ):
                    try:
                        os.symlink(src.resolve(), dst)
                    except OSError:
                        pass

            host_pkgs = host_build / "packages"
            dst_pkgs = build_root / "packages"
            if host_pkgs.is_dir() and dst_pkgs.is_dir():
                for pkg_tar in host_pkgs.glob("*.tar.gz"):
                    dst_tar = dst_pkgs / pkg_tar.name
                    if dst_tar.is_symlink():
                        dst_tar.unlink(missing_ok=True)
                    if not dst_tar.exists():
                        resolved_src = pkg_tar.resolve()
                        try:
                            os.link(resolved_src, dst_tar)
                        except OSError:
                            try:
                                shutil.copy2(resolved_src, dst_tar)
                            except OSError:
                                pass

        if wt_root.resolve() != ws_root.resolve():
            wt_build = wt_root / "build"
            if not (wt_build.exists() or wt_build.is_symlink()):
                try:
                    os.symlink(build_root, wt_build)
                except OSError:
                    pass

    def register_direct_workspace(self, task_id: str) -> WorktreeInfo:
        """Register direct workspace execution (--no-worktree) without isolation clones."""
        self._direct_tasks.add(task_id)
        ws_root = self.config.workspace.workspace_root.resolve()
        build_root = self._ensure_build_dir(
            (ws_root / "build").resolve(),
            self._fallback_build_root(task_id),
        )
        info = WorktreeInfo(
            task_id=task_id,
            root_path=str(ws_root),
            build_root=str(build_root),
            branch_name="HEAD",
            materialized_sub_repos=set(self.config.workspace.sub_repos),
            symlinked_sub_repos=set(),
        )
        self._worktrees[task_id] = info
        return info

    async def ensure_worktree(
        self, task_id: str, *, use_worktree: bool = True
    ) -> WorktreeInfo:
        if not use_worktree or task_id in self._direct_tasks:
            return self.register_direct_workspace(task_id)
        if task_id in self._worktrees:
            info = self._worktrees[task_id]
            resolved_build = self._ensure_build_dir(
                Path(info.build_root),
                self._fallback_build_root(task_id),
            )
            info.build_root = str(resolved_build)
            self._provision_build_artifacts(
                self.config.workspace.workspace_root,
                Path(info.root_path),
                resolved_build,
            )
            return info

        async with self._get_task_lock(task_id):
            if task_id in self._worktrees:
                return self._worktrees[task_id]
            ws_root = self.config.workspace.workspace_root
            wt_root = self._task_root(task_id)
            branch_name = f"wintermute/{task_id}"
            tracer = get_tracer()
            with tracer.start_as_current_span("wintermute.worktree.ensure") as span:
                span.set_attribute("wintermute.task_id", task_id)
                t0 = time.perf_counter()
                self.config.workspace.worktrees_dir.mkdir(parents=True, exist_ok=True)
                build_root = self._ensure_build_dir(
                    self._task_build_root(task_id),
                    self._fallback_build_root(task_id),
                )

                wt_root.mkdir(parents=True, exist_ok=True)
                self._provision_build_artifacts(ws_root, wt_root, build_root)
                if ws_root.exists():
                    for entry in ws_root.iterdir():
                        if entry.name in {".wintermute", "build", ".git"}:
                            continue
                        dest = wt_root / entry.name
                        if dest.exists() or dest.is_symlink():
                            continue
                        if entry.name == ".gitignore" and entry.is_file():
                            # Git opens .gitignore with O_NOFOLLOW; copy rather than symlink.
                            shutil.copy2(entry, dest)
                        else:
                            os.symlink(entry, dest)

                materialized, symlinked = self._discover_materialized_repos(wt_root)
                info = WorktreeInfo(
                    task_id=task_id,
                    root_path=str(wt_root),
                    build_root=str(build_root),
                    branch_name=branch_name,
                    materialized_sub_repos=materialized,
                    symlinked_sub_repos=symlinked,
                )
                self._worktrees[task_id] = info
                wintermute_metrics.record_worktree_op(
                    operation="ensure",
                    success=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return info

    async def ensure_materialized(
        self, task_id: str, sub_repos: Sequence[str]
    ) -> WorktreeInfo:
        info = await self.ensure_worktree(task_id)
        if task_id in self._direct_tasks:
            return info

        pending = [r for r in sub_repos if r and r not in info.materialized_sub_repos]
        if not pending:
            return info

        ws_root = self.config.workspace.workspace_root
        wt_root = Path(info.root_path)
        tracer = get_tracer()
        with tracer.start_as_current_span("wintermute.worktree.materialize") as span:
            span.set_attribute("wintermute.task_id", task_id)
            span.set_attribute("worktree.repos", ",".join(pending))
            t0 = time.perf_counter()
            for repo in pending:
                async with self._get_repo_lock(task_id, repo):
                    if repo in info.materialized_sub_repos:
                        continue
                    src_repo = ws_root / repo
                    dst_repo = wt_root / repo
                    if not src_repo.exists():
                        continue

                    if dst_repo.is_symlink():
                        dst_repo.unlink()

                    if not dst_repo.exists():
                        used_git_worktree = False
                        if (src_repo / ".git").exists():
                            rc_head, _, _ = await _run_cmd(
                                ["git", "-C", str(src_repo), "rev-parse", "--verify", "HEAD"]
                            )
                            if rc_head == 0:
                                rc_wt, _, _ = await _run_cmd(
                                    [
                                        "git",
                                        "-C",
                                        str(src_repo),
                                        "worktree",
                                        "add",
                                        "-B",
                                        info.branch_name,
                                        str(dst_repo),
                                    ]
                                )
                                used_git_worktree = rc_wt == 0
                        if not used_git_worktree:
                            shutil.copytree(src_repo, dst_repo, symlinks=True)

                    info.symlinked_sub_repos.discard(repo)
                    info.materialized_sub_repos.add(repo)

            wintermute_metrics.record_worktree_op(
                operation="materialize",
                success=True,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
            )
            return info

    async def get_latest_mtime(
        self,
        task_id: str,
        domain: str | None = None,
        target: str | None = None,
    ) -> float:
        info = await self.ensure_worktree(task_id)
        wt_root = Path(info.root_path)
        scan_roots: list[Path] = []
        if (
            domain == "packages"
            and target
            and (wt_root / "packages").exists()
            and not (wt_root / "packages").is_symlink()
        ):
            pkg_name = target.strip().strip("/").removeprefix("packages/")
            pkg_dir = wt_root / "packages" / pkg_name
            if pkg_dir.exists():
                scan_roots.append(pkg_dir)
        if (
            not scan_roots
            and domain
            and (wt_root / domain).exists()
            and not (wt_root / domain).is_symlink()
        ):
            scan_roots.append(wt_root / domain)
        elif not scan_roots:
            for repo in info.materialized_sub_repos:
                candidate = wt_root / repo
                if candidate.exists() and not candidate.is_symlink():
                    scan_roots.append(candidate)
            if not scan_roots:
                for entry in wt_root.iterdir():
                    if not entry.is_symlink() and entry.name not in _IGNORED_MTIME_DIRS:
                        scan_roots.append(entry)

        latest = 0.0
        for root in scan_roots:
            if root.is_file():
                latest = max(latest, root.stat().st_mtime)
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in _IGNORED_MTIME_DIRS]
                for fname in filenames:
                    fpath = Path(dirpath) / fname
                    try:
                        latest = max(latest, fpath.stat().st_mtime)
                    except OSError:
                        continue
        return latest

    def _target_repo_dirs(
        self, info: WorktreeInfo, sub_repos: Sequence[str] | None = None
    ) -> list[tuple[str, Path]]:
        wt_root = Path(info.root_path)
        targets = list(sub_repos) if sub_repos else sorted(info.materialized_sub_repos)
        dirs: list[tuple[str, Path]] = []
        if (wt_root / ".git").exists() and not sub_repos:
            dirs.append(("root", wt_root))
        for repo in targets:
            repo_dir = wt_root / repo
            if repo_dir.exists() and not repo_dir.is_symlink() and (repo_dir / ".git").exists():
                dirs.append((repo, repo_dir))
        return dirs

    async def get_git_diff(
        self, task_id: str, sub_repos: Sequence[str] | None = None
    ) -> str:
        info = await self.ensure_worktree(task_id)
        chunks: list[str] = []
        for repo, repo_dir in self._target_repo_dirs(info, sub_repos):
            _, status_out, _ = await _run_cmd(
                ["git", "-C", str(repo_dir), "status", "--short"]
            )
            _, diff_out, _ = await _run_cmd(["git", "-C", str(repo_dir), "diff"])
            if status_out.strip() or diff_out.strip():
                chunks.append(f"=== {repo} ===\n{status_out}{diff_out}".strip())
        return "\n\n".join(chunks)

    async def get_structured_diff(
        self, task_id: str, sub_repos: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        wt_root = self._task_root(task_id)
        if task_id not in self._worktrees and task_id not in self._direct_tasks and not wt_root.exists():
            return []
        info = await self.ensure_worktree(task_id)
        ws_root = self.config.workspace.workspace_root
        results: list[dict[str, Any]] = []
        for repo, repo_dir in self._target_repo_dirs(info, sub_repos):
            _, status_out, _ = await _run_cmd(
                ["git", "-C", str(repo_dir), "status", "--short"]
            )
            _, working_diff, _ = await _run_cmd(["git", "-C", str(repo_dir), "diff"])
            commits: list[str] = []
            branch_diff = ""
            if repo != "root" and (ws_root / repo / ".git").exists():
                rc_head, base_sha_out, _ = await _run_cmd(
                    ["git", "-C", str(ws_root / repo), "rev-parse", "HEAD"]
                )
                if rc_head == 0 and base_sha_out.strip():
                    base_sha = base_sha_out.strip()
                    _, log_out, _ = await _run_cmd(
                        ["git", "-C", str(repo_dir), "log", "--oneline", f"{base_sha}..HEAD"]
                    )
                    commits = [ln.strip() for ln in log_out.splitlines() if ln.strip()]
                    if commits:
                        _, bdiff, _ = await _run_cmd(
                            ["git", "-C", str(repo_dir), "diff", f"{base_sha}..HEAD"]
                        )
                        branch_diff = bdiff
            status_lines = [ln.rstrip() for ln in status_out.splitlines() if ln.strip()]
            compacted_working = compact_diff_output(working_diff, max_chars=24_000)
            compacted_branch = compact_diff_output(branch_diff, max_chars=24_000)
            results.append(
                {
                    "repo": repo,
                    "branch": info.branch_name,
                    "status_lines": status_lines,
                    "commits": commits,
                    "working_diff": compacted_working,
                    "branch_diff": compacted_branch,
                    "has_changes": bool(status_lines or commits or compacted_working or compacted_branch),
                }
            )
        return results

    async def commit_changes(
        self,
        task_id: str,
        message: str,
        sub_repos: Sequence[str] | None = None,
        *,
        target: str | None = None,
    ) -> str | None:
        info = await self.ensure_worktree(task_id)
        tracer = get_tracer()
        with tracer.start_as_current_span("wintermute.worktree.commit") as span:
            span.set_attribute("wintermute.task_id", task_id)
            t0 = time.perf_counter()
            last_sha: str | None = None
            try:
                for repo_name, repo_dir in self._target_repo_dirs(info, sub_repos):
                    async with self._get_repo_lock(task_id, repo_name):
                        pathspec: list[str] = []
                        if repo_name == "packages" and target:
                            clean_target = target.strip().strip("/").removeprefix("packages/")
                            if clean_target and (repo_dir / clean_target).exists():
                                pathspec = ["--", clean_target]
                        _, status_out, _ = await _run_cmd(
                            ["git", "-C", str(repo_dir), "status", "--porcelain", *pathspec]
                        )
                        if not status_out.strip():
                            continue
                        await _run_cmd(["git", "-C", str(repo_dir), "add", "-A", *pathspec])
                        commit_cmd = [
                            "git",
                            "-C",
                            str(repo_dir),
                            "commit",
                            "--no-gpg-sign",
                            "-m",
                            message,
                            *pathspec,
                        ]
                        rc, _, err = await _run_cmd(commit_cmd)
                        if rc != 0:
                            raise RuntimeError(f"git commit failed in {repo_dir}: {err}")
                        rc_sha, sha_out, _ = await _run_cmd(
                            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"]
                        )
                        if rc_sha == 0:
                            last_sha = sha_out.strip()
                if last_sha:
                    span.set_attribute("worktree.commit_sha", last_sha)
                wintermute_metrics.record_worktree_op(
                    operation="commit",
                    success=True,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return last_sha
            except Exception as exc:
                wintermute_metrics.record_worktree_op(
                    operation="commit",
                    success=False,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                record_span_exception(span, exc)
                raise

    async def merge_locally(self, task_id: str) -> list[str]:
        results = await self.merge_worktree(task_id, strategy="no-ff")
        return [r["repo"] for r in results if r.get("merged")]

    async def merge_worktree(
        self, task_id: str, *, strategy: str = "ff"
    ) -> list[dict[str, Any]]:
        if strategy not in {"ff", "no-ff"}:
            raise ValueError(f"Unsupported merge strategy '{strategy}'; expected 'ff' or 'no-ff'.")
        info = await self.ensure_worktree(task_id)
        ws_root = self.config.workspace.workspace_root
        outcomes: list[dict[str, Any]] = []
        for repo in sorted(info.materialized_sub_repos):
            async with self._get_repo_lock(task_id, repo):
                main_repo = ws_root / repo
                if not (main_repo / ".git").exists():
                    continue
                rc_branch, _, _ = await _run_cmd(
                    ["git", "-C", str(main_repo), "rev-parse", "--verify", info.branch_name]
                )
                if rc_branch != 0:
                    continue
                _, ahead_out, _ = await _run_cmd(
                    ["git", "-C", str(main_repo), "rev-list", "--count", f"HEAD..{info.branch_name}"]
                )
                ahead_count = int(ahead_out.strip() or "0") if ahead_out.strip().isdigit() else 0
                if ahead_count == 0:
                    outcomes.append(
                        {
                            "repo": repo,
                            "merged": False,
                            "skipped": True,
                            "strategy": strategy,
                            "message": "Already up to date (0 new commits).",
                        }
                    )
                    continue
                cmd = (
                    ["git", "-C", str(main_repo), "merge", "--ff-only", info.branch_name]
                    if strategy == "ff"
                    else [
                        "git",
                        "-C",
                        str(main_repo),
                        "merge",
                        "--no-ff",
                        "--no-gpg-sign",
                        info.branch_name,
                    ]
                )
                rc, out, err = await _run_cmd(cmd)
                if rc != 0:
                    await _run_cmd(["git", "-C", str(main_repo), "merge", "--abort"])
                    outcomes.append(
                        {
                            "repo": repo,
                            "merged": False,
                            "skipped": False,
                            "strategy": strategy,
                            "message": (err or out or "Merge failed").strip(),
                        }
                    )
                else:
                    outcomes.append(
                        {
                            "repo": repo,
                            "merged": True,
                            "skipped": False,
                            "strategy": strategy,
                            "commits": ahead_count,
                            "message": (out or f"Merged {ahead_count} commit(s)").strip(),
                        }
                    )
        return outcomes

    async def list_disk_worktrees(self) -> list[dict[str, Any]]:
        ws_build = self.config.workspace.workspace_root / "build" / "workspace"
        fallback_build = self.config.workspace.worktrees_dir.parent / "builds"
        return await asyncio.to_thread(
            _list_disk_worktrees_sync,
            self.config.workspace.worktrees_dir,
            ws_build,
            fallback_build,
            self._discover_materialized_repos,
        )

    async def cleanup_worktree(
        self, task_id: str, *, delete_branch: bool = True
    ) -> None:
        is_direct = task_id in self._direct_tasks
        self._direct_tasks.discard(task_id)
        info = self._worktrees.pop(task_id, None)
        ws_root = self.config.workspace.workspace_root.resolve()
        if is_direct or (info and Path(info.root_path).resolve() == ws_root):
            return
        wt_root = Path(info.root_path) if info else self._task_root(task_id)
        build_root = Path(info.build_root) if info else self._task_build_root(task_id)
        branch_name = info.branch_name if info else f"wintermute/{task_id}"

        repos_to_clean: set[str] = (
            set(info.materialized_sub_repos)
            if info
            else self._discover_materialized_repos(wt_root)[0]
        )
        for repo in sorted(repos_to_clean):
            src_repo = ws_root / repo
            dst_repo = wt_root / repo
            if (src_repo / ".git").exists():
                if dst_repo.exists():
                    await _run_cmd(
                        [
                            "git",
                            "-C",
                            str(src_repo),
                            "worktree",
                            "remove",
                            "--force",
                            str(dst_repo),
                        ]
                    )
                await _run_cmd(["git", "-C", str(src_repo), "worktree", "prune"])
                if delete_branch:
                    await _run_cmd(
                        ["git", "-C", str(src_repo), "branch", "-D", branch_name]
                    )

        if wt_root.exists():
            shutil.rmtree(wt_root, ignore_errors=True)
        for candidate_build in (build_root, self._fallback_build_root(task_id)):
            if candidate_build.exists():
                shutil.rmtree(candidate_build, ignore_errors=True)

