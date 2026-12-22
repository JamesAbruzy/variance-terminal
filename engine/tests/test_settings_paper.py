"""Phase 4 settings (contract §10.1): the paper engine's balance, fees and latency, the
reconciliation period and the three global risk limits. Defaults, bounds, exact decimals,
and errors that never echo the value."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.config import Settings, load_settings
from app.paper.config import PaperConfig


def test_phase_4_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.paper_starting_balance == Decimal("10000")
    assert settings.paper_fees == ""
    assert settings.paper_latency_ms == 50
    assert settings.reconcile_interval_s == 15
    assert settings.risk_max_order_notional_usd == Decimal("25000")
    assert settings.risk_max_open_orders == 300
    assert settings.risk_max_gross_exposure_usd == Decimal("100000")
    for name in (
        "paper_starting_balance",
        "risk_max_order_notional_usd",
        "risk_max_gross_exposure_usd",
    ):
        assert type(getattr(settings, name)) is Decimal  # never a float


def test_values_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPER_STARTING_BALANCE", "2500.50")
    monkeypatch.setenv("PAPER_FEES", " hyperliquid:perp=1.2/4.0 ")
    monkeypatch.setenv("PAPER_LATENCY_MS", "0")
    monkeypatch.setenv("RECONCILE_INTERVAL_S", "60")
    monkeypatch.setenv("RISK_MAX_ORDER_NOTIONAL_USD", "1000.25")
    monkeypatch.setenv("RISK_MAX_OPEN_ORDERS", "5000")
    monkeypatch.setenv("RISK_MAX_GROSS_EXPOSURE_USD", "100000000")
    settings = Settings(_env_file=None)
    assert settings.paper_starting_balance == Decimal("2500.50")
    assert settings.paper_fees == "hyperliquid:perp=1.2/4.0"
    assert settings.paper_latency_ms == 0
    assert settings.reconcile_interval_s == 60
    assert settings.risk_max_order_notional_usd == Decimal("1000.25")
    assert settings.risk_max_open_orders == 5000
    assert settings.risk_max_gross_exposure_usd == Decimal("100000000")
    # The paper venue reads them (PaperConfig.from_settings).
    config = PaperConfig.from_settings(settings)
    assert config.starting_balance == Decimal("2500.50")
    assert config.latency_ms == 0
    assert config.fee_overrides


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PAPER_STARTING_BALANCE", "0.99"),
        ("PAPER_STARTING_BALANCE", "10000000.01"),
        ("PAPER_STARTING_BALANCE", "100.001"),  # at most 2 decimals
        ("PAPER_STARTING_BALANCE", "ten"),
        ("PAPER_STARTING_BALANCE", "NaN"),
        ("PAPER_FEES", "hyperliquid:perp"),
        ("PAPER_FEES", "kraken:perp=1/2"),
        ("PAPER_LATENCY_MS", "-1"),
        ("PAPER_LATENCY_MS", "5001"),
        ("RECONCILE_INTERVAL_S", "4"),
        ("RECONCILE_INTERVAL_S", "301"),
        ("RISK_MAX_ORDER_NOTIONAL_USD", "0.5"),
        ("RISK_MAX_ORDER_NOTIONAL_USD", "10000001"),
        ("RISK_MAX_OPEN_ORDERS", "0"),
        ("RISK_MAX_OPEN_ORDERS", "5001"),
        ("RISK_MAX_GROSS_EXPOSURE_USD", "0"),
        ("RISK_MAX_GROSS_EXPOSURE_USD", "100000001"),
        ("RISK_MAX_GROSS_EXPOSURE_USD", "Infinity"),
    ],
)
def test_out_of_bounds_values_are_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_a_float_from_python_code_is_refused() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, paper_starting_balance=10000.5)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk_max_gross_exposure_usd=1e5)


def test_errors_never_echo_the_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPER_FEES", "hyperliquid:perp=SECRET-ECHO-71/2")
    monkeypatch.setenv("RISK_MAX_OPEN_ORDERS", "SECRET-ECHO-72")
    with pytest.raises(SystemExit) as stopped:
        load_settings(_env_file=None)
    text = str(stopped.value)
    assert "PAPER_FEES" in text
    assert "RISK_MAX_OPEN_ORDERS" in text
    assert "SECRET-ECHO" not in text
