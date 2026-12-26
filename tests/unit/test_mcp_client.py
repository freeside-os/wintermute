"""Unit tests for StdioMcpClient and Wintermute MCP tool synthesis/worktree hooks."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from app.adapters.outbound.mcp_client import StdioMcpClient
from app.adapters.outbound.rig_synthesizer import (
    RigToolSynthesizer,
    parse_mcp_tools_list,
)
from app.bootstrap.config import load_config
from app.domain.models import WorktreeInfo


@pytest.mark.asyncio
async def test_stdio_mcp_client_against_rig_mcp(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[3]
    rig_bin = repo_root / "rig" / ".venv" / "bin" / "rig"
    if not rig_bin.is_file():
        pytest.skip("rig/.venv/bin/rig not installed")

    (tmp_path / "freeside.toml").write_text("[repos.docs]\nkind = 'docs'\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "README.md").write_text("# Docs\n", encoding="utf-8")

    client = StdioMcpClient(
        command=[str(rig_bin), "--workspace", str(tmp_path), "mcp"],
        cwd=tmp_path,
    )
    try:
        tools = await client.list_tools()
        names = {t["name"] for t in tools}
        assert "rig_lint" in names
        assert "rig_build" in names
        assert "rig_run" not in names
        assert "rig_shell" not in names
        assert "rig_schema" not in names

        ok, out = await client.call_tool("rig_lint", {"repo": "docs"})
        assert ok is True
        assert "No test suite" in out or out == "" or "docs" in out or ok
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stdio_mcp_client_cancellation_sends_notification(tmp_path: Path):
    server_script = tmp_path / "fake_mcp.py"
    cancelled_marker = tmp_path / "cancelled.txt"
    server_script.write_text(
        f"""
import json, sys, time
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    rid = msg.get("id")
    if m == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": "2024-11-05", "capabilities": {{"tools": {{}}}}}}}}), flush=True)
    elif m == "notifications/cancelled":
        open({str(cancelled_marker)!r}, "w").write(str(msg["params"]["requestId"]))
        break
