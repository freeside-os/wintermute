"""Automatic model pricing catalog adapter with SQLite caching and local zero-cost rules."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.application.ports import PricingCatalogPort, StoragePort
from app.bootstrap.config import ModelProfile, WintermuteConfig
from app.domain.cost import ModelPricing
from app.domain.models import utcnow_iso

FeedFetcher = Callable[[str], Awaitable[dict[str, Any]]]

# Authoritative first-party provider priority so third-party proxy aggregators
# (e.g. 302ai, uplinkswitch, abacus, infer) never clobber canonical vendor rates.
_PROVIDER_PRIORITY: dict[str, int] = {
    "google": 0,
    "google-ai-studio": 1,
    "google-vertex": 2,
    "anthropic": 3,
    "openai": 3,
    "cloudflare-ai-gateway": 5,
    "openrouter": 6,
    "vercel": 6,
}
_VARIANT_QUALIFIERS: tuple[str, ...] = (
    ":low-cost",
    ":free",
    "-fast",
    "-image",
    "-tts",
    "-live",
    "-embed",
    "-audio",
)


def _provider_rank(source: str) -> int:
    prov = source.split(":", 1)[-1].strip().lower() if ":" in source else source.lower()
    return _PROVIDER_PRIORITY.get(prov, 10)


def _is_authoritative_pricing(pricing: ModelPricing) -> bool:
    return pricing.source in {"config_override", "local_zero_cost", "litellm", "test"} or (
        _provider_rank(pricing.source) <= 3
    )


async def _default_feed_fetcher(url: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.json()


def _parse_models_dev_payload(payload: dict[str, Any]) -> dict[str, ModelPricing]:
    """Parse models.dev /api.json nested provider -> models structure with first-party priority."""
    parsed: dict[str, ModelPricing] = {}
    ranks: dict[str, int] = {}

    def _put(key: str, pricing: ModelPricing, rank: int) -> None:
        prev_rank = ranks.get(key)
        if prev_rank is None or rank < prev_rank:
            parsed[key] = pricing
            ranks[key] = rank

    # Process higher-priority providers first for deterministic tie-breaking.
    ordered_providers = sorted(
        payload.items(),
        key=lambda kv: (_PROVIDER_PRIORITY.get(str(kv[0]).lower(), 10), str(kv[0])),
    )
    for provider_key, provider_val in ordered_providers:
        if not isinstance(provider_val, dict):
            continue
        models_map = provider_val.get("models")
        if not isinstance(models_map, dict):
            continue
        rank = _PROVIDER_PRIORITY.get(str(provider_key).lower(), 10)
        for model_key, model_info in models_map.items():
            if not isinstance(model_info, dict):
                continue
            cost = model_info.get("cost")
            if not isinstance(cost, dict):
                continue
            input_cost = float(cost.get("input", 0.0) or 0.0)
            output_cost = float(cost.get("output", 0.0) or 0.0)
            if input_cost <= 0.0 and output_cost <= 0.0 and rank > 3:
                # Ignore zero-cost third-party proxy placeholders for paid cloud models.
                continue
            cache_raw = cost.get("cache_read")
            cache_read = (
                float(cache_raw)
                if cache_raw is not None
                else round(input_cost * 0.25, 6)
            )
            reasoning_raw = cost.get("reasoning")
            reasoning_cost = (
                float(reasoning_raw)
                if reasoning_raw is not None and float(reasoning_raw) > 0.0
                else output_cost
            )
            model_id = str(model_info.get("id") or model_key)
            pricing = ModelPricing(
                model_id=model_id,
                input_cost_per_1m=input_cost,
                cached_input_cost_per_1m=cache_read,
                output_cost_per_1m=output_cost,
                thinking_cost_per_1m=reasoning_cost,
                source=f"models.dev:{provider_key}",
                fetched_at=utcnow_iso(),
            )
            _put(model_id, pricing, rank)
            if "/" in model_id:
                short_id = model_id.split("/", 1)[-1]
                short_pricing = ModelPricing(
                    model_id=short_id,
                    input_cost_per_1m=pricing.input_cost_per_1m,
                    cached_input_cost_per_1m=pricing.cached_input_cost_per_1m,
                    output_cost_per_1m=pricing.output_cost_per_1m,
                    thinking_cost_per_1m=pricing.thinking_cost_per_1m,
                    source=pricing.source,
                    fetched_at=pricing.fetched_at,
                )
                _put(short_id, short_pricing, rank)
    return parsed


def _parse_litellm_payload(payload: dict[str, Any]) -> dict[str, ModelPricing]:
    """Parse LiteLLM model_prices_and_context_window.json flat model mapping."""
    parsed: dict[str, ModelPricing] = {}
    for model_id, info in payload.items():
        if not isinstance(info, dict):
            continue
        if "input_cost_per_token" not in info and "output_cost_per_token" not in info:
            continue
        in_per_tok = float(info.get("input_cost_per_token", 0.0) or 0.0)
        out_per_tok = float(info.get("output_cost_per_token", 0.0) or 0.0)
        cache_per_tok = float(
            info.get("cache_read_input_token_cost", in_per_tok * 0.25) or 0.0
        )
        thinking_per_tok = float(
            info.get("output_cost_per_reasoning_token", out_per_tok) or out_per_tok
        )
        pricing = ModelPricing(
            model_id=model_id,
            input_cost_per_1m=round(in_per_tok * 1_000_000.0, 6),
            cached_input_cost_per_1m=round(cache_per_tok * 1_000_000.0, 6),
            output_cost_per_1m=round(out_per_tok * 1_000_000.0, 6),
            thinking_cost_per_1m=round(thinking_per_tok * 1_000_000.0, 6),
            source="litellm",
            fetched_at=utcnow_iso(),
        )
        parsed[model_id] = pricing
        if "/" in model_id:
            parsed.setdefault(model_id.split("/", 1)[-1], pricing)
    return parsed


def parse_pricing_feed(url: str, payload: dict[str, Any]) -> dict[str, ModelPricing]:
    """Auto-detect feed format (models.dev or LiteLLM) and normalize into ModelPricing."""
    if any(
        isinstance(v, dict) and isinstance(v.get("models"), dict)
        for v in payload.values()
    ):
        return _parse_models_dev_payload(payload)
    if "models.dev" in url:
        parsed = _parse_models_dev_payload(payload)
        if parsed:
            return parsed
    return _parse_litellm_payload(payload)


def _fuzzy_tier_fallback(model_id: str) -> ModelPricing:
    lowered = model_id.lower()
    if any(tok in lowered for tok in ("carbon", "argon", "opus", "ultra")):
        return ModelPricing(
            model_id=model_id,
            input_cost_per_1m=4.0,
            cached_input_cost_per_1m=0.20,
            output_cost_per_1m=20.0,
            thinking_cost_per_1m=20.0,
            source="tier_fallback:pro",
        )
    if any(tok in lowered for tok in ("neon", "pro")):
        return ModelPricing(
            model_id=model_id,
            input_cost_per_1m=3.0,
            cached_input_cost_per_1m=0.15,
            output_cost_per_1m=15.0,
            thinking_cost_per_1m=15.0,
            source="tier_fallback:pro",
        )
    if any(tok in lowered for tok in ("helium", "hydrogen", "sonnet", "medium")):
        return ModelPricing(
            model_id=model_id,
            input_cost_per_1m=1.50,
            cached_input_cost_per_1m=0.075,
            output_cost_per_1m=7.50,
            thinking_cost_per_1m=7.50,
            source="tier_fallback:mid",
        )
    if any(tok in lowered for tok in ("lite", "nano")):
        return ModelPricing(
            model_id=model_id,
            input_cost_per_1m=0.30,
            cached_input_cost_per_1m=0.03,
            output_cost_per_1m=2.50,
            thinking_cost_per_1m=2.50,
            source="tier_fallback:flash",
        )
    if any(tok in lowered for tok in ("flash", "haiku", "mini")):
        return ModelPricing(
            model_id=model_id,
            input_cost_per_1m=0.75,
            cached_input_cost_per_1m=0.075,
            output_cost_per_1m=3.75,
            thinking_cost_per_1m=3.75,
            source="tier_fallback:flash",
        )
    return ModelPricing(
        model_id=model_id,
        input_cost_per_1m=1.50,
        cached_input_cost_per_1m=0.075,
        output_cost_per_1m=7.50,
        thinking_cost_per_1m=7.50,
        source="tier_fallback:default",
    )


def _has_mismatched_variant(target_lower: str, candidate_lower: str) -> bool:
    return any(
        qual in candidate_lower and qual not in target_lower
        for qual in _VARIANT_QUALIFIERS
    )


@dataclass(slots=True)
class PricingCatalogAdapter(PricingCatalogPort):
    config: WintermuteConfig
    storage: StoragePort
    feed_fetcher: FeedFetcher | None = None
    _memory_cache: dict[str, ModelPricing] = field(default_factory=dict)

    async def sync_catalog(self, force: bool = False) -> dict[str, ModelPricing]:
        ttl = self.config.cost.pricing_cache_ttl_hours
        discovered: dict[str, ModelPricing] = {}

        if not force:
            all_cached = True
            for profile in self.config.models.values():
                if profile.is_local or profile.has_pricing_override:
                    discovered[profile.model] = await self.resolve_pricing(profile)
                    continue
                cached = await self.storage.get_cached_pricing(
                    profile.model, max_age_hours=ttl
                )
                if cached is not None and _is_authoritative_pricing(cached):
                    self._memory_cache[profile.model] = cached
                    discovered[profile.model] = cached
                else:
                    all_cached = False
            if all_cached:
                return discovered

        fetcher = self.feed_fetcher or _default_feed_fetcher
        catalog: dict[str, ModelPricing] = {}
        for feed_url in self.config.cost.pricing_feeds:
            try:
                payload = await fetcher(feed_url)
                parsed = parse_pricing_feed(feed_url, payload)
                if parsed:
                    catalog.update(parsed)
                    break
            except Exception:
                continue

        for model_id, pricing in catalog.items():
            self._memory_cache[model_id] = pricing
            discovered[model_id] = pricing
            await self.storage.upsert_cached_pricing(pricing)

        for profile in self.config.models.values():
            resolved = await self.resolve_pricing(profile)
            discovered[profile.model] = resolved
        return discovered

    async def resolve_pricing(self, profile: ModelProfile) -> ModelPricing:
        if profile.is_local:
            return ModelPricing(
                model_id=profile.model,
                input_cost_per_1m=0.0,
                cached_input_cost_per_1m=0.0,
                output_cost_per_1m=0.0,
                thinking_cost_per_1m=0.0,
                source="local_zero_cost",
            )

        if profile.has_pricing_override:
            in_cost = float(profile.input_cost_per_1m or 0.0)
            out_cost = float(profile.output_cost_per_1m or 0.0)
            cache_cost = (
                float(profile.cached_input_cost_per_1m)
                if profile.cached_input_cost_per_1m is not None
                else round(in_cost * 0.25, 6)
            )
            think_cost = (
                float(profile.thinking_cost_per_1m)
                if profile.thinking_cost_per_1m is not None
                else out_cost
            )
            override_pricing = ModelPricing(
                model_id=profile.model,
                input_cost_per_1m=in_cost,
                cached_input_cost_per_1m=cache_cost,
                output_cost_per_1m=out_cost,
                thinking_cost_per_1m=think_cost,
                source="config_override",
            )
            self._memory_cache[profile.model] = override_pricing
            return override_pricing

        ttl = self.config.cost.pricing_cache_ttl_hours
        canonical_keys = (
            profile.model,
            f"google/{profile.model}",
            f"google-ai-studio/{profile.model}",
            f"google-vertex/{profile.model}",
            f"gemini/{profile.model}",
        )
        best_candidate: ModelPricing | None = None
        for key in canonical_keys:
            mem = self._memory_cache.get(key)
            if mem is None:
                mem = await self.storage.get_cached_pricing(key, max_age_hours=ttl)
                if mem is not None:
                    self._memory_cache[key] = mem
            if mem is not None and (
                best_candidate is None
                or _provider_rank(mem.source) < _provider_rank(best_candidate.source)
            ):
                best_candidate = mem
                if _is_authoritative_pricing(best_candidate):
                    break

        if best_candidate is not None:
            resolved = (
                best_candidate
                if best_candidate.model_id == profile.model
                else ModelPricing(
                    model_id=profile.model,
                    input_cost_per_1m=best_candidate.input_cost_per_1m,
                    cached_input_cost_per_1m=best_candidate.cached_input_cost_per_1m,
                    output_cost_per_1m=best_candidate.output_cost_per_1m,
                    thinking_cost_per_1m=best_candidate.thinking_cost_per_1m,
                    source=best_candidate.source,
                    fetched_at=best_candidate.fetched_at,
                )
            )
            self._memory_cache[profile.model] = resolved
            if resolved.model_id == profile.model and key != profile.model:
                await self.storage.upsert_cached_pricing(resolved)
            return resolved

        # Fuzzy match against loaded catalog entries, rejecting variant qualifiers
        # (like :low-cost, -fast, -image) and ranking first-party providers first.
        lowered = profile.model.lower()
        fuzzy_candidates = sorted(
            (
                (cid, cp)
                for cid, cp in self._memory_cache.items()
                if (lowered in cid.lower() or cid.lower() in lowered)
                and not _has_mismatched_variant(lowered, cid.lower())
            ),
            key=lambda item: (_provider_rank(item[1].source), abs(len(item[0]) - len(profile.model))),
        )
        if fuzzy_candidates:
            _, candidate_pricing = fuzzy_candidates[0]
            matched = ModelPricing(
                model_id=profile.model,
                input_cost_per_1m=candidate_pricing.input_cost_per_1m,
                cached_input_cost_per_1m=candidate_pricing.cached_input_cost_per_1m,
                output_cost_per_1m=candidate_pricing.output_cost_per_1m,
                thinking_cost_per_1m=candidate_pricing.thinking_cost_per_1m,
                source=f"fuzzy:{candidate_pricing.source}",
            )
            self._memory_cache[profile.model] = matched
            return matched

        fallback = _fuzzy_tier_fallback(profile.model)
        self._memory_cache[profile.model] = fallback
        return fallback

