"""Unit tests for automatic pricing discovery, SQLite caching, and local zero-cost models."""

from pathlib import Path

import pytest

from app.adapters.outbound.pricing_catalog import PricingCatalogAdapter
from app.adapters.outbound.sqlite_storage import SQLiteStorageAdapter
from app.bootstrap.config import ModelProfile, load_config


@pytest.mark.asyncio
async def test_local_models_resolve_zero_cost(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm.db")
    await storage.initialize()

    adapter = PricingCatalogAdapter(config=cfg, storage=storage)
    local_profile = ModelProfile(
        alias="local_coder",
        provider="openai_compat",
        model="Qwen/Qwen2.5-Coder-32B-Instruct",
        base_url="http://localhost:8000/v1",
        lightweight=True,
    )
    local_pricing = await adapter.resolve_pricing(local_profile)
    assert local_pricing.input_cost_per_1m == 0.0
    assert local_pricing.output_cost_per_1m == 0.0
    assert local_pricing.source == "local_zero_cost"


@pytest.mark.asyncio
async def test_models_dev_discovery_and_sqlite_cache(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm.db")
    await storage.initialize()

    calls: list[str] = []

    async def fake_fetcher(url: str) -> dict:
        calls.append(url)
        return {
            "google": {
                "models": {
                    "gemini-4-neon": {
                        "id": "gemini-4-neon",
                        "cost": {
                            "input": 2.5,
                            "output": 15.0,
                            "cache_read": 0.5,
                            "reasoning": 15.0,
                        },
                    },
                    "gemini-4-hydrogen": {
                        "id": "gemini-4-hydrogen",
                        "cost": {
                            "input": 0.6,
                            "output": 4.0,
                            "cache_read": 0.15,
                        },
                    },
                }
            }
        }

    adapter = PricingCatalogAdapter(
        config=cfg, storage=storage, feed_fetcher=fake_fetcher
    )
    catalog = await adapter.sync_catalog()
    assert catalog["gemini-4-neon"].input_cost_per_1m == 2.5
    assert catalog["gemini-4-neon"].output_cost_per_1m == 15.0
    assert catalog["gemini-4-hydrogen"].cached_input_cost_per_1m == 0.15
    assert len(calls) == 1

    # Fresh adapter reading from SQLite cache should not hit network
    adapter2 = PricingCatalogAdapter(
        config=cfg, storage=storage, feed_fetcher=fake_fetcher
    )
    resolved = await adapter2.resolve_pricing(cfg.models["neon"])
    assert resolved.input_cost_per_1m == 2.5
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_litellm_fallback_and_offline_tier_fallback(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm.db")
    await storage.initialize()

    async def litellm_fallback_fetcher(url: str) -> dict:
        if "models.dev" in url:
            raise ConnectionError("models.dev down")
        return {
            "gemini/gemini-4-hydrogen": {
                "input_cost_per_token": 0.000001,
                "output_cost_per_token": 0.000004,
                "cache_read_input_token_cost": 0.00000025,
            }
        }

    adapter = PricingCatalogAdapter(
        config=cfg, storage=storage, feed_fetcher=litellm_fallback_fetcher
    )
    catalog = await adapter.sync_catalog()
    assert catalog["gemini-4-hydrogen"].input_cost_per_1m == 1.0
    assert catalog["gemini-4-hydrogen"].output_cost_per_1m == 4.0

    # Offline completely -> tier fallback
    async def offline_fetcher(url: str) -> dict:
        raise OSError("offline")

    offline_adapter = PricingCatalogAdapter(
        config=cfg,
        storage=SQLiteStorageAdapter(db_path=tmp_path / "offline.db"),
        feed_fetcher=offline_fetcher,
    )
    await offline_adapter.storage.initialize()
    neon_fallback = await offline_adapter.resolve_pricing(cfg.models["neon"])
    assert neon_fallback.source == "tier_fallback:pro"
    assert neon_fallback.input_cost_per_1m == pytest.approx(3.0)
    assert neon_fallback.output_cost_per_1m == pytest.approx(15.0)
    helium_fallback = await offline_adapter.resolve_pricing(cfg.models["helium"])
    assert helium_fallback.source == "tier_fallback:mid"
    assert helium_fallback.input_cost_per_1m == pytest.approx(1.5)
    assert helium_fallback.output_cost_per_1m == pytest.approx(7.5)


@pytest.mark.asyncio
async def test_first_party_provider_priority_and_config_override(tmp_path: Path):
    default_toml = Path(__file__).resolve().parents[2] / "wintermute.toml"
    cfg = load_config(workspace_root=tmp_path, default_toml_path=default_toml)
    storage = SQLiteStorageAdapter(db_path=tmp_path / "wm_prio.db")
    await storage.initialize()

    async def noisy_models_dev_fetcher(_url: str) -> dict:
        # Third-party proxy providers appear AFTER google with wrong/discounted rates
        # and low-cost/fast variants; google's official rates must still win.
        return {
            "google": {
                "models": {
                    "gemini-3.8-flash": {
                        "id": "gemini-3.8-flash",
                        "cost": {"input": 0.75, "output": 3.75, "cache_read": 0.075},
                    },
                    "gemini-4-neon": {
                        "id": "gemini-4-neon",
                        "cost": {"input": 3.0, "output": 15.0, "cache_read": 0.15},
                    },
                }
            },
            "uplinkswitch": {
                "models": {
                    "gemini-3.8-flash": {
                        "id": "gemini-3.8-flash",
                        "cost": {"input": 0.49, "output": 2.25, "cache_read": 0.049},
                    },
                }
            },
            "302ai": {
                "models": {
                    "gemini-4-neon": {
                        "id": "gemini-4-neon",
                        "cost": {"input": 3.0, "output": 15.0, "cache_read": 0.75},
                    },
                }
            },
            "infer": {
                "models": {
                    "infer/gemini-4-helium:low-cost": {
                        "id": "infer/gemini-4-helium:low-cost",
                        "cost": {"input": 0.20, "output": 0.80},
                    },
                }
            },
            "cloudflare-ai-gateway": {
                "models": {
                    "google/gemini-helium": {
                        "id": "google/gemini-helium",
                        "cost": {"input": 1.5, "output": 7.5, "cache_read": 0.075},
                    },
                }
            },
        }

    adapter = PricingCatalogAdapter(
        config=cfg, storage=storage, feed_fetcher=noisy_models_dev_fetcher
    )
    catalog = await adapter.sync_catalog(force=True)
    assert catalog["gemini-4-neon"].source == "models.dev:google"
    assert catalog["gemini-4-neon"].cached_input_cost_per_1m == pytest.approx(0.15)
    assert catalog["gemini-helium"].input_cost_per_1m == pytest.approx(1.5)

    flash_profile = ModelProfile(alias="flash", provider="gemini", model="gemini-3.8-flash")
    flash_pricing = await adapter.resolve_pricing(flash_profile)
    assert flash_pricing.source == "models.dev:google"
    assert flash_pricing.input_cost_per_1m == pytest.approx(0.75)

    # Explicit TOML pricing override takes precedence over cached/catalog pricing
    override_profile = ModelProfile(
        alias="custom_neon",
        provider="gemini",
        model="gemini-4-neon",
        input_cost_per_1m=3.5,
        cached_input_cost_per_1m=0.35,
        output_cost_per_1m=17.5,
    )
    override_pricing = await adapter.resolve_pricing(override_profile)
    assert override_pricing.source == "config_override"
    assert override_pricing.input_cost_per_1m == pytest.approx(3.5)
    assert override_pricing.thinking_cost_per_1m == pytest.approx(17.5)


