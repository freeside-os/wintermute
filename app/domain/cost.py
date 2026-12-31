"""Cost accounting, token usage, and budget enforcement domain models."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.domain.models import utcnow_iso

DEFAULT_BILLING_TIMEZONE = "America/Los_Angeles"
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_ONLY_RE = re.compile(r"^\d{4}-\d{2}$")


def resolve_billing_zoneinfo(tz_name: str | None = DEFAULT_BILLING_TIMEZONE) -> ZoneInfo:
    """Resolve an IANA billing timezone (defaulting to America/Los_Angeles)."""
    cleaned = (tz_name or DEFAULT_BILLING_TIMEZONE).strip() or DEFAULT_BILLING_TIMEZONE
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo("UTC")


def billing_day_and_month(
    timestamp_iso: str | None = None,
    tz_name: str | None = DEFAULT_BILLING_TIMEZONE,
) -> tuple[str, str]:
    """Convert an ISO-8601 timestamp (or current time) into (YYYY-MM-DD, YYYY-MM) in billing TZ."""
    tz = resolve_billing_zoneinfo(tz_name)
    if not timestamp_iso:
        now_local = datetime.now(UTC).astimezone(tz)
        day_str = now_local.strftime("%Y-%m-%d")
        return day_str, day_str[:7]

    raw = timestamp_iso.strip()
    if _DATE_ONLY_RE.match(raw):
        return raw, raw[:7]
    if _MONTH_ONLY_RE.match(raw):
        return f"{raw}-01", raw

    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        localized = parsed.astimezone(tz)
        day_str = localized.strftime("%Y-%m-%d")
        return day_str, day_str[:7]
    except ValueError:
        day_fallback = raw[:10] if len(raw) >= 10 else datetime.now(UTC).astimezone(tz).strftime("%Y-%m-%d")
        return day_fallback, day_fallback[:7]


def current_billing_day(tz_name: str | None = DEFAULT_BILLING_TIMEZONE) -> str:
    """Return today's YYYY-MM-DD date string in the configured billing timezone."""
    return billing_day_and_month(None, tz_name)[0]


def current_billing_month(tz_name: str | None = DEFAULT_BILLING_TIMEZONE) -> str:
    """Return the current YYYY-MM month string in the configured billing timezone."""
    return billing_day_and_month(None, tz_name)[1]


def billing_tz_short_label(
    tz_name: str | None = DEFAULT_BILLING_TIMEZONE,
    dt: datetime | None = None,
) -> str:
    """Return short timezone abbreviation (e.g. PST or PDT) for display."""
    tz = resolve_billing_zoneinfo(tz_name)
    ref = (dt or datetime.now(UTC)).astimezone(tz)
    return ref.tzname() or (tz_name or DEFAULT_BILLING_TIMEZONE)

_EMBED_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+")


def compute_deterministic_embedding(text: str, dimensions: int = 768) -> list[float]:
    """Generate a normalized deterministic embedding vector for offline/local use."""
    if dimensions <= 0:
        raise ValueError("dimensions must be positive")
    vec = [0.0] * dimensions
    tokens = _EMBED_TOKEN_RE.findall(text.lower())
    if not tokens:
        return vec

    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dimensions
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        weight = 1.0 + min(len(tok), 24) * 0.05
        vec[idx] += sign * weight

    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


@dataclass(frozen=True, slots=True)
class TokenUsage:
    prompt_tokens: int = 0
    cached_tokens: int = 0
    candidate_tokens: int = 0
    thoughts_tokens: int = 0
    total_tokens: int = 0

    @property
    def uncached_prompt_tokens(self) -> int:
        return max(0, self.prompt_tokens - self.cached_tokens)

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            candidate_tokens=self.candidate_tokens + other.candidate_tokens,
            thoughts_tokens=self.thoughts_tokens + other.thoughts_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )


@dataclass(frozen=True, slots=True)
class ModelPricing:
    model_id: str
    input_cost_per_1m: float = 0.0
    cached_input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0
    thinking_cost_per_1m: float = 0.0
    source: str = "default"
    fetched_at: str = field(default_factory=utcnow_iso)

    def calculate_usd(
        self,
        usage: TokenUsage,
        *,
        service_tier: str | None = None,
    ) -> float:
        """Compute total USD cost from uncached input, cached input, output, and thinking tokens."""
        tier_norm = (service_tier or "").strip().lower()
        tier_mult = 0.5 if tier_norm == "flex" else 1.0
        uncached_cost = (usage.uncached_prompt_tokens / 1_000_000.0) * self.input_cost_per_1m
        cached_cost = (usage.cached_tokens / 1_000_000.0) * self.cached_input_cost_per_1m
        output_cost = (usage.candidate_tokens / 1_000_000.0) * self.output_cost_per_1m
        thinking_cost = (usage.thoughts_tokens / 1_000_000.0) * self.thinking_cost_per_1m
        return round((uncached_cost + cached_cost + output_cost + thinking_cost) * tier_mult, 8)

    def calculate_cache_savings_usd(
        self,
        usage: TokenUsage,
        *,
        service_tier: str | None = None,
    ) -> float:
        """Compute USD saved by prompt caching compared to uncached input pricing."""
        if usage.cached_tokens <= 0:
            return 0.0
        discount = max(0.0, self.input_cost_per_1m - self.cached_input_cost_per_1m)
        if discount <= 0.0:
            return 0.0
        tier_norm = (service_tier or "").strip().lower()
        tier_mult = 0.5 if tier_norm == "flex" else 1.0
        return round((usage.cached_tokens / 1_000_000.0) * discount * tier_mult, 8)


@dataclass(slots=True)
class CostLedgerEntry:
    id: str
    task_id: str
    subagent_run_id: str | None
    role: str
    model_id: str
    usage: TokenUsage
    usd_cost: float
    timestamp: str = field(default_factory=utcnow_iso)


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    max_task_usd: float = 5.0
    max_daily_usd: float = 25.0
    pause_on_budget_exceeded: bool = True


@dataclass(frozen=True, slots=True)
class BudgetVerdict:
    allowed: bool
    reason: str = ""
    task_usd_spent: float = 0.0
    task_usd_limit: float = 0.0
    daily_usd_spent: float = 0.0
    daily_usd_limit: float = 0.0

