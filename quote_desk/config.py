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
    # The recorded demo run (demo/runs/*_all-v3.json) records this model and effort; its header names
    # the fallback gpt-6-sol (no request was escalated in that run).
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

# Caps on what one request sends to the model (extract.py): a huge or hostile email cannot fill the
# prompt or run up the bill. What is cut is said in the text the model sees.
MAX_BODY_CHARS = 30_000
MAX_ATTACHMENT_CHARS = 40_000  # per attachment
MAX_TOTAL_TEXT_CHARS = 120_000  # email and attachments together
MAX_SCANNED_PAGES = 8  # page images per request
# Retries on rate limits, overload and network errors, after the SDK's own retries (extract.py).
TRANSIENT_RETRY_PAUSES = (5.0, 20.0)  # seconds; a Retry-After header within MAX_PAUSE_SECONDS is used instead
MAX_PAUSE_SECONDS = 60.0
# Client settings for both SDKs (quote_desk/providers). The SDKs retry 429 / 5xx / connection errors
# themselves, with backoff and Retry-After, this many times; extract.py adds one bounded retry on top.
REQUEST_TIMEOUT_SECONDS = 120.0
SDK_MAX_RETRIES = 2
MAX_OUTPUT_TOKENS = 16000  # output ceiling per call, both providers (includes reasoning / thinking tokens)

# --- Attachment parsing limits (parse.py) ------------------------------------------------------------
# Limits per attachment.
MAX_XLSX_SHEETS = 20
MAX_XLSX_ROWS_PER_SHEET = 5_000  # rows scanned (empty rows count, so a sheet of blank rows stops too)
MAX_XLSX_CELLS = 50_000  # non-empty cells kept over all sheets
MAX_XLSX_UNCOMPRESSED_BYTES = 150 * 1024 * 1024  # zip bomb guard on the unpacked parts
MAX_CELL_CHARS = 2_000
MAX_TEXT_CHARS = 200_000  # characters of text kept per attachment (cells, or PDF pages)
MAX_PDF_PAGES = 40
# Rendering a scanned page to an image.
MIN_PAGE_POINTS = 1.0  # smaller than 1 pt on a side is not a real page
MAX_PAGE_ASPECT = 20.0
MAX_RENDER_SIDE_PX = 4_000
MAX_RENDER_PIXELS = 16_000_000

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

# --- House-rule constants of the pricing engine (pricing.py) -----------------------------------------
# CFS handling minimum, used only when the CFS row does not state its own ("..., minimum 75" in its unit,
# or a minimum_eur column).
CFS_MINIMUM_EUR = D("75")
# Maximum cargo payload per container type, kg (typical carrier figures). Cargo heavier than the
# containers can carry goes to senior review.
CONTAINER_MAX_PAYLOAD_KG = {"20GP": D("28000"), "40GP": D("26500"), "40HC": D("26500")}
# Inside width of a trailer, metres: non-stackable cargo takes floor area / width loading metres.
TRAILER_WIDTH_M = D("2.4")
# What the engine prices for each sea Incoterm. The house rule quotes the importer's side: ocean freight
# and destination charges (THC, port-to-door delivery, documentation, import customs), plus origin pick-up
# and export clearance when the buyer takes the goods at the seller's door (EXW, FCA). Any other term
# (CFR, CIF, CPT, CIP, DAP, DPU, DDP, FAS, or none) shifts costs to the seller or needs a scope the
# sheets do not price (duties, insurance): such a request is priced on the FOB scope and flagged for
# senior review, never quoted silently.
SEA_INCOTERM_SCOPE = {
    "EXW": frozenset({"origin", "ocean", "destination"}),
    "FCA": frozenset({"origin", "ocean", "destination"}),
    "FOB": frozenset({"ocean", "destination"}),
}

# --- Queue rules (rules.py) ----------------------------------------------------------------------
# A chaser, reply or duplicate links only to a request received at most this long before it.
LINK_WINDOW_DAYS = 60
# Free-mail domains: a shared domain there says nothing about being the same customer.
FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "hotmail.it", "hotmail.de", "live.com", "live.it",
    "live.de", "msn.com", "yahoo.com", "yahoo.it", "yahoo.de", "yahoo.co.uk", "icloud.com", "me.com", "mac.com",
    "aol.com", "gmx.de", "gmx.net", "gmx.at", "gmx.ch", "web.de", "t-online.de", "freenet.de", "libero.it",
    "virgilio.it", "tiscali.it", "alice.it", "tim.it", "fastwebnet.it", "proton.me", "protonmail.com", "mail.com",
    "yandex.com", "yandex.ru", "zoho.com", "bluewin.ch", "orange.fr", "wanadoo.fr", "free.fr", "seznam.cz", "wp.pl",
    "o2.pl", "onet.pl", "interia.pl",
}
PAST_PICKUP_DAYS = 7  # a pick-up date more than this before the received date gets a warning
FAR_PICKUP_DAYS = 300  # ... and one more than this after it (often a wrong year)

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
#   QUOTE_DESK_ADMIN_PASSWORD   login password; required outside demo mode, at least 12 characters, not "admin"
#   QUOTE_DESK_PUBLIC_URL       base for links in customer emails (accept links), e.g. https://quotes.example.com;
#                               required outside demo mode, https:// unless the host is localhost
#   QUOTE_DESK_COOKIE_SECURE    1: session cookie only over HTTPS (default 1 outside demo mode)
#   QUOTE_DESK_PURGE_DEMO_DATA  1: outside demo mode, delete the synthetic demo requests found in the database
#                               at start-up (without it the app refuses to start on a demo database)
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
    folder is the DEMO_STATE_SUBDIR subfolder of QUOTE_DESK_DATA_DIR when set (docker-compose.yml points
    it at the app-data volume), else var/demo-state in the repository. Never inside demo/, and never the
    live data folder itself: a brand kit saved by the demo login must not reach live customer emails."""
    env = _env(environ)
    if not is_demo(env):
        return app_data_dir(env)
    configured = _get(env, "QUOTE_DESK_DATA_DIR")
    fallback = (REPO_DIR / "var" / DEMO_STATE_SUBDIR).resolve()
    path = (Path(configured).resolve() / DEMO_STATE_SUBDIR) if configured else fallback
    demo = DEMO_DIR.resolve()
    if path == demo or demo in path.parents:
        path = fallback
    return path


DEMO_STATE_SUBDIR = "demo-state"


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
    purge_demo_data: bool = False  # QUOTE_DESK_PURGE_DEMO_DATA: delete demo-source requests outside demo mode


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
        purge_demo_data=(_get(env, "QUOTE_DESK_PURGE_DEMO_DATA") or "").lower() in _TRUE,
    )
