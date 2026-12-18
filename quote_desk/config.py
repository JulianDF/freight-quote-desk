"""Settings for the Quote Desk pipeline: paths, model, thresholds, reference data.

Ground truth is deliberately not named here: only evaluate.py may locate it.
"""
import os
from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path

# --- Paths -------------------------------------------------------------------
APP_DIR = Path(__file__).resolve().parent
REPO_DIR = APP_DIR.parent
DEMO_DIR = REPO_DIR / "demo"  # the synthetic demo data; the server loads it only in demo mode
# Data folder (inbox, rate sheets, pricing rules, recorded runs): QUOTE_DESK_DATA_DIR, default demo/
# for the command-line tools. The server sets it at start-up with use_data_dir() (see app_data_dir()).
DATA_DIR = Path(os.environ.get("QUOTE_DESK_DATA_DIR") or DEMO_DIR)
# Brand kit folder (brand.json): QUOTE_DESK_BRAND_DIR, default brand/default/.
BRAND_DIR = Path(os.environ.get("QUOTE_DESK_BRAND_DIR") or REPO_DIR / "brand" / "default")
# The kit saved on the server's Branding screen (<data folder>/brand); used instead of BRAND_DIR when it
# holds a brand.json. None outside the server.
BRAND_SAVED_DIR: Path | None = None
RATE_SHEETS_DIR = DATA_DIR / "rate_sheets"
INBOX_DIR = DATA_DIR / "inbox"
EMAILS_FILE = INBOX_DIR / "emails.jsonl"
ATTACHMENTS_DIR = INBOX_DIR / "attachments"
CACHE_DIR = REPO_DIR / "cache"
OUT_DIR = REPO_DIR / "out"
ENV_FILE = REPO_DIR / ".env"

# --- AI extraction --------------------------------------------------------
# The model provider and models come from the environment only (see .env.example):
#   QUOTE_DESK_LLM_PROVIDER        anthropic | openai | fake; unset means no live extraction
#   QUOTE_DESK_LLM_MODEL           default: the provider's row in LLM_DEFAULTS
#   QUOTE_DESK_LLM_FALLBACK_MODEL  model to escalate one failed email to; "none" turns escalation off.
#                                  Unset: the provider's default fallback when QUOTE_DESK_LLM_MODEL is
#                                  also unset, otherwise no escalation.
#   QUOTE_DESK_LLM_EFFORT          optional (low, medium, high...); default: the provider's row
#   ANTHROPIC_API_KEY / OPENAI_API_KEY  the provider's own key variable
LLM_DEFAULTS = {
    "anthropic": {"model": "claude-haiku-5-5", "fallback_model": "claude-sonnet-5-5", "effort": None,
                  "key_env": "ANTHROPIC_API_KEY"},
    # The recorded demo run (demo/runs/*_all-v3.json) was made with these models and this effort.
    "openai": {"model": "gpt-6-luna", "fallback_model": "gpt-6.1-sol", "effort": "low",
               "key_env": "OPENAI_API_KEY"},
    "fake": {"model": "fake-model", "fallback_model": "fake-fallback-model", "effort": None, "key_env": None},
}
LLM_PROVIDERS = tuple(LLM_DEFAULTS)
_NO_FALLBACK = {"none", "off", "false", "0", "-"}


@dataclass(frozen=True)
class LLMSettings:
    provider: str | None
    model: str | None
    fallback_model: str | None
    effort: str | None


def llm_settings(environ=None) -> LLMSettings:
    """Provider, models and effort from the environment (os.environ unless a mapping is given).
    Never raises: an unknown provider is reported when a provider is built (providers.get_provider)."""
    env = os.environ if environ is None else environ
    get = lambda k: (env.get(k) or "").strip() or None
    provider = (get("QUOTE_DESK_LLM_PROVIDER") or "").lower() or None
    defaults = LLM_DEFAULTS.get(provider or "", {})
    model = get("QUOTE_DESK_LLM_MODEL")
    fallback = get("QUOTE_DESK_LLM_FALLBACK_MODEL")
    if fallback is None:
        fallback = None if model else defaults.get("fallback_model")
    elif fallback.lower() in _NO_FALLBACK:
        fallback = None
    return LLMSettings(provider=provider, model=model or defaults.get("model"), fallback_model=fallback,
                       effort=get("QUOTE_DESK_LLM_EFFORT") or defaults.get("effort"))


