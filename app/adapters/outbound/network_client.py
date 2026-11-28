"""Audited host-side HTTP egress client with domain policy and OpenTelemetry/SQLite logging."""

from __future__ import annotations

import fnmatch
import socket
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
from opentelemetry import trace

from app.application.ports import EventCallback, StoragePort
from app.bootstrap.config import WintermuteConfig
from app.domain.models import TaskEvent, new_id
from app.domain.text_compaction import compact_command_output


def _matches_domain(host: str, pattern: str) -> bool:
    clean_pat = pattern.strip().lower().rstrip(".")
    if not clean_pat:
        return False
    if clean_pat.startswith("*."):
        suffix = clean_pat[1:]  # ".example.com"
        return host == clean_pat[2:] or host.endswith(suffix)
    if any(ch in clean_pat for ch in "*?["):
        return fnmatch.fnmatchcase(host, clean_pat)
    return host == clean_pat or host.endswith(f".{clean_pat}")


def _resolve_peer(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if infos:
            return str(infos[0][4][0])
    except OSError:
        pass
    return "unresolved"


@dataclass(slots=True)
class NetworkEgressClient:
    """Host-side HTTP client enforcing `[network]` domain rules and auditing all egress."""

    config: WintermuteConfig
    storage: StoragePort | None = None
    transport: httpx.AsyncBaseTransport | None = None

    def is_domain_allowed(self, host: str) -> tuple[bool, str]:
        h = host.strip().lower().rstrip(".")
        if not h:
            return False, "empty hostname"
        net = self.config.network
        for pat in net.denied_domains:
            if _matches_domain(h, pat):
                return False, f"host '{h}' matches denied_domains"
        if net.allowed_domains:
            if not any(_matches_domain(h, pat) for pat in net.allowed_domains):
                return False, f"host '{h}' is not in allowed_domains"
        return True, ""

    async def _record_event(
        self,
        *,
        task_id: str | None,
        event_type: str,
        content: str,
        metadata: dict[str, Any],
        otel_name: str,
        event_callback: EventCallback | None,
    ) -> None:
        span = trace.get_current_span()
        if span.is_recording():
            span.add_event(otel_name, metadata)
        if self.storage is not None and task_id:
            await self.storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task_id,
                    source="http_egress",
                    event_type=event_type,
                    content=content,
                    metadata=metadata,
                )
            )
        if event_callback is not None:
            event_callback(event_type, {"content": content, **metadata})

    async def fetch(
        self,
        url: str,
        *,
        task_id: str | None = None,
        max_chars: int = 8_000,
        event_callback: EventCallback | None = None,
    ) -> str:
        raw_url = url.strip()
        parsed = urlparse(raw_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return f"[FAILED] Invalid URL (only http/https URLs are permitted): {raw_url}"

        host = parsed.hostname.lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)

        if not self.config.network.enabled:
            reason = "Outbound network access is disabled in wintermute.toml."
            await self._record_event(
                task_id=task_id,
                event_type="NETWORK_EGRESS_BLOCKED",
                content=f"BLOCKED GET {host}:{port} — {reason}",
                metadata={"http.host": host, "net.peer.port": port, "reason": reason},
                otel_name="network.egress.blocked",
                event_callback=event_callback,
            )
            return f"[BLOCKED] {reason}"

        allowed, deny_reason = self.is_domain_allowed(host)
        if not allowed:
            await self._record_event(
                task_id=task_id,
                event_type="NETWORK_EGRESS_BLOCKED",
                content=f"BLOCKED GET {host}:{port} — {deny_reason}",
                metadata={"http.host": host, "net.peer.port": port, "reason": deny_reason},
                otel_name="network.egress.blocked",
                event_callback=event_callback,
            )
            return f"[BLOCKED] {deny_reason}"

        hook_records: list[dict[str, Any]] = []
        t0 = time.perf_counter()

        async def _on_response(response: httpx.Response) -> None:
            req = response.request
            req_host = (req.url.host or host).lower()
            req_port = req.url.port or (443 if req.url.scheme == "https" else 80)
            resolved_ip = "unresolved"
            stream = response.extensions.get("network_stream")
            if stream is not None and hasattr(stream, "get_extra_info"):
                try:
                    peername = stream.get_extra_info("peername")
                    if isinstance(peername, tuple) and len(peername) >= 2:
                        resolved_ip = str(peername[0])
                        req_port = int(peername[1])
                except Exception:
                    pass
            if resolved_ip == "unresolved":
                resolved_ip = _resolve_peer(req_host, req_port)

            await response.aread()
            nbytes = len(response.content)
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            hook_records.append(
                {
                    "http.method": req.method,
                    "http.host": req_host,
                    "net.peer.ip": resolved_ip,
                    "net.peer.port": req_port,
                    "http.status_code": response.status_code,
                    "http.response_bytes": nbytes,
                    "duration_ms": duration_ms,
                }
            )

        client_kwargs: dict[str, Any] = {
            "timeout": self.config.network.timeout_seconds,
            "follow_redirects": True,
            "event_hooks": {"response": [_on_response]},
        }
        if self.transport is not None:
            client_kwargs["transport"] = self.transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await client.get(raw_url)
        except httpx.HTTPError as exc:
            resolved_ip = _resolve_peer(host, port)
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            await self._record_event(
                task_id=task_id,
                event_type="NETWORK_EGRESS",
                content=f"GET {host} ({resolved_ip}:{port}) -> ERROR ({exc})",
                metadata={
                    "http.method": "GET",
                    "http.host": host,
                    "net.peer.ip": resolved_ip,
                    "net.peer.port": port,
                    "error": str(exc)[:300],
                    "duration_ms": duration_ms,
                },
                otel_name="network.egress",
                event_callback=event_callback,
            )
            return f"[FAILED] {exc}"

        for rec in hook_records:
            await self._record_event(
                task_id=task_id,
                event_type="NETWORK_EGRESS",
                content=(
                    f"{rec['http.method']} {rec['http.host']} "
                    f"({rec['net.peer.ip']}:{rec['net.peer.port']}) -> "
                    f"{rec['http.status_code']} ({rec['http.response_bytes']} bytes)"
                ),
                metadata=rec,
                otel_name="network.egress",
                event_callback=event_callback,
            )

        max_bytes = max(1024, int(self.config.network.max_response_bytes))
        raw_bytes = response.content[:max_bytes]
        encoding = response.encoding or "utf-8"
        body_text = raw_bytes.decode(encoding, errors="replace")
        compacted = compact_command_output(body_text, max_chars=max_chars)
        final_url = str(response.url)
        tag = f"[OK {response.status_code}]" if response.status_code < 400 else f"[HTTP {response.status_code}]"
        return f"{tag} {final_url}\n{compacted}".strip()
