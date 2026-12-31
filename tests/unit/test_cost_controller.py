"""Unit tests for CostController USD calculations, budget caps, and forward-looking grants."""

from pathlib import Path

import pytest

from app.adapters.outbound.pricing_catalog import PricingCatalogAdapter
from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.application.cost_service import CostController
from app.application.ports import BudgetScope
from app.bootstrap.config import load_config
from app.domain.cost import CostLedgerEntry, ModelPricing, TokenUsage
from app.domain.models import AgentRole, Task, TaskStatus


@pytest.mark.asyncio
async def test_cost_controller_tracks_usage_pauses_on_budget_and_grants(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm.db")
    await storage.initialize()

    await storage.upsert_cached_pricing(
        ModelPricing(
            model_id="gemini-4-neon",
            input_cost_per_1m=2.0,
            cached_input_cost_per_1m=0.5,
            output_cost_per_1m=10.0,
            thinking_cost_per_1m=10.0,
            source="test",
        )
    )
    pricing = PricingCatalogAdapter(config=cfg, storage=storage)
    controller = CostController(
        config=cfg, storage=storage, pricing_catalog=pricing
    )

    task = Task(
        id="t_budget",
        title="Budget test",
        prompt="Run expensive step",
        status=TaskStatus.RUNNING,
        max_usd=1.0,
    )
    await storage.upsert_task(task)

    # 1M uncached input ($2.00) -> exceeds $1.00 task cap
    usage = TokenUsage(
        prompt_tokens=1_000_000,
        cached_tokens=0,
        candidate_tokens=0,
        thoughts_tokens=0,
        total_tokens=1_000_000,
    )
    entry, verdict = await controller.record_turn_usage(
        task=task,
        role=AgentRole.ORCHESTRATOR,
        model_profile=cfg.models["neon"],
        usage=usage,
    )
    assert entry.usd_cost == 2.0
    assert verdict.allowed is False
    assert task.status == TaskStatus.PAUSED_BUDGET

    updated = await controller.grant_budget(
        task.id, 3.0, scope=BudgetScope.FORWARD_LOOKING
    )
    assert updated.status == TaskStatus.PAUSED
    assert updated.extra_usd_granted == 3.0

    post_grant_verdict = await controller.check_budget(updated)
    assert post_grant_verdict.allowed is True
    assert post_grant_verdict.task_usd_limit == 4.0


@pytest.mark.asyncio
async def test_monthly_spend_persists_when_sessions_deleted(tmp_path: Path):
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm_monthly.db")
    await storage.initialize()

    t1 = Task(id="task_m1", title="one", prompt="one")
    t2 = Task(id="task_m2", title="two", prompt="two")
    await storage.upsert_task(t1)
    await storage.upsert_task(t2)

    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_m1",
            task_id=t1.id,
            subagent_run_id=None,
            role="orchestrator",
            model_id="gemini-4-argon",
            usage=TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150),
            usd_cost=0.25,
            timestamp="2026-11-05T10:00:00+00:00",
        )
    )
    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_m2",
            task_id=t2.id,
            subagent_run_id=None,
            role="senior_coder",
            model_id="gemini-4-hydrogen",
            usage=TokenUsage(prompt_tokens=200, candidate_tokens=100, total_tokens=300),
            usd_cost=0.75,
            timestamp="2026-11-12T12:00:00+00:00",
        )
    )
    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_prev",
            task_id=t2.id,
            subagent_run_id=None,
            role="senior_coder",
            model_id="gemini-4-hydrogen",
            usage=TokenUsage(prompt_tokens=50, candidate_tokens=25, total_tokens=75),
            usd_cost=0.10,
            timestamp="2026-10-28T12:00:00+00:00",
        )
    )

    assert await storage.get_monthly_usd_spent("2026-11") == pytest.approx(1.00)
    assert await storage.get_monthly_usd_spent("2026-10") == pytest.approx(0.10)
    nov_usage = await storage.get_monthly_token_usage("2026-11")
    assert nov_usage.total_tokens == 450

    # Delete both sessions; monthly_spend must still retain full totals
    assert await storage.delete_task(t1.id) is True
    assert await storage.delete_task(t2.id) is True

    # Re-initialize DB (simulating restart) and verify totals are preserved
    await storage.initialize()
    assert await storage.get_monthly_usd_spent("2026-11") == pytest.approx(1.00)
    assert await storage.get_monthly_usd_spent("2026-10") == pytest.approx(0.10)
    nov_usage_after = await storage.get_monthly_token_usage("2026-11")
    assert nov_usage_after.total_tokens == 450
    history = await storage.list_monthly_spend()
    assert [m for m, _, _ in history] == ["2026-11", "2026-10"]


