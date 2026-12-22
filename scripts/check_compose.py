"""Static safety checks for docker-compose.yml and .env.example. Docker is not needed.

Docker is not installed on the dev machine (DECISIONS D-002), so `docker compose config` cannot
validate the stack here. This script reads the two files instead and fails if an edit would break
one of the deployment's safety rules:

  1. Only `web` publishes a port, and only on 127.0.0.1. Docker bypasses ufw for published
     ports, so "8080:80" would put the UI on the public internet.
  2. The engine runs with APP_ENV=prod.
  3. The engine's ALLOWED_ORIGINS has the form ${ALLOWED_ORIGINS:-<list>}: a value in .env still
     wins, and a blank or missing one falls back to <list>. Every origin in <list> is a plain
     http loopback address on the port `web` publishes, never a dev-server port such as Vite's
     5173. Cookies ignore ports, so any listed origin is fully trusted with the session.
  4. .env.example leaves ALLOWED_ORIGINS blank, so a copied template cannot replace that list.
  5. .env.example has exactly one POSTGRES_PASSWORD= line with a truly blank value (the README's
     first-deploy `sed` fills only a blank value, so a template value would silently become every
     deployment's database password), and exactly one empty OPERATOR_PASSWORD_HASH line (the
     README says "replace that line"; with two lines the last one wins and a pasted hash is lost).

Usage (from anywhere; the engine venv's Python has PyYAML):
    Windows:      engine\\.venv\\Scripts\\python -I scripts\\check_compose.py
    Linux/macOS:  engine/.venv/bin/python -I scripts/check_compose.py
scripts/check.sh and scripts/check.ps1 run it; scripts/test_check_compose.py tests it.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "docker-compose.yml"
ENV_EXAMPLE_FILE = ROOT / ".env.example"

# The only host the published UI port may bind to.
PUBLISH_HOST = "127.0.0.1"
# Host names that reach the laptop end of the SSH tunnel. terminal.localhost is the documented
# one: its cookie is kept apart from every other 127.0.0.1 / localhost app.
LOOPBACK_HOSTS = frozenset({"terminal.localhost", "127.0.0.1", "localhost"})
DOCUMENTED_HOST = "terminal.localhost"
# Vite's dev (5173) and preview (4173) ports: the VPS engine must never trust them.
DEV_SERVER_PORTS = frozenset({5173, 4173})
# ${ALLOWED_ORIGINS:-default}. The colon matters: without it a blank .env value would win.
ORIGINS_WITH_DEFAULT = re.compile(r"^\$\{ALLOWED_ORIGINS:-(?P<default>[^}]*)\}$")


def service_environment(service: dict[str, Any]) -> dict[str, str]:
    """A service's `environment:` as a dict, for both the mapping and the KEY=VALUE list form."""
    env = service.get("environment") or {}
    if isinstance(env, list):
        pairs = (str(item).partition("=") for item in env)
        return {key: value for key, _, value in pairs}
    return {str(key): "" if value is None else str(value) for key, value in env.items()}


def parse_port(entry: Any) -> tuple[str | None, int | None]:
    """(host IP, published port) of one `ports:` entry; None for a part that is missing."""
    if isinstance(entry, dict):  # long form: {target: 80, published: 8080, host_ip: ...}
        published = entry.get("published")
        return entry.get("host_ip"), int(published) if published is not None else None
    parts = str(entry).split(":")
    if len(parts) == 3:  # "127.0.0.1:8080:80"
        host, published = parts[0], parts[1]
    elif len(parts) == 2:  # "8080:80": binds to every interface
        host, published = None, parts[0]
    else:  # "80": a random public port
        return None, None
    return host, int(published) if published.isdigit() else None


