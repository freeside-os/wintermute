"""Multiplexed async JSON-RPC 2.0 stdio MCP client for fsdev."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def list_tools_sync(
    fsdev_bin: str,
    workspace_root: Path,
    *,
    timeout: float = 15.0,
) -> list[dict[str, Any]] | None:
    """Perform a synchronous initialize + tools/list handshake against `fsdev mcp`."""
    payload = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    )
    try:
        proc = subprocess.run(
            [fsdev_bin, "--workspace", str(workspace_root), "mcp"],
            cwd=str(workspace_root),
            input=payload,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("id") == 2 and isinstance(msg.get("result"), dict):
            tools = msg["result"].get("tools")
            return tools if isinstance(tools, list) else None
    return None


class StdioMcpClient:
    """Persistent multiplexed stdio MCP client with stderr draining and cancellation support."""

    def __init__(self, command: list[str], cwd: Path) -> None:
        self.command = command
        self.cwd = cwd
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_id = 1
        self._write_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._initialized = False

    async def connect(self) -> None:
        async with self._connect_lock:
            if self._proc is not None and self._proc.returncode is None and self._initialized:
                return
            await self.close()
            self._proc = await asyncio.create_subprocess_exec(
                *self.command,
                cwd=str(self.cwd),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._reader_task = asyncio.create_task(self._read_loop())
            self._stderr_task = asyncio.create_task(self._drain_stderr())
            await self._request("initialize", {})
            await self._notify("notifications/initialized", {})
            self._initialized = True

    async def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                raw = await self._proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    logger.debug("fsdev mcp stderr: %s", line)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                req_id = msg.get("id")
                if req_id is not None and req_id in self._pending:
                    fut = self._pending.pop(req_id)
                    if not fut.done():
                        fut.set_result(msg)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError("MCP stdio server closed"))
            self._pending.clear()

    async def _write_json(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise ConnectionError("MCP stdio server is not connected")
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write_json({"jsonrpc": "2.0", "method": method, "params": params})

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._write_json(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            )
            msg = await fut
        except asyncio.CancelledError:
            self._pending.pop(req_id, None)
            with contextlib.suppress(Exception):
                await self._notify("notifications/cancelled", {"requestId": req_id})
            raise
        if "error" in msg:
            err = msg["error"]
            raise RuntimeError(f"MCP error {err.get('code')}: {err.get('message')}")
        return msg.get("result") or {}

    async def list_tools(self) -> list[dict[str, Any]]:
        await self.connect()
        res = await self._request("tools/list", {})
        tools = res.get("tools")
        return tools if isinstance(tools, list) else []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        await self.connect()
        res = await self._request("tools/call", {"name": name, "arguments": arguments})
        is_error = bool(res.get("isError", False))
        parts = [
            str(item.get("text") or "")
            for item in res.get("content", [])
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return (not is_error), "\n".join(p for p in parts if p)

    def terminate_sync(self) -> None:
        """Best-effort synchronous process termination for shutdown hooks."""
        self._initialized = False
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        self._reader_task = None
        self._stderr_task = None
        if self._proc is not None:
            if self._proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    self._proc.terminate()
            self._proc = None

    async def close(self) -> None:
        self._initialized = False
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._reader_task = None
        self._stderr_task = None
        if self._proc is not None:
            if self._proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        self._proc.kill()
                    await self._proc.wait()
            self._proc = None
