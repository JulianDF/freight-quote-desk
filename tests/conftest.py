"""Test environment: offline, and independent of the developer's shell.

The model settings in quote_desk.config are read from the environment at import. The extraction tests
written before the provider interface use an OpenAI-shaped fake client and the OpenAI default model
names (the ones the recorded demo run was made with), so the session pins QUOTE_DESK_LLM_PROVIDER to
openai and clears every other QUOTE_DESK_LLM_* variable before the package is imported. No key is
set; tests that need another provider build their settings explicitly.
"""
import os

for _var in [v for v in os.environ if v.startswith("QUOTE_DESK_LLM_")]:
    del os.environ[_var]
os.environ["QUOTE_DESK_LLM_PROVIDER"] = "openai"

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _desk_clock(monkeypatch):
    """Outside demo mode the desk refuses to approve or send a quote whose validity or rate rows have
    ended. The test requests and the demo rate sheets are dated September 2026, so the desk's clock is
    pinned to 8 September 2026 (inside their validity). Tests of the expiry rule set their own date."""
    from datetime import date
    from quote_desk.app import workflow
    monkeypatch.setattr(workflow, "today", lambda: date(2026, 9, 8))


@pytest.fixture(autouse=True)
def _reset_saved_brand_kit():
    """The server points the brand loader at its saved kit; put the configured kit back after each test."""
    yield
    from quote_desk import brand, config
    config.BRAND_SAVED_DIR = None
    brand.reload()
