"""Every engine setting is documented in .env.example, the template the README tells you to copy.

Phase 2 added MARKET_DATA_ENABLED and MARKET_DATA_VENUES to the engine before the template knew
about them; this test makes that impossible to repeat. A setting counts as documented when the
template has a `NAME=` line, or a commented-out `# NAME=` line (DATABASE_URL, whose default is
right for local dev and which docker compose overrides).

Run with the engine venv (scripts/check.sh and scripts/check.ps1 do this); the engine package is
installed in it, so `app.core.config` imports without any path tricks.
"""

from __future__ import annotations

import re

from app.core.config import Settings

from check_compose import ROOT

# `NAME=...` or `# NAME=...` at the start of a line.
ASSIGNMENT = re.compile(r"^#?\s*([A-Z][A-Z0-9_]*)=", re.MULTILINE)


def documented_names() -> set[str]:
    return set(ASSIGNMENT.findall((ROOT / ".env.example").read_text(encoding="utf-8")))


def test_every_engine_setting_is_in_env_example() -> None:
    missing = sorted(
        name.upper() for name in Settings.model_fields if name.upper() not in documented_names()
    )
    assert missing == [], f".env.example does not document: {', '.join(missing)}"


def test_the_market_data_settings_are_documented() -> None:
    # Without this, a parsing bug that found nothing would make the test above pass vacuously.
    names = documented_names()
    assert {
        "MARKET_DATA_ENABLED",
        "MARKET_DATA_VENUES",
        "MARKET_DATA_BASES",
        "OPERATOR_PASSWORD_HASH",
        "DATABASE_URL",
    } <= names
