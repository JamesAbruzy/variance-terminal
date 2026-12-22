"""The alert service (Phase 4 contract §10.11, D-122): every alert in the event log, Discord
messages rate-limited, merged and deduplicated, the webhook's source and failure states, and
the URL never written anywhere. A mock transport and a fake clock: no network, no waiting."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx2
import pytest
from helpers import create_schema, query_db, sqlite_url
from orders_fakes import T0

from app.alerts.service import AlertService
from app.core.config import Settings
from app.core.log import configure_logging
from app.db.session import make_engine, make_sessionmaker
from app.domain.enums import TradingMode
from app.engine.settings_store import EngineSettingsStore

URL = "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz_-012345k9Zq"
ENV_URL = (
    "https://discord.com/api/webhooks/987654321098765432/ZyXwVuTsRqPoNmLkJiHgFeDcBa_-987654EnvX"
)


class FakeTime:
    """monotonic() and sleep() for the sender: sleeping moves time, instantly."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class Discord:
    """A scripted Discord: answers in order, then the default."""

    def __init__(self, *answers: int) -> None:
        self.answers = list(answers)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        status = self.answers.pop(0) if self.answers else 204
        if status == 429:
            return httpx2.Response(429, json={"retry_after": 0.5})
        return httpx2.Response(status)

    @property
    def contents(self) -> list[str]:
        return [r["content"] for r in self.requests]


async def make(
    tmp_path: Path,
    discord: Discord,
    *,
    webhook: str | None = URL,
    env_url: str | None = None,
    mode: TradingMode = TradingMode.PAPER,
) -> tuple[AlertService, EngineSettingsStore, FakeTime, Any]:
    db = tmp_path / "alerts.db"
    create_schema(db)
    engine = make_engine(sqlite_url(db))
    sessionmaker = make_sessionmaker(engine)
    store = EngineSettingsStore(sessionmaker, lambda: T0)
    await store.load()
    if webhook is not None:
        await store.set_discord_webhook_url(webhook)
    time = FakeTime()
    settings = Settings(_env_file=None, discord_webhook_url=env_url)
    service = AlertService(
        settings=settings,
        store=store,
        clock=lambda: T0,
        mode=mode,
        sessionmaker=sessionmaker,
        transport=httpx2.MockTransport(discord),
        monotonic=time.monotonic,
        sleep=time.sleep,
    )
    await service.start()
    service.db_path = db  # type: ignore[attr-defined]
    service.engine = engine  # type: ignore[attr-defined]
    return service, store, time, engine


async def close(service: AlertService) -> None:
    await service.stop(0.5)
    await service.engine.dispose()  # type: ignore[attr-defined]


async def test_every_alert_goes_to_the_event_log_and_discord(tmp_path: Path) -> None:
    discord = Discord()
    service, _store, _time, _engine = await make(tmp_path, discord)
    try:
        service.alert("engine_armed", "info", "Engine ARMED", "by operator", key="armed")
        await service.drain()
        rows = query_db(
            service.db_path,  # type: ignore[attr-defined]
            "SELECT level, source, message, data FROM event_log",
        )
        assert rows[0][:3] == ("info", "alerts", "Engine ARMED: by operator")
        assert json.loads(rows[0][3]) == {"kind": "engine_armed", "key": "armed"}
        assert discord.contents == ["[PAPER] INFO Engine ARMED: by operator"]
        assert service.status().configured and service.status().source == "settings"
        assert service.status().hint == "…k9Zq"
    finally:
        await close(service)


async def test_live_mode_prefix(tmp_path: Path) -> None:
    discord = Discord()
    service, *_ = await make(tmp_path, discord, mode=TradingMode.LIVE)
    try:
        service.alert("lease_lost", "error", "Lease", "lost")
        await service.drain()
        assert discord.contents == ["[LIVE] ERROR Lease: lost"]
    finally:
        await close(service)


async def test_queued_alerts_are_merged_and_spaced_by_2_s(tmp_path: Path) -> None:
    discord = Discord()
    service, _store, time, _engine = await make(tmp_path, discord)
    try:
        service.alert("a", "info", "First", "1")
        await service.drain()
        for n in range(12):
            service.alert("b", "warning", f"Alert {n}", "x")
        await service.drain()
        assert len(discord.contents) == 2
        lines = discord.contents[1].split("\n")
        assert len(lines) == 11
        assert lines[0] == "[PAPER] WARNING Alert 0: x"
        assert lines[-1] == "… and 2 more"
        assert any(abs(s - 2.0) < 1e-9 for s in time.slept)  # waited for the 2 s spacing
    finally:
        await close(service)


