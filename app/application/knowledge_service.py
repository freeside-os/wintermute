"""Hybrid knowledge base priming, retrieval, and target consolidation service."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.application.ports import StoragePort
from app.bootstrap.config import WintermuteConfig
from app.bootstrap.telemetry import (
    get_tracer,
    record_span_exception,
    wintermute_metrics,
)
from app.domain.cost import (
    CostLedgerEntry,
    ModelPricing,
    TokenUsage,
    compute_deterministic_embedding,
)
from app.domain.models import KnowledgeEntry, new_id

_logger = logging.getLogger(__name__)
_TRIVIAL_NOTE_VALUES = frozenset({"lgtm", "lgtm.", "ok", "done", "no changes needed", ""})

EmbeddingFn = Callable[[str, int], Awaitable[list[float]]]


async def _compute_embedding_with_source(
    text: str,
    dimensions: int = 768,
    *,
    model: str = "gemini-embedding-001",
) -> tuple[list[float], str, int]:
    """Return (embedding, source_label, token_count) using Gemini when available else deterministic."""
    has_key = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    if has_key and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            from google import genai  # type: ignore[import-not-found]

            client = genai.Client()
            resp = await client.aio.models.embed_content(
                model=model,
                contents=text,
                config={"output_dimensionality": dimensions},
            )
            embeddings = getattr(resp, "embeddings", None) or []
            if embeddings and getattr(embeddings[0], "values", None):
                stats = getattr(embeddings[0], "statistics", None)
                meta = getattr(resp, "metadata", None)
                tok_count = int(
                    getattr(stats, "token_count", 0)
                    or getattr(meta, "billable_character_count", 0) // 4
                    or max(1, (len(text) + 3) // 4)
                )
                return list(embeddings[0].values), "gemini", tok_count
        except Exception as exc:
            _logger.warning(
                "Gemini embedding (%s) failed; falling back to deterministic embedding: %s",
                model,
                exc,
            )
    return compute_deterministic_embedding(text, dimensions=dimensions), "deterministic", 0


async def compute_gemini_or_deterministic_embedding(
    text: str,
    dimensions: int = 768,
    *,
    model: str = "gemini-embedding-001",
) -> list[float]:
    """Use Gemini embeddings when authenticated online, with deterministic offline fallback."""
    vec, _, _ = await _compute_embedding_with_source(
        text, dimensions=dimensions, model=model
    )
    return vec


_DEFAULT_EMBEDDING_INPUT_COST_PER_1M = 0.15


@dataclass(slots=True)
class KnowledgeService:
    config: WintermuteConfig
    storage: StoragePort
    embedder: EmbeddingFn | None = None

    async def _record_embedding_cost(self, model: str, token_count: int) -> None:
        if token_count <= 0:
            return
        try:
            cached = await self.storage.get_cached_pricing(
                model, max_age_hours=self.config.cost.pricing_cache_ttl_hours
            )
            pricing = cached or ModelPricing(
                model_id=model,
                input_cost_per_1m=_DEFAULT_EMBEDDING_INPUT_COST_PER_1M,
                source="embedding_default",
            )
            usage = TokenUsage(prompt_tokens=token_count, total_tokens=token_count)
            usd_cost = pricing.calculate_usd(usage)
            await self.storage.record_cost_entry(
                CostLedgerEntry(
                    id=new_id("cost"),
                    task_id="system:memory",
                    subagent_run_id=None,
                    role="memory",
                    model_id=model,
                    usage=usage,
                    usd_cost=usd_cost,
                )
            )
            wintermute_metrics.record_usage_and_cost(
                role="memory",
                model_id=model,
                prompt_tokens=token_count,
                cached_tokens=0,
                candidate_tokens=0,
                thoughts_tokens=0,
                usd_cost=usd_cost,
            )
        except Exception as exc:
            _logger.debug("Failed to record embedding cost entry: %s", exc)

    async def _embed_with_source(self, text: str) -> tuple[list[float], str]:
        dims = self.config.memory.embedding_dimensions
        if self.embedder is not None:
            return await self.embedder(text, dims), "custom"
        model = self.config.memory.embedding_model
        vec, source, tok_count = await _compute_embedding_with_source(
            text,
            dimensions=dims,
            model=model,
        )
        if source == "gemini" and tok_count > 0:
            await self._record_embedding_cost(model, tok_count)
        return vec, source

    async def _embed(self, text: str) -> list[float]:
        vec, _ = await self._embed_with_source(text)
        return vec

    async def search(
        self,
        query: str,
        *,
        domain: str | None = None,
        target: str | None = None,
        target_boost: str | None = None,
        limit: int | None = None,
        _operation: str = "search",
    ) -> list[KnowledgeEntry]:
        if not self.config.memory.enabled:
            return []
        effective_limit = limit or self.config.memory.auto_prime_limit
        tracer = get_tracer()
        with tracer.start_as_current_span(f"wintermute.kb.{_operation}") as span:
            span.set_attribute("kb.operation", _operation)
            span.set_attribute("kb.domain", domain or "all")
            if target:
                span.set_attribute("kb.target", target)
            elif target_boost:
                span.set_attribute("kb.target_boost", target_boost)
            span.set_attribute("kb.limit", effective_limit)
            t0 = time.perf_counter()
            try:
                query_emb, emb_source = await self._embed_with_source(query)
                span.set_attribute("kb.embedding_source", emb_source)
                hits = await self.storage.search_knowledge(
                    query,
                    query_embedding=query_emb,
                    domain=domain,
                    target=target,
                    target_boost=target_boost,
                    limit=effective_limit,
                )
                duration_ms = (time.perf_counter() - t0) * 1000.0
                span.set_attribute("kb.hit_count", len(hits))
                backend = "python_cosine"
                wintermute_metrics.record_kb_query(
                    operation=_operation,
                    domain=domain or "all",
                    backend=backend,
                    embedding_source=emb_source,
                    hit_count=len(hits),
                    duration_ms=duration_ms,
                )
                return hits
            except Exception as exc:
                record_span_exception(span, exc)
                raise

    async def prime_context(
        self,
        *,
        domain: str,
        target: str | None = None,
        query: str,
        limit: int | None = None,
    ) -> str:
        eff_limit = (
            limit if limit is not None else self.config.memory.auto_prime_limit
        )
        if eff_limit <= 0:
            return ""
        entries = await self.search(
            query,
            domain=domain,
            target=None,
            target_boost=target,
            limit=eff_limit,
            _operation="prime",
        )
        if not entries:
            return ""

        def _clip(val: str, max_len: int = 300) -> str:
            cleaned = " ".join(val.split())
            return cleaned if len(cleaned) <= max_len else f"{cleaned[: max_len - 1].rstrip()}…"

        lines = ["### Relevant Prior Lessons (Knowledge Base)"]
        for entry in entries:
            lines.append(
                f"- [{entry.domain}/{entry.target}] ({entry.outcome}) "
                f"Issue: {_clip(entry.issue)} | Resolution: {_clip(entry.resolution)}"
            )
        return "\n".join(lines)

    async def record_note(
        self,
        *,
        domain: str,
        target: str,
        issue: str,
        resolution: str,
        outcome: str = "success",
        capture_type: str = "explicit",
    ) -> KnowledgeEntry:
        if capture_type == "automatic" and (
            issue.strip().lower() in _TRIVIAL_NOTE_VALUES
            or resolution.strip().lower() in _TRIVIAL_NOTE_VALUES
        ):
            raise ValueError("Refusing to record trivial automatic knowledge note.")
        tracer = get_tracer()
        with tracer.start_as_current_span("wintermute.kb.record") as span:
            span.set_attribute("kb.operation", "record")
            span.set_attribute("kb.domain", domain)
            span.set_attribute("kb.target", target)
            span.set_attribute("kb.capture_type", capture_type)
            span.set_attribute("kb.outcome", outcome)
            t0 = time.perf_counter()
            try:
                embedding, emb_source = await self._embed_with_source(
                    f"{domain} {target} {issue}\n{resolution}"
                )
                span.set_attribute("kb.embedding_source", emb_source)
                entry = KnowledgeEntry(
                    id=new_id("know"),
                    domain=domain,
                    target=target,
                    issue=issue.strip(),
                    resolution=resolution.strip(),
                    outcome=outcome,
                    capture_type=capture_type,
                    embedding=embedding,
                )
                await self.storage.upsert_knowledge(entry)
                duration_ms = (time.perf_counter() - t0) * 1000.0
                wintermute_metrics.record_kb_write(
                    operation="record",
                    domain=domain,
                    capture_type=capture_type,
                    embedding_source=emb_source,
                    duration_ms=duration_ms,
                )

                existing = await self.storage.list_knowledge(
                    domain=domain,
                    target=target,
                    limit=self.config.memory.consolidate_threshold + 10,
                )
                if len(existing) >= self.config.memory.consolidate_threshold:
                    consolidated = await self.consolidate_target(domain, target)
                    if consolidated is not None:
                        return consolidated
                return entry
            except Exception as exc:
                record_span_exception(span, exc)
                raise

    async def consolidate_target(self, domain: str, target: str) -> KnowledgeEntry | None:
        tracer = get_tracer()
        with tracer.start_as_current_span("wintermute.kb.consolidate") as span:
            span.set_attribute("kb.operation", "consolidate")
            span.set_attribute("kb.domain", domain)
            span.set_attribute("kb.target", target)
            t0 = time.perf_counter()
            try:
                entries = await self.storage.list_knowledge(
                    domain=domain, target=target, limit=100
                )
                span.set_attribute("kb.source_count", len(entries))
                if len(entries) <= 1:
                    return entries[0] if entries else None

                seen_issues: list[str] = []
                seen_resolutions: list[str] = []
                # entries is ordered newest-first (created_at DESC); keep most recent distinct parts
                for entry in entries:
                    for part in entry.issue.split(" | "):
                        cleaned = part.strip()
                        if cleaned and cleaned not in seen_issues:
                            seen_issues.append(cleaned)
                    for part in entry.resolution.split(" | "):
                        cleaned = part.strip()
                        if cleaned and cleaned not in seen_resolutions:
                            seen_resolutions.append(cleaned)

                def _join_capped(parts: list[str], *, max_parts: int = 5, max_chars: int = 1200) -> str:
                    picked: list[str] = []
                    total = 0
                    for p in parts[:max_parts]:
                        sep_len = 3 if picked else 0
                        if total + sep_len + len(p) > max_chars and picked:
                            break
                        picked.append(p)
                        total += sep_len + len(p)
                    return " | ".join(picked)[:max_chars]

                merged_issue = _join_capped(seen_issues)
                merged_resolution = _join_capped(seen_resolutions)
                embedding, emb_source = await self._embed_with_source(
                    f"{domain} {target} {merged_issue}\n{merged_resolution}"
                )
                span.set_attribute("kb.embedding_source", emb_source)

                consolidated = KnowledgeEntry(
                    id=new_id("know"),
                    domain=domain,
                    target=target,
                    issue=merged_issue,
                    resolution=merged_resolution,
                    outcome="success",
                    capture_type="consolidated",
                    embedding=embedding,
                )
                await self.storage.replace_target_knowledge(domain, target, consolidated)
                duration_ms = (time.perf_counter() - t0) * 1000.0
                wintermute_metrics.record_kb_write(
                    operation="consolidate",
                    domain=domain,
                    capture_type="consolidated",
                    embedding_source=emb_source,
                    duration_ms=duration_ms,
                )
                return consolidated
            except Exception as exc:
                record_span_exception(span, exc)
                raise

    def build_memory_tools(
        self,
        *,
        default_domain: str = "packages",
        default_target: str = "general",
        read_only: bool = False,
        agent: str | None = None,
    ) -> list[Callable[..., Any]]:
        service = self

        async def search_memory(
            query: str,
            domain: str = "",
            target: str = "",
            limit: int = 5,
        ) -> str:
            """Search the hybrid SQLite FTS5 + vector knowledge base for prior fixes and patterns."""
            hits = await service.search(
                query,
                domain=domain or None,
                target=target or None,
                limit=limit,
            )
            wintermute_metrics.record_memory_search(
                domain=domain or "all",
                hit_count=len(hits),
                agent=agent,
            )
            if not hits:
                return "No matching knowledge entries found."
            return "\n".join(
                f"- [{h.domain}/{h.target}] ({h.outcome}) {h.issue} -> {h.resolution}"
                for h in hits
            )

        async def save_memory_note(
            issue: str,
            resolution: str,
            domain: str = default_domain,
            target: str = default_target,
            outcome: str = "success",
        ) -> str:
            """Save a reusable troubleshooting or implementation note to the knowledge base."""
            saved = await service.record_note(
                domain=domain or default_domain,
                target=target or default_target,
                issue=issue,
                resolution=resolution,
                outcome=outcome,
                capture_type="explicit",
            )
            wintermute_metrics.record_memory_save(
                domain=saved.domain,
                outcome=saved.outcome,
                agent=agent,
            )
            return f"Saved knowledge entry {saved.id} for {saved.domain}/{saved.target}."

        if read_only:
            return [search_memory]
        return [search_memory, save_memory_note]

