"""The setup commands in the infra docs must be safe for a beginner to re-run.

Docker is not installed on the dev machine (DECISIONS D-002), so nothing executes these commands
in CI. These tests guard the exact pitfalls a review found:

- Copying .env.example over an existing .env wipes the password hash (and, later, venue keys).
- Re-running the first-deploy `sed` would set a Postgres password the existing database rejects.
- A plain `--reload` also watches engine/.venv, so `pip install` restarts the engine mid-install.
- An SSH tunnel bound to 127.0.0.1 only leaves [::1] (which browsers try first for *.localhost)
  to any other app, which then receives the session cookie; ssh does not even warn.
- `Get-NetTCPConnection` without -ErrorAction prints a red error on a free port, and its default
  table hides the OwningProcess column (the PID to stop) at 120 columns.
- A hand-picked POSTGRES_PASSWORD with @ / % breaks the engine's unescaped database URL.
- A bare `python -m app.cli ...` or `python -m alembic ...` runs the SYSTEM Python, which has
  none of the engine's packages (DECISIONS D-035): name the venv Python or `docker compose run`.

Run with the engine venv (scripts/check.sh and scripts/check.ps1 do this):
    engine/.venv/bin/python -m pytest -q -p no:cacheprovider scripts
"""

from __future__ import annotations

import re

import pytest

from check_compose import ROOT

# Only files the infra area owns; docs/ARCHITECTURE.md is checked by its own owner.
DOC_FILES = ["README.md", ".env.example", "docs/DEPLOY.md", "docs/SECURITY.md"]

# `cp <src>.env.example <dst>.env` and its PowerShell twin. `dst` is the target path.
CP = re.compile(r"\bcp\s+\S*\.env\.example\s+(?P<dst>\S*\.env)(?![\w.])")
COPY_ITEM = re.compile(r"\bCopy-Item\s+\S*\.env\.example\s+(?P<dst>\S*\.env)(?![\w.])")
# The sed command itself; \b keeps words such as "used" or "based" from counting.
SED = re.compile(r"\bsed\b")
# One dev uvicorn command, up to the end of its code span or line.
UVICORN = re.compile(r"uvicorn app\.main:create_app[^`\r\n]*")
# One SSH tunnel command (also inside the docker-compose.yml header comment).
TUNNEL = re.compile(r"\bssh -N\b[^`\r\n]*")
# The argument of each `-L`, quotes included.
FORWARD_ARG = re.compile(r"-L\s+(\S+)")
# A safe forward: an explicit loopback bind address, a local port, and the VPS's published UI.
FORWARD = re.compile(r"^(?P<bind>127\.0\.0\.1|\[::1\]):(?P<port>\d+):127\.0\.0\.1:8080$")
# Where the tunnel command is documented in files this area owns.
TUNNEL_FILES = {"README.md": 2, "docs/SECURITY.md": 1, "docker-compose.yml": 1}
# The port-check command, up to the end of its code span or line.
PORT_CHECK = re.compile(r"Get-NetTCPConnection[^`\r\n]*")
# A command that runs an engine module; `python` is the word just before `-m`.
ENGINE_MODULE = re.compile(r"(?P<python>\S+)\s+-m\s+(?:app\.cli|alembic)\b")
# The engine venv's Python: PowerShell, Linux/macOS, and Git Bash on Windows.
VENV_PYTHONS = {r".\.venv\Scripts\python", ".venv/bin/python", ".venv/Scripts/python.exe"}
# Inside the engine image `python` IS the engine's Python.
DOCKER_RUN = "docker compose run --rm --no-deps engine python"


def _lines(name: str) -> list[str]:
    return (ROOT / name).read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("name", DOC_FILES)
def test_env_copy_never_overwrites_an_existing_env(name: str) -> None:
    for number, line in enumerate(_lines(name), start=1):
        for match in CP.finditer(line):
            guard = f"[ -e {match['dst']} ] || "
            assert line[: match.start()].endswith(guard), f"{name}:{number}: {line.strip()}"
        for match in COPY_ITEM.finditer(line):
            guard = f"if (-not (Test-Path {match['dst']})) {{ "
            assert line[: match.start()].endswith(guard), f"{name}:{number}: {line.strip()}"


def test_the_guarded_copies_are_really_there() -> None:
    # Without this, deleting every copy command would also pass the test above.
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert len(CP.findall(text)) >= 2  # VPS step 1 and Linux/macOS dev
    assert len(COPY_ITEM.findall(text)) >= 1  # Windows dev


@pytest.mark.parametrize("name", DOC_FILES)
def test_postgres_password_sed_only_fills_a_blank_value(name: str) -> None:
    for number, line in enumerate(_lines(name), start=1):
        if SED.search(line) and "POSTGRES_PASSWORD" in line:
            # `^...=$` matches only an empty value, so an existing password is never replaced.
            assert "s/^POSTGRES_PASSWORD=$/" in line, f"{name}:{number}: {line.strip()}"


def test_the_postgres_sed_is_really_there() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "s/^POSTGRES_PASSWORD=$/" in text


def test_dev_reload_watches_only_the_app_folder() -> None:
    commands = [
        command
        for line in _lines("README.md")
        for command in UVICORN.findall(line)
        if "--reload" in command
    ]
    assert len(commands) >= 4  # sections (b) and (c), and both columns of the commands table
    for command in commands:
        assert "--reload-dir app" in command, command