async def test_the_same_key_is_sent_once_per_10_minutes(tmp_path: Path) -> None:
    discord = Discord()
    service, _store, time, _engine = await make(tmp_path, discord)
    try:
        for _ in range(3):
            service.alert("reconcile_mismatch", "warning", "Mismatch", "x", key="m:1")
        await service.drain()
        assert len(discord.contents) == 1
        assert discord.contents[0].count("Mismatch") == 1
        time.now += 601
        service.alert("reconcile_mismatch", "warning", "Mismatch", "x", key="m:1")
        await service.drain()
        assert len(discord.contents) == 2
        # Every one still reached the event log.
        count = query_db(service.db_path, "SELECT COUNT(*) FROM event_log")[0][0]  # type: ignore[attr-defined]
        assert count == 4
    finally:
        await close(service)


async def test_stop_loss_kill_and_lease_alerts_are_never_deduplicated(tmp_path: Path) -> None:
    discord = Discord()
    service, *_ = await make(tmp_path, discord)
    try:
        for kind in ("grid_stop_loss", "kill_started", "lease_lost"):
            service.alert(kind, "error", kind, "x", key="same")
            service.alert(kind, "error", kind, "x", key="same")
        await service.drain()
        text = "\n".join(discord.contents)
        assert text.count("grid_stop_loss") == 2
        assert text.count("kill_started") == 2
        assert text.count("lease_lost") == 2
    finally:
        await close(service)


async def test_a_deleted_webhook_is_marked_failing_until_replaced(tmp_path: Path) -> None:
    discord = Discord(404)
    service, store, _time, _engine = await make(tmp_path, discord)
    try:
        service.alert("a", "error", "First", "x")
        await service.drain()
        assert service.status().failing is True
        service.alert("b", "error", "Second", "x")
        await service.drain()
        assert len(discord.requests) == 1  # nothing more is sent
        # A test that works clears it.
        ok, message = await service.test()
        assert (ok, message) == (True, "Test message sent.")
        assert service.status().failing is False
        assert service.status().last_test is not None
        assert service.status().last_test.ok  # type: ignore[union-attr]
        # A new URL clears it too.
        discord.answers = [404]
        service.alert("c", "error", "Third", "x")
        await service.drain()
        assert service.status().failing is True
        await store.set_discord_webhook_url(URL.replace("k9Zq", "NeW1"))
        service.webhook_changed()
        assert service.status().failing is False
    finally:
        await close(service)


async def test_a_failing_test_reports_why(tmp_path: Path) -> None:
    discord = Discord(404)
    service, *_ = await make(tmp_path, discord)
    try:
        assert await service.test() == (False, "Discord answered 404: the webhook was deleted.")
        assert service.status().failing is True
    finally:
        await close(service)


async def test_429_waits_and_retries(tmp_path: Path) -> None:
    discord = Discord(429, 204)
    service, _store, time, _engine = await make(tmp_path, discord)
    try:
        service.alert("a", "warning", "A", "x")
        await service.drain()
        assert len(discord.requests) == 2
        assert 0.5 in time.slept
    finally:
        await close(service)


async def test_5xx_is_retried_three_times_then_dropped(tmp_path: Path) -> None:
    discord = Discord(500, 502, 503, 500)
    service, _store, time, _engine = await make(tmp_path, discord)
    try:
        service.alert("a", "warning", "A", "x")
        await service.drain()
        assert len(discord.requests) == 4
        assert service.status().failing is False
        for delay in (1.0, 2.0, 5.0):
            assert delay in time.slept
    finally:
        await close(service)


async def test_the_queue_drops_the_oldest_info_first(tmp_path: Path) -> None:
    discord = Discord()
    service, *_ = await make(tmp_path, discord)
    try:
        for task in service._tasks:
            task.cancel()
        await asyncio.gather(*service._tasks, return_exceptions=True)
        service.alert("first", "error", "Important", "x")
        for n in range(200):
            service.alert("chatter", "info", f"Info {n}", "x")
        assert service.dropped == 1
        queued = [a.title for a in service._discord]
        assert queued[0] == "Important"  # the error survived
        assert "Info 0" not in queued  # the oldest info went
        assert len(queued) == 200
        service._tasks = []
    finally:
        await service.engine.dispose()  # type: ignore[attr-defined]


async def test_no_webhook_means_event_log_only(tmp_path: Path) -> None:
    discord = Discord()
    service, *_ = await make(tmp_path, discord, webhook=None)
    try:
        service.alert("a", "info", "A", "x")
        await service.drain()
        assert discord.requests == []
        assert service.status().configured is False
        assert service.status().hint is None
        assert await service.test() == (False, "No Discord webhook is set.")
    finally:
        await close(service)