@pytest.mark.asyncio
async def test_reset_current_month_budget_clears_expenses_and_extra_budgets(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm_reset.db")
    await storage.initialize()

    pricing = PricingCatalogAdapter(config=cfg, storage=storage)
    controller = CostController(config=cfg, storage=storage, pricing_catalog=pricing)

    default_daily = cfg.cost.policy.max_daily_usd
    assert default_daily != pytest.approx(250.0)

    # Set a custom daily limit and grant extra task budget
    await controller.set_daily_limit(250.0)
    assert cfg.cost.policy.max_daily_usd == pytest.approx(250.0)

    t_cur = Task(
        id="task_cur",
        title="Current month task",
        prompt="Run step",
        status=TaskStatus.PAUSED_BUDGET,
        max_usd=10.0,
        extra_usd_granted=15.0,
        error_message="Paused on budget",
    )
    t_prev = Task(
        id="task_prev",
        title="Previous month task",
        prompt="Old step",
        status=TaskStatus.COMPLETED,
    )
    await storage.upsert_task(t_cur)
    await storage.upsert_task(t_prev)

    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_cur_1",
            task_id=t_cur.id,
            subagent_run_id=None,
            role="orchestrator",
            model_id="gemini-4-argon",
            usage=TokenUsage(prompt_tokens=500, candidate_tokens=200, total_tokens=700),
            usd_cost=4.50,
            timestamp="2026-11-15T10:00:00+00:00",
        )
    )
    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_prev_1",
            task_id=t_prev.id,
            subagent_run_id=None,
            role="senior_coder",
            model_id="gemini-4-hydrogen",
            usage=TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150),
            usd_cost=1.25,
            timestamp="2026-10-20T10:00:00+00:00",
        )
    )

    assert await storage.get_monthly_usd_spent("2026-11") == pytest.approx(4.50)
    assert await storage.get_task_usd_spent(t_cur.id) == pytest.approx(4.50)

    # Reset 2026-11 budget & expenses
    summary = await controller.reset_current_month_budget("2026-11")
    assert summary["month"] == "2026-11"
    assert summary["deleted_ledger_entries"] == 1
    assert summary["reset_tasks"] >= 1

    # Current month spend, daily spend, and task spend are forgotten
    assert await storage.get_monthly_usd_spent("2026-11") == pytest.approx(0.0)
    assert await storage.get_monthly_token_usage("2026-11") == TokenUsage()
    assert await storage.get_daily_usd_spent("2026-11-15") == pytest.approx(0.0)
    assert await storage.get_task_usd_spent(t_cur.id) == pytest.approx(0.0)

    # Previous month history remains intact
    assert await storage.get_monthly_usd_spent("2026-10") == pytest.approx(1.25)

    # Extra task budget and custom daily limit are cleared & task is unpaused
    refreshed_task = await storage.get_task(t_cur.id)
    assert refreshed_task is not None
    assert refreshed_task.extra_usd_granted == pytest.approx(0.0)
    assert refreshed_task.max_usd is None
    assert refreshed_task.status == TaskStatus.RUNNING
    assert refreshed_task.error_message is None
    assert await storage.get_setting("max_daily_usd") is None
    assert cfg.cost.policy.max_daily_usd == pytest.approx(default_daily)

    # Re-initializing DB does NOT resurrect 2026-11 spend from cost_ledger
    await storage.initialize()
    assert await storage.get_monthly_usd_spent("2026-11") == pytest.approx(0.0)
    assert await storage.get_daily_usd_spent("2026-11-15") == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_daily_spend_persists_when_sessions_deleted_and_enforces_daily_cap(
    tmp_path: Path,
):
    from app.domain.cost import billing_day_and_month
    from app.domain.models import utcnow_iso

    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm_daily.db")
    await storage.initialize()

    pricing = PricingCatalogAdapter(config=cfg, storage=storage)
    controller = CostController(config=cfg, storage=storage, pricing_catalog=pricing)
    await controller.set_daily_limit(1.00)

    today_iso = utcnow_iso()
    today_day, today_month = billing_day_and_month(today_iso, storage.billing_timezone)

    t1 = Task(id="task_d1", title="session one", prompt="one")
    t2 = Task(id="task_d2", title="session two", prompt="two")
    await storage.upsert_task(t1)
    await storage.upsert_task(t2)

    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_d1",
            task_id=t1.id,
            subagent_run_id=None,
            role="orchestrator",
            model_id="gemini-4-argon",
            usage=TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150),
            usd_cost=0.60,
            timestamp=today_iso,
        )
    )
    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_d2",
            task_id=t1.id,
            subagent_run_id=None,
            role="senior_coder",
            model_id="gemini-4-hydrogen",
            usage=TokenUsage(prompt_tokens=200, candidate_tokens=100, total_tokens=300),
            usd_cost=0.50,
            timestamp=today_iso,
        )
    )

    assert await storage.get_daily_usd_spent() == pytest.approx(1.10)
    assert await storage.get_daily_usd_spent(today_day) == pytest.approx(1.10)
    assert await storage.get_monthly_usd_spent(today_month) == pytest.approx(1.10)

    # Delete t1; both daily_spend and monthly_spend must retain its spend
    assert await storage.delete_task(t1.id) is True

    assert await storage.get_daily_usd_spent() == pytest.approx(1.10)
    assert await storage.get_daily_usd_spent(today_day) == pytest.approx(1.10)
    assert await storage.get_monthly_usd_spent(today_month) == pytest.approx(1.10)
    daily_tokens = await storage.get_daily_token_usage(today_day)
    assert daily_tokens.prompt_tokens == 300
    assert daily_tokens.candidate_tokens == 150
    assert daily_tokens.total_tokens == 450

    # New session t2 has $0 task spend, but daily cap ($1.00) is already exceeded
    verdict = await controller.check_budget(t2)
    assert verdict.allowed is False
    assert verdict.daily_usd_spent == pytest.approx(1.10)
    assert verdict.daily_usd_limit == pytest.approx(1.00)
    assert "Daily budget exceeded" in (verdict.reason or "")

    # Re-initializing DB preserves daily_spend without double-counting
    await storage.initialize()
    assert await storage.get_daily_usd_spent(today_day) == pytest.approx(1.10)


