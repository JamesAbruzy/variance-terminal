"""Logging setup for the engine's own loggers.

Named ``log.py`` (not ``logging.py``) so it can never shadow the standard library module.
uvicorn configures its own ``uvicorn.*`` loggers; we only set up the ``app`` logger tree,
which every module reaches through ``logging.getLogger(__name__)``. ``LOG_LEVEL`` applies to
that tree only: the Dockerfile keeps uvicorn itself at ``info`` (DECISIONS D-028).
"""

from __future__ import annotations

import logging
import time

_HANDLER_NAME = "terminal-engine"
_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_DATE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_SQL_LOGGERS = ("aiosqlite", "asyncpg", "sqlalchemy.engine", "sqlalchemy.pool")

# Header lines that carry credentials. At DEBUG, the websockets library (which uvicorn uses
# for /ws) logs every handshake header as "< name: value" (request) or "> name: value"
# (response), which would put the live session cookie into the log.
_SECRET_HEADER_PREFIXES = ("< cookie:", "< authorization:", "> set-cookie:")
# uvicorn hands its "uvicorn.error" logger to websockets; "websockets.server" is the
# library's own default, used when websockets runs without uvicorn's logger.
_HEADER_LOGGERS = ("uvicorn.error", "websockets.server")


class DropSecretHeaders(logging.Filter):
    """Drops log records that would print a Cookie, Authorization or Set-Cookie header.

    A second line of defence for anyone who runs uvicorn with ``--log-level debug`` by hand.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            # getMessage(), not record.msg: websockets logs "< %s: %s" with separate args.
            message = record.getMessage()
        except Exception:
            return True  # a broken record is logging's problem to report, not ours
        return not message.lower().startswith(_SECRET_HEADER_PREFIXES)


def configure_logging(level: str) -> None:
    """Send ``app.*`` log records to stderr with UTC timestamps.

    Safe to call more than once (tests build many apps): the handler and the filters are
    added only once.
    """
    # Database driver debug logs print every SQL statement *with its parameters* (session
    # token hashes, for example). Keep them at WARNING even if someone turns logging up.
    for noisy in _SQL_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)

    for name in _HEADER_LOGGERS:
        header_logger = logging.getLogger(name)
        if not any(isinstance(f, DropSecretHeaders) for f in header_logger.filters):
            header_logger.addFilter(DropSecretHeaders())

    logger = logging.getLogger("app")
    logger.setLevel(str(level).upper())
    if any(handler.get_name() == _HANDLER_NAME for handler in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.set_name(_HANDLER_NAME)
    formatter = logging.Formatter(_FORMAT, _DATE_FORMAT)
    formatter.converter = time.gmtime  # timestamps in UTC, matching the rest of the engine
    handler.setFormatter(formatter)
    logger.addHandler(handler)
