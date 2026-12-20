"""Test environment: offline, and independent of the developer's shell.

The model settings in quote_desk.config are read from the environment at import. The extraction tests
written before the provider interface use an OpenAI-shaped fake client and the OpenAI default model
names (the ones the recorded demo run was made with), so the session pins QUOTE_DESK_LLM_PROVIDER to
openai and clears every other QUOTE_DESK_LLM_* variable before the package is imported. No key is
set; tests that need another provider build their settings explicitly.

The provider keys are removed from the environment for the whole session (so a test can never reach a
live provider, even when the developer forgot `env -u`), the extraction cache is redirected to a
temporary folder (so tests never write into <repo>/cache), and the run fails if the repository's
cache/ folder gained a file anyway.
"""
import os
import tempfile
from pathlib import Path

for _var in [v for v in os.environ if v.startswith("QUOTE_DESK_LLM_")]:
    del os.environ[_var]
os.environ["QUOTE_DESK_LLM_PROVIDER"] = "openai"
for _key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
    os.environ.pop(_key, None)

import pytest  # noqa: E402

REPO_CACHE = Path(__file__).resolve().parents[1] / "cache"


def snapshot_repo_cache() -> frozenset[str]:
    return frozenset(p.name for p in REPO_CACHE.iterdir()) if REPO_CACHE.is_dir() else frozenset()


_CACHE_AT_START = snapshot_repo_cache()


@pytest.fixture(scope="session")
def repo_cache_at_start() -> frozenset[str]:
    """File names in <repo>/cache when the session started."""
    return _CACHE_AT_START


@pytest.fixture(scope="session", autouse=True)
def _isolated_cache_and_env():
    """Point the extraction cache at a temporary folder and keep the developer's .env out of the tests.
    extract.py reads config.CACHE_DIR and config.ENV_FILE at call time, so patching the module works."""
    from quote_desk import config
    with tempfile.TemporaryDirectory(prefix="quote-desk-test-cache-") as tmp:
        mp = pytest.MonkeyPatch()
        mp.setattr(config, "CACHE_DIR", Path(tmp) / "cache")
        mp.setattr(config, "ENV_FILE", Path(tmp) / "no.env")
        yield
        mp.undo()


def pytest_sessionfinish(session, exitstatus):
    added = snapshot_repo_cache() - _CACHE_AT_START
    if added:
        print(f"\nERROR: the test run wrote into {REPO_CACHE}: {sorted(added)[:5]}")
        session.exitstatus = 1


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
