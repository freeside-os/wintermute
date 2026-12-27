"""Unit tests for RigToolSynthesizer schema parsing, scoping, and build semaphores."""

from pathlib import Path

import pytest

from app.adapters.outbound.rig_synthesizer import (
    RigToolSynthesizer,
    normalize_package_target,
    parse_rig_schema_json,
)
from app.bootstrap.config import load_config
from app.domain.models import AgentRole

SAMPLE_RIG_SCHEMA = {
    "version": 1,
    "workspace_root": "/workspace",
    "repos": {"straylight": {"kind": "rust"}, "packages": {"kind": "packages"}},
    "commands": [
        {
            "id": "pkg verify",
            "tool_name": "rig_pkg_verify",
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
            "tool_name": "rig_pkg_create",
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
            "tool_name": "rig_pkg_build",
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
            "tool_name": "rig_sandbox_build",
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
            "tool_name": "rig_test",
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
            "tool_name": "rig_git_status",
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


def test_rig_schema_synthesis_and_role_scoping(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    synth = RigToolSynthesizer(config=cfg, schema_provider=lambda _: SAMPLE_RIG_SCHEMA)

    specs = synth.discover_recipes()
    assert "pkg create" in specs
    assert specs["pkg verify"].read_only is True
    assert specs["pkg build"].read_only is False
    assert specs["pkg build"].lock_scope == "pkg"
    assert specs["sandbox build"].agent_allowed is False

    # Researcher only sees read-only tools + escalation tool + http_fetch
    researcher_names = {t.__name__ for t in synth.get_tools_for(AgentRole.RESEARCHER)}
    assert researcher_names == {
        "rig_pkg_verify",
        "rig_test",
        "rig_git_status",
        "escalate_to_orchestrator",
        "http_fetch",
    }

    # Blocked agent_allowed=False commands are never exposed to any role
    coder_names = {t.__name__ for t in synth.get_tools_for(AgentRole.JUNIOR_CODER, domain="packages")}
    assert "rig_sandbox_build" not in coder_names
    assert "rig_pkg_create" in coder_names
    assert "rig_pkg_build" in coder_names


@pytest.mark.asyncio
async def test_rig_validator_and_non_interactive_env(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    recorded_cmds: list[tuple[list[str], dict[str, str]]] = []

    async def fake_runner(cmd: list[str], cwd: Path, env: dict[str, str]):
        recorded_cmds.append((cmd, env))
        return 0, "ok", ""

    synth = RigToolSynthesizer(
        config=cfg,
        schema_provider=lambda _: SAMPLE_RIG_SCHEMA,
        command_runner=fake_runner,
    )

    ok, _ = await synth.run_validator("pkg verify", task_id="t1", domain="packages", target="packages/zlib/package.manifest")
    assert ok
    cmd, env = recorded_cmds[-1]
    assert env["RIG_NON_INTERACTIVE"] == "1"
    assert "pkg" in cmd and "verify" in cmd and "zlib" in cmd

    # Legacy validator normalization
    ok2, _ = await synth.run_validator("straylight::test", task_id="t1", domain="straylight")
    assert ok2
    cmd2, _ = recorded_cmds[-1]
    assert "test" in cmd2 and "straylight" in cmd2


def test_parse_and_normalize_helpers():
    specs = parse_rig_schema_json(SAMPLE_RIG_SCHEMA)
    assert len(specs) == len(SAMPLE_RIG_SCHEMA["commands"])
    assert normalize_package_target("packages/curl/package.manifest") == "curl"


@pytest.mark.asyncio
async def test_execute_spec_forces_no_sandbox_rebuild_for_session_pkg_builds(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    recorded_cmds: list[list[str]] = []

    async def fake_runner(cmd: list[str], cwd: Path, env: dict[str, str]):
        recorded_cmds.append(list(cmd))
        return 0, "ok", ""

    build_schema = {
        "version": 1,
        "workspace_root": str(tmp_path),
        "repos": {"packages": {"kind": "packages"}, "fstools": {"kind": "python-pex"}},
        "commands": [
            {
                "id": "build",
                "tool_name": "rig_build",
                "cli_args": ["build"],
                "description": "Build target",
                "parameters": [
                    {"name": "target", "kind": "argument", "type": "string", "required": False, "default": None},
                    {"name": "pkg_name", "kind": "option", "opts": ["--pkg"], "type": "string", "required": False, "default": None},
                    {"name": "no_sandbox_rebuild", "kind": "option", "opts": ["--no-sandbox-rebuild"], "type": "boolean", "required": False, "default": False},
                ],
                "read_only": False,
                "affected_repos": ["packages"],
                "lock_scope": "pkg",
                "agent_allowed": True,
            }
        ],
    }

    synth = RigToolSynthesizer(
        config=cfg,
        schema_provider=lambda _: build_schema,
        command_runner=fake_runner,
    )
    spec = synth.discover_recipes()["build"]

    # Direct LLM package build inside a session -> injects --no-sandbox-rebuild
    ok, _ = await synth._execute_spec(spec, args=["--pkg", "curl"], mcp_args={"pkg_name": "curl"}, task_id="s1")
    assert ok
    assert "--no-sandbox-rebuild" in recorded_cmds[-1]

    # Host-tool build inside a session -> unchanged
    ok2, _ = await synth._execute_spec(spec, args=["fstools"], mcp_args={"target": "fstools"}, task_id="s1")
    assert ok2
    assert "--no-sandbox-rebuild" not in recorded_cmds[-1]

    # Non-session (host) package build -> unchanged
    ok3, _ = await synth._execute_spec(spec, args=["--pkg", "curl"], mcp_args={"pkg_name": "curl"}, task_id=None)
    assert ok3
    assert "--no-sandbox-rebuild" not in recorded_cmds[-1]
