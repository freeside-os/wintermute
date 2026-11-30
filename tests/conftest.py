"""Pytest fixtures shared across Wintermute unit and integration tests."""

import pytest


@pytest.fixture(autouse=True)
def _isolate_straylight_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent STRAYLIGHT_* env vars exported by the root justfile from leaking into tests."""
    for var in (
        "STRAYLIGHT_PACKAGES_ROOT",
        "STRAYLIGHT_BUILDER_OUTPUT_ROOT",
        "STRAYLIGHT_BUILDER_ROOT",
    ):
        monkeypatch.delenv(var, raising=False)