async def test_the_environment_webhook_is_used_when_valid(tmp_path: Path) -> None:
    discord = Discord()
    service, store, *_ = await make(tmp_path, discord, webhook=None, env_url=ENV_URL)
    try:
        status = service.status()
        assert (status.configured, status.source, status.hint) == (True, "env", "…EnvX")
        # The one set on the list page wins.
        await store.set_discord_webhook_url(URL)
        service.webhook_changed()
        assert service.status().source == "settings"
    finally:
        await close(service)


async def test_an_invalid_environment_webhook_counts_as_unset(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "https://hooks.example/SECRET-HOOK-55"
    with caplog.at_level(logging.WARNING):
        service, *_ = await make(tmp_path, Discord(), webhook=None, env_url=secret)
    try:
        assert service.status().configured is False
        assert "DISCORD_WEBHOOK_URL is not a Discord webhook URL" in caplog.text
        assert "SECRET-HOOK-55" not in caplog.text
    finally:
        await close(service)


async def test_the_url_never_reaches_the_event_log_or_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    discord = Discord(404)
    # As the engine runs: its logging setup keeps the database drivers at WARNING (their debug
    # lines print SQL parameters); everything else at DEBUG here.
    configure_logging("DEBUG")
    with caplog.at_level(logging.DEBUG):
        service, *_ = await make(tmp_path, discord)
        try:
            service.alert("a", "error", "A", "x")
            await service.drain()
            await service.test()
        finally:
            await close(service)
    token = URL.rsplit("/", 1)[-1]
    assert token not in caplog.text
    rows = query_db(tmp_path / "alerts.db", "SELECT message, data FROM event_log")
    assert all(token not in (m or "") and token not in (d or "") for m, d in rows)


async def test_alert_never_raises(tmp_path: Path) -> None:
    service, *_ = await make(tmp_path, Discord(), webhook=None)
    try:
        service.alert("a", "bogus", object(), object())  # type: ignore[arg-type]
        await service.drain()
        level = query_db(service.db_path, "SELECT level FROM event_log")[0][0]  # type: ignore[attr-defined]
        assert level == "warning"  # an unknown severity reads as a warning
    finally:
        await close(service)


# --------------------------------------------------------------------------- the last test result


@pytest.mark.parametrize("answer", [204, 404])
async def test_a_new_webhook_drops_the_previous_test_result(tmp_path: Path, answer: int) -> None:
    # The result describes the webhook that was tested: a freshly pasted one (maybe with a
    # typo) must never show "Test message sent." before anyone tested it.
    discord = Discord(answer)
    service, store, _time, _engine = await make(tmp_path, discord)
    try:
        await service.test()
        assert service.status().last_test is not None
        await store.set_discord_webhook_url(URL.replace("k9Zq", "NeW1"))
        service.webhook_changed()
        status = service.status()
        assert (status.configured, status.hint, status.last_test) == (True, "…NeW1", None)
        assert status.failing is False
    finally:
        await close(service)


async def test_removing_the_webhook_drops_the_test_result(tmp_path: Path) -> None:
    discord = Discord()
    service, store, _time, _engine = await make(tmp_path, discord, env_url=ENV_URL)
    try:
        assert await service.test() == (True, "Test message sent.")
        await store.set_discord_webhook_url(None)
        service.webhook_changed()
        status = service.status()
        # The environment's webhook applies again; nobody tested THAT one.
        assert (status.source, status.hint, status.last_test) == ("env", "…EnvX", None)
    finally:
        await close(service)


async def test_the_result_is_shown_only_for_the_url_it_tested(tmp_path: Path) -> None:
    # Even without webhook_changed() (a caller that forgets it), the status never pairs one
    # webhook's result with another webhook.
    discord = Discord()
    service, store, _time, _engine = await make(tmp_path, discord)
    try:
        await service.test()
        await store.set_discord_webhook_url(URL.replace("k9Zq", "NeW1"))
        assert service.status().last_test is None
        # Saving the same webhook again keeps its result: it is still the one that was tested.
        await store.set_discord_webhook_url(URL)
        service.webhook_changed()
        last = service.status().last_test
        assert last is not None and (last.ok, last.message) == (True, "Test message sent.")
    finally:
        await close(service)


async def test_removing_the_only_webhook_drops_the_result(tmp_path: Path) -> None:
    discord = Discord()
    service, store, _time, _engine = await make(tmp_path, discord)
    try:
        await service.test()
        await store.set_discord_webhook_url(None)
        service.webhook_changed()
        status = service.status()
        assert (status.configured, status.last_test) == (False, None)
    finally:
        await close(service)
