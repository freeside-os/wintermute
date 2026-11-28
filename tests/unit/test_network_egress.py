"""Unit tests for host-side NetworkEgressClient domain policy and audit logging."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.adapters.outbound.network_client import NetworkEgressClient
from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.bootstrap.config import load_config
from app.domain.models import Task


@pytest.mark.asyncio
async def test_network_egress_client_logs_requests_and_enforces_domain_lists(
    tmp_path: Path,
) -> None:
    default_toml = Path(__file__).resolve().parents[3] / "wintermute" / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=cfg.workspace.db_path)
    await storage.initialize()
    await storage.upsert_task(
        Task(id="session_net1", title="Net test", prompt="Check upstream")
    )

    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, text="v1.2.3 release notes")

    transport = httpx.MockTransport(_handler)
    client = NetworkEgressClient(config=cfg, storage=storage, transport=transport)

    events_seen: list[tuple[str, dict]] = []
    out = await client.fetch(
        "https://127.0.0.1/releases",
        task_id="session_net1",
        event_callback=lambda et, payload: events_seen.append((et, payload)),
    )
    assert out.startswith("[OK 200] https://127.0.0.1/releases")
    assert "v1.2.3 release notes" in out
    assert seen_urls == ["https://127.0.0.1/releases"]
    assert any(et == "NETWORK_EGRESS" for et, _ in events_seen)

    db_events = await storage.list_events("session_net1")
    net_evts = [e for e in db_events if e.event_type == "NETWORK_EGRESS"]
    assert len(net_evts) == 1
    assert net_evts[0].metadata["http.host"] == "127.0.0.1"
    assert net_evts[0].metadata["net.peer.port"] == 443
    assert net_evts[0].metadata["http.status_code"] == 200
    assert net_evts[0].metadata["http.response_bytes"] == len(b"v1.2.3 release notes")
    assert "duration_ms" in net_evts[0].metadata

    # Non-HTTP schemes are rejected before transport
    bad_scheme = await client.fetch("file:///etc/passwd", task_id="session_net1")
    assert bad_scheme.startswith("[FAILED]")
    assert len(seen_urls) == 1

    # Configure denied_domains and allowed_domains via override
    override_toml = tmp_path / ".wintermute" / "config.toml"
    override_toml.parent.mkdir(parents=True, exist_ok=True)
    override_toml.write_text(
        '[network]\nallowed_domains = ["kernel.org", "*.github.com"]\n'
        'denied_domains = ["evil.github.com"]\n',
        encoding="utf-8",
    )
    cfg.reload()

    blocked_denied = await client.fetch(
        "https://evil.github.com/payload", task_id="session_net1"
    )
    assert blocked_denied.startswith("[BLOCKED]")
    assert "denied_domains" in blocked_denied

    blocked_unlisted = await client.fetch(
        "https://example.org/index.html", task_id="session_net1"
    )
    assert blocked_unlisted.startswith("[BLOCKED]")
    assert "allowed_domains" in blocked_unlisted

    # Transport was never invoked for blocked requests
    assert len(seen_urls) == 1
    blocked_evts = [
        e
        for e in await storage.list_events("session_net1")
        if e.event_type == "NETWORK_EGRESS_BLOCKED"
    ]
    assert len(blocked_evts) == 2

    # Allowed subdomain passes policy
    ok_sub = await client.fetch("https://api.github.com/repos", task_id="session_net1")
    assert ok_sub.startswith("[OK 200]")
    assert len(seen_urls) == 2