def find_problems(compose: dict[str, Any], env_example: str) -> list[str]:
    """Every broken safety rule, as one readable line each (empty list = all good)."""
    problems: list[str] = []
    services: dict[str, Any] = compose.get("services") or {}

    # Rule 1: only `web` publishes, and only on 127.0.0.1.
    web_ports: set[int] = set()
    for name, service in services.items():
        for entry in (service or {}).get("ports") or []:
            if name != "web":
                problems.append(f"service '{name}' publishes port {entry!r}; only 'web' may.")
                continue
            host, published = parse_port(entry)
            if host != PUBLISH_HOST or published is None:
                problems.append(
                    f"web port {entry!r} must look like '{PUBLISH_HOST}:<port>:80'; anything "
                    "else is reachable from the internet (Docker bypasses ufw)."
                )
            else:
                web_ports.add(published)
    if "web" not in services or not web_ports:
        problems.append(f"web must publish the UI on {PUBLISH_HOST}:<port> for the SSH tunnel.")

    engine_env = service_environment(services.get("engine") or {})

    # Rule 2: production mode (no API docs; prod defaults).
    if engine_env.get("APP_ENV") != "prod":
        problems.append("engine environment must set APP_ENV: prod.")

    # Rule 3: ALLOWED_ORIGINS overridable from .env, with a tunnel-only default.
    match = ORIGINS_WITH_DEFAULT.match(engine_env.get("ALLOWED_ORIGINS", "").strip())
    if match is None:
        problems.append(
            "engine environment must set ALLOWED_ORIGINS to "
            '"${ALLOWED_ORIGINS:-<tunnel origins>}" (with the colon, so a blank .env value '
            "still gets the tunnel-only default)."
        )
    else:
        origins = [item.strip() for item in match.group("default").split(",") if item.strip()]
        for origin in origins:
            problems.extend(origin_problems(origin, web_ports))
        documented = {f"http://{DOCUMENTED_HOST}:{port}" for port in web_ports}
        if web_ports and not documented & set(origins):
            problems.append(
                f"ALLOWED_ORIGINS default must include the documented UI address "
                f"({', '.join(sorted(documented))})."
            )

    # Rule 4: the template must not pin a list that would replace the compose default.
    values = template_values(env_example, "ALLOWED_ORIGINS")
    if len(values) != 1:
        problems.append(".env.example must contain exactly one ALLOWED_ORIGINS= line.")
    elif values[0].strip("'\""):
        problems.append(
            ".env.example must leave ALLOWED_ORIGINS blank: a copied value replaces the "
            "tunnel-only default in docker-compose.yml."
        )

    # Rule 5: no shared secrets in the template, and one line per secret so "replace it" works.
    values = template_values(env_example, "POSTGRES_PASSWORD")
    if values != [""]:
        # Raw comparison on purpose: '' is not blank to `sed s/^POSTGRES_PASSWORD=$/`.
        problems.append(
            ".env.example must contain exactly one POSTGRES_PASSWORD= line with nothing after "
            "the '=' (no quotes): the README's first-deploy step only fills a blank value."
        )
    values = template_values(env_example, "OPERATOR_PASSWORD_HASH")
    if len(values) != 1 or values[0].strip("'\""):
        problems.append(
            ".env.example must contain exactly one empty OPERATOR_PASSWORD_HASH='' line: the "
            "README says to replace that line, and with two lines the last one wins."
        )
    return problems


def template_values(env_example: str, key: str) -> list[str]:
    """The raw value (quotes kept, whitespace trimmed) of every `KEY=` line in the template."""
    prefix = f"{key}="
    return [
        line.partition("=")[2].strip()
        for line in env_example.splitlines()
        if line.startswith(prefix)
    ]


def origin_problems(origin: str, web_ports: set[int]) -> list[str]:
    """Why one default origin is not a safe tunnel origin (empty list = it is)."""
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return [f"ALLOWED_ORIGINS default {origin!r} is not a valid origin."]
    if parts.scheme != "http" or parts.path or parts.query or parts.fragment:
        return [f"ALLOWED_ORIGINS default {origin!r} must be exactly http://<host>:<port>."]
    if parts.hostname not in LOOPBACK_HOSTS:
        return [f"ALLOWED_ORIGINS default {origin!r} is not a loopback tunnel address."]
    if port in DEV_SERVER_PORTS:
        return [f"ALLOWED_ORIGINS default {origin!r} is a dev-server port the VPS never serves."]
    if port not in web_ports:
        return [f"ALLOWED_ORIGINS default {origin!r} is not on the port web publishes."]
    return []


def main() -> int:
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    env_example = ENV_EXAMPLE_FILE.read_text(encoding="utf-8")
    problems = find_problems(compose, env_example)
    if problems:
        print("docker-compose.yml / .env.example break a deployment safety rule:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print("OK: docker-compose.yml and .env.example pass the static safety checks.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
