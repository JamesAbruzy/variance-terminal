"""Warnings that repeat at venue speed, logged at most once a minute per key.

A venue that sends one bad row per update would otherwise write 20 identical warnings a
second and bury everything else in the log. The first occurrence is logged at once; repeats
within ``interval_s`` are counted, and the next logged line says how many were suppressed.

    throttled = ThrottledLog(logger)
    throttled.warning(f"crossed-ticker:{symbol}", "%s ticker is crossed; bid/ask dropped", symbol)
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable


class ThrottledLog:
    def __init__(
        self,
        logger: logging.Logger,
        interval_s: float = 60.0,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._logger = logger
        self.interval_s = interval_s
        self._monotonic = monotonic
        self._last: dict[str, float] = {}
        self.suppressed: dict[str, int] = {}  # repeats not logged since the key's last line

    def warning(self, key: str, msg: str, *args: object) -> bool:
        """Log ``msg % args`` unless ``key`` was logged less than ``interval_s`` ago.

        Returns True when the line was written (handy in tests)."""
        return self._log(logging.WARNING, key, msg, *args)

    def error(self, key: str, msg: str, *args: object) -> bool:
        return self._log(logging.ERROR, key, msg, *args)

    def _log(self, level: int, key: str, msg: str, *args: object) -> bool:
        now = self._monotonic()
        last = self._last.get(key)
        if last is not None and now - last < self.interval_s:
            self.suppressed[key] = self.suppressed.get(key, 0) + 1
            return False
        repeats = self.suppressed.pop(key, 0)
        self._last[key] = now
        if repeats:
            self._logger.log(level, msg + " (%d similar suppressed)", *args, repeats)
        else:
            self._logger.log(level, msg, *args)
        return True
