"""Tests for scripts/check_compose.py: the real files pass, and each unsafe edit is caught.

Run with the engine venv (scripts/check.sh and scripts/check.ps1 do this):
    engine/.venv/bin/python -m pytest -q -p no:cacheprovider scripts/test_check_compose.py
"""

from __future__ import annotations

import copy
import re
from typing import Any

import pytest
import yaml

from check_compose import COMPOSE_FILE, ENV_EXAMPLE_FILE, find_problems

TUNNEL_DEFAULT = (
    "${ALLOWED_ORIGINS:-http://terminal.localhost:8080,http://127.0.0.1:8080,http://localhost:8080}"
)
# The template's ALLOWED_ORIGINS line, whatever its value (and whatever the line endings).
ORIGINS_LINE = re.compile(r"^ALLOWED_ORIGINS=[^\r\n]*", re.MULTILINE)


@pytest.fixture
def compose() -> dict[str, Any]:
    """A fresh copy of the real docker-compose.yml for each test to break."""
    return copy.deepcopy(yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8")))


@pytest.fixture
def env_example() -> str:
    return ENV_EXAMPLE_FILE.read_text(encoding="utf-8")


def test_repo_files_pass(compose: dict[str, Any], env_example: str) -> None:
    assert find_problems(compose, env_example) == []


@pytest.mark.parametrize(
    "ports",
    [
        ["8080:80"],  # every interface: public, ufw does not help
        ["0.0.0.0:8080:80"],
        ["80"],  # random public port
        [{"target": 80, "published": 8080}],  # long form without host_ip
    ],
)
def test_public_web_port_is_refused(
    compose: dict[str, Any], env_example: str, ports: list[Any]
) -> None:
    compose["services"]["web"]["ports"] = ports
    assert any("web" in p for p in find_problems(compose, env_example))


def test_long_form_loopback_port_is_accepted(compose: dict[str, Any], env_example: str) -> None:
    compose["services"]["web"]["ports"] = [
        {"target": 80, "published": 8080, "host_ip": "127.0.0.1"}
    ]
    assert find_problems(compose, env_example) == []


@pytest.mark.parametrize("service", ["engine", "db"])
def test_other_services_must_not_publish(
    compose: dict[str, Any], env_example: str, service: str
) -> None:
    compose["services"][service]["ports"] = ["127.0.0.1:8000:8000"]
    assert any(f"'{service}' publishes" in p for p in find_problems(compose, env_example))


def test_engine_must_run_in_prod(compose: dict[str, Any], env_example: str) -> None:
    compose["services"]["engine"]["environment"]["APP_ENV"] = "dev"
    assert any("APP_ENV" in p for p in find_problems(compose, env_example))


@pytest.mark.parametrize(
    "value",
    [
        # The dev :5173 origins are exactly what this check exists to keep out.
        "${ALLOWED_ORIGINS:-http://127.0.0.1:5173,http://terminal.localhost:8080}",
        "${ALLOWED_ORIGINS:-http://terminal.localhost:8080,http://localhost:4173}",
        # A non-loopback host, https, a path, or a port web does not publish.
        "${ALLOWED_ORIGINS:-http://terminal.localhost:8080,http://example.com:8080}",
        "${ALLOWED_ORIGINS:-https://terminal.localhost:8080}",
        "${ALLOWED_ORIGINS:-http://terminal.localhost:8080/app}",
        "${ALLOWED_ORIGINS:-http://terminal.localhost:9000}",
        "${ALLOWED_ORIGINS:-http://terminal.localhost}",
        # The documented address must be there.
        "${ALLOWED_ORIGINS:-http://127.0.0.1:8080}",
        # No colon: a blank .env value would win and the engine's own default would apply.
        "${ALLOWED_ORIGINS-http://terminal.localhost:8080}",
        # A fixed list: a custom tunnel port set in .env would be ignored.
        "http://terminal.localhost:8080",
        "",
    ],
)
def test_unsafe_allowed_origins_are_refused(
    compose: dict[str, Any], env_example: str, value: str
) -> None:
    compose["services"]["engine"]["environment"]["ALLOWED_ORIGINS"] = value
    assert any("ALLOWED_ORIGINS" in p for p in find_problems(compose, env_example))


def test_missing_allowed_origins_is_refused(compose: dict[str, Any], env_example: str) -> None:
    del compose["services"]["engine"]["environment"]["ALLOWED_ORIGINS"]
    assert any("ALLOWED_ORIGINS" in p for p in find_problems(compose, env_example))


def test_list_form_environment_is_understood(compose: dict[str, Any], env_example: str) -> None:
    env = compose["services"]["engine"]["environment"]
    compose["services"]["engine"]["environment"] = [f"{k}={v}" for k, v in env.items()]
    assert find_problems(compose, env_example) == []


def test_web_port_and_origins_must_agree(compose: dict[str, Any], env_example: str) -> None:
    # Moving the published port without the origins would refuse every sign-in.
    compose["services"]["web"]["ports"] = ["127.0.0.1:9090:80"]
    assert compose["services"]["engine"]["environment"]["ALLOWED_ORIGINS"] == TUNNEL_DEFAULT
    assert any("9090" in p or "port web" in p for p in find_problems(compose, env_example))


@pytest.mark.parametrize(
    "line",
    [
        "ALLOWED_ORIGINS=http://127.0.0.1:5173,http://localhost:5173",
        "ALLOWED_ORIGINS='http://terminal.localhost:8080'",
    ],
)
def test_env_example_must_leave_origins_blank(
    compose: dict[str, Any], env_example: str, line: str
) -> None:
    edited = ORIGINS_LINE.sub(line, env_example)
    assert edited != env_example
    assert any(".env.example" in p for p in find_problems(compose, edited))


def test_env_example_must_have_the_line(compose: dict[str, Any], env_example: str) -> None:
    edited = ORIGINS_LINE.sub("", env_example)
    assert any(".env.example" in p for p in find_problems(compose, edited))


def _replace_line(text: str, key: str, new: str) -> str:
    """`text` with its single `KEY=...` line replaced by `new` (which may hold several lines)."""
    pattern = re.compile(rf"^{key}=[^\r\n]*", re.MULTILINE)
    assert len(pattern.findall(text)) == 1, key
    return pattern.sub(lambda _: new, text)


@pytest.mark.parametrize(
    "line",
    [
        # A shared default password every copied .env would keep (the README sed skips it).
        "POSTGRES_PASSWORD=change-me",
        # Quotes are not blank to `sed s/^POSTGRES_PASSWORD=$/`, so step 2 would do nothing.
        "POSTGRES_PASSWORD=''",
        # Two lines: the README fills the blank one, but the later line decides.
        "POSTGRES_PASSWORD=\nPOSTGRES_PASSWORD=",
        "",
    ],
)
def test_env_example_postgres_password_must_be_one_blank_line(
    compose: dict[str, Any], env_example: str, line: str
) -> None:
    edited = _replace_line(env_example, "POSTGRES_PASSWORD", line)
    assert any("POSTGRES_PASSWORD" in p for p in find_problems(compose, edited))


@pytest.mark.parametrize(
    "line",
    [
        # A pasted hash above the template's empty line is silently ignored (last one wins).
        "OPERATOR_PASSWORD_HASH='$argon2id$v=19$m=65536,t=3,p=4$abc$def'\nOPERATOR_PASSWORD_HASH=''",
        # A hash in the template would be a password shared by every deployment.
        "OPERATOR_PASSWORD_HASH='$argon2id$v=19$m=65536,t=3,p=4$abc$def'",
        "",
    ],
)
def test_env_example_password_hash_must_be_one_empty_line(
    compose: dict[str, Any], env_example: str, line: str
) -> None:
    edited = _replace_line(env_example, "OPERATOR_PASSWORD_HASH", line)
    assert any("OPERATOR_PASSWORD_HASH" in p for p in find_problems(compose, edited))


def test_env_example_password_hash_may_be_bare_empty(
    compose: dict[str, Any], env_example: str
) -> None:
    # `OPERATOR_PASSWORD_HASH=` (no quotes) is just as empty; only one line and no value matter.
    edited = _replace_line(env_example, "OPERATOR_PASSWORD_HASH", "OPERATOR_PASSWORD_HASH=")
    assert find_problems(compose, edited) == []
