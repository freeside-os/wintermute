"""Shared helpers for invoking `fstools` and `rig` JSON subcommands from Wintermute."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.adapters.outbound._subprocess import run_subprocess


def resolve_packages_output_dir(workspace_root: Path) -> Path:
    env_out = os.environ.get("STRAYLIGHT_BUILDER_OUTPUT_ROOT", "").strip()
    if env_out:
        return Path(env_out)
    return workspace_root / "build" / "packages"


def resolve_packages_src_dir(workspace_root: Path) -> Path:
    env_pkgs = os.environ.get("STRAYLIGHT_PACKAGES_ROOT", "").strip()
    if env_pkgs:
        return Path(env_pkgs)
    return workspace_root / "packages"


def resolve_fstools_cmd(workspace_root: Path) -> list[str]:
    """Resolve the `fstools` CLI invocation prefix (`build/fstools` -> `uv run` -> PATH)."""
    fstools_bin = workspace_root / "build" / "fstools"
    fstools_dir = workspace_root / "fstools"
    if fstools_bin.is_file() and os.access(fstools_bin, os.X_OK):
        return [str(fstools_bin)]
    if shutil.which("uv") and fstools_dir.is_dir():
        return ["uv", "run", "--directory", str(fstools_dir), "fstools"]
    if shutil.which("fstools"):
        return ["fstools"]
    # Fallback to sibling repo checkout when running tests against a temp workspace.
    sibling_fstools = Path(__file__).resolve().parents[4] / "fstools"
    if shutil.which("uv") and sibling_fstools.is_dir():
        return ["uv", "run", "--directory", str(sibling_fstools), "fstools"]
    raise RuntimeError("fstools binary not found.")


def fstools_env(workspace_root: Path) -> dict[str, str]:
    packages_dir = resolve_packages_src_dir(workspace_root)
    output_dir = resolve_packages_output_dir(workspace_root)
    build_dir = output_dir.parent
    env = dict(os.environ)
    env["FSTOOLS_PACKAGES_DIR"] = str(packages_dir)
    env["FSTOOLS_BUILD_DIR"] = str(build_dir)
    env["FSTOOLS_OUTPUT_DIR"] = str(output_dir)
    env.setdefault("STRAYLIGHT_PACKAGES_ROOT", str(packages_dir))
    return env


def resolve_rig_cmd(workspace_root: Path) -> list[str]:
    """Resolve the `rig` CLI invocation prefix (`rig` on PATH -> `uv run --project`)."""
    rig_bin = shutil.which("rig")
    if rig_bin:
        return [rig_bin]
    rig_dir = workspace_root / "rig"
    if shutil.which("uv") and rig_dir.is_dir():
        return ["uv", "run", "--project", str(rig_dir), "rig"]
    raise RuntimeError("rig binary not found.")


async def run_fstools_json(
    workspace_root: Path,
    args: Sequence[str],
    *,
    timeout: float = 30.0,
    runner: Any = None,
) -> dict[str, Any]:
    """Run an `fstools` subcommand returning JSON stdout."""
    cmd = [*resolve_fstools_cmd(workspace_root), *args]
    exec_fn = runner or run_subprocess
    rc, out, err = await exec_fn(
        cmd,
        cwd=workspace_root,
        env=fstools_env(workspace_root),
        timeout=timeout,
    )
    if rc != 0:
        raise RuntimeError(f"fstools {' '.join(args)} failed (exit {rc}): {err.strip() or out.strip()}")
    try:
        parsed = json.loads(out) if out.strip() else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"fstools {' '.join(args)} returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"fstools {' '.join(args)} returned non-object JSON payload.")
    return parsed