def tunnel_problems(command: str) -> list[str]:
    """Why one documented `ssh -N ...` tunnel command is unsafe (empty list = it is safe)."""
    problems: list[str] = []
    if "-o ExitOnForwardFailure=yes" not in command:
        # Without it ssh keeps running when a bind fails, so the tunnel can be half-bound.
        problems.append("missing -o ExitOnForwardFailure=yes")
    forwards: set[tuple[str, str]] = set()
    for arg in FORWARD_ARG.findall(command):
        spec = arg.strip('"')
        match = FORWARD.match(spec)
        if match is None:
            problems.append(f"-L {arg} needs an explicit loopback address (127.0.0.1 or [::1])")
            continue
        if match["bind"] == "[::1]" and arg != f'"{spec}"':
            # Unquoted, bash may treat [::1] as a file pattern and PowerShell may misparse it.
            problems.append(f'-L {arg} must be written in double quotes: "{spec}"')
        forwards.add((match["bind"], match["port"]))
    ports = {port for _, port in forwards}
    if len(ports) != 1:
        problems.append(f"expected one local port, found {sorted(ports) or 'none'}")
    else:
        (port,) = ports
        # Browsers try [::1] first for *.localhost, so both loopback addresses must be held.
        for bind in ("127.0.0.1", "[::1]"):
            if (bind, port) not in forwards:
                problems.append(f"missing the {bind}:{port} forward")
    return problems


@pytest.mark.parametrize(("name", "minimum"), TUNNEL_FILES.items())
def test_tunnel_holds_both_loopback_addresses(name: str, minimum: int) -> None:
    commands = [
        (number, command)
        for number, line in enumerate(_lines(name), start=1)
        for command in TUNNEL.findall(line)
    ]
    # The count guards against the commands being reworded out of this test's reach.
    assert len(commands) >= minimum, f"{name}: expected {minimum}+ tunnel commands"
    for number, command in commands:
        assert tunnel_problems(command) == [], f"{name}:{number}: {command}"


@pytest.mark.parametrize(
    "command",
    [
        # The pre-fix form: only IPv4 loopback, so another app can take [::1]:8080.
        "ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 user@vps",
        # Both forwards, but ssh would keep running if one of them cannot bind.
        'ssh -N -L 127.0.0.1:8080:127.0.0.1:8080 -L "[::1]:8080:127.0.0.1:8080" user@vps',
        # No bind address: with GatewayPorts yes it listens on every interface.
        "ssh -N -o ExitOnForwardFailure=yes -L 8080:127.0.0.1:8080 user@vps",
        # The two forwards on different local ports: [::1]:9000 stays free.
        "ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:9000:127.0.0.1:8080 "
        '-L "[::1]:8080:127.0.0.1:8080" user@vps',
        # Unquoted brackets.
        "ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:8080:127.0.0.1:8080 "
        "-L [::1]:8080:127.0.0.1:8080 user@vps",
    ],
)
def test_unsafe_tunnel_commands_are_caught(command: str) -> None:
    assert tunnel_problems(command) != []


def test_port_check_is_quiet_and_shows_the_pid() -> None:
    commands = [
        (number, command)
        for name in DOC_FILES
        for number, line in enumerate(_lines(name), start=1)
        for command in PORT_CHECK.findall(line)
    ]
    assert len(commands) >= 2  # README: engine port 8000 and tunnel port 8080
    for number, command in commands:
        # SilentlyContinue: a free port prints nothing instead of a red CIM error.
        assert "-State Listen -ErrorAction SilentlyContinue" in command, f"{number}: {command}"
        # Select-Object: the PID column survives a 120-column window.
        assert "Select-Object LocalAddress, OwningProcess" in command, f"{number}: {command}"


def engine_command_problems(line: str) -> list[str]:
    """Engine-module commands on one line that do not name the engine's own Python."""
    problems: list[str] = []
    for match in ENGINE_MODULE.finditer(line):
        python = match["python"].lstrip("`'\"(")  # a code span or quote may open the command
        if python in VENV_PYTHONS:
            continue
        if python == "python" and line[: match.end("python")].endswith(DOCKER_RUN):
            continue
        problems.append(match.group(0))
    return problems


@pytest.mark.parametrize("name", DOC_FILES)
def test_engine_commands_name_the_engine_python(name: str) -> None:
    for number, line in enumerate(_lines(name), start=1):
        assert engine_command_problems(line) == [], f"{name}:{number}: {line.strip()}"


def test_the_engine_commands_are_really_there() -> None:
    # Without this, rewording every command out of ENGINE_MODULE's reach would also pass.
    counts = {
        name: sum(len(ENGINE_MODULE.findall(line)) for line in _lines(name))
        for name in ("README.md", ".env.example", "docs/SECURITY.md")
    }
    assert counts["README.md"] >= 10, counts  # hash-password and migrate, per shell
    assert counts[".env.example"] >= 2, counts  # the OPERATOR_PASSWORD_HASH hint: local and VPS
    assert counts["docs/SECURITY.md"] >= 3, counts  # section 4, section 6, incident step 4


@pytest.mark.parametrize(
    "line",
    [
        # The pre-fix .env.example and SECURITY.md hint.
        "# create it with: python -m app.cli hash-password",
        "run `python -m alembic upgrade head` from engine/",
        # `py` (the Windows launcher) is a system Python too.
        "py -m app.cli hash-password",
        # `python` without the `docker compose run ... engine` prefix in front of it.
        "docker compose exec engine sh, then python -m app.cli hash-password",
    ],
)
def test_bare_engine_commands_are_caught(line: str) -> None:
    assert engine_command_problems(line) != []


@pytest.mark.parametrize("name", [".env.example", "README.md"])
def test_postgres_password_rule_is_documented(name: str) -> None:
    # The password goes unescaped into the engine's DATABASE_URL (docker-compose.yml).
    text = (ROOT / name).read_text(encoding="utf-8").lower()
    assert "letters and digits only" in text
