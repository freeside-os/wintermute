"""Unit tests for leak-proof multi-repo worktree isolation and git --no-gpg-sign commits."""

import subprocess
from pathlib import Path

import pytest

from app.adapters.outbound.worktree_manager import WorktreeManagerAdapter
from app.bootstrap.config import load_config


def _init_git_repo(repo_dir: Path, filename: str, content: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@freeside.local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Freeside Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


@pytest.mark.asyncio
async def test_lazy_worktree_materialization_diff_and_commit(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / ".gitignore").write_text(".wintermute/\n", encoding="utf-8")
    _init_git_repo(ws / "packages", "README.md", "packages\n")
    _init_git_repo(ws / "straylight", "Cargo.toml", "[package]\nname='straylight'\n")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
    wt = WorktreeManagerAdapter(config=cfg)

    info = await wt.ensure_worktree("task_iso")
    assert "packages" in info.symlinked_sub_repos
    assert "straylight" in info.symlinked_sub_repos
    assert Path(info.build_root) == ws / "build" / "workspace" / "task_iso"
    assert (Path(info.root_path) / ".gitignore").is_file()
    assert not (Path(info.root_path) / ".gitignore").is_symlink()

    # Materialize packages before editing/building
    info = await wt.ensure_materialized("task_iso", ["packages"])
    assert "packages" in info.materialized_sub_repos
    assert "packages" not in info.symlinked_sub_repos
    assert not (Path(info.root_path) / "packages").is_symlink()
    assert (Path(info.root_path) / "straylight").is_symlink()

    # Edit file inside materialized worktree; main workspace stays untouched
    target_file = Path(info.root_path) / "packages" / "README.md"
    target_file.write_text("packages updated in worktree\n", encoding="utf-8")
    assert (ws / "packages" / "README.md").read_text(encoding="utf-8") == "packages\n"

    diff = await wt.get_git_diff("task_iso", ["packages"])
    assert "packages updated in worktree" in diff

    sha = await wt.commit_changes("task_iso", "wintermute(packages): test commit", ["packages"])
    assert sha is not None and len(sha) >= 7

    await wt.cleanup_worktree("task_iso")
    assert not Path(info.root_path).exists()


@pytest.mark.asyncio
async def test_build_root_falls_back_to_wintermute_builds_when_unwritable(tmp_path: Path):
    ws = tmp_path / "ws"
    _init_git_repo(ws / "wintermute", "pyproject.toml", "[project]\nname='wintermute'\n")
    unwritable_parent = ws / "build" / "workspace"
    unwritable_parent.mkdir(parents=True, exist_ok=True)
    unwritable_parent.chmod(0o555)

    try:
        default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
        cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
        wt = WorktreeManagerAdapter(config=cfg)

        info = await wt.ensure_worktree("task_perm")
        assert Path(info.build_root) == cfg.workspace.worktrees_dir.parent / "builds" / "task_perm"
        assert (Path(info.build_root) / "packages").is_dir()

        await wt.cleanup_worktree("task_perm")
        assert not Path(info.build_root).exists()
    finally:
        unwritable_parent.chmod(0o755)


@pytest.mark.asyncio
async def test_worktree_provisions_shared_sandbox_and_build_symlinks(tmp_path: Path):
    ws = tmp_path / "ws"
    _init_git_repo(ws / "packages", "README.md", "packages\n")
    host_build = ws / "build"
    (host_build / "packages").mkdir(parents=True, exist_ok=True)
    (host_build / "sandbox-root.tgz").write_bytes(b"sandbox-bytes")
    (host_build / "straylight").write_text("#!/bin/sh\n", encoding="utf-8")
    (host_build / "fstools").write_text("#!/bin/sh\n", encoding="utf-8")
    (host_build / "packages" / "musl-1.2.5.tar.gz").write_bytes(b"musl-pkg")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
    wt = WorktreeManagerAdapter(config=cfg)

    # Pre-seed a stale dangling host symlink in build_root/packages to verify self-healing
    stale_dir = ws / "build" / "workspace" / "task_sandbox_link" / "packages"
    stale_dir.mkdir(parents=True, exist_ok=True)
    (stale_dir / "musl-1.2.5.tar.gz").symlink_to("/nonexistent/host/musl-1.2.5.tar.gz")

    info = await wt.ensure_worktree("task_sandbox_link")
    wt_root = Path(info.root_path)
    build_root = Path(info.build_root)

    # Worktree root has a `build` symlink pointing to the task's build_root
    assert (wt_root / "build").is_symlink()
    assert (wt_root / "build").resolve() == build_root.resolve()

    # Shared host build artifacts are symlinked; package tarballs are hardlinked (not symlinked)
    assert (build_root / "sandbox-root.tgz").is_symlink()
    assert (build_root / "sandbox-root.tgz").read_bytes() == b"sandbox-bytes"
    assert (build_root / "straylight").is_symlink()
    assert (build_root / "fstools").is_symlink()
    pkg_tar_dst = build_root / "packages" / "musl-1.2.5.tar.gz"
    assert pkg_tar_dst.exists()
    assert not pkg_tar_dst.is_symlink()
    assert pkg_tar_dst.stat().st_ino == (host_build / "packages" / "musl-1.2.5.tar.gz").stat().st_ino

    # Cleanup removes the task worktree & build_root without deleting host artifacts
    await wt.cleanup_worktree("task_sandbox_link")
    assert not wt_root.exists()
    assert not build_root.exists()
    assert (host_build / "sandbox-root.tgz").read_bytes() == b"sandbox-bytes"
    assert (host_build / "packages" / "musl-1.2.5.tar.gz").read_bytes() == b"musl-pkg"


@pytest.mark.asyncio
async def test_worktree_provisions_daemons_and_copies_meta_tomls(tmp_path: Path):
    ws = tmp_path / "ws"
    _init_git_repo(ws / "packages", "README.md", "packages\n")
    host_build = ws / "build"
    (host_build / "meta").mkdir(parents=True, exist_ok=True)
    (host_build / "straylightd").write_text("#!/bin/sh\n", encoding="utf-8")
    (host_build / "straylight-registry").write_text("#!/bin/sh\n", encoding="utf-8")
    (host_build / "meta" / "host-tools-info.toml").write_text("[tools.straylight]\n", encoding="utf-8")
    (host_build / "meta" / "packages-info.toml").write_text("[packages.zsh]\n", encoding="utf-8")

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=ws, default_toml_path=default_toml)
    wt = WorktreeManagerAdapter(config=cfg)

    info = await wt.ensure_worktree("task_meta")
    build_root = Path(info.build_root)

    assert (build_root / "straylightd").is_symlink()
    assert (build_root / "straylight-registry").is_symlink()
    meta_dst = build_root / "meta" / "packages-info.toml"
    assert meta_dst.is_file() and not meta_dst.is_symlink()
    assert (build_root / "meta" / "host-tools-info.toml").read_text(encoding="utf-8") == "[tools.straylight]\n"

    # Worktree-local metadata edits must not mutate host build/meta or get overwritten on re-ensure
    meta_dst.write_text("[packages.zsh]\nlocal = true\n", encoding="utf-8")
    await wt.ensure_worktree("task_meta")
    assert meta_dst.read_text(encoding="utf-8") == "[packages.zsh]\nlocal = true\n"
    assert (host_build / "meta" / "packages-info.toml").read_text(encoding="utf-8") == "[packages.zsh]\n"

    await wt.cleanup_worktree("task_meta")


