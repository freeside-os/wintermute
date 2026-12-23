"""Shared test helpers for Wintermute unit and integration suites."""

from __future__ import annotations

import asyncio
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_TOML_PATH = Path(__file__).resolve().parents[1] / "wintermute.toml"


def fake_just_dump(_ws: Path | None = None) -> dict[str, Any]:
    """Minimal `just --dump` JSON payload for tests."""
    return {
        "recipes": {},
        "modules": {
            "docs": {
                "recipes": {
                    "lint": {
                        "name": "lint",
                        "doc": "lint",
                        "parameters": [],
                    }
                }
            },
            "git": {
                "recipes": {
                    "status": {
                        "name": "status",
                        "doc": "status",
                        "parameters": [],
                    }
                }
            },
        },
    }


def init_git_repo(path: Path, files: dict[str, str] | None = None) -> None:
    """Initialize a git repo at `path` with an initial commit."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    for rel, content in (files or {"README.md": "init\n"}).items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "--no-gpg-sign", "-m", "initial"],
        cwd=path,
        check=True,
        capture_output=True,
    )


def init_repo_with_origin(
    ws: Path,
    repo_name: str,
    *,
    files: dict[str, str] | None = None,
    remote_url: str = "",
) -> Path:
    """Create a bare origin remote and initialized sub-repo under `ws / repo_name`."""
    origin_dir = ws / "_origins" / f"{repo_name}.git"
    origin_dir.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", str(origin_dir)],
        check=True,
        capture_output=True,
    )
    repo_dir = ws / repo_name
    init_git_repo(repo_dir, files)
    subprocess.run(
        ["git", "remote", "add", "origin", remote_url or str(origin_dir)],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "main"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    return repo_dir


async def get_csrf_headers(client: Any) -> dict[str, str]:
    """Fetch `/sessions` to obtain the CSRF cookie and return `X-CSRF-Token` headers."""
    resp = await client.get("/sessions")
    token = resp.cookies.get("wintermute_csrf") or ""
    if hasattr(token, "value"):
        token = token.value
    return {"X-CSRF-Token": str(token)}


async def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 2.0,
    interval: float = 0.02,
) -> Any:
    """Poll async or sync `predicate` until truthy or `timeout` expires."""
    deadline = time.monotonic() + timeout
    while True:
        val = predicate()
        if asyncio.iscoroutine(val):
            val = await val
        if val:
            return val
        if time.monotonic() >= deadline:
            return val
        await asyncio.sleep(interval)
