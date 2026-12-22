"""Engine settings, read from environment variables (and, in dev, the repo-root .env).

Rules (see docs/ARCHITECTURE.md §4):
- Real environment variables always win over the .env file.
- Empty values count as unset, so blank placeholders in .env fall back to defaults.
- Every secret is a ``SecretStr``: ``repr(settings)`` shows ``'**********'`` instead of the value.
- ``database_url`` may contain a password, so it is excluded from ``repr`` and must never be logged.
  Only the two async drivers the engine ships with are accepted (checked at startup).
- Validation errors never echo the submitted value (``hide_input_in_errors``), because that
  value can be a secret. ``load_settings`` turns them into a short "fix this line" message
  instead of a long traceback.
- ``ALLOWED_ORIGINS`` defaults to the origins the current ``APP_ENV`` actually serves (see
  ``DEFAULT_ALLOWED_ORIGINS_BY_ENV``).
- ``MARKET_DATA_ENABLED`` / ``MARKET_DATA_VENUES`` switch the read-only market data feeds
  (Phase 2) off entirely or per venue.
- ``LIGHTER_ACCOUNT_TIER`` (standard or premium) sets Lighter's REST budget and its open-order
  cap per market (D-078).
- Phase 4 (paper engine, contract §10.1): ``PAPER_STARTING_BALANCE``, ``PAPER_FEES``,
  ``PAPER_LATENCY_MS``, ``RECONCILE_INTERVAL_S`` and the three global risk limits
  ``RISK_MAX_ORDER_NOTIONAL_USD``, ``RISK_MAX_OPEN_ORDERS``, ``RISK_MAX_GROSS_EXPOSURE_USD``.
  ``DISCORD_WEBHOOK_URL`` is used now: a value that is not a Discord webhook URL logs one
  warning (without the value) and counts as unset (``app.alerts``).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Self

from pydantic import (
    BeforeValidator,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app.domain.enums import TradingMode, VenueId

__all__ = [
    "DEFAULT_ALLOWED_ORIGINS_BY_ENV",
    "DEV_ALLOWED_ORIGINS",
    "MARKET_DATA_VENUE_IDS",
    "PROD_ALLOWED_ORIGINS",
    "REPO_ROOT_ENV_FILE",
    "AppEnv",
    "LighterAccountTier",
    "LogLevel",
    "Settings",
    "TradingMode",
    "get_settings",
    "load_settings",
    "normalize_origin",
    "settings_error_text",
]

# engine/app/core/config.py -> parents[3] is the repo root. Inside Docker this path does not
# exist, and pydantic-settings silently skips a missing env file.
REPO_ROOT_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"


class AppEnv(StrEnum):
    DEV = "dev"
    PROD = "prod"


# Which browser origins may send state-changing requests and open the WebSocket when
# ALLOWED_ORIGINS is not set. Each mode trusts ONLY the origin it actually serves:
# - dev:  the Vite dev server (127.0.0.1:5173, localhost:5173)
# - prod: the SSH tunnel to the nginx container on :8080, at the documented address
#   terminal.localhost (DECISIONS D-038) or the 127.0.0.1 / localhost fallbacks. The same
#   list as the default in docker-compose.yml (a test keeps the two equal).
# WHY so strict: browsers send the session cookie to EVERY port of 127.0.0.1 (cookies ignore
# the port), so this list is the only thing that stops a page served by some other local
# tool (for example another Vite project on :5173 while the VPS tunnel is open) from using
# the operator's session.
DEV_ALLOWED_ORIGINS: tuple[str, ...] = ("http://127.0.0.1:5173", "http://localhost:5173")
PROD_ALLOWED_ORIGINS: tuple[str, ...] = (
    "http://terminal.localhost:8080",
    "http://127.0.0.1:8080",
    "http://localhost:8080",
)
DEFAULT_ALLOWED_ORIGINS_BY_ENV: Mapping[AppEnv, tuple[str, ...]] = MappingProxyType(
    {AppEnv.DEV: DEV_ALLOWED_ORIGINS, AppEnv.PROD: PROD_ALLOWED_ORIGINS}
)


# The only database drivers the engine ships with (aiosqlite for dev, asyncpg for compose).
SUPPORTED_DATABASE_DRIVERS = frozenset({"sqlite+aiosqlite", "postgresql+asyncpg"})
MSG_BAD_DATABASE_URL = (
    "DATABASE_URL must be sqlite+aiosqlite:///<path> or "
    "postgresql+asyncpg://user:password@host:5432/db"
)


# The venues that stream market data in this phase (Phase 2: read-only adapters), in registry
# order. MARKET_DATA_VENUES may only name these; Phase 6 extends the tuple.
MARKET_DATA_VENUE_IDS: tuple[VenueId, ...] = (VenueId.HYPERLIQUID, VenueId.LIGHTER, VenueId.BINANCE)


def _setting_decimal(value: Any) -> Any:
    """A money setting from the environment (always text there): parsed exactly as a Decimal.

    A float (only possible from Python code, never from an env file) is refused, because its
    binary value is not the number the operator typed (D-004). The message never echoes the
    value (settings errors never do)."""
    if isinstance(value, bool | float):
        raise ValueError("must be a plain decimal number written as text, e.g. 10000")
    if isinstance(value, Decimal | int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            parsed = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError("must be a plain decimal number, e.g. 10000") from None
        if not parsed.is_finite():
            raise ValueError("must be a plain decimal number, e.g. 10000")
        return parsed
    return value  # let pydantic report the type error


# A USD amount from the environment: Decimal, parsed from text, never through a float.
SettingDecimal = Annotated[Decimal, BeforeValidator(_setting_decimal)]


class LighterAccountTier(StrEnum):
    """The owner's Lighter account tier (D-078). Standard: 60 requests a minute in total,
    taker orders and cancels wait 300 ms, at most 30 open orders per market. Premium: 24,000
    weighted requests a minute, 0 ms cancels, 1,000 open orders per market."""

    STANDARD = "standard"
    PREMIUM = "premium"


class LogLevel(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


def normalize_origin(origin: str) -> str:
    """Canonical form used for exact origin comparison: trimmed, lowercase, no trailing '/'."""
    return origin.strip().lower().rstrip("/")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT_ENV_FILE,
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    # --- App ---
    app_env: AppEnv = AppEnv.DEV
    trading_mode: TradingMode = TradingMode.PAPER
    log_level: LogLevel = LogLevel.INFO

    # --- Database (may contain a password: hidden from repr, never logged) ---
    database_url: str = Field(default="sqlite+aiosqlite:///./data/terminal.db", repr=False)

    # --- Auth ---
    operator_password_hash: SecretStr | None = None
    session_ttl_hours: int = Field(default=12, ge=1, le=168)
    session_idle_minutes: int = Field(default=60, ge=5, le=1440)
    login_max_failures: int = Field(default=5, ge=1, le=100)
    login_window_minutes: int = Field(default=15, ge=1, le=1440)
    cookie_secure: bool = False
    # NoDecode: read the raw string and split it ourselves (a comma list, not JSON).
    # Not set (or blank) = the APP_ENV default, filled in by _default_origins_for_env below.
    allowed_origins: Annotated[tuple[str, ...], NoDecode] = DEV_ALLOWED_ORIGINS

    # --- Market data (Phase 2, read-only; no keys needed) ---
    # false = the engine opens no venue connection at all (the market endpoints still answer).
    market_data_enabled: bool = True
    # Which of MARKET_DATA_VENUE_IDS stream market data; a comma list like ALLOWED_ORIGINS
    # (NoDecode: not JSON). Blank = all of them. Use it to switch one venue off, for example
    # Binance from a region where it answers HTTP 451.
    market_data_venues: Annotated[tuple[VenueId, ...], NoDecode] = MARKET_DATA_VENUE_IDS
    # Which base assets the market data venues list, a comma list like "BTC" or "BTC,ETH"
    # (NoDecode: not JSON). Blank = every market the venue lists. A market whose base is not
    # here is left out of the market list, the tickers and every stream (D-151; the owner
    # set BTC only on 2026-11-16).
    market_data_bases: Annotated[tuple[str, ...], NoDecode] = ()
    # Your Lighter account tier. Change it only after changing the tier on Lighter: it sets
    # the market-data REST budget (half of the tier's) and the open orders per market the grid
    # preview allows (D-078). Reading the tier from the venue needs keys (Phase 5).
    lighter_account_tier: LighterAccountTier = LighterAccountTier.STANDARD

    # --- Paper engine (Phase 4, contract §10.1) ---
    # Starting balance of every paper account, per collateral asset (USDC, USDT), in USD.
    paper_starting_balance: SettingDecimal = Field(
        default=Decimal("10000"), ge=Decimal("1"), le=Decimal("10000000")
    )
    # Paper fee overrides in bps (app.paper.fees.parse_paper_fees); blank = base-tier defaults.
    paper_fees: str = ""
    # One-way simulated latency of every paper action, in ms (the venues' own delays on top).
    paper_latency_ms: int = Field(default=50, ge=0, le=5000)
    # How often every account's orders and positions are read back and corrected (seconds).
    reconcile_interval_s: int = Field(default=15, ge=5, le=300)
    # Global risk limits (USD; USDC and USDT counted 1:1). An order that would break one is
    # refused by the risk engine (app.engine.risk).
    risk_max_order_notional_usd: SettingDecimal = Field(
        default=Decimal("25000"), ge=Decimal("1"), le=Decimal("10000000")
    )
    risk_max_open_orders: int = Field(default=300, ge=1, le=5000)
    risk_max_gross_exposure_usd: SettingDecimal = Field(
        default=Decimal("100000"), ge=Decimal("1"), le=Decimal("100000000")
    )

    # --- Alerts (Phase 4: used; an invalid URL counts as unset, app.alerts) ---
    discord_webhook_url: SecretStr | None = None

    # --- Venue API keys (names must match venues/registry.py and .env.example) ---
    hyperliquid_account_address: SecretStr | None = None
    hyperliquid_api_wallet_private_key: SecretStr | None = None
    lighter_account_index: SecretStr | None = None
    lighter_api_key_index: SecretStr | None = None
    lighter_api_private_key: SecretStr | None = None
    risex_account_address: SecretStr | None = None
    risex_signer_private_key: SecretStr | None = None
    binance_api_key: SecretStr | None = None
    binance_api_secret: SecretStr | None = None
    okx_api_key: SecretStr | None = None
    okx_api_secret: SecretStr | None = None
    okx_api_passphrase: SecretStr | None = None
    bybit_api_key: SecretStr | None = None
    bybit_api_secret: SecretStr | None = None

    @field_validator("app_env", "trading_mode", "log_level", mode="before")
    @classmethod
    def _lowercase_enum_text(cls, value: Any) -> Any:
        # Accept "INFO", " Paper " etc. from hand-edited .env files.
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("lighter_account_tier", mode="before")
    @classmethod
    def _tier_text(cls, value: Any) -> Any:
        # Any case and surrounding spaces; blank (even "  ") means the default.
        if isinstance(value, str):
            text = value.strip().lower()
            return text or LighterAccountTier.STANDARD
        return value

    @field_validator("paper_starting_balance")
    @classmethod
    def _two_decimals_at_most(cls, value: Decimal) -> Decimal:
        # Cents at most: a starting balance is a deposit, not a computed amount. (The bounds
        # above already hold here, so the quantize below cannot overflow.)
        if value != value.quantize(Decimal("0.01")):
            raise ValueError("must have at most 2 decimals, e.g. 10000 or 2500.50")
        return value

    @field_validator("paper_fees", mode="before")
    @classmethod
    def _valid_paper_fees(cls, value: Any) -> Any:
        # Parsed once here so a typo stops the engine at startup with a fixed message that
        # never echoes the text (parse_paper_fees' messages are fixed sentences). Imported
        # here, not at the top: app.paper.fees imports this module.
        if not isinstance(value, str):
            return value  # let pydantic report the type error
        from app.paper.fees import parse_paper_fees

        parse_paper_fees(value)
        return value.strip()

    @field_validator("database_url")
    @classmethod
    def _supported_database_url(cls, value: str) -> str:
        # Fail at startup with a message that names DATABASE_URL, instead of a long SQLAlchemy
        # traceback later ("postgres://" and plain "postgresql://" are common copy-paste forms).
        # Never put the value (or the parser's message) in the error: it may hold a password.
        try:
            driver: str | None = make_url(value).drivername
        except (ArgumentError, ValueError):
            driver = None
        if driver not in SUPPORTED_DATABASE_DRIVERS:
            raise ValueError(MSG_BAD_DATABASE_URL)
        return value

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _parse_allowed_origins(cls, value: Any) -> Any:
        if isinstance(value, str):
            items: list[Any] = value.split(",")
        elif isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
        else:
            return value  # let pydantic report the type error
        normalized = (normalize_origin(item) for item in items if isinstance(item, str))
        # Drop empty items ("a,,b" or a trailing comma) but keep the order and remove duplicates.
        return tuple(dict.fromkeys(item for item in normalized if item))

    @field_validator("market_data_venues", mode="before")
    @classmethod
    def _parse_market_data_venues(cls, value: Any) -> Any:
        if isinstance(value, str):
            items: list[Any] = value.split(",")
        elif isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
        else:
            return value  # let pydantic report the type error
        cleaned: list[str] = []
        for item in items:
            text = str(item.value if isinstance(item, VenueId) else item).strip().lower()
            if text and text not in cleaned:
                cleaned.append(text)
        if not cleaned:
            return MARKET_DATA_VENUE_IDS  # blank (or only commas) = the default list
        allowed = {venue.value for venue in MARKET_DATA_VENUE_IDS}
        names = ", ".join(venue.value for venue in MARKET_DATA_VENUE_IDS)
        for text in cleaned:
            if text not in allowed:
                # Name the item only when it is a known venue id: a settings error never
                # echoes arbitrary input (it could be a secret pasted on the wrong line).
                if text in {venue.value for venue in VenueId}:
                    raise ValueError(
                        f"{text} has no market data in this version; use a comma list of {names}"
                    )
                raise ValueError(f"use a comma list of {names} (blank = all of them)")
        # Keep registry order whatever order the list was written in.
        return tuple(venue for venue in MARKET_DATA_VENUE_IDS if venue.value in cleaned)

    @field_validator("market_data_bases", mode="before")
    @classmethod
    def _parse_market_data_bases(cls, value: Any) -> Any:
        if isinstance(value, str):
            items: list[Any] = value.split(",")
        elif isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
        else:
            return value  # let pydantic report the type error
        cleaned: list[str] = []
        for item in items:
            text = str(item).strip().upper()
            if not text:
                continue
            if not (1 <= len(text) <= 20 and text.isascii() and text.isalnum()):
                # Never echo the item: it could be a secret pasted on the wrong line.
                raise ValueError("use a comma list of base assets like BTC,ETH (blank = all)")
            if text not in cleaned:
                cleaned.append(text)
        return tuple(cleaned)

    @model_validator(mode="after")
    def _default_origins_for_env(self) -> Self:
        # Only when ALLOWED_ORIGINS was not given at all; an explicit value always wins.
        # (A blank "ALLOWED_ORIGINS=" in .env counts as not given: env_ignore_empty.)
        if "allowed_origins" not in self.model_fields_set:
            self.allowed_origins = DEFAULT_ALLOWED_ORIGINS_BY_ENV[self.app_env]
        return self

    @property
    def database_driver(self) -> str:
        """Only the driver part of DATABASE_URL (e.g. 'sqlite+aiosqlite'): safe to log."""
        return self.database_url.split(":", 1)[0]


def settings_error_text(err: ValidationError) -> str:
    """A short, beginner-readable message for invalid settings: one line per bad variable.

    Built from each error's location and message ONLY. ``hide_input_in_errors`` hides the
    submitted value from ``str(err)``, but ``err.errors()`` still carries it (and it can be a
    password), so the input, context and URL parts are left out on purpose.
    """
    lines = ["Invalid setting(s) in .env or the environment:"]
    for error in err.errors(include_input=False, include_context=False, include_url=False):
        # A field name is its variable name in lower case (no prefix, case-insensitive).
        name = ".".join(str(part) for part in error["loc"]).upper() or "SETTINGS"
        message = str(error["msg"]).removeprefix("Value error, ")
        lines.append(f"  {name}: {message}")
    lines.append("Fix the line (blank means the default), then start the engine again.")
    return "\n".join(lines)


def load_settings(**overrides: Any) -> Settings:
    """Read Settings; on a bad value, stop with a short message instead of a traceback.

    A ``SystemExit`` carrying text prints just that text and exits with code 1, also inside
    uvicorn's ``--reload`` worker process and in ``alembic upgrade head``.
    ``overrides`` go straight to ``Settings`` (tests pass ``_env_file=None``).
    """
    try:
        return Settings(**overrides)
    except ValidationError as err:
        raise SystemExit(settings_error_text(err)) from None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Settings for the running process, read once and cached."""
    return load_settings()
