FROM python:3.12.15-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
RUN groupadd --system --gid 10001 app && useradd --system --uid 10001 --gid app --home-dir /app app
# Every package, transitive ones included, at an exact hash-checked version; wheels only, so no
# PyPI setup.py runs at build time. Regenerate the lock with scripts/lock_requirements.py.
# (Copied before the code, so code-only changes reuse this cached layer.)
COPY requirements.lock ./
RUN pip install --require-hashes --only-binary=:all: -r requirements.lock
COPY pyproject.toml ./
COPY app ./app
# Two steps because pip cannot hash-check a local directory. --no-deps stops pip resolving
# anything new, --no-build-isolation builds with the locked setuptools instead of downloading
# one, and pip check fails the build if the lock misses a dependency.
RUN pip install --no-deps --no-build-isolation . && pip check
COPY alembic.ini ./
COPY alembic ./alembic
# Code and migrations stay root-owned (read-only for `app`), so code running inside the engine
# cannot rewrite the engine's own files to survive a restart. Only the SQLite folder is writable.
RUN mkdir -p /app/data && chown app:app /app/data
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"
# CMD (not ENTRYPOINT) so `docker compose run --rm engine python -m app.cli hash-password` works;
# inline sh -c avoids shipping a .sh file that Windows could save with CRLF line endings.
# uvicorn stays at info: at debug its websockets layer logs every handshake header, including
# the session cookie. LOG_LEVEL controls only the engine's own `app` logger (app/core/log.py).
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips '*' --no-server-header --log-level info"]