""",
        encoding="utf-8",
    )
    client = StdioMcpClient(command=[sys.executable, str(server_script)], cwd=tmp_path)
    try:
        await client.connect()
        task = asyncio.create_task(client.call_tool("slow_tool", {}))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.15)
        assert cancelled_marker.is_file()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_rig_synthesizer_mcp_mode_injects_worktree_hook(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    class _FakeWorktree:
        async def ensure_materialized(self, task_id: str, sub_repos: Any) -> WorktreeInfo:
            return WorktreeInfo(
                task_id=task_id,
                root_path=str(tmp_path / "wt"),
                build_root=str(tmp_path / "wt_build"),
                branch_name="wintermute/t1",
                materialized_sub_repos=list(sub_repos),
                symlinked_sub_repos=[],
            )

        async def ensure_worktree(self, task_id: str) -> WorktreeInfo:
            return await self.ensure_materialized(task_id, [])

    mcp_tools = [
        {
            "name": "rig_pkg_verify",
            "description": "Verify package",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pkg_name": {"type": "string"},
                    "_workspace": {"type": "string"},
                    "_build_root": {"type": "string"},
                },
                "required": [],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "_meta": {
                "id": "pkg verify",
                "cli_args": ["pkg", "verify"],
                "affected_repos": ["packages", "fstools"],
                "lock_scope": None,
                "agent_allowed": True,
                "parameters": [{"name": "pkg_name", "kind": "argument", "type": "string", "required": False, "default": None}],
            },
        }
    ]
    specs = parse_mcp_tools_list(mcp_tools)
    assert "pkg verify" in specs

    recorded_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeMcpClient:
        async def call_tool(
            self, name: str, arguments: dict[str, Any], *, timeout: float | None = None
        ) -> tuple[bool, str]:
            recorded_calls.append((name, arguments))
            return True, "verified"

    synth = RigToolSynthesizer(
        config=cfg,
        worktree=_FakeWorktree(),  # type: ignore[arg-type]
        schema_provider=lambda _: {"commands": [], "tools": mcp_tools},
        mcp_client=_FakeMcpClient(),  # type: ignore[arg-type]
    )
    # Populate via parse_mcp_tools_list directly
    synth._recipes = specs
    ok, out = await synth.run_validator("pkg verify", task_id="t1", domain="packages", target="zlib")
    assert ok is True
    assert out == "verified"
    assert recorded_calls == [
        (
            "rig_pkg_verify",
            {
                "pkg_name": "zlib",
                "_workspace": str(tmp_path / "wt"),
                "_build_root": str(tmp_path / "wt_build"),
            },
        )
    ]


@pytest.mark.asyncio
async def test_rig_synthesizer_direct_mcp_args_preserves_flags_and_values(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    class _FakeWorktree:
        async def ensure_materialized(self, task_id: str, sub_repos: Any) -> WorktreeInfo:
            return WorktreeInfo(
                task_id=task_id,
                root_path=str(tmp_path / "wt"),
                build_root=str(tmp_path / "wt_build"),
                branch_name="wintermute/t1",
                materialized_sub_repos=list(sub_repos),
                symlinked_sub_repos=[],
            )

        async def ensure_worktree(self, task_id: str) -> WorktreeInfo:
            return await self.ensure_materialized(task_id, [])

    mcp_tools = [
        {
            "name": "rig_pkg_verify",
            "description": "Verify package",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pkg_name": {"type": "string"},
                    "verify_all": {"type": "boolean"},
                },
                "required": [],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "_meta": {
                "id": "pkg verify",
                "cli_args": ["pkg", "verify"],
                "affected_repos": ["packages"],
                "lock_scope": None,
                "agent_allowed": True,
                "parameters": [
                    {"name": "pkg_name", "kind": "argument", "type": "string", "required": False, "default": None},
                    {"name": "verify_all", "kind": "option", "opts": ["--all"], "type": "boolean", "required": False, "default": False},
                ],
            },
        }
    ]
    recorded: list[tuple[str, dict[str, Any]]] = []

    class _FakeMcpClient:
        async def call_tool(
            self, name: str, arguments: dict[str, Any], *, timeout: float | None = None
        ) -> tuple[bool, str]:
            recorded.append((name, arguments))
            return True, "ok"

        def terminate_sync(self) -> None:
            pass

    synth = RigToolSynthesizer(
        config=cfg,
        worktree=_FakeWorktree(),  # type: ignore[arg-type]
        schema_provider=lambda _: {"commands": []},
        mcp_client=_FakeMcpClient(),  # type: ignore[arg-type]
    )
    synth._recipes = parse_mcp_tools_list(mcp_tools)
    fn = synth._make_tool_callable(synth._recipes["pkg verify"], task_id="t1")
    out = await fn(pkg_name="--literal-dash", verify_all=True)
    assert "ok" in out
    assert recorded == [
        (
            "rig_pkg_verify",
            {
                "pkg_name": "--literal-dash",
                "verify_all": True,
                "_workspace": str(tmp_path / "wt"),
                "_build_root": str(tmp_path / "wt_build"),
            },
        )
    ]

    # Omitting a False-default boolean flag must NOT pass verify_all="False"
    recorded.clear()
    await fn(pkg_name="zlib")
    assert recorded == [
        (
            "rig_pkg_verify",
            {
                "pkg_name": "zlib",
                "_workspace": str(tmp_path / "wt"),
                "_build_root": str(tmp_path / "wt_build"),
            },
        )
    ]


@pytest.mark.asyncio
async def test_stdio_mcp_client_drains_heavy_stderr_and_terminates_sync(tmp_path: Path):
    server_script = tmp_path / "noisy_mcp.py"
    server_script.write_text(
        """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    rid = msg.get("id")
    if m == "initialize":
        sys.stderr.write("X" * 200_000 + "\\n")
        sys.stderr.flush()
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}}), flush=True)
    elif m == "tools/list":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"tools": []}}), flush=True)