# Resolved once at import, for the batch CLI and the evaluation scripts. Live callers can pass their
# own LLMSettings to extract.extract_request. Read at call time, so tests may monkeypatch them.
_LLM = llm_settings()
LLM_PROVIDER = _LLM.provider
MODEL = _LLM.model
FALLBACK_MODEL = _LLM.fallback_model  # per failed email, or per segment
REASONING_EFFORT = _LLM.effort


def current_llm_settings() -> LLMSettings:
    return LLMSettings(LLM_PROVIDER, MODEL, FALLBACK_MODEL, REASONING_EFFORT)


# Segments routed straight to the fallback model, e.g. {"pdf": FALLBACK_MODEL}. Empty by default.
SEGMENT_MODEL: dict[str, str] = {}
# Escalate one email to the fallback model when the default model refuses, fails the schema,
# or returns a value whose quote is not in the source.
ESCALATE_ON_FAILURE = True
MAX_WORKERS = 6
RUNS_DIR = DATA_DIR / "runs"  # one summary per extraction run: models, tokens, cost

# Optional per-model prices for cost reporting: USD per million tokens (input, cached input, output).
# A model not listed here has its cost reported as unknown (None), never as zero.
# These are estimates for the cost report only, not billing figures: check them against your provider's
# current price list. OpenAI figures were taken 2026-10-01, Anthropic figures 2026-11-03 (Haiku 5.5 rate
# for prompts up to 100K tokens; cache reads 0.1x input on Haiku 5.5, $0.10 on Sonnet 5.5). Prompt-cache
# writes (1.25x input) are priced as plain input here.
PRICE_PER_M_TOKENS = {
    "gpt-6-luna": (0.10, 0.01, 0.50),
    "gpt-6-sol": (2.00, 0.20, 10.00),
    "gpt-6.1-sol": (2.00, 0.10, 10.00),
    "claude-haiku-5-5": (0.10, 0.01, 0.50),
    "claude-sonnet-5-5": (2.00, 0.10, 10.00),
}

# --- Pricing and queue rules (pricing_rules.md in the data folder) -----------------------
SERVICES = ("groupage", "ftl", "fcl", "lcl")

# Margin on price: price = cost / (1 - margin).
TARGET_MARGIN = {"groupage": D("0.14"), "ftl": D("0.10"), "lcl": D("0.15"), "fcl": D("0.11")}
MARGIN_FLOOR = {"groupage": D("0.08"), "ftl": D("0.08"), "lcl": D("0.10"), "fcl": D("0.10")}

SENIOR_REVIEW_ABOVE_EUR = D("10000")
ROUND_TO_EUR = D("5")

ROAD_VALIDITY_DAYS = 14
SEA_VALIDITY_DAYS = 7  # or the rate sheet's valid-to date, whichever comes first

# Out of gauge: any piece beyond these (metres) goes to senior review.
MAX_PIECE_WIDTH_M = D("2.4")
MAX_PIECE_HEIGHT_M = D("2.6")
MAX_PIECE_LENGTH_M = D("13.6")

# Haulage and delivery distance when the destination is the port city itself.
PORT_CITY_KM = 15

# Weight columns in the groupage tariff: upper bound (kg) -> column name.
GROUPAGE_WEIGHT_COLUMNS = [
    (300, "eur_per_100kg_0_300"),
    (500, "eur_per_100kg_301_500"),
    (1000, "eur_per_100kg_501_1000"),
    (2500, "eur_per_100kg_1001_2500"),
    (5000, "eur_per_100kg_2501_5000"),
    (10000, "eur_per_100kg_5001_10000"),
]
GROUPAGE_KG_PER_CBM = 333
GROUPAGE_KG_PER_LDM = 1850

