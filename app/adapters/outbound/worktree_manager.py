"""Leak-proof multi-repo git worktree workspace manager."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.adapters.outbound._subprocess import run_subprocess
from app.application.ports import WorktreePort
from app.bootstrap.config import WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    wintermute_metrics,
)
from app.domain.dag import normalize_file_scope, normalize_package_target
from app.domain.models import WorktreeInfo, default_branch_name
from app.domain.text_compaction import compact_diff_output


def _resolve_pathspecs(
    repo: str,
    target: str | None = None,
    pathspecs: Sequence[str] | None = None,
) -> list[str]:
    """Resolve optional git pathspecs for a repo and target."""
    if pathspecs:
        return [p for p in pathspecs if p]
    if repo == "packages" and target:
        clean_target = normalize_package_target(target)
        if clean_target:
            return [clean_target]
    return []


def _parse_porcelain_line_path(raw_line: str) -> str:
    """Extract the relative path from a `git status --porcelain` line."""
    if len(raw_line) <= 3:
        return ""
    rel_path = raw_line[3:].strip()
    if " -> " in rel_path:
        rel_path = rel_path.split(" -> ", 1)[1].strip()
    return rel_path.strip('"')


_DIFF_MAX_CHARS = 24_000

_IGNORED_MTIME_DIRS = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".venv", "target", "build", ".wintermute"}
)
_PKG_TARBALL_RE = re.compile(
    r"^([a-z0-9][a-z0-9._+-]*?)-\d[0-9a-zA-Z._+-]*-\d+\.tar\.gz$"
)


def _parse_pkg_tarball_name(filename: str) -> str | None:
    """Extract the package name from `<pkg>-<ver>-<rel>.tar.gz`."""
    m = _PKG_TARBALL_RE.match(filename)
    return m.group(1) if m else None


def _promote_built_packages_sync(
    src_pkgs: Path,
    host_pkgs: Path,
    prune_superseded: bool = True,
) -> dict[str, Any]:
    promoted: list[str] = []
    pruned: list[str] = []
    errors: list[str] = []

    if not src_pkgs.is_dir():
        return {"promoted": promoted, "pruned": pruned, "errors": errors}
    try:
        host_pkgs.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"promoted": promoted, "pruned": pruned, "errors": [f"mkdir {host_pkgs}: {exc}"]}

    promoted_pkg_names: dict[str, str] = {}
    for src_tar in sorted(src_pkgs.glob("*.tar.gz")):
        if src_tar.is_symlink() or not src_tar.is_file():
            continue
        dst_tar = host_pkgs / src_tar.name
        try:
            src_stat = src_tar.stat()
            if dst_tar.exists() and not dst_tar.is_symlink():
                dst_stat = dst_tar.stat()
                if (src_stat.st_dev, src_stat.st_ino) == (dst_stat.st_dev, dst_stat.st_ino):
                    # Unchanged hardlink provisioned from host build/packages/ — skip.
                    continue
            try:
                os.replace(src_tar, dst_tar)
            except OSError:
                tmp_dst = host_pkgs / f".{src_tar.name}.tmp.{os.getpid()}"
                shutil.copy2(src_tar, tmp_dst)
                os.replace(tmp_dst, dst_tar)
                try:
                    src_tar.unlink(missing_ok=True)
                except OSError:
                    pass
            promoted.append(src_tar.name)
            pkg_name = _parse_pkg_tarball_name(src_tar.name)
            if pkg_name:
                promoted_pkg_names[pkg_name] = src_tar.name
        except OSError as exc:
            errors.append(f"{src_tar.name}: {exc}")

    if prune_superseded and promoted_pkg_names:
        for existing in sorted(host_pkgs.glob("*.tar.gz")):
            pkg_name = _parse_pkg_tarball_name(existing.name)
            if pkg_name and pkg_name in promoted_pkg_names and existing.name != promoted_pkg_names[pkg_name]:
                try:
                    existing.unlink()
                    pruned.append(existing.name)
                except OSError as exc:
                    errors.append(f"prune {existing.name}: {exc}")

    return {"promoted": promoted, "pruned": pruned, "errors": errors}


_run_cmd = run_subprocess


async def _git(repo_dir: Path, *args: str) -> tuple[int, str, str]:
    return await run_subprocess(["git", "-C", str(repo_dir), *args])


async def _git_rev_list_count(repo_dir: Path, rev_range: str) -> int:
    rc, out, _ = await _git(repo_dir, "rev-list", "--count", rev_range)
    if rc == 0 and out.strip().isdigit():
        return int(out.strip())
    return 0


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
                "straylightd",
                "straylight-registry",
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

            host_meta = host_build / "meta"
            dst_meta = build_root / "meta"
            if host_meta.is_dir():
                try:
                    dst_meta.mkdir(parents=True, exist_ok=True)
                    for meta_file in host_meta.glob("*.toml"):
                        if not meta_file.is_file():
                            continue
                        dst_meta_file = dst_meta / meta_file.name
                        if dst_meta_file.is_symlink():
                            dst_meta_file.unlink(missing_ok=True)
                        if not dst_meta_file.exists():
                            try:
                                shutil.copy2(meta_file, dst_meta_file)
                            except OSError:
                                try:
                                    shutil.copyfile(meta_file, dst_meta_file)
                                except OSError:
                                    pass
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
            branch_name = default_branch_name(task_id)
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
                        if entry.name in {".gitignore", "freeside.toml", "freeside.local.toml"} and entry.is_file():
                            # Git opens .gitignore with O_NOFOLLOW; copy workspace config so worktrees
                            # stay self-contained without mutating the parent workspace.
                            shutil.copy2(entry, dest)
                        elif entry.name in {"justfile"} and entry.is_file():
                            shutil.copy2(entry, dest)
                        elif entry.name == "just" and entry.is_dir():
                            shutil.copytree(entry, dest, symlinks=True)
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
            pkg_name = normalize_package_target(target)
            if pkg_name:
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
        self,
        task_id: str,
        sub_repos: Sequence[str] | None = None,
        *,
        target: str | None = None,
        pathspecs: Sequence[str] | None = None,
    ) -> str:
        """Return combined `git status --short` and `git diff`, optionally scoped by pathspecs."""
        info = await self.ensure_worktree(task_id)
        chunks: list[str] = []
        for repo, repo_dir in self._target_repo_dirs(info, sub_repos):
            resolved = _resolve_pathspecs(repo, target=target, pathspecs=pathspecs)
            ps_args = ["--", *resolved] if resolved else []
            _, status_out, _ = await _run_cmd(
                ["git", "-C", str(repo_dir), "status", "--short", *ps_args]
            )
            _, diff_out, _ = await _run_cmd(
                ["git", "-C", str(repo_dir), "diff", *ps_args]
            )
            if status_out.strip() or diff_out.strip():
                chunks.append(f"=== {repo} ===\n{status_out}{diff_out}".strip())
        return "\n\n".join(chunks)

    async def get_scoped_fingerprint(
        self,
        task_id: str,
        domain: str,
        *,
        target: str | None = None,
        pathspecs: Sequence[str] | None = None,
    ) -> str:
        """Compute a deterministic SHA-256 fingerprint for a scoped repo/target state."""
        info = await self.ensure_worktree(task_id)
        sub_repos = [domain] if domain in self.config.workspace.sub_repos else None
        matched_dir: Path | None = None
        matched_repo = domain
        for repo, repo_dir in self._target_repo_dirs(info, sub_repos):
            if repo == domain:
                matched_repo = repo
                matched_dir = repo_dir
                break
        if matched_dir is None:
            return ""

        resolved = _resolve_pathspecs(matched_repo, target=target, pathspecs=pathspecs)
        ps_args = ["--", *resolved] if resolved else []

        _, head_out, _ = await _run_cmd(
            ["git", "-C", str(matched_dir), "rev-parse", "HEAD"]
        )
        _, status_out, _ = await _run_cmd(
            ["git", "-C", str(matched_dir), "status", "--porcelain", "-uall", *ps_args]
        )
        _, diff_out, _ = await _run_cmd(
            ["git", "-C", str(matched_dir), "diff", *ps_args]
        )

        hasher = hashlib.sha256()
        hasher.update(b"HEAD\0")
        hasher.update(head_out.strip().encode("utf-8", errors="replace"))
        hasher.update(b"\0STATUS\0")
        hasher.update(status_out.encode("utf-8", errors="replace"))
        hasher.update(b"\0DIFF\0")
        hasher.update(diff_out.encode("utf-8", errors="replace"))

        untracked_paths: list[str] = []
        for raw_line in status_out.splitlines():
            if raw_line.startswith("?? "):
                rel = _parse_porcelain_line_path(raw_line)
                if rel:
                    untracked_paths.append(rel)

        for rel in sorted(set(untracked_paths)):
            fpath = matched_dir / rel
            if fpath.is_file():
                file_digest = hashlib.sha256(fpath.read_bytes()).hexdigest()
                hasher.update(b"\0UNTRACKED\0")
                hasher.update(rel.encode("utf-8", errors="replace"))
                hasher.update(b"\0")
                hasher.update(file_digest.encode("ascii"))

        return hasher.hexdigest()

    async def snapshot_dirty_paths(
        self, task_id: str, sub_repos: Sequence[str] | None = None
    ) -> dict[str, set[str]]:
        """Snapshot uncommitted/untracked relative paths per repo using `git status --porcelain -uall`."""
        info = await self.ensure_worktree(task_id)
        snapshot: dict[str, set[str]] = {}
        for repo, repo_dir in self._target_repo_dirs(info, sub_repos):
            _, status_out, _ = await _run_cmd(
                ["git", "-C", str(repo_dir), "status", "--porcelain", "-uall"]
            )
            paths_set: set[str] = set()
            for raw_line in status_out.splitlines():
                rel = _parse_porcelain_line_path(raw_line)
                if rel:
                    paths_set.add(rel)
            snapshot[repo] = paths_set
        return snapshot

    async def discard_paths(
        self, task_id: str, repo: str, paths: Sequence[str]
    ) -> list[str]:
        """Restore tracked paths and delete untracked paths inside a single worktree repo."""
        info = await self.ensure_worktree(task_id)
        sub_repos = [repo] if repo in self.config.workspace.sub_repos else None
        repo_dir: Path | None = None
        for rname, rdir in self._target_repo_dirs(info, sub_repos):
            if rname == repo:
                repo_dir = rdir
                break
        if repo_dir is None:
            return []

        async with self._get_repo_lock(task_id, repo):
            valid_paths: list[str] = []
            seen_valid: set[str] = set()
            for raw_path in paths:
                normalized = normalize_file_scope(raw_path, repo)
                if normalized and normalized not in seen_valid:
                    seen_valid.add(normalized)
                    valid_paths.append(normalized)
            if not valid_paths:
                return []

            _, status_out, _ = await _run_cmd(
                [
                    "git",
                    "-C",
                    str(repo_dir),
                    "status",
                    "--porcelain",
                    "-uall",
                    "--",
                    *valid_paths,
                ]
            )
            tracked_paths: list[str] = []
            untracked_paths: list[str] = []
            seen_tracked: set[str] = set()
            seen_untracked: set[str] = set()
            for raw_line in status_out.splitlines():
                if len(raw_line) <= 3:
                    continue
                rel = _parse_porcelain_line_path(raw_line)
                if not rel:
                    continue
                if raw_line.startswith("?? "):
                    if rel not in seen_untracked:
                        seen_untracked.add(rel)
                        untracked_paths.append(rel)
                elif rel not in seen_tracked:
                    seen_tracked.add(rel)
                    tracked_paths.append(rel)

            cleaned: list[str] = []
            if tracked_paths:
                rc_co, _, _ = await _run_cmd(
                    ["git", "-C", str(repo_dir), "checkout", "--", *tracked_paths]
                )
                if rc_co == 0:
                    cleaned.extend(tracked_paths)

            repo_root_resolved = repo_dir.resolve()
            for rel in untracked_paths:
                candidate = (repo_dir / rel).resolve()
                if not candidate.is_relative_to(repo_root_resolved):
                    raise ValueError(
                        f"Refusing to discard path outside repo root: '{rel}'"
                    )
                if candidate.is_file() or candidate.is_symlink():
                    candidate.unlink(missing_ok=True)
                    cleaned.append(rel)
                elif candidate.is_dir():
                    shutil.rmtree(candidate)
                    cleaned.append(rel)

            return cleaned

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
            compacted_working = compact_diff_output(working_diff, max_chars=_DIFF_MAX_CHARS)
            compacted_branch = compact_diff_output(branch_diff, max_chars=_DIFF_MAX_CHARS)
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
                            clean_target = normalize_package_target(target)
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

                # If main has advanced since the session worktree branched off, rebase the
                # session worktree branch onto main's current HEAD before attempting --ff-only.
                wt_repo = Path(info.root_path) / repo
                _, behind_out, _ = await _run_cmd(
                    ["git", "-C", str(main_repo), "rev-list", "--count", f"{info.branch_name}..HEAD"]
                )
                behind_count = int(behind_out.strip() or "0") if behind_out.strip().isdigit() else 0
                if strategy == "ff" and behind_count > 0 and (wt_repo / ".git").exists():
                    rc_main_ref, main_head_out, _ = await _run_cmd(
                        ["git", "-C", str(main_repo), "rev-parse", "HEAD"]
                    )
                    main_head = main_head_out.strip()
                    if rc_main_ref == 0 and main_head:
                        rc_rb, _, rb_err = await _run_cmd(
                            [
                                "git",
                                "-C",
                                str(wt_repo),
                                "-c",
                                "commit.gpgsign=false",
                                "rebase",
                                main_head,
                            ]
                        )
                        if rc_rb != 0:
                            await _run_cmd(["git", "-C", str(wt_repo), "rebase", "--abort"])
                            outcomes.append(
                                {
                                    "repo": repo,
                                    "merged": False,
                                    "skipped": False,
                                    "strategy": strategy,
                                    "message": (rb_err or "Rebase onto main failed due to conflict.").strip(),
                                }
                            )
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
                                    "message": "Already up to date after rebase onto main.",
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
                        "-c",
                        "commit.gpgsign=false",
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

    async def verify_git_completion(
        self, task_id: str, sub_repos: Sequence[str] | None = None
    ) -> dict[str, Any]:
        """Audit all materialized sub-repos for uncommitted files and unpushed commits."""
        wt_root = self._task_root(task_id)
        if (
            task_id not in self._worktrees
            and task_id not in self._direct_tasks
            and not wt_root.exists()
        ):
            return {
                "ok": True,
                "has_changes": False,
                "dirty_repos": [],
                "unpushed_repos": [],
                "repos": [],
                "blockers": [],
            }
        info = await self.ensure_worktree(task_id)
        ws_root = self.config.workspace.workspace_root
        repos_report: list[dict[str, Any]] = []
        dirty_repos: list[str] = []
        unpushed_repos: list[str] = []
        blockers: list[str] = []

        for repo, repo_dir in self._target_repo_dirs(info, sub_repos):
            _, status_out, _ = await _run_cmd(
                ["git", "-C", str(repo_dir), "status", "--porcelain"]
            )
            dirty_files = [
                ln[3:].strip() for ln in status_out.splitlines() if ln.strip()
            ]
            _, branch_out, _ = await _run_cmd(
                ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"]
            )
            branch = branch_out.strip() or info.branch_name

            commits: list[dict[str, str]] = []
            if repo != "root" and (ws_root / repo / ".git").exists():
                rc_base, base_sha_out, _ = await _run_cmd(
                    ["git", "-C", str(ws_root / repo), "rev-parse", "HEAD"]
                )
                if rc_base == 0 and base_sha_out.strip():
                    base_sha = base_sha_out.strip()
                    _, log_out, _ = await _run_cmd(
                        [
                            "git",
                            "-C",
                            str(repo_dir),
                            "log",
                            "--format=%H%x09%s",
                            f"{base_sha}..HEAD",
                        ]
                    )
                    for ln in log_out.splitlines():
                        if not ln.strip():
                            continue
                        sha, _, msg = ln.partition("\t")
                        commits.append(
                            {
                                "sha": sha.strip(),
                                "short_sha": sha.strip()[:7],
                                "message": msg.strip(),
                            }
                        )

            rc_remote, _, _ = await _run_cmd(
                ["git", "-C", str(repo_dir), "remote", "get-url", "origin"]
            )
            has_remote = rc_remote == 0
            remote_branch_exists = False
            unpushed_count = 0
            if has_remote:
                remote_ref = f"refs/remotes/origin/{branch}"
                rc_ref, _, _ = await _run_cmd(
                    ["git", "-C", str(repo_dir), "rev-parse", "--verify", remote_ref]
                )
                remote_branch_exists = rc_ref == 0
                if remote_branch_exists:
                    _, count_out, _ = await _run_cmd(
                        [
                            "git",
                            "-C",
                            str(repo_dir),
                            "rev-list",
                            "--count",
                            f"{remote_ref}..HEAD",
                        ]
                    )
                    unpushed_count = (
                        int(count_out.strip()) if count_out.strip().isdigit() else 0
                    )
                else:
                    unpushed_count = len(commits)

            clean = len(dirty_files) == 0
            pushed = (not has_remote) or (unpushed_count == 0)
            if not clean:
                dirty_repos.append(repo)
                blockers.append(
                    f"{repo}: {len(dirty_files)} uncommitted file(s) ({', '.join(dirty_files[:5])})"
                )
            if not pushed:
                unpushed_repos.append(repo)
                blockers.append(
                    f"{repo}: {unpushed_count} unpushed commit(s) on {branch}"
                )

            repos_report.append(
                {
                    "repo": repo,
                    "branch": branch,
                    "dirty_files": dirty_files,
                    "commits": commits,
                    "has_remote": has_remote,
                    "remote_branch_exists": remote_branch_exists,
                    "unpushed_count": unpushed_count,
                    "pushed": pushed,
                    "clean": clean,
                }
            )

        return {
            "ok": len(dirty_repos) == 0 and len(unpushed_repos) == 0,
            "has_changes": any(
                bool(r["dirty_files"] or r["commits"]) for r in repos_report
            ),
            "dirty_repos": dirty_repos,
            "unpushed_repos": unpushed_repos,
            "repos": repos_report,
            "blockers": blockers,
        }

    async def _execute_git_push(
        self,
        *,
        task_id: str,
        repo: str,
        repo_dir: Path,
        branch: str,
        remote: str,
        push_args: Sequence[str],
        span_name: str,
        operation: str,
        commits: int | None = None,
    ) -> dict[str, Any]:
        tracer = get_tracer()
        async with self._get_repo_lock(task_id, repo):
            t0 = time.perf_counter()
            with tracer.start_as_current_span(span_name) as span:
                span.set_attribute("wintermute.task_id", task_id)
                span.set_attribute("wintermute.repo", repo)
                span.set_attribute("wintermute.branch", branch)
                rc, out, err = await _git(repo_dir, "push", *push_args)
                ok = rc == 0
                wintermute_metrics.record_worktree_op(
                    operation=operation,
                    success=ok,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
                result: dict[str, Any] = {
                    "repo": repo,
                    "branch": branch,
                    "remote": remote,
                    "pushed": ok,
                    "skipped": False,
                    "message": (err or out or ("Pushed." if ok else "Push failed.")).strip(),
                }
                if commits is not None:
                    result["commits"] = commits
                return result

    async def push_worktree(
        self,
        task_id: str,
        *,
        remote: str = "origin",
        sub_repos: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Push session branch (`wintermute/<task_id>`) commits to `remote` for each repo with commits."""
        info = await self.ensure_worktree(task_id)
        status = await self.verify_git_completion(task_id, sub_repos=sub_repos)
        repo_dirs = dict(self._target_repo_dirs(info, sub_repos))
        outcomes: list[dict[str, Any]] = []

        for rep in status["repos"]:
            repo = rep["repo"]
            repo_dir = repo_dirs.get(repo)
            if repo_dir is None:
                continue
            branch = rep["branch"]
            if not rep["has_remote"]:
                outcomes.append(
                    {
                        "repo": repo,
                        "branch": branch,
                        "remote": remote,
                        "pushed": False,
                        "skipped": True,
                        "commits": len(rep["commits"]),
                        "message": f"No '{remote}' remote configured.",
                    }
                )
                continue
            if rep["unpushed_count"] == 0:
                outcomes.append(
                    {
                        "repo": repo,
                        "branch": branch,
                        "remote": remote,
                        "pushed": False,
                        "skipped": True,
                        "commits": len(rep["commits"]),
                        "message": "Already up to date on remote.",
                    }
                )
                continue

            outcomes.append(
                await self._execute_git_push(
                    task_id=task_id,
                    repo=repo,
                    repo_dir=repo_dir,
                    branch=branch,
                    remote=remote,
                    push_args=("-u", remote, f"HEAD:refs/heads/{branch}"),
                    span_name="wintermute.worktree.push",
                    operation="push",
                    commits=rep["unpushed_count"],
                )
            )
        return outcomes

    async def push_main(
        self,
        task_id: str,
        repos: Sequence[str],
        *,
        remote: str = "origin",
    ) -> list[dict[str, Any]]:
        """Push the landed main workspace branch to `remote` for each merged sub-repo."""
        ws_root = self.config.workspace.workspace_root
        outcomes: list[dict[str, Any]] = []
        for repo in sorted(set(repos)):
            main_repo = ws_root / repo
            if not (main_repo / ".git").exists():
                continue
            rc_remote, _, _ = await _git(main_repo, "remote", "get-url", remote)
            _, branch_out, _ = await _git(main_repo, "rev-parse", "--abbrev-ref", "HEAD")
            branch = branch_out.strip() or "main"
            if rc_remote != 0:
                outcomes.append(
                    {
                        "repo": repo,
                        "branch": branch,
                        "remote": remote,
                        "pushed": False,
                        "skipped": True,
                        "message": f"No '{remote}' remote configured.",
                    }
                )
                continue
            outcomes.append(
                await self._execute_git_push(
                    task_id=task_id,
                    repo=repo,
                    repo_dir=main_repo,
                    branch=branch,
                    remote=remote,
                    push_args=(remote, branch),
                    span_name="wintermute.worktree.push_main",
                    operation="push_main",
                )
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

    async def promote_built_packages(
        self,
        task_id: str,
        *,
        prune_superseded: bool = True,
    ) -> dict[str, Any]:
        """Promote newly compiled package tarballs from the session build_root into host build/packages/."""
        ws_root = self.config.workspace.workspace_root.resolve()
        host_build = (ws_root / "build").resolve()
        host_pkgs = host_build / "packages"
        info = self._worktrees.get(task_id)
        if task_id in self._direct_tasks or (
            info is not None and Path(info.root_path).resolve() == ws_root
        ):
            return {"promoted": [], "pruned": [], "errors": []}

        candidates = (
            [Path(info.build_root)]
            if info is not None
            else [self._task_build_root(task_id), self._fallback_build_root(task_id)]
        )
        src_pkgs: Path | None = None
        for cand in candidates:
            if cand.resolve() == host_build:
                return {"promoted": [], "pruned": [], "errors": []}
            p = cand / "packages"
            if p.is_dir():
                src_pkgs = p
                break
        if src_pkgs is None:
            return {"promoted": [], "pruned": [], "errors": []}

        return await asyncio.to_thread(
            _promote_built_packages_sync,
            src_pkgs,
            host_pkgs,
            prune_superseded,
        )

    async def cleanup_worktree(
        self,
        task_id: str,
        *,
        delete_branch: bool = True,
        delete_remote_branch: bool = True,
    ) -> None:
        is_direct = task_id in self._direct_tasks
        self._direct_tasks.discard(task_id)
        info = self._worktrees.pop(task_id, None)
        ws_root = self.config.workspace.workspace_root.resolve()
        if is_direct or (info and Path(info.root_path).resolve() == ws_root):
            return
        wt_root = Path(info.root_path) if info else self._task_root(task_id)
        build_root = Path(info.build_root) if info else self._task_build_root(task_id)
        branch_name = info.branch_name if info else default_branch_name(task_id)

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
                    if delete_remote_branch:
                        rc_rem, _, _ = await _run_cmd(
                            ["git", "-C", str(src_repo), "rev-parse", "--verify", f"refs/remotes/origin/{branch_name}"]
                        )
                        if rc_rem == 0:
                            await _run_cmd(
                                ["git", "-C", str(src_repo), "push", "origin", "--delete", branch_name]
                            )

        if wt_root.exists():
            shutil.rmtree(wt_root, ignore_errors=True)
        for candidate_build in (build_root, self._fallback_build_root(task_id)):
            if candidate_build.exists():
                shutil.rmtree(candidate_build, ignore_errors=True)

