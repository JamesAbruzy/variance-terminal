#!/usr/bin/env bash
# Runs every lint, format, type, test and build check for the engine and the web app, a static
# safety check of docker-compose.yml, then makes sure no .env file is tracked by git.
# Stops at the first failure.
#
# Usage (from anywhere):  bash scripts/check.sh
# Works on Linux, macOS and Git Bash on Windows.
set -euo pipefail

# Resolve the repo root from this script's location, so the caller's directory does not matter.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENGINE_DIR="$ROOT/engine"
WEB_DIR="$ROOT/web"

fail() {
  printf '\nCHECK FAILED: %s\n' "$1" >&2
  exit 1
}

# run <area> <dir> <command...>: print the step, run it inside <dir>, stop with a clear message on failure.
run() {
  local area="$1" dir="$2"
  shift 2
  printf '\n==> [%s] %s\n' "$area" "$*"
  # A subshell keeps the `cd` from leaking into the next step.
  if ! (cd "$dir" && "$@"); then
    fail "[$area] '$*' failed (see the output above)."
  fi
}

# --- Engine -----------------------------------------------------------------
# Windows venvs put python in Scripts/, Linux/macOS venvs in bin/.
if [ -f "$ENGINE_DIR/.venv/Scripts/python.exe" ]; then
  PY="$ENGINE_DIR/.venv/Scripts/python.exe"
elif [ -f "$ENGINE_DIR/.venv/bin/python" ]; then
  PY="$ENGINE_DIR/.venv/bin/python"
else
  cat >&2 <<'EOF'

CHECK FAILED: the engine virtualenv was not found (engine/.venv).
Create it first (see README.md, "Local dev"):
  cd engine
  python3 -m venv .venv                                           # Git Bash on Windows: py -3.11 (or -3.12) -m venv .venv
  .venv/bin/python -m pip install -c constraints.txt -e ".[dev]"  # Git Bash on Windows: .venv/Scripts/python.exe -m pip install -c constraints.txt -e ".[dev]"
(PowerShell users: run scripts/check.ps1 instead; it prints the PowerShell commands.)
EOF
  exit 1
fi

run engine "$ENGINE_DIR" "$PY" -m ruff check .
run engine "$ENGINE_DIR" "$PY" -m ruff format --check .
run engine "$ENGINE_DIR" "$PY" -m pytest -q

# --- Compose ----------------------------------------------------------------
# Docker is not installed on the dev machine, so check docker-compose.yml's safety rules
# statically (UI published on 127.0.0.1 only, tunnel-only ALLOWED_ORIGINS), and that the
# docs' setup, SSH tunnel and port-check commands are safe (scripts/test_setup_docs.py).
# The helpers live in scripts/ and reuse the engine
# venv, which already has PyYAML and pytest. `pytest scripts` runs every scripts/test_*.py.
run compose "$ROOT" "$PY" -m ruff check scripts
run compose "$ROOT" "$PY" -m ruff format --check scripts
run compose "$ROOT" "$PY" -m pytest -q -p no:cacheprovider scripts
run compose "$ROOT" "$PY" -I scripts/check_compose.py

# --- Web --------------------------------------------------------------------
command -v npm >/dev/null 2>&1 || fail "[web] npm was not found on PATH. Install Node.js 22.22.2 or newer."

# Only install when node_modules is missing; `npm ci` wipes and reinstalls everything, which is slow.
if [ ! -d "$WEB_DIR/node_modules" ]; then
  run web "$WEB_DIR" npm ci
fi
run web "$WEB_DIR" npm run lint
run web "$WEB_DIR" npm run format:check
run web "$WEB_DIR" npm run typecheck
run web "$WEB_DIR" npm test
run web "$WEB_DIR" npm run build

# --- Repo hygiene -----------------------------------------------------------
printf '\n==> [repo] git must not track a .env file\n'
command -v git >/dev/null 2>&1 || fail "[repo] git was not found on PATH."
git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
  || fail "[repo] $ROOT is not a git repository, so the .env check cannot run."

# `--error-unmatch` exits 0 only if git tracks (or has staged) the file, which must never happen.
if git -C "$ROOT" ls-files --error-unmatch .env >/dev/null 2>&1; then
  fail "[repo] .env is tracked by git. Untrack it (git rm --cached .env), rotate every secret in it, and commit."
fi
# Belt and braces: no .env or .env.* file anywhere in the repo, except the .env.example template.
# git runs on its own line so a git failure stops the check (fail closed) instead of being
# swallowed by the `|| true` that the grep below needs when nothing matches.
all_env="$(git -C "$ROOT" ls-files -- ':(glob)**/.env' ':(glob)**/.env.*')" \
  || fail "[repo] 'git ls-files' failed, so the .env check could not run."
tracked_env="$(printf '%s\n' "$all_env" | grep -v -E '(^|/)\.env\.example$' || true)"
if [ -n "$tracked_env" ]; then
  fail "[repo] these env files are tracked by git and may contain secrets: $tracked_env"
fi
echo "OK: no .env file is tracked."

printf '\nAll checks passed.\n'