@pytest.mark.asyncio
async def test_daily_spend_backfill_migration_is_idempotent(tmp_path: Path):
    import aiosqlite

    db_path = tmp_path / "wm_backfill.db"
    storage = SQLiteStorageAdapter(db_path=db_path)
    await storage.initialize()

    t1 = Task(id="task_bf", title="backfill", prompt="backfill")
    await storage.upsert_task(t1)
    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_bf1",
            task_id=t1.id,
            subagent_run_id=None,
            role="orchestrator",
            model_id="gemini-4-argon",
            usage=TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150),
            usd_cost=0.40,
            timestamp="2026-11-20T09:00:00+00:00",
        )
    )
    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_bf2",
            task_id=t1.id,
            subagent_run_id=None,
            role="orchestrator",
            model_id="gemini-4-argon",
            usage=TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150),
            usd_cost=0.35,
            timestamp="2026-11-20T18:00:00+00:00",
        )
    )

    # Simulate pre-migration database where daily_spend is empty while cost_ledger has rows
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("DELETE FROM daily_spend")
        await conn.commit()

    assert await storage.get_daily_usd_spent("2026-11-20") == pytest.approx(0.0)

    # Startup migration backfills daily_spend from cost_ledger
    await storage.initialize()
    assert await storage.get_daily_usd_spent("2026-11-20") == pytest.approx(0.75)

    # Subsequent initializations must not double-count
    await storage.initialize()
    assert await storage.get_daily_usd_spent("2026-11-20") == pytest.approx(0.75)