CONTAINER_TYPES = ("20GP", "40GP", "40HC")

# --- Reference data ------------------------------------------------------------
# Countries of cities that appear in the distance table but not in the FTL sheet
# (the FTL sheet supplies the rest).
EXTRA_CITY_COUNTRY = {
    "Barcelona": "ES",
    "Genoa": "IT",
    "Ljubljana": "SI",
    "Poznan": "PL",
    "Wroclaw": "PL",
}

# Local-language and alternative spellings -> the name used in the rate sheets.
CITY_ALIASES = {
    "münchen": "Munich", "muenchen": "Munich", "monaco di baviera": "Munich",
    "köln": "Cologne", "koeln": "Cologne", "colonia": "Cologne",
    "nürnberg": "Nuremberg", "nuernberg": "Nuremberg", "norimberga": "Nuremberg",
    "frankfurt am main": "Frankfurt", "francoforte": "Frankfurt",
    "milano": "Milan", "mailand": "Milan",
    "torino": "Turin", "turin": "Turin",
    "genova": "Genoa", "genua": "Genoa",
    "padova": "Padua", "firenze": "Florence", "florenz": "Florence",
    "wien": "Vienna", "vienna": "Vienna",
    "zürich": "Zurich", "zuerich": "Zurich", "zurigo": "Zurich",
    "praha": "Prague", "prag": "Prague", "praga": "Prague",
    "antwerpen": "Antwerp", "anversa": "Antwerp",
    "lione": "Lyon", "parigi": "Paris",
    "poznań": "Poznan", "wrocław": "Wroclaw", "breslau": "Wroclaw",
    "brescia": "Brescia", "bergamo": "Bergamo", "verona": "Verona",
    "rotterdam": "Rotterdam", "amburgo": "Hamburg",
    "barcellona": "Barcelona", "lubiana": "Ljubljana", "laibach": "Ljubljana",
}

# Sea port names -> UN/LOCODE, in addition to the names printed in the rate sheets.
SEA_PORT_ALIASES = {
    "shanghai": "CNSHA",
    "ningbo": "CNNGB",
    "shenzhen": "CNYTN", "yantian": "CNYTN", "shenzhen yantian": "CNYTN",
    "ho chi minh": "VNSGN", "ho chi minh city": "VNSGN", "saigon": "VNSGN", "cat lai": "VNSGN",
    "rotterdam": "NLRTM",
    "hamburg": "DEHAM", "amburgo": "DEHAM",
    "genoa": "ITGOA", "genova": "ITGOA", "genua": "ITGOA",
}

# Default port of discharge: Genoa for Italy, otherwise the shorter haul of these two.
DEFAULT_POD_ITALY = "ITGOA"
DEFAULT_POD_CANDIDATES = ("NLRTM", "DEHAM")

# --- Review timer ---------------------------------------------------------------------
REVIEW_IDLE_SECONDS = 120  # the in-page timer stops counting after this long without input


# --- Server application (quote_desk/app) ------------------------------------------------
# All read from the environment at call time (see .env.example):
#   QUOTE_DESK_DEMO             1: demo mode, 0: real mode, unset: demo mode when no LLM provider is set
#   QUOTE_DESK_DATABASE_URL     SQLAlchemy URL; default: a SQLite file in the data folder
#   QUOTE_DESK_SECRET_KEY       signs the session cookie; required outside demo mode
#   QUOTE_DESK_ADMIN_USER       login name (default admin)
#   QUOTE_DESK_ADMIN_PASSWORD   login password; required outside demo mode and must not be "admin"
#   QUOTE_DESK_PUBLIC_URL       base for links in customer emails (accept links), e.g. https://quotes.example.com
#   QUOTE_DESK_COOKIE_SECURE    1: session cookie only over HTTPS (default 1 outside demo mode)
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _env(environ=None):
    return os.environ if environ is None else environ


def _get(env, key: str) -> str | None:
    return (env.get(key) or "").strip() or None


