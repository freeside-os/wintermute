"""Unit tests for FsdevToolSynthesizer schema parsing, scoping, and build semaphores."""

from pathlib import Path

import pytest

from app.adapters.outbound.fsdev_synthesizer import (
    FsdevToolSynthesizer,
    normalize_package_target,
    parse_fsdev_schema_json,
)
from app.bootstrap.config import load_config
from app.domain.models import AgentRole

SAMPLE_FSDEV_SCHEMA = {
    "version": 1,
    "workspace_root": "/workspace",
    "repos": {"straylight": {"kind": "rust"}, "packages": {"kind": "packages"}},
    "commands": [
        {
            "id": "pkg verify",
            "tool_name": "fsdev_pkg_verify",
            "cli_args": ["pkg", "verify"],
            "description": "Verify package manifest and package.justfile",
            "parameters": [
                {"name": "pkg_name", "kind": "argument", "type": "string", "required": False, "default": None},
                {"name": "verify_all", "kind": "option", "type": "boolean", "required": False, "default": False},
            ],
            "read_only": True,
            "affected_repos": ["packages", "fstools"],
            "lock_scope": None,
            "agent_allowed": True,
        },
        {
            "id": "pkg create",
            "tool_name": "fsdev_pkg_create",
            "cli_args": ["pkg", "create"],
            "description": "Create a new package skeleton",
            "parameters": [
                {"name": "pkg_name", "kind": "argument", "type": "string", "required": True, "default": None},
                {"name": "version", "kind": "option", "type": "string", "required": False, "default": "1.0.0"},
            ],
            "read_only": False,
            "affected_repos": ["packages"],
            "lock_scope": None,
            "agent_allowed": True,
        },
        {
            "id": "pkg build",
            "tool_name": "fsdev_pkg_build",
            "cli_args": ["pkg", "build"],
            "description": "Build a package inside systemd-nspawn",
            "parameters": [
                {"name": "pkg_name", "kind": "argument", "type": "string", "required": False, "default": None},
            ],
            "read_only": False,
            "affected_repos": ["packages", "fstools"],
            "lock_scope": "pkg",
            "agent_allowed": True,
        },
        {
            "id": "sandbox build",
            "tool_name": "fsdev_sandbox_build",
            "cli_args": ["sandbox", "build"],
            "description": "Build compiler sandbox",
            "parameters": [],
            "read_only": False,
            "affected_repos": ["fstools", "packages"],
            "lock_scope": "sandbox",
            "agent_allowed": False,
        },
        {
            "id": "test",
            "tool_name": "fsdev_test",
            "cli_args": ["test"],
            "description": "Run tests for a repo",
            "parameters": [
                {"name": "repo", "kind": "argument", "type": "string", "required": False, "default": None},
            ],
            "read_only": True,
            "affected_repos": [],
            "lock_scope": None,
            "agent_allowed": True,
        },
        {
            "id": "git status",
            "tool_name": "fsdev_git_status",
            "cli_args": ["git", "status"],
            "description": "Show git status across repos",
            "parameters": [],
            "read_only": True,
            "affected_repos": [],
            "lock_scope": None,
            "agent_allowed": True,
        },
    ],
}


def test_fsdev_schema_synthesis_and_role_scoping(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    synth = FsdevToolSynthesizer(config=cfg, schema_provider=lambda _: SAMPLE_FSDEV_SCHEMA)

    specs = synth.discover_recipes()
    assert "pkg create" in specs
    assert specs["pkg verify"].read_only is True
    assert specs["pkg build"].read_only is False
    assert specs["pkg build"].lock_scope == "pkg"
    assert specs["sandbox build"].agent_allowed is False

    # Researcher only sees read-only tools + escalation tool + http_fetch
    researcher_names = {t.__name__ for t in synth.get_tools_for(AgentRole.RESEARCHER)}
    assert researcher_names == {
        "fsdev_pkg_verify",
        "fsdev_test",
        "fsdev_git_status",
        "escalate_to_orchestrator",
        "http_fetch",
    }

    # Blocked agent_allowed=False commands are never exposed to any role
    coder_names = {t.__name__ for t in synth.get_tools_for(AgentRole.JUNIOR_CODER, domain="packages")}
    assert "fsdev_sandbox_build" not in coder_names
    assert "fsdev_pkg_create" in coder_names
    assert "fsdev_pkg_build" in coder_names


@pytest.mark.asyncio
async def test_fsdev_validator_and_non_interactive_env(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    recorded_cmds: list[tuple[list[str], dict[str, str]]] = []

    async def fake_runner(cmd: list[str], cwd: Path, env: dict[str, str]):
        recorded_cmds.append((cmd, env))
        return 0, "ok", ""

    synth = FsdevToolSynthesizer(
        config=cfg,
        schema_provider=lambda _: SAMPLE_FSDEV_SCHEMA,
        command_runner=fake_runner,
    )

    ok, _ = await synth.run_validator("pkg verify", task_id="t1", domain="packages", target="packages/zlib/package.manifest")
    assert ok
    cmd, env = recorded_cmds[-1]
    assert env["FSDEV_NON_INTERACTIVE"] == "1"
    assert "pkg" in cmd and "verify" in cmd and "zlib" in cmd

    # Legacy validator normalization
    ok2, _ = await synth.run_validator("straylight::test", task_id="t1", domain="straylight")
    assert ok2
    cmd2, _ = recorded_cmds[-1]
    assert "test" in cmd2 and "straylight" in cmd2


def test_parse_and_normalize_helpers():
    specs = parse_fsdev_schema_json(SAMPLE_FSDEV_SCHEMA)
    assert len(specs) == len(SAMPLE_FSDEV_SCHEMA["commands"])
    assert normalize_package_target("packages/curl/package.manifest") == "curl"