@pytest.mark.asyncio
async def test_america_los_angeles_bucketing_and_ledger_survives_session_delete(
    tmp_path: Path,
):
    import aiosqlite

    db_path = tmp_path / "wm_la_tz.db"
    # Pre-seed a legacy cost_ledger table with ON DELETE CASCADE to verify migration
    async with aiosqlite.connect(db_path) as conn:
        await conn.executescript(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                mode TEXT NOT NULL,
                domain TEXT,
                target TEXT,
                pipeline_template TEXT,
                conversation_id TEXT,
                worktree_path TEXT,
                branch_name TEXT,
                touched_repos_json TEXT NOT NULL DEFAULT '[]',
                max_usd REAL,
                extra_usd_granted REAL NOT NULL DEFAULT 0.0,
                pending_question TEXT,
                review_summary TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE cost_ledger (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                subagent_run_id TEXT,
                role TEXT NOT NULL,
                model_id TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL,
                cached_tokens INTEGER NOT NULL,
                candidate_tokens INTEGER NOT NULL,
                thoughts_tokens INTEGER NOT NULL,
                total_tokens INTEGER NOT NULL,
                usd_cost REAL NOT NULL,
                timestamp TEXT NOT NULL,
                FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
            );
            """
        )
        await conn.commit()

    storage = SQLiteStorageAdapter(db_path=db_path, billing_timezone="America/Los_Angeles")
    await storage.initialize()

    t1 = Task(id="session_la1", title="Evening PST run", prompt="upgrade builder")
    await storage.upsert_task(t1)

    # 2026-12-27T07:30:14Z is 2026-12-26 23:30:14 PST -> must bucket into 2026-12-26
    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_la_dec26",
            task_id=t1.id,
            subagent_run_id=None,
            role="orchestrator",
            model_id="gemini-4-neon",
            usage=TokenUsage(
                prompt_tokens=200_000,
                cached_tokens=150_000,
                candidate_tokens=4_000,
                thoughts_tokens=2_000,
                total_tokens=206_000,
            ),
            usd_cost=9.12,
            timestamp="2026-12-27T07:30:14+00:00",
        )
    )
    # 2026-12-01T03:00:00Z is 2026-11-30 19:00:00 PST -> must bucket into 2026-11 / 2026-11-30
    await storage.record_cost_entry(
        CostLedgerEntry(
            id="cost_la_nov30",
            task_id=t1.id,
            subagent_run_id=None,
            role="reviewer",
            model_id="gemini-helium",
            usage=TokenUsage(prompt_tokens=50_000, candidate_tokens=1_000, total_tokens=51_000),
            usd_cost=1.50,
            timestamp="2026-12-01T03:00:00+00:00",
        )
    )

    assert await storage.get_daily_usd_spent("2026-12-26") == pytest.approx(9.12)
    assert await storage.get_daily_usd_spent("2026-12-27") == pytest.approx(0.0)
    assert await storage.get_daily_usd_spent("2026-11-30") == pytest.approx(1.50)
    assert await storage.get_monthly_usd_spent("2026-12") == pytest.approx(9.12)
    assert await storage.get_monthly_usd_spent("2026-11") == pytest.approx(1.50)

    dec_days = await storage.list_daily_spend("2026-12")
    assert len(dec_days) == 1
    assert dec_days[0][0] == "2026-12-26"
    assert dec_days[0][1] == pytest.approx(9.12)

    # Deleting the session MUST NOT cascade-delete cost_ledger or zero out breakdowns
    assert await storage.delete_task(t1.id) is True
    breakdowns = await storage.get_cost_breakdowns()
    assert sum(r["usd_cost"] for r in breakdowns["by_role"]) == pytest.approx(10.62)
    assert sum(m["usd_cost"] for m in breakdowns["by_model"]) == pytest.approx(10.62)
    assert breakdowns["by_session"][0]["status"] == "DELETED"


def test_flex_service_tier_discount_and_cache_savings():
    pricing = ModelPricing(
        model_id="gemini-4-neon",
        input_cost_per_1m=3.0,
        cached_input_cost_per_1m=0.15,
        output_cost_per_1m=15.0,
        thinking_cost_per_1m=15.0,
    )
    usage = TokenUsage(
        prompt_tokens=1_000_000,
        cached_tokens=800_000,
        candidate_tokens=10_000,
        thoughts_tokens=10_000,
        total_tokens=1_020_000,
    )
    std_usd = pricing.calculate_usd(usage)
    flex_usd = pricing.calculate_usd(usage, service_tier="flex")
    assert flex_usd == pytest.approx(std_usd * 0.5)
    # 800k cached tokens * ($3.00 - $0.15)/1M = $2.28 saved
    assert pricing.calculate_cache_savings_usd(usage) == pytest.approx(2.28)





