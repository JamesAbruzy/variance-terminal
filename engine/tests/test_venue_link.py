"""WsLink: heard on every frame, pings, latency, dead links, reconnects, bad frames (D-058).

Runs against FakeWsConnector with short real intervals (pings every 20 ms, dead after 150 ms)
and a fast Backoff, so nothing touches the network and each test takes well under a second.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from market_fakes import FakeWsConnection, FakeWsConnector, wait_until

from app.domain.enums import VenueId
from app.venues.common.backoff import Backoff
from app.venues.common.link import LinkHealth, WsLink, clean_latency_ms
from app.venues.common.transport import Transport
from app.venues.errors import VenueUnavailable

APP_PING = '{"method":"ping"}'
APP_PONG = '{"channel":"pong"}'
PING_S = 0.02
DEAD_S = 0.15


class Recorder:
    def __init__(self) -> None:
        self.messages: list[tuple[Any, datetime]] = []
        self.texts: list[str] = []
        self.opens = 0
        self.link: WsLink | None = None
        self.connected_during_open: list[bool] = []

    async def on_message(self, message: Any, received_at: datetime) -> None:
        self.messages.append((message, received_at))

    async def on_text(self, text: str) -> None:
        self.texts.append(text)

    async def on_open(self) -> None:
        self.opens += 1
        assert self.link is not None
        self.connected_during_open.append(self.link.health.connected)
        await self.link.send_json({"op": "subscribe", "n": self.opens})


def make_link(
    connector: FakeWsConnector,
    recorder: Recorder,
    *,
    app_ping: str | None = APP_PING,
    on_text: bool = False,
    **kwargs: Any,
) -> WsLink:
    link = WsLink(
        name="ws",
        url="wss://venue.test/ws",
        venue_id=VenueId.HYPERLIQUID,
        transport=Transport(ws_connect=connector),
        on_message=recorder.on_message,
        on_open=recorder.on_open,
        app_ping=app_ping,
        is_pong=lambda msg: isinstance(msg, dict) and msg.get("channel") == "pong",
        ping_interval_s=PING_S,
        dead_after_s=DEAD_S,
        on_text=recorder.on_text if on_text else None,
        backoff=Backoff(base_s=0.01, cap_s=0.05),
        **kwargs,
    )
    recorder.link = link
    return link


async def started(link: WsLink, connector: FakeWsConnector, index: int = 0) -> FakeWsConnection:
    await link.start()
    conn = await connector.wait_for_connection(index)
    await wait_until(lambda: link.health.connected)
    return conn


async def test_connects_opens_and_delivers_messages_in_order() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder)
    try:
        conn = await started(link, connector)
        assert recorder.opens == 1
        assert recorder.connected_during_open == [False]  # connected only after on_open
        assert conn.sent_json()[0] == {"op": "subscribe", "n": 1}
        conn.push('{"channel":"l2Book","data":{"px":109.633}}')
        conn.push('{"channel":"trades","data":[]}')
        await wait_until(lambda: len(recorder.messages) == 2)
        first, received_at = recorder.messages[0]
        assert first["channel"] == "l2Book"
        assert str(first["data"]["px"]) == "109.633"  # parsed with jsonparse (Decimal)
        assert received_at.tzinfo is not None
        assert recorder.messages[1][0]["channel"] == "trades"
        assert link.health == LinkHealth(
            name="ws",
            connected=True,
            last_heard_at=link.health.last_heard_at,
            latency_ms=link.health.latency_ms,
        )
    finally:
        await link.stop()


async def test_every_frame_counts_as_heard() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder, on_text=True)
    try:
        conn = await started(link, connector)
        link.health.last_heard_at = None
        conn.push("Websocket connection established.")  # non-JSON greeting
        await wait_until(lambda: link.health.last_heard_at is not None)
        assert recorder.texts == ["Websocket connection established."]
        assert recorder.messages == []
        assert link.bad_frames == 0
    finally:
        await link.stop()


async def test_app_pings_go_out_every_interval_and_measure_latency() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder)
    try:
        conn = await started(link, connector)
        conn.answer_app_pings(APP_PING, APP_PONG)
        await wait_until(lambda: conn.sent.count(APP_PING) >= 4)
        await wait_until(lambda: link.health.latency_ms is not None)
        assert link.health.latency_ms is not None and link.health.latency_ms >= 0
        # pongs are the link's business, never forwarded to the adapter
        assert all(msg.get("channel") != "pong" for msg, _at in recorder.messages)
    finally:
        await link.stop()


async def test_app_pong_latency_uses_the_monotonic_clock() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    clock = {"t": 100.0}
    link = WsLink(
        name="ws",
        url="wss://venue.test/ws",
        venue_id=VenueId.LIGHTER,
        transport=Transport(ws_connect=connector, monotonic=lambda: clock["t"]),
        on_message=recorder.on_message,
        on_open=recorder.on_open,
        app_ping='{"type":"ping"}',
        is_pong=lambda msg: msg.get("type") == "pong",
        ping_interval_s=PING_S,
        dead_after_s=DEAD_S,
    )
    recorder.link = link
    try:
        conn = await started(link, connector)
        await wait_until(lambda: '{"type":"ping"}' in conn.sent)
        clock["t"] += 0.042  # the pong arrives 42 ms later on the monotonic clock
        conn.push('{"type":"pong"}')
        await wait_until(lambda: link.health.latency_ms == 42)
    finally:
        await link.stop()


async def test_protocol_pings_when_the_venue_has_no_app_ping() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder, app_ping=None)
    try:
        conn = await started(link, connector)
        conn.ping_rtt_s = 0.041
        await wait_until(lambda: conn.pings >= 3)
        await wait_until(lambda: link.health.latency_ms == 41)
        assert APP_PING not in conn.sent
        # a protocol pong counts as heard, so a quiet but healthy socket stays connected
        await asyncio.sleep(DEAD_S * 2)
        assert link.health.connected
        assert len(connector.connections) == 1
    finally:
        await link.stop()


async def test_a_silent_link_is_dead_then_reconnects_and_reopens() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder)  # app pings that are never answered
    try:
        first = await started(link, connector)
        seen_disconnected = False

        def dropped() -> bool:
            nonlocal seen_disconnected
            seen_disconnected = seen_disconnected or not link.health.connected
            return seen_disconnected

        await wait_until(dropped, timeout_s=2.0, step=0.002)
        assert "presumed dead" in (link.health.last_error or "")
        second = await connector.wait_for_connection(1)
        await wait_until(lambda: link.health.connected)
        assert first.closed
        assert link.health.reconnects == 1
        assert recorder.opens == 2  # on_open runs after every reconnect: resubscribe there
        assert second.sent_json()[0] == {"op": "subscribe", "n": 2}
    finally:
        await link.stop()


async def test_server_close_reconnects() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder)
    try:
        first = await started(link, connector)
        first.answer_app_pings(APP_PING, APP_PONG)
        first.close_from_server(1001, "going away")
        await connector.wait_for_connection(1)
        await wait_until(lambda: link.health.connected and recorder.opens == 2)
        assert link.health.reconnects == 1
        assert "closed by the venue" in (link.health.last_error or "")
    finally:
        await link.stop()


async def test_connect_failures_back_off_and_do_not_count_as_reconnects() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    connector.fail_next(2)
    link = make_link(connector, recorder)
    try:
        await link.start()
        await wait_until(lambda: link.health.connected)
        assert len(connector.urls) == 3
        assert link.health.reconnects == 0
        assert "connect failed" in (link.health.last_error or "")
    finally:
        await link.stop()


async def test_bad_frames_are_counted_and_skipped() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder)
    try:
        conn = await started(link, connector)
        conn.answer_app_pings(APP_PING, APP_PONG)
        conn.push("not json")
        conn.push(b"\xff\xfe")
        conn.push('{"x": NaN}')
        conn.push(b'{"channel":"ok"}')  # a binary frame that is valid UTF-8 JSON is fine
        await wait_until(lambda: len(recorder.messages) == 1)
        assert link.bad_frames == 3
        assert link.health.connected
    finally:
        await link.stop()


async def test_a_failing_handler_is_counted_and_reading_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    seen: list[Any] = []

    async def flaky(message: Any, _at: datetime) -> None:
        seen.append(message)
        if message.get("boom"):
            raise KeyError("missing field")

    link = make_link(connector, recorder)
    link._on_message = flaky  # type: ignore[method-assign]
    try:
        conn = await started(link, connector)
        with caplog.at_level(logging.WARNING):
            conn.push('{"boom": true}')
            conn.push('{"boom": false}')
            await wait_until(lambda: len(seen) == 2)
        assert link.handler_errors == 1
        assert "a message handler failed (KeyError" in caplog.text
        assert link.health.connected
    finally:
        await link.stop()


async def test_reconnect_from_a_handler() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder)

    async def on_message(message: Any, _at: datetime) -> None:
        if message.get("type") == "shutdown":
            await link.reconnect("venue shutdown")

    link._on_message = on_message  # type: ignore[method-assign]
    try:
        first = await started(link, connector)
        first.push('{"type":"shutdown"}')
        await connector.wait_for_connection(1)
        await wait_until(lambda: link.health.connected and recorder.opens == 2)
        assert first.closed
        assert link.health.reconnects == 1
    finally:
        await link.stop()


async def test_send_json_needs_an_open_socket() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder)
    with pytest.raises(VenueUnavailable, match="not connected"):
        await link.send_json({"op": "x"})


async def test_stop_closes_and_is_idempotent() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    link = make_link(connector, recorder)
    conn = await started(link, connector)
    await link.stop()
    assert link.health.connected is False
    assert conn.closed
    await link.stop()  # again: no error
    # and it can start again (connect() after close())
    await link.start()
    await connector.wait_for_connection(1)
    await wait_until(lambda: link.health.connected)
    await link.stop()


async def test_a_failing_on_open_is_a_failed_connection() -> None:
    connector, recorder = FakeWsConnector(), Recorder()
    calls = {"n": 0}

    async def on_open() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("subscribe refused")

    link = make_link(connector, recorder)
    link._on_open = on_open  # type: ignore[method-assign]
    try:
        await link.start()
        await connector.wait_for_connection(1)
        await wait_until(lambda: link.health.connected)
        assert connector.connections[0].closed
    finally:
        await link.stop()


def test_link_validates_its_intervals() -> None:
    with pytest.raises(ValueError):
        WsLink(
            name="ws",
            url="wss://x",
            venue_id=VenueId.BINANCE,
            transport=Transport(),
            on_message=Recorder().on_message,
            on_open=Recorder().on_open,
            ping_interval_s=10,
            dead_after_s=5,
        )


@pytest.mark.parametrize(
    ("value", "expected"),
    [(41.6, 42), (-3, 0), (0, 0), (None, None), (float("nan"), None), (True, None), ("5", None)],
)
def test_clean_latency_ms(value: object, expected: int | None) -> None:
    assert clean_latency_ms(value) == expected


def test_link_health_defaults() -> None:
    health = LinkHealth(name="spot")
    assert (health.connected, health.last_heard_at, health.latency_ms, health.reconnects) == (
        False,
        None,
        None,
        0,
    )
    assert health.last_error is None
    assert datetime.now(UTC).tzinfo is not None
