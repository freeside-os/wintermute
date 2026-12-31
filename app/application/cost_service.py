"""Cost accounting, automatic pricing lookup, and budget enforcement service."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import Any

from app.application.ports import BudgetScope, PricingCatalogPort, StoragePort
from app.bootstrap.config import ModelProfile, WintermuteConfig
from app.bootstrap.telemetry import wintermute_metrics
from app.domain.cost import BudgetPolicy, BudgetVerdict, CostLedgerEntry, TokenUsage
from app.domain.models import AgentRole, Task, TaskEvent, TaskStatus, new_id, utcnow_iso

_MAX_DAILY_USD_SETTING_KEY = "max_daily_usd"
_DEFAULT_MAX_DAILY_USD = BudgetPolicy().max_daily_usd


@dataclass(slots=True)
class CostController:
    config: WintermuteConfig
    storage: StoragePort
    pricing_catalog: PricingCatalogPort

    async def check_budget(self, task: Task) -> BudgetVerdict:
        policy = self.config.cost.policy
        task_limit = (
            task.max_usd if task.max_usd is not None else policy.max_task_usd
        ) + task.extra_usd_granted
        daily_limit = policy.max_daily_usd

        task_spent = await self.storage.get_task_usd_spent(task.id)
        daily_spent = await self.storage.get_daily_usd_spent()

        if task_spent >= task_limit:
            return BudgetVerdict(
                allowed=False,
                reason=(
                    f"Session budget exceeded: ${task_spent:.4f} spent >= "
                    f"${task_limit:.4f} limit."
                ),
                task_usd_spent=task_spent,
                task_usd_limit=task_limit,
                daily_usd_spent=daily_spent,
                daily_usd_limit=daily_limit,
            )

        if daily_spent >= daily_limit:
            return BudgetVerdict(
                allowed=False,
                reason=(
                    f"Daily budget exceeded: ${daily_spent:.4f} spent >= "
                    f"${daily_limit:.4f} limit."
                ),
                task_usd_spent=task_spent,
                task_usd_limit=task_limit,
                daily_usd_spent=daily_spent,
                daily_usd_limit=daily_limit,
            )

        return BudgetVerdict(
            allowed=True,
            task_usd_spent=task_spent,
            task_usd_limit=task_limit,
            daily_usd_spent=daily_spent,
            daily_usd_limit=daily_limit,
        )

    async def record_turn_usage(
        self,
        *,
        task: Task,
        role: AgentRole,
        model_profile: ModelProfile,
        usage: TokenUsage,
        subagent_run_id: str | None = None,
        service_tier: str | None = None,
    ) -> tuple[CostLedgerEntry, BudgetVerdict]:
        pricing = await self.pricing_catalog.resolve_pricing(model_profile)
        eff_tier = service_tier or model_profile.service_tier
        usd_cost = pricing.calculate_usd(usage, service_tier=eff_tier)

        entry = CostLedgerEntry(
            id=new_id("cost"),
            task_id=task.id,
            subagent_run_id=subagent_run_id,
            role=role.value,
            model_id=model_profile.model,
            usage=usage,
            usd_cost=usd_cost,
        )
        await self.storage.record_cost_entry(entry)
        wintermute_metrics.record_usage_and_cost(
            role=role.value,
            model_id=model_profile.model,
            prompt_tokens=usage.prompt_tokens,
            cached_tokens=usage.cached_tokens,
            candidate_tokens=usage.candidate_tokens,
            thoughts_tokens=usage.thoughts_tokens,
            usd_cost=usd_cost,
            session_id=task.id,
        )

        verdict = await self.check_budget(task)
        if not verdict.allowed and self.config.cost.policy.pause_on_budget_exceeded:
            scope = (
                "task" if verdict.task_usd_spent >= verdict.task_usd_limit else "daily"
            )
            wintermute_metrics.record_budget_pause(
                scope=scope, session_id=task.id, agent=role.value
            )
            task.status = TaskStatus.PAUSED_BUDGET
            task.updated_at = utcnow_iso()
            await self.storage.patch_task(
                task.id,
                status=TaskStatus.PAUSED_BUDGET,
                updated_at=task.updated_at,
            )
            await self.storage.append_event(
                TaskEvent(
                    id=new_id("evt"),
                    task_id=task.id,
                    source="cost_controller",
                    event_type="TASK_PAUSED_BUDGET",
                    content=verdict.reason,
                    metadata={
                        "task_usd_spent": verdict.task_usd_spent,
                        "task_usd_limit": verdict.task_usd_limit,
                        "daily_usd_spent": verdict.daily_usd_spent,
                        "daily_usd_limit": verdict.daily_usd_limit,
                    },
                )
            )
        return entry, verdict

    async def grant_budget(
        self,
        task_id: str,
        additional_usd: float,
        *,
        scope: BudgetScope = BudgetScope.FORWARD_LOOKING,
    ) -> Task:
        if additional_usd <= 0:
            raise ValueError("additional_usd must be positive")
        task = await self.storage.get_task(task_id)
        if task is None:
            raise KeyError(f"Session '{task_id}' not found")

        new_extra = float(task.extra_usd_granted) + float(additional_usd)
        patch_fields: dict[str, Any] = {
            "extra_usd_granted": new_extra,
            "updated_at": utcnow_iso(),
        }
        # CostController never sets TaskStatus.RUNNING directly (only SessionScheduler owns RUNNING).
        # If the session was PAUSED_BUDGET, transition to PAUSED so scheduler.resume_session() can enqueue it.
        if task.status == TaskStatus.PAUSED_BUDGET:
            patch_fields["status"] = TaskStatus.PAUSED
        updated = await self.storage.patch_task(task.id, **patch_fields)
        if updated is not None:
            task = updated
        else:
            task.extra_usd_granted = new_extra
            if task.status == TaskStatus.PAUSED_BUDGET:
                task.status = TaskStatus.PAUSED
            task.updated_at = patch_fields["updated_at"]

        await self.storage.append_event(
            TaskEvent(
                id=new_id("evt"),
                task_id=task.id,
                source="cost_controller",
                event_type="BUDGET_GRANTED",
                content=(
                    f"Granted +${additional_usd:.2f} USD ({scope.value}); "
                    f"extra granted total=${task.extra_usd_granted:.2f}."
                ),
                metadata={
                    "additional_usd": additional_usd,
                    "scope": scope.value,
                    "extra_usd_granted": task.extra_usd_granted,
                },
            )
        )
        return task

    def _apply_daily_limit(self, new_limit: float) -> float:
        updated_policy = replace(self.config.cost.policy, max_daily_usd=new_limit)
        self.config.cost = replace(self.config.cost, policy=updated_policy)
        return updated_policy.max_daily_usd

    async def sync_daily_limit_from_storage(self) -> float:
        """Load any persisted daily USD limit override from storage into runtime config."""
        raw = await self.storage.get_setting(_MAX_DAILY_USD_SETTING_KEY)
        if raw is not None:
            try:
                parsed = float(raw)
                if parsed > 0:
                    return self._apply_daily_limit(parsed)
            except ValueError:
                pass
        return self.config.cost.policy.max_daily_usd

    async def set_daily_limit(self, amount: float, *, additive: bool = False) -> float:
        """Set or increase the daily USD ceiling and persist it across restarts."""
        if amount <= 0:
            raise ValueError("Daily budget amount must be positive.")
        current = self.config.cost.policy.max_daily_usd
        new_limit = (current + amount) if additive else amount
        self._apply_daily_limit(new_limit)
        await self.storage.set_setting(_MAX_DAILY_USD_SETTING_KEY, f"{new_limit:.6f}")
        return new_limit

    async def reset_current_month_budget(
        self, month_prefix: str | None = None
    ) -> dict[str, Any]:
        """Forget all current-month expenses and any extra task/daily budget added."""
        summary = await self.storage.reset_current_month_budget(month_prefix)
        cost_raw = self.config.raw_data.get("cost", {})
        baseline_daily = float(
            os.environ.get(
                "WINTERMUTE_MAX_DAILY_USD",
                cost_raw.get(_MAX_DAILY_USD_SETTING_KEY, _DEFAULT_MAX_DAILY_USD),
            )
        )
        self._apply_daily_limit(baseline_daily)
        summary[_MAX_DAILY_USD_SETTING_KEY] = baseline_daily
        summary["max_task_usd"] = self.config.cost.policy.max_task_usd
        return summary