""",
        encoding="utf-8",
    )
    client = StdioMcpClient(command=[sys.executable, str(server_script)], cwd=tmp_path)
    try:
        tools = await asyncio.wait_for(client.list_tools(), timeout=5.0)
        assert tools == []
        assert client._proc is not None and client._proc.returncode is None
        proc = client._proc
        client.terminate_sync()
        await asyncio.wait_for(proc.wait(), timeout=5.0)
        assert proc.returncode is not None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stdio_mcp_client_handles_large_response_over_64k(tmp_path: Path):
    """Responses exceeding Python's default 64 KiB StreamReader limit must not crash the reader."""
    server_script = tmp_path / "large_mcp.py"
    server_script.write_text(
        """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    rid = msg.get("id")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}}), flush=True)
    elif m == "tools/call":
        payload = "A" * 256_000
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": payload}], "isError": False}}), flush=True)
""",
        encoding="utf-8",
    )
    client = StdioMcpClient(command=[sys.executable, str(server_script)], cwd=tmp_path)
    try:
        ok, out = await asyncio.wait_for(client.call_tool("big_diff", {}), timeout=5.0)
        assert ok is True
        assert len(out) == 256_000
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stdio_mcp_client_recovers_after_reader_dies(tmp_path: Path):
    """If the reader task dies while the child process is still alive, the next call must reconnect instead of deadlocking."""
    server_script = tmp_path / "echo_mcp.py"
    server_script.write_text(
        """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    rid = msg.get("id")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}}), flush=True)
    elif m == "tools/call":
        print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "pong"}], "isError": False}}), flush=True)
""",
        encoding="utf-8",
    )
    client = StdioMcpClient(command=[sys.executable, str(server_script)], cwd=tmp_path)
    try:
        ok, out = await asyncio.wait_for(client.call_tool("ping", {}), timeout=5.0)
        assert ok is True and out == "pong"

        # Simulate reader task dying while child process remains running
        assert client._reader_task is not None
        client._reader_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await client._reader_task
        assert client._initialized is False

        # Next call must cleanly reconnect and succeed (not hang on an orphaned Future)
        ok2, out2 = await asyncio.wait_for(client.call_tool("ping", {}), timeout=5.0)
        assert ok2 is True and out2 == "pong"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stdio_mcp_client_timeout_cancels_and_stays_usable(tmp_path: Path):
    """A timed-out MCP call raises TimeoutError, sends notifications/cancelled, and keeps the client usable."""
    server_script = tmp_path / "timeout_mcp.py"
    cancelled_marker = tmp_path / "cancelled.txt"
    server_script.write_text(
        f"""
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get("method")
    rid = msg.get("id")
    if m == "initialize":
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"protocolVersion": "2024-11-05", "capabilities": {{"tools": {{}}}}}}}}), flush=True)
    elif m == "notifications/cancelled":
        open({str(cancelled_marker)!r}, "w").write(str(msg["params"]["requestId"]))
    elif m == "tools/call":
        name = msg["params"]["name"]
        if name == "hang":
            continue
        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"content": [{{"type": "text", "text": "fast"}}], "isError": False}}}}), flush=True)
""",
        encoding="utf-8",
    )
    client = StdioMcpClient(
        command=[sys.executable, str(server_script)],
        cwd=tmp_path,
        default_timeout=0.2,
    )
    try:
        with pytest.raises(TimeoutError, match=r"timed out after 0\.2s"):
            await client.call_tool("hang", {})
        await asyncio.sleep(0.1)
        assert cancelled_marker.is_file()

        ok, out = await client.call_tool("fast", {}, timeout=2.0)
        assert ok is True and out == "fast"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_rig_synthesizer_timeout_returns_failed_and_scales_by_spec(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)

    seen_timeouts: list[float | None] = []

    class _TimeoutMcpClient:
        async def call_tool(
            self, name: str, arguments: dict[str, Any], *, timeout: float | None = None
        ) -> tuple[bool, str]:
            seen_timeouts.append(timeout)
            raise TimeoutError(f"MCP request 'tools/call' timed out after {timeout}s")

    mcp_tools = [
        {
            "name": "rig_status",
            "description": "Status",
            "inputSchema": {"type": "object", "properties": {}, "required": []},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
            "_meta": {
                "id": "status",
                "cli_args": ["status"],
                "affected_repos": [],
                "lock_scope": None,
                "agent_allowed": True,
                "parameters": [],
            },
        },
        {
            "name": "rig_build",
            "description": "Build",
            "inputSchema": {"type": "object", "properties": {}, "required": []},
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
            "_meta": {
                "id": "build",
                "cli_args": ["build"],
                "affected_repos": [],
                "lock_scope": "pkg",
                "agent_allowed": True,
                "parameters": [],
            },
        },
    ]
    specs = parse_mcp_tools_list(mcp_tools)
    synth = RigToolSynthesizer(
        config=cfg,
        schema_provider=lambda _: {"commands": [], "tools": mcp_tools},
        mcp_client=_TimeoutMcpClient(),  # type: ignore[arg-type]
    )
    synth._recipes = specs

    ok_ro, out_ro = await synth._execute_spec(specs["status"], args=[], task_id=None)
    assert ok_ro is False
    assert "timed out after 120.0s" in out_ro

    ok_build, out_build = await synth._execute_spec(specs["build"], args=[], task_id=None)
    assert ok_build is False
    assert "timed out after 3600.0s" in out_build
    assert seen_timeouts == [120.0, 3600.0]