def is_demo(environ=None) -> bool:
    """Demo mode: QUOTE_DESK_DEMO=1 on, =0 off; unset, on when no LLM provider is configured."""
    env = _env(environ)
    flag = (_get(env, "QUOTE_DESK_DEMO") or "").lower()
    if flag in _TRUE:
        return True
    if flag in _FALSE:
        return False
    return llm_settings(env).provider is None


def app_data_dir(environ=None) -> Path:
    """Data folder for the server: the demo folder in demo mode, otherwise QUOTE_DESK_DATA_DIR
    (default ./data in the repository). Rate sheets are read from <data folder>/rate_sheets."""
    env = _env(environ)
    if is_demo(env):
        return DEMO_DIR
    return Path(_get(env, "QUOTE_DESK_DATA_DIR") or REPO_DIR / "data").resolve()


def app_state_dir(environ=None) -> Path:
    """The server's writable folder (saved brand kit; outside demo mode also the rate sheets).

    Outside demo mode it is the data folder. In demo mode the data comes from demo/, so the writable
    folder is QUOTE_DESK_DATA_DIR when set (docker-compose.yml points it at the app-data volume), else
    var/ in the repository. Never inside demo/."""
    env = _env(environ)
    if not is_demo(env):
        return app_data_dir(env)
    configured = _get(env, "QUOTE_DESK_DATA_DIR")
    path = Path(configured).resolve() if configured else (REPO_DIR / "var").resolve()
    demo = DEMO_DIR.resolve()
    if path == demo or demo in path.parents:
        path = (REPO_DIR / "var").resolve()
    return path


def use_data_dir(path: Path) -> None:
    """Point the pipeline (rate sheets, inbox, runs) at another data folder, at run time."""
    global DATA_DIR, RATE_SHEETS_DIR, INBOX_DIR, EMAILS_FILE, ATTACHMENTS_DIR, RUNS_DIR
    DATA_DIR = Path(path)
    RATE_SHEETS_DIR = DATA_DIR / "rate_sheets"
    INBOX_DIR = DATA_DIR / "inbox"
    EMAILS_FILE = INBOX_DIR / "emails.jsonl"
    ATTACHMENTS_DIR = INBOX_DIR / "attachments"
    RUNS_DIR = DATA_DIR / "runs"
    from quote_desk import pricing  # late import: pricing imports this module
    pricing.default_book.cache_clear()


def database_url(environ=None) -> str:
    env = _env(environ)
    url = _get(env, "QUOTE_DESK_DATABASE_URL")
    if url:
        return url
    folder = REPO_DIR / "var" if is_demo(env) else app_data_dir(env)
    folder.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{folder / 'quote-desk.sqlite3'}"


DEMO_ADMIN_USER = "admin"
DEMO_ADMIN_PASSWORD = "admin"


@dataclass(frozen=True)
class AppSettings:
    demo: bool
    database_url: str
    secret_key: str | None
    admin_user: str
    admin_password: str | None
    public_url: str
    cookie_secure: bool
    data_dir: Path
    state_dir: Path | None = None  # writable folder (app_state_dir); None means data_dir
    public_url_set: bool = False  # QUOTE_DESK_PUBLIC_URL was given (not the localhost default)


def app_settings(environ=None) -> AppSettings:
    env = _env(environ)
    demo = is_demo(env)
    secure = (_get(env, "QUOTE_DESK_COOKIE_SECURE") or ("0" if demo else "1")).lower() in _TRUE
    return AppSettings(
        demo=demo,
        database_url=database_url(env),
        secret_key=_get(env, "QUOTE_DESK_SECRET_KEY"),
        admin_user=_get(env, "QUOTE_DESK_ADMIN_USER") or DEMO_ADMIN_USER,
        admin_password=_get(env, "QUOTE_DESK_ADMIN_PASSWORD"),
        public_url=(_get(env, "QUOTE_DESK_PUBLIC_URL") or "http://localhost:8000").rstrip("/"),
        cookie_secure=secure,
        data_dir=app_data_dir(env),
        state_dir=app_state_dir(env),
        public_url_set=bool(_get(env, "QUOTE_DESK_PUBLIC_URL")),
    )
