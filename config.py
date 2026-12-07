import os
from pathlib import Path

from dotenv import load_dotenv


load_dotenv(Path(__file__).with_name(".env"), override=True)


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float = 0.0) -> float:
    value = (os.getenv(name) or "").strip()
    try:
        return float(value) if value else default
    except ValueError:
        return default


def _env_int(name: str, default: int = 0) -> int:
    return int(_env_float(name, default))


# ═══════════════════════════════════════════════════════════
#  ENTITY SPORTS
# ═══════════════════════════════════════════════════════════
ENTITY_API_TOKEN = os.getenv("ES_TOKEN", "")
ENTITY_REST_BASE = os.getenv("ES_REST_BASE", "").rstrip("/")
ENTITY_PUSH_URL  = os.getenv("ES_PUSH_URL", "")
ENTITY_PUSH_INSECURE_SSL = _env_bool("ENTITY_PUSH_INSECURE_SSL")
ENTITY_RAW_LOG   = _env_bool("ENTITY_RAW_LOG")
OVER_ZERO_IS_LAST_BALL = _env_bool("OVER_ZERO_IS_LAST_BALL")
CLEAR_PROFILE_ON_START = _env_bool("CLEAR_PROFILE_ON_START")

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
API_BEARER     = os.getenv("API_BEARER", "")


# ═══════════════════════════════════════════════════════════
#  BETTING SITE
# ═══════════════════════════════════════════════════════════
SITE_URL = os.getenv("SITE_URL", "").rstrip("/")

BET_API_PATH = os.getenv(
    "BET_API_PATH",
    "/service-api/LiveBet/Secure/MakeBetWeb",
)

# ─── localStorage keys ──────────────────────────────────────
# NOTE: fatman/melbet-9008.pro does NOT store these in localStorage.
# Betting_engine.py falls back to cookies + JWT when these return 0.
LS_USER_ID_KEY = os.getenv("LS_USER_ID_KEY", "userId")
LS_GROUP_KEY   = os.getenv("LS_GROUP_KEY", "group")
LS_PARTNER_KEY = os.getenv("LS_PARTNER_KEY", "partner")

# ─── Fallback context ───────────────────────────────────────
# Real values for melbet-9008.pro (from JWT: xgr=1184, pid=8).
DEFAULT_PARTNER = _env_int("DEFAULT_PARTNER", 8)
DEFAULT_GROUP   = _env_int("DEFAULT_GROUP", 1184)

# ─── Game feed (market cache) ───────────────────────────────
# URL fragment that identifies the market-feed endpoint.
# For melbet-9008.pro:
#   /service-api/main-live-feed/v3/gameEvents?marketType=32&...
GAME_EVENTS_FRAGMENT = os.getenv(
    "GAME_EVENTS_FRAGMENT",
    "main-live-feed/v3/gameEvents",
)

# marketType that contains the Deliveries feed.
# 32 = "Deliveries" per Melbet's marketEventsCount.
GAME_EVENTS_MARKET_TYPE = _env_int("GAME_EVENTS_MARKET_TYPE", 32)

# ─── Bet types ──────────────────────────────────────────────
# IMPORTANT: OVER and UNDER are PLACEHOLDERS.
# Their actual IDs change per match (2090/2091, 2098/2099, 2060/2061, …).
# market_cache.detect_over_under_types() auto-detects the real pair from
# the live feed and _resolve_type() translates these placeholders on the fly.
# Do NOT change these unless you also change the detection logic.
BET_TYPE_OVER         = _env_int("BET_TYPE_OVER", 2098)   # placeholder
BET_TYPE_UNDER        = _env_int("BET_TYPE_UNDER", 2099)  # placeholder
BET_TYPE_BATSMAN      = _env_int("BET_TYPE_BATSMAN", 3013)
BET_TYPE_WICKET_UNDER = _env_int("BET_TYPE_WICKET_UNDER", 3013)

# Delivery workers query with BET_TYPE_OVER; market_cache translates
# that placeholder to the real OVER type detected from the current match.
DELIVERY_TYPE_DOT    = _env_int("DELIVERY_TYPE_DOT",    BET_TYPE_OVER)
DELIVERY_TYPE_FOUR   = _env_int("DELIVERY_TYPE_FOUR",   BET_TYPE_OVER)
DELIVERY_TYPE_SIX    = _env_int("DELIVERY_TYPE_SIX",    BET_TYPE_OVER)
DELIVERY_TYPE_WICKET = _env_int("DELIVERY_TYPE_WICKET", BET_TYPE_OVER)

BATSMAN_LINE_DEFAULT = _env_float("BATSMAN_LINE_DEFAULT", 31.5)
WICKET_LINE_DEFAULT  = _env_float("WICKET_LINE_DEFAULT", 1.5)


# ═══════════════════════════════════════════════════════════
#  BET SETTINGS
# ═══════════════════════════════════════════════════════════
BET_STAKE = _env_float("BET_STAKE", 15.0)
if BET_STAKE <= 0:
    BET_STAKE = 15.0

MAX_BETS_PER_MATCH    = _env_int("MAX_BETS_PER_MATCH", 20)
MAX_STAKE_PER_MATCH   = _env_float("MAX_STAKE_PER_MATCH", 0.0)
MIN_ODDS              = _env_float("MIN_ODDS", 0.0)
MAX_BETS_PER_DELIVERY = _env_int("MAX_BETS_PER_DELIVERY", 1)


def profile_dir(name: str) -> str:
    return str(Path(__file__).resolve().parent / "browser_profiles" / name)