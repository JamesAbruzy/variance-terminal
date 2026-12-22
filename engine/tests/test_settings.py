"""Settings: defaults, env parsing, .env fallback and secret hiding."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from helpers import CONFIGURED_ENV_FILE, ENGINE_DIR, ENGINE_ENV_VARS
from pydantic import SecretStr, ValidationError

from app.core.config import (
    DEFAULT_ALLOWED_ORIGINS_BY_ENV,
    DEV_ALLOWED_ORIGINS,
    PROD_ALLOWED_ORIGINS,
    REPO_ROOT_ENV_FILE,
    AppEnv,
    LogLevel,
    Settings,
    TradingMode,
    get_settings,
    load_settings,
)

SECRET_FIELDS = [
    name
    for name, field in Settings.model_fields.items()
    if field.annotation is not None and "SecretStr" in str(field.annotation)
]


def test_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.app_env == AppEnv.DEV
    assert settings.trading_mode == TradingMode.PAPER
    assert settings.log_level == LogLevel.INFO
    assert settings.database_url == "sqlite+aiosqlite:///./data/terminal.db"
    assert settings.operator_password_hash is None
    assert settings.session_ttl_hours == 12
    assert settings.session_idle_minutes == 60
    assert settings.login_max_failures == 5
    assert settings.login_window_minutes == 15
    assert settings.cookie_secure is False
    assert settings.allowed_origins == DEV_ALLOWED_ORIGINS
    assert settings.discord_webhook_url is None
    for name in SECRET_FIELDS:
        if name != "operator_password_hash":
            assert getattr(settings, name) is None, name


def test_every_engine_env_var_has_a_field() -> None:
    fields = set(Settings.model_fields)
    for name in ENGINE_ENV_VARS:
        assert name.lower() in fields, name
    assert len(fields) == len(ENGINE_ENV_VARS)


def test_secret_fields_are_secretstr() -> None:
    # Every credential, plus the password hash and the webhook URL.
    assert len(SECRET_FIELDS) == 16
    assert "operator_password_hash" in SECRET_FIELDS
    assert "discord_webhook_url" in SECRET_FIELDS
    assert "database_url" not in SECRET_FIELDS  # plain str, but hidden from repr (below)


def test_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("TRADING_MODE", "LIVE")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("SESSION_TTL_HOURS", "24")
    monkeypatch.setenv("COOKIE_SECURE", "true")
    monkeypatch.setenv("binance_api_key", "abc")  # names are case-insensitive
    settings = Settings(_env_file=None)
    assert settings.app_env == AppEnv.PROD
    assert settings.trading_mode == TradingMode.LIVE
    assert settings.log_level == LogLevel.DEBUG
    assert settings.session_ttl_hours == 24
    assert settings.cookie_secure is True
    assert isinstance(settings.binance_api_key, SecretStr)
    assert settings.binance_api_key.get_secret_value() == "abc"


def test_allowed_origins_comma_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "ALLOWED_ORIGINS", " HTTP://Example.COM:8080/ ,,http://127.0.0.1:5173, http://a.test/,"
    )
    settings = Settings(_env_file=None)
    assert settings.allowed_origins == (
        "http://example.com:8080",
        "http://127.0.0.1:5173",
        "http://a.test",
    )


def test_allowed_origins_single_value_is_not_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", "http://localhost:9000")
    assert Settings(_env_file=None).allowed_origins == ("http://localhost:9000",)


def test_allowed_origins_default_depends_on_app_env() -> None:
    # Each mode trusts only the origin it serves: cookies ignore the port, so trusting the
    # other mode's port would let a page on that port use the session.
    dev = Settings(_env_file=None, app_env="dev").allowed_origins
    prod = Settings(_env_file=None, app_env="prod").allowed_origins
    assert dev == DEV_ALLOWED_ORIGINS == ("http://127.0.0.1:5173", "http://localhost:5173")
    assert prod == PROD_ALLOWED_ORIGINS
    assert prod == (
        "http://terminal.localhost:8080",  # the documented VPS UI address (D-038)
        "http://127.0.0.1:8080",
        "http://localhost:8080",
    )
    assert not any(":8080" in origin for origin in dev)
    assert not any(":5173" in origin for origin in prod)
    assert set(DEFAULT_ALLOWED_ORIGINS_BY_ENV) == set(AppEnv)


def test_prod_default_origins_match_the_compose_default() -> None:
    # docker-compose.yml passes its own ${ALLOWED_ORIGINS:-...} default (so an old .env cannot
    # bring back :5173); a prod engine started any other way must trust the same addresses.
    compose = ENGINE_DIR.parent / "docker-compose.yml"
    if not compose.is_file():  # e.g. tests run from a copy of engine/ alone
        pytest.skip("docker-compose.yml is not next to engine/")
    engine_env = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]["engine"][
        "environment"
    ]
    match = re.fullmatch(r"\$\{ALLOWED_ORIGINS:-([^}]*)\}", engine_env["ALLOWED_ORIGINS"])
    assert match is not None
    assert tuple(item.strip() for item in match.group(1).split(",")) == PROD_ALLOWED_ORIGINS


def test_blank_allowed_origins_uses_the_app_env_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("ALLOWED_ORIGINS", "")
    assert Settings(_env_file=None).allowed_origins == PROD_ALLOWED_ORIGINS


@pytest.mark.parametrize("app_env", ["dev", "prod"])
def test_explicit_allowed_origins_override_the_default(
    monkeypatch: pytest.MonkeyPatch, app_env: str
) -> None:
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("ALLOWED_ORIGINS", "http://127.0.0.1:9000")
    assert Settings(_env_file=None).allowed_origins == ("http://127.0.0.1:9000",)
    assert Settings(_env_file=None, allowed_origins="http://a.test").allowed_origins == (
        "http://a.test",
    )


def test_allowed_origins_from_python_list() -> None:
    settings = Settings(_env_file=None, allowed_origins=["http://X.test/", ""])
    assert settings.allowed_origins == ("http://x.test",)


@pytest.mark.parametrize(
    "name", ["TRADING_MODE", "APP_ENV", "LOG_LEVEL", "ALLOWED_ORIGINS", "SESSION_TTL_HOURS"]
)
def test_empty_value_means_unset(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    defaults = Settings(_env_file=None)
    monkeypatch.setenv(name, "")
    assert Settings(_env_file=None) == defaults


def test_empty_secrets_mean_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPERATOR_PASSWORD_HASH", "")
    monkeypatch.setenv("BINANCE_API_KEY", "")
    settings = Settings(_env_file=None)
    assert settings.operator_password_hash is None
    assert settings.binance_api_key is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TRADING_MODE", "yolo"),
        ("APP_ENV", "staging"),
        ("LOG_LEVEL", "verbose"),
        ("SESSION_TTL_HOURS", "0"),
        ("SESSION_TTL_HOURS", "169"),
        ("SESSION_IDLE_MINUTES", "4"),
        ("SESSION_IDLE_MINUTES", "1441"),
        ("LOGIN_MAX_FAILURES", "0"),
        ("LOGIN_MAX_FAILURES", "101"),
        ("LOGIN_WINDOW_MINUTES", "0"),
    ],
)
def test_invalid_values_rejected(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_repr_hides_secrets() -> None:
    sentinels = {name: f"SENTINEL-{name}-9f3a" for name in SECRET_FIELDS}
    db_url = "postgresql+asyncpg://terminal:DBPASS-SENTINEL-77@db:5432/terminal"
    settings = Settings(_env_file=None, database_url=db_url, **sentinels)
    text = repr(settings) + str(settings)
    for value in sentinels.values():
        assert value not in text
    assert "DBPASS-SENTINEL-77" not in text
    assert "**********" in text
    # The values are still usable by code that asks for them explicitly.
    assert settings.binance_api_key is not None
    assert settings.binance_api_key.get_secret_value() == sentinels["binance_api_key"]


@pytest.mark.parametrize(
    "url",
    [
        "not-a-url",
        "postgres://terminal:DBPASS-SENTINEL-77@db:5432/terminal",  # common Heroku-style form
        "postgresql://terminal:DBPASS-SENTINEL-77@db:5432/terminal",  # no async driver
        "postgresql+psycopg2://terminal:DBPASS-SENTINEL-77@db:5432/terminal",
        "sqlite:///./data/DBPASS-SENTINEL-77.db",  # sync SQLite driver
        "mysql+aiomysql://u:DBPASS-SENTINEL-77@h/db",
    ],
)
def test_unsupported_database_url_rejected_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    text = str(exc.value)
    assert "DATABASE_URL must be sqlite+aiosqlite:///<path> or postgresql+asyncpg://" in text
    assert "DBPASS-SENTINEL-77" not in text
    assert url not in text


@pytest.mark.parametrize(
    "url",
    [
        "sqlite+aiosqlite:///./data/terminal.db",
        "sqlite+aiosqlite:///C:/Users/x/terminal.db",
        "postgresql+asyncpg://terminal:p%40ss@db:5432/terminal",
    ],
)
def test_supported_database_urls_accepted(url: str) -> None:
    assert Settings(_env_file=None, database_url=url).database_url == url


def test_validation_errors_never_echo_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SESSION_TTL_HOURS", "SENTINEL-VALUE-123")
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    assert "SENTINEL-VALUE-123" not in str(exc.value)


def test_database_driver_is_safe_to_log() -> None:
    settings = Settings(
        _env_file=None, database_url="postgresql+asyncpg://u:secret@db:5432/terminal"
    )
    assert settings.database_driver == "postgresql+asyncpg"
    assert "secret" not in settings.database_driver


def test_env_file_is_repo_root() -> None:
    assert ENGINE_DIR.parent / ".env" == REPO_ROOT_ENV_FILE
    # The value in the code (captured before conftest's fixture switched it off for tests).
    assert CONFIGURED_ENV_FILE == REPO_ROOT_ENV_FILE


def test_tests_never_read_the_real_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # conftest switches env_file off for every test, so code that builds Settings itself
    # (alembic/env.py's load_settings(), get_settings()) cannot read the developer's real .env.
    assert Settings.model_config["env_file"] is None
    # Why that is enough: Settings reads model_config["env_file"] each time it is built. With
    # a .env holding one out-of-range value there, get_settings() stops ...
    bad_env = tmp_path / ".env"
    bad_env.write_text("SESSION_IDLE_MINUTES=2\n", encoding="utf-8")  # allowed: 5..1440
    monkeypatch.setitem(Settings.model_config, "env_file", bad_env)
    get_settings.cache_clear()
    with pytest.raises(SystemExit, match="SESSION_IDLE_MINUTES"):
        get_settings()
    # ... and with conftest's None the file is never read.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()
    assert get_settings().session_idle_minutes == 60


def test_env_file_fallback_and_env_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TRADING_MODE=live\n"
        "LOG_LEVEL=warning\n"
        "OPERATOR_PASSWORD_HASH='$argon2id$v=19$m=65536,t=3,p=4$abc$def'\n"
        "BYBIT_API_KEY=\n"
        "POSTGRES_PASSWORD=ignored-unknown-variable\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LOG_LEVEL", "error")
    settings = Settings(_env_file=env_file)
    assert settings.trading_mode == TradingMode.LIVE  # from the file
    assert settings.log_level == LogLevel.ERROR  # the real environment wins
    assert settings.bybit_api_key is None  # blank placeholder = unset
    # Single quotes keep the "$" characters literal.
    assert settings.operator_password_hash is not None
    assert settings.operator_password_hash.get_secret_value().startswith("$argon2id$v=19$")


def test_get_settings_is_cached() -> None:
    assert get_settings() is get_settings()


# --------------------------------------------------------------------------- startup errors

BAD_SETTINGS = {
    "DATABASE_URL": "postgres://terminal:DBPASS-SENTINEL-77@db:5432/terminal",
    "TRADING_MODE": "real",
    "SESSION_TTL_HOURS": "SENTINEL-VALUE-123",
}


def test_load_settings_exits_with_one_line_per_bad_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in BAD_SETTINGS.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as exc:
        load_settings(_env_file=None)
    text = str(exc.value.code)
    lines = text.splitlines()
    assert lines[0] == "Invalid setting(s) in .env or the environment:"
    assert "  TRADING_MODE: Input should be 'paper' or 'live'" in lines
    assert (
        "  DATABASE_URL: DATABASE_URL must be sqlite+aiosqlite:///<path> or "
        "postgresql+asyncpg://user:password@host:5432/db" in lines
    )
    assert any(line.startswith("  SESSION_TTL_HOURS: ") for line in lines)
    assert lines[-1].startswith("Fix the line")
    assert "Traceback" not in text
    # The values never appear, not even the password inside the database URL.
    for value in ("DBPASS-SENTINEL-77", "SENTINEL-VALUE-123", "real"):
        assert value not in text.replace("'paper' or 'live'", "")


def test_load_settings_passes_through_valid_settings() -> None:
    settings = load_settings(_env_file=None, app_env="prod")
    assert isinstance(settings, Settings)
    assert settings.app_env == AppEnv.PROD


def test_get_settings_also_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(Settings.model_config, "env_file", None)  # ignore any real .env
    monkeypatch.setenv("TRADING_MODE", "real")
    get_settings.cache_clear()
    with pytest.raises(SystemExit) as exc:
        get_settings()
    assert "TRADING_MODE:" in str(exc.value.code)
